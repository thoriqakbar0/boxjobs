"""Switch between the Python and Rust versions while work runs. Needs an idle queue and both."""

import json
import subprocess as sp
import tempfile
import time
from pathlib import Path

root = Path("/root/.local/state/boxjobs")
folder = tempfile.mkdtemp(prefix="boxjobs-switch-")
# systemd takes only UTF-8 arguments, so other bytes appear only in --why.
odd = b"caf\xc3\xa9 \"'\\\n\t\x01\x7f \xf0\x9f\x98\x80"


def cli(*args, code=0, program="boxjobs"):
    r = sp.run([program, *args], cwd=folder, capture_output=True, timeout=90, check=False)
    assert r.returncode == code, (args, r)
    # Rust shows a byte that is not UTF-8 as a question mark, and Python prints it as it is.
    return r.stdout.decode(errors="replace").strip()


def use(version):
    cli(version, program="boxjobs-use")
    assert cli(program="boxjobs-use") == version


def job(i):
    return json.loads((root / f"{i}.json").read_text())


def expect(i, state):
    for _ in range(100):
        if job(i)["state"] == state:
            return
        time.sleep(0.1)
    raise AssertionError((i, job(i), state))


def shown():
    """What each command prints, without the free memory, which moves all the time."""
    texts = [cli(name) for name in ("list", "ports", "status", "disk")]
    texts[2] = "\n".join(line for line in texts[2].splitlines() if "| free " not in line)
    texts[3] = "\n".join(line for line in texts[3].splitlines() if " free of " not in line)
    return texts


def ok(text):
    print("PASS", text, flush=True)


assert not (root / "active").exists(), "queue is busy"
first = cli(program="boxjobs-use")
pool = int(cli("status").split()[1])
versions = ["python", "rust"]

# Numbered far below the oldest job, so nothing else reuses the number.
bad = root / "0.json"
other = next(v for v in versions if v != first)
bad.write_text("{")
try:
    cli(other, code=1, program="boxjobs-use")
    assert cli(program="boxjobs-use") == first
finally:
    bad.unlink()
assert not sp.run(["systemctl", "is-active", "-q", "boxjobs"], check=False).returncode
ok("a version that can't read a saved job is refused, and nothing changes")

try:
    for old, new in (versions, versions[::-1]):
        use(old)
        # `true` ignores its arguments, so this is only about how they are saved and hashed.
        learned = cli("submit", "--", "true", odd)
        cli("wait", learned)
        port = cli("port", old)
        cli("up", "vtest-switch", "--cpu", "1", "--mem", "1G", "--hours", "1")
        size = ("--cpu", str(pool - 1), "--mem", "256M", "--why", odd + b"\xff")
        running = cli("submit", *size, "--", "sh", "-c", "sleep 12; echo survived; exit 7")
        queued = cli("submit", "--cpu", "2", "--mem", "256M", "--", "printf", "%s", odd)
        expect(running, "running")
        before, saved = shown(), [job(i) for i in (learned, running, queued)]
        use(new)
        after = shown()
        assert before == after, (before, after)
        time.sleep(1)
        # `needed` can grow while a job runs.
        now = [job(i) for i in (learned, running, queued)]
        assert [{**j, "needed": 0} for j in saved] == [{**j, "needed": 0} for j in now], now
        ok(f"{old} to {new}: every command shows the same, and saved jobs keep every field")

        cli("wait", running, code=7)
        assert cli("logs", running) == "survived"
        cli("wait", queued)
        text = sp.check_output(["boxjobs", "logs", queued])
        assert text == odd, text
        ok(f"{old} to {new}: the running job and the waiting job finish")

        again = cli("submit", "--", "true", odd)
        cli("wait", again)
        assert job(again)["key"] == job(learned)["key"] and "expect" in job(again), job(again)
        assert cli("port", old) == port
        ok(f"{old} to {new}: learned sizes and ports carry over")

        assert "vtest-switch now runs until" in cli("renew", "vtest-switch")
        cli("down", "vtest-switch")
        cli("rm", "vtest-switch")
        ok(f"{old} to {new}: the machine can be renewed, stopped and deleted")
finally:
    use(first)
    if "vtest-switch" in cli("status"):
        cli("rm", "vtest-switch")
    Path(folder).rmdir()
