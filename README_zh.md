# Beryl7-Debian

为 **GL.iNet Beryl 7（GL-MT3600BE，联发科 MT7987A + MT7990 Wi-Fi 7）** 打造的 **原生 Debian 13（Trixie）ARM64 + OpenWrt 6.12 内核 + PPE / Wi-Fi（WED）硬件卸载 + 自研 WebUI**。

[English](README.md) | 简体中文

> 本项目与 GL.iNet、联发科无关。刷机会替换原厂固件，风险自负。

---

## 截图

均为实机截图（截图时 WAN 正在以约 1.97 Gbit/s 下载，PPE 硬件卸载下 CPU 只有 6%）。地址、名称已打码。

| 总览（浅色） | 总览（深色） |
| --- | --- |
| ![总览浅色](docs/screenshots/dashboard-light.png) | ![总览深色](docs/screenshots/dashboard-dark.png) |

| 硬件加速（PPE + WED） | Wi-Fi 7 AP / STA | 网络（WAN / LAN / IPv6 / DHCP） |
| --- | --- | --- |
| ![硬件加速](docs/screenshots/accel-light.png) | ![无线](docs/screenshots/wifi-light.png) | ![网络](docs/screenshots/network-light.png) |

| VPN / 服务（WireGuard、SQM、UPnP、DDNS） | 防火墙（NAT1、端口转发、连接表） | CPU / 风扇 / LED |
| --- | --- | --- |
| ![服务](docs/screenshots/services-light.png) | ![防火墙](docs/screenshots/firewall-dark.png) | ![CPU](docs/screenshots/cpu-dark.png) |

---

## 为什么做这个

原厂固件是基于联发科 SDK 的 OpenWrt 分支（内核 6.6，闭源 `mt_wifi` 驱动）。本项目在路由器上跑**标准的 Debian 13 用户空间**（apt、systemd、Python 3），同时保留做路由器的关键部分：OpenWrt 的 `mediatek/filogic` 内核树、开源的 **mt76** Wi-Fi 7 驱动、硬件 NAT 引擎。路由功能全部原生实现（systemd-networkd、nftables、hostapd），由 WebUI 管理，不依赖 OpenWrt 用户空间，也不用容器。

## 硬件支持

| 部件 | 硬件 | 状态 |
| --- | --- | --- |
| **SoC / 内存** | 联发科 MT7987A（4× Cortex-A53，2.0 GHz）/ 4 GiB | 正常，可调频、看负载 |
| **闪存** | 512 MiB SPI-NAND（NMBM） | UBI：`kernel`（FIT）+ `rootfs`（UBIFS，zstd）。BL2 / FIP / Factory 一律不动 |
| **WAN 2.5GbE** | `eth0`，RTL8221B PHY | 正常，2500baseT |
| **LAN 2.5GbE** | `eth1`，内置 PHY | 正常，桥接进 `br-lan` |
| **PPE（硬件 NAT）** | MT7987 PPE ×2 | **默认硬件流卸载**（`flags offload`），所有接口自动加入 |
| **Wi-Fi 7** | MT7990（PCIe），2.4 + 5 GHz，2×2 | mt76 master + mac80211 backports 7.2，hostapd / wpa_supplicant 2.12.1（EHT）：AP、访客 AP、STA 上网 |
| **Wi-Fi 卸载（WED v3.1）** | MT7987 WED | **已移植**（内核 `mtk_wed` + mt76），默认开启，WebUI 可开关 |
| **USB 3.0** | xHCI | U 盘、USB 网卡 / 4G·5G 模块（走软件 flowtable） |
| **风扇 / 温度** | pwm-fan，SoC / PHY / 射频传感器 | 自动温控或手动 PWM |
| **按键 / LED** | 拨钮、Reset、白 / 蓝灯 | 拨钮动作可配，Reset 恢复默认设置，LED 触发器 |

未做：MLO、IPv6 中继模式、6 GHz（本机型没有 6 GHz 射频）。

## 实测性能

| 测试 | 速度 | 路由器 CPU（4 核合计） |
| --- | --- | --- |
| 有线 WAN → LAN，PPE 硬件卸载 | **约 1.97 Gbit/s**（平均 234 MB/s） | **6%** |
| 有线，软件 flowtable | 541 Mbit/s（早期测试，上级为千兆） | 8.4% |
| Wi-Fi 7 5 GHz 80 MHz 下载，开 WED | 83–96 MB/s | **2–3%** |
| 同上，关 WED | 78 MB/s | 19% |
| STA 上联（路由器当 Wi-Fi 客户端，160 MHz）→ LAN，开 WED | 166–193 MB/s | **2%** |
| 同上，关 WED | 179 MB/s | 25% |

## 功能

