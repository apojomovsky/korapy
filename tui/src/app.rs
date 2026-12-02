//! The app core: `update(&mut App, Event) -> Vec<Effect>` is pure.
//!
//! No IO and no clock read here: time arrives inside events. The
//! event loop (input thread, fetch worker, 1 Hz ticker feeding one
//! channel) lives in `main`; this module only owns the state and
//! the pure transition. Selection is by agent id, never by row
//! index, and a worker and a reviewer on one ticket stay two rows.

use crate::client::{ClientError, SnapshotFetch};
use crate::constants::{BUILT_API_VERSION, BUILT_SCHEMA_VERSION};
use crate::keys::{lookup, Action, Mode};
use crate::model::{Snapshot, VersionDoc};
use crate::words;

/// What the screen shows on top of the snapshot.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum Screen {
    /// The Home view.
    #[default]
    Home,
    /// The full-screen agent view for one agent id.
    Agent,
}

/// Footer state: ok (with the as-of age), down (with the last-good
/// as-of time), or a schema warning.
#[derive(Debug, Clone, PartialEq)]
pub enum Footer {
    /// No snapshot yet; names the address it is trying.
    Waiting {
        /// The address being tried.
        addr: String,
    },
    /// Live data with its age in seconds.
    Ok {
        /// Seconds since the snapshot's own `now`.
        age_s: u64,
    },
    /// Down, retrying with backoff; keeps the last-good as-of time.
    Down {
        /// Seconds since the last good snapshot's `now`.
        age_s: u64,
    },
    /// The schema moved under this binary.
    SchemaWarning {
        /// The warning line.
        line: String,
    },
    /// The server answered 401.
    WrongToken,
    /// The API major moved under this binary: fleet data refused.
    ApiMismatch {
        /// The refusal line.
        line: String,
    },
}

/// The whole app state.
#[derive(Debug, Default)]
pub struct App {
    /// The current screen.
    pub screen: Screen,
    /// The last good snapshot, when one arrived.
    pub snapshot: Option<Snapshot>,
    /// The ETag of the last good snapshot, for 304s.
    pub etag: Option<String>,
    /// The last `schema_version` seen on either route: the startup
    /// version answer and every fresh snapshot mirror it here, so a
    /// snapshot carrying a different schema emits a version re-check
    /// (design 2.4 step 1).
    pub last_schema: Option<u32>,
    /// The selected agent id (never a row index).
    pub selected: Option<String>,
    /// Consecutive missed polls.
    pub missed: u32,
    /// Whether ended rows fold into one line (`za`).
    pub fold_ended: bool,
    /// The footer state.
    pub footer: Option<Footer>,
    /// Whether the program asked to quit.
    pub quit: bool,
}

/// Events into the pure transition: time arrives inside them.
#[derive(Debug, Clone)]
pub enum Event {
    /// A keypress in a mode.
    Key {
        /// The key string as the key table names it.
        key: String,
    },
    /// The 1 Hz ticker: tick freshness and backoff.
    Tick {
        /// Seconds since the snapshot's own `now`.
        age_s: u64,
    },
    /// A snapshot fetch answered.
    Snapshot {
        /// The decoded body, when the poll succeeded.
        snapshot: Option<Box<Snapshot>>,
        /// The new ETag, when the server sent one.
        etag: Option<String>,
        /// Whether this poll missed (down, 401, bad body).
        missed: bool,
    },
    /// A version fetch answered: the worker's version-only poll
    /// while an API refusal holds, or a re-check after a schema
    /// change. `None` means the version route did not answer.
    Version {
        /// The version document, when the poll succeeded.
        version: Option<VersionDoc>,
    },
    /// The user asked to quit (`q` on Home, `Ctrl-C` anywhere).
    Quit,
}

