"""Exercise the installed boxjobs with short jobs. Needs an idle queue."""

import fcntl
import json
import os
import re
import shutil
import subprocess as sp
import tempfile
import time
from pathlib import Path

root = Path("/root/.local/state/boxjobs")


def cli(*args, code=0):
    r = sp.run(["boxjobs", *args], capture_output=True, text=True, timeout=25, check=False)
    assert r.returncode == code, (args, r)
    return r.stdout.strip()


def submit(cpu, *argv, mem="256M"):
    return cli("submit", "--cpu", str(cpu), "--mem", mem, "--", *argv)


def job(i):
    return json.loads((root / f"{i}.json").read_text())


def expect(i, s):
    for _ in range(100):
        if job(i)["state"] == s:
            return
        time.sleep(0.1)
    raise AssertionError((i, job(i), s))


def age(i, seconds):
    """Make a queued job look as if it has waited this much longer."""
    with (root / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        waited = job(i)
        waited["added"] -= seconds
        (root / f"{i}.json").write_text(json.dumps(waited))


def ok(text):
    print("PASS", text, flush=True)


assert not (root / "active").exists(), "queue is busy"
os.environ["BOXJOBS_TEST_PRIVATE"] = "hidden"
pool = os.cpu_count() - 4

a = submit(pool - 4, "sh", "-c", "trap '' TERM; sleep 60 & echo $!; wait; sleep 60")
b = submit(4, "sh", "-c", "nproc; cat /proc/self/cgroup; sleep 60")
c = submit(8, "echo", "large")
d = submit(1, "echo", "small")
expect(a, "running")
expect(b, "running")
time.sleep(0.7)
assert [job(i)["state"] for i in (c, d)] == ["queued", "queued"]
assert not set(job(a)["cores"]) & set(job(b)["cores"])
ok("a full pool makes later jobs wait, in order")

out = cli("logs", b).splitlines()
assert out[0] == "4" and "boxjobs.slice" in out[1] and "t3code" not in out[1], out
ok("a job sees only its own 4 cores and runs outside T3")

sp.run(["systemctl", "kill", "-s", "KILL", "--kill-whom=main", "boxjobs"], check=True)
time.sleep(2)
assert job(a)["state"] == job(b)["state"] == "running"
ok("running jobs survive a killed dispatcher")

cli("cancel", c)
cli("wait", c, code=130)
child = cli("logs", a)
cli("cancel", a)
cli("wait", a, code=130)
assert not Path(f"/proc/{child}").exists()
cli("wait", d)
cli("cancel", b)
cli("wait", b, code=130)
ok("cancel ends stubborn jobs and their children, and the queue moves on")

m = submit(1, "python3", "-c", "x = b'1' * (600 << 20); print('escaped')", mem="200M")
cli("wait", m, code=137)
log = cli("logs", m)
assert "memory limit" in log and "escaped" not in log, log
ok("a job over its memory limit is killed and its log says why")

e = submit(1, "sh", "-c", "exit 37")
f = submit(1, "printf", "%s", "$HOME ; * %h ${PATH}")
g = submit(1, "sh", "-c", 'pwd; echo "${BOXJOBS_TEST_PRIVATE-unset}" >&2; echo $HOME')
h = submit(1, "/nonexistent/thing")
s = submit(1, "sh", "-c", "kill -KILL $$")
cli("wait", e, code=37)
cli("wait", f)
cli("wait", g)
cli("wait", h, code=127)
cli("wait", s, code=137)
assert cli("logs", f) == "$HOME ; * %h ${PATH}", cli("logs", f)
assert cli("logs", g) == f"{Path.cwd()}\nunset\n/root", cli("logs", g)
assert "memory limit" not in cli("logs", s)
ok("exit codes, arguments, folder and clean environment")

cli("submit", "--cpu", str(pool + 1), "--", "true", code=2)
cli("submit", "--mem", "900G", "--", "true", code=2)
ok("requests larger than the pool are refused")

# Stand-in figures for free memory, since the real ones move.
total = int(re.search(r"^Pool \d+ CPU (\d+)G", cli("status"))[1])
figures = Path(tempfile.mkdtemp()) / "meminfo"
real = Path("/proc/meminfo").read_text()


def free_memory(gigabytes):
    line = f"MemAvailable: {gigabytes << 20:>12} kB"
    text = re.sub(r"^MemAvailable:.*", line, real, flags=re.M)
    # One write of the same length, so the dispatcher never reads half a file.
    with figures.open("r+" if figures.exists() else "w") as out:
        out.write(text)


free_memory(8)
sp.run(["mount", "--bind", str(figures), "/proc/meminfo"], check=True)
try:
    ran = submit(1, "sleep", "60")
    expect(ran, "running")
    large = submit(pool, "sh", "-c", f"true # {time.time()}", mem=f"{total}G")
    other = submit(pool, "sh", "-c", f"true # {time.time()}", mem=f"{total}G")
    for i in (large, other):
        age(i, 600)
    small = submit(1, "true")
    time.sleep(1)
    assert job(small)["state"] == "queued", job(small)
    line = f"Next: job {large} needs {total}G, but only "
    assert line in cli("status"), cli("status")
    with (root / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for i in (large, other):
            waited = job(i)
            waited["oversized"] -= 61
            (root / f"{i}.json").write_text(json.dumps(waited))
    cli("wait", small)
    ok("others pass jobs that have been too large for a minute, counted for all at once")

    free_memory(total + 8)
    time.sleep(1)
    free_memory(8)
    small = submit(1, "true")
    time.sleep(1)
    assert job(small)["state"] == "queued", job(small)
    free_memory(total + 8)
    cli("cancel", ran)
    cli("wait", large)
    cli("wait", other)
    cli("wait", small)
    ok("a short dip in free memory doesn't let others pass, and the large job starts first")
finally:
    sp.run(["umount", "/proc/meminfo"], check=True)
    shutil.rmtree(figures.parent)

# The child needs a second to shut down, so the restart comes before the job is finished.
slow = "(trap 'sleep 1; exit 0' TERM; while :; do sleep 0.1; done) & sleep 1; exit 0"
i = submit(1, "sh", "-c", slow)
show = ["systemctl", "show", f"boxjob-{i}", "--property=ActiveState", "--value"]
for _ in range(300):
    if sp.check_output(show, text=True).strip() == "deactivating":
        break
    time.sleep(0.02)
else:
    raise AssertionError("never saw the job being cleaned up")
sp.run(["systemctl", "restart", "boxjobs"], check=True)
cli("wait", i)
ok("a job keeps its result when the dispatcher restarts while finishing it")
r = sp.run(
    ["boxjobs", "run", "--mem", "300M", "--", "sh", "-c", "echo ID; echo bad >&2; exit 9"],
    capture_output=True,
    text=True,
    timeout=25,
    check=False,
)
assert (r.returncode, r.stdout) == (9, "ID\nbad\n"), r
assert "failed in" in r.stderr and "of 0.293G" in r.stderr, r.stderr
ok("run shows the output, returns the exit code and says what the job used")

hold = submit(pool, "sleep", "60")
expect(hold, "running")
behind = submit(pool, "true")
age(behind, 600)
pipes = {"stdout": sp.PIPE, "stderr": sp.PIPE, "text": True}
waiting = sp.Popen(["boxjobs", "run", "--mem", "300M", "--", "echo", "never"], **pipes)
line = waiting.stderr.readline()
assert f"is behind job {behind} (true), which needs {pool} CPU and 0 are free" in line, line
assert f"Next: job {behind} needs {pool} CPU" in cli("status")
waiting.terminate()
assert waiting.wait(10) == 143 and "never" not in waiting.stdout.read()
last = int(behind) + 1
cli("wait", str(last), code=130)

# Hold the queue, so both signals arrive while the first one waits to cancel.
twice = sp.Popen(["boxjobs", "run", "--mem", "300M", "--", "echo", "never"], **pipes)
twice.stderr.readline()
with (root / "lock").open("a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    twice.terminate()
    time.sleep(0.5)
    twice.terminate()
    time.sleep(0.5)
assert twice.wait(10) == 143
cli("wait", str(last + 1), code=130)
ok("run says why it waits, and interrupting it, even twice, cancels the job")

read_end, write_end = os.pipe()
os.set_blocking(write_end, False)
while True:
    try:
        os.write(write_end, b"x" * 65536)
    except BlockingIOError:
        break
os.set_blocking(write_end, True)
stuck = sp.Popen(
    ["boxjobs", "run", "--mem", "300M", "--", "true"], stdout=sp.DEVNULL, stderr=write_end
)
time.sleep(2)
cli("list")
stuck.kill()
stuck.wait()
os.close(read_end)
os.close(write_end)
cli("cancel", str(last + 2))
ok("a reader that stops reading doesn't freeze the queue")
cli("cancel", behind)
cli("cancel", hold)
cli("wait", hold, code=130)

busy = "x = bytearray(200 << 20)\nimport time\nt = time.time()\nwhile time.time() - t < 2: pass"
one, two = (submit(1, "python3", "-c", busy, mem="400M") for _ in range(2))
cli("wait", one)
cli("wait", two)
j = job(one)
assert 200 << 20 <= j["peak"] <= 400 << 20 and 1.5 < j["cpu_seconds"] < 4, j
assert 2 <= j["ended"] - j["started"] < 10 and set(j["busy"]) == {"memory", "io"}, j
assert all(0 <= v <= 101 for v in j["busy"].values()) and "stalled" not in j, j
assert j["key"] == job(two)["key"] != job(e)["key"] and "argv" not in j, j
ok("finished jobs keep what they used, under a key for the command")

work = "x = bytearray(700 << 20)\nimport time\ntime.sleep(2)  # " + str(time.time())
hold = submit(pool, "sleep", "60")
new = sp.Popen(["boxjobs", "run", "--", "python3", "-c", work], **pipes)
new.stderr.readline()
new.terminate()
new.wait(10)
unseen = job(int(hold) + 1)
assert unseen["mem"] == 6 << 30 and "expect" not in unseen, unseen
cli("cancel", hold)
cli("wait", hold, code=130)

i = submit(1, "python3", "-c", work, mem="1G")
expect(i, "running")
time.sleep(1.5)
sp.run(["systemctl", "restart", "boxjobs"], check=True)
cli("wait", i)
assert 700 << 20 <= job(i)["needed"] < 800 << 20, job(i)
ok("what a job needed is still known after the dispatcher restarts")

cli("run", "--", "python3", "-c", work)
known = job(int(i) + 1)
assert (known["expect"], known["mem"]) == (1 << 30, 3 << 30), known
ok("run learns a size from the first run, with room to grow before it is killed")

idle = "import time\ntime.sleep(6)  # " + str(time.time())
cli("run", "--", "python3", "-c", idle)
first = max(int(f.stem) for f in root.glob("*.json"))
assert job(first)["cpu"] == 4, job(first)
cli("run", "--", "python3", "-c", idle)
assert job(first + 1)["cpu"] == 2, job(first + 1)
r = sp.run(["boxjobs", "run", "--cpu", "3", "--", "python3", "-c", idle], **pipes)
assert job(first + 2)["cpu"] == 3 and "--cpu 2 would have been enough" in r.stderr, r
spin = "import os, time\nfor _ in range(3): os.fork()\nt = time.time()\n"
spin += "while time.time() - t < 6: pass  # " + str(time.time())
for cores in (2, 3, 4, 4):
    given = ["--cpu", "2"] if cores == 2 else []
    r = sp.run(["boxjobs", "run", *given, "--", "python3", "-c", spin], **pipes)
    known = job(max(int(f.stem) for f in root.glob("*.json")))
    assert known["cpu"] == cores and "enough" not in r.stderr, (known, r)
ok("run learns how many cores a command needs, and grows again when it fills them")

# Each has a 3G limit, so without the learned size the second would not fit beside the first.
both = [submit(1, "python3", "-c", work, mem="3G") for _ in range(2)]
expect(both[0], "running")
expect(both[1], "running")
assert job(both[0])["state"] == "running", job(both[0])
assert "CPU 1G, limit 3G" in cli("status"), cli("status")
for i in both:
    cli("wait", i)
ok("jobs count for what they are expected to need")

grow = "import sys\nprint(open('/proc/self/oom_score_adj').read())"
i = submit(1, "python3", "-c", grow)
cli("wait", i)
assert cli("logs", i) == "500"
ok("a job is stopped before the rest of the server when memory runs out")

cache = "dd if=/dev/zero of=/var/tmp/v bs=1M count=600 2>&1; sleep 1; rm /var/tmp/v"
i = submit(1, "sh", "-c", cache, mem="1G")
cli("wait", i)
assert job(i)["peak"] > 500 << 20 and job(i)["needed"] < 200 << 20, job(i)
ok("cached files don't count as needed")

greedy = "x = b'1' * (600 << 20)  # " + str(time.time())
i = submit(1, "python3", "-c", greedy, mem="200M")
cli("wait", i, code=137)
cli("run", "--", "python3", "-c", greedy)
assert job(int(i) + 1)["mem"] > 2 << 30, job(int(i) + 1)
ok("a command killed for memory gets more the next time")


def free():
    return float(re.search(r"free \d+ CPU ([\d.]+)G", cli("status"))[1])


before = free()
i = submit(1, "sh", "-c", "head -c 600M /dev/zero > /dev/shm/verify-left", mem="1G")
cli("wait", i)
time.sleep(1)
after = free()
Path("/dev/shm/verify-left").unlink()
assert 0.4 < before - after < 0.8, (before, after)
ok("files that ended jobs left in memory don't count as free")

# Stand-in figures, since real ones would mean overloading the server.
figures = Path(tempfile.mkdtemp())


def pressure(memory, io):
    for name, value in (("memory", memory), ("io", io)):
        line = f"avg10=0.00 avg60={value:.2f} avg300=0.00 total=0\n"
        (figures / name).write_text(f"some {line}full {line}")


pressure(0, 9)
sp.run(["mount", "--bind", str(figures), "/proc/pressure"], check=True)
try:
    ran = submit(1, "sleep", "60")
    expect(ran, "running")
    second = submit(1, "sleep", "60")
    expect(second, "running")
    for memory, io, stuck in ((0, 12, "disk 12%"), (3, 0, "memory 3%")):
        pressure(memory, io)
        held = submit(1, "true")
        time.sleep(1.5)
        assert job(held)["state"] == "queued", job(held)
        line = f"Next: job {held} is held for up to 10 min while the server is stuck on {stuck}"
        assert line in cli("status"), cli("status")
        pressure(0, 0)
        cli("wait", held)
    ok("new jobs wait while memory or disk is stuck, and start when it eases")

    pressure(0, 50)
    held, after = submit(1, "sleep", "60"), submit(1, "true")
    time.sleep(1)
    with (root / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        waited = job(held)
        waited["held"] -= 600
        (root / f"{held}.json").write_text(json.dumps(waited))
    expect(held, "running")
    time.sleep(1)
    assert job(after)["state"] == "queued", job(after)
    ok("in a long stall one job goes every 10 minutes")

    for i in (ran, second, held):
        cli("cancel", i)
    # The last one to end leaves nothing running, so the waiting job goes at once.
    cli("wait", after)
    ok("a stall never holds the only job")

    # A job marked as a machine is enough here, and much faster than starting one.
    machine = submit(1, "sleep", "60")
    expect(machine, "running")

    def change(**values):
        with (root / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            (root / f"{machine}.json").write_text(json.dumps(job(machine) | values))

    change(machine="stand-in")
    after = submit(1, "true")
    time.sleep(1)
    assert job(after)["state"] == "queued", job(after)
    change(started=time.time() - 61)
    cli("wait", after)
    cli("cancel", machine)
    cli("wait", machine, code=130)
    ok("in a stall machines start a minute apart, and don't hold up jobs for longer")
finally:
    sp.run(["umount", "/proc/pressure"], check=True)
    shutil.rmtree(figures)

web = ["submit", "--mem", "256M", "--kind", "browser", "--"]
browsers = [cli(*web, "sleep", "60") for _ in range(4)]
for i in browsers[:3]:
    expect(i, "running")
cli("wait", submit(1, "true"))
assert job(browsers[3])["state"] == "queued", job(browsers[3])
assert f"Next: job {browsers[3]} waits until fewer than 3 browser jobs" in cli("status")
cli("cancel", browsers[0])
expect(browsers[3], "running")
for i in browsers[1:]:
    cli("cancel", i)
    cli("wait", i, code=130)
ok("three browser jobs run at once, and other jobs pass the ones that wait")


def processor_time():
    """Seconds of CPU the dispatcher itself has used."""
    pid = sp.check_output(["systemctl", "show", "boxjobs", "-P", "MainPID"], text=True).strip()
    fields = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
    return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")


ran = submit(1, "sleep", "60")
expect(ran, "running")
finished = json.dumps({**job(browsers[0]), "why": "x" * 200})
extra = [root / f"{int(ran) + n}.json" for n in range(1, 2001)]
try:
    with (root / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for path in extra:
            path.write_text(json.dumps(json.loads(finished) | {"id": int(path.stem)}))
    time.sleep(2)
    before = processor_time()
    time.sleep(5)
    share = (processor_time() - before) / 5
finally:
    for path in extra:
        path.unlink(missing_ok=True)
assert share < 0.1, share
ok(f"with 2,000 finished jobs saved, the dispatcher uses {share:.0%} of a core")

time.sleep(1)
again = submit(1, "true")
assert int(again) == int(ran) + 1, (ran, again)
cli("wait", again)
cli("cancel", ran)
cli("wait", ran, code=130)
while (root / "active").exists():
    time.sleep(0.1)
time.sleep(0.5)
(root / f"{again}.json").unlink()
assert submit(1, "true") == again
cli("wait", again)
ok("a job starts even if a deleted one had its number")

left = sp.check_output(["systemctl", "list-units", "--all", "--plain", "--no-legend", "boxjob-*"])
assert not left.strip(), left
ok("no job units left behind")
print(cli("status"))
