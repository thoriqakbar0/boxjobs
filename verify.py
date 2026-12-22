"""Exercise the installed boxjobs with short jobs. Needs an idle queue."""

import json
import os
import subprocess as sp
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

left = sp.check_output(["systemctl", "list-units", "--all", "--plain", "--no-legend", "boxjob-*"])
assert not left.strip(), left
ok("no job units left behind")
print(cli("status"))
