//! Starts queued jobs as systemd units, strictly in order, and records how they end.

use std::collections::{BTreeSet, HashMap};
use std::ffi::OsString;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};
use std::sync::LazyLock;
use std::thread::sleep;
use std::time::Duration;

use crate::store::{self, Job, Pressure, ROOT, State};
use crate::text::digits;
use crate::{Fail, G, Res, SELF, gib, now};

const SLICE: &str = "boxjobs.slice";
/// Memory kept free on top of what running jobs are expected to need, in case they grow.
const FLOOR: i64 = 2 * G as i64;
/// New jobs wait while every task was stuck on one of these for this percent of the last minute.
/// Healthy work reached 0.8 for memory and 6 for disk. Real stalls began at 3.6 and 30.
const BUSY: [(&str, f64); 2] = [("memory", 2.0), ("io", 10.0)];
/// The first job in line goes anyway after this many seconds, so a long stall can't stop the queue.
const HOLD: f64 = 600.0;
/// Others pass a job once it has needed more than the server can free for this many seconds.
const PATIENCE: f64 = 60.0;
/// How many jobs of each kind run at once, whatever else is free.
pub const KINDS: [(&str, usize); 1] = [("browser", 3)];

pub struct Pool {
    pub cores: Vec<usize>,
    pub mem: u64,
}

/// Cores 0-3 and 12 GiB stay free for T3, its agents, SSH and the system.
pub static POOL: LazyLock<Pool> = LazyLock::new(|| {
    // SAFETY: sysconf only reads system settings.
    let [cpus, page, pages] =
        [libc::_SC_NPROCESSORS_ONLN, libc::_SC_PAGESIZE, libc::_SC_PHYS_PAGES]
            .map(|name| u64::try_from(unsafe { libc::sysconf(name) }).unwrap_or(0));
    Pool { cores: (4..cpus as usize).collect(), mem: (page * pages / G).saturating_sub(12) * G }
});

pub fn systemctl(args: &[&str]) -> Res<Output> {
    Ok(Command::new("/usr/bin/systemctl").args(args).output()?)
}

pub fn text(bytes: &[u8]) -> String {
    String::from_utf8_lossy(bytes).into_owned()
}

fn show(j: &Job) -> Res<HashMap<String, String>> {
    let fields = "LoadState,ActiveState,SubState,Result,ExecMainCode,ExecMainStatus,\
                  MemoryPeak,CPUUsageNSec";
    let r = systemctl(&["show", &j.unit(), "-p", fields])?;
    if !r.status.success() {
        return Err(Fail::Say(text(&r.stderr)));
    }
    let pair = |line: &str| line.split_once('=').map(|(k, v)| (k.to_owned(), v.to_owned()));
    Ok(text(&r.stdout).lines().filter_map(pair).collect())
}

/// The number after a label, at the start of a line.
fn field(info: &str, label: &str) -> Option<u64> {
    let rest = info.lines().find_map(|line| line.strip_prefix(label))?;
    rest.split_whitespace().next()?.parse().ok()
}

/// The kernel's figures for time in which every task was stuck waiting, for each resource.
fn pressure(field: &str) -> Pressure {
    let figure = |kind: &str| {
        // Some kernels don't keep these figures.
        let text = fs::read_to_string(format!("/proc/pressure/{kind}")).ok()?;
        let full = text.lines().find_map(|line| line.strip_prefix("full "))?;
        let words = full.split_whitespace().filter_map(|word| word.split_once('='));
        words.into_iter().find(|(name, _)| *name == field)?.1.parse().ok()
    };
    BUSY.iter().filter_map(|(kind, _)| Some(((*kind).to_owned(), figure(kind)?))).collect()
}

/// What the server is stuck on. Nothing if no job runs, since holding more would not help.
fn overloaded(rows: &[Job]) -> Pressure {
    // A machine holds its lease for hours, so it counts only until the figures show its effect.
    let recent = now() - 60.0;
    let counts = |j: &Job| {
        j.state.held() && (j.machine.is_none() || j.started.is_some_and(|started| started > recent))
    };
    if !rows.iter().any(counts) {
        return Pressure::new();
    }
    let mut found = pressure("avg60");
    found.retain(|kind, value| BUSY.iter().any(|(name, limit)| name == kind && *value >= *limit));
    found
}

fn group(j: &Job) -> PathBuf {
    Path::new("/sys/fs/cgroup").join(SLICE).join(j.unit())
}

/// Memory a job can't give back. Its cached files don't count, since they fill any limit.
fn using(j: &Job) -> u64 {
    let group = group(j);
    // The group is gone once the job ends, and not there yet while it starts.
    let measured = || {
        let stat = fs::read_to_string(group.join("memory.stat")).ok()?;
        let now = fs::read_to_string(group.join("memory.current")).ok()?;
        let part = |label| field(&stat, label).unwrap_or(0);
        let cached = part("active_file ") + part("inactive_file ");
        Some(now.trim().parse::<u64>().ok()?.saturating_sub(cached))
    };
    measured().unwrap_or(0)
}

