#!/bin/bash
# Replace the Wi-Fi stack of the OpenWrt v25.12.6 tree (kernel 6.12.112) with
#   - mac80211 = backports v7.2 from OpenWrt main (2026-12-03)
#   - mt76     = mt76 master 10be1829 (2026-11-27), newer MT7990 firmware included
# plus three small compatibility patches for the 6.12 kernel (build/patches/):
#   999 mac80211: drop the DEV_PATH_IEEE80211 forward path (needs a v7.3 kernel backport)
#   990 mt7996:   stub the WED flow flush/idle hooks missing from the 6.12 WED API
#   991 mt7996:   4-arg ppe_check, no flow_prio callback (6.12 WED API)
# and the MT7987 WED v3.1 port (Wi-Fi hardware offload, openwrt PR #26802):
#   980 kernel mtk_wed: MT7987 WED v3.1 (no WO MCU) -> target/linux/mediatek/patches-6.12
#   995 mt7996:         MT7987 WED v3.1 / RRO 3.1, SER fixes (mt7996e wed_enable=1)
# Reason: the 25.12 mt76 (2026-03-19) had a number of MT7990 fixes missing; newer mt76
# needs the newer mac80211. Run on the build host (y@ubuntu), then rebuild the packages:
#   make package/kernel/mac80211/compile package/kernel/mt76/compile -j16
# assemble.sh picks the .ko files and the MT7990 firmware from build_dir.
set -euo pipefail
OW=/home/y/mt3600be/openwrt
P=/home/y/mt3600be/scripts/patches
MAIN=/tmp/owmain
MT76_REV=10be1829783cff271f5e81111258387a72b5192b
MT76_DATE=2026-11-27

[ -d "$MAIN/package/kernel/mac80211" ] || {
	rm -rf "$MAIN"
	git clone -q --depth 1 --filter=blob:none --sparse https://github.com/openwrt/openwrt.git "$MAIN"
	git -C "$MAIN" sparse-checkout set package/kernel/mac80211 package/kernel/mt76
}
cd "$OW"
make package/kernel/mt76/clean package/kernel/mac80211/clean >/dev/null 2>&1 || true
rm -rf package/kernel/mac80211 package/kernel/mt76
cp -a "$MAIN/package/kernel/mac80211" "$MAIN/package/kernel/mt76" package/kernel/
sed -i "s/^PKG_SOURCE_DATE:=.*/PKG_SOURCE_DATE:=$MT76_DATE/; s/^PKG_SOURCE_VERSION:=.*/PKG_SOURCE_VERSION:=$MT76_REV/; s/^PKG_MIRROR_HASH:=.*/PKG_MIRROR_HASH:=skip/" package/kernel/mt76/Makefile
rm -f package/kernel/mt76/patches/*.patch          # main's two patches are upstream in this mt76
cp "$P"/990-*.patch "$P"/991-*.patch "$P"/995-*.patch package/kernel/mt76/patches/
cp "$P"/980-*.patch target/linux/mediatek/patches-6.12/
cp "$P"/999-*.patch package/kernel/mac80211/patches/subsys/
make defconfig >/dev/null
echo "wireless stack replaced; now: make package/kernel/mac80211/compile package/kernel/mt76/compile -j16"
