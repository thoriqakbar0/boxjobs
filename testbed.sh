#!/bin/bash
# Tests boxjobs in its own machine, away from the queue on this server.
#   testbed.sh up             create or start the machine, with Incus and btrfs inside it
#   testbed.sh install DIR    copy a checkout into it and run that checkout's install.sh
#   testbed.sh verify [NAME]  run every verify script, or only the named ones
#   testbed.sh rm             delete the machine and everything `up` made on the server
set -euo pipefail
name=boxjobs-bed
bed=/root/.local/state/boxjobs-bed
within() { incus exec "$name" -- "$@" </dev/null; }

start() {
    # Nested Incus keeps its machines here. Disk limits need a btrfs of its own.
    mkdir -p "$bed/pool"
    if [ ! -e "$bed/pool.img" ]; then
        truncate -s 20G "$bed/new.img"
        mkfs.btrfs -q "$bed/new.img"
        mv "$bed/new.img" "$bed/pool.img"
    fi
    mountpoint -q "$bed/pool" || mount -o loop "$bed/pool.img" "$bed/pool"

    reserve() { boxjobs up "$name" --cpu 4 --mem 8G --hours 6 --disk 20G --why "boxjobs test bed"; }
    reserve
    if [ "$(incus config get "$name" security.privileged)" != true ]; then
        # Only real root may turn on btrfs quotas.
        boxjobs down "$name"
        incus config set "$name" security.privileged=true limits.cpu.allowance=400ms/100ms
        incus config device add "$name" pool disk source="$bed/pool" path=/srv/pool
        reserve
    fi
    # boxjobs hands out cores by number, so show them all. The allowance still caps use at 4.
    incus config set "$name" limits.cpu="0-$(($(nproc --all) - 1))"
    # An installed dispatcher counted the cores when it started, before this.
    if within systemctl is-active -q boxjobs; then within systemctl restart boxjobs; fi

    within bash -ec '
        command -v zstd >/dev/null && exit
        export DEBIAN_FRONTEND=noninteractive
        apt-get update -q
        apt-get install -y -q --no-install-recommends \
            incus-base incus-client btrfs-progs dnsmasq-base lxcfs uidmap zstd' >"$bed/apt.log"
    # LXCFS shows each machine its own memory size, but by default won't start in a container.
    within sh -ec '
        d=/etc/systemd/system/lxcfs.service.d
        mkdir -p $d
        printf "[Unit]\nConditionVirtualization=\n" >$d/testbed.conf
        systemctl daemon-reload
        systemctl start lxcfs'
    # The same settings as install.sh, except for the pool and a subnet that is free in here.
    within incus network show incusbr0 >/dev/null 2>&1 ||
        incus exec "$name" -- incus admin init --preseed <<'YAML'
networks:
- name: incusbr0
  type: bridge
  config: {ipv4.address: 10.78.0.1/24, ipv4.nat: "true", ipv6.address: none}
storage_pools:
- name: default
  driver: btrfs
  config: {source: /srv/pool}
profiles:
- name: default
  config: {security.nesting: "true", boot.autostart: "false", limits.memory.swap: "false"}
  devices:
    root: {path: /, pool: default, type: disk}
    eth0: {name: eth0, network: incusbr0, type: nic}
YAML
    if ! within incus image info base >/dev/null 2>&1; then
        rm -rf "$bed/image"
        mkdir "$bed/image"
        incus image export base "$bed/image/base" --quiet
        tar -C "$bed/image" -c . | incus exec "$name" -- tar -C /root --one-top-level=image -x
        rm -r "$bed/image"
        within sh -c 'incus image import /root/image/* --alias base && rm -r /root/image'
    fi
}

case "${1-}" in
up) start ;;
install)
    [ -f "${2:?give a checkout}/install.sh" ] || { echo "no install.sh in $2" >&2; exit 2; }
    within rm -rf /opt/boxjobs-checkout
    # Finished programs in target/ are copied, the compiler's working files are not.
    tar -C "$2" --exclude=.git --exclude='target/*/deps' --exclude='target/*/build' \
        --exclude='target/*/incremental' --exclude='target/*/.fingerprint' -c . |
        incus exec "$name" -- tar -C /opt --one-top-level=boxjobs-checkout --no-same-owner -x
    within /opt/boxjobs-checkout/install.sh
    ;;
verify)
    shift
    if [ $# -eq 0 ]; then
        set -- verify verify_trouble verify_order verify_machines verify_disk
        if within test -e /usr/local/lib/boxjobs/boxjobs-rust; then set -- "$@" verify_switch; fi
    fi
    # The timer could delete an old test machine before verify_disk.py checks its own sweep.
    within systemctl stop boxjobs-sweep.timer
    # verify_disk runs the cleanup itself and fails if the timer deletes its old machine first.
    # The machine sees how stuck the whole server is, and that would hold the jobs of these tests.
    # They bring their own figures where it matters.
    within bash -ec '
        mkdir -p /run/calm
        for kind in some full; do echo "$kind avg10=0.00 avg60=0.00 avg300=0.00 total=0"; done |
            tee /run/calm/memory /run/calm/io >/run/calm/cpu
        mountpoint -q /proc/pressure || mount --bind /run/calm /proc/pressure'
    trap 'within umount /proc/pressure; within systemctl start boxjobs-sweep.timer' EXIT
    within systemctl stop boxjobs-sweep.timer boxjobs-sweep.service
    for script; do
        echo "== $script"
        within python3 -u "/opt/boxjobs-checkout/$script.py"
    done
    ;;
rm)
    if incus info "$name" >/dev/null 2>&1; then boxjobs rm "$name"; fi
    if mountpoint -q "$bed/pool"; then umount "$bed/pool"; fi
    rm -rf --one-file-system "$bed"
    ;;
*) sed -n '2,6s/^# *//p' "$0"; exit 2 ;;
esac
