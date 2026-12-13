//! The loopback HTTP client: two fixed GET shapes, no runtime.
//!
//! A small HTTP/1.1 client over `TcpStream` for loopback only, plus
//! `serde_json` for the version, snapshot and peek documents. No
//! async runtime and no HTTP crate: the requests are fixed shapes,
//! the replies are JSON or the peek document, and there is no stream
//! to hold open. Connect and read timeouts bound every call and the
//! body is capped, since a failed poll must degrade, never hang.

use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::time::Duration;

use crate::model::{PeekDoc, PeekResponse, Snapshot, TimelineDoc, VersionDoc};

/// The body cap: the largest reply the client will read.
pub const BODY_CAP: usize = 512 * 1024;
/// Connect timeout in seconds for every call (`--connect-timeout-s`).
pub const CONNECT_TIMEOUT_S: u64 = 3;
/// Read timeout in seconds for every call (`--read-timeout-s`).
pub const READ_TIMEOUT_S: u64 = 5;
/// Read timeout for the timeline alone: the route builds the steps
/// from the journal and the check rollup, which outlasts the 5 s
/// snapshot budget on real tickets, so the Log tab waits longer
/// here (with the loading mark and the snapshot ladder meanwhile)
/// instead of falling back at once.
pub const TIMELINE_READ_TIMEOUT: Duration = Duration::from_secs(15);
/// Connect timeout for every call.
pub const CONNECT_TIMEOUT: Duration = Duration::from_secs(CONNECT_TIMEOUT_S);
/// Read timeout for every call.
pub const READ_TIMEOUT: Duration = Duration::from_secs(READ_TIMEOUT_S);

/// The raw answer to one GET: status, headers, capped body.
pub type RawResponse = (u16, Vec<(String, String)>, Vec<u8>);

/// Whole seconds for a read time, rounded up: a 2.5 s response reads
/// as 3 s, so the header shows its slow-read line past the 2 s bound
/// instead of truncating the fraction away.
pub fn ceil_secs(elapsed: Duration) -> u64 {
    elapsed.as_secs() + u64::from(elapsed.subsec_nanos() > 0)
}

/// What a snapshot fetch answered.
#[derive(Debug, Clone)]
pub enum SnapshotFetch {
    /// A fresh document, its new ETag (when the server sent one),
    /// and the whole-call read time in seconds for the slow-read line.
    Fresh {
        snapshot: Box<Snapshot>,
        etag: Option<String>,
        read_s: u64,
    },
    /// 304: the server says our copy is still current.
    NotModified,
}

/// What the client reports instead of panicking.
#[derive(Debug, Clone, PartialEq)]
pub enum ClientError {
    /// Connection refused, timed out or reset, a 5xx, or a reply
    /// with no parseable status line: the server never answered in
    /// a readable way. A bad status line stays down (not
    /// answered-but-unreadable): with no status the client cannot
    /// tell a 200 from garbage, so it cannot attribute the bytes to
    /// the server.
    Down(String),
    /// The server answered 200 but the TUI could not read its
    /// answer: an undecodable snapshot body, or a body past the
    /// read cap. The footer names the answered-but-unreadable
    /// sentence with the reason, never unreachable.
    BadSnapshot(String),
    /// The server answered TCP but the reply never arrived in time:
    /// the footer says slow with the elapsed time, never unreachable.
    Slow { elapsed_s: u64, detail: String },
    /// The server is up but has no build yet (503 warming): the
    /// footer keeps waiting instead of reading down.
    Warming,
    /// The server answered 401 (a non-loopback setup or a stray token).
    Unauthorized,
    /// The server answered 421 (non-loopback Host).
    Misdirected,
    /// The server answered 304 with no prior copy; retry without ETag.
    UnexpectedNotModified,
    /// The local fleet read failed: the `korapy snapshot --json`
    /// detail, folded through the same fetch path as the API
    /// answers so one transition owns every fleet result.
    Direct(String),
}

impl std::fmt::Display for ClientError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            ClientError::Down(msg) => write!(f, "cannot reach the server: {msg}"),
            ClientError::BadSnapshot(msg) => write!(
                f,
                "The server answered, but the TUI could not read its answer: {msg}"
            ),
            ClientError::Slow { elapsed_s, detail } => {
                write!(f, "slow server: {detail} (took {elapsed_s} s)")
            }
            ClientError::Warming => write!(f, "server warming up"),
            ClientError::Unauthorized => write!(f, "Wrong token: this server answered 401."),
            ClientError::Misdirected => write!(f, "server refused a non-loopback host (421)"),
            ClientError::UnexpectedNotModified => write!(f, "unexpected 304 with no ETag"),
            ClientError::Direct(detail) => write!(f, "snapshot read failed: {detail}"),
        }
    }
}

