# boxjobs

Ask a 40-core server how many cores it has, and it tells every coding agent on it the same thing: 40. So each agent starts its build as if it were alone.

`boxjobs` gives each command its own share instead:

```console
$ nproc
40
$ boxjobs run --cpu 4 -- nproc
4
```

No other job gets those four cores until this one ends. If the server is full, a job waits its turn and says what it is waiting for. The same pool of CPU and memory also covers small Linux machines, for work that needs its own Docker or database. Port numbers come from here too, so two projects never get the same one.

It only shares out what goes through it. An agent that runs `pnpm test` directly still takes what it likes, so [tell your agents to use it](#tell-your-agents).

This is the Linux counterpart of [macjobs](https://github.com/thoriqakbar0/macjobs). systemd runs the jobs and enforces their limits, and [Incus](https://linuxcontainers.org/incus/) runs the machines.

## Install

You need Ubuntu 26.04 with systemd, root, more than 4 CPU cores and more than 12 GiB of memory. boxjobs leaves 4 cores and 12 GiB to the system and shares out the rest.

> [!WARNING]
> Jobs run as root with full access to the server. This shares resources between agents you trust. It is not a security boundary.

```sh
git clone https://github.com/thoriqakbar0/boxjobs
cd boxjobs
./install.sh
```

The script installs Incus, creates a private network (`10.77.0.0/24`) and a 50 GiB storage pool, adds matching `ufw` rules and builds a `base` image with Node, pnpm, Docker and build tools. The image takes several minutes the first time. Run the script again to update. Running work carries on.

## What you can do

| To | Run |
| --- | --- |
| Run a command and wait for it | `boxjobs run -- pnpm test` |
| Queue a command and come back later | `boxjobs submit --cpu 8 --mem 8G -- pnpm test` |
| Get your own Linux machine | `boxjobs up my-app --mount "$PWD"` |
| Get a port for this project | `PORT=$(boxjobs port)` |
| See who holds what, and who is next | `boxjobs status` |
| See what fills the disk | `boxjobs disk` |

`boxjobs COMMAND --help` lists the options.

### Tell your agents

Put something like this in the instructions your agents read, such as `AGENTS.md`:

```md
Several agents share this server. Run heavy builds and tests with
`boxjobs run --why "what it is" -- COMMAND`. Never hard-code a port, use
`PORT=$(boxjobs port)`. If you need your own system, use `boxjobs up NAME`, and
`boxjobs down NAME` when you pause. If the server is full, wait your turn.
```

## Jobs

```sh
boxjobs run -- pnpm test
```

`run` shows the output as it appears and returns the command's exit code. At the end it says what the job used. Interrupting it cancels the job. Its own messages go to stderr.

**You don't have to give a size.** boxjobs learns it. `run` sets aside what the same command needed in its last five good runs in that project, in any worktree, plus 30%. It kills the job only at twice that or more. A command it hasn't seen finish gets 6G. If that is too little, the job is killed once and the next run gets more. Every `run` gets 4 CPU.

To choose yourself, use `--cpu`, `--mem` (the limit it is killed at) and `--why` (shown to other agents).

To queue a command and come back later:

```sh
id=$(boxjobs submit --cpu 8 --mem 8G --why "unit tests" -- pnpm test)
boxjobs logs "$id"
boxjobs wait "$id"
boxjobs cancel "$id"
```

`submit` doesn't learn the limit. Without options it gives 1 CPU and 1G.

Jobs run in the folder you submit from, with your `PATH` and a minimal environment. Pass other variables with `env NAME=value`, and use `sh -c` for pipelines.

**Keep secrets out of arguments and output.** Arguments are stored until the job ends, and output stays in `~/.local/state/boxjobs`.

### When a job stops early

A job that goes over its memory limit is killed. A job that hangs is stopped after 2 hours, so it can't hold its share for ever. Give longer work more time, such as `--hours 5`. The job's log says what happened, and so does the exit code from `run` and `wait`:

| Code | Meaning |
| --- | --- |
| 124 | reached its time limit |
| 125 | lost, probably in a reboot |
| 126 | couldn't start |
| 127 | no such command |
| 130 | cancelled |
| 137 | went over its memory limit |
| 128 + n | ended by signal n |

Any other code comes from the command itself.

## Who goes next

Jobs start in order, with one exception. While a large job waits for room, later ones that fit may start before it. Once it has waited 10 minutes, nothing behind it passes any more, so small jobs can't keep it waiting for ever.

- **Machines never pass a waiting job,** because they can stay for hours.
- **Browser suites:** mark them with `--kind browser`. At most three run at once, and other jobs pass the ones that wait.
- **Too large to ever fit:** a job that needs more memory than would be free with nothing running is passed, once that has been so for a minute.

New jobs also wait while the server is overloaded, which means everything was stuck on memory for 2% of the last minute, or on disk for 10%. The first in line goes after 10 minutes anyway. If no job is running, it goes at once, or a minute after the last machine started. Running jobs are left alone. A job or machine that is only stuck at its own memory limit doesn't count.

`boxjobs status` says which job is next and what it waits for.

### Put some projects first

List them in `/etc/boxjobs.json`, the most important first. [boxjobs.example.json](boxjobs.example.json) shows the form. A job belongs to the first project that has its folder, its machine name or its [T3 Code](https://github.com/pingdotgg/t3code) thread. `*` in a thread stands for any text, which helps with delegated threads. No option or `--why` can raise a job.

- Waiting work of a higher project starts first. Running work is never stopped for it.
- Everything not listed comes last. Once such work has waited 30 minutes, only the first project still goes before it, and later work can't take its room. The same goes for listed projects after the first. `turn_after_minutes` changes the number.
- Within a project, the 10-minute rule applies.
- When memory runs out, the first project's work is stopped after the others'. Its machines also get a larger share of a busy CPU. Machines take this over at their next start.

Changes apply at once, also to jobs already waiting. If the file is missing or wrong, jobs start in plain order and `boxjobs status` warns about it.

## Machines

A machine has its own files, processes and address, so any port works inside it.

```sh
boxjobs up my-app --cpu 4 --mem 8G --hours 8 --mount "$PWD" --why "API work"
incus exec my-app --cwd "$PWD" -- pnpm dev
boxjobs expose my-app 3000   # prints the port on this server, on 127.0.0.1 only
boxjobs renew my-app         # restart the lease from now
boxjobs down my-app          # stop, keep the files for 3 days
boxjobs rm my-app            # delete
```

A machine holds its CPU and memory until its lease ends, even when it is idle. Then it stops. Run `down` when you pause. Machines don't restart after a reboot, so run `up` again.

They are containers that share the server's kernel, not full virtual machines.

> [!IMPORTANT]
> A machine that has been stopped for 3 days is deleted with its files. Folders shared with `--mount` are safe, but a database inside the machine is lost. `boxjobs up my-app --keep` prevents that.

Starting a machine again restarts the 3 days. `up`, `down`, `status` and `disk` say what will happen to each machine and when.

A new machine can use up to 20G of disk, which includes the 1.5G base image. Past that, writes fail with "Disk quota exceeded". `boxjobs up my-app --disk 30G` changes the limit, even while the machine runs.

## Ports

```sh
PORT=$(boxjobs port)      # for this project folder
boxjobs port api          # a second server in the same project
boxjobs ports             # all of them
```

A folder keeps its numbers until it is deleted. They come from 20000 to 29999.

## Whose work is it

`boxjobs status` lists who holds what, until when and why. The owner is the `T3CODE_THREAD_ID` that T3 Code gives each agent. Stopping another owner's work needs `--force`. Without that variable work has no owner, and anyone can stop it.

## When memory runs short

A job counts for what its command is expected to need, or for what it really needs once that is more. A command boxjobs hasn't seen finish counts for its whole limit, and machines always do. Another 2 GiB stays free in case running jobs grow. Jobs also wait when the server itself is short of memory, even if the pool has room.

If memory still runs out, jobs are stopped first, then what runs in machines, and only then agents and T3. On a busy CPU, a machine gets half of T3's share, and so do all jobs together.

## If something is wrong

`boxjobs status` shows warnings, and `journalctl -u boxjobs` has the service log.

If boxjobs can't do its work, for example because the disk is full, it keeps trying and carries on by itself afterwards. A damaged job file is left out with a warning, and the other jobs carry on.

## Python or Rust

**Stay on Python for now.** It is the default. There is also a Rust version that uses the same saved files, but it is behind: it has no project order, no `--hours` for jobs and no 10-minute rule. A full disk or a damaged job file can still stop its queue for good, and its machines are not stopped before T3. [CONTRIBUTING.md](CONTRIBUTING.md#the-rust-version) says how to build it.

## Contributing

Bug reports and pull requests are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) explains how to report a bug and how to test a change without touching a queue in use.

boxjobs runs as root, so please report security problems in private through [GitHub](https://github.com/thoriqakbar0/boxjobs/security/advisories/new).

## License

[MIT](LICENSE)
