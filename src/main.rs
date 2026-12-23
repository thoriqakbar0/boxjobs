//! Shares this server between agents: queued jobs, small Linux machines and port numbers.

mod cli;
mod machines;
mod queue;
mod run;
mod store;
mod text;

use std::ffi::{CString, OsStr, OsString};
use std::fs::{self, File};
use std::io::{self, Write};
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode, Stdio};
use std::thread::sleep;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use cli::{Args, Stop};
use queue::POOL;
use store::{Job, State};
use text::{Text, clock, digits, quoted};

const G: u64 = 1 << 30;
const SELF: &str = "/usr/local/bin/boxjobs";

pub enum Fail {
    /// Explain on stderr and exit 1.
    Say(String),
    /// Show the usage too and exit 2.
    Usage(String),
}

type Res<T> = Result<T, Fail>;

impl From<io::Error> for Fail {
    fn from(e: io::Error) -> Self {
        Self::Say(e.to_string())
    }
}

/// Print a line. Unlike `println!`, a closed pipe is an error and not a panic.
#[macro_export]
macro_rules! say {
    ($($part:tt)*) => {
        std::io::Write::write_fmt(&mut std::io::stdout(), format_args!("{}\n", format_args!($($part)*)))?
    };
}

fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map_or(0.0, |d| d.as_secs_f64())
}

fn pause() {
    sleep(Duration::from_millis(250));
}

fn caller() -> Text {
    Text(std::env::var_os("T3CODE_THREAD_ID").unwrap_or_default())
}

fn gib(bytes: u64) -> f64 {
    bytes as f64 / G as f64
}

fn guard(owner: &Text, force: bool) -> Res<()> {
    let caller = caller();
    if owner.is_empty() || caller.is_empty() || *owner == caller || force {
        return Ok(());
    }
    Err(Fail::Say(format!("This belongs to T3 thread {owner}. Ask it first, or use --force.")))
}

fn thread(owner: &Text) -> String {
    if owner.is_empty() { "no thread".into() } else { format!("thread {owner}") }
}

/// Queue a job, or a machine's reservation. `extra` holds the fields only one of them has.
fn add(a: &Args, rows: &[Job], mem: u64, extra: Job) -> Res<Job> {
    let cpu = usize::try_from(a.cpu).unwrap_or(0);
    if cpu == 0 || cpu > POOL.cores.len() || mem == 0 || mem > POOL.mem {
        let (cores, mem) = (POOL.cores.len(), digits(gib(POOL.mem), 6));
        return Err(Fail::Usage(format!("ask for up to {cores} CPU and {mem}G")));
    }
    let path = std::env::var_os("PATH").ok_or_else(|| Fail::Say("PATH is not set".into()))?;
    let cwd = std::env::current_dir()?;
    store::prune(rows)?;
    let id = rows.last().map_or(1, |j| j.id + 1);
    store::touch(&store::log(id))?;
    let mut j = Job {
        id,
        path: Some(Text(path)),
        cwd: Text::new(cwd),
        cpu,
        mem,
        owner: caller(),
        why: a.why.clone(),
        added: now(),
        ..extra
    };
    if j.machine.is_some() {
        j.argv = Some(vec![Text::new(SELF), Text::new("_machine"), Text::new(id.to_string())]);
    }
    j.save()?;
    store::touch(&store::flag())?;
    Ok(j)
}

/// The limit `run` gives a command it hasn't seen finish.
const UNKNOWN: u64 = 6 * G;

/// Queue the command that was given.
fn enqueue(a: &Args) -> Res<Job> {
    let rows = store::jobs()?;
    if a.argv.first().is_none_or(|command| command.is_empty()) {
        return Err(Fail::Usage("give a command after --".into()));
    }
    let key = same_work(&a.argv)?;
    let expect = queue::learned(&rows, &key);
    let chosen = || expect.map_or(UNKNOWN, |e| (2 * e).max(e + 2 * G)).min(POOL.mem);
    let mem = a.mem.unwrap_or_else(chosen);
    let extra = Job {
        name: cli::base_name(&a.argv[0]),
        argv: Some(a.argv.iter().map(Text::new).collect()),
        key: Some(key),
        expect: expect.map(|e| e.min(mem)),
        kind: a.kind.map(str::to_owned),
        ..Job::default()
    };
    add(a, &rows, mem, extra)
}