/// The host half of an `addr:port` pair, brackets stripped, so a
/// bracketed IPv6 loopback (`[::1]:8420`) reads as `::1` instead of
/// the bare `[` a first-colon split would keep.
fn host_part(addr: &str) -> &str {
    let host = addr.rsplit_once(':').map(|(h, _)| h).unwrap_or(addr);
    host.trim_matches(|c| c == '[' || c == ']')
}

/// Whether an `addr:port` pair names a loopback server (design
/// 2.1): `127.0.0.1`, `localhost` or `::1`, with any port.
fn is_loopback_addr(addr: &str) -> bool {
    matches!(host_part(addr), "127.0.0.1" | "localhost" | "::1")
}

/// The loopback client: an address plus timeouts.
#[derive(Debug, Clone)]
pub struct Client {
    addr: String,
    connect_timeout: Duration,
    read_timeout: Duration,
}

impl Client {
    /// Bind to a loopback address; refuse anything else at startup.
    /// A bare host with no port is a usage error too: every poll
    /// would fail to resolve it, so it fails fast here instead of
    /// degrading to `Down`.
    pub fn loopback(addr: &str) -> Result<Self, String> {
        if !is_loopback_addr(addr) {
            // A loopback host with no port is a usage error, not a
            // non-loopback refusal: it names this machine but no port.
            if addr.starts_with("[::1]") || matches!(addr, "127.0.0.1" | "localhost" | "::1") {
                return Err(format!("--addr must be host:port, got {addr:?}"));
            }
            return Err(format!("refusing non-loopback --addr {addr:?}"));
        }
        // An unbracketed IPv6 host with a port (`::1:8420`)
        // allowlists as `::1` but never resolves, so every poll
        // would degrade to `Down`: fail fast here and ask for the
        // bracketed `host:port` shape instead.
        if !addr.starts_with('[') && host_part(addr).contains(':') {
            return Err(format!(
                "--addr must be host:port (bracket IPv6 hosts), got {addr:?}"
            ));
        }
        let port_ok = addr
            .rsplit_once(':')
            .is_some_and(|(_, port)| port.parse::<u16>().is_ok());
        if !port_ok {
            return Err(format!("--addr must be host:port, got {addr:?}"));
        }
        Ok(Client {
            addr: addr.to_string(),
            connect_timeout: CONNECT_TIMEOUT,
            read_timeout: READ_TIMEOUT,
        })
    }

    /// The address this client talks to.
    pub fn addr(&self) -> &str {
        &self.addr
    }

    /// Override the flag timeouts: a test or a tuned operator call.
    pub fn with_timeouts(mut self, connect_timeout: Duration, read_timeout: Duration) -> Self {
        self.connect_timeout = connect_timeout;
        self.read_timeout = read_timeout;
        self
    }

    /// The connect timeout this call uses.
    pub fn connect_timeout(&self) -> Duration {
        self.connect_timeout
    }

    /// The read timeout this call uses.
    pub fn read_timeout(&self) -> Duration {
        self.read_timeout
    }

    fn get(&self, path: &str, etag: Option<&str>) -> Result<RawResponse, ClientError> {
        self.get_with_read_timeout(path, etag, self.read_timeout)
    }

    fn get_with_read_timeout(
        &self,
        path: &str,
        etag: Option<&str>,
        read_timeout: Duration,
    ) -> Result<RawResponse, ClientError> {
        // Slow versus down splits on the connect: a refused or
        // unresolvable address never reached the server, while any
        // failure after TCP connected means the server is up but its
        // reply never arrived, so the footer says slow with the time
        // the call already spent.
        let started = std::time::Instant::now();
        let slow = |e: std::io::Error| ClientError::Slow {
            elapsed_s: ceil_secs(started.elapsed()),
            detail: e.to_string(),
        };
        let mut addrs = self
            .addr
            .to_socket_addrs()
            .map_err(|e| ClientError::Down(e.to_string()))?;
        let sock = addrs
            .next()
            .ok_or_else(|| ClientError::Down("no address".to_string()))?;
        let mut stream = TcpStream::connect_timeout(&sock, self.connect_timeout)
            .map_err(|e| ClientError::Down(e.to_string()))?;
        stream.set_read_timeout(Some(read_timeout)).map_err(slow)?;
        let host_header = self.addr.clone();
        let mut request = format!(
            "GET {path} HTTP/1.1\r\nHost: {host_header}\r\nConnection: close\r\nAccept: application/json\r\n"
        );
        if let Some(tag) = etag {
            request.push_str(&format!("If-None-Match: {tag}\r\n"));
        }
        request.push_str("\r\n");
        stream.write_all(request.as_bytes()).map_err(slow)?;
        let mut reader = BufReader::new(stream);
        let mut status_line = String::new();
        reader.read_line(&mut status_line).map_err(slow)?;
        let status: u16 = status_line
            .split_whitespace()
            .nth(1)
            .and_then(|s| s.parse().ok())
            .ok_or_else(|| ClientError::Down("bad status line".to_string()))?;
        let mut headers = Vec::new();
        loop {
            let mut line = String::new();
            reader.read_line(&mut line).map_err(slow)?;
            let trimmed = line.trim_end().to_string();
            if trimmed.is_empty() {
                break;
            }
            if let Some((k, v)) = trimmed.split_once(':') {
                headers.push((k.trim().to_lowercase(), v.trim().to_string()));
            }
        }
        let mut body = Vec::new();
        reader
            .take((BODY_CAP + 1) as u64)
            .read_to_end(&mut body)
            .map_err(slow)?;
        // A body past the cap is answered but unreadable, never
        // unreachable: the server sent 200 and the client chose not
        // to read it. The reason names the cap, so the footer can
        // say what the answer exceeded.
        if body.len() > BODY_CAP {
            return Err(ClientError::BadSnapshot(format!(
                "body {} bytes over the {}-byte cap",
                body.len(),
                BODY_CAP
            )));
        }
        Ok((status, headers, body))
    }

