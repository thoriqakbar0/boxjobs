# Changelog

## Unreleased

- Added a job queue that gives each command its own CPU cores and a hard memory limit.
- Added machines with time-limited leases that draw from the same pool.
- Added port reservations per project folder and per machine.
- Added owner tracking, so agents can see who holds what and can't stop each other's work by accident.
- Added disk limits for machines, `--disk` to change them and `boxjobs disk` to show free space and each machine's size.
- Machines stopped for 3 days are now deleted with their files. Use `--keep` to prevent it.