fn submit(a: &Args) -> Res<()> {
    let _queue = store::lock()?;
    say!("{}", enqueue(a)?.id);
    Ok(())
}

fn cancel(j: &mut Job) -> Res<()> {
    if j.state == State::Queued {
        return j.finish(State::Cancelled, 130);
    }
    if j.state.held() {
        j.state = State::Cancelling;
        return j.save();
    }
    Ok(())
}

fn cancel_job(a: &Args) -> Res<()> {
    let _queue = store::lock()?;
    let mut j = store::read(a.id)?;
    guard(&j.owner, a.force)?;
    cancel(&mut j)
}

fn logs(a: &Args) -> Res<()> {
    store::read(a.id)?;
    io::copy(&mut File::open(store::log(a.id))?, &mut io::stdout())?;
    Ok(())
}

fn wait(a: &Args) -> Res<u8> {
    loop {
        if let Some(code) = store::read(a.id)?.code {
            return Ok(code as u8);
        }
        pause();
    }
}

fn machine_name(name: &str) -> bool {
    let letter = |b: &u8| b.is_ascii_lowercase();
    let bytes = name.as_bytes();
    (2..=42).contains(&bytes.len())
        && bytes.first().is_some_and(letter)
        && bytes.last() != Some(&b'-')
        && bytes.iter().all(|b| letter(b) || b.is_ascii_digit() || *b == b'-')
        && name != "base"
}

/// The machine's reservation, made if it has none. None while an old one is being stopped.
fn reserve(a: &Args) -> Res<Option<Job>> {
    let _queue = store::lock()?;
    let rows = store::jobs()?;
    if let Some(j) = machines::lease(&rows, &a.name) {
        guard(&j.owner, a.force)?;
        return Ok((!machines::stopping(j)).then(|| j.clone()));
    }
    if let Some(old) = machines::find(&a.name)? {
        guard(&Text::new(old.owner()), a.force)?;
    }
    let mount = match a.mount.as_ref().filter(|m| !m.is_empty()) {
        Some(m) => Text::new(fs::canonicalize(&m.0).map_err(|e| Fail::Say(format!("{m}: {e}")))?),
        None => Text::default(),
    };
    let extra = Job {
        name: Text::new(&a.name),
        machine: Some(a.name.clone()),
        until: Some(now() + a.hours * 3600.0),
        hours: Some(a.hours),
        mount: Some(mount),
        keep: Some(a.keep),
        disk: a.disk,
        ..Job::default()
    };
    add(a, &rows, a.mem.unwrap_or_default(), extra).map(Some)
}

fn up(a: &Args) -> Res<u8> {
    if !machine_name(&a.name) {
        return Err(Fail::Usage("use a machine name such as shop-api".into()));
    }
    let mut told = false;
    let id = loop {
        if let Some(j) = reserve(a)? {
            break j.id;
        }
        if !told {
            say!("Waiting for {} to stop before starting it again.", a.name);
            told = true;
        }
        pause();
    };
    told = false;
    let j = loop {
        let j = store::read(id)?;
        if j.ip.is_some() || j.code.is_some() {
            break j;
        }
        if j.state == State::Queued && !told && now() - j.added > 2.0 {
            say!("Waiting for room. Run `boxjobs status` to see who holds what.");
            told = true;
        }
        pause();
    };
    if let Some(code) = j.code {
        eprintln!("{}", String::from_utf8_lossy(&fs::read(store::log(id))?));
        return Ok(if code == 0 { 1 } else { code as u8 });
    }
    let running = machines::find(&a.name)?.is_some_and(|m| m.status == "Running");
    if machines::stopping(&j) || !running {
        let name = &a.name;
        return Err(Fail::Say(format!("{name} is being stopped. Run `boxjobs up {name}` again")));
    }
    // The machine may have been running already, so its options were not applied at start.
    machines::configure(&a.name, a.keep, a.disk)?;
    let (ip, until) = (j.ip.unwrap_or_default(), clock(j.until.unwrap_or_default()));
    say!("{} is ready at {ip} until {until}", a.name);
    say!("Run commands with: incus exec {} -- COMMAND", a.name);
    say!("When it stops: {}", machines::get(&a.name)?.fate()?);
    Ok(0)
}

