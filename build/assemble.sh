#!/bin/bash
# Assemble Debian 13 rootfs + OpenWrt-built kernel/kmods/firmware into a
# sysupgrade tar for glinet_gl-mt3600be (UBIFS root). Run on the build host:
#   sudo bash ~/mt3600be/scripts/assemble.sh
set -euo pipefail
W=/home/y/mt3600be
OW=$W/openwrt
KV=6.12.112
KB=$OW/build_dir/target-aarch64_cortex-a53_musl/linux-mediatek_filogic
BIN=$OW/bin/targets/mediatek/filogic
ROOT=$W/debian-root
OUT=$W/out
HOSTBIN=$OW/staging_dir/host/bin
mkdir -p "$OUT"

# ---------- 1. Debian base: debootstrap --foreign on this host, --second-stage run
# natively on the router (stage2-on-router.sh, all in RAM), then copied back here.
[ -x "$ROOT/sbin/init" ] || [ -L "$ROOT/sbin/init" ] || { echo "missing Debian rootfs at $ROOT"; exit 1; }
rm -rf "$ROOT/debootstrap"
rm -f "$ROOT"/var/cache/apt/archives/*.deb

# ---------- 2. Overlay config
cp -a "$W/scripts/overlay/." "$ROOT/"
find "$W/scripts/overlay" -type f -printf '%P\n' | while read -r f; do sed -i 's/\r$//' "$ROOT/$f"; done
# SSH key login: put your public key in overlay/root/.ssh/authorized_keys (git-ignored).
# Without one the image has no SSH login; use the WebUI's LAN-only web shell instead.
mkdir -p "$ROOT/root/.ssh"
[ -s "$W/scripts/overlay/root/.ssh/authorized_keys" ] || {
  echo "note: no overlay/root/.ssh/authorized_keys - SSH key login disabled in this image"
  : > "$ROOT/root/.ssh/authorized_keys"; }
chown -R root:root "$ROOT/etc" "$ROOT/root"
chmod 700 "$ROOT/root/.ssh"; chmod 600 "$ROOT/root/.ssh/authorized_keys"
chmod 644 "$ROOT/etc/fstab" "$ROOT/etc/hostname" "$ROOT/etc/hosts"
ln -sf /dev/null "$ROOT/etc/systemd/network/99-default.link"      # keep eth0/eth1 names
ln -sf ../run/systemd/resolve/stub-resolv.conf "$ROOT/etc/resolv.conf"
: > "$ROOT/etc/machine-id"
# per-device identity: no shared SSH host keys or D-Bus machine id in the image.
# Host keys are created at boot by sshd-keygen.service (overlay drop-in drops its
# ConditionFirstBoot: an empty machine-id never counts as first boot).
rm -f "$ROOT"/etc/ssh/ssh_host_*
ln -sf /etc/machine-id "$ROOT/var/lib/dbus/machine-id"
# (service enable/mask were done during stage 2 on the router)
# root: no password (key-only SSH); "*" rather than "!" so no tool treats it as locked
sed -i 's/^root:[^:]*:/root:*:/' "$ROOT/etc/shadow"
chown root:root "$ROOT"/usr/local/sbin/mt3600be-*; chmod 755 "$ROOT"/usr/local/sbin/mt3600be-*
chmod 755 "$ROOT"/etc/ppp/ip-up.d/*-mt3600be-* "$ROOT"/etc/ppp/ip-down.d/*-mt3600be-*
[ -x "$ROOT/usr/sbin/pppd" ] || { echo "rootfs is missing pppd (run add-debs-on-router.sh)"; exit 1; }
rm -f "$ROOT/etc/modprobe.d/cfg80211-regdom.conf"   # regdomain lives in /etc/mt3600be-webui/wifi.json (applied by mt3600be-wifi)

# ---------- 2b. WebUI (adapted from er2-debian) + LAN-only web shell (ttyd)
WEB=$W/scripts/webui
rm -rf "$ROOT/opt/mt3600be-webui"
mkdir -p "$ROOT/opt/mt3600be-webui/backend" "$ROOT/opt/mt3600be-webui/frontend/icons"
cp "$WEB"/backend/*.py "$ROOT/opt/mt3600be-webui/backend/"
cp "$WEB"/frontend/index.html "$WEB"/frontend/style.css "$WEB"/frontend/app.js "$ROOT/opt/mt3600be-webui/frontend/"
cp "$WEB"/frontend/icons/sprite.svg "$ROOT/opt/mt3600be-webui/frontend/icons/"
cp "$WEB"/LICENSE.er2-debian "$ROOT/opt/mt3600be-webui/"
mkdir -p "$ROOT/opt/mt3600be-webui/tests" && cp "$WEB"/tests/selftest.py "$ROOT/opt/mt3600be-webui/tests/"
cp "$WEB"/mt3600be-webui.service "$WEB"/mt3600be-shell.service "$WEB"/mt3600be-buttons.service "$ROOT/etc/systemd/system/"
mkdir -p "$ROOT/etc/systemd/system/multi-user.target.wants" "$ROOT/etc/systemd/system/timers.target.wants" "$ROOT/etc/systemd/system/sysinit.target.wants"
for u in mt3600be-webui mt3600be-shell mt3600be-wifi mt3600be-buttons nftables; do
  src=/etc/systemd/system/$u.service; [ "$u" = nftables ] && src=/usr/lib/systemd/system/nftables.service
  ln -sf "$src" "$ROOT/etc/systemd/system/multi-user.target.wants/$u.service"
done
ln -sf /etc/systemd/system/mt3600be-wifi-sta-check.timer "$ROOT/etc/systemd/system/timers.target.wants/"
ln -sf /etc/systemd/system/mt3600be-wifi-schedule.timer "$ROOT/etc/systemd/system/timers.target.wants/"
# WireGuard / UPnP / QR tools (add-debs-on-router.sh); Debian's miniupnpd unit stays off:
# it runs as mt3600be-upnp with a generated config. SQM / UPnP / DDNS are enabled by the WebUI.
for t in wg miniupnpd qrencode; do
  [ -e "$ROOT/usr/bin/$t" ] || [ -e "$ROOT/usr/sbin/$t" ] || { echo "rootfs is missing $t (run add-debs-on-router.sh)"; exit 1; }
done
rm -f "$ROOT/etc/systemd/system/multi-user.target.wants/miniupnpd.service"
ln -sf /dev/null "$ROOT/etc/systemd/system/miniupnpd.service"
ln -sf /etc/systemd/system/mt3600be-led-boot.service "$ROOT/etc/systemd/system/sysinit.target.wants/"
ln -sf /etc/systemd/system/mt3600be-wifi-watchdog.service "$ROOT/etc/systemd/system/multi-user.target.wants/"
# Wi-Fi AP/STA + GPIO tools (installed into debian-root by add-debs-on-router.sh); the
# distro units stay off: hostapd/wpa_supplicant run as mt3600be-hostapd@ / mt3600be-wpa
for t in gpiomon gpioget; do
  [ -e "$ROOT/usr/sbin/$t" ] || [ -e "$ROOT/usr/bin/$t" ] || { echo "rootfs is missing $t (run add-debs-on-router.sh)"; exit 1; }
done
ls "$ROOT"/usr/lib/aarch64-linux-gnu/libnl-route-3.so.200* >/dev/null || { echo "rootfs is missing libnl-route-3"; exit 1; }
# hostapd / wpa_supplicant 2.12.1 (Wi-Fi 7 EHT), built natively by build-hostapd-on-router.sh
for b in hostapd hostapd_cli wpa_supplicant wpa_cli; do
  [ -s "$W/extra-bin/$b" ] || { echo "missing $W/extra-bin/$b (run build-hostapd-on-router.sh)"; exit 1; }
  install -m 755 "$W/extra-bin/$b" "$ROOT/usr/local/sbin/$b"
done
ln -sf /dev/null "$ROOT/etc/systemd/system/hostapd.service"
ln -sf /dev/null "$ROOT/etc/systemd/system/wpa_supplicant.service"
rm -f "$ROOT/etc/systemd/system/multi-user.target.wants/hostapd.service" "$ROOT/etc/systemd/system/multi-user.target.wants/wpa_supplicant.service" "$ROOT/etc/systemd/system/dbus-fi.w1.wpa_supplicant1.service"
TTYD=$W/cache/ttyd.aarch64
mkdir -p "$W/cache"
[ -s "$TTYD" ] || curl -fsSL -o "$TTYD" https://github.com/tsl0922/ttyd/releases/download/1.7.7/ttyd.aarch64
echo "b38acadd89d1d396a0f5649aa52c539edbad07f4bc7348b27b4f4b7219dd4165  $TTYD" | sha256sum -c -
install -m 755 "$TTYD" "$ROOT/usr/local/bin/ttyd"
find "$ROOT/opt/mt3600be-webui" "$ROOT/etc/systemd/system/mt3600be-"* -type f -exec sed -i 's/\r$//' {} +
for t in python3 conntrack nft; do
  [ -e "$ROOT/usr/bin/$t" ] || [ -e "$ROOT/usr/sbin/$t" ] || { echo "rootfs is missing $t"; exit 1; }
done

# ---------- 3. Kernel modules (OpenWrt kmod packages built against this exact kernel)
MD="$ROOT/lib/modules/$KV"
rm -rf "$MD"; mkdir -p "$MD/kernel"
find "$KB" -path "*/ipkg-*/kmod-*/lib/modules/$KV/*.ko" -print0 | xargs -0 -I{} cp -f {} "$MD/kernel/"
cp "$KB/linux-$KV/modules.builtin" "$KB/linux-$KV/modules.builtin.modinfo" "$KB/linux-$KV/modules.order" "$MD/" 2>/dev/null || true
depmod -b "$ROOT" -F "$KB/linux-$KV/System.map" "$KV"
# OpenWrt kmods carry no alias info (CONFIG_MODULE_STRIPPED), so udev can't
# autoload them: load all at boot, like OpenWrt's /etc/modules.d does.
{ echo "# OpenWrt-built kmods have no alias info; load them all at boot."
  echo "# mt7996e (Wi-Fi) is loaded later by mt3600be-wifi.service behind a crash guard."
  ls "$MD/kernel" | sed 's/\.ko$//' | grep -vxE 'gpio-button-hotplug|mt7996e|sch_teql'; } > "$ROOT/etc/modules-load.d/openwrt-kmods.conf"
mkdir -p "$ROOT/etc/modprobe.d"; echo "options ifb numifbs=0" > "$ROOT/etc/modprobe.d/ifb.conf"
echo "modules: $(ls "$MD/kernel" | wc -l) files, $(du -sh "$MD" | cut -f1)"

# ---------- 4. Firmware (WiFi MT7990, 2.5G PHY, regdb built for this cfg80211)
mkdir -p "$ROOT/lib/firmware"
cp -a "$KB/../root-mediatek/lib/firmware/." "$ROOT/lib/firmware/"
# MT7990 firmware from the mt76 package built by update-wireless.sh (newer than root-mediatek)
MT76FW=$(ls -d "$KB"/mt76-*/ipkg-*/kmod-mt7990-firmware/lib/firmware/mediatek/mt7996 | tail -1)
cp -f "$MT76FW"/* "$ROOT/lib/firmware/mediatek/mt7996/"
[ "$(ls -d "$KB"/mt76-* | wc -l)" = 1 ] || { echo "more than one mt76 build dir in $KB - stale kmods"; exit 1; }

# ---------- 5. Kernel reference files
mkdir -p "$ROOT/boot"
cp "$KB/linux-$KV/.config" "$ROOT/boot/config-$KV"
cp "$KB/linux-$KV/System.map" "$ROOT/boot/System.map-$KV"
cp "$KB/image-mt7987a-glinet-gl-mt3600be.dtb" "$ROOT/boot/"

echo "rootfs raw size: $(du -sh "$ROOT" | cut -f1)"

# ---------- 6. Kernel FIT (OpenWrt-built: lzma(Image with embedded rescue initramfs) + dtb)
FIT=$(ls "$BIN"/openwrt-*-glinet_gl-mt3600be-initramfs-kernel.bin)
cp "$FIT" "$OUT/kernel.itb"

# ---------- 7. UBIFS image (LEB 253952, min I/O 4096, up to 1844 LEBs, zstd)
rm -f "$OUT/root.ubifs"
mkfs.ubifs -r "$ROOT" -m 4096 -e 253952 -c 1844 -x zstd -o "$OUT/root.ubifs"

# ---------- 8. sysupgrade tar (+ OpenWrt metadata so the board check passes)
T=$OUT/tar; rm -rf "$T"; D=$T/sysupgrade-glinet_gl-mt3600be; mkdir -p "$D"
printf 'BOARD=glinet_gl-mt3600be\nREVISION=debian13-%s\n' "$(date +%Y%m%d)" > "$D/CONTROL"
cp "$OUT/kernel.itb" "$D/kernel"
cp "$OUT/root.ubifs" "$D/root"
IMG=$OUT/debian13-mt3600be-sysupgrade.bin
(cd "$T" && tar --owner=0 --group=0 --numeric-owner -cf "$IMG" sysupgrade-glinet_gl-mt3600be)
cat > "$OUT/metadata.json" <<EOF
{"metadata_version":"1.1","compat_version":"1.0","supported_devices":["glinet,gl-mt3600be"],
 "version":{"dist":"Debian","version":"13","revision":"mt3600be-$(date +%Y%m%d)","target":"mediatek/filogic","board":"glinet_gl-mt3600be"}}
EOF
"$HOSTBIN/fwtool" -I "$OUT/metadata.json" "$IMG"
sha256sum "$IMG" | tee "$IMG.sha256"
ls -l "$OUT"
