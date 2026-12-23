//! `boxjobs run`: submit, wait and show the output, as if the command ran here.

use std::fs::File;
use std::io::{self, Write};
use std::process::exit;
use std::thread::spawn;

use crate::cli::Args;
use crate::queue;
use crate::store::{self, Job, State};
use crate::text::digits;
use crate::{Res, cancel, enqueue, gib, now, pause};

/// Messages go to stderr. A closed one must not end the job.
fn tell(text: &str) {
    let _ = writeln!(io::stderr(), "boxjobs: {text}");
}

/// Hold back the signals that should cancel the job, and return them.
fn hold_back_stops() -> (libc::sigset_t, Vec<i32>) {
    // SAFETY: the set is initialised by sigemptyset before use, and all pointers are to locals.
    unsafe {
        let mut set: libc::sigset_t = std::mem::zeroed();
        libc::sigemptyset(&mut set);
        let mut stops = Vec::new();
        for signal in [libc::SIGINT, libc::SIGTERM, libc::SIGHUP] {
            let mut now: libc::sigaction = std::mem::zeroed();
            libc::sigaction(signal, std::ptr::null(), &mut now);
            // `nohup` and shell background jobs ignore some of these, and should keep doing so.
            if now.sa_sigaction != libc::SIG_IGN {
                libc::sigaddset(&mut set, signal);
                stops.push(signal);
            }
        }
        libc::pthread_sigmask(libc::SIG_BLOCK, &set, std::ptr::null_mut());
        (set, stops)
    }
}

/// Cancel the job unless it has ended.
fn abandon(id: i64) -> Res<()> {
    let _queue = store::lock()?;
    let mut j = store::read(id)?;
    if j.code.is_none() { cancel(&mut j) } else { Ok(()) }
}

/// What a finished job took, next to what it asked for.
fn used(j: &Job) -> String {
    let (id, state) = (j.id, j.state.name());
    let (Some(ended), Some(started)) = (j.ended, j.started) else {
        return format!("job {id} {state}");
    };
    let seconds = ended - started;
    let mut text = format!("job {id} {state} in {seconds:.0}s");
    if let Some(needed) = j.needed {
        text += &format!(", needed {:.1}G of {}G", gib(needed), digits(gib(j.mem), 3));
    }
    if let Some(cpu) = j.cpu_seconds {
        text += &format!(" and {:.1} of {} CPU", cpu / seconds.max(1.0), j.cpu);
    }
    text
}

/// Why the job hasn't started, or None if it has.
fn waiting(id: i64) -> Res<Option<String>> {
    let _queue = store::lock()?;
    let mut rows = store::jobs()?;
    rows.retain(|j| j.code.is_none());
    let mine = rows.iter().find(|j| j.id == id && j.state == State::Queued);
    mine.map(|j| queue::reason(&rows, j)).transpose()
}

/// Copy a job's output as it appears, and return the finished job.
fn follow(id: i64) -> Res<Job> {
    let mut told = false;
    let mut log = File::open(store::log(id))?;
    loop {
        // Read the state first, so the output that follows is complete once it has ended.
        let j = store::read(id)?;
        io::copy(&mut log, &mut io::stdout())?;
        io::stdout().flush()?;
        if j.code.is_some() {
            return Ok(j);
        }
        if j.state == State::Queued && !told && now() - j.added > 1.0 {
            // Printing can block, so it never happens while holding the queue.
            if let Some(why) = waiting(id)? {
                tell(&format!("job {id} is waiting: it {why}"));
                told = true;
            }
        }
        pause();
    }
}

pub fn run(a: &Args) -> Res<u8> {
    // Held back until the job's ID is known, or nothing could cancel it.
    let (set, stops) = hold_back_stops();
    let id = {
        let _queue = store::lock()?;
        enqueue(a)?.id
    };
    if !stops.is_empty() {
        // Its own thread, because writing the output can block for as long as the reader likes.
        spawn(move || {
            let mut signal = 0;
            // SAFETY: both pointers are to values this thread owns.
            unsafe { libc::sigwait(&set, &mut signal) };
            let cancelled = abandon(id);
            if cancelled.is_err() {
                tell(&format!("job {id} could not be cancelled"));
            }
            exit(128 + signal);
        });
    }
    let j = match follow(id) {
        Ok(j) => j,
        Err(e) => {
            // Nobody is left to read the result.
            abandon(id)?;
            return Err(e);
        }
    };
    tell(&used(&j));
    Ok(j.code.unwrap_or(1) as u8)
}
