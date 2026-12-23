# Contributing

Bug reports and pull requests are welcome. Report security problems in private through [GitHub](https://github.com/thoriqakbar0/boxjobs/security/advisories/new).

## Report a bug

Include a small example, your Ubuntu version, and the output of `boxjobs status`. Remove private data first.

## Test a change

Test in a separate machine, so that you never touch a queue in use. You need a server that already has boxjobs.

> [!WARNING]
> The test machine is privileged. Run only code in it that you would run as root on the server.

1. Create the machine. It takes 4 CPU and 8G from the live pool for 6 hours.

   ```sh
   ./testbed.sh up
   ```

2. Install your checkout in it.

   ```sh
   ./testbed.sh install .
   ```

3. Run every script, or name the ones that you want.

   ```sh
   ./testbed.sh verify
   ./testbed.sh verify verify_order verify_disk
   ```

4. Delete the machine and its storage.

   ```sh
   ./testbed.sh rm
   ```

Say in the pull request which scripts passed.

## Verify scripts

Each script needs an idle queue, so run them one at a time.

> [!CAUTION]
> Never run `verify_trouble.py` on a server in use. It hides the saved jobs for a few seconds.

| Script | What it checks | What it touches |
| --- | --- | --- |
| `verify.py` | the queue | jobs of its own |
| `verify_trouble.py` | a full disk, damaged files, and hung jobs | the saved jobs |
| `verify_order.py` | which project goes first | `/etc/boxjobs.json`, which it puts back |
| `verify_machines.py` | machines, ports, and owners | machines named `vtest-a` and `vtest-b` |
| `verify_disk.py` | disk limits and the 3-day cleanup | machines named `dtest-*` |
| `verify_switch.py` | a switch between Python and Rust while work runs | a machine named `vtest-switch` |

`verify_switch.py` needs both versions. It fails until the Rust version catches up. The other scripts test the version in use, so run them once with each version.

## The Rust version

Use the Python version for now. It is the default.

The Rust version uses the same saved files, but it is behind:

- It has no project order, no `--hours` for jobs, and no 10-minute rule.
- A full disk or a damaged job file can stop its queue until someone restarts it.
- When memory runs out, T3 Code can be stopped before its machines.

To build and try it, install Rust 1.89 or newer and [cargo-gc](https://github.com/leostera/cargo-gc). Then run:

```sh
cargo gc build --release
./install.sh
boxjobs-use rust
```

Jobs, machines, and ports carry over. To switch back, run `boxjobs-use python`. To see which version runs, run `boxjobs-use`.

While the Rust version is in use, build it again before each `./install.sh`.

If you change what boxjobs does, change both versions. If you change a command or option, also run `python3 src/cli-cases.py`. It updates the help and tests of the Rust version. `cargo gc test` checks how that version reads the command line and the saved files. It doesn't need a server.
