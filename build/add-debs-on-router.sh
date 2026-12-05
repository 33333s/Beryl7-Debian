#!/bin/sh
# Install extra arm64 .debs into the Debian rootfs tree (build host ~/mt3600be/debian-root).
# The build host has no binfmt/qemu, so dpkg runs natively on the router inside a RAM
# tmpfs (no flash writes). Driven from the PC (R = ssh root@192.168.26.1):
#   ssh ubuntu "sudo tar -C ~/mt3600be/debian-root --numeric-owner -cpf - ." | $R 'sh /root/add-debs-on-router.sh unpack'
#   ssh ubuntu "tar -C ~/mt3600be/extra-debs -cf - ."                        | $R 'sh /root/add-debs-on-router.sh install'
#   $R 'sh /root/add-debs-on-router.sh pack' | ssh ubuntu "sudo rm -rf ~/mt3600be/debian-root.new && sudo mkdir ~/mt3600be/debian-root.new && sudo tar -C ~/mt3600be/debian-root.new --numeric-owner -xpf - && sudo mv ~/mt3600be/debian-root ~/mt3600be/debian-root.old && sudo mv ~/mt3600be/debian-root.new ~/mt3600be/debian-root"
#   $R 'sh /root/add-debs-on-router.sh clean'
# extra-debs = gpiod + libgpiod3 + libnl-route-3-200 + ppp + wireguard-tools + miniupnpd(-nftables)
# + uuid-runtime + qrencode + libqrencode4 + libpng16-16t64 (hostapd/wpa_supplicant 2.12.1 are built
# by build-hostapd-on-router.sh; the Debian 2.10 packages are purged here), resolved against the rootfs' dpkg status
# with apt-get --print-uris (arch arm64, trixie) on the build host.
set -e
R=/tmp/deb
case "$1" in
unpack)
	mkdir -p $R
	mountpoint -q $R || mount -t tmpfs -o size=1200m,mode=755 tmpfs $R
	tar -C $R --numeric-owner -xpf -
	;;
install)
	D=$R/tmp/extra-debs
	rm -rf $D; mkdir -p $D
	tar -C $D -xf -
	mount -t proc proc $R/proc
	mount -t sysfs sys $R/sys
	mount -o bind /dev $R/dev
	trap 'rm -f $R/usr/sbin/policy-rc.d; umount $R/dev $R/sys $R/proc 2>/dev/null' EXIT
	printf '#!/bin/sh\nexit 101\n' > $R/usr/sbin/policy-rc.d; chmod 755 $R/usr/sbin/policy-rc.d
	chroot $R /usr/bin/env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin HOME=/root DEBIAN_FRONTEND=noninteractive \
		/bin/sh -c 'dpkg -i /tmp/extra-debs/*.deb && { dpkg --purge hostapd wpasupplicant libpcsclite1 2>/dev/null || true; } && apt-get clean && rm -rf /tmp/extra-debs /var/lib/apt/lists/*'
	for t in gpiomon gpioget wg miniupnpd qrencode; do
		[ -e $R/usr/sbin/$t ] || [ -e $R/usr/bin/$t ] || { echo "missing $t"; exit 1; }
	done
	echo ADD_DEBS_OK
	;;
pack)
	tar -C $R --numeric-owner -cpf - .
	;;
clean)
	umount $R 2>/dev/null || true
	;;
*)
	echo "usage: $0 unpack|install|pack|clean"; exit 2
	;;
esac
