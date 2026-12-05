#!/bin/bash
# debootstrap first stage (no arm64 execution needed). The second stage runs natively
# on the device in RAM (stage2-on-router.sh), then assemble.sh finishes the image.
set -euo pipefail
R=/home/y/mt3600be/debian-root
PK="systemd-sysv,udev,dbus,systemd-timesyncd,systemd-resolved,openssh-server,iproute2,iw,\
ethtool,iputils-ping,procps,kmod,mtd-utils,u-boot-tools,ca-certificates,curl,xz-utils,less,nano,\
lxc,gpg,rsync,tzdata,sudo,netbase,apt-utils,nftables,tcpdump,pciutils,usbutils,\
python3,conntrack"
rm -rf "$R"
debootstrap --foreign --arch=arm64 --variant=minbase --include="$PK" trixie "$R" http://deb.debian.org/debian
mkdir -p "$R/etc/dpkg/dpkg.cfg.d"
printf 'path-exclude=/usr/share/man/*\npath-exclude=/usr/share/locale/*\npath-include=/usr/share/locale/locale.alias\npath-exclude=/usr/share/doc/*\npath-include=/usr/share/doc/*/copyright\npath-exclude=/usr/share/info/*\n' > "$R/etc/dpkg/dpkg.cfg.d/01-nodoc"
du -sh "$R"
