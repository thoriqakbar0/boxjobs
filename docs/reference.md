# Reference

`boxjobs COMMAND --help` lists the options of each command.

## The pool

Jobs and machines share one pool. It holds every core except the first 4, and all memory except 12 GiB.

| | Counts for |
| --- | --- |
| Machine | its whole memory limit, until its lease ends |
| Job with a known command | the memory that it is expected to need, or what it really needs once that is more |
| Job with a new command | its whole memory limit |

A job also waits when the server itself is short of memory, even if the pool has room. boxjobs keeps another 2 GiB free in case running jobs grow.

When the CPU is busy, all jobs together get half the share that T3 Code gets. Each machine also gets half, or a full share if it belongs to the [first project](#project-order).

## Job sizes

| | CPU | Memory limit |
| --- | --- | --- |
| `run` | learned from earlier runs, or 4 cores for a new command | learned from earlier runs, or 6G for a new command |
| `submit` | 1 core | 1G |

`--cpu` and `--mem` replace these values. `--why` says what the job is for and shows it to other agents.

`run` learns from the last five good runs of the same command in the same project, in any worktree. It takes the most memory that they needed and adds 30%. The job counts for that amount. boxjobs kills the job only at twice that amount or more.

The cores come from the same runs: the busiest one plus 30%, from 2 to 4. If you gave `--cpu` and the job used far less, `run` says how many would have been enough. A command that takes under 5 seconds always gets 4.

If a new command needs more than 6G, boxjobs kills it once. The next run gets more.

Each job sees only its own cores, so `nproc` prints the number that the job asked for. At the end, `run` says on stderr what the job used.

## Exit codes

`run` and `wait` return the exit code of the command, or one of these codes:

| Code | Meaning |
| --- | --- |
| 124 | The job reached its time limit. |
| 125 | The job was lost, probably in a reboot. |
| 126 | The job couldn't start. |
| 127 | The command doesn't exist. |
| 130 | The job was cancelled. |
| 137 | The job went over its memory limit. |
| 128 + n | Signal n ended the command. |

The log of the job says why boxjobs stopped it.

The time limit is 2 hours. `--hours` changes it.

## Order of the queue

Jobs start in the order in which they were submitted, with these exceptions:

- **A job that fits passes a job that waits for room.** Once a job has waited 10 minutes, nothing behind it passes. Small jobs therefore can't keep a large job waiting forever.
- **A machine never passes a waiting job,** because a machine can stay for hours.
- **At most three browser jobs run at once.** `--kind browser` marks a job as one. Other jobs pass the browser jobs that wait.
- **A job that can't fit is passed.** Such a job needs more memory than would be free with nothing running. The rule applies after a minute.
- **An important project goes first.** See [project order](#project-order).

New jobs also wait while the server is overloaded. The server counts as overloaded when all work was stuck on memory for 2% of the last minute, or on disk for 10%.

- The first job in line starts after 10 minutes, even if the server is still overloaded.
- If no job is running, the first job in line starts at once. If a machine started less than a minute ago, the job waits until that minute is over.
- A job or machine that is stuck only at its own memory limit doesn't count. `boxjobs status` names it.
- Running jobs continue.

## Project order

`/etc/boxjobs.json` lists projects, the most important first. [boxjobs.example.json](../boxjobs.example.json) is an example. Work that belongs to no listed project comes last.

| Field | Meaning |
| --- | --- |
| `turn_after_minutes` | how long other work can wait before it gets the next turn, 30 by default |
| `levels` | the projects |
| `name` | the name that `boxjobs status` shows |
| `folders` | work that was submitted from these folders, or from folders inside them |
| `threads` | work from these [T3 Code](https://github.com/pingdotgg/t3code) threads, where `*` stands for any text |
| `machines` | machines with these names |

A job belongs to the first project that matches one of its `folders`, `threads`, or `machines`. No option can move a job to another project. `--why` has no effect on the order.

These rules apply:

- Waiting work of a more important project starts first. boxjobs never stops running work for it.
- Work outside the first project gets the next turn after `turn_after_minutes`. From then on, only the first project goes before it.
- Within one project, the 10-minute rule applies.
- When memory runs out, work of the first project is stopped after other work. A machine gets this protection when it next starts.
- A machine of the first project gets a full share of a busy CPU. This also applies from its next start.

boxjobs reads the file again when it changes and writes the new order to the service log. If the file is missing or wrong, jobs start in plain order and `boxjobs status` shows a warning.

## Machines

A machine is a container that shares the kernel of the server. It is not a full virtual machine.

- The lease starts when the machine starts. `--hours` sets its length, 8 hours by default. The machine stops when the lease ends.
- A machine doesn't restart after a reboot. `boxjobs up NAME` starts it again.
- `expose` listens only on `127.0.0.1`.
- A machine can use 20G of disk, which includes the 1.5G base image. `--disk` changes the limit, even while the machine runs. Past the limit, writes fail with "Disk quota exceeded".
- boxjobs deletes a machine that has been stopped for 3 days, unless you started it with `--keep`. Each start resets the 3 days. `up`, `down`, `status`, and `disk` say what happens to each machine and when.

## Ports

Ports come from the range 20000 to 29999. A project keeps its ports until its folder is deleted. A machine keeps its ports until `boxjobs rm` deletes it. `boxjobs ports` lists them all.

## Owners

The owner of a job or machine is the T3 Code thread that asked for it. boxjobs reads the thread from the `T3CODE_THREAD_ID` variable. To stop the work of another owner, you need `--force`.

Without that variable, work has no owner and anyone can stop it.

## When memory runs out

The kernel prefers to stop work in this order. The size of a process also counts, so the order isn't strict.

1. Jobs
2. Processes inside machines
3. Jobs and machines of the first project in `/etc/boxjobs.json`
4. Everything else, such as agents and T3 Code

## Recovery

If boxjobs can't do its work, for example because the disk is full, it keeps trying. It continues by itself when the problem is gone.

boxjobs leaves out a job whose saved file is damaged and shows a warning. Other jobs continue.

## Saved files

Everything is in `~/.local/state/boxjobs`. boxjobs keeps these facts about the last 500 finished jobs:

- the output
- the peak memory, with and without cached files
- the CPU time
- how long memory and disk stalled the server while the job ran
- a hash that identifies the command and the project

boxjobs keeps the arguments of a job only until the job ends.

`boxjobs-sweep.timer` looks for old machines every minute. It also repairs the disk accounting of btrfs, because a deleted machine can switch the disk limits off.