fn down(a: &Args) -> Res<()> {
    let held = {
        let _queue = store::lock()?;
        let j = machines::lease(&store::jobs()?, &a.name).cloned();
        let found = machines::find(&a.name)?;
        let owner = match (&j, &found) {
            (Some(j), _) => j.owner.clone(),
            (None, Some(m)) => Text::new(m.owner()),
            (None, None) => return Err(Fail::Say(format!("Unknown machine {}", a.name))),
        };
        guard(&owner, a.force)?;
        if let Some(mut j) = j.clone() {
            cancel(&mut j)?;
        }
        j
    };
    if let Some(j) = held {
        while store::read(j.id)?.code.is_none() {
            pause();
        }
    }
    if a.action == "rm" {
        // Checked and deleted under one lock, or `up` could start it again in between.
        let _queue = store::lock()?;
        if machines::lease(&store::jobs()?, &a.name).is_some() {
            let name = &a.name;
            return Err(Fail::Say(format!("{name} was started again, so it was not deleted")));
        }
        if machines::find(&a.name)?.is_some() {
            machines::incus(&["delete", "--force", &a.name])?;
        }
        return store::forget(&a.name);
    }
    if let Some(m) = machines::find(&a.name)? {
        say!("{} is stopped, {}", a.name, m.fate()?);
    }
    Ok(())
}

fn renew(a: &Args) -> Res<()> {
    let queue = store::lock()?;
    let rows = store::jobs()?;
    let j = machines::lease(&rows, &a.name);
    let mut j = j.ok_or_else(|| Fail::Say(format!("{} is not running", a.name)))?.clone();
    guard(&j.owner, a.force)?;
    if machines::stopping(&j) {
        let name = &a.name;
        let again = format!("Start it again with `boxjobs up {name}`");
        return Err(Fail::Say(format!("{name} is stopping. {again}")));
    }
    let until = now() + a.hours * 3600.0;
    j.hours = Some(a.hours);
    j.until = Some(until);
    j.save()?;
    drop(queue);
    say!("{} now runs until {}", a.name, clock(until));
    Ok(())
}

fn expose(a: &Args) -> Res<()> {
    let _queue = store::lock()?;
    let m = machines::get(&a.name)?;
    guard(&Text::new(m.owner()), a.force)?;
    let n = store::port_for(Text::new(format!("{}:{}", a.name, a.port)))?;
    let device = format!("port{}", a.port);
    if !m.has_device(&device) {
        let listen = format!("listen=tcp:127.0.0.1:{n}");
        let connect = format!("connect=tcp:127.0.0.1:{}", a.port);
        machines::incus(&[
            "config", "device", "add", &a.name, &device, "proxy", &listen, &connect,
        ])?;
    }
    say!("{n}");
    Ok(())
}

/// The Git project around the current folder, or the folder itself.
fn project() -> Res<PathBuf> {
    let here = std::env::current_dir()?;
    let found = here.ancestors().find(|d| d.join(".git").exists());
    Ok(found.unwrap_or(&here).to_owned())
}

/// A key shared by runs of one command in any worktree of a project. Holds no arguments.
fn same_work(argv: &[OsString]) -> Res<String> {
    let top = project()?;
    let here = std::env::current_dir()?;
    let here = here.strip_prefix(&top).unwrap_or(&here);
    let here = if here.as_os_str().is_empty() { Path::new(".") } else { here };
    let mut repo = top.clone().into_os_string();
    let link = top.join(".git");
    if link.is_file() {
        let text = fs::read_to_string(&link)?;
        let target = top.join(text.trim_start_matches("gitdir:").trim());
        let target = fs::canonicalize(&target).unwrap_or(target).into_os_string();
        let main = text::split(target.as_bytes(), b"/.git/").swap_remove(0);
        repo = OsStr::from_bytes(main).to_owned();
    }
    let word = |arg: &OsString| {
        let parts = text::split(arg.as_bytes(), top.as_os_str().as_bytes());
        Text(OsString::from_vec(parts.join(&b'.'))).json()
    };
    let words = argv.iter().map(word).collect::<Vec<_>>().join(", ");
    let whole = format!("[{}, {}, [{words}]]", Text(repo).json(), Text::new(here).json());
    // coreutils has this, so it needs no extra crate.
    let mut sum =
        Command::new("/usr/bin/sha256sum").stdin(Stdio::piped()).stdout(Stdio::piped()).spawn()?;
    // Dropped at the end of this line, which tells it that the text is complete.
    sum.stdin.take().map_or(Ok(()), |mut to| to.write_all(whole.as_bytes()))?;
    let hash = queue::text(&sum.wait_with_output()?.stdout);
    let short = hash.get(..16).ok_or_else(|| Fail::Say("sha256sum gave no hash".into()))?;
    Ok(short.to_owned())
}