    fn etag_of(headers: &[(String, String)]) -> Option<String> {
        headers
            .iter()
            .find(|(k, _)| k == "etag")
            .map(|(_, v)| v.clone())
    }

    /// `GET /v1/version`: the pair the server reports. A 200 with
    /// an undecodable body is answered but unreadable (like the
    /// snapshot route), never down: the plain path still polls the
    /// snapshot instead of printing the unreachable line.
    pub fn version(&self) -> Result<VersionDoc, ClientError> {
        let (status, _, body) = self.get("/v1/version", None)?;
        match status {
            200 => serde_json::from_slice::<VersionDoc>(&body)
                .map_err(|e| ClientError::BadSnapshot(e.to_string())),
            401 => Err(ClientError::Unauthorized),
            421 => Err(ClientError::Misdirected),
            _ => Err(ClientError::Down(format!("version answered {status}"))),
        }
    }

    /// `GET /v1/snapshot`, ETag aware: 304 keeps the current screen.
    pub fn snapshot(&self, etag: Option<&str>) -> Result<SnapshotFetch, ClientError> {
        let started = std::time::Instant::now();
        let (status, headers, body) = self.get("/v1/snapshot", etag)?;
        let read_s = ceil_secs(started.elapsed());
        match status {
            200 => {
                let snapshot: Snapshot = serde_json::from_slice(&body)
                    .map_err(|e| ClientError::BadSnapshot(e.to_string()))?;
                Ok(SnapshotFetch::Fresh {
                    snapshot: Box::new(snapshot),
                    etag: Self::etag_of(&headers),
                    read_s,
                })
            }
            // A 304 with no prior ETag answers nothing: report it
            // so the loop retries instead of keeping a blank screen.
            304 => {
                if etag.is_some() {
                    Ok(SnapshotFetch::NotModified)
                } else {
                    Err(ClientError::UnexpectedNotModified)
                }
            }
            // Warming means the server is up: keep waiting instead
            // of reading down.
            503 if is_warming(&body) => Err(ClientError::Warming),
            401 => Err(ClientError::Unauthorized),
            421 => Err(ClientError::Misdirected),
            _ => Err(ClientError::Down(format!("snapshot answered {status}"))),
        }
    }

    /// Percent-encode one query value: unreserved bytes pass
    /// through and everything else becomes `%XX`, so a repo or role
    /// name carrying `&`, `?` or a space can never reshape the query.
    fn encode_query(value: &str) -> String {
        let mut out = String::new();
        for byte in value.bytes() {
            if byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_' | b'.' | b'~') {
                out.push(byte as char);
            } else {
                out.push_str(&format!("%{byte:02X}"));
            }
        }
        out
    }

    /// `GET /v1/peek` for one ticket and role; plain text stays text.
    /// `last` passes through verbatim: the server clamps larger
    /// values to its cap (50), and `None` asks for the server
    /// default. The TUI never names a count of its own (the cap is
    /// the server's fact), so the worker passes `None`; the
    /// parameter exists for the contract test to pin the passthrough.
    pub fn peek(
        &self,
        repo: &str,
        number: u64,
        role: Option<&str>,
        last: Option<u64>,
    ) -> Result<PeekDoc, ClientError> {
        let mut path = format!("/v1/peek?repo={}&number={number}", Self::encode_query(repo));
        if let Some(role) = role {
            path.push_str(&format!("&role={}", Self::encode_query(role)));
        }
        if let Some(last) = last {
            path.push_str(&format!("&last={last}"));
        }
        let (status, _, body) = self.get(&path, None)?;
        match status {
            200 => {
                let doc: PeekResponse =
                    serde_json::from_slice(&body).map_err(|e| ClientError::Down(e.to_string()))?;
                Ok(strip_peek(doc.peek))
            }
            401 => Err(ClientError::Unauthorized),
            421 => Err(ClientError::Misdirected),
            _ => Err(ClientError::Down(format!("peek answered {status}"))),
        }
    }

    /// `GET /v1/timeline` for one ticket: its twelve progress steps
    /// with real times and the folded events. A 404 (an unknown repo
    /// or a ticket no source knows) reads as a miss, like the
    /// peek's `not-available`: the Log tab falls back to the
    /// snapshot ladder with the older-data note instead of failing.
    pub fn timeline(&self, repo: &str, number: u64) -> Result<Option<TimelineDoc>, ClientError> {
        let path = format!(
            "/v1/timeline?repo={}&number={number}",
            Self::encode_query(repo)
        );
        let read_timeout = self.read_timeout.max(TIMELINE_READ_TIMEOUT);
        let (status, _, body) = self.get_with_read_timeout(&path, None, read_timeout)?;
        match status {
            200 => {
                let doc: TimelineDoc =
                    serde_json::from_slice(&body).map_err(|e| ClientError::Down(e.to_string()))?;
                Ok(Some(doc))
            }
            404 => Ok(None),
            401 => Err(ClientError::Unauthorized),
            421 => Err(ClientError::Misdirected),
            _ => Err(ClientError::Down(format!("timeline answered {status}"))),
        }
    }
}

