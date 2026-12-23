//! The files that hold jobs and ports. The Python version reads and writes the same ones.

use std::collections::{BTreeMap, BTreeSet};
use std::fs::{self, File, OpenOptions};
use std::io::{ErrorKind, Write};
use std::net::TcpListener;
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

use crate::text::Text;
use crate::{Fail, Res};

pub const ROOT: &str = "/root/.local/state/boxjobs";
const KEEP: usize = 500;

#[derive(Clone, Copy, Debug, Default, Deserialize, PartialEq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum State {
    #[default]
    Queued,
    Starting,
    Running,
    Cancelling,
    Cancelled,
    Done,
    Failed,
}

impl State {
    /// Whether the job holds its cores and memory.
    pub fn held(self) -> bool {
        matches!(self, Self::Starting | Self::Running | Self::Cancelling)
    }

    pub fn name(self) -> &'static str {
        match self {
            Self::Queued => "queued",
            Self::Starting => "starting",
            Self::Running => "running",
            Self::Cancelling => "cancelling",
            Self::Cancelled => "cancelled",
            Self::Done => "done",
            Self::Failed => "failed",
        }
    }
}

/// The kernel's figure for each resource that tasks can get stuck on.
pub type Pressure = BTreeMap<String, f64>;

/// A job, or the reservation that holds a machine open. A finished one has a code.
///
/// A field that only boxjobs.py knows is lost when this version saves the job. Add it here too.
#[derive(Clone, Debug, Default, Deserialize, Serialize)]
pub struct Job {
    pub id: i64,
    pub state: State,
    pub name: Text,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub argv: Option<Vec<Text>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub path: Option<Text>,
    pub cwd: Text,
    pub cpu: usize,
    pub mem: u64,
    #[serde(default)]
    pub owner: Text,
    #[serde(default)]
    pub why: Text,
    #[serde(default)]
    pub added: f64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub machine: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub until: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub mount: Option<Text>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub keep: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub disk: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cores: Option<Vec<usize>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub started: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ip: Option<String>,
    /// Identifies the command and project, so sizes can be learned.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub key: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub kind: Option<String>,
    /// Memory it should need. `mem` is the limit it is killed at.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub expect: Option<u64>,
    /// The most memory it has needed so far.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub needed: Option<u64>,
    /// Lease length.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub hours: Option<f64>,
    /// Set when a machine's lease has ended and it is being stopped.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ending: Option<bool>,
    /// Since when it has needed more memory than the server can free.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub oversized: Option<f64>,
    /// Since when it has waited for an overloaded server.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub held: Option<f64>,
    /// Pressure totals at its start. `busy` is what became of them, in percent.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub stalled: Option<Pressure>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub busy: Option<Pressure>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub peak: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cpu_seconds: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ended: Option<f64>,
    /// The exit code, while its unit is still being cleaned up.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub result: Option<i32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub code: Option<i32>,
}

impl Job {
    pub fn unit(&self) -> String {
        format!("boxjob-{}.service", self.id)
    }

    pub fn save(&self) -> Res<()> {
        let text = serde_json::to_string(self).map_err(|e| Fail::Say(e.to_string()))?;
        replace(&format!("{}.tmp", self.id), &format!("{}.json", self.id), &text)
    }

    pub fn finish(&mut self, state: State, code: i32) -> Res<()> {
        self.state = state;
        self.code = Some(code);
        self.argv = None;
        self.path = None;
        self.result = None;
        self.save()
    }

    /// Add a line to the job's own log.
    pub fn note(&self, text: &str) -> Res<()> {
        let mut log = OpenOptions::new().append(true).create(true).open(log(self.id))?;
        Ok(writeln!(log, "boxjobs: {text}")?)
    }
}

fn file(name: &str) -> PathBuf {
    Path::new(ROOT).join(name)
}

pub fn log(id: i64) -> PathBuf {
    file(&format!("{id}.log"))
}

/// Tells the dispatcher that there is work.
pub fn flag() -> PathBuf {
    file("active")
}