fn port(a: &Args) -> Res<()> {
    let _queue = store::lock()?;
    let mut key = project()?.into_os_string();
    key.push(":");
    key.push(&a.service);
    say!("{}", store::port_for(Text(key))?);
    Ok(())
}

fn show_ports() -> Res<()> {
    let _queue = store::lock()?;
    let mut ports: Vec<_> = store::ports()?.into_iter().collect();
    ports.sort_by_key(|(_, n)| *n);
    for (key, n) in ports {
        say!("{n} {} {key}", if store::in_use(n) { "in use" } else { "idle" });
    }
    Ok(())
}

fn list() -> Res<()> {
    let _queue = store::lock()?;
    say!("ID STATE CPU MEM EXIT COMMAND");
    for j in store::jobs()? {
        let code = j.code.map_or("-".into(), |c| c.to_string());
        let (state, size, name) = (j.state.name(), digits(gib(j.mem), 3), quoted(&j.name.0));
        say!("{} {state} {} {size}G {code} {name}", j.id, j.cpu);
    }
    Ok(())
}

fn status() -> Res<()> {
    let _queue = store::lock()?;
    let rows = store::jobs()?;
    let (cores, mem) = queue::remaining(&rows)?;
    let queued = rows.iter().filter(|j| j.state == State::Queued).count();
    let running = rows.iter().filter(|j| j.state.held()).count();
    let (total, size) = (POOL.cores.len(), digits(gib(POOL.mem), 6));
    let free = gib(mem.max(0) as u64);
    say!("Pool {total} CPU {size}G | free {} CPU {free:.1}G", cores.len());
    say!("{running} running, {queued} queued");
    if let Some(first) = queue::next_up(&rows) {
        say!("Next: job {} {}", first.id, queue::reason(&rows, first)?);
    }
    for j in rows.iter().filter(|j| j.code.is_none()) {
        let kind = if j.machine.is_some() { "machine" } else { "job" };
        let when = match j.until {
            _ if j.state == State::Queued && j.hours.is_some() => {
                format!("for {}h once it starts", digits(j.hours.unwrap_or_default(), 6))
            }
            Some(until) => format!("until {}", clock(until)),
            None => format!("since {}", clock(j.added)),
        };
        let (state, who, booked) = (j.state.name(), thread(&j.owner), queue::booked(j));
        let mut mem = format!("{}G", digits(gib(booked.min(j.mem)), 3));
        if booked < j.mem {
            mem += &format!(", limit {}G", digits(gib(j.mem), 3));
        }
        let (id, name, cpu, why) = (j.id, &j.name, j.cpu, &j.why);
        say!("  {id} {kind} {name} | {state} | {cpu} CPU {mem} | {when} | {who} | {why}");
    }
    for m in machines::settled()? {
        if machines::lease(&rows, &m.name).is_none() {
            let (state, fate, who) =
                (m.status.to_lowercase(), m.fate()?, thread(&Text::new(m.owner())));
            say!("  machine {} | {state}, no reservation | {fate} | {who}", m.name);
        }
    }
    if !queue::systemctl(&["is-active", "--quiet", "boxjobs"])?.status.success() {
        say!("WARNING: boxjobs.service is not running, so nothing will start");
    }
    Ok(())
}