/// Whether a 503 body is the warming answer: the server is up but
/// has no build yet. Anything else stays a plain failure.
fn is_warming(body: &[u8]) -> bool {
    serde_json::from_slice::<serde_json::Value>(body)
        .ok()
        .and_then(|value| value.get("error").cloned())
        .and_then(|error| error.as_str().map(str::to_string))
        .is_some_and(|error| error == "warming")
}

/// Strip control and escape bytes so peek text can never move the
/// cursor or the terminal state. One shared function owns the
/// scrubbing (`render::clean`); this only applies it per line.
pub fn strip_peek(mut doc: PeekDoc) -> PeekDoc {
    for line in &mut doc.lines {
        line.text = crate::render::clean(&line.text);
        line.at = crate::render::clean(&line.at);
        line.kind = crate::render::clean(&line.kind);
    }
    doc
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;
    use std::net::TcpListener;
    use std::thread;

    fn fake_server(answer: Vec<u8>) -> (String, thread::JoinHandle<()>) {
        fake_server_times(answer, 1)
    }

    /// A fake server that records the request line, so tests can pin
    /// the exact query the client sends.
    fn fake_server_recording(
        answer: Vec<u8>,
    ) -> (
        String,
        std::sync::Arc<std::sync::Mutex<String>>,
        thread::JoinHandle<()>,
    ) {
        use std::sync::{Arc, Mutex};
        let seen: Arc<Mutex<String>> = Arc::new(Mutex::new(String::new()));
        let seen_in = Arc::clone(&seen);
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let addr = listener.local_addr().unwrap().to_string();
        let handle = thread::spawn(move || {
            let Ok((mut stream, _)) = listener.accept() else {
                return;
            };
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            let mut line = String::new();
            if reader.read_line(&mut line).unwrap_or(0) > 0 {
                *seen_in.lock().unwrap() = line.trim_end().to_string();
            }
            loop {
                line.clear();
                if reader.read_line(&mut line).unwrap_or(0) == 0 {
                    break;
                }
                if line.trim_end().is_empty() {
                    break;
                }
            }
            stream.write_all(&answer).unwrap();
        });
        (addr, seen, handle)
    }

    fn fake_server_times(answer: Vec<u8>, times: usize) -> (String, thread::JoinHandle<()>) {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let addr = listener.local_addr().unwrap().to_string();
        let handle = thread::spawn(move || {
            for _ in 0..times {
                let Ok((mut stream, _)) = listener.accept() else {
                    return;
                };
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut line = String::new();
                loop {
                    line.clear();
                    if reader.read_line(&mut line).unwrap_or(0) == 0 {
                        break;
                    }
                    if line.trim_end().is_empty() {
                        break;
                    }
                }
                stream.write_all(&answer).unwrap();
            }
        });
        (addr, handle)
    }

    fn response(status: &str, headers: &[(&str, &str)], body: &str) -> Vec<u8> {
        let mut out = format!("HTTP/1.1 {status}\r\n");
        for (k, v) in headers {
            out.push_str(&format!("{k}: {v}\r\n"));
        }
        out.push_str(&format!(
            "Content-Length: {}\r\nConnection: close\r\n\r\n{}",
            body.len(),
            body
        ));
        out.into_bytes()
    }

    #[test]
    fn version_reads_the_pair() {
        let body = r#"{"api":1,"schema_version":10}"#;
        let (addr, handle) = fake_server(response(
            "200 OK",
            &[("Content-Type", "application/json")],
            body,
        ));
        let client = Client::loopback(&addr).unwrap();
        let doc = client.version().unwrap();
        assert_eq!(doc.api, 1);
        assert_eq!(doc.schema_version, 10);
        handle.join().unwrap();
    }

    #[test]
    fn a_version_body_the_client_cannot_decode_reads_as_unreadable() {
        // A 200 on the version route with a body that is not a
        // version doc is answered but unreadable, never down: the
        // plain path must still poll the snapshot instead of
        // printing the unreachable line.
        let (addr, handle) = fake_server(response(
            "200 OK",
            &[("Content-Type", "application/json")],
            "not json",
        ));
        let client = Client::loopback(&addr).unwrap();
        match client.version().unwrap_err() {
            ClientError::BadSnapshot(reason) => {
                assert!(
                    reason.contains("expected ident"),
                    "the reason names the decode failure, got {reason:?}"
                );
            }
            other => panic!("an undecodable version is unreadable, got {other:?}"),
        }
        handle.join().unwrap();
    }

    #[test]
    fn snapshot_keeps_its_screen_on_304() {
        let (addr, handle) = fake_server(response("304 Not Modified", &[], ""));
        let client = Client::loopback(&addr).unwrap();
        let fetch = client.snapshot(Some("\"abc\"")).unwrap();
        assert!(matches!(fetch, SnapshotFetch::NotModified));
        handle.join().unwrap();
    }

    #[test]
    fn snapshot_parses_a_ready_body() {
        let body = r#"{"schema_version":10,"needs_you":{"items":[],"verdict":{"sentence":"Nothing needs you (0 running, 0 waiting, 0 held)."}}}"#;
        let (addr, handle) = fake_server(response(
            "200 OK",
            &[("Content-Type", "application/json"), ("ETag", "\"abc\"")],
            body,
        ));
        let client = Client::loopback(&addr).unwrap();
        match client.snapshot(None).unwrap() {
            SnapshotFetch::Fresh { snapshot, etag, .. } => {
                assert_eq!(snapshot.schema_version, 10);
                assert_eq!(etag.as_deref(), Some("\"abc\""));
            }
            SnapshotFetch::NotModified => panic!("expected a fresh body"),
        }
        handle.join().unwrap();
    }

    #[test]
    fn a_snapshot_the_client_cannot_decode_reads_as_unreadable() {
        // A 200 with a body that is not a snapshot is not an
        // unreachable server: it reports the answered-but-unreadable
        // sentence with the decode reason instead of down.
        let (addr, handle) = fake_server(response(
            "200 OK",
            &[("Content-Type", "application/json")],
            "not json",
        ));
        let client = Client::loopback(&addr).unwrap();
        match client.snapshot(None).unwrap_err() {
            ClientError::BadSnapshot(reason) => {
                assert!(
                    reason.contains("expected ident"),
                    "the reason names the decode failure, got {reason:?}"
                );
            }
            other => panic!("an undecodable snapshot is unreadable, got {other:?}"),
        }
        handle.join().unwrap();
    }

    #[test]
    fn a_snapshot_with_a_failed_quota_reader_still_reads_fresh() {
        // The live shape when a quota reader fails: `windows` and
        // `mark` are null on the failed provider. The whole snapshot
        // still decodes, so the screen shows live data instead of
        // the answered-but-unreadable sentence.
        let body = r#"{"schema_version":14,"quota":{"now":1800000000.0,"providers":{
            "provider-a":{"state":"ok","windows":null,"read_at":1799999000.0,
            "stale":true,"stale_reason":"reader failed","mark":null,
            "reader":"reader-a","error":"boom","source":"estimate",
            "read_failed":true,"error_trimmed":"boom"}}}}"#;
        let (addr, handle) = fake_server(response(
            "200 OK",
            &[("Content-Type", "application/json")],
            body,
        ));
        let client = Client::loopback(&addr).unwrap();
        match client.snapshot(None).unwrap() {
            SnapshotFetch::Fresh { snapshot, .. } => {
                let quota = match snapshot.quota.as_ref().expect("quota present") {
                    crate::model::Section::Data(quota) => quota,
                    crate::model::Section::Error { .. } => {
                        panic!("quota must not error on a failed reader")
                    }
                };
                let failed = quota
                    .providers
                    .get("provider-a")
                    .expect("the failed provider stays listed");
                assert!(failed.windows.is_empty(), "got {:?}", failed.windows);
                assert_eq!(failed.stale, Some(true));
            }
            SnapshotFetch::NotModified => panic!("expected a fresh body"),
        }
        handle.join().unwrap();
    }

    #[test]
    fn a_bad_snapshot_never_reads_as_unreachable() {
        let err = ClientError::BadSnapshot("expected value".to_string());
        let text = err.to_string();
        assert!(
            text.contains("could not read its answer"),
            "the wording names the unreadable answer, got {text:?}"
        );
        assert!(
            text.contains("expected value"),
            "the wording carries the reason, got {text:?}"
        );
        assert!(
            !text.contains("cannot reach") && !text.contains("unreachable"),
            "unreadable data never reads as unreachable, got {text:?}"
        );
    }

    #[test]
    fn a_snapshot_body_over_the_cap_reads_as_unreadable_naming_the_cap() {
        // A 200 whose body the client will not read is answered but
        // unreadable, never unreachable: the reason names the cap.
        let big = "x".repeat(BODY_CAP + 1);
        let (addr, handle) = fake_server(response(
            "200 OK",
            &[("Content-Type", "application/json")],
            &big,
        ));
        let client = Client::loopback(&addr).unwrap();
        match client.snapshot(None).unwrap_err() {
            ClientError::BadSnapshot(reason) => {
                assert!(
                    reason.contains(&BODY_CAP.to_string()),
                    "the reason names the cap, got {reason:?}"
                );
                assert!(
                    !reason.contains("cannot reach") && !reason.contains("unreachable"),
                    "an over-cap body never reads as unreachable, got {reason:?}"
                );
            }
            other => panic!("an over-cap body is unreadable, got {other:?}"),
        }
        handle.join().unwrap();
    }

    #[test]
    fn a_401_reads_as_the_wrong_token_wording() {
        let (addr, handle) = fake_server(response("401 Unauthorized", &[], "{}"));
        let client = Client::loopback(&addr).unwrap();
        assert_eq!(client.version().unwrap_err(), ClientError::Unauthorized);
        handle.join().unwrap();
    }

    #[test]
    fn a_refused_server_reads_as_down() {
        // A refused connection never reached the server: it keeps
        // the cannot-reach sentence, never the unreadable one.
        let client = Client::loopback("127.0.0.1:1").unwrap();
        match client.snapshot(None).unwrap_err() {
            ClientError::Down(reason) => {
                assert!(
                    !reason.contains("could not read its answer"),
                    "a refused server never reads as answered, got {reason:?}"
                );
            }
            other => panic!("a refused server is down, got {other:?}"),
        }
    }

    #[test]
    fn peek_strips_control_bytes() {
        let body = "{\"peek\":{\"state\":\"ready\",\"lines\":[{\"at\":\"t\\u0007\",\"kind\":\"ba\\u001bsh\",\"text\":\"a\\u001bb\\u0000c\"}],\"truncated\":false}}";
        let (addr, handle) = fake_server(response(
            "200 OK",
            &[("Content-Type", "application/json")],
            body,
        ));
        let client = Client::loopback(&addr).unwrap();
        let doc = client.peek("repo-a", 41, Some("worker"), None).unwrap();
        assert_eq!(doc.lines[0].text, "abc");
        assert!(!doc.lines[0].at.contains('\u{7}'));
        assert_eq!(doc.lines[0].kind, "bash");
        handle.join().unwrap();
    }

    #[test]
    fn peek_query_values_are_percent_encoded() {
        let body = "{\"peek\":{\"state\":\"ready\",\"lines\":[],\"truncated\":false}}";
        let (addr, seen, handle) = fake_server_recording(response(
            "200 OK",
            &[("Content-Type", "application/json")],
            body,
        ));
        let client = Client::loopback(&addr).unwrap();
        client.peek("a&b", 41, Some("work er?"), None).unwrap();
        let line = seen.lock().unwrap().clone();
        assert!(
            line.starts_with("GET /v1/peek?repo=a%26b&number=41&role=work%20er%3F "),
            "a name carrying & or a space never reshapes the query, got {line:?}"
        );
        handle.join().unwrap();
    }

    #[test]
    fn a_last_above_the_cap_passes_through_for_the_server_to_clamp() {
        // The cap is the server's fact: the client sends what it was
        // given, and the server clamps to its 50-line cap.
        let body = "{\"peek\":{\"state\":\"ready\",\"lines\":[],\"truncated\":false}}";
        let (addr, seen, handle) = fake_server_recording(response(
            "200 OK",
            &[("Content-Type", "application/json")],
            body,
        ));
        let client = Client::loopback(&addr).unwrap();
        client
            .peek("repo-a", 41, Some("worker"), Some(5000))
            .unwrap();
        let line = seen.lock().unwrap().clone();
        assert!(
            line.starts_with("GET /v1/peek?repo=repo-a&number=41&role=worker&last=5000 "),
            "the client never clamps, got {line:?}"
        );
        handle.join().unwrap();
    }

    #[test]
    fn peek_without_a_count_asks_for_the_server_default() {
        let body = "{\"peek\":{\"state\":\"ready\",\"lines\":[],\"truncated\":false}}";
        let (addr, seen, handle) = fake_server_recording(response(
            "200 OK",
            &[("Content-Type", "application/json")],
            body,
        ));
        let client = Client::loopback(&addr).unwrap();
        client.peek("repo-a", 41, None, None).unwrap();
        let line = seen.lock().unwrap().clone();
        assert!(
            line.starts_with("GET /v1/peek?repo=repo-a&number=41 "),
            "no role and no count send neither, got {line:?}"
        );
        handle.join().unwrap();
    }

    #[test]
    fn a_421_on_peek_reads_as_misdirected() {
        let (addr, handle) = fake_server(response("421 Misdirected Request", &[], "{}"));
        let client = Client::loopback(&addr).unwrap();
        assert_eq!(
            client.peek("repo-a", 41, Some("worker"), None).unwrap_err(),
            ClientError::Misdirected
        );
        handle.join().unwrap();
    }

    #[test]
    fn a_500_on_peek_reads_as_down() {
        // A 500 is a failed peek, not a refusal: the pane degrades to
        // its shared unavailable line and retries on its cadence.
        let body = "{\"error\": \"peek unavailable\"}";
        let (addr, handle) = fake_server(response(
            "500 Internal Server Error",
            &[("Content-Type", "application/json")],
            body,
        ));
        let client = Client::loopback(&addr).unwrap();
        assert!(matches!(
            client.peek("repo-a", 41, Some("worker"), None).unwrap_err(),
            ClientError::Down(_)
        ));
        handle.join().unwrap();
    }

    #[test]
    fn timeouts_are_flags_with_documented_defaults() {
        assert_eq!(CONNECT_TIMEOUT_S, 3);
        assert_eq!(READ_TIMEOUT_S, 5);
        let client = Client::loopback("127.0.0.1:8420")
            .unwrap()
            .with_timeouts(Duration::from_secs(1), Duration::from_secs(2));
        assert_eq!(client.connect_timeout(), Duration::from_secs(1));
        assert_eq!(client.read_timeout(), Duration::from_secs(2));
    }

    #[test]
    fn the_timeline_waits_past_the_snapshot_budget() {
        // The timeline builds from the journal and the check rollup,
        // past the 5 s snapshot budget on real tickets: its floor is
        // 15 s, and an operator flag above it still wins.
        assert_eq!(TIMELINE_READ_TIMEOUT, Duration::from_secs(15));
        assert!(TIMELINE_READ_TIMEOUT > READ_TIMEOUT);
        let client = Client::loopback("127.0.0.1:8420").unwrap();
        assert_eq!(
            client.read_timeout.max(TIMELINE_READ_TIMEOUT),
            Duration::from_secs(15)
        );
    }

    #[test]
    fn read_seconds_round_up_past_the_two_second_line() {
        // A 2.5 s response must trip the `read_s > 2` header line:
        // truncation would record 2 and stay silent.
        assert_eq!(ceil_secs(Duration::from_secs(2)), 2);
        assert_eq!(ceil_secs(Duration::from_millis(2500)), 3);
        assert_eq!(ceil_secs(Duration::from_millis(1)), 1);
        assert_eq!(ceil_secs(Duration::ZERO), 0);
    }

    #[test]
    fn a_stalled_snapshot_reads_as_slow_with_the_elapsed_time() {
        // The server accepts and then stays silent: the read timeout
        // bounds the call and the footer says slow, never unreachable.
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let addr = listener.local_addr().unwrap().to_string();
        let handle = thread::spawn(move || {
            let Ok((mut stream, _)) = listener.accept() else {
                return;
            };
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            let mut line = String::new();
            loop {
                line.clear();
                if reader.read_line(&mut line).unwrap_or(0) == 0 {
                    break;
                }
                if line.trim_end().is_empty() {
                    break;
                }
            }
            thread::sleep(Duration::from_secs(30));
            let _ = stream.write_all(b"HTTP/1.1 200 OK\r\n\r\n");
        });
        let client = Client::loopback(&addr)
            .unwrap()
            .with_timeouts(Duration::from_secs(3), Duration::from_millis(300));
        match client.snapshot(None).unwrap_err() {
            ClientError::Slow { elapsed_s, .. } => {
                assert!(
                    elapsed_s >= 1,
                    "a sub-second stall still names 1 s, never 0 s"
                );
                assert!(elapsed_s < 10, "the slow read names its elapsed time");
            }
            other => panic!("a stalled read is slow, never unreachable, got {other:?}"),
        }
        handle.join().unwrap();
    }

    #[test]
    fn a_refused_server_stays_unreachable_not_slow() {
        let client = Client::loopback("127.0.0.1:1").unwrap();
        assert!(matches!(
            client.version().unwrap_err(),
            ClientError::Down(_)
        ));
    }

    #[test]
    fn a_warming_server_reads_as_warming() {
        let body = "{\"error\": \"warming\"}";
        let (addr, handle) = fake_server(response(
            "503 Service Unavailable",
            &[("Content-Type", "application/json"), ("Retry-After", "1")],
            body,
        ));
        let client = Client::loopback(&addr).unwrap();
        assert_eq!(client.snapshot(None).unwrap_err(), ClientError::Warming);
        handle.join().unwrap();
    }

    #[test]
    fn a_ready_snapshot_carries_its_read_time() {
        let body = r#"{"schema_version":10,"needs_you":{"items":[],"verdict":{"sentence":"Nothing needs you (0 running, 0 waiting, 0 held)."}}}"#;
        let (addr, handle) = fake_server(response(
            "200 OK",
            &[("Content-Type", "application/json"), ("ETag", "\"abc\"")],
            body,
        ));
        let client = Client::loopback(&addr).unwrap();
        match client.snapshot(None).unwrap() {
            SnapshotFetch::Fresh { read_s, .. } => {
                assert!(read_s < 5, "a loopback read takes well under 5 s");
            }
            SnapshotFetch::NotModified => panic!("expected a fresh body"),
        }
        handle.join().unwrap();
    }

    #[test]
    fn a_peek_server_that_never_replies_reads_as_slow() {
        // The server accepts and then stays silent: the read timeout
        // bounds the call and the pane degrades instead of hanging.
        // A stall is slow, never unreachable: the server answered TCP.
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let addr = listener.local_addr().unwrap().to_string();
        let handle = thread::spawn(move || {
            let Ok((mut stream, _)) = listener.accept() else {
                return;
            };
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            let mut line = String::new();
            loop {
                line.clear();
                if reader.read_line(&mut line).unwrap_or(0) == 0 {
                    break;
                }
                if line.trim_end().is_empty() {
                    break;
                }
            }
            thread::sleep(READ_TIMEOUT + Duration::from_secs(2));
            let _ = stream.write_all(b"HTTP/1.1 200 OK\r\n\r\n");
        });
        let client = Client::loopback(&addr).unwrap();
        assert!(matches!(
            client.peek("repo-a", 41, Some("worker"), None).unwrap_err(),
            ClientError::Slow { .. }
        ));
        handle.join().unwrap();
    }

    #[test]
    fn a_non_loopback_addr_is_refused_at_startup() {
        assert!(Client::loopback("192.0.2.1:8420").is_err());
    }

    #[test]
    fn a_bare_host_with_no_port_is_a_usage_error() {
        // A bare loopback host resolves nowhere, so it fails fast at
        // startup instead of degrading every poll to `Down`.
        for addr in ["localhost", "127.0.0.1", "::1", "127.0.0.1:"] {
            assert!(
                Client::loopback(addr).is_err(),
                "{addr:?} names no port and must be refused"
            );
        }
    }

    #[test]
    fn an_unbracketed_ipv6_with_a_port_is_a_usage_error() {
        // `::1:8420` allowlists as `::1` but never resolves, so it
        // must fail fast at startup instead of degrading to `Down`.
        // `::1` with no port is the same class: a loopback missing
        // its port, not a non-loopback refusal.
        for addr in ["::1:8420", "::1", "[::1]"] {
            let err = Client::loopback(addr).unwrap_err();
            assert!(
                err.contains("host:port"),
                "{addr:?} is a loopback shape with no usable port, got {err:?}"
            );
        }
    }

    #[test]
    fn every_loopback_spelling_is_accepted() {
        for addr in [
            "127.0.0.1:8420",
            "localhost:8420",
            "[::1]:8420",
            "127.0.0.1:1",
        ] {
            assert!(
                Client::loopback(addr).is_ok(),
                "{addr} names a loopback server"
            );
        }
        assert!(Client::loopback("192.0.2.1:8420").is_err());
        assert!(Client::loopback("example.com:8420").is_err());
    }

    #[test]
    fn a_304_with_no_prior_etag_reports_and_retries() {
        let (addr, handle) = fake_server(response("304 Not Modified", &[], ""));
        let client = Client::loopback(&addr).unwrap();
        assert_eq!(
            client.snapshot(None).unwrap_err(),
            ClientError::UnexpectedNotModified
        );
        handle.join().unwrap();
    }

    #[test]
    fn a_version_mismatch_sets_the_warning_footer() {
        use crate::app::{check_version, App, VersionCheck};
        let body = r#"{"api":1,"schema_version":99}"#;
        let (addr, handle) = fake_server(response(
            "200 OK",
            &[("Content-Type", "application/json")],
            body,
        ));
        let client = Client::loopback(&addr).unwrap();
        let doc = client.version().unwrap();
        assert!(matches!(
            check_version(&doc),
            VersionCheck::SchemaNewer { .. }
        ));
        let mut app = App::default();
        app.note_version(&doc);
        assert!(matches!(
            app.footer,
            Some(crate::app::Footer::SchemaWarning { .. })
        ));
        handle.join().unwrap();
    }

    #[test]
    fn an_api_major_mismatch_sets_the_refusal_footer() {
        use crate::app::{check_version, App, VersionCheck};
        let body = r#"{"api":2,"schema_version":10}"#;
        let (addr, handle) = fake_server(response(
            "200 OK",
            &[("Content-Type", "application/json")],
            body,
        ));
        let client = Client::loopback(&addr).unwrap();
        let doc = client.version().unwrap();
        assert!(matches!(
            check_version(&doc),
            VersionCheck::ApiMismatch { .. }
        ));
        let mut app = App::default();
        app.note_version(&doc);
        assert!(matches!(
            app.footer,
            Some(crate::app::Footer::ApiMismatch { .. })
        ));
        handle.join().unwrap();
    }
}
