#!/bin/bash
# Builds the "base" image that `boxjobs up` starts machines from.
set -euo pipefail
exec </dev/null
incus launch images:ubuntu/26.04 basebuild -c limits.cpu=4-11 -c limits.memory=8GiB
trap 'incus delete --force basebuild' EXIT
for _ in $(seq 60); do incus exec basebuild -- getent hosts archive.ubuntu.com && break; sleep 0.5; done
incus exec basebuild --env DEBIAN_FRONTEND=noninteractive -- bash -c '
set -euo pipefail
apt-get update -q >/dev/null
apt-get install -y -q ca-certificates curl git build-essential python3-venv ripgrep jq unzip docker.io docker-compose-v2 >/tmp/log 2>&1 || { tail /tmp/log; exit 1; }
curl -fsSL https://deb.nodesource.com/setup_26.x | bash - >/tmp/log 2>&1
apt-get install -y -q nodejs >/tmp/log 2>&1 || { tail /tmp/log; exit 1; }
npm i -g pnpm >/tmp/log 2>&1
node -v; pnpm -v; docker --version; nproc
docker run --rm hello-world | sed -n 2p
docker system prune -af >/dev/null
apt-get clean; rm -rf /var/lib/apt/lists/* /tmp/log'
incus stop basebuild
if incus image info base >/dev/null 2>&1; then incus image delete base; fi
incus publish basebuild --alias base --compression zstd