/// Effects out of the pure transition: IO the loop performs.
#[derive(Debug, Clone, PartialEq)]
pub enum Effect {
    /// Fetch the snapshot now.
    FetchSnapshot,
    /// Re-read `GET /v1/version`: a fresh snapshot carried a
    /// `schema_version` different from the last one seen.
    FetchVersion,
    /// Fetch peek for one ticket and role.
    FetchPeek {
        /// The ticket repo.
        repo: String,
        /// The ticket number.
        number: u64,
        /// The agent role.
        role: Option<String>,
    },
    /// Quit the program with this exit code.
    Quit(i32),
}

/// The pure transition: no IO, no clock read.
pub fn update(app: &mut App, event: Event) -> Vec<Effect> {
    match event {
        Event::Key { key } => update_key(app, &key),
        Event::Tick { age_s } => {
            // Only the live footer ticks: a miss, a warning or a
            // refusal stays on screen until a better answer arrives,
            // so the down state survives the 1 Hz beats between polls.
            if matches!(app.footer, Some(Footer::Ok { .. })) {
                app.footer = Some(Footer::Ok { age_s });
            }
            Vec::new()
        }
        Event::Snapshot {
            snapshot,
            etag,
            missed,
        } => {
            // A refused API major is sticky: later snapshot answers
            // are dropped instead of overwriting the refusal footer.
            if matches!(app.footer, Some(Footer::ApiMismatch { .. })) {
                return Vec::new();
            }
            if let Some(doc) = snapshot {
                // A schema that moved since the last one seen needs a
                // version re-check before the next render (design 2.4
                // step 1); the first snapshot only records the schema
                // the startup check already compared. A snapshot at
                // the warned-about schema keeps the startup warning
                // instead of flipping back to ok.
                let changed = match app.last_schema {
                    Some(seen) => seen != doc.schema_version,
                    None => false,
                };
                app.last_schema = Some(doc.schema_version);
                app.snapshot = Some(*doc);
                app.etag = etag;
                app.missed = 0;
                if changed || !matches!(app.footer, Some(Footer::SchemaWarning { .. })) {
                    app.footer = Some(Footer::Ok { age_s: 0 });
                }
                if changed {
                    return vec![Effect::FetchVersion];
                }
            } else if missed {
                app.missed += 1;
                let age_s = app.footer_age().unwrap_or(0);
                app.footer = Some(Footer::Down { age_s });
            }
            Vec::new()
        }
        Event::Version { version } => {
            let was_refused = matches!(app.footer, Some(Footer::ApiMismatch { .. }));
            if let Some(doc) = version {
                let check = check_version(&doc);
                app.note_version(&doc);
                if !was_refused && matches!(check, VersionCheck::ApiMismatch { .. }) {
                    // A mid-run major change refuses the panes too,
                    // not just the footer: the stored fleet data was
                    // fetched under a compatible major and must go.
                    app.snapshot = None;
                    app.etag = None;
                }
                if was_refused && !matches!(check, VersionCheck::ApiMismatch { .. }) {
                    // The server was rebuilt back to a compatible
                    // major: drop the refusal and resume snapshot
                    // polling at once. A schema warning the
                    // re-check just set survives; only a clean
                    // match restores the live footer.
                    if matches!(check, VersionCheck::Current) {
                        let age_s = app.footer_age().unwrap_or(0);
                        app.footer = if app.snapshot.is_some() {
                            Some(Footer::Ok { age_s })
                        } else {
                            None
                        };
                    }
                    return vec![Effect::FetchSnapshot];
                }
            }
            // A failed version poll while refused keeps the refusal
            // and the version-only cadence; a failed re-check after
            // a schema change keeps the snapshot the poll just stored.
            Vec::new()
        }
        Event::Quit => {
            app.quit = true;
            vec![Effect::Quit(0)]
        }
    }
}

/// The version verdict: the pure compare of the reported pair
/// against the built-for pair (design 2.4).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum VersionCheck {
    /// The pair matches.
    Current,
    /// The API major moved: fleet data is refused.
    ApiMismatch {
        /// The API the server reports.
        server_api: u32,
    },
    /// The schema is newer than this binary.
    SchemaNewer {
        /// The schema the server reports.
        server_schema: u32,
    },
    /// The schema is older than this binary.
    SchemaOlder {
        /// The schema the server reports.
        server_schema: u32,
    },
}