/// Memory to expect from a command, from its last five runs, or None if it is new.
pub fn learned(rows: &[Job], key: &str) -> Option<u64> {
    let same = |j: &&Job| j.key.as_deref() == Some(key) && matches!(j.code, Some(0 | 137));
    let runs = rows.iter().rev().filter(same).filter_map(|j| j.needed);
    let most = runs.take(5).max()? as f64 * 1.3;
    let quarters = (most / (G / 4) as f64).ceil() as u64;
    Some(quarters.max(2) * (G / 4))
}

/// Memory the pool sets aside for a job. `mem` is the limit it is killed at.
pub fn booked(j: &Job) -> u64 {
    match j.expect {
        Some(expect) if j.state.held() => expect.max(using(j)),
        Some(expect) => expect,
        None => j.mem,
    }
}

/// Save the most a job has needed, so a restarted dispatcher still knows.
fn watch(j: &mut Job) -> Res<()> {
    // Jobs started by an older version were not watched from the start.
    let Some(before) = j.needed else { return Ok(()) };
    let now = using(j);
    if now > before {
        // Rounded up to 64M, so a growing job isn't saved at every look and never looks too small.
        j.needed = Some(now.next_multiple_of(G / 16));
        j.save()?;
    }
    Ok(())
}

/// Memory jobs could use if none were running.
fn available(rows: &[Job]) -> Res<i64> {
    let info = fs::read_to_string("/proc/meminfo")?;
    let free = field(&info, "MemAvailable:")
        .ok_or_else(|| Fail::Say("/proc/meminfo has no MemAvailable".into()))?;
    // A group that ended, or that no job has used yet, holds nothing.
    let stat = |path: PathBuf| fs::read_to_string(path.join("memory.stat")).unwrap_or_default();
    let part = |stat: &str, label| field(stat, label).unwrap_or(0);
    // Shared memory counts only for jobs that run. Files that ended jobs left in /tmp stay in
    // the slice's own total, and that memory is not coming back.
    let mut used = part(&stat(Path::new("/sys/fs/cgroup").join(SLICE)), "anon ");
    for j in rows.iter().filter(|j| j.state.held()) {
        used += part(&stat(group(j)), "shmem ");
    }
    for entry in fs::read_dir("/sys/fs/cgroup")? {
        let entry = entry?;
        if entry.file_name().to_string_lossy().starts_with("lxc.payload.") {
            let stat = stat(entry.path());
            used += part(&stat, "anon ") + part(&stat, "shmem ");
        }
    }
    Ok((free * 1024 + used) as i64 - FLOOR)
}

/// How much memory jobs could use if none were running.
fn capacity(rows: &[Job]) -> Res<i64> {
    Ok(available(rows)?.min(POOL.mem as i64))
}

/// Free cores, and free memory, which is negative when the server is short of it.
pub fn remaining(rows: &[Job]) -> Res<(Vec<usize>, i64)> {
    let held: Vec<_> = rows.iter().filter(|j| j.state.held()).collect();
    let taken: Vec<_> = held.iter().flat_map(|j| j.cores.iter().flatten()).collect();
    let cores = POOL.cores.iter().filter(|c| !taken.contains(c)).copied().collect();
    let reserved: u64 = held.iter().map(|j| booked(j)).sum();
    Ok((cores, capacity(rows)? - reserved as i64))
}

/// The most jobs of this kind that may run at once, if that many do.
fn crowded(rows: &[Job], j: &Job) -> Option<usize> {
    let kind = j.kind.as_deref()?;
    let (_, most) = KINDS.iter().find(|(name, _)| *name == kind)?;
    let same = rows.iter().filter(|r| r.state.held() && r.kind == j.kind).count();
    (same >= *most).then_some(*most)
}

/// Whether later jobs may go first, because this one can't start whatever they do.
fn passed(rows: &[Job], j: &Job) -> bool {
    crowded(rows, j).is_some() || j.oversized.is_some_and(|since| now() - since > PATIENCE)
}

/// Note since when each job is too large. Free memory moves, so a short dip must not count.
fn size_up(rows: &mut [Job], most: i64) -> Res<()> {
    for j in rows.iter_mut().filter(|j| j.state == State::Queued) {
        let fits = booked(j) as i64 <= most;
        if fits == j.oversized.is_some() {
            j.oversized = if fits { None } else { Some(now()) };
            j.save()?;
        }
    }
    Ok(())
}

/// The queued job that starts next.
pub fn next_up(rows: &[Job]) -> Option<&Job> {
    let queued = || rows.iter().filter(|j| j.state == State::Queued);
    queued().find(|j| !passed(rows, j)).or_else(|| queued().next())
}

