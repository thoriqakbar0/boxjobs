#!/usr/bin/python3 -I
"""Shares this server between agents: queued jobs, small Linux machines and port numbers."""

import argparse
import contextlib
import fcntl
import fnmatch
import hashlib
import json
import math
import os
import re
import shutil
import signal
import socket
import subprocess as sp
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path("/root/.local/state/boxjobs")
FLAG = ROOT / "active"
# What stops the dispatcher from doing its work. In memory, so a full disk can't hide it.
PROBLEM = Path("/run/boxjobs.problem")
# Which projects go first. The only place that says so: no command can choose or raise a level.
ORDER = Path("/etc/boxjobs.json")
G = 1024**3
# Cores 0-3 and 12 GiB stay free for T3, its agents, SSH and the system.
CORES = range(4, os.cpu_count())
RAM = (os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // G - 12) * G
SLICE = "boxjobs.slice"
HELD = {"starting", "running", "cancelling"}
STATES = HELD | {"queued", "cancelled", "done", "failed"}
KEEP = 500
PORTS = range(20000, 30000)
# A machine's disk limit counts the 1.5 GiB base image too.
DISK = 20 * G
# Stopped machines are deleted after this many days, unless started with --keep.
IDLE_DAYS = 3
DISKS = {
    "main": "/",
    "temporary, held in memory": "/tmp",
    "machines": "/var/lib/incus/storage-pools/default",
}
SELF = "/usr/local/bin/boxjobs"
# The limit `run` gives a command it hasn't seen finish.
UNKNOWN = 6 * G
# The cores `run` gives a command it hasn't timed, and the most it picks by itself.
USUAL = 4
# Memory kept free on top of what running jobs are expected to need, in case they grow.
FLOOR = 2 * G
# New jobs wait while every task was stuck on one of these for this percent of the last minute.
# Healthy work reached 0.8 for memory and 6 for disk. Real stalls began at 3.6 and 30.
BUSY = {"memory": 2, "io": 10}
# The first job in line goes anyway after this many seconds, so a long stall can't stop the queue.
HOLD = 600
# How many jobs of each kind run at once, whatever else is free.
KINDS = {"browser": 3}
# A machine that has no address after this many seconds has failed to start.
BOOT = 180
# Others pass a job once it has needed more than the server can free for this many seconds.
PATIENCE = 60
# Later jobs that fit may start before an earlier one until it has waited this many seconds.
# After that nothing passes it, so small jobs can't keep a large one waiting for ever.
WAIT = 600
# Jobs are stopped after this many hours, unless they ask for another limit.
LIMIT = 2
# A job of a lower level that waited this many minutes goes before all but the first level.
# The settings file can say otherwise.
TURN = 30
# When memory runs out, jobs (500) go first, then machines, then the first level and agents (300),
# and T3 (100) last.
JOB_OOM = 500
MACHINE_OOM = 450
FIRST_OOM = 300
# The share of a busy CPU a machine gets, against 100 for T3. It is the same for all jobs together.
MACHINE_CPU = 50
FIRST_CPU = 100
CALLER = os.environ.get("T3CODE_THREAD_ID", "")


@contextlib.contextmanager
def queue():
    with (ROOT / "lock").open("a") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield


def replace(name, text):
    """Write a whole file. A sudden reset leaves the old one or the new one, never half of one."""
    tmp = (ROOT / name).with_suffix(".tmp")
    with tmp.open("w") as out:
        out.write(text)
        out.flush()
        os.fsync(out.fileno())
    tmp.replace(ROOT / name)


def save(job):
    replace(f"{job['id']}.json", json.dumps(job))


class Damaged(Exception):
    """A saved job that can't be used."""


TEXT = {"name", "cwd", "owner", "why", "path", "key", "kind", "machine", "mount", "ip"}
WHOLE = {"id", "cpu", "mem", "expect", "needed", "peak", "result", "code"}
NUMBER = {"added", "started", "ended", "until", "hours", "oversized", "held", "cpu_seconds"}


def check(i, j):
    """Refuse a job with missing or wrong fields, which would fail later among the good ones."""
    if not isinstance(j, dict):
        raise Damaged("not a job")
    need = {"id", "state", "name", "cpu", "mem"}
    if "code" not in j:
        need |= {"cwd", "owner", "why", "added"}
        need |= {"argv", "path"} if j.get("state") == "queued" else {"cores", "started"}
    if missing := sorted(need - j.keys()):
        raise Damaged(f"no {missing[0]}")
    for names, kind in ((TEXT, str), (WHOLE, int), (NUMBER, (int, float))):
        for name in sorted(names & j.keys()):
            if not isinstance(j[name], kind):
                raise Damaged(f"wrong {name}")
    for name, kind in (("argv", str), ("cores", int)):
        values = j.get(name, [])
        if not isinstance(values, list) or not all(isinstance(v, kind) for v in values):
            raise Damaged(f"wrong {name}")
    if j["id"] != i or j["state"] not in STATES or j.get("kind", "browser") not in KINDS:
        raise Damaged("wrong id, state or kind")
    return j


def load(i):
    try:
        return check(i, json.loads((ROOT / f"{i}.json").read_text()))
    except (ValueError, RecursionError, IsADirectoryError) as e:
        raise Damaged(str(e)) from e


def read(i):
    try:
        return load(i)
    except FileNotFoundError:
        raise SystemExit(f"Unknown job {i}") from None
    except Damaged as e:
        raise SystemExit(f"{ROOT}/{i}.json can't be read: {e}") from None


def saved():
    # The dispatcher calls this all the time, and glob() takes ten times as long.
    names = (name[:-5] for name in os.listdir(ROOT) if name.endswith(".json"))
    return {int(name) for name in names if name.isascii() and name.isdigit()}


# Jobs that were left out because their file is damaged, and why.
DAMAGED = {}


def readable(ids):
    """These jobs in order, without damaged ones, so a bad file can't stop the others."""
    rows = []
    for i in sorted(ids):
        try:
            rows.append(load(i))
            DAMAGED.pop(i, None)
        except Damaged as e:
            DAMAGED[i] = f"{ROOT}/{i}.json can't be read, so job {i} is left out: {e}"
    return rows


def jobs():
    return readable(saved())


def unfinished(done):
    """Jobs without an exit code. Adds the finished ones to `done`, so each is read only once."""
    ids = saved()
    # A file deleted by hand frees its number, and a new job with that number must still start.
    # This misses one deleted and made again between two looks, which no command does.
    done &= ids
    for i in DAMAGED.keys() - ids:
        del DAMAGED[i]
    rows = readable(ids - done)
    done |= {j["id"] for j in rows if "code" in j}
    return [j for j in rows if "code" not in j]


def note(j, text):
    """Add a line to the job's log, once even if saving the job fails and is tried again."""
    line = f"boxjobs: {text}\n".encode(errors="replace")
    with (ROOT / f"{j['id']}.log").open("a+b") as log:
        log.seek(max(0, log.tell() - len(line)))
        if log.read() != line:
            log.write(line)


class Order:
    """The levels in the settings file. Without a usable file, all jobs are on one level."""

    def __init__(self):
        self.stamp = self.problem = None
        self.levels = []
        self.turn = TURN * 60
        self.refresh()

    def refresh(self):
        """Read the file if it changed. Returns whether it did."""
        try:
            s = ORDER.stat()
            stamp = (s.st_mtime_ns, s.st_size, s.st_ino)
        except OSError as e:
            stamp = str(e)
        if stamp == self.stamp:
            return False
        self.stamp = stamp
        self.levels, self.turn, self.problem = [], TURN * 60, None
        try:
            self.levels, self.turn = levels(json.loads(ORDER.read_text()))
        except (OSError, ValueError, RecursionError) as e:
            self.problem = f"{ORDER} can't be used, so no project goes first: {e}"
        return True

    def level(self, j):
        """The place of the first level that this job belongs to, counted from 0."""
        found = (n for n, level in enumerate(self.levels) if belongs(level, j))
        return next(found, len(self.levels))

    def name(self, j):
        n = self.level(j)
        return self.levels[n]["name"] if n < len(self.levels) else "no listed project"

    def first(self, j):
        return bool(self.levels) and self.level(j) == 0

    def due(self, j):
        """Whether a job of a lower level has waited so long that it gets the next turn."""
        waited = time.time() - j["added"] >= self.turn
        return bool(self.levels) and waited and not self.first(j)

    def line(self, rows):
        """The queued jobs in the order in which they get their turn."""
        queued = [j for j in rows if j["state"] == "queued"]
        return sorted(queued, key=lambda j: (0.5 if self.due(j) else self.level(j), j["id"]))

    def __str__(self):
        if self.problem:
            return self.problem
        names = [level["name"] for level in self.levels] + ["everything else"]
        return f"Order: {', '.join(names)}. Others get a turn after {self.turn / 60:g} min"


def levels(found):
    """Check the settings, so a typing mistake shows at once and not as a job in the wrong place."""
    if not isinstance(found, dict) or found.keys() - {"levels", "turn_after_minutes"}:
        raise ValueError("it may hold only levels and turn_after_minutes")
    turn = found.get("turn_after_minutes", TURN)
    if isinstance(turn, bool) or not isinstance(turn, (int, float)) or not 0 <= turn < math.inf:
        raise ValueError("turn_after_minutes is not a number of minutes")
    rows = found.get("levels", [])
    if not isinstance(rows, list):
        raise ValueError("levels is not a list")
    for level in rows:
        if not isinstance(level, dict) or not isinstance(level.get("name"), str):
            raise ValueError("a level has no name")
        if odd := level.keys() - {"name", "folders", "threads", "machines"}:
            raise ValueError(f"{level['name']} has an unknown field {min(odd)}")
        for name in level.keys() - {"name"}:
            values = level[name]
            if not isinstance(values, list) or not all(v and isinstance(v, str) for v in values):
                raise ValueError(f"{name} of {level['name']} is not a list of names")
    return rows, turn * 60


def belongs(level, j):
    """Whether a job is part of a level, by its machine, its T3 thread or its folder."""
    folder = f"{j.get('cwd', '')}/"
    return (
        j.get("machine") in level.get("machines", [])
        or any(fnmatch.fnmatchcase(j.get("owner", ""), x) for x in level.get("threads", []))
        or any(folder.startswith(f"{x.rstrip('/')}/") for x in level.get("folders", []))
    )


ORDERED = Order()


def pressure(field):
    """The kernel's figures for time in which every task was stuck waiting, for each resource."""
    found = {}
    # Some kernels don't keep these figures.
    with contextlib.suppress(OSError):
        for kind in BUSY:
            text = Path(f"/proc/pressure/{kind}").read_text()
            found[kind] = float(re.search(rf"^full .*{field}=([\d.]+)", text, re.M)[1])
    return found


def overloaded(rows):
    """What the server is stuck on. Nothing if no job runs, since holding more would not help."""
    # A machine holds its lease for hours, so it counts only until the figures show its effect.
    recent = time.time() - 60
    held = [j for j in rows if j["state"] in HELD]
    if not any("machine" not in j or j.get("started", 0) > recent for j in held):
        return {}
    stuck = {k: v for k, v in pressure("avg60").items() if v >= BUSY[k]}
    if stuck and (alone := cramped(rows)):
        # Work at its own memory limit stalls by itself, however much memory the server has left.
        # That is no reason to hold others, unless something else is stalled as well.
        others = [g for g in groups(rows).values() if g not in alone.values()]
        stuck = {k: v for k, v in stuck.items() if any(stalled(g, k) >= BUSY[k] for g in others)}
    return stuck


def groups(rows):
    """The control groups that work runs in: every held job and machine, and the rest."""
    top = Path("/sys/fs/cgroup")
    found = {name: top / f"{name}.slice" for name in ("system", "user")}
    for j in rows:
        if j["state"] in HELD:
            name = f"{'machine' if 'machine' in j else 'job'} {j['id']} ({j['name']})"
            found[name] = top / SLICE / unit(j)
            if "machine" in j:
                found[name] = top / f"lxc.payload.{j['machine']}"
    return found


def stalled(group, kind):
    """The percent of the last minute in which everything in a group was stuck."""
    with contextlib.suppress(OSError):
        text = (group / f"{kind}.pressure").read_text()
        return float(re.search(r"^full avg10=\S+ avg60=([\d.]+)", text, re.M)[1])
    return 0


def cramped(rows):
    """Jobs and machines that are stuck because they fill their own memory limit."""
    found = {}
    for name, group in groups(rows).items():
        with contextlib.suppress(OSError, ValueError):
            # Without a limit this file says "max", and the group can't be at it.
            limit = int((group / "memory.max").read_text())
            full = int((group / "memory.current").read_text()) >= 0.95 * limit
            if full and stalled(group, "memory") >= BUSY["memory"]:
                found[name] = group
    return found


def measure(j, s):
    """Record what a job used and how busy the server was, to size later jobs."""
    j["ended"] = time.time()
    seconds = max(j["ended"] - j["started"], 0.001)
    # systemd says "[not set]" for a job too short to measure.
    if s["MemoryPeak"].isdigit():
        j["peak"] = int(s["MemoryPeak"])
    if s["Result"] == "oom-kill" and "needed" in j:
        # It wanted more than it got, so the next run must get more.
        j["needed"] = max(j["needed"], j["mem"])
    if s["CPUUsageNSec"].isdigit():
        j["cpu_seconds"] = int(s["CPUUsageNSec"]) / 1e9
    before = j.pop("stalled", None)
    if before:
        after = pressure("total")
        shared = before.keys() & after.keys()
        j["busy"] = {k: round((after[k] - before[k]) / 1e4 / seconds, 1) for k in sorted(shared)}


def finish(j, state, code):
    j.update(state=state, code=code)
    j.pop("argv", None)
    j.pop("path", None)
    j.pop("result", None)
    save(j)


def unit(j):
    return f"boxjob-{j['id']}.service"


def systemctl(*args):
    return sp.run(["/usr/bin/systemctl", *args], capture_output=True, text=True, check=False)


def show(j):
    fields = (
        "LoadState,ActiveState,SubState,Result,ExecMainCode,ExecMainStatus,MemoryPeak,CPUUsageNSec"
    )
    r = systemctl("show", unit(j), "-p", fields)
    if r.returncode:
        raise RuntimeError(r.stderr)
    return dict(line.split("=", 1) for line in r.stdout.splitlines())


def using(j):
    """Memory a job can't give back. Its cached files don't count, since they fill any limit."""
    group = Path("/sys/fs/cgroup") / SLICE / unit(j)
    # The group is gone once the job ends, and not there yet while it starts.
    with contextlib.suppress(OSError):
        stat = (group / "memory.stat").read_text()
        cached = sum(int(n) for n in re.findall(r"^(?:in)?active_file (\d+)", stat, re.M))
        return max(0, int((group / "memory.current").read_text()) - cached)
    return 0


def learned(rows, key):
    """Memory to expect from a command, from its last five runs, or None if it is new."""
    runs = [r for r in rows if r.get("key") == key and "needed" in r and r["code"] in {0, 137}]
    if not runs:
        return None
    most = max(r["needed"] for r in runs[-5:]) * 1.3
    return max(2, math.ceil(most / (G / 4))) * G // 4


def enough(runs):
    """Cores that would have been enough for these runs, or None if all were too short to tell."""
    timed = [(r["cpu_seconds"], r["ended"] - r["started"]) for r in runs if "cpu_seconds" in r]
    busy = [cpu / seconds for cpu, seconds in timed if seconds >= 5]
    # A job held to 2 cores that fills them gets a third the next time, so this can grow again.
    return max(2, math.ceil(max(busy) * 1.3)) if busy else None


def learned_cpu(rows, key):
    """Cores to give a command, from its last five good runs."""
    runs = [r for r in rows if r.get("key") == key and r["code"] == 0]
    return min(enough(runs[-5:]) or USUAL, USUAL, len(CORES))


def booked(j):
    """Memory the pool sets aside for a job. `mem` is the limit it is killed at."""
    if j["state"] in HELD and "expect" in j:
        return max(j["expect"], using(j))
    return j.get("expect", j["mem"])


def watch(j):
    """Save the most a job has needed, so a restarted dispatcher still knows."""
    # Jobs started by an older version were not watched from the start.
    if "needed" not in j:
        return
    now = using(j)
    if now > j["needed"]:
        # Rounded up to 64M, so a growing job isn't saved at every look and never looks too small.
        j["needed"] = -(-now // (G // 16)) * (G // 16)
        save(j)


def available(held):
    """Memory jobs could use if none were running."""
    info = Path("/proc/meminfo").read_text()
    free = int(re.search(r"MemAvailable:\s+(\d+)", info)[1]) * 1024
    groups = Path("/sys/fs/cgroup")
    used = 0
    # Shared memory counts only for jobs that run. Files that ended jobs left in /tmp stay in
    # the slice's own total, and that memory is not coming back.
    units = [groups / SLICE / unit(j) for j in held]
    parts = [(groups / SLICE, "anon"), *((u, "shmem") for u in units)]
    parts += [(g, "anon|shmem") for g in groups.glob("lxc.payload.*")]
    for group, kinds in parts:
        with contextlib.suppress(OSError):
            stat = (group / "memory.stat").read_text()
            used += sum(int(n) for n in re.findall(rf"^(?:{kinds}) (\d+)", stat, re.M))
    return free + used - FLOOR


def late(j):
    """Whether a queued job has waited so long that nothing may pass it any more."""
    return time.time() - j["added"] >= WAIT


def remaining(rows):
    held = [j for j in rows if j["state"] in HELD]
    taken = {c for j in held for c in j["cores"]}
    mem = min(RAM, available(held)) - sum(booked(j) for j in held)
    return [c for c in CORES if c not in taken], mem


def crowded(rows, j):
    """Whether as many jobs of this kind run as may run at once."""
    same = [r for r in rows if r["state"] in HELD and r.get("kind") == j.get("kind")]
    return "kind" in j and len(same) >= KINDS[j["kind"]]


def capacity(rows):
    """How much memory jobs could use if none were running."""
    return min(RAM, available([r for r in rows if r["state"] in HELD]))


def passed(rows, j):
    """Whether later jobs may go first, because this one can't start whatever they do."""
    return crowded(rows, j) or time.time() - j.get("oversized", time.time()) > PATIENCE


def size_up(queued, most):
    """Note since when each job is too large. Free memory moves, so a short dip must not count."""
    for j in queued:
        fits = booked(j) <= most
        if fits == ("oversized" in j):
            if fits:
                del j["oversized"]
            else:
                j["oversized"] = time.time()
            save(j)


def next_up(rows):
    """The queued job that starts next."""
    queued = ORDERED.line(rows)
    return next((j for j in queued if not passed(rows, j)), queued[0] if queued else None)


def blocker(rows, j):
    """The job that this one waits for: an earlier one that it may not pass, or itself."""
    line = ORDERED.line(rows)
    places = [r["id"] for r in line]
    ahead = [r for r in line[: places.index(j["id"])] if not passed(rows, r)]
    return next((r for r in ahead if late(r) or "machine" in j), j)


def reason(rows, j):
    """Say in one line why a queued job hasn't started."""
    if crowded(rows, j):
        return f"waits until fewer than {KINDS[j['kind']]} {j['kind']} jobs are running"
    most = capacity(rows)
    if booked(j) > most:
        most = f"{max(0, most) / G:.1f}G"
        return f"needs {booked(j) / G:.3g}G, but only {most} would be free with nothing running"
    first = blocker(rows, j)
    cores, mem = remaining(rows)
    short = []
    if first["cpu"] > len(cores):
        short.append(f"{first['cpu']} CPU and {len(cores)} are free")
    if booked(first) > mem:
        short.append(f"{booked(first) / G:.3g}G and {max(0, mem) / G:.1f}G is free")
    busy = overloaded(rows)
    needs = "is about to start"
    if short:
        needs = f"needs {', and '.join(short)}"
    elif busy:
        names = {"memory": "memory", "io": "disk"}
        stuck = " and ".join(f"{names[k]} {v:.0f}%" for k, v in busy.items())
        needs = (
            f"is held for up to {HOLD // 60} min while the server is stuck on {stuck} of the time"
        )
    if first["id"] == j["id"]:
        return needs
    return f"is behind job {first['id']} ({first['why'] or first['name']}), which {needs}"


def hold(rows, j):
    """Whether a job that fits should still wait because the server is overloaded."""
    if not overloaded(rows):
        return False
    if "held" not in j:
        j["held"] = time.time()
        save(j)
    return time.time() - j["held"] < HOLD


def start(j, cores):
    j.update(state="starting", cores=cores, started=time.time(), stalled=pressure("total"))
    if "machine" not in j:
        j["needed"] = 0
    if "hours" in j:
        # The lease or time limit starts now, not when it was asked for.
        j["until"] = j["started"] + j["hours"] * 3600
    save(j)
    # If the server itself runs out of memory, a job goes before a machine, T3 or SSH.
    score = FIRST_OOM if ORDERED.first(j) else JOB_OOM
    stop = ["--property=TimeoutStopSec=2", f"--property=OOMScoreAdjust={score}"]
    if "machine" in j:
        # Runs however the unit ends, so a machine never outlives its reservation.
        stop = [
            "--property=TimeoutStopSec=40",
            f"--property=ExecStopPost={SELF} _stop {j['machine']}",
        ]
    command = [
        "/usr/bin/systemd-run",
        "--quiet",
        "--expand-environment=no",
        "--service-type=exec",
        "--remain-after-exit",
        "--uid=root",
        f"--unit={unit(j)}",
        f"--slice={SLICE}",
        f"--working-directory={j['cwd']}",
        f"--setenv=PATH={j['path']}",
        f"--property=AllowedCPUs={','.join(map(str, cores))}",
        f"--property=MemoryMax={j['mem']}",
        "--property=MemorySwapMax=0",
        "--property=OOMPolicy=kill",
        *stop,
        f"--property=StandardOutput=append:{ROOT}/{j['id']}.log",
        f"--property=StandardError=append:{ROOT}/{j['id']}.log",
        "--",
        # The shell reports a missing command as 127 in the job's own log.
        "/bin/sh",
        "-c",
        'exec "$@"',
        "sh",
        *j["argv"],
    ]
    try:
        r = sp.run(command, capture_output=True, text=True, errors="replace", check=False)
        problem = r.stderr.strip() if r.returncode else None
    except (OSError, ValueError) as e:
        # Such as a command that is just too long once these options are added.
        problem = str(e)
    if problem is not None:
        note(j, problem)
        systemctl("reset-failed", unit(j))
        finish(j, "failed", 126)
    else:
        j.update(state="running")
        save(j)


def over(j):
    """Whether a job has used up its time. A machine watches its own lease."""
    return "machine" not in j and time.time() >= j.get("until", math.inf)


def maintain(j):
    watch(j)
    s = show(j)
    gone = s["LoadState"] == "not-found"
    ended = s["ActiveState"] == "failed" or s["SubState"] == "exited"
    if j["state"] == "cancelling":
        if gone or s["ActiveState"] in {"inactive", "failed"}:
            systemctl("reset-failed", unit(j))
            finish(j, "cancelled", 130)
        else:
            systemctl("stop", "--no-block", unit(j))
    elif gone and "result" in j:
        # The dispatcher was restarted after it stopped the unit.
        finish(j, "failed" if j["result"] else "done", j["result"])
    elif gone and j["state"] == "starting":
        j.update(state="queued")
        save(j)
    elif gone:
        note(j, "lost, probably because the machine restarted")
        finish(j, "failed", 125)
    elif ended or over(j) or "result" in j:
        if "result" not in j:
            j["result"] = int(s["ExecMainStatus"]) + (0 if s["ExecMainCode"] == "1" else 128)
            if not ended:
                j["result"] = 124
                note(j, f"stopped at its {j['hours']:g}h time limit. Give it more with --hours")
            elif s["Result"] == "oom-kill":
                j["result"] = 137
                note(j, f"killed for going over its {j['mem'] / G:g}G memory limit")
            measure(j, s)
            # Saved first, because the unit's own record goes away when it stops.
            save(j)
        # Stopping also ends anything the command left in the background.
        systemctl("stop", unit(j))
        systemctl("reset-failed", unit(j))
        finish(j, "failed" if j["result"] else "done", j["result"])
    elif j["state"] == "starting":
        j.update(state="running")
        save(j)


def tick(done):
    """Look at every job once. Returns the problems that kept a job from being looked after."""
    problems = []
    rows = unfinished(done)
    if not rows and not DAMAGED:
        FLAG.unlink(missing_ok=True)
    for j in rows:
        if j["state"] in HELD:
            with trouble(problems, j):
                maintain(j)
    queued = ORDERED.line(rows)
    if queued:
        # All of them, since the loop below can stop before the last one.
        with trouble(problems):
            size_up(queued, capacity(rows))
        start_some(rows, queued, problems)
    return problems


def start_some(rows, queued, problems):
    """Start what fits, in order. A job that doesn't fit is passed until it has waited too long."""
    room = remaining(rows)
    behind = False
    for j in queued:
        if passed(rows, j):
            continue
        if j["cpu"] > len(room[0]) or booked(j) > room[1]:
            if late(j):
                return
            behind = True
        # A machine can stay for days, so it never goes before a job that waits for room.
        elif not behind or "machine" not in j:
            with trouble(problems, j):
                if hold(rows, j):
                    return
                start(j, room[0][: j["cpu"]])
            room = remaining(rows)


@contextlib.contextmanager
def trouble(problems, j=None):
    """Note what went wrong with one job and carry on with the next."""
    try:
        yield
    except Exception as e:
        where = f"job {j['id']}: " if j else ""
        problems.append(f"{where}{type(e).__name__}: {e}")
        if not isinstance(e, OSError):
            traceback.print_exc()


def report(problems, last):
    """Put new problems in the service log, and all of them where `status` finds them."""
    for text in problems:
        if text not in (last or []):
            print(f"PROBLEM, will keep trying: {text}", file=sys.stderr, flush=True)
    if last and not problems:
        print("Working again", file=sys.stderr, flush=True)
    if problems != last:
        with contextlib.suppress(OSError):
            PROBLEM.write_text("\n".join(problems))


def dispatch():
    done = set()
    last = None
    print(ORDERED, file=sys.stderr, flush=True)
    while True:
        problems = []
        if ORDERED.refresh():
            print(ORDERED, file=sys.stderr, flush=True)
        # Whatever goes wrong, such as a full disk, may be over the next time.
        with trouble(problems):
            if FLAG.exists():
                with queue():
                    problems += tick(done)
                    problems += DAMAGED.values()
            else:
                # Files can be deleted unseen while nothing runs.
                done.clear()
        report(problems, last)
        last = problems
        time.sleep(1 if problems else 0.25)


def incus(*args, check=True):
    r = sp.run(["/usr/bin/incus", *args], capture_output=True, text=True, check=False)
    if check and r.returncode:
        raise SystemExit(f"incus {args[0]}: {r.stderr.strip()}")
    return r


def machines():
    return {m["name"]: m for m in json.loads(incus("list", "--format=json").stdout)}


def settled():
    """Leave out machines being created or deleted. Incus lists those as Error, without details."""
    found = machines()
    return {name: found[name] for name in found if found[name]["config"] is not None}


def address(m):
    # Incus reports no network at all until the machine has started.
    network = (m["state"] or {}).get("network") or {}
    if "eth0" not in network:
        return None
    found = [a["address"] for a in network["eth0"]["addresses"] if a["family"] == "inet"]
    return found[0] if found else None


def stop_machine(name):
    if incus("stop", name, "--timeout=15", check=False).returncode:
        incus("stop", name, "--force", check=False)


def configure(name, keep, disk):
    if keep:
        incus("config", "set", name, "user.cleanup=never")
    if disk:
        size = f"size={disk}"
        if "root" in machines()[name]["devices"]:
            incus("config", "device", "set", name, "root", size)
        else:
            incus("config", "device", "override", name, "root", size)


def stopped_at(m):
    """When a sweep first saw it stopped, or None if it has been started since."""
    at = float(m["config"].get("user.stopped") or 0)
    return at if at > datetime.fromisoformat(m["last_used_at"]).timestamp() else None


def fate(m):
    """Say what happens to a machine's files after it stops."""
    if m["config"].get("user.cleanup") != "auto":
        return "files kept"
    if m["status"] == "Stopped" and (at := stopped_at(m)):
        return f"files deleted after {clock(at + IDLE_DAYS * 86400)}"
    return f"files deleted {IDLE_DAYS} days after it stops"


def forget(name):
    save_ports({k: v for k, v in load_ports().items() if not k.startswith(f"{name}:")})


def recount():
    """Repair disk accounting. Deleting a machine can break it, and then no limit is enforced."""
    pool = DISKS["machines"]
    show = ["/usr/bin/btrfs", "quota", "status", pool]
    state = sp.run(show, capture_output=True, text=True, check=True).stdout
    if re.search(r"Inconsistent:\s+yes", state):
        sp.run(["/usr/bin/btrfs", "quota", "rescan", "-w", pool], check=True)


def sweep():
    """Delete machines that have been stopped for too long. Only touches ones `up` marked."""
    with queue():
        rows = jobs()
        for name, m in settled().items():
            if m["status"] != "Stopped" or m["config"].get("user.cleanup") != "auto":
                continue
            if lease(rows, name):
                continue
            at = stopped_at(m)
            if not at:
                incus("config", "set", name, f"user.stopped={time.time():.0f}")
            elif time.time() - at > IDLE_DAYS * 86400:
                incus("delete", name)
                forget(name)
                print(f"deleted {name}, stopped since {clock(at)}", flush=True)


def give_way(name, first):
    """Make a machine that is about to start lose to T3 and SSH when memory or CPU runs short."""
    score, share = (FIRST_OOM, FIRST_CPU) if first else (MACHINE_OOM, MACHINE_CPU)
    config = machines()[name]["config"]
    lines = [x for x in config.get("raw.lxc", "").splitlines() if "oom_score_adj" not in x]
    lines.append(f"lxc.proc.oom_score_adj = {score}")
    incus("config", "set", name, "raw.lxc=" + "\n".join(lines))
    # Someone may have set a fixed allowance such as 400ms/100ms, which is stricter.
    if "ms" not in config.get("limits.cpu.allowance", ""):
        incus("config", "set", name, f"limits.cpu.allowance={share}%")


def run_machine(i):
    """Hold a machine open until its lease ends. Runs inside the job's unit."""
    j = read(i)
    name = j["machine"]
    if name not in machines():
        size = ["-d", f"root,size={j.get('disk') or DISK}"]
        incus("init", "base", name, "-c", f"user.owner={j['owner']}", *size)
    if "user.cleanup" not in machines()[name]["config"]:
        incus("config", "set", name, "user.cleanup=auto")
    configure(name, j.get("keep"), j.get("disk"))
    pins = ",".join(f"{c}-{c}" for c in j["cores"])
    incus("config", "set", name, f"limits.cpu={pins}", f"limits.memory={j['mem']}")
    give_way(name, ORDERED.first(j))
    incus("config", "device", "remove", name, "work", check=False)
    incus("start", name)
    deadline = min(time.time() + BOOT, j["until"])
    while not (ip := address(m := machines()[name])):
        if m["status"] != "Running":
            raise SystemExit(f"{name} stopped while it was starting")
        if time.time() > deadline:
            raise SystemExit(f"{name} got no network address in time")
        time.sleep(0.25)
    # An address comes up before services such as Docker do.
    ready = ["timeout", "60", "systemctl", "is-system-running", "--wait"]
    incus("exec", name, "--", *ready, check=False)
    if j["mount"]:
        # Attached after boot, or the machine's own /tmp would hide folders under it.
        where = [f"source={j['mount']}", f"path={j['mount']}", "shift=true"]
        incus("config", "device", "add", name, "work", "disk", *where)
    with queue():
        j = read(i)
        j["ip"] = ip
        save(j)
    while machines()[name]["status"] == "Running":
        with queue():
            j = read(i)
            if time.time() >= j["until"]:
                # Decided under the lock, so `renew` and `up` can't promise it more time.
                j["ending"] = True
                save(j)
        if "ending" in j:
            print(f"lease ended; {fate(machines()[name])}, run `boxjobs up` to continue")
            stop_machine(name)
            break
        time.sleep(5)


def lease(rows, name):
    return next((j for j in rows if j.get("machine") == name and "code" not in j), None)


def stopping(j):
    return j["state"] == "cancelling" or "ending" in j


def guard(owner, force):
    if owner and CALLER and owner != CALLER and not force:
        raise SystemExit(f"This belongs to T3 thread {owner}. Ask it first, or use --force.")


def cancel(j):
    if j["state"] == "queued":
        finish(j, "cancelled", 130)
    elif j["state"] in HELD:
        j.update(state="cancelling")
        save(j)


def up(a, p):
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,40}[a-z0-9]", a.name) or a.name == "base":
        p.error("use a machine name such as shop-api")
    told = False
    while True:
        with queue():
            j = reserve(a, p)
        if j:
            break
        if not told:
            print(f"Waiting for {a.name} to stop before starting it again.", flush=True)
            told = True
        time.sleep(0.25)
    i = j["id"]
    told = False
    while not (j := read(i)).get("ip") and "code" not in j:
        if j["state"] == "queued" and not told and time.time() - j["added"] > 2:
            print("Waiting for room. Run `boxjobs status` to see who holds what.", flush=True)
            told = True
        time.sleep(0.25)
    if "code" in j:
        print((ROOT / f"{i}.log").read_text(), file=sys.stderr)
        return j["code"] or 1
    if stopping(j) or machines().get(a.name, {}).get("status") != "Running":
        raise SystemExit(f"{a.name} is being stopped. Run `boxjobs up {a.name}` again")
    # The machine may have been running already, so its options were not applied at start.
    configure(a.name, a.keep, a.disk)
    print(f"{a.name} is ready at {j['ip']} until {clock(j['until'])}")
    print(f"Run commands with: incus exec {a.name} -- COMMAND")
    print(f"When it stops: {fate(machines()[a.name])}")
    return 0


def reserve(a, p):
    """The machine's reservation, made if it has none. None while an old one is being stopped."""
    rows = jobs()
    j = lease(rows, a.name)
    if j and stopping(j):
        guard(j["owner"], a.force)
        return None
    if not j:
        old = machines().get(a.name)
        if old:
            guard(old["config"].get("user.owner"), a.force)
        extra = {
            "machine": a.name,
            "until": time.time() + a.hours * 3600,
            "hours": a.hours,
            "mount": str(Path(a.mount).resolve(strict=True)) if a.mount else "",
            "keep": a.keep,
            "disk": a.disk,
        }
        j = add(a, rows, p, [SELF, "_machine", "ID"], a.name, extra)
    else:
        guard(j["owner"], a.force)
    return j


def down(a):
    with queue():
        j = lease(jobs(), a.name)
        found = machines().get(a.name)
        if not j and not found:
            raise SystemExit(f"Unknown machine {a.name}")
        guard(j["owner"] if j else found["config"].get("user.owner"), a.force)
        if j:
            cancel(j)
    while j and "code" not in read(j["id"]):
        time.sleep(0.25)
    if a.action == "rm":
        # Checked and deleted under one lock, or `up` could start it again in between.
        with queue():
            if lease(jobs(), a.name):
                raise SystemExit(f"{a.name} was started again, so it was not deleted")
            if a.name in machines():
                incus("delete", "--force", a.name)
            forget(a.name)
    elif a.name in (left := machines()):
        print(f"{a.name} is stopped, {fate(left[a.name])}")


def renew(a):
    with queue():
        j = lease(jobs(), a.name)
        if not j:
            raise SystemExit(f"{a.name} is not running")
        guard(j["owner"], a.force)
        if stopping(j):
            raise SystemExit(f"{a.name} is stopping. Start it again with `boxjobs up {a.name}`")
        j["hours"] = a.hours
        j["until"] = time.time() + a.hours * 3600
        save(j)
    print(f"{a.name} now runs until {clock(j['until'])}")


def load_ports():
    path = ROOT / "ports"
    ports = json.loads(path.read_text()) if path.exists() else {}
    # Folder keys start with a slash. Machine keys are cleared by `rm` instead.
    return {k: v for k, v in ports.items() if k[0] != "/" or Path(k.rsplit(":", 1)[0]).exists()}


def save_ports(ports):
    replace("ports", json.dumps(ports))


def in_use(port):
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", port))
        except OSError:
            return True
    return False


def port_for(key):
    ports = load_ports()
    if key not in ports:
        taken = set(ports.values())
        ports[key] = next(n for n in PORTS if n not in taken and not in_use(n))
        save_ports(ports)
    return ports[key]


def project():
    here = Path.cwd().resolve()
    return next((d for d in [here, *here.parents] if (d / ".git").exists()), here)


def same_work(argv):
    """A key shared by runs of one command in any worktree of a project. Holds no arguments."""
    top = project()
    here = str(Path.cwd().resolve().relative_to(top))
    repo = str(top)
    if (top / ".git").is_file():
        link = (top / ".git").read_text().removeprefix("gitdir:").strip()
        repo = str((top / link).resolve()).split("/.git/")[0]
    words = [x.replace(str(top), ".") for x in argv]
    return hashlib.sha256(json.dumps([repo, here, words]).encode()).hexdigest()[:16]


def expose(a):
    with queue():
        found = machines().get(a.name)
        if not found:
            raise SystemExit(f"Unknown machine {a.name}")
        guard(found["config"].get("user.owner"), a.force)
        n = port_for(f"{a.name}:{a.port}")
        device = f"port{a.port}"
        if device not in found["devices"]:
            ends = [f"listen=tcp:127.0.0.1:{n}", f"connect=tcp:127.0.0.1:{a.port}"]
            incus("config", "device", "add", a.name, device, "proxy", *ends)
    print(n)


def clock(t):
    return time.strftime("%d %b %H:%M UTC", time.gmtime(t))


def memory(value):
    match = re.fullmatch(r"(\d+)([KMGT]?)", value.upper())
    if not match:
        raise argparse.ArgumentTypeError("use bytes or a binary suffix like 512M or 4G")
    return int(match[1]) * 1024 ** (" KMGT".index(match[2]) if match[2] else 0)


def hours(value):
    with contextlib.suppress(ValueError):
        # An endless lease can't be saved in a form that every JSON reader accepts.
        if math.isfinite(number := float(value)):
            return number
    raise argparse.ArgumentTypeError(f"invalid float value: {value!r}")


def limit(value):
    if (number := hours(value)) > 0:
        return number
    raise argparse.ArgumentTypeError("use more than 0 hours")


def parser():
    p = argparse.ArgumentParser(
        description=__doc__,
        epilog="Example: boxjobs run -- pnpm test",
    )
    sub = p.add_subparsers(dest="action", required=True)
    job_parsers(sub)
    machine_parsers(sub)

    port = sub.add_parser("port", help="print a port reserved for this project folder")
    port.add_argument("service", nargs="?", default="web", help="one name per server")

    sub.add_parser("ports", help="show reserved ports")
    sub.add_parser("disk", help="show free disk space and how much each machine uses")
    sub.add_parser("list", help="show job states and exit codes")
    sub.add_parser("status", help="show what is free and who holds the rest")
    return p


def size_options(q, cpu, mem):
    q.add_argument("--cpu", type=int, default=cpu, help=f"CPU cores (default {cpu})")
    q.add_argument("--mem", type=memory, default=mem * G, help=f"memory limit (default {mem}G)")
    q.add_argument("--why", default="", help="what it is for, shown to other agents")


def job_parsers(sub):
    run = sub.add_parser("run", help="run a command, show its output and return its exit code")
    later = sub.add_parser("submit", help="queue a command and print its ID")
    run.add_argument("--cpu", type=int, help="CPU cores (default: chosen from earlier runs)")
    run.add_argument("--mem", type=memory, help="memory limit (default: chosen from earlier runs)")
    run.add_argument("--why", default="", help="what it is for, shown to other agents")
    size_options(later, 1, 1)
    for q in (run, later):
        q.add_argument("--kind", choices=KINDS, help="limits how many of these run at once")
        q.add_argument(
            "--hours", type=limit, default=LIMIT, help=f"stop it after this long (default {LIMIT})"
        )
        q.add_argument("argv", nargs=argparse.REMAINDER, help="-- command [args ...]")

    sub.add_parser("wait", help="return job exit code").add_argument("id", type=int)
    sub.add_parser("logs", help="print combined output").add_argument("id", type=int)

    stop = sub.add_parser("cancel", help="stop a queued or running job")
    stop.add_argument("id", type=int)
    stop.add_argument("--force", action="store_true", help="cancel another thread's job")


def machine_parsers(sub):
    start_it = sub.add_parser("up", help="create or restart a machine and wait until it is ready")
    size_options(start_it, 4, 4)
    start_it.add_argument("--mount", help="folder to share with the machine at the same path")
    start_it.add_argument(
        "--disk", type=memory, help=f"disk limit (default {DISK // G}G for a new machine)"
    )
    start_it.add_argument(
        "--keep", action="store_true", help=f"never delete it for being stopped {IDLE_DAYS} days"
    )

    extend = sub.add_parser("renew", help="restart a machine's lease from now")
    for q in (start_it, extend):
        q.add_argument("--hours", type=hours, default=8, help="lease length (default 8)")

    stop = sub.add_parser("down", help=f"stop a machine, keeping its files {IDLE_DAYS} days")
    delete = sub.add_parser("rm", help="delete a machine and its files")
    open_port = sub.add_parser("expose", help="give a machine's port a free port on this server")

    for q in (start_it, extend, stop, delete, open_port):
        q.add_argument("name")
        q.add_argument("--force", action="store_true", help="act on another thread's machine")
    open_port.add_argument("port", type=int)


def add(a, rows, p, argv, name, extra):
    if not 0 < a.cpu <= len(CORES) or not 0 < a.mem <= RAM:
        p.error(f"ask for up to {len(CORES)} CPU and {RAM / G:g}G")
    for old in [j for j in rows if "code" in j][:-KEEP]:
        for suffix in ("json", "log"):
            (ROOT / f"{old['id']}.{suffix}").unlink(missing_ok=True)
    i = max(saved(), default=0) + 1
    (ROOT / f"{i}.log").touch()
    j = {
        "id": i,
        "state": "queued",
        "name": name,
        "argv": [str(i) if x == "ID" and "machine" in extra else x for x in argv],
        "path": os.environ["PATH"],
        "cwd": os.getcwd(),
        "cpu": a.cpu,
        "mem": a.mem,
        "owner": CALLER,
        "why": a.why,
        "added": time.time(),
        **extra,
    }
    save(j)
    FLAG.touch()
    return j


def enqueue(a, rows, p):
    argv = a.argv[1:] if a.argv[:1] == ["--"] else a.argv
    if not argv or not argv[0]:
        p.error("give a command after --")
    key = same_work(argv)
    ended = [r for r in rows if "code" in r]
    expect = learned(ended, key)
    if a.cpu is None:
        a.cpu = learned_cpu(ended, key)
    if a.mem is None:
        a.mem = min(max(2 * expect, expect + 2 * G) if expect else UNKNOWN, RAM)
    extra = {"key": key}
    if expect:
        extra["expect"] = min(expect, a.mem)
    if a.kind:
        extra["kind"] = a.kind
    extra["hours"] = a.hours
    return add(a, rows, p, argv, Path(argv[0]).name, extra)


def tell(text):
    print(f"boxjobs: {text}", file=sys.stderr, flush=True)


def used(j):
    """What a finished job took, next to what it asked for."""
    if "ended" not in j:
        return f"job {j['id']} {j['state']}"
    seconds = j["ended"] - j["started"]
    text = f"job {j['id']} {j['state']} in {seconds:.0f}s"
    if "needed" in j:
        text += f", needed {j['needed'] / G:.1f}G of {j['mem'] / G:.3g}G"
    if "cpu_seconds" in j:
        text += f" and {j['cpu_seconds'] / max(seconds, 1):.1f} of {j['cpu']} CPU"
    return text


def follow(i):
    """Copy a job's output as it appears, and return the finished job."""
    told = False
    with (ROOT / f"{i}.log").open("rb") as log:
        while True:
            # Read the state first, so the output that follows is complete once it has ended.
            j = read(i)
            shutil.copyfileobj(log, sys.stdout.buffer)
            sys.stdout.buffer.flush()
            if "code" in j:
                return j
            if j["state"] == "queued" and not told and time.time() - j["added"] > 1:
                why = None
                with queue():
                    rows = [r for r in jobs() if "code" not in r]
                    if any(r["id"] == i and r["state"] == "queued" for r in rows):
                        why = reason(rows, j)
                # Printing can block, so it never happens while holding the queue.
                if why:
                    tell(f"job {i} is waiting: it {why}")
                    told = True
            time.sleep(0.25)


def run(a, p):
    """Submit, wait and show the output, as if the command ran here."""
    # `nohup` and shell background jobs ignore some of these, and should keep doing so.
    stops = [signal.SIGINT, signal.SIGTERM, signal.SIGHUP]
    stops = [s for s in stops if signal.getsignal(s) != signal.SIG_IGN]

    def stop(number, _):
        # A second one must not interrupt the cancelling below.
        for s in stops:
            signal.signal(s, signal.SIG_IGN)
        sys.exit(128 + number)

    for s in stops:
        signal.signal(s, stop)
    # Held back until the job's ID is known, or nothing could cancel it.
    signal.pthread_sigmask(signal.SIG_BLOCK, stops)
    asked = a.cpu
    with queue():
        i = enqueue(a, jobs(), p)["id"]
    try:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, stops)
        j = follow(i)
    finally:
        # Interrupted, so nobody is left to read the result.
        with queue():
            j = read(i)
            if "code" not in j:
                cancel(j)
    tell(used(j))
    fewer = enough([j]) if asked and j["code"] == 0 else None
    if fewer and fewer < asked:
        tell(f"--cpu {fewer} would have been enough. Without --cpu, boxjobs picks the number")
    return j["code"]