/// Compare a version answer against the built-for pair. Pure: no
/// IO, no clock read.
pub fn check_version(doc: &VersionDoc) -> VersionCheck {
    if doc.api != BUILT_API_VERSION {
        VersionCheck::ApiMismatch {
            server_api: doc.api,
        }
    } else if doc.schema_version > BUILT_SCHEMA_VERSION {
        VersionCheck::SchemaNewer {
            server_schema: doc.schema_version,
        }
    } else if doc.schema_version < BUILT_SCHEMA_VERSION {
        VersionCheck::SchemaOlder {
            server_schema: doc.schema_version,
        }
    } else {
        VersionCheck::Current
    }
}

fn update_key(app: &mut App, key: &str) -> Vec<Effect> {
    // One table resolves every key: T2 adds the Agent rows, until
    // then the Agent screen falls back to the Home rows.
    let mode = match app.screen {
        Screen::Home => Mode::Home,
        Screen::Agent => Mode::Agent,
    };
    let action = lookup(mode, key).or_else(|| lookup(Mode::Home, key));
    match action {
        Some(Action::BackOrQuit) => {
            if app.screen == Screen::Home {
                app.quit = true;
                vec![Effect::Quit(0)]
            } else {
                app.screen = Screen::Home;
                Vec::new()
            }
        }
        Some(Action::QuitNow) => {
            app.quit = true;
            vec![Effect::Quit(0)]
        }
        Some(Action::Close) => {
            app.screen = Screen::Home;
            Vec::new()
        }
        Some(Action::Open) => {
            if app.screen == Screen::Home && app.selected.is_some() {
                app.screen = Screen::Agent;
            }
            Vec::new()
        }
        Some(Action::FoldEnded) => {
            app.fold_ended = !app.fold_ended;
            Vec::new()
        }
        Some(Action::Refetch) => vec![Effect::FetchSnapshot],
        // T2 owns the motions, focus, search and peek actions.
        Some(_) | None => Vec::new(),
    }
}

impl App {
    fn footer_age(&self) -> Option<u64> {
        match &self.footer {
            Some(Footer::Ok { age_s }) | Some(Footer::Down { age_s }) => Some(*age_s),
            _ => None,
        }
    }

    /// The selected agent id, for the peek request's ticket and role.
    /// T3 owns ticket+role parsing; until then no peek is addressed.
    pub fn selected_parts(&self) -> Option<(String, u64, Option<String>)> {
        None
    }

    /// Fold a version answer into the footer. Pure: the caller
    /// performs the IO and hands the answer over. A match changes
    /// nothing; a mismatch sets the warning or refusal footer.
    pub fn note_version(&mut self, doc: &VersionDoc) {
        self.last_schema = Some(doc.schema_version);
        match check_version(doc) {
            VersionCheck::Current => {}
            VersionCheck::ApiMismatch { server_api } => {
                self.footer = Some(Footer::ApiMismatch {
                    line: words::api_mismatch_line(BUILT_API_VERSION, server_api),
                });
            }
            VersionCheck::SchemaNewer { server_schema } => {
                self.footer = Some(Footer::SchemaWarning {
                    line: words::schema_newer_line(BUILT_SCHEMA_VERSION, server_schema),
                });
            }
            VersionCheck::SchemaOlder { server_schema } => {
                self.footer = Some(Footer::SchemaWarning {
                    line: words::schema_older_line(BUILT_SCHEMA_VERSION, server_schema),
                });
            }
        }
    }

