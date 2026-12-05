# Beryl7-Debian

**Native Debian 13 (Trixie) ARM64 + OpenWrt 6.12 kernel + PPE & Wi-Fi (WED) hardware offload + custom WebUI** for the **GL.iNet Beryl 7 (GL-MT3600BE, MediaTek MT7987A + MT7990 Wi-Fi 7)**.

English | [简体中文](README_zh.md)

> Not affiliated with GL.iNet or MediaTek. Flashing replaces the stock firmware; you do it at your own risk.

---

## Screenshots

Taken from a real device (WAN downloading at ~1.97 Gbit/s with 6% CPU thanks to PPE offload). Addresses and names are masked.

| Dashboard (light) | Dashboard (dark) |
| --- | --- |
| ![Dashboard light](docs/screenshots/dashboard-light.png) | ![Dashboard dark](docs/screenshots/dashboard-dark.png) |

| Hardware offload (PPE + WED) | Wi-Fi 7 AP / STA | Network (WAN / LAN / IPv6 / DHCP) |
| --- | --- | --- |
| ![Accel](docs/screenshots/accel-light.png) | ![Wi-Fi](docs/screenshots/wifi-light.png) | ![Network](docs/screenshots/network-light.png) |

| VPN / services (WireGuard, SQM, UPnP, DDNS) | Firewall (NAT1, port forwards, conntrack) | CPU / fan / LEDs |
| --- | --- | --- |
| ![Services](docs/screenshots/services-light.png) | ![Firewall](docs/screenshots/firewall-dark.png) | ![CPU](docs/screenshots/cpu-dark.png) |

---

## Why

The stock firmware is an OpenWrt fork on the MediaTek SDK (kernel 6.6, closed `mt_wifi` driver). This project runs a **plain Debian 13 userland** (apt, systemd, Python 3) on the router while keeping what makes it a good router: the OpenWrt `mediatek/filogic` kernel tree, the open-source **mt76** Wi-Fi 7 driver, and the hardware NAT engine. Router features are implemented natively (systemd-networkd, nftables, hostapd) and managed by a WebUI, without OpenWrt's userland or a container.

## Hardware support

| Component | Hardware | Status |
| --- | --- | --- |
| **SoC / RAM** | MediaTek MT7987A (4× Cortex-A53, 2.0 GHz) / 4 GiB | Working, cpufreq governors, CPU stats |
| **Flash** | 512 MiB SPI-NAND (NMBM) | UBI: `kernel` (FIT) + `rootfs` (UBIFS, zstd). BL2 / FIP / Factory never touched |
| **WAN 2.5GbE** | `eth0`, RTL8221B PHY | Working, 2500baseT |
| **LAN 2.5GbE** | `eth1`, built-in PHY | Working, bridged into `br-lan` |
| **PPE (hardware NAT)** | MT7987 PPE ×2 | **HW flow offload by default** (`flags offload`), all ports auto-added |
| **Wi-Fi 7** | MT7990 (PCIe), 2.4 + 5 GHz, 2×2 | mt76 master + mac80211 backports 7.2, hostapd / wpa_supplicant 2.12.1 (EHT): AP, guest AP, STA uplink |
| **Wi-Fi offload (WED v3.1)** | MT7987 WED | **Ported** (kernel `mtk_wed` + mt76), on by default, WebUI switch |
| **USB 3.0** | xHCI | Storage, USB Ethernet / modems (software flowtable) |
| **Fan / thermal** | pwm-fan, SoC / PHY / radio sensors | Auto (thermal) or manual PWM |
| **Buttons / LEDs** | slide switch, reset, white / blue LEDs | Switch actions, reset = factory defaults, LED triggers |

Not done: MLO, IPv6 relay mode, 6 GHz (no 6 GHz radio on this model).

## Measured performance

| Test | Throughput | Router CPU (4 cores) |
| --- | --- | --- |
| Wired WAN → LAN, PPE hardware offload | **~1.97 Gbit/s** (234 MB/s avg) | **6%** |
| Wired, software flowtable | 541 Mbit/s (earlier, 1 GbE upstream) | 8.4% |
| Wi-Fi 7 5 GHz 80 MHz download, WED on | 83–96 MB/s | **2–3%** |
| Same, WED off | 78 MB/s | 19% |
| STA uplink (router as Wi-Fi client, 160 MHz) → LAN, WED on | 166–193 MB/s | **2%** |
| Same, WED off | 179 MB/s | 25% |

## Features

