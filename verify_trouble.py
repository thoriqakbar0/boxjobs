"""Check that boxjobs carries on when things go wrong. Needs an idle queue, and a separate machine:
for a few seconds it hides the saved jobs behind a small disk that it fills.

Runs every check, or only the named ones, and says at the end how many failed.
"""

import contextlib
import fcntl
import json
import os
import shutil
import subprocess as sp
import sys
import tempfile
import time
from pathlib import Path

root = Path("/root/.local/state/boxjobs")
pool = os.cpu_count() - 4


def cli(*args, code=0):
    r = sp.run(["boxjobs", *args], capture_output=True, timeout=30, check=False)
    assert r.returncode == code, (args, r.returncode, r.stdout[-300:], r.stderr[-600:])
    return r.stdout.decode(errors="replace").strip()


def submit(cpu, *argv, extra=()):
    return int(cli("submit", "--cpu", str(cpu), "--mem", "64M", *extra, "--", *argv))


def job(i):
    return json.loads((root / f"{i}.json").read_text())


def change(i, **values):
    """Change a saved job. None removes a field."""
    with (root / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        j = {k: v for k, v in (job(i) | values).items() if v is not None}
        (root / f"{i}.json").write_text(json.dumps(j))


def until(check, seconds=10):
    end = time.time() + seconds
    while not (found := check()):
        assert time.time() < end, "waited too long"
        time.sleep(0.05)
    return found


def running(i):
    until(lambda: job(i)["state"] == "running")


def systemctl(*args):
    return sp.run(["systemctl", *args, "boxjobs"], capture_output=True, text=True, check=False)


def full_disk_does_not_stop_the_queue():
    systemctl("stop")
    sp.run(["mount", "-t", "tmpfs", "-o", "size=1M", "tmpfs", str(root)], check=True)
    try:
        systemctl("start")
        i = submit(1, "sh", "-c", "sleep 2; exit 5")
        running(i)
        with contextlib.suppress(OSError), (root / "fill").open("wb") as out:
            while True:
                out.write(b"x" * 4096)
                out.flush()
        # systemd used to give up after five restarts, which took about six seconds.
        time.sleep(9)
        assert systemctl("is-active").stdout.strip() == "active", systemctl("status").stdout
        assert "WARNING: boxjobs has a problem" in (out := cli("status")), out
        assert "No space left" in out, out
        (root / "fill").unlink()
        cli("wait", str(i), code=5)
        cli("wait", str(submit(1, "true")))
        time.sleep(1.5)
        assert "WARNING" not in (out := cli("status")), out
    finally:
        systemctl("stop")
        sp.run(["umount", str(root)], check=True)
        systemctl("reset-failed")
        systemctl("start")


def damaged_job_does_not_stop_the_others():
    whole = {"id": 0, "state": "queued", "name": "x", "cpu": 1, "mem": 1, "owner": "", "why": ""}
    whole |= {"cwd": "/", "added": 1.0, "argv": ["true"], "path": "/bin"}
    cases = ["", '{"id": 0, "sta', "[]", "null", "\0", "[" * 5000, '{"id": 0}']
    cases += [json.dumps(whole | c) for c in ({"state": "odd"}, {"expect": "x"}, {"argv": [1]})]
    hold = submit(1, "sleep", "60")
    running(hold)
    bad = root / "0.json"
    try:
        for text in cases:
            bad.write_text(text)
            cli("wait", str(submit(1, "true")))
            assert f"WARNING: {bad} can't be read" in (out := cli("status")), (text, out)
            cli("list", code=1)
        bad.unlink()
        bad.mkdir()
        cli("wait", str(submit(1, "true")))
        bad.rmdir()
        # Not a job, so nobody is warned.
        (root / "notes.json").write_text("{}")
        cli("wait", str(submit(1, "true")))
        # The newest one, so its number must not be given out again.
        last = submit(1, "sleep", "60")
        running(last)
        text = (root / f"{last}.json").read_text()
        (root / f"{last}.json").write_text(text[:40])
        after = submit(1, "true")
        assert after == last + 1, (last, after)
        cli("wait", str(after))
        (root / f"{last}.json").write_text(text)
        cli("cancel", str(last))
        cli("wait", str(last), code=130)

        assert job(hold)["state"] == "running" and "WARNING" not in cli("status")
    finally:
        (root / "notes.json").unlink(missing_ok=True)
        if bad.is_dir():
            bad.rmdir()
        bad.unlink(missing_ok=True)
        systemctl("reset-failed")
        systemctl("start")
        cli("cancel", str(hold))


def hung_job_is_stopped_at_its_limit():
    i = submit(
        1, "sh", "-c", "trap '' TERM; sleep 987 & wait; sleep 987", extra=["--hours", "0.0006"]
    )
    cli("wait", str(i), code=124)
    assert "stopped at its 0.0006h time limit" in cli("logs", str(i)), cli("logs", str(i))
    assert sp.run(["pgrep", "-fx", "sleep 987"], check=False).returncode == 1
    i = submit(1, "sleep", "60")
    running(i)
    j = job(i)
    assert j["hours"] == 2 and 7190 < j["until"] - j["started"] < 7210, j
    # The dispatcher is stopped while the limit passes.
    systemctl("stop")
    change(i, until=time.time() - 1)
    systemctl("start")
    cli("wait", str(i), code=124)
    cli("submit", "--hours", "0", "--", "true", code=2)


def job_from_an_older_version_has_no_limit():
    hold = submit(pool, "sleep", "60")
    running(hold)
    waiting = submit(1, "sleep", "60")
    change(waiting, hours=None)
    change(hold, hours=None, until=None)
    time.sleep(1)
    assert job(hold)["state"] == "running" and "WARNING" not in cli("status")
    cli("cancel", str(hold))
    running(waiting)
    assert "until" not in job(waiting), job(waiting)
    cli("cancel", str(waiting))


def any_reason_can_be_shown():
    i = submit(1, "sleep", "60", extra=["--why", b"caf\xe9 \xff"])
    try:
        # Python forgives such bytes by itself in the last two.
        for lang in ("en_US.UTF-8", "C.UTF-8", "C"):
            env = os.environ | {"LANG": lang, "LC_ALL": lang}
            r = sp.run(["boxjobs", "status"], capture_output=True, env=env, check=False)
            assert r.returncode == 0, r
            assert b"caf\xe9" in r.stdout or b"caf\xef\xbf\xbd" in r.stdout, r
    finally:
        cli("cancel", str(i))


def jobs_that_fit_pass_for_ten_minutes():
    hold = submit(pool - 2, "sleep", "60")
    running(hold)
    large = submit(pool, "sleep", "60")
    cli("wait", str(submit(1, "true")))
    assert job(large)["state"] == "queued"
    machine = submit(1, "sleep", "60")
    # A machine could stay for days, so it waits behind the large job.
    change(machine, machine="stand-in", state="queued", cores=None, started=None)
    # From here on nothing passes the large one, however small.
    change(large, added=job(large)["added"] - 600)
    small = [submit(1, "true") for _ in range(5)]
    time.sleep(1.5)
    assert {job(i)["state"] for i in small} == {"queued"}, [job(i) for i in small]
    assert f"is behind job {large}" in (why := why_waiting()), why
    cli("cancel", str(hold))
    running(large)
    assert {job(i)["state"] for i in small} == {"queued"}
    cli("cancel", str(large))
    for i in small:
        cli("wait", str(i))
    cli("cancel", str(machine))


def work_stuck_at_its_own_limit_holds_nobody_up():
    # Reads a file larger than its limit over and over, so it is always waiting for memory.
    data = "/var/tmp/verify-cramped"
    code = "import mmap,sys; f=open(sys.argv[1],'rb'); m=mmap.mmap(f.fileno(),0,prot=1)\n"
    code += "while True:\n for i in range(0,len(m),4096): m[i]"
    readers = f'for i in 1 2 3 4; do python3 -c "$0" {data} & done; wait'
    big = f"head -c 300M /dev/urandom >{data}; {readers}"
    i = int(cli("submit", "--cpu", "2", "--mem", "120M", "--", "sh", "-c", big, code))
    try:
        running(i)
        group = Path(f"/sys/fs/cgroup/boxjobs.slice/boxjob-{i}.service")
        until(lambda: figure(group / "memory.pressure") > 10, 60)
        # The rest of the server shows the same figure, as it did when this happened for real.
        with figures(memory=14, io=0):
            cli("wait", str(submit(1, "true")))
        until(lambda: "fills its memory limit and is stuck" in cli("status"), 5)
        out = cli("status")
        assert f"WARNING: job {i} (sh) fills its memory limit" in out, out
        # With a group beside it that is stuck as well, the server is really short of memory.
        with figures(memory=14, io=0), other_group_stuck():
            held = submit(1, "true")
            time.sleep(1.5)
            assert job(held)["state"] == "queued", job(held)
            assert "is held for up to 10 min" in (out := cli("status")), out
        cli("wait", str(held))
    finally:
        cli("cancel", str(i))
        cli("wait", str(i), code=130)
        Path(data).unlink(missing_ok=True)


def figure(path):
    return float(path.read_text().split("full avg10=")[1].split("avg60=")[1].split()[0])


@contextlib.contextmanager
def stand_in(folder, files):
    """Put other text in place of kernel files for a while."""
    made = Path(tempfile.mkdtemp())
    done = []
    try:
        for name, text in files.items():
            (made / name).write_text(text)
            sp.run(["mount", "--bind", str(made / name), str(folder / name)], check=True)
            done.append(folder / name)
        yield
    finally:
        for path in done:
            sp.run(["umount", str(path)], check=True)
        shutil.rmtree(made)


def line(value):
    text = f"avg10={value:.2f} avg60={value:.2f} avg300=0.00 total=0\n"
    return f"some {text}full {text}"


def figures(memory, io):
    return stand_in(Path("/proc/pressure"), {"memory": line(memory), "io": line(io)})


def other_group_stuck():
    return stand_in(Path("/sys/fs/cgroup/system.slice"), {"memory.pressure": line(14)})


def why_waiting():
    """What `run` says about a new small job."""
    run = ["boxjobs", "run", "--cpu", "1", "--mem", "64M", "--", "true"]
    with sp.Popen(run, stderr=sp.PIPE, stdout=sp.DEVNULL, text=True) as p:
        line = p.stderr.readline()
        p.terminate()
    return line


CHECKS = [
    full_disk_does_not_stop_the_queue,
    damaged_job_does_not_stop_the_others,
    hung_job_is_stopped_at_its_limit,
    job_from_an_older_version_has_no_limit,
    any_reason_can_be_shown,
    jobs_that_fit_pass_for_ten_minutes,
    work_stuck_at_its_own_limit_holds_nobody_up,
]
assert not (root / "active").exists(), "queue is busy"
failed = 0
for check in CHECKS:
    if sys.argv[1:] and check.__name__ not in sys.argv[1:]:
        continue
    try:
        check()
        print("PASS", check.__name__.replace("_", " "), flush=True)
    except Exception as e:
        failed += 1
        print("FAIL", check.__name__.replace("_", " "), repr(e)[:1500], flush=True)
    for path in root.glob("*.json"):
        if path.stem.isdigit() and "code" not in json.loads(path.read_text()):
            cli("cancel", path.stem)
    until(lambda: not (root / "active").exists(), 30)
sys.exit(1 if failed else 0)