    /// Fold one fetch answer into the app state. Pure: the caller
    /// performs the IO and hands the answer over. A 401 keeps its
    /// own footer instead of the down state. A refused API major is
    /// sticky: the snapshot is refused and the footer is kept, so the
    /// interactive path never renders fleet data after a refusal.
    /// Like the `Event::Snapshot` arm, a fresh snapshot carrying a
    /// schema different from the last one seen emits a version
    /// re-check, and a snapshot at the warned-about schema keeps the
    /// startup warning instead of flipping back to ok.
    pub fn note_fetch(&mut self, answer: Result<SnapshotFetch, ClientError>) -> Vec<Effect> {
        if matches!(self.footer, Some(Footer::ApiMismatch { .. })) {
            return Vec::new();
        }
        match answer {
            Ok(SnapshotFetch::Fresh { snapshot, etag }) => {
                let changed = match self.last_schema {
                    Some(seen) => seen != snapshot.schema_version,
                    None => false,
                };
                self.last_schema = Some(snapshot.schema_version);
                self.snapshot = Some(*snapshot);
                self.etag = etag;
                self.missed = 0;
                if changed || !matches!(self.footer, Some(Footer::SchemaWarning { .. })) {
                    self.footer = Some(Footer::Ok { age_s: 0 });
                }
                if changed {
                    return vec![Effect::FetchVersion];
                }
            }
            Ok(SnapshotFetch::NotModified) => {}
            Err(ClientError::Unauthorized) => {
                self.missed += 1;
                self.footer = Some(Footer::WrongToken);
            }
            Err(_) => {
                self.missed += 1;
                let age_s = self.footer_age().unwrap_or(0);
                self.footer = Some(Footer::Down { age_s });
            }
        }
        Vec::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn app_with_snapshot() -> App {
        let mut app = App::default();
        app.snapshot = Some(Snapshot::default());
        app.footer = Some(Footer::Ok { age_s: 0 });
        app.selected = Some("agent-a9".to_string());
        app
    }

    #[test]
    fn q_quits_on_home_and_backs_out_elsewhere() {
        let mut home = app_with_snapshot();
        assert_eq!(
            update(&mut home, Event::Key { key: "q".into() }),
            vec![Effect::Quit(0)]
        );
        assert!(home.quit);
        let mut agent = app_with_snapshot();
        agent.screen = Screen::Agent;
        assert_eq!(
            update(&mut agent, Event::Key { key: "q".into() }),
            Vec::new()
        );
        assert_eq!(agent.screen, Screen::Home);
    }

    #[test]
    fn esc_never_quits() {
        let mut app = app_with_snapshot();
        app.screen = Screen::Agent;
        assert_eq!(
            update(&mut app, Event::Key { key: "Esc".into() }),
            Vec::new()
        );
        assert!(!app.quit);
    }

    #[test]
    fn enter_opens_the_agent_view_and_a_miss_keeps_the_screen() {
        let mut app = app_with_snapshot();
        update(
            &mut app,
            Event::Key {
                key: "Enter".into(),
            },
        );
        assert_eq!(app.screen, Screen::Agent);
        update(
            &mut app,
            Event::Snapshot {
                snapshot: None,
                etag: None,
                missed: true,
            },
        );
        assert!(app.snapshot.is_some());
        assert_eq!(app.missed, 1);
    }

    #[test]
    fn tick_keeps_data_and_never_blanks() {
        let mut app = app_with_snapshot();
        update(&mut app, Event::Tick { age_s: 12 });
        assert!(app.snapshot.is_some());
        assert_eq!(app.footer, Some(Footer::Ok { age_s: 12 }));
    }

    #[test]
    fn the_version_compare_names_every_outcome() {
        use crate::model::VersionDoc;
        assert_eq!(
            check_version(&VersionDoc {
                api: BUILT_API_VERSION,
                schema_version: BUILT_SCHEMA_VERSION,
            }),
            VersionCheck::Current
        );
        assert_eq!(
            check_version(&VersionDoc {
                api: BUILT_API_VERSION + 1,
                schema_version: BUILT_SCHEMA_VERSION,
            }),
            VersionCheck::ApiMismatch {
                server_api: BUILT_API_VERSION + 1,
            }
        );
        assert_eq!(
            check_version(&VersionDoc {
                api: BUILT_API_VERSION,
                schema_version: BUILT_SCHEMA_VERSION + 1,
            }),
            VersionCheck::SchemaNewer {
                server_schema: BUILT_SCHEMA_VERSION + 1,
            }
        );
        assert_eq!(
            check_version(&VersionDoc {
                api: BUILT_API_VERSION,
                schema_version: BUILT_SCHEMA_VERSION - 1,
            }),
            VersionCheck::SchemaOlder {
                server_schema: BUILT_SCHEMA_VERSION - 1,
            }
        );
    }

    #[test]
    fn a_version_mismatch_sets_the_warning_or_refusal_footer() {
        use crate::model::VersionDoc;
        let mut current = App::default();
        current.note_version(&VersionDoc {
            api: BUILT_API_VERSION,
            schema_version: BUILT_SCHEMA_VERSION,
        });
        assert_eq!(current.footer, None);
        let mut newer = App::default();
        newer.note_version(&VersionDoc {
            api: BUILT_API_VERSION,
            schema_version: BUILT_SCHEMA_VERSION + 1,
        });
        assert!(matches!(newer.footer, Some(Footer::SchemaWarning { .. })));
        let mut older = App::default();
        older.note_version(&VersionDoc {
            api: BUILT_API_VERSION,
            schema_version: BUILT_SCHEMA_VERSION - 1,
        });
        assert!(matches!(older.footer, Some(Footer::SchemaWarning { .. })));
        let mut refused = App::default();
        refused.note_version(&VersionDoc {
            api: BUILT_API_VERSION + 1,
            schema_version: BUILT_SCHEMA_VERSION,
        });
        assert!(matches!(refused.footer, Some(Footer::ApiMismatch { .. })));
    }

    #[test]
    fn keys_dispatch_through_the_one_table() {
        use crate::keys::{lookup, Action, Mode};
        assert_eq!(lookup(Mode::Home, "q"), Some(Action::BackOrQuit));
        assert_eq!(lookup(Mode::Home, "Ctrl-C"), Some(Action::QuitNow));
        assert_eq!(lookup(Mode::Home, "r"), Some(Action::Refetch));
        let mut app = app_with_snapshot();
        assert_eq!(update(&mut app, Event::Key { key: "j".into() }), Vec::new());
        assert!(!app.quit);
        assert_eq!(app.screen, Screen::Home);
    }

    #[test]
    fn a_tick_leaves_every_sticky_footer_alone() {
        // The 1 Hz beats between polls must not flip a miss, a
        // warning or a refusal back to ok.
        for footer in [
            Footer::Down { age_s: 7 },
            Footer::WrongToken,
            Footer::SchemaWarning {
                line: "schema newer than this TUI".to_string(),
            },
            Footer::ApiMismatch {
                line: "this TUI was built for API 1".to_string(),
            },
            Footer::Waiting {
                addr: "127.0.0.1:8420".to_string(),
            },
        ] {
            let mut app = app_with_snapshot();
            app.footer = Some(footer.clone());
            update(&mut app, Event::Tick { age_s: 12 });
            assert_eq!(app.footer, Some(footer), "a tick keeps the sticky footer");
            assert!(app.snapshot.is_some(), "a tick never blanks the panes");
        }
    }

    #[test]
    fn a_refusal_is_sticky_against_later_snapshots() {
        use crate::client::SnapshotFetch;
        let mut app = App::default();
        app.footer = Some(Footer::ApiMismatch {
            line: words::api_mismatch_line(BUILT_API_VERSION, BUILT_API_VERSION + 1),
        });
        app.note_fetch(Ok(SnapshotFetch::Fresh {
            snapshot: Box::new(Snapshot::default()),
            etag: None,
        }));
        assert!(app.snapshot.is_none(), "refused fleet data is never stored");
        assert!(
            matches!(app.footer, Some(Footer::ApiMismatch { .. })),
            "the refusal footer survives a later poll"
        );
        update(
            &mut app,
            Event::Snapshot {
                snapshot: Some(Box::new(Snapshot::default())),
                etag: None,
                missed: false,
            },
        );
        assert!(app.snapshot.is_none(), "worker answers are refused too");
        assert!(
            matches!(app.footer, Some(Footer::ApiMismatch { .. })),
            "the refusal footer survives a worker poll"
        );
    }

    #[test]
    fn a_changed_schema_emits_a_version_recheck() {
        use crate::model::VersionDoc;
        let mut app = App::default();
        app.note_version(&VersionDoc {
            api: BUILT_API_VERSION,
            schema_version: BUILT_SCHEMA_VERSION,
        });
        assert_eq!(app.last_schema, Some(BUILT_SCHEMA_VERSION));
        // The first snapshot at the checked schema re-checks nothing.
        let same = update(
            &mut app,
            Event::Snapshot {
                snapshot: Some(Box::new(Snapshot {
                    schema_version: BUILT_SCHEMA_VERSION,
                    ..Default::default()
                })),
                etag: None,
                missed: false,
            },
        );
        assert_eq!(same, Vec::new());
        // A snapshot carrying a new schema re-reads the version route.
        let recheck = update(
            &mut app,
            Event::Snapshot {
                snapshot: Some(Box::new(Snapshot {
                    schema_version: BUILT_SCHEMA_VERSION + 1,
                    ..Default::default()
                })),
                etag: None,
                missed: false,
            },
        );
        assert_eq!(recheck, vec![Effect::FetchVersion]);
        assert_eq!(app.last_schema, Some(BUILT_SCHEMA_VERSION + 1));
        // The same schema on the next poll is quiet again.
        let quiet = update(
            &mut app,
            Event::Snapshot {
                snapshot: Some(Box::new(Snapshot {
                    schema_version: BUILT_SCHEMA_VERSION + 1,
                    ..Default::default()
                })),
                etag: None,
                missed: false,
            },
        );
        assert_eq!(quiet, Vec::new());
    }

    #[test]
    fn a_version_answer_while_refused_polls_version_only_until_rebuilt() {
        use crate::model::VersionDoc;
        let mut app = App::default();
        app.footer = Some(Footer::ApiMismatch {
            line: words::api_mismatch_line(BUILT_API_VERSION, BUILT_API_VERSION + 1),
        });
        // A failed version poll keeps the refusal and resumes nothing.
        assert_eq!(
            update(&mut app, Event::Version { version: None }),
            Vec::new()
        );
        assert!(matches!(app.footer, Some(Footer::ApiMismatch { .. })));
        assert!(app.snapshot.is_none());
        // A still-mismatched answer keeps the refusal without a fetch.
        assert_eq!(
            update(
                &mut app,
                Event::Version {
                    version: Some(VersionDoc {
                        api: BUILT_API_VERSION + 1,
                        schema_version: BUILT_SCHEMA_VERSION,
                    }),
                }
            ),
            Vec::new()
        );
        assert!(matches!(app.footer, Some(Footer::ApiMismatch { .. })));
        // A rebuilt server drops the refusal and resumes snapshots.
        assert_eq!(
            update(
                &mut app,
                Event::Version {
                    version: Some(VersionDoc {
                        api: BUILT_API_VERSION,
                        schema_version: BUILT_SCHEMA_VERSION,
                    }),
                }
            ),
            vec![Effect::FetchSnapshot]
        );
        assert!(!matches!(app.footer, Some(Footer::ApiMismatch { .. })));
    }

    #[test]
    fn a_version_recheck_sets_the_warning_without_a_snapshot_poll() {
        use crate::model::VersionDoc;
        let mut app = app_with_snapshot();
        app.last_schema = Some(BUILT_SCHEMA_VERSION);
        assert_eq!(
            update(
                &mut app,
                Event::Version {
                    version: Some(VersionDoc {
                        api: BUILT_API_VERSION,
                        schema_version: BUILT_SCHEMA_VERSION + 1,
                    }),
                }
            ),
            Vec::new()
        );
        assert!(matches!(app.footer, Some(Footer::SchemaWarning { .. })));
        assert!(app.snapshot.is_some(), "the warning keeps the panes");
    }

    #[test]
    fn a_401_keeps_its_own_footer_and_a_304_keeps_the_screen() {
        use crate::client::ClientError;
        use crate::client::SnapshotFetch;
        let mut app = app_with_snapshot();
        app.note_fetch(Err(ClientError::Unauthorized));
        assert_eq!(app.footer, Some(Footer::WrongToken));
        assert!(app.snapshot.is_some());
        app.note_fetch(Ok(SnapshotFetch::NotModified));
        assert!(app.snapshot.is_some());
        app.note_fetch(Err(ClientError::Down("boom".to_string())));
        assert!(matches!(app.footer, Some(Footer::Down { .. })));
    }

    #[test]
    fn a_direct_poll_keeps_the_startup_schema_warning() {
        use crate::client::SnapshotFetch;
        use crate::model::VersionDoc;
        // Startup against schema 11 warns; the first direct poll at
        // the same schema must not flip the footer back to ok.
        let mut app = App::default();
        app.note_version(&VersionDoc {
            api: BUILT_API_VERSION,
            schema_version: BUILT_SCHEMA_VERSION + 1,
        });
        assert!(matches!(app.footer, Some(Footer::SchemaWarning { .. })));
        let effects = app.note_fetch(Ok(SnapshotFetch::Fresh {
            snapshot: Box::new(Snapshot {
                schema_version: BUILT_SCHEMA_VERSION + 1,
                ..Default::default()
            }),
            etag: None,
        }));
        assert_eq!(effects, Vec::new());
        assert!(
            matches!(app.footer, Some(Footer::SchemaWarning { .. })),
            "the startup warning survives the first direct poll"
        );
        assert!(app.snapshot.is_some());
        // A direct poll carrying a newer schema re-reads the version
        // route instead of absorbing the change silently.
        let recheck = app.note_fetch(Ok(SnapshotFetch::Fresh {
            snapshot: Box::new(Snapshot {
                schema_version: BUILT_SCHEMA_VERSION + 2,
                ..Default::default()
            }),
            etag: None,
        }));
        assert_eq!(recheck, vec![Effect::FetchVersion]);
    }

    #[test]
    fn a_worker_poll_keeps_the_startup_schema_warning() {
        use crate::model::VersionDoc;
        let mut app = App::default();
        app.note_version(&VersionDoc {
            api: BUILT_API_VERSION,
            schema_version: BUILT_SCHEMA_VERSION + 1,
        });
        let effects = update(
            &mut app,
            Event::Snapshot {
                snapshot: Some(Box::new(Snapshot {
                    schema_version: BUILT_SCHEMA_VERSION + 1,
                    ..Default::default()
                })),
                etag: None,
                missed: false,
            },
        );
        assert_eq!(effects, Vec::new());
        assert!(
            matches!(app.footer, Some(Footer::SchemaWarning { .. })),
            "the startup warning survives the first worker poll"
        );
        assert!(app.snapshot.is_some());
    }

    #[test]
    fn a_mid_run_api_major_change_clears_the_panes() {
        use crate::model::VersionDoc;
        let mut app = app_with_snapshot();
        app.etag = Some("abc".to_string());
        app.last_schema = Some(BUILT_SCHEMA_VERSION);
        update(
            &mut app,
            Event::Version {
                version: Some(VersionDoc {
                    api: BUILT_API_VERSION + 1,
                    schema_version: BUILT_SCHEMA_VERSION + 1,
                }),
            },
        );
        assert!(matches!(app.footer, Some(Footer::ApiMismatch { .. })));
        assert!(
            app.snapshot.is_none(),
            "refused fleet data leaves the panes"
        );
        assert!(app.etag.is_none(), "the refused tag is dropped too");
    }
}