- **WebUI** (Python standard library only, no framework), light / dark theme, LAN-only web terminal (ttyd)
- **Network**: WAN on `eth0` / `eth1` / none (Wi-Fi uplink only); DHCP, static, PPPoE, VLAN, MTU, MAC clone; IPv6 with DHCPv6-PD and RA; static leases, local DNS, custom upstream DNS; client list with rename / pin IP. Risky changes **roll back automatically after 120 s** unless confirmed
- **Wi-Fi**: 2.4 / 5 GHz APs (WPA2 / WPA3 / mixed, Wi-Fi 7 or 6, 20–160 MHz), guest Wi-Fi on `br-guest` with isolation, STA uplink as backup WAN, tx power, client isolation, MAC allow / deny list, schedules, watchdog for an MT7990 firmware A-MPDU stall
- **Hardware offload**: PPE flow offload for wired, Wi-Fi (WED) and STA traffic; USB NICs and devices without WED fall back to the software fast path in the same flowtable
- **Firewall**: nftables zones, port forwards, rules, **NAT1 (full cone) for UDP** with stock nftables, SYN flood protection, MSS clamping, conntrack viewer
- **Services**: WireGuard server (per-client keys, .conf + QR) and client (full / split tunnel), SQM (CAKE + IFB), UPnP / NAT-PMP / PCP (miniupnpd), DDNS (Cloudflare, Aliyun, DNSPod, DuckDNS, dynv6, dyndns2, custom), BBR
- **Safety**: crash markers with automatic safe mode, guarded Wi-Fi driver load (falls back to no-WED, then no-Wi-Fi), hardware watchdog via systemd, rescue initramfs with telnet, U-Boot failsafe left intact
- **Self-test**: `webui/tests/selftest.py` exercises every feature on the device and restores each change (263 checks)

## How it is put together

```
U-Boot (stock) ──> FIT "kernel" volume: OpenWrt v25.12.6 Linux 6.12.112 (mediatek/filogic)
                                         + embedded rescue initramfs (/upgrade hook, telnet)
                └─> UBIFS "rootfs" volume: Debian 13 arm64 (debootstrap)
                                         + OpenWrt-built kmods / firmware (same build, same vermagic)
                                         + overlay (systemd units, loader scripts) + WebUI
```

- `build/build-openwrt.sh` builds the kernel, kmods and firmware in an OpenWrt v25.12.6 tree with a systemd-friendly kernel config (`build/kernel-debian.fragment`)
- `build/update-wireless.sh` swaps in mac80211 backports 7.2 + mt76 master and applies `build/patches/` (6.12 compatibility + the **MT7987 WED v3.1 port** from OpenWrt PR #26802)
- `build/build-rootfs-stage1.sh` runs debootstrap stage 1; stage 2 and extra packages run natively on the router in RAM (`stage2-on-router.sh`, `add-debs-on-router.sh`, `build-hostapd-on-router.sh`), since the build host has no arm64 emulation
- `build/assemble.sh` merges everything into `out/debian13-mt3600be-sysupgrade.bin`, an OpenWrt-style sysupgrade tar (`CONTROL`, `kernel`, `root`)

The scripts assume the work directory `/home/y/mt3600be` on an x86-64 Ubuntu build host (edit `W` / `OW` at the top of each script). `PLAN.md` is the full development log (Chinese).

## Flashing

> Factory partitions (BL2, FIP, `Factory` with Wi-Fi calibration and MACs) are never written. **Back up all mtd partitions first** (`cat /dev/mtdN` from the stock shell) and keep `Factory` safe.

1. Download `debian13-mt3600be-sysupgrade.bin` from [Releases](https://github.com/33333s/Beryl7-Debian/releases) (or build it).
2. **From the stock firmware** (OpenWrt-based): copy it to `/tmp` and run
   ```sh
   sysupgrade -n -F /tmp/debian13-mt3600be-sysupgrade.bin
   ```
   **From Beryl7-Debian** (upgrades are clean installs; nothing is kept):
   ```sh
   mt3600be-sysupgrade /tmp/debian13-mt3600be-sysupgrade.bin -y
   ```
3. Connect to the LAN port, open **http://192.168.26.1**, log in as `root` / `debian`, and **change the password** (System page). Wi-Fi is off on a fresh install; enable it on the Wi-Fi page.
4. SSH: the public image has no SSH key and root has no password. Use the WebUI terminal to add your key to `/root/.ssh/authorized_keys`, or build your own image with `build/overlay/root/.ssh/authorized_keys`.

**Recovery**: hold reset while powering on to reach the U-Boot web failsafe at `192.168.1.1`. It cannot write the ~130 MB Debian image directly: flash the OpenWrt `squashfs-sysupgrade.bin` (also in Releases) first, then `sysupgrade -n` the Debian image from OpenWrt. If the rootfs fails to mount, the rescue initramfs starts telnet on `192.168.26.1`.

## Credits

- [OpenWrt](https://openwrt.org) — kernel tree, GL-MT3600BE support, mt76 / mac80211 packaging
- [mt76](https://github.com/openwrt/mt76) and the MT7987 WED v3.1 work in OpenWrt PR #26802 (MediaTek SDK)
- [er2-debian](https://github.com/33333s/er2-debian) — the WebUI this one is adapted from
- [Debian](https://www.debian.org), [hostapd / wpa_supplicant](https://w1.fi), [ttyd](https://github.com/tsl0922/ttyd), [Lucide](https://lucide.dev) icons

## License

MIT for the original work in this repository; patches carry the license of the code they modify (GPL-2.0 for the kernel); see [`LICENSE`](LICENSE) and [`NOTICE.md`](NOTICE.md).
