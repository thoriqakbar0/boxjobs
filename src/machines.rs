//! Incus machines that hold a reservation in the queue for as long as they run.

use std::collections::{BTreeMap, HashMap};
use std::process::{Command, Output};
use std::thread::sleep;
use std::time::Duration;

use serde::Deserialize;

use crate::queue::text;
use crate::store::{self, Job, State};
use crate::text::{clock, timestamp};
use crate::{Fail, G, Res, now, say};

/// A machine's disk limit counts the 1.5 GiB base image too.
const DISK: u64 = 20 * G;
/// Stopped machines are deleted after this long, unless started with `--keep`.
const IDLE: f64 = 3.0 * 86_400.0;
/// A machine that has no address after this many seconds has failed to start.
const BOOT: f64 = 180.0;
pub const POOL: &str = "/var/lib/incus/storage-pools/default";

type Devices = HashMap<String, HashMap<String, String>>;

/// The parts of `incus list` used here. Incus sends null for much of it while a machine is
/// being created, deleted or started.
#[derive(Deserialize)]
pub struct Machine {
    pub name: String,
    pub status: String,
    config: Option<HashMap<String, String>>,
    devices: Option<Devices>,
    expanded_devices: Option<Devices>,
    last_used_at: Option<String>,
    state: Option<Live>,
}

#[derive(Deserialize)]
struct Live {
    network: Option<HashMap<String, Network>>,
    disk: Option<HashMap<String, Usage>>,
}

#[derive(Deserialize)]
struct Network {
    addresses: Option<Vec<Address>>,
}

#[derive(Deserialize)]
struct Address {
    family: String,
    address: String,
}

#[derive(Deserialize)]
struct Usage {
    usage: i64,
}

impl Machine {
    fn setting(&self, key: &str) -> Option<&str> {
        self.config.as_ref()?.get(key).map(String::as_str)
    }

    pub fn owner(&self) -> &str {
        self.setting("user.owner").unwrap_or_default()
    }

    pub fn has_device(&self, name: &str) -> bool {
        self.devices.as_ref().is_some_and(|d| d.contains_key(name))
    }

    /// Bytes used beyond the base image, which all machines share.
    pub fn usage(&self) -> Option<i64> {
        Some(self.state.as_ref()?.disk.as_ref()?.get("root")?.usage)
    }

    pub fn disk_limit(&self) -> Option<&str> {
        let root = self.expanded_devices.as_ref()?.get("root")?;
        root.get("size").map(String::as_str)
    }

    fn address(&self) -> Option<String> {
        let network = self.state.as_ref()?.network.as_ref()?.get("eth0")?;
        let mut found = network.addresses.iter().flatten();
        Some(found.find(|a| a.family == "inet")?.address.clone())
    }

    /// When a sweep first saw it stopped, or None if it has been started since.
    fn stopped_at(&self) -> Res<Option<f64>> {
        let bad = |what: &str| Fail::Say(format!("{}: can't read {what}", self.name));
        let at: f64 = match self.setting("user.stopped") {
            None | Some("") => return Ok(None),
            Some(at) => at.parse().map_err(|_| bad("user.stopped"))?,
        };
        let used = self.last_used_at.as_deref().and_then(timestamp);
        Ok((at > used.ok_or_else(|| bad("last_used_at"))?).then_some(at))
    }

    /// Say what happens to its files after it stops.
    pub fn fate(&self) -> Res<String> {
        if self.setting("user.cleanup") != Some("auto") {
            return Ok("files kept".into());
        }
        if self.status == "Stopped"
            && let Some(at) = self.stopped_at()?
        {
            return Ok(format!("files deleted after {}", clock(at + IDLE)));
        }
        Ok("files deleted 3 days after it stops".into())
    }
}

fn attempt(args: &[&str]) -> Res<Output> {
    Ok(Command::new("/usr/bin/incus").args(args).output()?)
}

pub fn incus(args: &[&str]) -> Res<Vec<u8>> {
    let r = attempt(args)?;
    if r.status.success() {
        return Ok(r.stdout);
    }
    Err(Fail::Say(format!("incus {}: {}", args[0], text(&r.stderr).trim())))
}

pub fn all() -> Res<BTreeMap<String, Machine>> {
    let found: Vec<Machine> = serde_json::from_slice(&incus(&["list", "--format=json"])?)
        .map_err(|e| Fail::Say(format!("incus list: {e}")))?;
    Ok(found.into_iter().map(|m| (m.name.clone(), m)).collect())
}

/// Leave out machines being created or deleted. Incus lists those as Error, without details.
pub fn settled() -> Res<Vec<Machine>> {
    Ok(all()?.into_values().filter(|m| m.config.is_some()).collect())
}

pub fn find(name: &str) -> Res<Option<Machine>> {
    Ok(all()?.remove(name))
}

pub fn get(name: &str) -> Res<Machine> {
    find(name)?.ok_or_else(|| Fail::Say(format!("Unknown machine {name}")))
}

/// Failures are ignored, because it may be stopped already.
pub fn stop(name: &str) -> Res<()> {
    if !attempt(&["stop", name, "--timeout=15"])?.status.success() {
        attempt(&["stop", name, "--force"])?;
    }
    Ok(())
}

