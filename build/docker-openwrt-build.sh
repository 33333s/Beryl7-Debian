#!/bin/bash
# Runs inside debian:trixie container. Builds OpenWrt v25.12.6 for glinet_gl-mt3600be
# to obtain: patched linux-6.12 tree + config, toolchain, mac80211/mt76 kmods, firmware.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive FORCE_UNSAFE_CONFIGURE=1
apt-get update
apt-get install -y --no-install-recommends build-essential clang flex bison g++ gawk gcc-multilib \
  gettext git libncurses-dev libssl-dev python3 python3-setuptools python3-dev rsync swig unzip zlib1g-dev \
  file wget curl ca-certificates xz-utils zstd bzip2 patch perl time quilt libelf-dev \
  u-boot-tools mtd-utils mmdebstrap qemu-user-static binfmt-support device-tree-compiler bc cpio kmod lzma

cd /work
if [ ! -d openwrt ]; then
  git clone --depth 1 -b v25.12.6 https://github.com/openwrt/openwrt.git
fi
cd openwrt
# Overseas source servers are very slow from here: prefer TUNA mirrors.
python3 - <<'PY'
import json
p = "scripts/projectsmirrors.json"
d = json.load(open(p))
pre = {
  "@GNU": "https://mirrors.tuna.tsinghua.edu.cn/gnu",
  "@KERNEL": "https://mirrors.tuna.tsinghua.edu.cn/kernel",
  "@DEBIAN": "https://mirrors.tuna.tsinghua.edu.cn/debian",
  "@APACHE": "https://mirrors.tuna.tsinghua.edu.cn/apache",
  "@GNOME": "https://mirrors.tuna.tsinghua.edu.cn/gnome/sources",
  "@SAVANNAH": "https://mirrors.tuna.tsinghua.edu.cn/nongnu",
}
for k, v in pre.items():
    if v not in d[k]:
        d[k].insert(0, v)
json.dump(d, open(p, "w"), indent=1)
PY
git config --global http.postBuffer 524288000
for i in 1 2 3 4 5 6; do ./scripts/feeds update -a && break; echo "feeds retry $i"; sleep 15; done
./scripts/feeds install -a
cat > .config <<'EOF'
CONFIG_TARGET_mediatek=y
CONFIG_TARGET_mediatek_filogic=y
CONFIG_TARGET_MULTI_PROFILE=n
CONFIG_TARGET_mediatek_filogic_DEVICE_glinet_gl-mt3600be=y
CONFIG_ALL_KMODS=y
CONFIG_ALL_NONSHARED=n
CONFIG_KERNEL_CGROUPS=y
CONFIG_KERNEL_NAMESPACES=y
CONFIG_KERNEL_LXC_MISC=y
CONFIG_KERNEL_DEVTMPFS=y
CONFIG_KERNEL_SECCOMP=y
CONFIG_KERNEL_SECCOMP_FILTER=y
CONFIG_KERNEL_BPF_EVENTS=y
CONFIG_KERNEL_CGROUP_BPF=y
CONFIG_KERNEL_IKCONFIG=y
CONFIG_KERNEL_IKCONFIG_PROC=y
# CONFIG_GDB is not set
EOF
make defconfig
for i in 1 2 3 4; do make -j"$(nproc)" download && break; echo "download retry $i"; sleep 15; done
make -j"$(nproc)" world || make -j1 V=s world
echo BUILD_DONE