/// Say in one line why a queued job hasn't started.
pub fn reason(rows: &[Job], j: &Job) -> Res<String> {
    let kind = j.kind.as_deref().unwrap_or_default();
    if let Some(most) = crowded(rows, j) {
        return Ok(format!("waits until fewer than {most} {kind} jobs are running"));
    }
    let size = |j: &Job| digits(gib(booked(j)), 3);
    let spare = |bytes: i64| gib(bytes.max(0) as u64);
    let most = capacity(rows)?;
    if booked(j) as i64 > most {
        let most = spare(most);
        return Ok(format!(
            "needs {}G, but only {most:.1}G would be free with nothing running",
            size(j)
        ));
    }
    let first = next_up(rows).unwrap_or(j);
    let (cores, mem) = remaining(rows)?;
    let mut short = Vec::new();
    if first.cpu > cores.len() {
        short.push(format!("{} CPU and {} are free", first.cpu, cores.len()));
    }
    if booked(first) as i64 > mem {
        short.push(format!("{}G and {:.1}G is free", size(first), spare(mem)));
    }
    let busy = overloaded(rows);
    let needs = if !short.is_empty() {
        format!("needs {}", short.join(", and "))
    } else if !busy.is_empty() {
        let stuck = BUSY.iter().filter_map(|(kind, _)| {
            let name = if *kind == "io" { "disk" } else { kind };
            Some(format!("{name} {:.0}%", busy.get(*kind)?))
        });
        let (minutes, stuck) = (HOLD / 60.0, stuck.collect::<Vec<_>>().join(" and "));
        format!("is held for up to {minutes} min while the server is stuck on {stuck} of the time")
    } else {
        "is about to start".into()
    };
    if first.id == j.id {
        return Ok(needs);
    }
    let what = if first.why.is_empty() { &first.name } else { &first.why };
    Ok(format!("is behind job {} ({what}), which {needs}", first.id))
}

/// Whether a job that fits should still wait because the server is overloaded.
fn hold(rows: &mut [Job], at: usize) -> Res<bool> {
    if overloaded(rows).is_empty() {
        return Ok(false);
    }
    let j = &mut rows[at];
    let since = match j.held {
        Some(since) => since,
        None => {
            let since = *j.held.insert(now());
            j.save()?;
            since
        }
    };
    Ok(now() - since < HOLD)
}

fn joined(prefix: &str, value: impl AsRef<std::ffi::OsStr>) -> OsString {
    let mut out = OsString::from(prefix);
    out.push(value);
    out
}

fn start(j: &mut Job, cores: Vec<usize>) -> Res<()> {
    let list = cores.iter().map(usize::to_string).collect::<Vec<_>>().join(",");
    j.state = State::Starting;
    j.cores = Some(cores);
    let started = now();
    j.started = Some(started);
    j.stalled = Some(pressure("total"));
    if j.machine.is_none() {
        j.needed = Some(0);
    }
    if let Some(hours) = j.hours {
        // The lease starts now, not when it was asked for.
        j.until = Some(started + hours * 3600.0);
    }
    j.save()?;

    let mut run = Command::new("/usr/bin/systemd-run");
    run.args([
        "--quiet",
        "--expand-environment=no",
        "--service-type=exec",
        "--remain-after-exit",
        "--uid=root",
    ]);
    run.arg(format!("--unit={}", j.unit()));
    run.arg(format!("--slice={SLICE}"));
    run.arg(joined("--working-directory=", &j.cwd));
    run.arg(joined("--setenv=PATH=", j.path.clone().unwrap_or_default()));
    run.arg(format!("--property=AllowedCPUs={list}"));
    run.arg(format!("--property=MemoryMax={}", j.mem));
    run.args(["--property=MemorySwapMax=0", "--property=OOMPolicy=kill"]);
    if let Some(machine) = &j.machine {
        // Runs however the unit ends, so a machine never outlives its reservation.
        run.arg("--property=TimeoutStopSec=40");
        run.arg(format!("--property=ExecStopPost={SELF} _stop {machine}"));
    } else {
        // If the server itself runs out of memory, a job goes before T3, SSH or a machine.
        run.args(["--property=TimeoutStopSec=2", "--property=OOMScoreAdjust=500"]);
    }
    run.arg(format!("--property=StandardOutput=append:{ROOT}/{}.log", j.id));
    run.arg(format!("--property=StandardError=append:{ROOT}/{}.log", j.id));
    // The shell reports a missing command as 127 in the job's own log.
    run.args(["--", "/bin/sh", "-c", "exec \"$@\"", "sh"]);
    run.args(j.argv.iter().flatten());

    let r = run.output()?;
    if r.status.success() {
        j.state = State::Running;
        return j.save();
    }
    j.note(text(&r.stderr).trim())?;
    systemctl(&["reset-failed", &j.unit()])?;
    j.finish(State::Failed, 126)
}