def listing(rows):
    print("ID STATE CPU MEM EXIT COMMAND")
    for j in rows:
        size = f"{j['mem'] / G:.3g}G"
        print(j["id"], j["state"], j["cpu"], size, j.get("code", "-"), repr(j["name"]))
    for text in DAMAGED.values():
        print(text, file=sys.stderr)
    # `boxjobs-use` asks this before it switches to a version that can't read them all.
    return 1 if DAMAGED else 0


def turn(rows, j):
    """Say why this job is next, if that isn't just because it came first."""
    earlier = [r for r in rows if r["state"] == "queued" and r["id"] < j["id"]]
    if ORDERED.due(j):
        return f". It goes first because it waited over {ORDERED.turn / 60:g} min"
    if any(ORDERED.level(r) > ORDERED.level(j) for r in earlier):
        return f". It goes first because {ORDERED.name(j)} is level {ORDERED.level(j) + 1}"
    return ""


def warnings(rows):
    """Print what keeps boxjobs from working as it should."""
    if systemctl("is-active", "--quiet", "boxjobs").returncode:
        print("WARNING: boxjobs.service is not running, so nothing will start")
    with contextlib.suppress(OSError):
        for text in PROBLEM.read_text().splitlines():
            if text not in DAMAGED.values():
                print(f"WARNING: boxjobs has a problem and keeps trying: {text}")
    for text in DAMAGED.values():
        print(f"WARNING: {text}")
    if ORDERED.problem:
        print(f"WARNING: {ORDERED.problem}")
    for name, group in cramped(rows).items():
        share = stalled(group, "memory")
        print(f"WARNING: {name} fills its memory limit and is stuck {share:.0f}% of the time")


