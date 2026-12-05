#!/bin/bash
# Trial/real Debian 13 arm64 rootfs + size measurement. Runs in a privileged debian:trixie container.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update >/dev/null
apt-get install -y --no-install-recommends mmdebstrap arch-test qemu-user-static mtd-utils ca-certificates \
  xz-utils zstd curl >/dev/null

OUT=/work/debian
rm -rf "$OUT" && mkdir -p "$OUT"
PKGS="systemd-sysv,udev,dbus,systemd-timesyncd,systemd-resolved,openssh-server,iproute2,iw,wireless-regdb,\
ethtool,iputils-ping,procps,kmod,mtd-utils,u-boot-tools,ca-certificates,curl,xz-utils,less,nano,\
lxc,gpg,rsync,tzdata,sudo,bridge-utils,netbase,apt-utils"

mmdebstrap --arch=arm64 --variant=minbase --include="$PKGS" \
  --aptopt='APT::Install-Recommends "false"' \
  --dpkgopt='path-exclude=/usr/share/man/*' \
  --dpkgopt='path-exclude=/usr/share/locale/*' \
  --dpkgopt='path-include=/usr/share/locale/locale.alias' \
  --dpkgopt='path-exclude=/usr/share/doc/*' \
  --dpkgopt='path-include=/usr/share/doc/*/copyright' \
  --dpkgopt='path-exclude=/usr/share/info/*' \
  --customize-hook='chroot "$1" apt-get clean' \
  --customize-hook='rm -rf "$1"/var/lib/apt/lists/*' \
  trixie "$OUT" http://deb.debian.org/debian

echo "== Debian rootfs raw size"; du -sh "$OUT"
# Trial UBIFS image: LEB 253952, min IO 4096, max 1816 LEBs, zstd
mkfs.ubifs -r "$OUT" -m 4096 -e 253952 -c 1816 -x zstd -o /work/trial-debian.ubifs
mkfs.ubifs -r "$OUT" -m 4096 -e 253952 -c 1816 -x lzo  -o /work/trial-debian-lzo.ubifs
ls -l /work/trial-debian*.ubifs

echo "== OpenWrt 25.12 LXC rootfs"
BASE=https://images.linuxcontainers.org/images/openwrt/25.12/arm64/default/
LATEST=$(curl -s "$BASE" | grep -oE 'href="[0-9_:]+/"' | tr -d 'href="/' | sort | tail -1)
echo "image: $LATEST"
mkdir -p /work/owrt-lxc && cd /work/owrt-lxc
curl -sSfLO "$BASE$LATEST/rootfs.tar.xz"
ls -l rootfs.tar.xz
rm -rf rootfs && mkdir rootfs && tar -xJf rootfs.tar.xz -C rootfs
du -sh rootfs
echo ROOTFS_DONE
