"""Exercise boxjobs machines and ports. Creates and deletes only vtest-* machines."""

import json
import os
import subprocess as sp
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def cli(*args, code=0, thread="thread-a", cwd=None):
    env = {**os.environ, "T3CODE_THREAD_ID": thread}
    r = sp.run(["boxjobs", *args], capture_output=True, text=True, timeout=90, env=env, cwd=cwd)
    assert r.returncode == code, (args, r)
    return (r.stdout + r.stderr).strip()


def inside(name, *cmd):
    r = sp.run(["incus", "exec", name, "--", *cmd], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, (cmd, r)
    return r.stdout.strip()


def state(name):
    out = sp.check_output(["incus", "list", f"^{name}$", "--format=json"])
    return (json.loads(out) or [{"status": "gone"}])[0]["status"]


def ok(text):
    print("PASS", text, flush=True)


A, B = "vtest-a", "vtest-b"
work = Path(tempfile.mkdtemp(prefix="vtest-"))
(work / "hello.txt").write_text("from host")
try:
    t = time.time()
    first = ("up", A, "--cpu", "2", "--mem", "2G", "--mount", str(work), "--why", "test")
    second = ("up", B, "--cpu", "3", "--mem", "1G")
    with ThreadPoolExecutor() as pool:
        both = [pool.submit(cli, *first), pool.submit(cli, *second, thread="thread-b")]
        for one in both:
            one.result()
    assert state(A) == state(B) == "Running"
    ok(f"two agents each got a machine in {time.time() - t:.0f}s")

    inside(A, "docker", "info")
    ok("Docker is up as soon as the machine is ready")

    assert inside(A, "nproc") == "2" and inside(B, "nproc") == "3"
    assert int(inside(A, "sh", "-c", "free -m | awk 'NR==2{print $2}'")) == 2048
    assert inside(A, "cat", str(work / "hello.txt")) == "from host"
    inside(A, "sh", "-c", f"echo back > {work}/reply.txt")
    assert (work / "reply.txt").read_text() == "back\n" and (work / "reply.txt").stat().st_uid == 0
    ok("each sees only its own CPU and memory, and the shared folder works both ways")

    for m in (A, B):
        inside(m, "sh", "-c", f"mkdir -p /s && echo {m} > /s/index.html")
        serve = ("python3", "-m", "http.server", "3000")
        inside(m, "systemd-run", "-q", "--working-directory=/s", *serve)
    pa, pb = cli("expose", A, "3000"), cli("expose", B, "3000", thread="thread-b")
    assert pa != pb and cli("expose", A, "3000") == pa
    for m, port in ((A, pa), (B, pb)):
        for _ in range(40):
            try:
                body = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3).read().decode()
                break
            except OSError:
                time.sleep(0.25)
        assert body == m + "\n", body
    ok("both use port 3000 at once and are reachable on different server ports")

    assert "thread-a" in cli("down", A, code=1, thread="thread-b")
    assert state(A) == "Running"
    assert "thread thread-a | test" in cli("status")
    ok("another agent can see who holds a machine but can't stop it by accident")

    big = cli("submit", "--cpu", "32", "--", "true")
    time.sleep(1)
    assert "| queued |" in next(x for x in cli("status").splitlines() if x.strip().startswith(big))
    cli("down", B, thread="thread-b")
    cli("wait", big)
    assert state(B) == "Stopped"
    ok("machines and jobs share one pool, and stopping one lets waiting work start")

    cli("up", B, "--cpu", "1", "--mem", "1G", thread="thread-b")
    assert inside(B, "cat", "/s/index.html") == B and inside(B, "nproc") == "1"
    ok("a stopped machine comes back with its files, at a new size")

    cli("renew", B, "--hours", "0.0003", thread="thread-b")
    for _ in range(120):
        if state(B) == "Stopped":
            break
        time.sleep(0.25)
    assert state(B) == "Stopped"
    ok("a machine stops by itself when its lease ends")

    units = ["systemctl", "list-units", "--plain", "--no-legend", "boxjob-*"]
    held = sp.check_output(units, text=True).split()[0]
    sp.run(["systemctl", "kill", "-s", "KILL", held], check=True)
    for _ in range(120):
        if state(A) == "Stopped":
            break
        time.sleep(0.25)
    assert state(A) == "Stopped"
    ok("a machine can't keep running after its reservation is lost")

    one, two = work / "one", work / "two"
    for d in (one / "sub", two):
        d.mkdir(parents=True)
    (one / ".git").mkdir()
    p1 = cli("port", cwd=one)
    got = {p1, cli("port", "api", cwd=one), cli("port", cwd=two)}
    assert len(got) == 3 and cli("port", cwd=one / "sub") == p1
    ok("each project and service gets its own port, and keeps it")
finally:
    for m, th in ((A, "thread-a"), (B, "thread-b")):
        if state(m) != "gone":
            cli("rm", m, thread=th)
    sp.run(["rm", "-r", "--", str(work)], check=True)
assert state(A) == state(B) == "gone"
assert "vtest" not in cli("ports")
ok("cleanup")