/// Bytes in total, used, and free for use, on the disk that holds a folder.
fn disk_usage(path: &str) -> Res<(u64, u64, u64)> {
    let name = CString::new(Path::new(path).as_os_str().as_bytes())
        .map_err(|e| Fail::Say(e.to_string()))?;
    // SAFETY: statvfs is plain numbers, so zero is valid, and both pointers outlive the call.
    let (result, d) = unsafe {
        let mut d: libc::statvfs = std::mem::zeroed();
        (libc::statvfs(name.as_ptr(), &mut d), d)
    };
    if result != 0 {
        return Err(Fail::Say(format!("{path}: {}", io::Error::last_os_error())));
    }
    let used = (d.f_blocks - d.f_bfree) * d.f_frsize;
    Ok((d.f_blocks * d.f_frsize, used, d.f_bavail * d.f_frsize))
}

fn disk() -> Res<()> {
    let disks =
        [("main", "/"), ("temporary, held in memory", "/tmp"), ("machines", machines::POOL)];
    for (name, path) in disks {
        let (total, used, free) = disk_usage(path)?;
        let full = match used as f64 / (used + free) as f64 >= 0.8 {
            true => " | NEARLY FULL, remove what you no longer need",
            false => "",
        };
        say!("{path} ({name}) | {:.0}G free of {:.0}G{full}", gib(free), gib(total));
    }
    for m in machines::settled()? {
        let size = match m.usage() {
            Some(bytes) => format!("{:.1}G beyond the base image", bytes as f64 / G as f64),
            None => "size unknown".into(),
        };
        let cap = match m.disk_limit() {
            Some(limit) => match limit.parse::<u64>() {
                Ok(bytes) => format!("limit {}G", digits(gib(bytes), 6)),
                Err(_) => format!("limit {limit}"),
            },
            None => "limit none".into(),
        };
        let (state, fate, who) =
            (m.status.to_lowercase(), m.fate()?, thread(&Text::new(m.owner())));
        say!("  machine {} | {size}, {cap} | {state}, {fate} | {who}", m.name);
    }
    Ok(())
}

fn command(args: &[OsString]) -> Res<u8> {
    // systemd units call these. They are not in the help.
    let words: Vec<_> = args.iter().map(|a| a.to_str().unwrap_or_default()).collect();
    match words[..] {
        ["_dispatch"] => return queue::dispatch().map(|()| 0),
        ["_sweep"] => return machines::sweep().map(|()| 0),
        ["_stop", name, ..] => return machines::stop(name).map(|()| 0),
        ["_machine", id, ..] => {
            let id = id.parse().map_err(|_| Fail::Say(format!("{id:?} is not a job")))?;
            return machines::run(id).map(|()| 0);
        }
        _ => {}
    }
    let a = match cli::parse(args) {
        Ok(a) => a,
        Err(Stop::Help(text)) => {
            io::Write::write_all(&mut io::stdout(), text.as_bytes())?;
            return Ok(0);
        }
        Err(Stop::Wrong(name, problem)) => {
            eprintln!("{}", cli::complaint(name, &problem));
            return Ok(2);
        }
    };
    match a.action {
        "up" => return up(&a),
        "run" => return run::run(&a),
        "wait" => return wait(&a),
        "submit" => submit(&a),
        "logs" => logs(&a),
        "cancel" => cancel_job(&a),
        "down" | "rm" => down(&a),
        "renew" => renew(&a),
        "expose" => expose(&a),
        "port" => port(&a),
        "ports" => show_ports(),
        "disk" => disk(),
        "list" => list(),
        _ => status(),
    }?;
    Ok(0)
}

fn main() -> ExitCode {
    // SAFETY: umask can't fail, and no other thread has started.
    unsafe { libc::umask(0o077) };
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    let result = fs::create_dir_all(store::ROOT).map_err(Fail::from).and_then(|()| command(&args));
    match result {
        Ok(code) => ExitCode::from(code),
        Err(Fail::Say(problem)) => {
            eprintln!("{problem}");
            ExitCode::from(1)
        }
        Err(Fail::Usage(problem)) => {
            eprintln!("{}", cli::complaint("boxjobs", &problem));
            ExitCode::from(2)
        }
    }
}
