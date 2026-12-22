"""Exercise machine disk limits and old-machine cleanup. Touches only dtest-* machines.

verify_disk.py         run everything, which needs 2 free CPU, 2G and no queue
verify_disk.py sweep   only check what gets deleted, which needs no room in the pool
"""

import json
import os
import re
import subprocess as sp
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

DAY = 86400


def run(*args, code=0):
    env = {**os.environ, "T3CODE_THREAD_ID": "thread-d"}
    # Without an empty stdin, `incus init` waits to read settings from it.
    io = {"stdin": sp.DEVNULL, "capture_output": True, "text": True}
    r = sp.run(args, **io, timeout=50, env=env, check=False)
    assert r.returncode == code, (args, r)
    return (r.stdout + r.stderr).strip()


def cli(*args, code=0):
    return run("boxjobs", *args, code=code)


def machine(name):
    return next(iter(json.loads(run("incus", "list", f"^{name}$", "--format=json"))), None)


def limit(name):
    return machine(name)["expanded_devices"]["root"].get("size")


def up(name, *args):
    return cli("up", name, "--cpu", "1", "--mem", "1G", *args)


def old(name, *config):
    """A machine that was never started and has been stopped for four days."""
    stamp = f"user.stopped={time.time() - 4 * DAY:.0f}"
    flags = [x for c in (stamp, *config) for x in ("-c", c)]
    run("incus", "init", "base", name, *flags)


def ok(text):
    print("PASS", text, flush=True)


A, B, OLD, KEPT, MANUAL = names = [f"dtest-{n}" for n in ("a", "b", "old", "kept", "manual")]
work = Path(tempfile.mkdtemp(prefix="dtest-"))
(work / "project.txt").write_text("keep me")
others = {m["name"] for m in json.loads(run("incus", "list", "--format=json"))} - set(names)


def limits():
    with ThreadPoolExecutor() as pool:
        first = pool.submit(up, A, "--mount", str(work), "--disk", "3G")
        second = pool.submit(up, B)
        said = first.result(), second.result()
    assert all("files deleted 3 days after it stops" in s for s in said), said
    assert limit(A) == str(3 << 30) and limit(B) == str(20 << 30), (limit(A), limit(B))
    ok("new machines get the default limit or the one asked for, and `up` says what happens")

    # The timer does this every minute, because deleting any machine can switch limits off.
    cli("_sweep")
    accounting = run("btrfs", "quota", "status", "/var/lib/incus/storage-pools/default")
    assert re.search(r"Inconsistent:\s+no", accounting), accounting
    fill = "dd if=/dev/zero of=/fill bs=1M count=4000 2>&1; rm /fill; echo ok > /after; cat /after"
    out = run("incus", "exec", A, "--", "sh", "-c", fill)
    assert "Disk quota exceeded" in out and out.endswith("ok"), out
    ok("a machine can't write past its limit, and works again once it frees space")

    run("incus", "exec", A, "--", "sh", "-c", "head -c 1G /dev/urandom > /data; sync")
    line = next(x for x in cli("disk").splitlines() if A in x)
    assert re.search(r"1\.\dG beyond the base image, limit 3G \| running", line), line
    ok("`disk` shows how much a machine uses and its limit")

    up(A, "--disk", "5G", "--keep")
    assert limit(A) == str(5 << 30)
    assert machine(A)["config"]["user.cleanup"] == "never"
    ok("a running machine can be given more disk and marked to keep")

    run("incus", "config", "set", B, f"user.stopped={time.time() - 4 * DAY:.0f}")
    cli("_sweep")
    assert machine(B)["status"] == "Running"
    assert "files deleted 3 days after it stops" in cli("down", B)
    cli("_sweep")
    stamp = float(machine(B)["config"]["user.stopped"])
    assert time.time() - stamp < 60
    line = next(x for x in cli("status").splitlines() if B in x)
    assert "files deleted after" in line, line
    cli("_sweep")
    assert float(machine(B)["config"]["user.stopped"]) == stamp
    ok("the 3 days start when it stops, not at an earlier stop, and status shows the date")


def deletion():
    def create():
        old(OLD, "user.cleanup=auto", "user.owner=thread-d")
        old(KEPT, "user.cleanup=never", "user.owner=thread-d")
        old(MANUAL)

    with ThreadPoolExecutor() as pool:
        made = pool.submit(create)
        while not made.done():
            cli("status")
            cli("disk")
        made.result()
    ok("`status` and `disk` work while machines are being created")

    run("incus", "config", "device", "add", OLD, "work", "disk", f"source={work}", "path=/work")
    cli("expose", OLD, "3000")
    shown = cli("disk").splitlines()
    assert [x.split()[0] for x in shown[:3]] == [
        "/",
        "/tmp",
        "/var/lib/incus/storage-pools/default",
    ]
    assert all(re.search(r"\d+G free of \d+G", x) for x in shown[:3]), shown
    line = next(x for x in shown if OLD in x)
    assert "limit none" in line and "files deleted after" in line and "thread-d" in line, line
    ok("`disk` shows free space and who owns each machine")
    said = [x.split(",")[0] for x in cli("_sweep").splitlines() if x.startswith("deleted")]
    assert said == [f"deleted {OLD}"], said
    assert machine(OLD) is None and machine(KEPT) and machine(MANUAL)
    assert OLD not in cli("ports")
    assert (work / "project.txt").read_text() == "keep me"
    ok("only the old machine is deleted, with its port; kept, manual and project files stay")


if sys.argv[1:] != ["sweep"]:
    pool = cli("status")
    cpu, mem = re.search(r"free (\d+) CPU ([\d.]+)G", pool).groups()
    assert "0 queued" in pool and int(cpu) >= 2 and float(mem) >= 2, "no room in the pool"
try:
    if sys.argv[1:] != ["sweep"]:
        limits()
    deletion()

    now = {m["name"] for m in json.loads(run("incus", "list", "--format=json"))}
    assert others <= now, others - now
    ok("no other machine was touched")
finally:
    for m in names:
        if machine(m) or f" {m} " in cli("status"):
            cli("rm", m, "--force")
    (work / "project.txt").unlink()
    work.rmdir()
assert not any(machine(m) for m in names)
ok("cleanup")
