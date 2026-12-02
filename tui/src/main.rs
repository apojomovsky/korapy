//! korapy-tui: the read-only terminal dashboard (docs/20, T1).
//!
//! Version 1 polls `GET /v1/snapshot` and quits from Home with `q`.
//! This skeleton owns the startup path: flag parsing with the korapy
//! exit codes, the loopback guard, the version check against the
//! built-for pair, one snapshot poll, and the one-line as-of footer
//! proving a real read. T2 owns the full Home panes and motions.

use std::io::IsTerminal;
use std::sync::mpsc::{self, Receiver};
use std::time::Duration;

use korapy_tui::app::{App, Effect, Event, Footer};
use korapy_tui::client::Client;
use korapy_tui::constants::{self, BUILT_API_VERSION, BUILT_SCHEMA_VERSION, POLL_S_DEFAULT};
use korapy_tui::render::footer_line;
use korapy_tui::terminal::{self, TerminalGuard};

/// Startup configuration from the version 1 flags.
#[derive(Debug, Clone)]
struct Config {
    addr: String,
    poll_s: u64,
    plain: bool,
    ascii: bool,
    theme: String,
    version: bool,
}

fn parse_args(argv: &[String]) -> Result<Config, String> {
    let mut config = Config {
        addr: constants::DEFAULT_ADDR.to_string(),
        poll_s: POLL_S_DEFAULT,
        plain: false,
        ascii: false,
        theme: "auto".to_string(),
        version: false,
    };
    let mut i = 1;
    while i < argv.len() {
        match argv[i].as_str() {
            "--addr" => {
                i += 1;
                config.addr = argv.get(i).ok_or("missing value for --addr")?.clone();
            }
            "--poll-s" => {
                i += 1;
                let raw = argv.get(i).ok_or("missing value for --poll-s")?;
                config.poll_s = raw
                    .parse::<u64>()
                    .map_err(|_| format!("non-numeric --poll-s {raw:?}"))?;
                if config.poll_s == 0 {
                    return Err("non-numeric --poll-s \"0\"".to_string());
                }
            }
            "--plain" => config.plain = true,
            "--ascii" => config.ascii = true,
            "--theme" => {
                i += 1;
                let value = argv.get(i).ok_or("missing value for --theme")?;
                if !["dark", "light", "auto"].contains(&value.as_str()) {
                    return Err(format!("unknown --theme {value:?}"));
                }
                config.theme = value.clone();
            }
            "--version" => config.version = true,
            other => return Err(format!("unknown flag {other:?}")),
        }
        i += 1;
    }
    Ok(config)
}

/// Fetch one snapshot and fold the answer into the app state.
fn poll_once(client: &Client, app: &mut App, etag: Option<&str>) {
    let answer = client.snapshot(etag);
    app.note_fetch(answer);
}

/// The 1 Hz ticker: freshness ticks on the poll timer's channel.
fn spawn_ticker(tx: std::sync::mpsc::Sender<Event>) -> std::thread::JoinHandle<()> {
    std::thread::spawn(move || {
        for _ in 0..1 {
            std::thread::sleep(Duration::from_secs(1));
            if tx.send(Event::Tick { age_s: 1 }).is_err() {
                return;
            }
        }
    })
}

fn run_plain(client: &Client) -> i32 {
    let mut app = App {
        footer: Some(Footer::Waiting {
            addr: client.addr().to_string(),
        }),
        ..Default::default()
    };
    match client.version() {
        Ok(doc) if doc.api != BUILT_API_VERSION => {
            println!(
                "this TUI was built for API {BUILT_API_VERSION}, the server reports API {}",
                doc.api
            );
            return 0;
        }
        Ok(doc) if doc.schema_version > BUILT_SCHEMA_VERSION => {
            app.footer = Some(Footer::SchemaWarning {
                line: format!(
                    "schema newer than this TUI (built for schema {BUILT_SCHEMA_VERSION}, server {})",
                    doc.schema_version
                ),
            });
        }
        Ok(doc) if doc.schema_version < BUILT_SCHEMA_VERSION => {
            app.footer = Some(Footer::SchemaWarning {
                line: format!(
                    "server schema older than this TUI (built for schema {BUILT_SCHEMA_VERSION}, server {})",
                    doc.schema_version
                ),
            });
        }
        Err(e) => {
            println!("Cannot reach the server; showing data from never.");
            let _ = e;
            return 3;
        }
        _ => {}
    }
    let warning = match &app.footer {
        Some(Footer::SchemaWarning { line }) => Some(line.clone()),
        _ => None,
    };
    poll_once(client, &mut app, None);
    if app.snapshot.is_some() {
        println!("{}", footer_line(&app, 0));
        if let Some(line) = warning {
            println!("{line}");
            app.footer = Some(Footer::SchemaWarning { line });
        }
        0
    } else {
        println!("Cannot reach the server; showing data from never.");
        3
    }
}

fn drain_effects(effects: Vec<Effect>) -> bool {
    for effect in effects {
        if matches!(effect, Effect::Quit(_)) {
            return true;
        }
    }
    false
}

fn main() {
    let argv: Vec<String> = std::env::args().collect();
    let config = match parse_args(&argv) {
        Ok(config) => config,
        Err(message) => {
            eprintln!("korapy-tui: {message}");
            std::process::exit(4);
        }
    };
    if config.version {
        println!("{}", constants::version_string());
        return;
    }
    let client = match Client::loopback(&config.addr) {
        Ok(client) => client,
        Err(message) => {
            eprintln!("korapy-tui: {message}");
            std::process::exit(4);
        }
    };
    let _ = config.ascii;
    let _ = config.theme;
    let plain = config.plain || !std::io::stdout().is_terminal();
    if plain {
        std::process::exit(run_plain(&client));
    }

    terminal::install_panic_hook();
    let mut _guard = match TerminalGuard::take() {
        Ok(guard) => guard,
        Err(e) => {
            eprintln!("korapy-tui: cannot take the terminal: {e}");
            std::process::exit(4);
        }
    };
    let (tx, rx): (std::sync::mpsc::Sender<Event>, Receiver<Event>) = mpsc::channel();
    let _ticker = spawn_ticker(tx.clone());

    let mut app = App {
        footer: Some(Footer::Waiting {
            addr: client.addr().to_string(),
        }),
        ..Default::default()
    };
    poll_once(&client, &mut app, None);
    println!("{}", footer_line(&app, 0));

    if let Some(event) = rx.into_iter().next() {
        let effects = korapy_tui::app::update(&mut app, event);
        let _ = drain_effects(effects);
    }
}
