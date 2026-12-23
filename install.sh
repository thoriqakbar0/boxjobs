#!/bin/bash
# Installs or updates boxjobs. Run as root on Ubuntu. Safe to run again.
set -euo pipefail
exec </dev/null
here=$(cd "$(dirname "$0")" && pwd)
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

install -d /usr/local/lib/boxjobs
install -m 755 "$here"/{boxjobs.py,build-base.sh} /usr/local/lib/boxjobs/
install -m 644 "$here"/{verify.py,verify_machines.py,verify_disk.py} /usr/local/lib/boxjobs/
install -m 644 "$here"/{boxjobs.service,boxjobs.slice,boxjobs-sweep.service,boxjobs-sweep.timer} /etc/systemd/system/
ln -sfn /usr/local/lib/boxjobs/boxjobs.py /usr/local/bin/boxjobs
systemctl daemon-reload
systemctl enable boxjobs
# Running jobs are separate units, so restarting the dispatcher leaves them alone.
systemctl restart boxjobs
systemctl enable --now boxjobs-sweep.timer
incus image info base >/dev/null 2>&1 || /usr/local/lib/boxjobs/build-base.sh
boxjobs status
