//! The snapshot types: the single place the wire shape is named.
//!
//! One struct per document section, deserialized with serde. Every
//! pane takes the typed model, never raw JSON. Degraded shapes are
//! part of the contract: each section in `ERROR_SECTIONS` may arrive
//! as exactly `{"error": ...}` and deserializes as that variant,
//! never as a parse failure. Panel sections (`attention`, `plan`,
//! `github`, `holds`, `limits`) never error: they read their own
//! state instead. Unknown fields are ignored; missing fields read
//! as absent and render as the no-reading wording.

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

/// A section that may arrive as the server's bare failure body.
///
/// The wire shape is the bare body either way (a ready document or
/// exactly `{"error": ...}`), so `Serialize` emits exactly what the
/// custom `Deserialize` below accepts.
#[derive(Debug, Clone, PartialEq)]
pub enum Section<T> {
    /// The ready shape.
    Data(T),
    /// Exactly `{"error": ...}`: the string detail when the body
    /// carries one, else no detail. Any value type reads as the
    /// error shape (never as a parse failure), exactly like the
    /// server's `is_error_section` and the web's `isErrorSection`;
    /// only a string body names a detail.
    Error { error: Option<String> },
}

impl<'de, T> Deserialize<'de> for Section<T>
where
    T: Deserialize<'de>,
{
    fn deserialize<D>(de: D) -> Result<Self, D::Error>
    where
        D: serde::Deserializer<'de>,
    {
        let value = serde_json::Value::deserialize(de)?;
        if let Some(obj) = value.as_object() {
            if obj.len() == 1 && obj.contains_key("error") {
                let detail = obj
                    .get("error")
                    .and_then(|v| v.as_str())
                    .map(str::to_string);
                return Ok(Section::Error { error: detail });
            }
        }
        T::deserialize(value)
            .map(Section::Data)
            .map_err(serde::de::Error::custom)
    }
}

impl<T> Serialize for Section<T>
where
    T: Serialize,
{
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: serde::Serializer,
    {
        match self {
            Section::Data(inner) => inner.serialize(serializer),
            Section::Error { error } => {
                use serde::ser::SerializeMap;
                let mut map = serializer.serialize_map(Some(1))?;
                map.serialize_entry("error", error)?;
                map.end()
            }
        }
    }
}

/// An integer-or-`unknown` age (`dashboard.agent_state` sends both).
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq)]
#[serde(untagged)]
pub enum IdleS {
    /// Seconds since the last output.
    Seconds(f64),
    /// The server sent the string `unknown`.
    Unknown(String),
}

/// A list that may read as the string `unknown` when its panel state
/// is unknown (the `attention` and `plan` unknown shapes).
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq)]
#[serde(untagged)]
pub enum ListOrUnknown<T> {
    /// The ready list.
    Items(Vec<T>),
    /// The panel has no reading: the string `unknown`.
    Unknown(String),
}

fn default_list_or_unknown<T>() -> Option<ListOrUnknown<T>> {
    None
}

/// A number that may read as the string `unknown` (or null) in
/// degraded panels: the pane shows the no-reading wording instead.
fn de_opt_f64<'de, D>(de: D) -> Result<Option<f64>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    use serde::de::{self, Visitor};
    struct V;
    impl<'de> Visitor<'de> for V {
        type Value = Option<f64>;
        fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
            f.write_str("a number, null, or the string unknown")
        }
        fn visit_none<E: de::Error>(self) -> Result<Option<f64>, E> {
            Ok(None)
        }
        fn visit_unit<E: de::Error>(self) -> Result<Option<f64>, E> {
            Ok(None)
        }
        fn visit_some<D2>(self, de: D2) -> Result<Option<f64>, D2::Error>
        where
            D2: serde::Deserializer<'de>,
        {
            de.deserialize_any(V)
        }
        fn visit_bool<E: de::Error>(self, _v: bool) -> Result<Option<f64>, E> {
            Ok(None)
        }
        fn visit_i64<E: de::Error>(self, v: i64) -> Result<Option<f64>, E> {
            Ok(Some(v as f64))
        }
        fn visit_u64<E: de::Error>(self, v: u64) -> Result<Option<f64>, E> {
            Ok(Some(v as f64))
        }
        fn visit_f64<E: de::Error>(self, v: f64) -> Result<Option<f64>, E> {
            Ok(Some(v))
        }
        fn visit_str<E: de::Error>(self, _v: &str) -> Result<Option<f64>, E> {
            Ok(None)
        }
        fn visit_string<E: de::Error>(self, _v: String) -> Result<Option<f64>, E> {
            Ok(None)
        }
    }
    de.deserialize_any(V)
}

/// An integer that may read as the string `unknown` (or null).
fn de_opt_i64<'de, D>(de: D) -> Result<Option<i64>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    use serde::de::{self, Visitor};
    struct V;
    impl<'de> Visitor<'de> for V {
        type Value = Option<i64>;
        fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
            f.write_str("an integer, null, or the string unknown")
        }
        fn visit_none<E: de::Error>(self) -> Result<Option<i64>, E> {
            Ok(None)
        }
        fn visit_unit<E: de::Error>(self) -> Result<Option<i64>, E> {
            Ok(None)
        }
        fn visit_some<D2>(self, de: D2) -> Result<Option<i64>, D2::Error>
        where
            D2: serde::Deserializer<'de>,
        {
            de.deserialize_any(V)
        }
        fn visit_bool<E: de::Error>(self, _v: bool) -> Result<Option<i64>, E> {
            Ok(None)
        }
        fn visit_i64<E: de::Error>(self, v: i64) -> Result<Option<i64>, E> {
            Ok(Some(v))
        }
        fn visit_u64<E: de::Error>(self, v: u64) -> Result<Option<i64>, E> {
            Ok(i64::try_from(v).ok())
        }
        fn visit_f64<E: de::Error>(self, v: f64) -> Result<Option<i64>, E> {
            Ok(Some(v as i64))
        }
        fn visit_str<E: de::Error>(self, _v: &str) -> Result<Option<i64>, E> {
            Ok(None)
        }
        fn visit_string<E: de::Error>(self, _v: String) -> Result<Option<i64>, E> {
            Ok(None)
        }
    }
    de.deserialize_any(V)
}

/// A bool that may read as the string `unknown` in degraded panels.
fn de_bool_or_unknown<'de, D>(de: D) -> Result<Option<bool>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    use serde::de::{self, Visitor};
    struct V;
    impl<'de> Visitor<'de> for V {
        type Value = Option<bool>;
        fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
            f.write_str("a bool or the string unknown")
        }
        fn visit_bool<E: de::Error>(self, v: bool) -> Result<Option<bool>, E> {
            Ok(Some(v))
        }
        fn visit_str<E: de::Error>(self, _v: &str) -> Result<Option<bool>, E> {
            Ok(None)
        }
        fn visit_string<E: de::Error>(self, _v: String) -> Result<Option<bool>, E> {
            Ok(None)
        }
        fn visit_none<E: de::Error>(self) -> Result<Option<bool>, E> {
            Ok(None)
        }
        fn visit_unit<E: de::Error>(self) -> Result<Option<bool>, E> {
            Ok(None)
        }
        fn visit_some<D2>(self, _de: D2) -> Result<Option<bool>, D2::Error>
        where
            D2: serde::Deserializer<'de>,
        {
            Ok(None)
        }
    }
    de.deserialize_any(V)
}