pub fn configure(name: &str, keep: bool, disk: Option<u64>) -> Res<()> {
    if keep {
        incus(&["config", "set", name, "user.cleanup=never"])?;
    }
    if let Some(disk) = disk.filter(|d| *d > 0) {
        let change = if get(name)?.has_device("root") { "set" } else { "override" };
        incus(&["config", "device", change, name, "root", &format!("size={disk}")])?;
    }
    Ok(())
}

/// Repair disk accounting. Deleting a machine can break it, and then no limit is enforced.
fn recount() -> Res<()> {
    let quota = |args: &[&str]| -> Res<String> {
        let r = Command::new("/usr/bin/btrfs").arg("quota").args(args).output()?;
        if r.status.success() {
            return Ok(text(&r.stdout));
        }
        Err(Fail::Say(format!("btrfs quota {}: {}", args[0], text(&r.stderr).trim())))
    };
    let state = quota(&["status", POOL])?;
    let broken = |line: &str| {
        let value = line.split_once("Inconsistent:").map(|(_, v)| v.trim_start());
        value.is_some_and(|v| v.starts_with("yes"))
    };
    if state.lines().any(broken) {
        quota(&["rescan", "-w", POOL])?;
    }
    Ok(())
}

/// Delete machines that have been stopped for too long. Only touches ones `up` marked.
pub fn sweep() -> Res<()> {
    let queue = store::lock()?;
    let rows = store::jobs()?;
    for m in settled()? {
        let name = m.name.as_str();
        if m.status != "Stopped"
            || m.setting("user.cleanup") != Some("auto")
            || lease(&rows, name).is_some()
        {
            continue;
        }
        match m.stopped_at()? {
            None => {
                incus(&["config", "set", name, &format!("user.stopped={:.0}", now())])?;
            }
            Some(at) if now() - at > IDLE => {
                incus(&["delete", name])?;
                store::forget(name)?;
                say!("deleted {name}, stopped since {}", clock(at));
            }
            Some(_) => {}
        }
    }
    drop(queue);
    recount()
}

pub fn stopping(j: &Job) -> bool {
    j.state == State::Cancelling || j.ending.is_some()
}

pub fn lease<'a>(rows: &'a [Job], name: &str) -> Option<&'a Job> {
    rows.iter().find(|j| j.machine.as_deref() == Some(name) && j.code.is_none())
}

/// Hold a machine open until its lease ends. Runs inside the job's unit.
pub fn run(id: i64) -> Res<()> {
    let j = store::read(id)?;
    let name = j.machine.as_deref();
    let name = name.ok_or_else(|| Fail::Say(format!("Job {id} is not a machine")))?;
    if find(name)?.is_none() {
        let owner = format!("user.owner={}", j.owner);
        let size = format!("root,size={}", j.disk.filter(|d| *d > 0).unwrap_or(DISK));
        incus(&["init", "base", name, "-c", &owner, "-d", &size])?;
    }
    if get(name)?.setting("user.cleanup").is_none() {
        incus(&["config", "set", name, "user.cleanup=auto"])?;
    }
    configure(name, j.keep.unwrap_or(false), j.disk)?;
    let pins: Vec<_> = j.cores.iter().flatten().map(|c| format!("{c}-{c}")).collect();
    let cpu = format!("limits.cpu={}", pins.join(","));
    incus(&["config", "set", name, &cpu, &format!("limits.memory={}", j.mem)])?;
    // Left from the last start, if any.
    attempt(&["config", "device", "remove", name, "work"])?;
    incus(&["start", name])?;
    let deadline = j.until.unwrap_or(f64::MAX).min(now() + BOOT);
    let ip = loop {
        let m = get(name)?;
        if let Some(ip) = m.address() {
            break ip;
        }
        if m.status != "Running" {
            return Err(Fail::Say(format!("{name} stopped while it was starting")));
        }
        if now() > deadline {
            return Err(Fail::Say(format!("{name} got no network address in time")));
        }
        sleep(Duration::from_millis(250));
    };
    // An address comes up before services such as Docker do.
    attempt(&["exec", name, "--", "timeout", "60", "systemctl", "is-system-running", "--wait"])?;
    if let Some(mount) = j.mount.as_ref().filter(|m| !m.is_empty()) {
        // Attached after boot, or the machine's own /tmp would hide folders under it.
        let folder = mount.0.to_str();
        let folder = folder.ok_or_else(|| Fail::Say(format!("{mount} is not UTF-8")))?;
        let (source, path) = (format!("source={folder}"), format!("path={folder}"));
        incus(&["config", "device", "add", name, "work", "disk", &source, &path, "shift=true"])?;
    }
    {
        let _queue = store::lock()?;
        let mut j = store::read(id)?;
        j.ip = Some(ip);
        j.save()?;
    }
    while get(name)?.status == "Running" {
        let ending = {
            let _queue = store::lock()?;
            let mut j = store::read(id)?;
            if j.until.is_none_or(|until| now() >= until) {
                // Decided under the lock, so `renew` and `up` can't promise it more time.
                j.ending = Some(true);
                j.save()?;
            }
            j.ending.is_some()
        };
        if ending {
            say!("lease ended; {}, run `boxjobs up` to continue", get(name)?.fate()?);
            return stop(name);
        }
        sleep(Duration::from_secs(5));
    }
    Ok(())
}
