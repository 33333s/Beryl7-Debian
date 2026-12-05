#!/bin/sh
# Build hostapd + wpa_supplicant 2.12.1 (Wi-Fi 7 / EHT + MLO, multi-radio wiphy) for Debian
# trixie arm64, natively on the router inside a RAM tmpfs chroot of debian-root (the build
# host has no binfmt). Needs WAN internet on the router for apt. Driven from the PC:
#   ssh ubuntu "sudo tar -C ~/mt3600be/debian-root --numeric-owner -cpf - ." | $R 'sh build-hostapd-on-router.sh unpack'
#   ssh ubuntu "tar -C ~/mt3600be/src -cf - hostapd-2.12.1.tar.gz wpa_supplicant-2.12.1.tar.gz" | $R "sh build-hostapd-on-router.sh src"; $R "systemd-run --unit=hbuild sh build-hostapd-on-router.sh build"
#   $R 'sh build-hostapd-on-router.sh out' | ssh ubuntu "rm -rf ~/mt3600be/extra-bin && mkdir ~/mt3600be/extra-bin && tar -C ~/mt3600be/extra-bin -xf -"
#   $R 'sh build-hostapd-on-router.sh clean'
# Result: hostapd hostapd_cli wpa_supplicant wpa_cli -> /usr/local/sbin in the image
# (runtime deps libnl-3/genl/route + libssl3 come from the Debian hostapd/wpasupplicant debs).
set -e
R=/tmp/bld
V=2.12.1
chroot_run() {
	chroot $R /usr/bin/env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin HOME=/root DEBIAN_FRONTEND=noninteractive /bin/sh -c "$1"
}
case "$1" in
unpack)
	mkdir -p $R
	mountpoint -q $R || mount -t tmpfs -o size=2500m,mode=755 tmpfs $R
	tar -C $R --numeric-owner -xpf -
	;;
src)
	mkdir -p $R/root/src
	tar -C $R/root/src -xf -
	;;
build)
	mount -t proc proc $R/proc
	mount -t sysfs sys $R/sys
	mount -o bind /dev $R/dev
	trap 'umount $R/dev $R/sys $R/proc 2>/dev/null' EXIT
	rm -f $R/etc/resolv.conf
	printf 'nameserver 223.5.5.5\nnameserver 119.29.29.29\n' > $R/etc/resolv.conf
	printf '#!/bin/sh\nexit 101\n' > $R/usr/sbin/policy-rc.d; chmod 755 $R/usr/sbin/policy-rc.d
	chroot_run 'apt-get update -qq && apt-get install -y -qq --no-install-recommends build-essential pkg-config libnl-3-dev libnl-genl-3-dev libnl-route-3-dev libssl-dev >/dev/null && echo DEPS_OK'
	chroot_run "set -e; cd /root/src; tar -xzf hostapd-$V.tar.gz; tar -xzf wpa_supplicant-$V.tar.gz
cd /root/src/hostapd-$V/hostapd; cp defconfig .config; cat >> .config <<'EOF'
CONFIG_DRIVER_NL80211=y
CONFIG_LIBNL32=y
CONFIG_IEEE80211AC=y
CONFIG_IEEE80211AX=y
CONFIG_IEEE80211BE=y
CONFIG_SAE=y
CONFIG_SAE_PK=y
CONFIG_OWE=y
CONFIG_OCV=y
CONFIG_ACS=y
CONFIG_IEEE80211R=y
CONFIG_WNM=y
CONFIG_TLS=openssl
CONFIG_CTRL_IFACE=y
CONFIG_ELOOP_EPOLL=y
CONFIG_WPS=
CONFIG_SQLITE=
CONFIG_DPP=
EOF
make -j4 >/root/src/hostapd.log 2>&1 || { tail -30 /root/src/hostapd.log; exit 1; }
cd /root/src/wpa_supplicant-$V/wpa_supplicant; cp defconfig .config; cat >> .config <<'EOF'
CONFIG_DRIVER_NL80211=y
CONFIG_LIBNL32=y
CONFIG_IEEE80211AC=y
CONFIG_IEEE80211AX=y
CONFIG_IEEE80211BE=y
CONFIG_SAE=y
CONFIG_OWE=y
CONFIG_OCV=y
CONFIG_AP=y
CONFIG_BGSCAN_SIMPLE=y
CONFIG_TLS=openssl
CONFIG_CTRL_IFACE=y
CONFIG_ELOOP_EPOLL=y
CONFIG_CTRL_IFACE_DBUS_NEW=
CONFIG_CTRL_IFACE_DBUS_INTRO=
CONFIG_WPS=
CONFIG_P2P=
CONFIG_WIFI_DISPLAY=
CONFIG_DPP=
CONFIG_DRIVER_WIRED=
CONFIG_DRIVER_MACSEC_LINUX=
CONFIG_MACSEC=
CONFIG_SMARTCARD=
CONFIG_PCSC=
CONFIG_READLINE=
EOF
make -j4 >/root/src/wpa.log 2>&1 || { tail -30 /root/src/wpa.log; exit 1; }
mkdir -p /root/out
cp /root/src/hostapd-$V/hostapd/hostapd /root/src/hostapd-$V/hostapd/hostapd_cli /root/src/wpa_supplicant-$V/wpa_supplicant/wpa_supplicant /root/src/wpa_supplicant-$V/wpa_supplicant/wpa_cli /root/out/
strip /root/out/*
/root/out/hostapd -v 2>&1 | head -1; /root/out/wpa_supplicant -v | head -1
ldd /root/out/hostapd /root/out/wpa_supplicant | awk '{print \$1}' | sort -u | tr '\n' ' '; echo
echo BUILD_OK"
	;;
out)
	tar -C $R/root/out -cf - .
	;;
clean)
	umount $R 2>/dev/null || true
	;;
*)
	echo "usage: $0 unpack|build|out|clean"; exit 2
	;;
esac
