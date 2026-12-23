# boxjobs in Blood

An experimental version of boxjobs in [Blood](https://github.com/anomalyco/blood). It has the same commands as the Python and Rust versions and uses the same saved files. It is here to try and to test. `install.sh` doesn't install it, and `boxjobs-use` can't choose it.

## Build and test

You need Blood 0.0.20 and Clang 16 or newer. Run these in this folder:

```sh
blood check
blood test
blood build --release -o boxjobs-blood .
```

`blood check` and `blood test` also work on a Mac. The program itself needs Linux, with systemd and Incus.

Blood builds for CPUs with AVX2 unless you set `BLOOD_CPU=generic`. The released compiler needs AVX2 itself.

## Try it

Use a test bed, never the server that runs your real queue. Both versions would write to the same files. In a checkout:

```sh
./testbed.sh up
./testbed.sh install .
incus file push blood/boxjobs-blood boxjobs-bed/usr/local/lib/boxjobs/boxjobs-rust --mode 755
incus exec boxjobs-bed -- boxjobs-use rust
./testbed.sh verify
```

This puts it in the Rust version's place, so the verify scripts, `verify_switch.py` included, test it without changes.

## Files

- `main.blood` starts the program and turns failures into messages and exit codes.
- `commands.blood` and `run.blood` hold the commands.
- `cli.blood` reads the command line. `help.blood` is a copy of `../src/help.txt`, and a test compares them.
- `queue.blood` decides what starts next. It sees the server only through two services, `Gauges` and `Units`, so the tests run it on a pretend server.
- `server.blood` is the real server behind those services.
- `machines.blood`, `store.blood`, `ports.blood` and `text.blood` do what their names say.