/// The fleet header: host, the snapshot's own `now`, and counts.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct FleetHeader {
    #[serde(default)]
    pub host: Option<String>,
    #[serde(default)]
    pub now: Option<f64>,
    /// The ops root the connected server serves from: senders scope
    /// their `korapy answer` and `korapy resume` calls to it with
    /// `--root`, so a send never depends on the TUI's own working
    /// directory. Absent on older servers (and when the server
    /// itself knows none), which send bare, as before.
    #[serde(default)]
    pub ops_root: Option<String>,
    #[serde(default)]
    pub agents_live: Option<u32>,
    #[serde(default)]
    pub agents_stale: Option<u32>,
    #[serde(default)]
    pub agents_finished: Option<u32>,
    #[serde(default, deserialize_with = "de_opt_i64")]
    pub tz_offset_s: Option<i64>,
    #[serde(default)]
    pub now_iso: Option<String>,
    #[serde(default)]
    pub stale_s: Option<f64>,
}

/// One agent row in snapshot order.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct AgentRow {
    #[serde(default)]
    pub id: Option<String>,
    #[serde(default)]
    pub project: Option<String>,
    #[serde(default)]
    pub repo: Option<String>,
    #[serde(default)]
    pub number: Option<u64>,
    #[serde(default)]
    pub runtime: Option<String>,
    #[serde(default)]
    pub role: Option<String>,
    #[serde(default)]
    pub profile: Option<String>,
    #[serde(default)]
    pub model: Option<String>,
    #[serde(default)]
    pub title: Option<String>,
    #[serde(default)]
    pub state: Option<String>,
    #[serde(default)]
    pub derived: Option<String>,
    #[serde(default)]
    pub idle_s: Option<IdleS>,
    #[serde(default)]
    pub doing: Option<String>,
    /// The screen-safe phrase (new in schema 13): the tool or verb
    /// plus a basename, never a path or a credential. The web list,
    /// the web agent pane and the text snapshot all read this;
    /// nothing renders `doing` raw.
    #[serde(default)]
    pub activity: Option<String>,
    /// Who started the agent (new in schema 13): `loop`,
    /// `coordinator` or `hand`. Absent when the entry predates the
    /// record, so absent always means unknown.
    #[serde(default)]
    pub started_by: Option<String>,
    #[serde(default)]
    pub command: Option<String>,
    #[serde(default, deserialize_with = "de_opt_f64")]
    pub command_age_s: Option<f64>,
    #[serde(default, deserialize_with = "de_opt_f64")]
    pub started_at: Option<f64>,
    #[serde(default, deserialize_with = "de_opt_f64")]
    pub last_seen: Option<f64>,
    #[serde(default)]
    pub note: Option<String>,
    /// The status word the server sends (new in schema 11, T0).
    /// Absent on schema 10 fixtures; panes show the derived word slot
    /// as no reading until the server sends it.
    #[serde(default)]
    pub status: Option<String>,
    /// The long-runner typical time in seconds (new in schema 13):
    /// null when no history and no usable unit limit judged the run.
    #[serde(default, deserialize_with = "de_opt_f64")]
    pub typical_s: Option<f64>,
    /// Whether the run has run unusually long (new in schema 13).
    /// Absent on older schemas.
    #[serde(default)]
    pub long: Option<bool>,
}

/// The needs-you verdict: counts and one plain sentence.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct Verdict {
    #[serde(default)]
    pub sentence: Option<String>,
    #[serde(default)]
    pub running: Option<u32>,
    #[serde(default)]
    pub waiting: Option<u32>,
    #[serde(default)]
    pub held: Option<u32>,
}

/// One decision option from the server's Options-block parse.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct DecisionOption {
    #[serde(default)]
    pub number: Option<i64>,
    #[serde(default)]
    pub text: Option<String>,
    #[serde(default)]
    pub recommended: Option<bool>,
}

/// One needs-you item in the order sent.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct NeedsYouItem {
    #[serde(default)]
    pub kind: Option<String>,
    #[serde(default)]
    pub project: Option<String>,
    #[serde(default, rename = "ref")]
    pub ref_: Option<String>,
    #[serde(default)]
    pub title: Option<String>,
    #[serde(default)]
    pub why: Option<String>,
    #[serde(default, rename = "do")]
    pub do_: Option<String>,
    #[serde(default)]
    pub since: Option<f64>,
    #[serde(default)]
    pub link: Option<String>,
    /// The ticket URL the server sends (the snapshot-fields
    /// addition): the forge address of the ticket, shown as
    /// `Ticket URL:` and yanked by `y`. Absent on older schemas;
    /// the dashboard route below it still reads.
    #[serde(default)]
    pub url: Option<String>,
    /// The parsed Options block on decision items, in block order;
    /// empty on label-sourced decisions and on every other kind.
    /// Absent on older schemas.
    #[serde(default)]
    pub options: Vec<DecisionOption>,
    /// Data problems the block carried (an extra recommended marker,
    /// options past the sixth): empty when the block parsed clean.
    #[serde(default)]
    pub options_problems: Vec<String>,
    /// The ticket's label names in row order (new in schema 14):
    /// the answer flow reads them for the risky-label confirm
    /// screen. Absent on older schemas.
    #[serde(default)]
    pub labels: Vec<String>,
}

/// The `needs_you` section: items plus the verdict.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct NeedsYou {
    #[serde(default)]
    pub items: Vec<NeedsYouItem>,
    #[serde(default)]
    pub verdict: Verdict,
}

/// One limits verdict chip.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct VerdictChip {
    #[serde(default)]
    pub tone: Option<String>,
    #[serde(default)]
    pub text: Option<String>,
}

/// One metered card: its `so_what` sentence plus card extras. The
/// provider card also carries the allowance tick (`low_pct`): the
/// meter the Limits pane draws reads the tick back from here. Other
/// cards send no denominator, so they read as `None` and render
/// their sentence only, never an invented number.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct LimitCard {
    #[serde(default)]
    pub so_what: Option<String>,
    #[serde(default)]
    pub low_pct: Option<f64>,
}

/// One provider window's used share: the sent percent behind the
/// provider meter. A missing or unreadable share reads as no
/// reading, never a guessed zero.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct QuotaWindow {
    #[serde(default, deserialize_with = "de_opt_f64")]
    pub used_pct: Option<f64>,
}

