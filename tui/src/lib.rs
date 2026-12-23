//! korapy-tui: a read-only terminal dashboard for `korapy serve`.
//!
//! Version 1 polls `GET /v1/snapshot` and formats only what the
//! snapshot sends (docs/20). This crate holds the skeleton T1 owns:
//! the model, the loopback HTTP client, the pure app core, the key
//! table, theme/glyphs/words, layout stubs and the terminal guard.

pub mod agents_view;
pub mod answer_run;
pub mod app;
pub mod client;
pub mod clipboard;
pub mod constants;
pub mod drafts;
pub mod glyphs;
pub mod home;
pub mod keys;
pub mod layout;
pub mod ledger;
pub mod limits;
pub mod logtab;
pub mod model;
pub mod peek;
pub mod popup;
pub mod render;
pub mod search;
pub mod snapshot_run;
pub mod statusbar;
pub mod table;
pub mod terminal;
pub mod theme;
pub mod words;
