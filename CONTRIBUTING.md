# Contributing

For a bug, give a small example, your Ubuntu version and the output of `boxjobs status`, without private data.

For a change, run the verify scripts in the test machine and say what passed. Please report security problems in private through [GitHub](https://github.com/thoriqakbar0/boxjobs/security/advisories/new).

## Test a change

Use a separate machine on a server that already has boxjobs, so the live queue is never touched:

```sh
./testbed.sh up            # a machine with its own Incus, from the live pool: 4 CPU, 8G, 6 hours
./testbed.sh install .     # copy this checkout into it and run its install.sh
./testbed.sh verify        # all of them, or name them: verify verify_disk
./testbed.sh rm            # delete the machine and its storage
```

This machine is privileged, so only run code in it that you would run as root on the server.

The scripts need an idle queue, so they run one after another:

| Script | Checks | Good to know |
| --- | --- | --- |
| `verify.py` | the queue | takes about a minute and a half |
| `verify_trouble.py` | full disk, damaged files, hung jobs | **never run it on a server in use:** it hides the saved jobs for a few seconds |
| `verify_order.py` | which project goes first | replaces `/etc/boxjobs.json` while it runs |
| `verify_machines.py` | machines, ports and owners | creates and deletes `vtest-a` and `vtest-b` |
| `verify_disk.py` | disk limits and the 3-day cleanup | creates and deletes `dtest-*` machines |
| `verify_switch.py` | switching between Python and Rust while work runs | needs both versions, and uses a machine named `vtest-switch` |

All but the last test the version in use, so run them once with each. `verify_switch.py` fails until the Rust version has caught up.

## The Rust version

Install Rust 1.89 or newer and [cargo-gc](https://github.com/leostera/cargo-gc), then:

```sh
cargo gc build --release
./install.sh
boxjobs-use rust           # switch, with work still running
boxjobs-use python         # switch back
boxjobs-use                # say which one runs
```

Queued and running jobs, machines and ports carry over. `boxjobs-use rust` warns about what the Rust version lacks. While it is in use, build it again before each `./install.sh`.

If you change what boxjobs does, change both versions. After changing a command or option, run `python3 src/cli-cases.py` to update the Rust version's help and tests. `cargo gc test` checks how it reads the command line and saved files, and needs no server.

## What boxjobs keeps

Everything is in `~/.local/state/boxjobs`. For each finished job that includes its peak memory (with and without cached files), its CPU time, how long memory and disk stalled the server while it ran, and a hash that identifies the command and project.

`boxjobs-sweep.timer` checks for old machines every minute. It also repairs btrfs disk accounting, because deleting a machine can switch the limits off.