/// Write a whole file. A sudden reset leaves the old one or the new one, never half of one.
fn replace(tmp: &str, name: &str, text: &str) -> Res<()> {
    let mut out = File::create(file(tmp))?;
    out.write_all(text.as_bytes())?;
    out.sync_all()?;
    Ok(fs::rename(file(tmp), file(name))?)
}

/// Hold the queue until the result is dropped.
#[must_use = "the queue is unlocked as soon as this is dropped"]
pub fn lock() -> Res<File> {
    let file = OpenOptions::new().append(true).create(true).open(file("lock"))?;
    file.lock()?;
    Ok(file)
}

pub fn read(id: i64) -> Res<Job> {
    let path = file(&format!("{id}.json"));
    let text = fs::read(&path).map_err(|e| match e.kind() {
        ErrorKind::NotFound => Fail::Say(format!("Unknown job {id}")),
        _ => Fail::from(e),
    })?;
    serde_json::from_slice(&text).map_err(|e| Fail::Say(format!("{}: {e}", path.display())))
}

fn saved() -> Res<BTreeSet<i64>> {
    let mut ids = BTreeSet::new();
    for entry in fs::read_dir(ROOT)? {
        let name = entry?.file_name();
        if let Some(stem) = name.to_str().and_then(|n| n.strip_suffix(".json")) {
            let id = stem.parse::<i64>();
            ids.insert(id.map_err(|_| Fail::Say(format!("{ROOT}/{stem}.json is not a job")))?);
        }
    }
    Ok(ids)
}

pub fn jobs() -> Res<Vec<Job>> {
    saved()?.into_iter().map(read).collect()
}

/// Jobs without an exit code. Adds the finished ones to `done`, so each is read only once.
pub fn unfinished(done: &mut BTreeSet<i64>) -> Res<Vec<Job>> {
    let ids = saved()?;
    // A file deleted by hand frees its number, and a new job with that number must still start.
    done.retain(|id| ids.contains(id));
    let mut rows = ids.difference(done).map(|id| read(*id)).collect::<Res<Vec<_>>>()?;
    done.extend(rows.iter().filter(|j| j.code.is_some()).map(|j| j.id));
    rows.retain(|j| j.code.is_none());
    Ok(rows)
}

/// Forget the oldest finished jobs.
pub fn prune(rows: &[Job]) -> Res<()> {
    let done: Vec<_> = rows.iter().filter(|j| j.code.is_some()).collect();
    for old in &done[..done.len().saturating_sub(KEEP)] {
        remove(&file(&format!("{}.json", old.id)))?;
        remove(&log(old.id))?;
    }
    Ok(())
}

pub fn remove(path: &Path) -> Res<()> {
    match fs::remove_file(path) {
        Err(e) if e.kind() != ErrorKind::NotFound => Err(e.into()),
        _ => Ok(()),
    }
}

pub fn touch(path: &Path) -> Res<()> {
    OpenOptions::new().append(true).create(true).open(path)?;
    Ok(())
}

type Ports = BTreeMap<Text, u16>;

/// The folder part of a folder's key, or None for a machine's key.
fn folder(key: &Text) -> Option<&Path> {
    let bytes = key.0.as_bytes();
    let end = bytes.iter().rposition(|b| *b == b':').unwrap_or(bytes.len());
    bytes.starts_with(b"/").then(|| Path::new(std::ffi::OsStr::from_bytes(&bytes[..end])))
}

pub fn ports() -> Res<Ports> {
    let path = file("ports");
    if !path.exists() {
        return Ok(Ports::new());
    }
    let mut ports: Ports = serde_json::from_slice(&fs::read(&path)?)
        .map_err(|e| Fail::Say(format!("{}: {e}", path.display())))?;
    // Machine keys are cleared by `rm` instead.
    ports.retain(|key, _| folder(key).is_none_or(Path::exists));
    Ok(ports)
}

fn save_ports(ports: &Ports) -> Res<()> {
    let rows: Vec<_> = ports.iter().map(|(k, n)| format!("{}: {n}", k.json())).collect();
    replace("ports.tmp", "ports", &format!("{{{}}}", rows.join(", ")))
}

