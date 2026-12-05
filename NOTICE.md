# Third-party notices

- The MIT License in `LICENSE` covers the original work in this repository: the build
  scripts (`build/`), the rootfs overlay (`build/overlay/`), the rescue
  initramfs (`build/initramfs/`) and the WebUI (`webui/`).
- The WebUI is adapted from er2-debian (https://github.com/33333s/er2-debian),
  MIT License; its notice is kept in `webui/LICENSE.er2-debian`.
- Patches in `build/patches/` modify third-party code and are distributed under
  the license of the code they patch:
  - `980-*` (Linux `drivers/net/ethernet/mediatek/mtk_wed*`): GPL-2.0-only,
    ported from OpenWrt pull request #26802 (MediaTek SDK code).
  - `990-*`, `991-*`, `995-*` (mt76 Wi-Fi driver) and `999-*` (mac80211
    backports): the license of the respective upstream project
    (mt76: mostly BSD-3-Clause-Clear, a few files ISC / GPL-2.0, see each
    file's SPDX header; mac80211: GPL-2.0-only).
- Bundled SVG icons (`webui/frontend/icons/`) are from Lucide
  (https://lucide.dev), ISC License.
- Built images contain Debian packages, the Linux kernel and OpenWrt-built
  kernel modules and firmware, each under its own license (Debian: see
  `/usr/share/doc/*/copyright` in the image). MediaTek Wi-Fi and PHY firmware
  blobs are redistributable binaries from linux-firmware / OpenWrt.
- ttyd (https://github.com/tsl0922/ttyd, MIT License) is downloaded at build
  time and included in the image.
