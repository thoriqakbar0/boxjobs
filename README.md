# boxjobs

**Run ten coding agents on one server without them fighting over it.**

Every agent thinks it has the whole server, so they all build at once and the server chokes. boxjobs gives each job its own CPU cores and a memory limit. When the server is full, the next job waits its turn. When memory runs out, the kernel prefers to stop jobs, not your agents.

Put `boxjobs run --` in front of a command. That's it.

boxjobs also starts [small Linux machines](#get-your-own-machine) for work that needs its own Docker or database, and hands out [port numbers](#get-a-port) that don't clash.

If your server already has boxjobs, [run your first job](#run-your-first-job). If not, [set up the server](#set-up-a-server) first.

## Run your first job

You need a shell as root on the server. `nproc` prints how many cores a command can see. This is what it prints on a 40-core server, first without boxjobs and then as a job with one core:

```console
$ nproc
40
$ boxjobs run --cpu 1 -- nproc
1
boxjobs: job 7 done in 0s, needed 0.0G of 6G and 0.0 of 1 CPU
```

The job sees only its own core. No other job gets that core until this job ends.

The last line comes from boxjobs. `done` means that the command succeeded, and `failed` means that it didn't. Your job number and memory limit can differ.

If the server is full, `run` says what the job waits for and starts it when there is room. If nothing starts, look for a `WARNING` in `boxjobs status`.

## Run a command

Go to your project and put `boxjobs run --` in front of the command:

```sh
boxjobs run -- pnpm test
```

> [!IMPORTANT]
> `run` asks for 4 cores unless you add `--cpu`. boxjobs keeps 4 cores for the system, so a server with fewer than 8 cores can refuse the job. The message is `ask for up to 2 CPU`, or whatever number the server has to share. Add `--cpu` with that number or less.

`run` shows the output as it appears and returns the exit code of the command. To cancel the job, interrupt `run`.

You don't have to give a memory limit. boxjobs learns one from earlier runs of the same command in that project.

To queue a command and come back later, use `submit`:

```sh
id=$(boxjobs submit --cpu 8 --mem 8G --why "unit tests" -- pnpm test)
boxjobs logs "$id"      # the output so far
boxjobs wait "$id"      # wait for the end, and return the exit code
```

A job runs in the folder that you submit it from, with your `PATH` and few other variables. To pass a variable, use `env`:

```sh
boxjobs run -- env CI=1 pnpm test
```

> [!CAUTION]
> Don't put secrets in arguments or output. boxjobs saves both on disk.

A job stops after 2 hours. If the work takes longer, set a limit such as `--hours 5`.

## Get your own machine

A machine is a small Linux system for work that needs its own Docker or database. It takes CPU and memory from the same pool as jobs.

```sh
boxjobs up my-app --cpu 4 --mem 8G --hours 8 --mount "$PWD" --why "API work"
incus exec my-app --cwd "$PWD" -- pnpm dev
```

`--mount "$PWD"` shares your current folder with the machine.

Any port works inside the machine. To reach one from the server, use `expose`. It prints the port on the server:

```sh
boxjobs expose my-app 3000
```

A machine holds its CPU and memory until its lease ends, even when it is idle. Stop it when you pause:

```sh
boxjobs down my-app      # stop, and keep the files for 3 days
boxjobs renew my-app     # restart the lease from now
boxjobs rm my-app        # delete
```

> [!WARNING]
> 3 days after a machine stops, boxjobs deletes it and the files inside it, such as a database. Files in the shared folder are safe. To keep the machine, add `--keep` to `up`.

To start a stopped machine again, repeat the whole `up` command.

> [!IMPORTANT]
> `boxjobs up my-app` without the options starts the machine without your shared folder, and with 4 cores and 4 GiB.

## Get a port

boxjobs hands out port numbers, so two projects never get the same one:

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

## Set up a server

This part is for the person who looks after the server. Do it once for each server. You need:

- Ubuntu 26.04 and root access
- more than 4 CPU cores
- more than 12 GiB of memory

boxjobs leaves 4 cores and 12 GiB to the system and shares out the rest. With fewer than 8 cores, `run` [needs `--cpu`](#run-a-command).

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
- If the server has `ufw`, it adds rules for that network.
- It builds the `base` image with Node, pnpm, Docker, and build tools. The first build takes several minutes.
- It starts boxjobs as a service, which also starts after a reboot.

At the end, the script runs `boxjobs status`. The server is ready when the output starts with the size of the pool and has no line that starts with `WARNING`. To check the queue too, [run a first job](#run-your-first-job).

To update, pull the new version and run the script again. Jobs and machines keep running.

### Tell your agents

boxjobs shares out only the work that goes through it. An agent that runs `pnpm test` directly still takes what it likes.

Add this text to the instructions that your agents read, such as `AGENTS.md`:

```md
Several agents share this server. Run heavy builds and tests with
`boxjobs run --why "what it is" -- COMMAND`. Never hard-code a port. Use
`PORT=$(boxjobs port)`. If you need your own system, run `boxjobs up NAME`.
Run `boxjobs down NAME` when you pause. If the server is full, wait your turn.
```

### Put some projects first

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

boxjobs is the Linux counterpart of [macjobs](https://github.com/thoriqakbar0/macjobs). systemd runs the jobs and enforces their limits. [Incus](https://linuxcontainers.org/incus/) runs the machines.

- [Reference](docs/reference.md): limits, exit codes, the order of the queue, and what happens when memory runs out
- [Contributing](CONTRIBUTING.md): how to report a bug, test a change, and build the Rust version
- [Changelog](CHANGELOG.md)

boxjobs runs as root, so please report security problems in private through [GitHub](https://github.com/thoriqakbar0/boxjobs/security/advisories/new).

[MIT license](LICENSE)
