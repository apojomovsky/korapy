//! The app core: `update(&mut App, Event) -> Vec<Effect>` is pure.
//!
//! No IO and no clock read here: time arrives inside events. The
//! event loop (input thread, fetch worker, 1 Hz ticker feeding one
//! channel) lives in `main`; this module only owns the state and
//! the pure transition. Selection is by agent id, never by row
//! index, and a worker and a reviewer on one ticket stay two rows.

use crate::client::{ClientError, SnapshotFetch};
use crate::model::Snapshot;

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
    /// The user asked to quit (`q` on Home, `Ctrl-C` anywhere).
    Quit,
}

/// Effects out of the pure transition: IO the loop performs.
#[derive(Debug, Clone, PartialEq)]
pub enum Effect {
    /// Fetch the snapshot now.
    FetchSnapshot,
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
            if app.snapshot.is_some() {
                app.footer = Some(Footer::Ok { age_s });
            }
            Vec::new()
        }
        Event::Snapshot {
            snapshot,
            etag,
            missed,
        } => {
            if let Some(doc) = snapshot {
                app.snapshot = Some(*doc);
                app.etag = etag;
                app.missed = 0;
                app.footer = Some(Footer::Ok { age_s: 0 });
            } else if missed {
                app.missed += 1;
                let age_s = app.footer_age().unwrap_or(0);
                app.footer = Some(Footer::Down { age_s });
            }
            Vec::new()
        }
        Event::Quit => {
            app.quit = true;
            vec![Effect::Quit(0)]
        }
    }
}

fn update_key(app: &mut App, key: &str) -> Vec<Effect> {
    match key {
        "q" => {
            if app.screen == Screen::Home {
                app.quit = true;
                vec![Effect::Quit(0)]
            } else {
                app.screen = Screen::Home;
                Vec::new()
            }
        }
        "Ctrl-C" => {
            app.quit = true;
            vec![Effect::Quit(0)]
        }
        "Esc" => {
            app.screen = Screen::Home;
            Vec::new()
        }
        "Enter" => {
            if app.screen == Screen::Home && app.selected.is_some() {
                app.screen = Screen::Agent;
            }
            Vec::new()
        }
        "za" => {
            app.fold_ended = !app.fold_ended;
            Vec::new()
        }
        "r" => vec![Effect::FetchSnapshot],
        _ => Vec::new(),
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

    /// Fold one fetch answer into the app state. Pure: the caller
    /// performs the IO and hands the answer over. A 401 keeps its
    /// own footer instead of the down state.
    pub fn note_fetch(&mut self, answer: Result<SnapshotFetch, ClientError>) {
        match answer {
            Ok(SnapshotFetch::Fresh { snapshot, etag }) => {
                self.snapshot = Some(*snapshot);
                self.etag = etag;
                self.missed = 0;
                self.footer = Some(Footer::Ok { age_s: 0 });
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
}
