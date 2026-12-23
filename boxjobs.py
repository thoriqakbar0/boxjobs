#!/usr/bin/python3 -I
"""Shares this server between agents: queued jobs, small Linux machines and port numbers."""

import argparse
import contextlib
import fcntl
import json
import os
import re
import shutil
import socket
import subprocess as sp
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path("/root/.local/state/boxjobs")
FLAG = ROOT / "active"
G = 1024**3
# Cores 0-3 and 12 GiB stay free for T3, its agents, SSH and the system.
CORES = range(4, os.cpu_count())
RAM = (os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // G - 12) * G
SLICE = "boxjobs.slice"
HELD = {"starting", "running", "cancelling"}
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
CALLER = os.environ.get("T3CODE_THREAD_ID", "")


@contextlib.contextmanager
def queue():
    with (ROOT / "lock").open("a") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield


def save(job):
    path = ROOT / f"{job['id']}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(job))
    tmp.replace(path)


def read(i):
    try:
        return json.loads((ROOT / f"{i}.json").read_text())
    except FileNotFoundError:
        raise SystemExit(f"Unknown job {i}") from None


def jobs():
    return [read(i) for i in sorted(int(p.stem) for p in ROOT.glob("*.json"))]


def note(j, text):
    with (ROOT / f"{j['id']}.log").open("a") as log:
        log.write(f"boxjobs: {text}\n")


def finish(j, state, code):
    j.update(state=state, code=code)
    j.pop("argv", None)
    j.pop("path", None)
    save(j)


def unit(j):
    return f"boxjob-{j['id']}.service"


def systemctl(*args):
    return sp.run(["/usr/bin/systemctl", *args], capture_output=True, text=True, check=False)


def show(j):
    fields = "LoadState,ActiveState,SubState,Result,ExecMainCode,ExecMainStatus"
    r = systemctl("show", unit(j), "-p", fields)
    if r.returncode:
        raise RuntimeError(r.stderr)
    return dict(line.split("=", 1) for line in r.stdout.splitlines())


def available():
    """Memory jobs could use if none were running."""
    info = Path("/proc/meminfo").read_text()
    free = int(re.search(r"MemAvailable:\s+(\d+)", info)[1]) * 1024
    groups = Path("/sys/fs/cgroup")
    used = 0
    for group in [groups / SLICE, *groups.glob("lxc.payload.*")]:
        with contextlib.suppress(FileNotFoundError):
            stat = (group / "memory.stat").read_text()
            used += int(re.search(r"^anon (\d+)", stat, re.M)[1])
    return free + used - G


def remaining(rows):
    held = [j for j in rows if j["state"] in HELD]
    taken = {c for j in held for c in j["cores"]}
    mem = min(RAM, available()) - sum(j["mem"] for j in held)
    return [c for c in CORES if c not in taken], mem


def start(j, cores):
    j.update(state="starting", cores=cores, started=time.time())
    save(j)
    stop = ["--property=TimeoutStopSec=2"]
    if "machine" in j:
        # Runs however the unit ends, so a machine never outlives its reservation.
        stop = [
            "--property=TimeoutStopSec=40",
            f"--property=ExecStopPost={SELF} _stop {j['machine']}",
        ]
    r = sp.run(
        [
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
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if r.returncode:
        note(j, r.stderr.strip())
        systemctl("reset-failed", unit(j))
        finish(j, "failed", 126)
    else:
        j.update(state="running")
        save(j)


def maintain(j):
    s = show(j)
    gone = s["LoadState"] == "not-found"
    if j["state"] == "cancelling":
        if gone or s["ActiveState"] in {"inactive", "failed"}:
            systemctl("reset-failed", unit(j))
            finish(j, "cancelled", 130)
        else:
            systemctl("stop", "--no-block", unit(j))
    elif gone and j["state"] == "starting":
        j.update(state="queued")
        save(j)
    elif gone:
        note(j, "lost, probably because the machine restarted")
        finish(j, "failed", 125)
    elif s["ActiveState"] == "failed" or s["SubState"] == "exited":
        code = int(s["ExecMainStatus"]) + (0 if s["ExecMainCode"] == "1" else 128)
        if s["Result"] == "oom-kill":
            code = 137
            note(j, f"killed for going over its {j['mem'] / G:g}G memory limit")
        # Stopping also ends anything the command left in the background.
        systemctl("stop", unit(j))
        systemctl("reset-failed", unit(j))
        finish(j, "failed" if code else "done", code)
    elif j["state"] == "starting":
        j.update(state="running")
        save(j)


def tick():
    rows = [j for j in jobs() if "code" not in j]
    if not rows:
        FLAG.unlink(missing_ok=True)
    for j in rows:
        if j["state"] in HELD:
            maintain(j)
    # Strictly first in, first out, so a large job is never starved by small ones.
    for j in rows:
        if j["state"] == "queued":
            cores, mem = remaining(rows)
            if j["cpu"] > len(cores) or j["mem"] > mem:
                return
            start(j, cores[: j["cpu"]])


def dispatch():
    while True:
        if FLAG.exists():
            with queue():
                tick()
        time.sleep(0.25)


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
    network = m["state"]["network"] or {}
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
    incus("config", "device", "remove", name, "work", check=False)
    incus("start", name)
    while not (ip := address(machines()[name])):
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
        if time.time() >= read(i)["until"]:
            print(f"lease ended; {fate(machines()[name])}, run `boxjobs up` to continue")
            stop_machine(name)
            break
        time.sleep(5)


def lease(rows, name):
    return next((j for j in rows if j.get("machine") == name and "code" not in j), None)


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
    with queue():
        rows = jobs()
        j = lease(rows, a.name)
        if not j:
            old = machines().get(a.name)
            if old:
                guard(old["config"].get("user.owner"), a.force)
            extra = {
                "machine": a.name,
                "until": time.time() + a.hours * 3600,
                "mount": str(Path(a.mount).resolve(strict=True)) if a.mount else "",
                "keep": a.keep,
                "disk": a.disk,
            }
            j = add(a, rows, p, [SELF, "_machine", "ID"], a.name, extra)
        else:
            guard(j["owner"], a.force)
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
    # The machine may have been running already, so its options were not applied at start.
    configure(a.name, a.keep, a.disk)
    print(f"{a.name} is ready at {j['ip']} until {clock(j['until'])}")
    print(f"Run commands with: incus exec {a.name} -- COMMAND")
    print(f"When it stops: {fate(machines()[a.name])}")
    return 0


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
        if a.name in machines():
            incus("delete", "--force", a.name)
        with queue():
            forget(a.name)
    elif a.name in (left := machines()):
        print(f"{a.name} is stopped, {fate(left[a.name])}")


def renew(a):
    with queue():
        j = lease(jobs(), a.name)
        if not j:
            raise SystemExit(f"{a.name} is not running")
        guard(j["owner"], a.force)
        j["until"] = time.time() + a.hours * 3600
        save(j)
    print(f"{a.name} now runs until {clock(j['until'])}")


def load_ports():
    path = ROOT / "ports"
    ports = json.loads(path.read_text()) if path.exists() else {}
    # Folder keys start with a slash. Machine keys are cleared by `rm` instead.
    return {k: v for k, v in ports.items() if k[0] != "/" or Path(k.rsplit(":", 1)[0]).exists()}


def save_ports(ports):
    tmp = ROOT / "ports.tmp"
    tmp.write_text(json.dumps(ports))
    tmp.replace(ROOT / "ports")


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


def parser():
    p = argparse.ArgumentParser(
        description=__doc__,
        epilog="Example: boxjobs submit --mem 8G --cpu 8 -- pnpm test",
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
    run = sub.add_parser("submit", help="queue a command and print its ID")
    size_options(run, 1, 1)
    run.add_argument("argv", nargs=argparse.REMAINDER, help="-- command [args ...]")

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
        q.add_argument("--hours", type=float, default=8, help="lease length (default 8)")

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
    i = rows[-1]["id"] + 1 if rows else 1
    (ROOT / f"{i}.log").touch()
    j = {
        "id": i,
        "state": "queued",
        "name": name,
        "argv": [str(i) if x == "ID" and extra else x for x in argv],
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


def submit(a, rows, p):
    argv = a.argv[1:] if a.argv[:1] == ["--"] else a.argv
    if not argv or not argv[0]:
        p.error("give a command after --")
    print(add(a, rows, p, argv, Path(argv[0]).name, {})["id"])


def listing(rows):
    print("ID STATE CPU MEM EXIT COMMAND")
    for j in rows:
        size = f"{j['mem'] / G:.3g}G"
        print(j["id"], j["state"], j["cpu"], size, j.get("code", "-"), repr(j["name"]))


def status(rows):
    cores, mem = remaining(rows)
    queued = sum(j["state"] == "queued" for j in rows)
    running = sum(j["state"] in HELD for j in rows)
    print(f"Pool {len(CORES)} CPU {RAM / G:g}G | free {len(cores)} CPU {max(0, mem) / G:.1f}G")
    print(f"{running} running, {queued} queued")
    for j in rows:
        if "code" in j:
            continue
        kind = "machine" if "machine" in j else "job"
        when = f"until {clock(j['until'])}" if "until" in j else f"since {clock(j['added'])}"
        size = f"{j['cpu']} CPU {j['mem'] / G:.3g}G"
        who = f"thread {j['owner']}" if j["owner"] else "no thread"
        print(
            f"  {j['id']} {kind} {j['name']} | {j['state']} | {size} | {when} | {who} | {j['why']}"
        )
    for name, m in settled().items():
        if not lease(rows, name):
            owner = m["config"].get("user.owner")
            who = f"thread {owner}" if owner else "no thread"
            state = m["status"].lower()
            print(f"  machine {name} | {state}, no reservation | {fate(m)} | {who}")
    if systemctl("is-active", "--quiet", "boxjobs").returncode:
        print("WARNING: boxjobs.service is not running, so nothing will start")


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
        "submit": lambda: submit(a, jobs(), p),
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
