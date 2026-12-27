# boxjobs

**Run ten coding agents on one server without them fighting over it.**

Every agent thinks it has the whole server, so they all build at once and the server chokes. boxjobs gives each job its own CPU cores and a memory limit. When the server is full, the next job waits its turn. When memory runs out, the kernel prefers to stop jobs, not your agents.

boxjobs also starts [small Linux machines](#get-your-own-machine) for work that needs its own Docker or database, and hands out [port numbers](#get-a-port) that don't clash.

If your server already has boxjobs, [run your first job](#run-your-first-job). If not, [set up the server](#set-up-a-server) first.

## Run your first job

Open a root shell on a server that already runs boxjobs.

> [!CAUTION]
> Jobs run as root. Run only commands you trust. Keep secrets out of arguments and output because boxjobs saves both on disk.

Run `nproc` to see how many CPU cores a command can use. Then ask boxjobs for one core. For this test in a small container, we set aside less CPU and memory for the system.

```console
$ nproc
3
$ boxjobs run --cpu 1 -- nproc
1
boxjobs: job 25 done in 0s, needed 0.0G of 2.5G and 0.0 of 1 CPU
```

The first number depends on your server. On a 40-core server you might see `40`. The job prints `1` because boxjobs reserves one core for it until it finishes.

The last line comes from boxjobs. `done` means that the command succeeded, and `failed` means that it didn't. Your job number and memory limit can differ.

If the server is full, `run` says what the job waits for and starts it when there is room. If nothing starts, look for a `WARNING` in `boxjobs status`.

## Run a command

> [!IMPORTANT]
> `run` asks for 4 cores unless you add `--cpu`. boxjobs keeps 4 cores for the system, so a server with fewer than 8 cores can refuse the job. The message is `ask for up to 2 CPU`, or whatever number the server has to share. Add `--cpu` with that number or less.

Go to your project and put `boxjobs run --` in front of the command:

```sh
boxjobs run -- pnpm test
```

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

A job stops after 2 hours. If the work takes longer, set a limit such as `--hours 5`.

## Get your own machine

A machine is a small Linux system for work that needs its own Docker or database. It takes CPU and memory from the same pool as jobs.

> [!WARNING]
> After a machine has been stopped for 3 days, boxjobs deletes it and the files inside it, including databases. Add `--keep` to `up` to prevent automatic deletion.

The example shares your current folder with the machine at the same path. Files in that folder stay on the server when boxjobs deletes the machine.

```sh
boxjobs up my-app --cpu 4 --mem 8G --hours 8 --mount "$PWD" --why "API work"
incus exec my-app --cwd "$PWD" -- pnpm dev
```

Any port works inside the machine. To reach one from the server, use `expose`. It prints the port on the server:

```sh
boxjobs expose my-app 3000
```

### Renew, stop, or delete a machine

A running machine holds its CPU and memory even when idle. Choose the action you need.

| To do this | Run this |
| --- | --- |
| Reset a running machine’s lease to 8 hours from now | `boxjobs renew my-app` |
| Stop the machine and free its CPU and memory | `boxjobs down my-app` |
| Permanently delete the machine and its files, even if it’s running | `boxjobs rm my-app` |

To restart a stopped machine, repeat the full `up` command from the same folder. If you run only `boxjobs up my-app`, the machine starts without the shared folder and uses the defaults of 4 cores and 4 GiB.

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

Before you run `install.sh`, check what it changes on the server.

- It installs Incus.
- It creates a private network (`10.77.0.0/24`) and a 50 GiB storage pool.
- If the server has `ufw`, it adds rules for that network.
- It builds the `base` image with Node, pnpm, Docker, and build tools. The first build takes several minutes.
- It starts boxjobs as a service, which also starts after a reboot.

Run these commands on the server.

```sh
git clone https://github.com/thoriqakbar0/boxjobs
cd boxjobs
./install.sh
```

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
