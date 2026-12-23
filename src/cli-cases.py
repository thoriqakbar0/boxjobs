#!/usr/bin/python3
"""Records what the Python version's command line does, for the Rust version's help and tests.

Run it after changing a command or option in boxjobs.py: python3 src/cli-cases.py
"""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path

os.environ.update(COLUMNS="80", NO_COLOR="1")
here = Path(__file__).parent
spec = importlib.util.spec_from_file_location("boxjobs", here.parent / "boxjobs.py")
boxjobs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(boxjobs)

parser = boxjobs.parser()
parser.prog = "boxjobs"
commands = parser._subparsers._group_actions[0].choices
for name, command in commands.items():
    command.prog = f"boxjobs {name}"

pages = [("boxjobs", parser), *commands.items()]
(here / "help.txt").write_text("".join(f"===== {n}\n{p.format_help()}" for n, p in pages))


def outcome(args):
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            found = vars(parser.parse_args(args))
            # `enqueue` drops this one. The Rust version does it while reading the command line.
            if found.get("argv", [])[:1] == ["--"]:
                del found["argv"][0]
            return {"ok": found}
    except SystemExit as e:
        return {"code": e.code, "out": out.getvalue(), "err": err.getvalue()}


cases = here / "cli-cases.jsonl"
rows = [json.loads(line)["args"] for line in cases.read_text().splitlines()]
rows += [args for args in json.loads(os.environ.get("NEW_CASES", "[]")) if args not in rows]
cases.write_text("".join(json.dumps({"args": a, **outcome(a)}) + "\n" for a in rows))
