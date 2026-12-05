#!/bin/sh
# Runs on the device (aarch64) entirely in a RAM tmpfs mounted at /tmp/deb. No flash writes.
set -e
R=/tmp/deb
mount -t proc proc $R/proc
mount -t sysfs sys $R/sys
mount -o bind /dev $R/dev
mkdir -p $R/dev/pts; mount -t devpts -o ptmxmode=666,newinstance devpts $R/dev/pts || true
trap 'umount $R/dev/pts $R/dev $R/sys $R/proc 2>/dev/null' EXIT
chroot $R /usr/bin/env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin HOME=/root DEBIAN_FRONTEND=noninteractive /debootstrap/debootstrap --second-stage
chroot $R /usr/bin/env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin HOME=/root /bin/sh -c '
systemctl enable systemd-networkd systemd-resolved systemd-timesyncd ssh
systemctl mask systemd-networkd-wait-online.service
systemctl disable lxc-net.service lxc.service 2>/dev/null || true
passwd -l root
apt-get clean; rm -rf /var/lib/apt/lists/* /var/cache/apt/*.bin
dpkg -l | grep -c "^ii"
'
echo STAGE2_OK
