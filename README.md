# boxjobs

Share one Linux server between coding agents. `boxjobs` queues heavy commands, starts small Linux machines and hands out port numbers, all from one pool of CPU and memory.

It is the Linux counterpart of [macjobs](https://github.com/thoriqakbar0/macjobs). systemd runs the jobs and enforces their limits. [Incus](https://linuxcontainers.org/incus/) runs the machines.

## Install

You need Ubuntu 26.04 with systemd, root, more than 4 CPU cores and more than 12 GiB of memory. From a checkout on the server:

```sh
./install.sh
```

This installs Incus, creates a private network (`10.77.0.0/24`) and a 50 GiB storage pool, adds matching `ufw` rules and builds the `base` image with Node, pnpm, Docker and build tools. The image takes several minutes the first time. Run the script again to update.

Jobs run as root with full access to the server. This shares resources between trusted agents. It is not a security boundary.

### Python or Rust

boxjobs comes as a Python program and as a Rust program. Both use the same saved files. Python runs unless you choose otherwise.

**The Rust version is behind, so stay on Python for now.** It has no project order, no `--hours` for jobs and no 10-minute rule. A full disk or a damaged job file can still stop its queue for good, and its machines are not stopped before T3. `boxjobs-use rust` warns about this. `verify_switch.py` fails until both do the same again.

To add the Rust version, install Rust 1.89 or newer and [cargo-gc](https://github.com/leostera/cargo-gc), then:

```sh
cargo gc build --release
./install.sh
boxjobs-use rust           # switch, with work still running
boxjobs-use python         # switch back
boxjobs-use                # say which one runs
```

Queued and running jobs, machines and ports carry over. While Rust is in use, build it again before each `./install.sh`. If you change what boxjobs does, change both versions. After changing a command or option, run `python3 src/cli-cases.py` to update the Rust version's help and tests.

## Jobs

```sh
boxjobs run -- pnpm test
```

`run` waits for its turn, shows the output as it appears and returns the command's exit code. If it has to wait, it says why. At the end it says what the job used, so you can check the guess. Interrupting it cancels the job. These messages go to stderr.

You don't have to give a size. `run` sets aside what the same command needed in its last five good runs in that project, in any worktree, plus 30%, and kills it only at twice that or more. A command it hasn't seen finish gets 6G. If that is too little, the job is killed once and the next run gets more. Every job gets 4 CPU. Set your own with `--cpu`, `--mem` (the limit it is killed at) and `--why` (shown to other agents).

To queue a command and come back later:

```sh
id=$(boxjobs submit --cpu 8 --mem 8G --why "unit tests" -- pnpm test)
boxjobs logs "$id"
boxjobs wait "$id"
boxjobs cancel "$id"
```

Each job gets its own cores, so `nproc` reports the number it asked for. A job that goes over its memory limit is killed with exit code 137, and its log says why.

Jobs start in order. While the first one waits for room, later jobs that fit may start before it, until it has waited 10 minutes. After that nothing passes it, so a large job is never starved by small ones. Machines never pass a waiting job. A job that needs more memory than would be free with nothing running is always passed, once that has been so for a minute.

Projects can have an order, see [Which project goes first](#which-project-goes-first).

A job is stopped after 2 hours, with exit code 124 and a line in its log. Give a longer one `--hours 5`.

New jobs also wait while the server is overloaded, which means every task was stuck on memory for 2% of the last minute, or on disk for 10%. If no job is running, the first in line still starts, but at least a minute after the last machine did. Otherwise it goes after 10 minutes anyway. Running jobs are left alone. A job or machine that is only stuck at its own memory limit doesn't count, and `boxjobs status` names it.

Mark browser suites with `--kind browser`. At most three of them run at once, and other jobs pass the ones that wait.

Jobs run in the folder you submit from, with your `PATH` and a minimal environment. Pass other variables with `env NAME=value`, and use `sh -c` for pipelines. Arguments are stored until the job ends, and output stays in `~/.local/state/boxjobs`, so keep secrets out of both.

For each finished job, boxjobs also keeps its peak memory (with and without cached files), its CPU time, how long memory and disk stalled the server while it ran, and a hash that identifies the command and project.

`wait` returns the command's exit code, 128 plus the signal number, 130 if cancelled, 127 for a missing command, 126 if it couldn't start, 124 if it reached its time limit or 125 if a reboot interrupted it.

## Machines

```sh
boxjobs up my-app --cpu 4 --mem 8G --hours 8 --mount "$PWD" --why "API work"
incus exec my-app --cwd "$PWD" -- pnpm dev
boxjobs expose my-app 3000   # prints the port on this server
boxjobs renew my-app         # restart the lease from now
boxjobs down my-app          # stop, keep the files for 3 days
boxjobs rm my-app            # delete
```

Each machine has its own files, processes and address, so any port works inside it. A lease starts when the machine does. The machine holds its CPU and memory until the lease ends. Then it stops. Machines are containers that share the server's kernel, not full virtual machines. They don't restart after a reboot. Run `boxjobs up` again.

`expose` listens on `127.0.0.1` only.

### Disk

```sh
boxjobs disk                      # free space, and each machine's size and owner
boxjobs up my-app --disk 30G      # a different limit from the default 20G
boxjobs up my-app --keep          # never delete it for being stopped
```

A new machine can use up to 20G, which includes the 1.5G base image. Past its limit, writes fail with "Disk quota exceeded". Run `up` with `--disk` again to change the limit, even while the machine runs.

A machine that has been stopped for 3 days is deleted with its files, unless it was started with `--keep`. Starting it again restarts the 3 days. Folders shared with `--mount` are never deleted. `up`, `down`, `status` and `disk` say what will happen to each machine and when.

`boxjobs-sweep.timer` checks for old machines every minute. It also repairs btrfs disk accounting, because deleting a machine can switch the limits off.

## Ports

```sh
PORT=$(boxjobs port)      # for this project folder
boxjobs port api          # a second server in the same project
boxjobs ports
```

A folder keeps its numbers until it is deleted. Ports come from 20000 to 29999.

## Sharing

`boxjobs status` lists who holds what, until when and why. The owner is the `T3CODE_THREAD_ID` of the agent that asked. Stopping another owner's work needs `--force`.

The pool leaves 4 cores and 12 GiB for the system. Jobs wait when live free memory is short, even if the pool has room.

A job counts for what its command is expected to need, or for what it really needs once that is more. A command boxjobs hasn't seen finish counts for its whole limit. Machines always count in full. 2 GiB stays free in case running jobs grow, and if the server still runs out, jobs are stopped first, then what runs in machines, and only then agents and T3. Machines also get half of T3's share of a busy CPU, like all jobs together.

If boxjobs can't do its work, for example because the disk is full, it keeps trying and carries on by itself afterwards. `boxjobs status` and `journalctl -u boxjobs` say what is wrong. A damaged job file is left out with a warning, and the other jobs carry on.

## Which project goes first

`/etc/boxjobs.json` lists projects, the most important first. Everything else comes last. [boxjobs.example.json](boxjobs.example.json) shows the form. A job belongs to the first project that has its machine name, its folder or its T3 thread. `*` in a thread stands for any text, which helps with delegated threads. Jobs can't choose or raise their level, and `--why` doesn't count.

- Queued work of a higher project starts first. Running work is never stopped for it.
- Within a project the 10-minute rule above applies.
- Work outside the first project that has waited 30 minutes goes before everything but the first project, and later work can't take its room. `turn_after_minutes` changes that.
- When memory runs out, jobs and machines of the first project are stopped after the others, but before T3. Its machines get as much of a busy CPU as T3. Machines take this over at their next start.

Changes apply at once, also to jobs already waiting, and the service log shows them. If the file is missing or wrong, jobs start in plain order and `boxjobs status` warns about it. `boxjobs status` shows each job's level and why the next one is next.

## Verify

`cargo gc test` checks how the Rust version reads the command line and saved files. The rest need the server, with an idle queue:

```sh
python3 verify.py
python3 verify_trouble.py    # only in a separate machine, see below
python3 verify_order.py
python3 verify_machines.py
python3 verify_disk.py
python3 verify_switch.py
```

The first covers the queue and takes about a minute and a half. The second fills a small disk, damages saved files and lets a job hang. It hides the saved jobs for a few seconds, so never run it on a server in use. The third replaces `/etc/boxjobs.json` while it runs. The fourth creates and deletes machines named `vtest-a` and `vtest-b`. The fifth does the same with `dtest-*` machines, to check disk limits and the 3-day cleanup. The last one needs both versions installed. It switches between them while a job runs, another waits and a machine named `vtest-switch` is up.

All but the last test the version in use, so run them once with each.

To run them without touching the live queue, use a separate machine on a server that already has boxjobs:

```sh
./testbed.sh up            # a machine with its own Incus, from the live pool: 4 CPU, 8G, 6 hours
./testbed.sh install .     # copy this checkout into it and run its install.sh
./testbed.sh verify        # all of them, or name them: verify verify_disk
./testbed.sh rm            # delete the machine and its storage
```

This machine is privileged, so only run code in it that you would run as root on the server.

## Contributing

Bug reports and pull requests are welcome. For a bug, give a small example, your Ubuntu version and the output of `boxjobs status`, without private data. For a change, run the verify scripts in the test machine and say what passed.

boxjobs runs as root, so please report security problems in private through [GitHub](https://github.com/thoriqakbar0/boxjobs/security/advisories/new).

## License

[MIT](LICENSE)