- **WebUI**：只用 Python 标准库，没有框架；浅色 / 深色主题；仅 LAN 可用的网页终端（ttyd）
- **网络**：WAN 可设为 `eth0` / `eth1` / 无（只靠无线中继）；DHCP、静态、PPPoE、VLAN、MTU、克隆 MAC；IPv6（DHCPv6-PD + RA）；静态分配、本地 DNS、自定义上游 DNS；终端列表可改名、一键固定 IP。危险改动**120 秒内不确认就自动回滚**
- **Wi-Fi**：2.4 / 5 GHz AP（WPA2 / WPA3 / 混合，Wi-Fi 7 或 6，20–160 MHz），访客 Wi-Fi（`br-guest`，隔离），STA 上网作为备用 WAN，发射功率、终端隔离、MAC 黑白名单、定时开关，以及针对 MT7990 固件 A-MPDU 停顿的看门狗
- **硬件卸载**：有线、Wi-Fi（WED）和 STA 流量都由 PPE 转发；USB 网卡和不支持 WED 的设备在同一个 flowtable 里自动走软件快速通道
- **防火墙**：nftables 区域、端口转发、过滤规则，**UDP 全锥形 NAT1**（原生 nftables 实现，不打内核补丁），SYN 限速、MSS 钳位、连接表查看
- **服务**：WireGuard 服务器（每个客户端独立密钥，导出 .conf 和二维码）和客户端（全局 / 分流），SQM（CAKE + IFB），UPnP / NAT-PMP / PCP（miniupnpd），DDNS（Cloudflare、阿里云、DNSPod、DuckDNS、dynv6、dyndns2、自定义），BBR
- **防护**：危险操作带崩溃标记、自动进安全模式；Wi-Fi 驱动带防护加载（失败先关 WED 重试，再不行才禁用 Wi-Fi）；systemd 接管硬件看门狗；带 telnet 的救援 initramfs；U-Boot 救援页保持可用
- **自检**：`webui/tests/selftest.py` 在设备上逐项测试所有功能，每项改动都会还原（263 项）

## 组成

```
U-Boot（原厂）──> FIT「kernel」卷：OpenWrt v25.12.6 Linux 6.12.112（mediatek/filogic）
                                  + 内嵌救援 initramfs（/upgrade 钩子、telnet）
               └─> UBIFS「rootfs」卷：Debian 13 arm64（debootstrap）
                                  + OpenWrt 编出的 kmod / 固件（同一次构建，vermagic 一致）
                                  + overlay（systemd 单元、加载脚本）+ WebUI
```

- `build/build-openwrt.sh`：在 OpenWrt v25.12.6 树里编内核、kmod、固件，内核配置补上 systemd 需要的选项（`build/kernel-debian.fragment`）
- `build/update-wireless.sh`：换上 mac80211 backports 7.2 + mt76 master，并打上 `build/patches/`（6.12 适配补丁，以及从 OpenWrt PR #26802 移植的 **MT7987 WED v3.1**）
- `build/build-rootfs-stage1.sh`：debootstrap 第一阶段；编译机没有 arm64 模拟，第二阶段和额外软件包都在路由器内存里原生运行（`stage2-on-router.sh`、`add-debs-on-router.sh`、`build-hostapd-on-router.sh`）
- `build/assemble.sh`：把所有东西合成 `out/debian13-mt3600be-sysupgrade.bin`，格式是 OpenWrt 的 sysupgrade tar（`CONTROL`、`kernel`、`root`）

脚本默认的工作目录是 x86-64 Ubuntu 编译机上的 `/home/y/mt3600be`（改各脚本开头的 `W` / `OW`）。完整开发日志见 `PLAN.md`。

## 刷机

> 出厂分区（BL2、FIP、存有 Wi-Fi 校准数据和 MAC 的 `Factory`）不会被写入。**刷机前请先备份全部 mtd 分区**（在原厂系统里 `cat /dev/mtdN`），`Factory` 一定要另存一份。

1. 从 [Releases](https://github.com/33333s/Beryl7-Debian/releases) 下载 `debian13-mt3600be-sysupgrade.bin`（或者自己编译）。
2. **从原厂固件刷**（基于 OpenWrt）：拷到 `/tmp` 后执行
   ```sh
   sysupgrade -n -F /tmp/debian13-mt3600be-sysupgrade.bin
   ```
   **从 Beryl7-Debian 升级**（全新安装，不保留任何配置）：
   ```sh
   mt3600be-sysupgrade /tmp/debian13-mt3600be-sysupgrade.bin -y
   ```
3. 网线接 LAN 口，打开 **http://192.168.26.1**，用 `root` / `debian` 登录，**马上改密码**（「系统」页）。新装系统 Wi-Fi 默认关闭，在「无线」页打开。
4. SSH：公开镜像里没有 SSH 公钥，root 也没有密码。可以在 WebUI 终端里把自己的公钥写进 `/root/.ssh/authorized_keys`，或者自己编译时放进 `build/overlay/root/.ssh/authorized_keys`。

**救砖**：按住 Reset 上电进入 U-Boot 救援页 `192.168.1.1`。它写不了约 130 MB 的 Debian 包：先刷 OpenWrt 的 `squashfs-sysupgrade.bin`（Releases 里也有），再在 OpenWrt 里 `sysupgrade -n` 刷 Debian。根分区挂不上时，救援 initramfs 会在 `192.168.26.1` 开 telnet。

## 致谢

- [OpenWrt](https://openwrt.org)：内核树、GL-MT3600BE 支持、mt76 / mac80211 打包
- [mt76](https://github.com/openwrt/mt76)，以及 OpenWrt PR #26802 里的 MT7987 WED v3.1（联发科 SDK 代码）
- [er2-debian](https://github.com/33333s/er2-debian)：本项目 WebUI 的来源
- [Debian](https://www.debian.org)、[hostapd / wpa_supplicant](https://w1.fi)、[ttyd](https://github.com/tsl0922/ttyd)、[Lucide](https://lucide.dev) 图标

## 许可证

本仓库的原创部分为 MIT；补丁沿用被修改代码的许可证（内核部分为 GPL-2.0），详见 [`LICENSE`](LICENSE) 和 [`NOTICE.md`](NOTICE.md)。