def status(rows):
    cores, mem = remaining(rows)
    queued = sum(j["state"] == "queued" for j in rows)
    running = sum(j["state"] in HELD for j in rows)
    print(f"Pool {len(CORES)} CPU {RAM / G:g}G | free {len(cores)} CPU {max(0, mem) / G:.1f}G")
    print(f"{running} running, {queued} queued")
    first = next_up(rows)
    if first:
        print(f"Next: job {first['id']} {reason(rows, first)}{turn(rows, first)}")
    for j in rows:
        if "code" in j:
            continue
        kind = "machine" if "machine" in j else "job"
        when = f"since {clock(j['added'])}"
        if "machine" in j:
            when = f"until {clock(j['until'])}"
            if j["state"] == "queued":
                when = f"for {j['hours']:g}h once it starts"
        elif "until" in j:
            when += f", at most until {clock(j['until'])}"
        size = f"{j['cpu']} CPU {j['mem'] / G:.3g}G"
        if booked(j) < j["mem"]:
            size = f"{j['cpu']} CPU {booked(j) / G:.3g}G, limit {j['mem'] / G:.3g}G"
        who = f"thread {j['owner']}" if j["owner"] else "no thread"
        about = [f"{j['id']} {kind} {j['name']}", j["state"], size, when, who, j["why"]]
        if ORDERED.levels:
            about.insert(1, f"level {ORDERED.level(j) + 1}, {ORDERED.name(j)}")
        print(f"  {' | '.join(about)}")
    for name, m in settled().items():
        if not lease(rows, name):
            owner = m["config"].get("user.owner")
            who = f"thread {owner}" if owner else "no thread"
            state = m["status"].lower()
            print(f"  machine {name} | {state}, no reservation | {fate(m)} | {who}")
    warnings(rows)