/// Record what a job used and how busy the server was, to size later jobs.
fn measure(j: &mut Job, shown: &HashMap<String, String>) {
    // systemd says "[not set]" for a job too short to measure.
    let number = |key: &str| shown.get(key)?.parse::<u64>().ok();
    let ended = now();
    let seconds = (ended - j.started.unwrap_or(ended)).max(0.001);
    j.ended = Some(ended);
    j.peak = number("MemoryPeak").or(j.peak);
    if shown.get("Result").is_some_and(|r| r == "oom-kill") {
        // It wanted more than it got, so the next run must get more.
        j.needed = j.needed.map(|needed| needed.max(j.mem));
    }
    j.cpu_seconds = number("CPUUsageNSec").map(|n| n as f64 / 1e9).or(j.cpu_seconds);
    if let Some(before) = j.stalled.take().filter(|before| !before.is_empty()) {
        let share = |(kind, after): (String, f64)| {
            let percent = (after - before.get(&kind)?) / 1e4 / seconds;
            Some((kind, (percent * 10.0).round() / 10.0))
        };
        j.busy = Some(pressure("total").into_iter().filter_map(share).collect());
    }
}

fn maintain(j: &mut Job) -> Res<()> {
    watch(j)?;
    let shown = show(j)?;
    let get = |key: &str| shown.get(key).map_or("", String::as_str);
    let gone = get("LoadState") == "not-found";
    let unit = j.unit();
    if j.state == State::Cancelling {
        if gone || matches!(get("ActiveState"), "inactive" | "failed") {
            systemctl(&["reset-failed", &unit])?;
            return j.finish(State::Cancelled, 130);
        }
        systemctl(&["stop", "--no-block", &unit])?;
    } else if gone && let Some(code) = j.result {
        // The dispatcher was restarted after it stopped the unit.
        return end(j, code);
    } else if gone && j.state == State::Starting {
        j.state = State::Queued;
        return j.save();
    } else if gone {
        j.note("lost, probably because the machine restarted")?;
        return j.finish(State::Failed, 125);
    } else if get("ActiveState") == "failed" || get("SubState") == "exited" {
        let code = match j.result {
            Some(code) => code,
            None => {
                let status = get("ExecMainStatus");
                let bad = |_| Fail::Say(format!("{unit} has exit status {status:?}"));
                let mut code: i32 = status.parse().map_err(bad)?;
                if get("ExecMainCode") != "1" {
                    code += 128;
                }
                if get("Result") == "oom-kill" {
                    code = 137;
                    let limit = digits(gib(j.mem), 6);
                    j.note(&format!("killed for going over its {limit}G memory limit"))?;
                }
                measure(j, &shown);
                j.result = Some(code);
                // Saved first, because the unit's own record goes away when it stops.
                j.save()?;
                code
            }
        };
        // Stopping also ends anything the command left in the background.
        systemctl(&["stop", &unit])?;
        systemctl(&["reset-failed", &unit])?;
        return end(j, code);
    } else if j.state == State::Starting {
        j.state = State::Running;
        return j.save();
    }
    Ok(())
}

fn end(j: &mut Job, code: i32) -> Res<()> {
    j.finish(if code == 0 { State::Done } else { State::Failed }, code)
}

fn tick(done: &mut BTreeSet<i64>) -> Res<()> {
    let mut rows = store::unfinished(done)?;
    if rows.is_empty() {
        store::remove(&store::flag())?;
    }
    for j in rows.iter_mut().filter(|j| j.state.held()) {
        maintain(j)?;
    }
    // All of them, since the loop below stops at the first one that has to wait.
    if rows.iter().any(|j| j.state == State::Queued) {
        let most = capacity(&rows)?;
        size_up(&mut rows, most)?;
    }
    // Strictly first in, first out, so a large job is never starved by small ones.
    for i in 0..rows.len() {
        if rows[i].state != State::Queued || passed(&rows, &rows[i]) {
            continue;
        }
        let (mut cores, mem) = remaining(&rows)?;
        if rows[i].cpu > cores.len() || booked(&rows[i]) as i64 > mem || hold(&mut rows, i)? {
            return Ok(());
        }
        cores.truncate(rows[i].cpu);
        start(&mut rows[i], cores)?;
    }
    Ok(())
}

pub fn dispatch() -> Res<()> {
    let mut done = BTreeSet::new();
    loop {
        if store::flag().exists() {
            let _queue = store::lock()?;
            tick(&mut done)?;
        } else {
            // Files can be deleted unseen while nothing runs.
            done.clear();
        }
        sleep(Duration::from_millis(250));
    }
}