/// Release every port of a machine.
pub fn forget(machine: &str) -> Res<()> {
    let mut ports = ports()?;
    let prefix = format!("{machine}:");
    ports.retain(|key, _| !key.0.as_bytes().starts_with(prefix.as_bytes()));
    save_ports(&ports)
}

pub fn in_use(port: u16) -> bool {
    TcpListener::bind(("0.0.0.0", port)).is_err()
}

pub fn port_for(key: Text) -> Res<u16> {
    let mut ports = ports()?;
    if let Some(n) = ports.get(&key) {
        return Ok(*n);
    }
    let n = (20_000..30_000)
        .find(|n| !ports.values().any(|taken| taken == n) && !in_use(*n))
        .ok_or_else(|| Fail::Say("Every port from 20000 to 29999 is taken".into()))?;
    ports.insert(key, n);
    save_ports(&ports)?;
    Ok(n)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_what_python_wrote() {
        // From before owners, leases, `keep` and `disk`.
        let old = r#"{"id": 1, "state": "cancelled", "name": "sh", "cwd": "/root", "cpu": 32, "mem": 268435456, "cores": [4, 5], "code": 130}"#;
        let job: Job = serde_json::from_str(old).unwrap();
        assert_eq!((job.state, job.code, job.keep), (State::Cancelled, Some(130), None));

        let machine = r#"{"id": 7, "state": "running", "name": "shop", "argv": ["/usr/local/bin/boxjobs", "_machine", "7"], "path": "/usr/bin", "cwd": "/root", "cpu": 4, "mem": 4294967296, "owner": "t", "why": "caf\u00e9 \udcff", "added": 1797977704.4372041, "machine": "shop", "until": 1798006504.5, "mount": "", "keep": false, "disk": null, "cores": [4, 5, 6, 7], "started": 1797977704.77, "ip": "10.77.0.9"}"#;
        let job: Job = serde_json::from_str(machine).unwrap();
        assert!(job.code.is_none() && job.disk.is_none() && job.state.held());
        let saved = serde_json::to_string(&job).unwrap();
        // Python treats a missing code as unfinished, so an empty one must not appear.
        assert!(!saved.contains("code") && !saved.contains("null"), "{saved}");
        assert!(saved.contains(r#""caf\u00e9 \udcff""#), "{saved}");
    }

    /// The Rust version must not lose anything that boxjobs.py saves.
    #[test]
    fn keeps_every_field() {
        let all = r#"{"id": 9, "state": "running", "name": "sh", "argv": ["sh"], "path": "/bin", "cwd": "/", "cpu": 1, "mem": 5, "owner": "t", "why": "w", "added": 1.5, "machine": "m", "until": 2.5, "hours": 8, "mount": "/a", "keep": true, "disk": 7, "cores": [4], "started": 1.5, "ip": "10.0.0.1", "key": "k", "kind": "browser", "expect": 3, "needed": 2, "ending": true, "oversized": 1.5, "held": 1.5, "stalled": {"io": 12.0}, "busy": {"io": 0.5}, "peak": 4, "cpu_seconds": 0.5, "ended": 3.5, "result": 1, "code": 1}"#;
        let job: Job = serde_json::from_str(all).unwrap();
        let mut want: serde_json::Value = serde_json::from_str(all).unwrap();
        want["hours"] = 8.0.into();
        assert_eq!(serde_json::to_value(&job).unwrap(), want);
    }

    #[test]
    fn port_keys_keep_folders_and_machines_apart() {
        let saved = r#"{"/a:b:web": 20000, "/caf\udce9:api": 20001, "shop:3000": 20002}"#;
        let ports: Ports = serde_json::from_str(saved).unwrap();
        let found: Vec<_> = ports.keys().map(folder).collect();
        assert_eq!(found[0], Some(Path::new("/a:b")));
        assert_eq!(found[1].unwrap().as_os_str().as_bytes(), b"/caf\xe9");
        assert_eq!(found[2], None);
    }
}
