#!/bin/bash
# Installs or updates boxjobs. Run as root on Ubuntu. Safe to run again.
set -euo pipefail
exec </dev/null
here=$(cd "$(dirname "$0")" && pwd)
lib=/usr/local/lib/boxjobs
link=/usr/local/bin/boxjobs
rust=$here/target/release/boxjobs
# An old build must not end up beside newer Python code.
if [ ! -x "$rust" ] || [ -n "$(find "$here"/{src,Cargo.toml,Cargo.lock} \
    -type f ! -name 'cli-cases.*' -newer "$rust" -print -quit)" ]; then
    if [[ $(readlink $link || true) == */boxjobs-rust ]]; then
        echo "The Rust version is in use. Run \`cargo gc build --release\` first, or \`boxjobs-use python\`." >&2
        exit 1
    fi
    rust=
fi
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1
apt-get install -y -q --no-install-recommends \
    incus-base incus-client btrfs-progs dnsmasq-base lxcfs uidmap

if ! incus network show incusbr0 >/dev/null 2>&1; then
    incus admin init --preseed <<'YAML'
networks:
- name: incusbr0
  type: bridge
  config: {ipv4.address: 10.77.0.1/24, ipv4.nat: "true", ipv6.address: none}
storage_pools:
- name: default
  driver: btrfs
  config: {size: 50GiB}
profiles:
- name: default
  config: {security.nesting: "true", boot.autostart: "false", limits.memory.swap: "false"}
  devices:
    root: {path: /, pool: default, type: disk}
    eth0: {name: eth0, network: incusbr0, type: nic}
YAML
fi

# Machines get addresses, DNS and internet. Nothing opens to the outside.
if command -v ufw >/dev/null; then
    out=$(ip route show default | awk '{print $5; exit}')
    ufw allow in on incusbr0 to any port 67 proto udp comment 'incus DHCP'
    ufw allow in on incusbr0 to any port 53 comment 'incus DNS'
    ufw route allow in on incusbr0 out on "$out" comment 'incus internet'
fi

# Renamed into place, because jobs and machines that are running can call it at any time.
place() { install -m 755 "$1" "$2.new" && mv -T "$2.new" "$2"; }
install -d $lib
install -m 755 "$here"/build-base.sh $lib/
install -m 644 "$here"/verify{,_trouble,_order,_machines,_disk,_switch}.py $lib/
place "$here/boxjobs.py" $lib/boxjobs.py
place "$here/boxjobs-use" /usr/local/bin/boxjobs-use
if [ -n "$rust" ]; then place "$rust" $lib/boxjobs-rust; else rm -f $lib/boxjobs-rust; fi
install -m 644 "$here"/{boxjobs.service,boxjobs.slice,boxjobs-sweep.service,boxjobs-sweep.timer} /etc/systemd/system/
# Without this file every status would warn. An empty list means plain order.
[ -e /etc/boxjobs.json ] || echo '{"levels": []}' >/etc/boxjobs.json
# Python runs unless `boxjobs-use rust` was chosen.
[ -e $link ] || ln -sfn $lib/boxjobs.py $link
systemctl daemon-reload
systemctl enable boxjobs
# Running jobs are separate units, so restarting the dispatcher leaves them alone.
systemctl restart boxjobs
systemctl enable --now boxjobs-sweep.timer
incus image info base >/dev/null 2>&1 || $lib/build-base.sh
boxjobs status
