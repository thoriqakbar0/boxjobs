# Changelog

## Unreleased

- Added a job queue that gives each command its own CPU cores and a hard memory limit.
- Added machines with time-limited leases that draw from the same pool.
- Added port reservations per project folder and per machine.
- Added owner tracking, so agents can see who holds what and can't stop each other's work by accident.