/// One provider's windows: a map when the reader ran, null when
/// the read failed. Null reads as no windows (a null window entry
/// reads as no reading for that window), so one failing reader
/// never breaks the whole snapshot decode; the provider still lists
/// with its state and staleness, and the Limits card carries the
/// server's failure note.
fn de_quota_windows<'de, D>(de: D) -> Result<BTreeMap<String, QuotaWindow>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    let opt: Option<BTreeMap<String, Option<QuotaWindow>>> = Option::deserialize(de)?;
    Ok(opt
        .unwrap_or_default()
        .into_iter()
        .filter_map(|(window, reading)| reading.map(|reading| (window, reading)))
        .collect())
}

/// One provider's allowance state and windows, as the server sends
/// them. The meter tones only from this `state` (`low` and
/// `exhausted` name a tone); the TUI keeps no threshold of its own.
/// `stale` marks a reading too old to trust (the web's `old data`
/// mark); a missing flag reads as fresh. The failure note rides
/// beside the windows: `stale_reason` (the server's reason word,
/// `reader failed` when a read fails), `error` (the recorded failure
/// text) and `read_failed` (the recorded-failure flag), so a failed
/// reader names its cause on the Limits table instead of vanishing.
/// A null-versus-map audit of the sibling fields: `providers` is
/// always a map (the builder builds the dict), `state`,
/// `stale_reason` and `error` are strings or null (plain `Option`
/// reads both), `read_failed` is a bool when sent (a missing flag
/// reads as no recorded failure), and window `used_pct` reads
/// through `de_opt_f64`. The server's `mark` (the stored reactive
/// mark, a dict or null), `read_at`, `reader`, `source` and
/// `error_trimmed` are not modeled: like every other unread field
/// they are ignored, so null and missing both read fine.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct QuotaProvider {
    #[serde(default)]
    pub state: Option<String>,
    #[serde(default, deserialize_with = "de_quota_windows")]
    pub windows: BTreeMap<String, QuotaWindow>,
    #[serde(default)]
    pub stale: Option<bool>,
    #[serde(default)]
    pub stale_reason: Option<String>,
    #[serde(default)]
    pub error: Option<String>,
    #[serde(default)]
    pub read_failed: Option<bool>,
}

/// The `quota` section: providers keyed by name in sorted order, so
/// the provider meters render deterministically.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct Quota {
    #[serde(default)]
    pub providers: BTreeMap<String, QuotaProvider>,
}

/// The `limits` panel: verdict chips plus one sentence per card.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct Limits {
    #[serde(default)]
    pub verdict: Vec<VerdictChip>,
    #[serde(default)]
    pub provider: LimitCard,
    #[serde(default)]
    pub github: LimitCard,
    #[serde(default)]
    pub slots: LimitCard,
    #[serde(default)]
    pub disk: LimitCard,
}

/// The loop record inside `holds`.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct LoopState {
    #[serde(default, deserialize_with = "de_bool_or_unknown")]
    pub paused: Option<bool>,
    #[serde(default, deserialize_with = "de_bool_or_unknown")]
    pub frozen: Option<bool>,
    #[serde(default)]
    pub reason: Option<String>,
    #[serde(default, deserialize_with = "de_opt_f64")]
    pub since: Option<f64>,
    #[serde(default)]
    pub pause_kind: Option<String>,
}

/// The `holds` panel: the held rows, or the string `unknown` while
/// the holds inputs are uncollected (never a section error), so the
/// ready-or-unknown shape mirrors the attention panel above. The
/// one reader for a held reason goes through `held_rows`, never the
/// raw field.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct Holds {
    #[serde(default, rename = "loop")]
    pub loop_state: LoopState,
    #[serde(default)]
    pub tickets: Option<ListOrUnknown<serde_json::Value>>,
    #[serde(default)]
    pub area_locks: Option<ListOrUnknown<serde_json::Value>>,
}

impl Holds {
    /// The held rows when collected: the ready list, else no rows.
    /// An uncollected panel (`unknown`) or an absent one lists no
    /// holds, so the Log tab reads no hold reason instead of failing.
    pub fn held_rows(&self) -> &[serde_json::Value] {
        match self.tickets.as_ref() {
            Some(ListOrUnknown::Items(rows)) => rows,
            _ => &[],
        }
    }
}

/// One planned start inside `plan.next`.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct PlanNext {
    #[serde(default)]
    pub what: Option<String>,
    #[serde(default)]
    pub ticket: Option<String>,
    #[serde(default)]
    pub waits: Option<String>,
    #[serde(default)]
    pub count: Option<u32>,
}

/// The `plan` panel: `ready` lists, or `unknown` strings.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct Plan {
    #[serde(default)]
    pub state: Option<String>,
    #[serde(default, deserialize_with = "de_list_or_unknown")]
    pub next: Option<ListOrUnknown<PlanNext>>,
    #[serde(default, deserialize_with = "de_list_or_unknown")]
    pub waits: Option<ListOrUnknown<String>>,
    #[serde(default, deserialize_with = "de_opt_f64")]
    pub next_pass_in_s: Option<f64>,
    /// The starts left under the daily cap: a count when the drive
    /// section names one, null when the cap is off, the string
    /// `unknown` while the drive section is missing, so the lenient
    /// integer reader owns it like the handled count above.
    #[serde(default, deserialize_with = "de_opt_i64")]
    pub starts_remaining: Option<i64>,
}

fn de_list_or_unknown<'de, D, T>(de: D) -> Result<Option<ListOrUnknown<T>>, D::Error>
where
    D: serde::Deserializer<'de>,
    T: Deserialize<'de>,
{
    let opt: Option<ListOrUnknown<T>> = Option::deserialize(de)?;
    Ok(opt)
}

/// The `attention` panel: ready lists, or `unknown` strings.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct Attention {
    #[serde(default)]
    pub state: Option<String>,
    #[serde(default)]
    pub needs_decision: Option<ListOrUnknown<serde_json::Value>>,
    #[serde(default)]
    pub ready_to_merge: Option<ListOrUnknown<serde_json::Value>>,
    #[serde(default)]
    pub research: Option<ListOrUnknown<serde_json::Value>>,
    /// The rows the coordinator owns: a count when collected, the
    /// string `unknown` beside healthy rows while uncollected, so
    /// the lenient integer reader owns it like the header offset.
    #[serde(default, deserialize_with = "de_opt_i64")]
    pub coordinator_handled: Option<i64>,
    #[serde(default)]
    pub doctor_failing: Option<ListOrUnknown<serde_json::Value>>,
    #[serde(default)]
    pub held_attention: Option<ListOrUnknown<serde_json::Value>>,
    /// The stale merge refusals (schema 16): one row per PR refused
    /// longer than the configured window, or the string `unknown`
    /// while the record has no reading. Named here so the wire
    /// shape stays declared in the one place that owns it; Home
    /// lists these rows under Needs you (`merge_refusals_heading`
    /// plus one ledger row per refusal).
    #[serde(default)]
    pub merge_refusals: Option<ListOrUnknown<serde_json::Value>>,
    /// The gave-up ships (schema 17): one row per ticket branch whose
    /// suite failed twice, or the string `unknown` while the record
    /// has no reading. Named here so the wire shape stays declared
    /// in the one place that owns it; no pane formats these rows yet.
    #[serde(default)]
    pub ship_gave_up: Option<ListOrUnknown<serde_json::Value>>,
    /// The UI-waiting tickets (schema 18): one row per `tui`-scoped
    /// ticket whose latest approving review head has no UI approval,
    /// or the string `unknown` while the record has no reading.
    /// Named here so the wire shape stays declared in the one place
    /// that owns it; no pane formats these rows yet.
    #[serde(default)]
    pub ui_reviews: Option<ListOrUnknown<serde_json::Value>>,
    #[serde(default)]
    pub items: Option<ListOrUnknown<serde_json::Value>>,
}