def disk():
    for name, path in DISKS.items():
        d = shutil.disk_usage(path)
        used = d.used / (d.used + d.free)
        full = " | NEARLY FULL, remove what you no longer need" if used >= 0.8 else ""
        print(f"{path} ({name}) | {d.free / G:.0f}G free of {d.total / G:.0f}G{full}")
    for name, m in settled().items():
        # Incus leaves out the base image, which all machines share.
        size = "size unknown"
        if "root" in m["state"]["disk"]:
            size = f"{m['state']['disk']['root']['usage'] / G:.1f}G beyond the base image"
        limit = m["expanded_devices"]["root"].get("size")
        cap = (
            f"limit {int(limit) / G:g}G" if (limit or "").isdigit() else f"limit {limit or 'none'}"
        )
        owner = m["config"].get("user.owner")
        who = f"thread {owner}" if owner else "no thread"
        print(f"  machine {name} | {size}, {cap} | {m['status'].lower()}, {fate(m)} | {who}")


def show_ports():
    for key, n in sorted(load_ports().items(), key=lambda kv: kv[1]):
        print(n, "in use" if in_use(n) else "idle", key)


def cancel_job(a):
    j = read(a.id)
    guard(j.get("owner"), a.force)
    cancel(j)


def logs(a):
    read(a.id)
    with (ROOT / f"{a.id}.log").open("rb") as log:
        shutil.copyfileobj(log, sys.stdout.buffer)


