"""Check which project goes first. Needs an idle queue, and a separate machine: it replaces the
settings file for a while.

Runs every check, or only the named ones, and says at the end how many failed.
"""

import contextlib
import fcntl
import json
import os
import subprocess as sp
import sys
import tempfile
import time
from pathlib import Path

root = Path("/root/.local/state/boxjobs")
settings = Path("/etc/boxjobs.json")
pool = os.cpu_count() - 4
top = Path(tempfile.mkdtemp(prefix="verify-order-"))
# Real owners of delegated work look like the second pattern.
LEVELS = {
    "levels": [
        {"name": "Urgent", "threads": ["lead-1"], "machines": ["vtest-urgent"]},
        {"name": "Main", "folders": [f"{top}/main"], "threads": ["*%3Afleet-main-*"]},
    ],
    "turn_after_minutes": 30,
}
CHILD = "thread:delegated-task:command%3Amcp%3A6082%3Adelegate-task%3Afleet-main-screens-1"


def cli(*args, code=0, owner="", cwd="/"):
    env = os.environ | {"T3CODE_THREAD_ID": owner}
    command = ["boxjobs", *args]
    r = sp.run(command, capture_output=True, timeout=60, check=False, env=env, cwd=cwd, text=True)
    assert r.returncode == code, (args, r.returncode, r.stdout[-300:], r.stderr[-600:])
    return r.stdout.strip()


def submit(cpu, *argv, why="", **who):
    return int(cli("submit", "--cpu", str(cpu), "--mem", "64M", "--why", why, "--", *argv, **who))


def other(cpu, why=""):
    return submit(cpu, "sleep", "60", why=why)


def main_job(cpu):
    return submit(cpu, "sleep", "60", cwd=top / "main" / "part")


def urgent(cpu):
    return submit(cpu, "sleep", "60", owner="lead-1")


def job(i):
    return json.loads((root / f"{i}.json").read_text())


def states(*ids):
    return [job(i)["state"] for i in ids]


