# boxjobs

**Run ten coding agents on one server without them fighting over it.**

Every agent thinks it has the whole server, so they all build at once and the server chokes. boxjobs gives each job its own CPU cores and a memory limit, and lines up the rest. When memory runs out, jobs are the first to go, not your agents.

Put `boxjobs run --` in front of a command. That's it.

On a 40-core server, the difference looks like this:

```console
$ nproc
40
$ boxjobs run --cpu 4 -- nproc
4
```

No other job gets those four cores until this job ends. When the server is full, a job waits its turn and says what it is waiting for.

The same pool of CPU and memory also covers machines. A machine is a small Linux system for work that needs its own Docker or database. boxjobs also hands out port numbers, so two projects never get the same one.

boxjobs shares out only the work that goes through it. An agent that runs `pnpm test` directly still takes what it likes, so [tell your agents to use boxjobs](#tell-your-agents).

boxjobs is the Linux counterpart of [macjobs](https://github.com/thoriqakbar0/macjobs). systemd runs the jobs and enforces their limits. [Incus](https://linuxcontainers.org/incus/) runs the machines.

## Install

You need a server with:

- Ubuntu 26.04 and root access
- more than 4 CPU cores
- more than 12 GiB of memory

boxjobs leaves 4 cores and 12 GiB to the system and shares out the rest.

> [!WARNING]
> Jobs run as root with full access to the server. boxjobs shares resources between agents that you trust. It is not a security boundary.

Run these commands on the server:

```sh
git clone https://github.com/thoriqakbar0/boxjobs
cd boxjobs
./install.sh
```

The script makes these changes to the server:

- It installs Incus.
- It creates a private network (`10.77.0.0/24`) and a 50 GiB storage pool.
- It adds `ufw` rules for that network.
- It builds the `base` image with Node, pnpm, Docker, and build tools. The first build takes several minutes.

To update, pull the new version and run the script again. Jobs and machines keep running.

### Tell your agents

Add this text to the instructions that your agents read, such as `AGENTS.md`:

```md
Several agents share this server. Run heavy builds and tests with
`boxjobs run --why "what it is" -- COMMAND`. Never hard-code a port. Use
`PORT=$(boxjobs port)`. If you need your own system, run `boxjobs up NAME`.
Run `boxjobs down NAME` when you pause. If the server is full, wait your turn.
```

## Run a command

```sh
boxjobs run -- pnpm test
```

`run` shows the output as it appears and returns the exit code of the command. To cancel the job, interrupt `run`.

You don't have to give a memory limit. boxjobs learns one from earlier runs of the same command in that project.

To queue a command and come back later, use `submit`:

```sh
id=$(boxjobs submit --cpu 8 --mem 8G --why "unit tests" -- pnpm test)
boxjobs logs "$id"
boxjobs wait "$id"
```

A job runs in the folder that you submit it from, with your `PATH` and few other variables. To pass a variable, use `env`:

```sh
boxjobs run -- env CI=1 pnpm test
```

> [!CAUTION]
> Don't put secrets in arguments or output. boxjobs saves both on disk.

A job stops after 2 hours. If the work takes longer, set a limit such as `--hours 5`.

## Get your own machine

If you stop a machine, boxjobs deletes it and its files after 3 days. Folders that you share with `--mount` are safe. A database inside the machine is lost. To keep the machine, add `--keep` to `up`.

```sh
boxjobs up my-app --cpu 4 --mem 8G --hours 8 --mount "$PWD" --why "API work"
incus exec my-app --cwd "$PWD" -- pnpm dev
```

Any port works inside the machine. To reach one from the server, use `expose`. It prints the port on the server:

```sh
boxjobs expose my-app 3000
```

A machine holds its CPU and memory until its lease ends, even when it is idle. Stop it when you pause:

```sh
boxjobs down my-app      # stop, and keep the files for 3 days
boxjobs up my-app        # start again
boxjobs renew my-app     # restart the lease from now
boxjobs rm my-app        # delete
```

## Get a port

```sh
PORT=$(boxjobs port)      # for this project
boxjobs port api          # for a second server in the same project
```

The same project always gets the same number.

## See what is going on

```sh
boxjobs status      # who holds what, which job is next, and any warnings
boxjobs disk        # free disk space, and the size and owner of each machine
```

If a job doesn't start, `boxjobs status` says what it waits for. If boxjobs itself has a problem, `status` shows a warning. The service log has the details: `journalctl -u boxjobs`.

## Put some projects first

List your projects in `/etc/boxjobs.json`, the most important first:

```json
{
  "levels": [
    {"name": "Shop", "folders": ["/root/work/shop"]},
    {"name": "Blog", "folders": ["/root/work/blog"]}
  ]
}
```

The change applies at once, also to jobs that already wait. Running jobs are never stopped for a more important project. The [reference](docs/reference.md#project-order) explains each field and rule.

## Learn more

- [Reference](docs/reference.md): limits, exit codes, the order of the queue, and what happens when memory runs out
- [Contributing](CONTRIBUTING.md): how to report a bug, test a change, and build the Rust version
- [Changelog](CHANGELOG.md)

boxjobs runs as root, so please report security problems in private through [GitHub](https://github.com/thoriqakbar0/boxjobs/security/advisories/new).

[MIT license](LICENSE)
