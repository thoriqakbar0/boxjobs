# Changelog

## Unreleased

- Added a job queue that gives each command its own CPU cores and a hard memory limit.
- Added machines with time-limited leases that draw from the same pool.
- Added port reservations per project folder and per machine.
- Added owner tracking, so agents can see who holds what and can't stop each other's work by accident.
- Added disk limits for machines, `--disk` to change them and `boxjobs disk` to show free space and each machine's size.
- Machines stopped for 3 days are now deleted with their files. Use `--keep` to prevent it.
- Added `boxjobs run`, which waits, shows the output, returns the exit code and says why a job is waiting.
- `boxjobs status` now says what the next job is waiting for.
- Each finished job now keeps its peak memory, CPU time, end time and how busy the server was.
- Saved files now survive a sudden reset of the server.
- `boxjobs run` no longer needs sizes. It learns them from earlier runs of the same command in the project.
- Jobs whose command has run before now count for what they are expected to need, not for their whole limit, so more can run at once.
- If the server runs out of memory, jobs are stopped before T3 and SSH.
- New jobs now wait while the server is stuck on memory or disk, for up to 10 minutes each. `boxjobs status` and `run` say so.
- Added `--kind browser`, which lets three browser jobs run at once.
- Fixed a finished job being reported as lost when boxjobs restarted at that moment.
- Fixed `up` and `renew` promising time on a machine that was already stopping. `up` now waits and starts it again.
- Fixed `rm` deleting a machine, or its port, that was started again meanwhile.
- A machine's lease now starts when the machine does, not while it waits for room.
- A machine that gets no network address within 3 minutes now fails instead of holding its CPU and memory.
- A job that needs more memory than the server can free now lets others pass, and `boxjobs status` says so.
- The dispatcher no longer rereads every finished job four times a second, which took about a quarter of a CPU core.
- Added a Rust version with the same commands and files. `boxjobs-use rust` switches to it and `boxjobs-use python` switches back, with work still running. Python stays the default.
- A full disk or a damaged job file no longer stops the queue. boxjobs keeps trying, carries on by itself, and says what is wrong in `boxjobs status` and the service log.
- Later jobs that fit now start while the first one waits for room, until it has waited 10 minutes. After that nothing passes it.
- Jobs are now stopped after 2 hours, with exit code 124. Use `--hours` for another limit. Jobs queued or running before the update keep having none.
- When the server runs out of memory, machines now go before T3 and its agents. They also get less of a busy CPU than T3. Both apply from a machine's next start.
- Fixed `boxjobs status` failing for everyone when a job's `--why` or folder wasn't valid UTF-8.
- One job or machine stuck at its own memory limit no longer makes the others wait. `boxjobs status` names it.
- Added an order of projects in `/etc/boxjobs.json`. Waiting work of a higher project starts first, and other work gets its turn after 30 minutes at most, except before the first project. `boxjobs status` shows each job's level.
- `boxjobs run` now learns how many CPU cores a command needs, from 2 to 4, instead of always taking 4. With `--cpu`, it says when fewer would have been enough.