def wait(a):
    while "code" not in (j := read(a.id)):
        time.sleep(0.25)
    return j["code"]


def main():
    p = parser()
    a = p.parse_args()

    # These take the queue lock themselves, because they also wait or read slowly.
    unlocked = {
        "run": lambda: run(a, p),
        "up": lambda: up(a, p),
        "down": lambda: down(a),
        "rm": lambda: down(a),
        "renew": lambda: renew(a),
        "expose": lambda: expose(a),
        "logs": lambda: logs(a),
        "wait": lambda: wait(a),
        "disk": disk,
    }
    if a.action in unlocked:
        return unlocked[a.action]()

    locked = {
        "submit": lambda: print(enqueue(a, jobs(), p)["id"]),
        "list": lambda: listing(jobs()),
        "status": lambda: status(jobs()),
        "cancel": lambda: cancel_job(a),
        "port": lambda: print(port_for(f"{project()}:{a.service}")),
        "ports": show_ports,
    }
    with queue():
        return locked[a.action]()


if __name__ == "__main__":
    os.umask(0o077)
    for stream in (sys.stdout, sys.stderr):
        # Folders and --why can hold bytes that aren't UTF-8. Show them as they are.
        stream.reconfigure(errors="surrogateescape")
    ROOT.mkdir(parents=True, exist_ok=True)
    if sys.argv[1:] == ["_dispatch"]:
        dispatch()
    elif sys.argv[1:2] == ["_machine"]:
        run_machine(int(sys.argv[2]))
    elif sys.argv[1:2] == ["_stop"]:
        stop_machine(sys.argv[2])
    elif sys.argv[1:] == ["_sweep"]:
        sweep()
        recount()
    else:
        sys.exit(main())