def waited(i, minutes):
    """Pretend that a job has been waiting this long."""
    with (root / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        j = job(i)
        j["added"] = time.time() - minutes * 60
        (root / f"{i}.json").write_text(json.dumps(j))


def until(check, seconds=10):
    end = time.time() + seconds
    while not (found := check()):
        assert time.time() < end, "waited too long"
        time.sleep(0.05)
    return found


def running(*ids):
    until(lambda: set(states(*ids)) == {"running"})


def order(text):
    """Replace the settings file, and wait until the dispatcher has seen it."""
    if text is None:
        settings.unlink(missing_ok=True)
    else:
        settings.write_text(text)
    time.sleep(0.6)


def log_since(start):
    command = ["journalctl", "-u", "boxjobs", "--since", f"@{start:.6f}", "-o", "cat"]
    return sp.run(command, capture_output=True, text=True, check=True).stdout


def line(i):
    return next(x for x in cli("status").splitlines() if x.startswith(f"  {i} "))


def higher_level_goes_first():
    hold = other(pool)
    running(hold)
    low = other(pool, why="Urgent, Main, please hurry")
    middle = main_job(pool)
    child = submit(pool, "sleep", "60", owner=CHILD)
    high = urgent(pool)
    out = cli("status")
    assert f"Next: job {high} " in out and "It goes first because Urgent is level 1" in out, out
    assert "level 3, no listed project" in line(low), out
    assert "level 2, Main" in line(middle) and "level 2, Main" in line(child), out
    # Running work is never stopped for a higher level.
    time.sleep(1)
    assert states(hold, high) == ["running", "queued"]
    cli("cancel", str(hold))
    for i, after in ((high, middle), (middle, child), (child, low)):
        running(i)
        assert states(after) == ["queued"], (i, after)
        cli("cancel", str(i), owner=job(i)["owner"])
    running(low)


def nobody_can_raise_a_job():
    for option in ("--level", "--priority", "--order"):
        cli("submit", option, "1", "--", "true", code=2)
        cli("up", "vtest-raise", option, "1", code=2)
    # Beside the folder, not in it.
    i = submit(1, "sleep", "60", cwd=top / "main-copy")
    assert "level 3" in line(i), line(i)


def low_level_gets_its_turn():
    hold = main_job(pool - 2)
    running(hold)
    low = other(pool)
    # Under its limit, work of a higher level still takes the room.
    waited(low, 29)
    first = main_job(1)
    running(first)
    waited(low, 31)
    time.sleep(0.5)
    stream = [main_job(1) for _ in range(5)]
    time.sleep(1.5)
    assert set(states(*stream)) == {"queued"}, states(*stream)
    out = cli("status")
    assert f"Next: job {low} " in out and "because it waited over 30 min" in out, out
    # Only the first level still goes before it.
    high = urgent(1)
    running(high)
    for i in (hold, first, high):
        cli("cancel", str(i), owner=job(i)["owner"])
    running(low)
    assert set(states(*stream)) == {"queued"}
    cli("cancel", str(low))
    running(*stream)


def large_urgent_job_is_not_passed_for_ever():
    hold = other(pool - 2)
    running(hold)
    large = urgent(pool)
    small = main_job(1)
    running(small)
    waited(large, 11)
    behind = [urgent(1), main_job(1), other(1)]
    waited(behind[2], 40)
    time.sleep(1.5)
    assert set(states(*behind)) == {"queued"}, states(*behind)
    cli("cancel", str(hold))
    cli("cancel", str(small))
    running(large)
    assert set(states(*behind)) == {"queued"}


def jobs_from_before_get_a_level():
    order(None)
    hold = other(pool)
    running(hold)
    low, middle = other(pool), main_job(pool)
    added = job(middle)["added"]
    out = cli("status")
    assert f"Next: job {low} " in out, out
    start = time.time()
    order(json.dumps(LEVELS))
    until(lambda: "Order: Urgent, Main, everything else" in log_since(start))
    sp.run(["systemctl", "restart", "boxjobs"], check=True)
    cli("cancel", str(hold))
    running(middle)
    assert states(low) == ["queued"] and job(middle)["added"] == added


def broken_settings_mean_plain_order():
    cases = [None, "", "{", "[]", "null", '{"levels": {}}', '{"levels": [{}]}', "[" * 5000]
    cases += ['{"levels": [{"name": "x", "folder": ["/"]}]}', '{"level": []}']
    cases += ['{"levels": [{"name": "x", "threads": "abc"}]}', '{"turn_after_minutes": "x"}']
    cases += ['{"levels": [{"name": "x", "threads": [1]}]}', '{"turn_after_minutes": NaN}']
    hold = other(pool)
    running(hold)
    low, high = other(pool), urgent(pool)
    for text in cases:
        start = time.time()
        order(text)
        out = cli("status")
        assert f"WARNING: {settings} can't be used, so no project goes first" in out, (text, out)
        assert f"Next: job {low} " in out, (text, out)
        until(lambda start=start: "can't be used" in log_since(start))
    settings.write_bytes(b"\xff\xfe")
    assert "can't be used" in cli("status")
    cli("cancel", str(hold))
    running(low)
    order('{"levels": []}')
    out = cli("status")
    assert "WARNING" not in out and "level" not in out, out
    assert states(high) == ["queued"]


def first_level_gives_way_later():
    ids = {urgent(1): "300", other(1): "500", main_job(1): "500"}
    running(*ids)
    for i, score in ids.items():
        procs = Path(f"/sys/fs/cgroup/boxjobs.slice/boxjob-{i}.service/cgroup.procs")
        for pid in procs.read_text().split():
            assert Path(f"/proc/{pid}/oom_score_adj").read_text().strip() == score, i
    try:
        for name, score, weight in (("vtest-urgent", "300", 100), ("vtest-other", "450", 50)):
            cli("up", name, "--cpu", "1", "--mem", "1G")
            command = ["incus", "exec", name, "--", "cat", "/proc/1/oom_score_adj"]
            assert sp.check_output(command, text=True).strip() == score, name
            found = Path(f"/sys/fs/cgroup/lxc.payload.{name}/cpu.weight").read_text()
            assert int(found) == weight, (name, found)
    finally:
        for name in ("vtest-urgent", "vtest-other"):
            with contextlib.suppress(AssertionError):
                cli("rm", name)


CHECKS = [
    higher_level_goes_first,
    nobody_can_raise_a_job,
    low_level_gets_its_turn,
    large_urgent_job_is_not_passed_for_ever,
    jobs_from_before_get_a_level,
    broken_settings_mean_plain_order,
    first_level_gives_way_later,
]
assert not (root / "active").exists(), "queue is busy"
before = settings.read_text() if settings.exists() else None
(top / "main" / "part").mkdir(parents=True)
(top / "main-copy").mkdir()
failed = 0
try:
    for check in CHECKS:
        if sys.argv[1:] and check.__name__ not in sys.argv[1:]:
            continue
        order(json.dumps(LEVELS))
        try:
            check()
            print("PASS", check.__name__.replace("_", " "), flush=True)
        except Exception as e:
            failed += 1
            print("FAIL", check.__name__.replace("_", " "), repr(e)[:1500], flush=True)
        for path in root.glob("*.json"):
            if path.stem.isdigit() and "code" not in (j := json.loads(path.read_text())):
                cli("cancel", path.stem, owner=j["owner"])
        until(lambda: not (root / "active").exists(), 30)
finally:
    order(before)
sys.exit(1 if failed else 0)