/// The whole snapshot: every section Home formats.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct Snapshot {
    #[serde(default)]
    pub schema_version: u32,
    #[serde(default)]
    pub fleet_header: Option<FleetHeader>,
    #[serde(default)]
    pub agents: Option<Section<Vec<AgentRow>>>,
    #[serde(default)]
    pub quota: Option<Section<Quota>>,
    #[serde(default)]
    pub capacity: Option<Section<serde_json::Value>>,
    #[serde(default)]
    pub resources: Option<Section<serde_json::Value>>,
    #[serde(default)]
    pub disk: Option<Section<serde_json::Value>>,
    #[serde(default)]
    pub drive: Option<Section<serde_json::Value>>,
    #[serde(default)]
    pub tickets: Option<Section<serde_json::Value>>,
    /// The pipeline counts (schema 12): the stage totals plus the
    /// per-project counts, computed once on the server. Absent on
    /// older schemas; the error variant when the tickets rows never
    /// built.
    #[serde(default)]
    pub pipeline: Option<Section<serde_json::Value>>,
    #[serde(default)]
    pub projects: Option<Section<serde_json::Value>>,
    #[serde(default)]
    pub needs_you: Option<Section<NeedsYou>>,
    #[serde(default)]
    pub attention: Option<Attention>,
    #[serde(default)]
    pub plan: Option<Plan>,
    #[serde(default)]
    pub github: Option<serde_json::Value>,
    #[serde(default)]
    pub holds: Option<Holds>,
    #[serde(default)]
    pub limits: Option<Limits>,
    /// The role and status counts (new in schema 13): the tallies
    /// the server computed once over the agent rows. Panes read
    /// this field instead of counting rows. The error variant when
    /// the agents rows never built.
    #[serde(default)]
    pub agents_summary: Option<Section<serde_json::Value>>,
    #[serde(default)]
    pub peek: Option<serde_json::Value>,
}

impl Snapshot {
    /// Whether the named section arrived as `{"error": ...}`.
    /// Covers every member of `ERROR_SECTIONS`; panel sections
    /// never error, so any other name reads false.
    pub fn section_is_error(&self, name: &str) -> bool {
        match name {
            "agents" => matches!(self.agents, Some(Section::Error { .. })),
            "quota" => matches!(self.quota, Some(Section::Error { .. })),
            "capacity" => matches!(self.capacity, Some(Section::Error { .. })),
            "resources" => matches!(self.resources, Some(Section::Error { .. })),
            "disk" => matches!(self.disk, Some(Section::Error { .. })),
            "drive" => matches!(self.drive, Some(Section::Error { .. })),
            "tickets" => matches!(self.tickets, Some(Section::Error { .. })),
            "agents_summary" => matches!(self.agents_summary, Some(Section::Error { .. })),
            "pipeline" => matches!(self.pipeline, Some(Section::Error { .. })),
            "projects" => matches!(self.projects, Some(Section::Error { .. })),
            "needs_you" => matches!(self.needs_you, Some(Section::Error { .. })),
            _ => false,
        }
    }

    /// The `github` panel's bare failure body, when it carries one:
    /// the string detail when the body names one, else no detail.
    /// Panel sections never error, so `github` has no `Error`
    /// variant; the web still checks it for an `{"error"}` body, and
    /// this mirrors that untyped check (any value type counts,
    /// exactly like the web's `isErrorSection`). The one reader for
    /// this fact: `github_is_error` and the Limits card note both go
    /// through it.
    pub fn github_error_detail(&self) -> Option<Option<String>> {
        match self.github.as_ref() {
            Some(value) => value.as_object().and_then(|body| {
                if body.len() == 1 && body.contains_key("error") {
                    Some(
                        body.get("error")
                            .and_then(|error| error.as_str())
                            .map(str::to_string),
                    )
                } else {
                    None
                }
            }),
            None => None,
        }
    }

    /// Whether the `github` panel carries the server's bare failure
    /// body (any value type counts).
    pub fn github_is_error(&self) -> bool {
        self.github_error_detail().is_some()
    }
}

/// The version document from `GET /v1/version`.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq)]
pub struct VersionDoc {
    pub api: u32,
    pub schema_version: u32,
}

/// One peek line: the local-offset stamp, the entry kind (`says`,
/// a tool name, `result`, `error`, or `unknown` for a diagnosed
/// unparseable record), one capped line, and whether the row opens
/// its session record. The serve side marks the first row of every
/// record (a result's `-> tool | outcome` summary, a lone `says`
/// line); the pane folds continuation rows under their head instead
/// of re-inferring the boundary from the text. Older servers send no
/// kind: it defaults to empty and the pane reads it as `says`. A row
/// without a mark opens its own entry, like the serve side's
/// `peek.normalize_line`, so a mark-less document never folds two
/// records into one through the compat path; the serve side always
/// marks every row, so the default only governs hand-built documents
/// and older servers. The default is behavior-neutral for
/// non-folding kinds (every `says` line is its own entry either
/// way); only `result`/`error` folds change, toward splitting, which
/// matches the old text-prefix behavior for summaries.
fn default_head() -> bool {
    true
}

#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct PeekLine {
    #[serde(default)]
    pub at: String,
    #[serde(default)]
    pub kind: String,
    #[serde(default)]
    pub text: String,
    #[serde(default = "default_head")]
    pub head: bool,
}

/// The peek document from `GET /v1/peek`.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct PeekDoc {
    #[serde(default)]
    pub state: String,
    #[serde(default)]
    pub lines: Vec<PeekLine>,
    #[serde(default)]
    pub truncated: bool,
}

/// The peek route wraps the body under `peek`.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq)]
pub struct PeekResponse {
    pub peek: PeekDoc,
}

/// One timeline step from `GET /v1/timeline`: the server step id,
/// its state word, the detail text and the real times (`at`/`until`,
/// `approx` when approximate, `count` for the `fixes` main row).
/// Unknown fields are ignored; absent fields read as unknown.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct TimelineStep {
    #[serde(default, rename = "key", alias = "step")]
    pub step: String,
    #[serde(default)]
    pub state: String,
    #[serde(default)]
    pub detail: String,
    #[serde(default)]
    pub at: Option<f64>,
    #[serde(default)]
    pub until: Option<f64>,
    #[serde(default)]
    pub approx: bool,
    #[serde(default)]
    pub count: Option<i64>,
}

/// One folded timeline event: repeats arrive folded with a count.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct TimelineEvent {
    #[serde(default)]
    pub at: Option<f64>,
    #[serde(default)]
    pub kind: String,
    #[serde(default)]
    pub text: String,
    #[serde(default)]
    pub count: Option<i64>,
}

/// The timeline document from `GET /v1/timeline`: the ticket's
/// twelve progress steps with real times, folded events and the
/// `truncated` mark. The Log tab maps its steps and events instead
/// of the snapshot ladder while it answers.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Default)]
pub struct TimelineDoc {
    #[serde(default)]
    pub schema: u32,
    #[serde(default, rename = "ref")]
    pub ref_: String,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub as_of: f64,
    #[serde(default)]
    pub steps: Vec<TimelineStep>,
    #[serde(default)]
    pub events: Vec<TimelineEvent>,
    #[serde(default)]
    pub truncated: bool,
}

/// The timeline route answers the document bare (`build_timeline`'s
/// `{schema, ref, title, as_of, steps, events, truncated}`), so the
/// client parses the body straight into [`TimelineDoc`].
#[allow(dead_code)]
fn _assert_default_list_helper() {
    let _ = default_list_or_unknown::<String>;
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::constants::BUILT_SCHEMA_VERSION;
    use std::path::PathBuf;

    fn repo_root() -> PathBuf {
        PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .to_path_buf()
    }

    fn fixture_text() -> String {
        std::fs::read_to_string(repo_root().join("docs/assets/dashboard-fixture.json"))
            .expect("fixture reads")
    }

    #[test]
    fn the_fixture_deserializes_with_every_pane_fact_intact() {
        let doc: Snapshot = serde_json::from_str(&fixture_text()).expect("fixture deserializes");
        assert_eq!(doc.schema_version, BUILT_SCHEMA_VERSION);
        let header = doc.fleet_header.as_ref().expect("fleet_header present");
        assert_eq!(header.host.as_deref(), Some("host-1"));
        let agents = match doc.agents.as_ref().expect("agents present") {
            Section::Data(rows) => rows.clone(),
            Section::Error { .. } => panic!("agents must not error on the fixture"),
        };
        assert_eq!(agents.len(), 5);
        assert_eq!(agents[0].id.as_deref(), Some("agent-a9"));
        let needs = match doc.needs_you.as_ref().expect("needs_you present") {
            Section::Data(n) => n.clone(),
            Section::Error { .. } => panic!("needs_you must not error on the fixture"),
        };
        assert_eq!(needs.items.len(), 7);
        assert!(needs
            .verdict
            .sentence
            .as_deref()
            .unwrap_or("")
            .contains("need you"));
        let limits = doc.limits.as_ref().expect("limits present");
        assert_eq!(limits.verdict.len(), 3);
        assert!(limits.provider.so_what.is_some());
        let holds = doc.holds.as_ref().expect("holds present");
        assert_eq!(holds.loop_state.paused, Some(false));
        let plan = doc.plan.as_ref().expect("plan present");
        assert_eq!(plan.state.as_deref(), Some("ready"));
        let attention = doc.attention.as_ref().expect("attention present");
        assert_eq!(attention.state.as_deref(), Some("ready"));
        assert!(matches!(
            attention.merge_refusals,
            Some(ListOrUnknown::Items(ref rows)) if rows.is_empty()
        ));
    }

    #[test]
    fn schema_thirteen_row_fields_land_on_the_row() {
        let doc: Snapshot = serde_json::from_str(&fixture_text()).expect("fixture deserializes");
        let agents = match doc.agents.as_ref().expect("agents present") {
            Section::Data(rows) => rows.clone(),
            Section::Error { .. } => panic!("agents must not error on the fixture"),
        };
        assert_eq!(agents[0].activity.as_deref(), Some("waiting on checks"));
        assert_eq!(agents[0].started_by.as_deref(), Some("loop"));
        assert_eq!(agents[0].typical_s, None);
        assert_eq!(agents[0].long, Some(false));
        assert_eq!(agents[1].started_by.as_deref(), Some("hand"));
        assert_eq!(agents[2].started_by.as_deref(), Some("coordinator"));
        // The last fixture row predates the starter record: absent
        // reads as unknown, never as a guessed word.
        assert_eq!(agents[4].started_by, None);
        let summary = match doc.agents_summary.as_ref().expect("agents_summary present") {
            Section::Data(value) => value.clone(),
            Section::Error { .. } => panic!("agents_summary must not error on the fixture"),
        };
        assert_eq!(summary["by_role"]["worker"], serde_json::json!(2));
        assert_eq!(summary["by_role"]["reviewer"], serde_json::json!(1));
        assert_eq!(summary["by_status"]["running"], serde_json::json!(2));
        assert_eq!(summary["by_status"]["lost"], serde_json::json!(1));
    }

    #[test]
    fn an_agents_summary_error_reads_as_that_variant() {
        let mut value: serde_json::Value =
            serde_json::from_str(&fixture_text()).expect("fixture parses");
        value["agents_summary"] = serde_json::json!({"error": "boom"});
        let doc: Snapshot = serde_json::from_value(value).expect("error shape parses");
        assert!(doc.section_is_error("agents_summary"));
        let plain: Snapshot = serde_json::from_str(&fixture_text()).expect("fixture parses");
        assert!(!plain.section_is_error("agents_summary"));
    }

    #[test]
    fn unknown_fields_are_ignored() {
        let mut value: serde_json::Value =
            serde_json::from_str(&fixture_text()).expect("fixture parses");
        value["brand_new_section"] = serde_json::json!({"hello": 1});
        if let Some(agent) = value["agents"].as_array().and_then(|a| a.first()).cloned() {
            let mut agent = agent;
            agent["future_word"] = serde_json::json!("from a newer server");
            value["agents"].as_array_mut().unwrap()[0] = agent;
        }
        let doc: Snapshot = serde_json::from_value(value).expect("unknown fields are ignored");
        assert_eq!(doc.schema_version, BUILT_SCHEMA_VERSION);
    }

    #[test]
    fn a_missing_section_reads_as_no_reading() {
        let mut value: serde_json::Value =
            serde_json::from_str(&fixture_text()).expect("fixture parses");
        value.as_object_mut().unwrap().remove("limits");
        value.as_object_mut().unwrap().remove("plan");
        let doc: Snapshot = serde_json::from_value(value).expect("missing reads absent");
        assert!(doc.limits.is_none());
        assert!(doc.plan.is_none());
    }

    #[test]
    fn an_error_section_deserializes_as_that_variant() {
        for section in [
            "agents",
            "quota",
            "capacity",
            "resources",
            "disk",
            "drive",
            "tickets",
            "pipeline",
            "projects",
            "needs_you",
        ] {
            let mut value: serde_json::Value =
                serde_json::from_str(&fixture_text()).expect("fixture parses");
            value[section] = serde_json::json!({"error": "boom"});
            let doc: Snapshot = serde_json::from_value(value).expect("error shape parses");
            assert!(
                doc.section_is_error(section),
                "{section} must read as its error variant"
            );
        }
        let plain: Snapshot = serde_json::from_str(&fixture_text()).expect("fixture parses");
        assert!(!plain.section_is_error("agents"));
        assert!(!plain.section_is_error("limits"));
    }

    #[test]
    fn a_non_string_error_body_reads_as_the_error_shape_with_no_detail() {
        // The web's `isErrorSection` counts any `{"error": ...}` body;
        // only a string body names a detail, and a non-string body
        // must never fail the whole snapshot parse.
        for body in [
            serde_json::json!({"error": 500}),
            serde_json::json!({"error": null}),
            serde_json::json!({"error": {"code": 500}}),
            serde_json::json!({"error": ["boom"]}),
        ] {
            let mut value: serde_json::Value =
                serde_json::from_str(&fixture_text()).expect("fixture parses");
            value["agents"] = body;
            let doc: Snapshot = serde_json::from_value(value).expect("non-string error parses");
            assert!(
                doc.section_is_error("agents"),
                "non-string error reads as the error variant"
            );
            assert_eq!(
                doc.agents,
                Some(Section::Error { error: None }),
                "a non-string body names no detail"
            );
        }
        let mut value: serde_json::Value =
            serde_json::from_str(&fixture_text()).expect("fixture parses");
        value["agents"] = serde_json::json!({"error": "boom"});
        let doc: Snapshot = serde_json::from_value(value).expect("string error parses");
        assert_eq!(
            doc.agents,
            Some(Section::Error {
                error: Some("boom".to_string())
            }),
            "a string body still names its detail"
        );
    }

    #[test]
    fn github_error_detail_names_the_body_once_for_every_reader() {
        let plain: Snapshot = serde_json::from_str(&fixture_text()).expect("fixture parses");
        assert_eq!(plain.github_error_detail(), None);
        assert!(!plain.github_is_error());
        let mut value: serde_json::Value =
            serde_json::from_str(&fixture_text()).expect("fixture parses");
        value["github"] = serde_json::json!({"error": "boom"});
        let doc: Snapshot = serde_json::from_value(value).expect("string error parses");
        assert_eq!(doc.github_error_detail(), Some(Some("boom".to_string())));
        assert!(doc.github_is_error());
        let mut value: serde_json::Value =
            serde_json::from_str(&fixture_text()).expect("fixture parses");
        value["github"] = serde_json::json!({"error": 500});
        let doc: Snapshot = serde_json::from_value(value).expect("non-string error parses");
        assert_eq!(doc.github_error_detail(), Some(None));
        assert!(doc.github_is_error());
    }

    #[test]
    fn attention_and_plan_read_their_unknown_string_shapes() {
        let attention: Attention = serde_json::from_value(serde_json::json!({
            "state": "unknown",
            "needs_decision": "unknown",
            "ready_to_merge": "unknown",
            "research": "unknown",
            "coordinator_handled": 0,
            "doctor_failing": "unknown",
            "held_attention": "unknown",
            "merge_refusals": "unknown",
            "ship_gave_up": "unknown",
            "ui_reviews": "unknown",
            "items": "unknown",
        }))
        .expect("attention unknown parses");
        assert!(matches!(
            attention.needs_decision,
            Some(ListOrUnknown::Unknown(_))
        ));
        assert!(matches!(
            attention.merge_refusals,
            Some(ListOrUnknown::Unknown(_))
        ));
        let plan: Plan = serde_json::from_value(serde_json::json!({
            "state": "unknown",
            "next": "unknown",
            "waits": "unknown",
        }))
        .expect("plan unknown parses");
        assert!(matches!(plan.next, Some(ListOrUnknown::Unknown(_))));
    }

    #[test]
    fn idle_s_reads_an_integer_or_unknown() {
        let seconds: IdleS = serde_json::from_value(serde_json::json!(1000)).unwrap();
        assert!(matches!(seconds, IdleS::Seconds(_)));
        let unknown: IdleS = serde_json::from_value(serde_json::json!("unknown")).unwrap();
        assert!(matches!(unknown, IdleS::Unknown(_)));
        let row: AgentRow =
            serde_json::from_value(serde_json::json!({"id": "a", "idle_s": "unknown"})).unwrap();
        assert!(matches!(row.idle_s, Some(IdleS::Unknown(_))));
    }

    #[test]
    fn degraded_live_shapes_read_as_no_reading() {
        let doc: Snapshot = serde_json::from_value(serde_json::json!({
            "schema_version": 10,
            "fleet_header": {"host": "host-1", "now": 1.0, "tz_offset_s": "unknown"},
            "holds": {"loop": {
                "paused": "unknown", "frozen": "unknown", "reason": "unknown",
                "since": "unknown", "pause_kind": "unknown",
            }, "tickets": [], "area_locks": []},
            "plan": {"state": "error", "next": [], "waits": [],
                     "next_pass_in_s": null, "starts_remaining": 0},
            "limits": {"verdict": [], "slots": {"so_what": null}},
        }))
        .expect("live degraded shapes parse");
        assert_eq!(doc.holds.unwrap().loop_state.paused, None);
        assert_eq!(doc.fleet_header.unwrap().tz_offset_s, None);
    }

    #[test]
    fn peek_states_parse() {
        let ready: PeekResponse = serde_json::from_value(serde_json::json!({
            "peek": {"state": "ready", "lines": [{"at": "t", "text": "x"}], "truncated": false}
        }))
        .unwrap();
        assert_eq!(ready.peek.state, "ready");
        let missing: PeekResponse = serde_json::from_value(serde_json::json!({
            "peek": {"state": "not-available", "lines": [], "truncated": false}
        }))
        .unwrap();
        assert_eq!(missing.peek.state, "not-available");
    }

    #[test]
    fn a_section_serializes_as_the_bare_body_it_deserializes_from() {
        // `serde_json::to_value` must emit the bare document (never
        // a wrapper) for the ready shape, and the bare
        // `{"error": ...}` body for the error shape.
        let rows = vec![AgentRow {
            id: Some("agent-a9".to_string()),
            ..Default::default()
        }];
        let data: Section<Vec<AgentRow>> = Section::Data(rows);
        let value = serde_json::to_value(&data).unwrap();
        assert!(
            value.is_array(),
            "the ready shape serializes bare, got {value}"
        );
        assert_eq!(
            serde_json::from_value::<Section<Vec<AgentRow>>>(value).unwrap(),
            data,
            "the ready shape reads back as the same section"
        );
        let named: Section<Vec<AgentRow>> = Section::Error {
            error: Some("boom".to_string()),
        };
        assert_eq!(
            serde_json::to_value(&named).unwrap(),
            serde_json::json!({"error": "boom"}),
            "the named error serializes bare"
        );
        let unnamed: Section<Vec<AgentRow>> = Section::Error { error: None };
        let back: Section<Vec<AgentRow>> =
            serde_json::from_value(serde_json::to_value(&unnamed).unwrap())
                .expect("the unnamed error reads back");
        assert_eq!(back, Section::Error { error: None });
    }

    #[test]
    fn a_timeline_doc_reads_the_server_key_shape() {
        // The server sends `key` (`timeline._step`); `step` stays
        // as an alias for old saved copies only.
        let doc: TimelineDoc = serde_json::from_value(serde_json::json!({
            "schema": 1,
            "ref": "repo-a#42",
            "title": "Review the dashboard patch",
            "as_of": 1_794_091_436.0,
            "steps": [
                {"key": "filed", "state": "done", "detail": "open"},
                {"step": "ready", "state": "done", "detail": "no wait"},
            ],
            "events": [],
            "truncated": false,
        }))
        .expect("both key and step read");
        assert_eq!(doc.steps[0].step, "filed");
        assert_eq!(doc.steps[1].step, "ready");
        let value = serde_json::to_value(&doc).expect("timeline serializes");
        assert_eq!(value["steps"][0]["key"], "filed");
    }

    #[test]
    fn a_missing_head_mark_opens_its_own_entry() {
        // Ticket 1927: a row without a `head` mark (an older server,
        // or a hand-built doc) opens its own entry, like the serve
        // side's `normalize_line`, so two same-stamp `result` records
        // never fold into one through the compat path.
        let line: PeekLine = serde_json::from_value(serde_json::json!({
            "at": "t",
            "kind": "result",
            "text": "-> bash | success",
        }))
        .expect("a mark-less row reads");
        assert!(line.head, "a missing mark opens its own entry");
        let doc: PeekDoc = serde_json::from_value(serde_json::json!({
            "state": "ready",
            "lines": [
                {"at": "t", "kind": "result", "text": "-> bash | success"},
                {"at": "t", "kind": "result", "text": "-> edit | success"},
            ],
            "truncated": false,
        }))
        .expect("a mark-less document reads");
        assert!(
            doc.lines.iter().all(|line| line.head),
            "every mark-less row opens its own entry, got {:?}",
            doc.lines
        );
    }

    #[test]
    fn unknown_holds_lists_decode_as_unknown_not_a_failure() {
        // The server sends `"tickets": "unknown"` and
        // `"area_locks": "unknown"` while the holds inputs are
        // uncollected; the whole snapshot must still decode.
        let doc: Snapshot = serde_json::from_value(serde_json::json!({
            "schema_version": 14,
            "holds": {"loop": {
                "paused": "unknown", "frozen": "unknown", "reason": "unknown",
                "since": "unknown", "pause_kind": "unknown",
            }, "tickets": "unknown", "area_locks": "unknown"},
        }))
        .expect("unknown holds lists decode");
        let holds = doc.holds.expect("holds present");
        assert!(
            matches!(holds.tickets, Some(ListOrUnknown::Unknown(_))),
            "unknown tickets read as unknown, got {:?}",
            holds.tickets
        );
        assert!(
            matches!(holds.area_locks, Some(ListOrUnknown::Unknown(_))),
            "unknown area locks read as unknown, got {:?}",
            holds.area_locks
        );
        assert!(holds.held_rows().is_empty(), "unknown holds list no rows");
    }

    #[test]
    fn unknown_panel_counts_decode_as_no_reading() {
        // The additive panels send counts as `"unknown"` while
        // their inputs are uncollected; they read as no reading,
        // never as a whole-snapshot parse failure.
        let doc: Snapshot = serde_json::from_value(serde_json::json!({
            "schema_version": 14,
            "attention": {
                "state": "unknown",
                "needs_decision": "unknown",
                "ready_to_merge": "unknown",
                "research": "unknown",
                "coordinator_handled": "unknown",
                "doctor_failing": "unknown",
                "held_attention": "unknown",
                "items": "unknown",
            },
            "plan": {
                "state": "unknown",
                "next": "unknown",
                "waits": "unknown",
                "next_pass_in_s": "unknown",
                "starts_remaining": "unknown",
            },
        }))
        .expect("unknown panel counts decode");
        assert_eq!(
            doc.attention
                .expect("attention present")
                .coordinator_handled,
            None,
            "unknown handled count reads as no reading"
        );
        assert_eq!(
            doc.plan.expect("plan present").starts_remaining,
            None,
            "unknown remaining count reads as no reading"
        );
    }

    #[test]
    fn a_snapshot_of_the_shape_the_server_sends_decodes() {
        // The live shape: 136 agent rows (ended and running agents,
        // worker and reviewer roles, ticketless rows), the additive
        // panels as `unknown`, a decision item carrying options,
        // problems and labels, and a stuck item carrying none of
        // those keys. Every section decodes and the row count
        // survives.
        let mut agents = Vec::new();
        for i in 0..136 {
            let status = if i % 3 == 2 { "lost" } else { "running" };
            let role = if i % 3 == 2 { "reviewer" } else { "worker" };
            if i % 9 == 8 {
                agents.push(
                    serde_json::json!({"id": format!("a{i}"), "status": status, "role": role}),
                );
            } else {
                agents.push(serde_json::json!({
                    "id": format!("a{i}"),
                    "project": format!("proj-{}", i % 5),
                    "repo": format!("repo-{}", i % 5),
                    "number": i + 1,
                    "runtime": "omp",
                    "role": role,
                    "profile": "p1",
                    "model": "m1",
                    "title": "t",
                    "state": "live",
                    "status": status,
                    "idle_s": 10,
                    "doing": "working",
                    "activity": "waiting on checks",
                    "started_by": "loop",
                    "started_at": 1_799_999_900.0,
                    "last_seen": 1_799_999_990.0,
                    "note": "n",
                    "typical_s": null,
                    "long": false,
                }));
            }
        }
        let doc: Snapshot = serde_json::from_value(serde_json::json!({
            "schema_version": 14,
            "fleet_header": {"host": "host-1", "now": 1_800_000_000.0,
                "agents_live": 91, "agents_stale": 0, "agents_finished": 45,
                "tz_offset_s": 0, "now_iso": "t", "stale_s": 600},
            "agents": agents,
            "agents_summary": {"by_role": {"worker": 91, "reviewer": 45},
                "by_status": {"running": 91, "lost": 45}, "long": 0},
            "quota": {"providers": {}},
            "capacity": {},
            "resources": {},
            "disk": {},
            "drive": {},
            "tickets": [],
            "pipeline": {},
            "projects": [],
            "needs_you": {"items": [
                {"kind": "decision", "project": "proj-1", "ref": "repo-1#7",
                 "title": "Pick one", "why": "An Options block asks for a decision: 2 options, one recommended.",
                 "do": "Answer on the ticket.", "since": null, "link": "#/t/repo-1/7",
                 "url": "https://example.com/t/7",
                 "options": [{"number": 1, "text": "yes", "recommended": true},
                             {"number": 2, "text": "no", "recommended": false}],
                 "options_problems": ["extra recommended marker"], "labels": ["needs-decision"]},
                {"kind": "stuck", "project": "proj-2", "ref": "repo-2#8",
                 "title": "Old", "why": "In 'review' for 2 h.", "do": "Open the ticket's timeline.",
                 "since": 1_799_990_000.0, "link": "#/t/repo-2/8", "url": ""},
            ], "verdict": {"sentence": "2 things need you.", "running": 91, "waiting": 0, "held": 0}},
            "attention": {"state": "unknown", "needs_decision": "unknown",
                "ready_to_merge": "unknown", "research": "unknown",
                "coordinator_handled": "unknown", "doctor_failing": "unknown",
                "held_attention": "unknown", "items": "unknown"},
            "plan": {"state": "unknown", "next": "unknown", "waits": "unknown",
                "next_pass_in_s": "unknown", "starts_remaining": "unknown"},
            "github": {"buckets": {"rest": null, "graphql": null},
                "read_at": null, "pacing": {"cooldown_remaining_s": 0.0, "limited": false}},
            "holds": {"loop": {
                "paused": "unknown", "frozen": "unknown", "reason": "unknown",
                "since": "unknown", "pause_kind": "unknown",
            }, "tickets": "unknown", "area_locks": "unknown"},
            "limits": {"verdict": [], "provider": {"so_what": "s", "low_pct": 90},
                "github": {"so_what": "g"}, "slots": {"so_what": "c"},
                "disk": {"so_what": "d"}},
        }))
        .expect("the server shape decodes");
        let rows = match doc.agents.as_ref().expect("agents present") {
            Section::Data(rows) => rows.clone(),
            Section::Error { .. } => panic!("agents must not error on the server shape"),
        };
        assert_eq!(rows.len(), 136, "every row survives the decode");
        assert!(
            rows.iter()
                .any(|row| row.role.as_deref() == Some("reviewer")),
            "reviewer rows survive"
        );
        assert!(
            rows.iter().any(|row| row.status.as_deref() == Some("lost")),
            "ended rows survive"
        );
        assert!(
            rows.iter().any(|row| row.repo.is_none()),
            "ticketless rows survive"
        );
        let needs = match doc.needs_you.as_ref().expect("needs_you present") {
            Section::Data(needs) => needs.clone(),
            Section::Error { .. } => panic!("needs_you must not error on the server shape"),
        };
        assert_eq!(needs.items.len(), 2, "every needs-you item survives");
        assert_eq!(
            needs.items[0].options.len(),
            2,
            "decision options survive, got {:?}",
            needs.items[0].options
        );
    }

    #[test]
    fn a_failed_quota_reader_with_null_windows_and_mark_decodes() {
        // The live shape when a quota reader fails: `windows` and
        // `mark` are null while the provider still carries its
        // state, staleness and failure note. Null windows read as no
        // windows (a null window entry reads as no reading), so one
        // failing reader never breaks the whole snapshot decode.
        let doc: Snapshot = serde_json::from_value(serde_json::json!({
            "schema_version": 14,
            "quota": {"now": 1_800_000_000.0, "providers": {
                "provider-a": {
                    "state": "ok",
                    "windows": null,
                    "read_at": 1_799_999_000.0,
                    "stale": true,
                    "stale_reason": "reader failed",
                    "mark": null,
                    "reader": "reader-a",
                    "error": "boom",
                    "source": "estimate",
                    "read_failed": true,
                    "error_trimmed": "boom",
                },
                "provider-b": {
                    "state": "low",
                    "windows": {
                        "daily": {"used_pct": 88.0, "resets_at": null},
                        "weekly": null,
                    },
                    "read_at": 1_799_999_990.0,
                    "stale": true,
                    "stale_reason": "too old",
                    "mark": null,
                    "reader": "reader-b",
                    "error": null,
                    "source": "estimate",
                    "read_failed": false,
                    "error_trimmed": "none",
                },
            }},
        }))
        .expect("a failed reader decodes");
        let quota = match doc.quota.as_ref().expect("quota present") {
            Section::Data(quota) => quota.clone(),
            Section::Error { .. } => panic!("quota must not error on a failed reader"),
        };
        let failed = quota
            .providers
            .get("provider-a")
            .expect("the failed provider stays listed");
        assert!(
            failed.windows.is_empty(),
            "null windows read as no windows, got {:?}",
            failed.windows
        );
        assert_eq!(failed.state.as_deref(), Some("ok"));
        assert_eq!(failed.stale, Some(true));
        let healthy = quota
            .providers
            .get("provider-b")
            .expect("the healthy provider stays listed");
        assert_eq!(
            healthy.windows.len(),
            1,
            "a null window entry reads as no reading, got {:?}",
            healthy.windows
        );
        assert_eq!(
            healthy.windows.get("daily").and_then(|w| w.used_pct),
            Some(88.0)
        );
    }

    #[test]
    fn a_failed_quota_reader_keeps_its_failure_note_fields() {
        // The failure note rides beside the null windows: the
        // recorded error text, the stale reason and the read-failed
        // flag all decode, so the Limits pane can name the failed
        // provider and its cause instead of dropping it silently.
        let doc: Snapshot = serde_json::from_value(serde_json::json!({
            "schema_version": 14,
            "quota": {"now": 1_800_000_000.0, "providers": {
                "provider-a": {
                    "state": "ok",
                    "windows": null,
                    "read_at": 1_799_999_000.0,
                    "stale": true,
                    "stale_reason": "reader failed",
                    "mark": null,
                    "reader": "reader-a",
                    "error": "boom",
                    "source": "estimate",
                    "read_failed": true,
                    "error_trimmed": "boom",
                },
            }},
        }))
        .expect("a failed reader decodes");
        let quota = match doc.quota.as_ref().expect("quota present") {
            Section::Data(quota) => quota.clone(),
            Section::Error { .. } => panic!("quota must not error on a failed reader"),
        };
        let failed = quota
            .providers
            .get("provider-a")
            .expect("the failed provider stays listed");
        assert_eq!(
            failed.stale_reason.as_deref(),
            Some("reader failed"),
            "the stale reason decodes, got {:?}",
            failed.stale_reason
        );
        assert_eq!(
            failed.error.as_deref(),
            Some("boom"),
            "the recorded failure text decodes, got {:?}",
            failed.error
        );
        assert_eq!(
            failed.read_failed,
            Some(true),
            "the read-failed flag decodes, got {:?}",
            failed.read_failed
        );
    }
    #[test]
    fn a_snapshot_value_round_trips_through_the_bare_shape() {
        // The fixture goes `Snapshot` to `Value` to `Snapshot` and
        // lands identical, error sections included.
        let mut value: serde_json::Value =
            serde_json::from_str(&fixture_text()).expect("fixture parses");
        value["drive"] = serde_json::json!({"error": "boom"});
        let doc: Snapshot = serde_json::from_value(value).expect("fixture deserializes");
        let back: Snapshot =
            serde_json::from_value(serde_json::to_value(&doc).expect("snapshot serializes"))
                .expect("the written shape reads back as a snapshot");
        assert_eq!(back, doc, "the body reads back as the same snapshot");
    }
}
