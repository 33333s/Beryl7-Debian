# GL-MT3600BE → Debian 13 (6.12 LTS) + LXC OpenWrt 25.12 计划

## ✅ 2026-12-05 更新 9：开源到 GitHub，修掉共用的 SSH 主机密钥

- 仓库：https://github.com/33333s/Beryl7-Debian（public，MIT；补丁沿用被改代码的许可证，见 `LICENSE`），中英文 README（`README.md` / `README_zh.md`），实机截图在 `docs/screenshots/`
  - 截图做法：在路由器上用自检同款脚本抓各页 API 数据（抓时正在跑下载），在电脑上脱敏（Wi-Fi 密码、SSID、MAC、IPv6、公网 IP），再用本地只读 mock + 原版前端在 headless Chrome 里渲染，全程没有在浏览器里输入密码
  - 不进仓库（`.gitignore`）：`backup/`（Factory 含校准数据和 MAC）、`out/`、自己的 SSH 公钥 `build/overlay/root/.ssh/authorized_keys`、第三方 docx/ipk
- Release `v2026.12.05`：公开镜像（不含 SSH 公钥，由 `~/mt3600be/build-public.sh` 打包，产物在编译机 `out/release/`）+ 救砖用的 OpenWrt squashfs
- **修复：所有设备共用同一套 SSH 主机密钥和 D-Bus machine-id**（都是 10 月建 rootfs 时生成后打进镜像的）。Debian 的 `sshd-keygen.service` 只在 first boot 运行，而空的 machine-id 不算 first boot，所以从没重新生成过
  - `assemble.sh` 删掉 `etc/ssh/ssh_host_*`，`var/lib/dbus/machine-id` 改成指向 `/etc/machine-id` 的软链接
  - overlay 加 `sshd-keygen.service.d/10-every-boot.conf`，清掉 ConditionFirstBoot，每次开机跑 `ssh-keygen -A`（只补缺的）
  - 刷机实测：开机生成新的主机密钥和 machine-id，重启后不变；恢复原配置后自检 263/263
- `assemble.sh`：没有 `authorized_keys` 时照常打包（镜像里不能 SSH 登录，用 WebUI 终端）
- 当前私有刷机包（带自己的公钥）：`out/debian13-mt3600be-sysupgrade.bin`，sha256 `5f69534c…3dfc79`，设备上正在跑

## ✅ 2026-12-05 更新 8：Wi-Fi 硬件卸载（MT7987 WED v3.1）已移植，默认开启

- 没有反编译原厂固件。移植的是 MediaTek SDK 代码的公开移植版 openwrt/openwrt PR #26802（在 GL-VB7200BE/VB3600BE 上测过）：
  - `build/patches/980-mt3600be-mtk_wed-mt7987-wed-v3.1.patch`：内核 mtk_wed，MT7987 WED v3.1（没有 WO MCU，RRO 3.1），从 6.18 手工移植到 6.12
  - `build/patches/995-mt3600be-mt7996-mt7987-wed-v3.1.patch`：mt76 的 110/111/112/114 合并成一个补丁，适配 mt76 master 加上我们的 990/991
  - `update-wireless.sh` 会把 980 放进 `target/linux/mediatek/patches-6.12/`，995 放进 `package/kernel/mt76/patches/`
- 实测（PC Wi-Fi 7 网卡，5G 80 MHz，速率 1441 Mbps，从 USTC 镜像下载）：

  | | 下载速度 | 路由器 CPU（4 核合计） |
  |---|---|---|
  | WED 关（软件 flowtable） | 78 MB/s | 19% |
  | WED 开 | 83–96 MB/s | 2–3% |

  - PPE 条目的目的端口 = 8（WDMA0），conntrack 显示 `[HW_OFFLOAD]`，wl5g 的网卡计数保持 0（数据包不经过 mac80211）
  - 一次连续 4 GB 下载没有出错
  - 上传方向（WED RX / RRO 3.1）能正常绑定 PPE；宽带上行只有约 0.35 MB/s，没法做高速压测
- 加载器 `mt3600be-wifi`：
  - 默认 `wed_enable=1`；存在 `/etc/mt3600be-webui/wifi-wed-off` 时关闭
  - 开了 WED 的那次加载如果卡住，下次开机自动关 WED 重试（`/var/lib/mt3600be/wed-failed`），不会直接禁用整个 Wi-Fi
  - `mt3600be-wifi reload` 会先卸载驱动再加载
- WebUI「硬件加速」页新增「Wi-Fi 硬件加速 (WED)」开关；切换时重新加载无线驱动，Wi-Fi 断开约 30 秒
- 顺带修掉的老问题：
  - **开机约 5 秒没有防火墙**：Wi-Fi 在线时保存过防火墙，`/etc/nftables.conf` 的 flowtable 就会写进 wlX，开机时设备不存在，整个规则集加载失败。现在开机版只放 eth0/eth1，其余接口靠热插拔同步加进去
  - **wl5g 偶尔拿到和 wl2g 一样的 MAC**（`Name not unique on network`，5G AP 起不来）：加载器和 WebUI 两个进程同时 apply。现在用 `/run/mt3600be/wifi-apply.lock` 文件锁串行化，`_ensure_iface` 发现 MAC 不对时会自动纠正
  - **开机时 AP 晚约 50 秒才起来**：hostapd@/wpa 单元写了 `After=mt3600be-wifi.service`，而启动它们的正是这个加载器。已去掉
  - **WebUI 启动后 60 秒内重启会进安全模式**（hw 被悄悄降成 sw）：现在 SIGTERM 时清掉保护标记
  - apply 耗时改用单调时钟计算（开机第一次 NTP 对时会让时钟跳变）
- 自检 264/264（新增 WED 开关、开机规则集、开机 AP 耗时等检查）
- 2026-12-05 刷机实测：全新安装开机无失败单元，WED v3.1 挂载，硬件卸载默认开。自检发现：首次 NTP 对时把时钟从 4 月跳到 12 月，WebUI 登录会话按墙钟计算过期，被判过期（实际用户首登后也会被踢）。已改为单调时钟：会话过期、网络回滚倒计时（加 boot_id）、STA 连接等待、流量速率采样；自检的 cookie 也不再按墙钟过期。手动把时钟 ±30 天跳变，会话仍有效。恢复原配置后自检 263/263
- 刷机包已重新打（含上述修复）：`out/debian13-mt3600be-sysupgrade.bin`，sha256 `6d4684f1…2c4dc4`，电脑和构建机各一份，rootfs 内文件已与源码核对；设备当前运行的就是同样的文件

## ✅ 2026-12-04 更新 7：默认硬件卸载，全部接口自动加入卸载

- 默认 `ppe_offload_mode=hw`，并新增 `ppe_auto=true`：flowtable 自动包含 eth0、eth1、所有 Wi-Fi 接口和 USB 网卡
  - 后来出现的接口（hostapd 建的 BSS、USB 热插拔）由 udev 规则 `90-mt3600be-flowtable.rules` 触发 `mt3600be-ft-sync.service` 加进去（`firewall_mgr.py sync-ft`）
  - 开 SQM 时仍自动降为软件卸载
  - 开机时 nftables 先只加载软件版，硬件卸载由 WebUI 在崩溃防护下打开（和以前一样）
- 同一个 flowtable 里可以混有硬件不支持的设备（已实测）：PPE 不支持的流（USB 网卡、没有 WED 的 Wi-Fi）自动走软件快速通道
- 硬件卸载下 eth0/eth1 的流量计数准确：mtk_eth 的统计读的是硬件 MIB，实测和下载字节数一致
- **Wi-Fi WED（硬件卸载）做不了**
  - `mt7996e wed_enable=1` 加载时报 `failed to attach wed device`
  - OpenWrt 25.12 和主线（2026-12-04，内核 6.18）都没有 MT7987 的 WED 代码；设备树里 wed0 节点没有保留内存，也没有 MT7987 的 WO 固件
  - 只有 MediaTek 闭源 SDK（GL 原厂固件）支持
- **USB 网卡**：PPE 硬件只认 MediaTek 以太网和 WED，USB 只能走软件 flowtable
- `kmod-sched` 里的 `sch_teql` 不在开机时加载（它会多出一个 teql0 接口）

## ✅ 2026-12-04 更新 6：BBR 和 NAT1（全锥形）

- **BBR**
  - OpenWrt 配置里加了 `kmod-tcp-bbr` 和 `kmod-sched`（含 `sch_fq`），`build-openwrt.sh` 同步加上了
  - 内核模块的 vermagic 没变，现有内核直接能加载
  - WebUI「硬件加速 → 内核转发」可选拥塞控制（bbr / cubic / reno），写进 `/etc/sysctl.d/99-mt3600be-webui.conf`
  - 只影响路由器自己收发的 TCP，转发流量不受影响
- **NAT1 全锥形（仅 UDP）**
  - 没打内核补丁，也没改 nftables，用的是原生 nftables 的动态 map `ip mt_nat fullcone`（外部端口 → 局域网 IP . 端口，超时 30 分钟）
    - 在 srcnat 之后挂一条 filter 链，新的 UDP 流做了 SNAT 时，先 delete 再 add 记录映射：同一端口被别的主机重新用上时，映射会被覆盖
    - prerouting 里，端口转发规则之后，WAN 发来的 UDP 按这个 map 做 DNAT；DHCP 客户端端口（68、546）和路由器自己的服务端口（如 WireGuard 51820）排除在外
    - 防火墙页可选 NAT 类型，并能看到当前的映射
  - 已知限制：两台局域网主机用同一个源端口时，后建的连接会接管映射；流量走 flowtable 卸载后不刷新超时，所以超时设得长
  - 已实测：用 netns 模拟两个外网主机。NAT3 下第三方发来的包被丢弃，NAT1 下能送到局域网主机；外部端口保持不变；旧映射会被接管

## ✅ 2026-12-04 更新 5：第二批功能（WireGuard、SQM、UPnP、DDNS、无线增强）

- 新增 Debian 包（`add-debs-on-router.sh`）：wireguard-tools、miniupnpd + miniupnpd-nftables（Debian 自带的 miniupnpd.service 已屏蔽）、qrencode（生成 WireGuard 二维码）。WebUI 新增「VPN / 服务」页，接口是 `/api/services`
- **WireGuard**（`wg_mgr.py`，配置在 `wireguard.json`，权限 0600；由 systemd-networkd 创建 wg0 和 wgc0）
  - 服务器 wg0：路由器为每个客户端生成密钥和预共享密钥，可导出 .conf 和二维码；wg0 按 LAN 对待，监听端口在 WAN 上放行
  - 客户端 wgc0：可粘贴 wg-quick 配置导入；按 WAN 对待（做 masquerade，拒绝入站）
    - AllowedIPs 含 0.0.0.0/0 时：LAN 的 IPv4 走隧道（策略路由表 51820，加 `suppress_prefixlength 0`），路由器自己的流量仍走 WAN
    - 否则只路由 AllowedIPs 里的网段
  - 已实测：用 netns 模拟远端，服务器和客户端两个方向都通（含连到 LAN 地址、全局模式的路由选择）
- **SQM**（`sqm_mgr.py`，服务 `mt3600be-sqm`）
  - WAN 出口挂 CAKE，入口经 IFB（`ifb-wan`）再挂一个 CAKE；可选链路类型和 diffserv
  - 启用时防火墙把 PPE 硬件卸载降成软件 flowtable（软件 flowtable 仍经过 qdisc）
  - PPPoE 重拨（ip-up 钩子 `60-mt3600be-services`）或网口变化（net_mgr）后会重新挂上
- **UPnP / NAT-PMP / PCP**（`upnp_mgr.py`，服务 `mt3600be-upnp`）
  - 规则写进 `inet mt_fw upnp_forward` 链和 `inet mt_upnp_nat` 表
  - 每次重载防火墙都会重启 miniupnpd，它从 `/run/mt3600be/upnp.leases` 恢复已有映射
  - 已实测：NAT-PMP 映射、SSDP 发现、重载防火墙后映射还在、一键清除
- **DDNS**（`ddns_mgr.py`，纯 Python 实现，`mt3600be-ddns.timer` 每 5 分钟跑一次）
  - 支持 Cloudflare、阿里云、DNSPod、DuckDNS、dynv6、dyndns2、自定义 URL
  - 公网 IP 从 ddnspod、ident.me、icanhazip 查，国内可访问
  - 地址变化，或距上次成功超过 24 小时，才提交
  - 阿里云签名对上了官方文档里的示例；真实服务商因为没有账号没法实测，只测了自定义 URL
- **无线增强**（`wifi_mgr.py`）
  - 每个频段可设发射功率
  - 终端隔离：同一 BSS 内用 `ap_isolate`，跨频段在网桥层用 nft 规则（`table bridge mt_br`）挡住
  - MAC 黑名单 / 白名单（主网络和访客网络都生效），终端列表里可一键拉黑（不重启 AP）
  - 定时关闭 AP（`mt3600be-wifi-schedule.timer`）
- **修复**：访客网络之前只有 `ap_isolate`，2.4G 和 5G 的访客之间能经网桥互通，现在也用网桥规则隔离了
- 防火墙新增几个由各服务自己维护的键：`vpn_ifaces`、`extra_wan_ifaces`、`service_ports`、`upnp`、`sqm_active`、`bridge_isolate`。WebUI 启动时会按各服务的配置重新同步这些键，所以 Reset 键清掉 firewall.json 之后状态也一致
- 自测新增 61 项（共 237 项）

## ✅ 2026-12-04 更新 4：OpenWrt 式网络功能（不再做 OpenWrt LXC 容器）

- 新增 `backend/net_mgr.py`：配置统一存在 `/etc/mt3600be-webui/network.json`，由它生成 systemd-networkd 配置、pppd peer、resolved drop-in、/etc/hosts 托管段和防火墙区域
  - **网口角色**：WAN 口可选 eth0（默认）、eth1（与 LAN 互换），或者「无」（两个口都做 LAN，只靠无线中继上网）。切换带 120 秒自动回滚，三种模式和自动回滚都实测过
  - **WAN**：DHCP、静态 IP、PPPoE 拨号（Debian 的 ppp 2.5.2，服务 `mt3600be-pppoe`；DNS 由 ip-up 钩子交给 resolved；networkd 设置 `ManageForeignRoutes=no`），可加 VLAN、MTU、克隆 MAC
    - PPPoE 用 netns 里的 rp-pppoe 服务器端到端实测：CHAP 认证、带引号的密码、IPv4、IPv6CP、DNS 都通过
    - VLAN 和克隆 MAC 在真实 WAN 上实测
  - **IPv6**：WAN 用 DHCPv6 申请前缀委派，LAN 和访客网络各分一个子网（SubnetId 0/1）并发 RA；防火墙按 OpenWrt 默认放行必要的 ICMPv6
    - 注意：上级是普通家用路由器时一般拿不到前缀委派（这台的上级 192.168.3.1 就只给了 /64），这时只有路由器本身有 IPv6；光猫桥接 + PPPoE 一般会委派 /60
  - **DHCP**：静态地址分配（可带主机名）、租期设置、终端列表（DHCP 租约、邻居表、Wi-Fi 终端合并，支持改名和一键固定 IP）
  - **DNS**：可自定义上游（覆盖 WAN 下发的）、本地域名后缀（通过 DHCP option 15 下发）、本地解析条目（由 resolved 读取 /etc/hosts）
  - **访客 Wi-Fi**：
    - hostapd 多 BSS（`wl2g-guest`/`wl5g-guest`），接入 `br-guest`，默认网段 192.168.27.0/24
    - 开启 `ap_isolate`；防火墙只允许访问路由器的 DHCP/DNS，以及访问外网
    - 已实测：802.11be 连接正常，能上外网，访问路由器管理页和 SSH 都被拦
- Reset 键改为调用 `net_mgr.reset_defaults()`：恢复默认网口角色、WAN 用 DHCP、LAN 回到 26.1
- 自测项新增网络部分（非法输入拦截、静态分配、本地 DNS、访客网络、PPPoE 渲染、防火墙区域）。在刷入的新系统上 176/176 全过。刷机包 sha256 `24b49e41…`（和设备上正在跑的 `adbeb6c9…` 只差一处自测脚本修正）

## ✅ 2026-12-04 更新 3：Wi-Fi 7（EHT）+ 无线驱动栈升级

- **hostapd / wpa_supplicant 2.12.1**：由 `build/build-hostapd-on-router.sh` 在路由器内存 chroot 里原生编译（开启 CONFIG_IEEE80211BE），装到 `/usr/local/sbin`；Debian 的 2.10 已从 debian-root 卸载
- **无线驱动栈换成新版**：mac80211 用 backports v7.2（来自 OpenWrt main），mt76 用 master 10be1829（2026-11-27），并带新版 MT7990 固件（WM 20260720）。为适配 6.12 内核加了 3 个小补丁（`build/patches/`），步骤见 `build/update-wireless.sh`。代价：WED 的 flow flush/idle 钩子和 DEV_PATH_IEEE80211 被打桩，只影响 Wi-Fi 流量的硬件卸载，本来也没开
- WebUI 每个频段都可以选 Wi-Fi 7 或 Wi-Fi 6（默认 Wi-Fi 7）；5G 默认 80 MHz，160 MHz 需要等 60 秒雷达检测
- 实测（电脑 RTL8922AE）：802.11be、WPA3-H2E，链路速率 1297 Mbps（EHT-MCS12，4K-QAM，80 MHz 2×2），下载 85–95 MB/s（约 700–760 Mbps）
- **已查明的固件问题**：客户端做节能或离信道漫游扫描之后、或者重新关联之后，MT7990 固件有时会停掉对该终端的 A-MPDU 聚合（每个 PPDU 只发 1 个 MPDU，约 70 Mbps，显示速率 6 Mbps），要等终端下一次节能周期（约 30 秒）才会恢复
  - 排除过的方向：mac80211 的 BA 会话、速率表、波束成形、OMI、ATF、TWT，以及 hostapd 2.10/2.12、新旧驱动、Wi-Fi 6/7（这些情况下都会出现）
  - 关掉网卡的漫游扫描后不再出现
  - 有效办法：由 AP 主动给该终端发几个 ping，可立即恢复
  - 已做成 `mt3600be-wifi-watchdog`：每 2 秒检查一次，发现 HT/HE/EHT 终端以 legacy 速率在传大流量，就发 5 个 ping。启用后反复重关联压测全部满速
- 自测 148/148（刷入的新包、全新系统）。刷机包 sha256 `80170533…`
- 新刷的系统里 Wi-Fi 默认关闭，在 WebUI 打开

## ✅ 2026-12-04 更新 2：Wi-Fi AP/STA、拨钮/Reset、LED、硬件卸载实测

- **LAN 改为网桥 `br-lan`**（eth1 + wl2g + wl5g），地址/DHCP 在 br-lan 上。网桥不设 MAC，内核取最小的端口 MAC（= eth1），所以 LAN 的 MAC 和 IPv6 link-local（fe80::9683:c4ff:fec9:bc2b）都和以前一样。防火墙的 LAN 集合是 `{br-lan, eth1}`，WAN 集合是 `{eth0, wlsta0}`
- **Wi-Fi**：hostapd 2.10 + wpa_supplicant + gpiod（Debian trixie 的 deb，由 `build/add-debs-on-router.sh` 在路由器内存里装进 debian-root）。WebUI 的「无线」页可以配置：
  - 2.4G / 5G 两个 AP：SSID（支持中文）、WPA2/WPA3/混合/无加密、信道（2.4G 可选自动 ACS）、频宽 20–160、隐藏 SSID；带客户端列表
  - STA 上网：扫描后选择上级 Wi-Fi，作为第二个 WAN（metric 600，网口优先）
  - 所有配置都在 `/etc/mt3600be-webui/wifi.json`，由 `backend/wifi_mgr.py` 生成到 `/run/mt3600be/`，服务为 `mt3600be-hostapd@{2g,5g}` / `mt3600be-wpa`
  - 限制：MT7990 是一个 wiphy，每个频段只能用一个信道，所以 STA 连上后同频段的 AP 会跟随 STA 的信道；hostapd 2.10 只支持到 Wi-Fi 6（不支持 EHT/MLO）
  - 实测（用电脑的 RTL8922AE 连）：5G 是 WPA3-H2E、802.11ax、80 MHz，链路速率 1201 Mbps，下载约 490 Mbps；2.4G 是 HE20，链路速率 286 Mbps，下载约 75 Mbps（信道 1 拥挤）
- **拨钮 / Reset**：`mt3600be-buttons` 用 gpiomon 监听 gpiochip0 的 line 3（拨钮）和 line 4（reset）。注意：OpenWrt 的 gpio-button-hotplug 在 Debian 上收不到事件，pinctrl 也不支持 debounce（gpiomon 不能加 `-p`）
  - 拨钮动作可选：无 / 关 Wi-Fi / 关灯，可反向
  - Reset 长按 5 秒以上松开：恢复 LAN 26.1 和 DHCP、WebUI 密码改回 debian、防火墙恢复默认，然后重启
- **LED**：开机时白灯亮（`mt3600be-led-boot`），WebUI 起来后改为蓝灯常亮（led-running）
- **硬件卸载实测**（WAN 2.5G 接上级，下载 USTC 镜像）：
  - 软件卸载：541 Mbps，CPU 8.4%，conntrack 显示 `[OFFLOAD]`
  - 硬件卸载：939 Mbps（应该已经跑满上级带宽），CPU 1.1%，conntrack 显示 `[HW_OFFLOAD]`，ppe0 和 ppe1 都有 BND 条目
  - 默认仍是软件卸载，需要时在 WebUI 打开
- 自测 146/146（新刷入的干净系统上实测），项目：Wi-Fi 非法输入、AP 起停、桥接、STA 失败处理、拨钮配置、网桥检查

## ✅ 2026-12-04 更新：WebUI 已打进刷机包，全功能自测 113/113

- 刷机包 `out/debian13-mt3600be-sysupgrade.bin`（sha256 `7547ef70…`，2026-12-04 含 Wi-Fi/拨钮），内含 WebUI（http://192.168.26.1，默认 root/debian，请修改）、ttyd 终端（仅 LAN，:7681）、python3/conntrack
- Debian 内升级：`mt3600be-sysupgrade <包> [-y]`（先写内核卷，再由 initramfs 升级钩子从内存写根分区；会自动删掉 `rootfs_data` 并扩容 `rootfs`），已实测
- 自测：`MT_PW=<密码> MT_LAN_ROLLBACK_TEST=1 python3 /opt/mt3600be-webui/tests/selftest.py`（每项改动都会还原）
- 防护：LAN 改地址 120 秒内不确认就自动回滚；地址、DNS、路由用 ipaddress 严格校验；开机时 nftables 只加载软件卸载，硬件卸载由 WebUI 开机后实时打开；危险操作带防崩溃标记（下次开机自动进安全模式）；Wi-Fi 驱动在网络起来后由 `mt3600be-wifi` 加载，并带防护；systemd 接管硬件看门狗；hung_task_panic
- 冷启动（断电上电）已实测：约 21 秒可 SSH，75 秒时 `systemctl is-system-running` = running，无失败服务，Wi-Fi 驱动已加载，防崩溃标记已清除
- 已知：CPU 不支持热插拔（核心开关只读）；pwm-fan 的 `pwm1_enable=0` 是关风扇，全速要设 `pwm1=255`
- 教训：之前的三次"卡死"其实都是测试把 LAN 改成 999.1.1.1，而后端没拦住。设备 IPv4 失联时，先试 `ssh root@fe80::9683:c4ff:fec9:bc2b%<网卡号>`
- 恢复路径：U-Boot 救援页（按住 reset 上电）不能直接刷 114MB+ 的 Debian 包（写入失败），要先刷 `out/openwrt-…-squashfs-sysupgrade.bin` 过渡，再在 OpenWrt 里 `sysupgrade -n` 刷 Debian

## 2026-12-03：Debian 13 已刷入并运行

- 登录：`ssh -i ~/.ssh/mt3600be_ed25519 root@192.168.26.1`（只能用密钥登录，root 没有密码）
- 内核 6.12.112（OpenWrt v25.12.6 mediatek/filogic 补丁树）+ 嵌入式救援 initramfs
- 根分区 UBIFS 411M，已用 98M，剩 313M；启动约 15–20 秒
- LAN `eth1` 192.168.26.1/24，带 DHCP（.100–.249）、NAT、DNS（resolved）；WAN `eth0` DHCP（**还没插线测试**）
- WiFi MT7990（PCI 0x7993）走 mt76/mt7996e，2.4G + 5G 都带 EHT；**还没配 AP**（留给 OpenWrt 容器）
- 风扇 pwm-fan 正常，USB 2.0/3.0 正常
- OpenWrt 编出来的 kmod 没有 alias 信息，改为在 `/etc/modules-load.d/openwrt-kmods.conf` 里开机全部加载
- 救援：在根目录建 `/rescue` 文件或根分区挂不上 → `telnet 192.168.26.1`；最后防线是 U-Boot failsafe 192.168.1.1
- 构建：编译机 `ubuntu:~/mt3600be`（脚本在 `build/`），产物在 `out/`
- 待办：插 WAN 实测（25.12 的 RTL8221B 有 TX 慢的问题）、内核升级钩子、OpenWrt LXC 容器

## 1. 现状（已实测）

| 项 | 值 |
|---|---|
| SoC | MT7987A，4× Cortex-A53 |
| 内存 | **4 GB**（`MemTotal 4033056 kB`） |
| 闪存 | Macronix SPI-NAND 512 MB，块 256 KiB / 页 4 KiB，启用 NMBM |
| 分区 | BL2 / u-boot-env / Factory / FIP / log / CFG / `ubi`（472 MB） |
| UBI 卷 | `kernel`（FIT）/ `rootfs`（squashfs）/ `rootfs_data` |
| 当前固件 | 39Wrt 2026（基于 MTK SDK，内核 6.6.161，闭源 `mt_wifi` 驱动） |
| U-Boot | MTK SDK U-Boot 2025.04，带 Web failsafe（192.168.1.1），无串口时进不了菜单 |
| 网口 | `eth0` = gmac0，外置 2.5G PHY（c45，WAN）；`eth1` = gmac1，内置 2.5G PHY（LAN） |
| WiFi | MT7990（PCIe，ID 0x7993），双频 BE |

**已备份**：`backup/` 里有全部 mtd 分区，md5 和设备端一致。其中 `mtd2_Factory.bin` 存着 WiFi 校准数据和 MAC 地址，务必另外再存一份。

## 2. 目标架构

```
┌──────────────── Debian 13 host (UBIFS 根, ~440MB) ────────────────┐
│ kernel 6.12.x (OpenWrt 25.12 mediatek 补丁树 + Debian/LXC 选项)      │
│ systemd · openssh · lxc · mtd-utils · 救援网络服务                   │
│ host 管理口: veth-host 192.168.39.2 ──┐                              │
│                                       │                              │
│  ┌──────── LXC: OpenWrt 25.12 (主路由) ┴─────────────┐              │
│  │ br-lan 192.168.39.1 = eth1 + veth-lan              │              │
│  │ wan = eth0 (DHCP/PPPoE)                            │              │
│  │ phy0/phy1 (mt76 / MT7990) 移入容器 netns → hostapd │              │
│  │ fw4/nftables、PPPoE、WireGuard…(模块由 host 预加载)│              │
│  └────────────────────────────────────────────────────┘              │
└──────────────────────────────────────────────────────────────────────┘
```

## 3. 关键技术决策

1. **内核来源 = OpenWrt v25.12.6 的 mediatek/filogic 补丁树（Linux 6.12）**。上游 Debian 内核不支持 MT7987（缺 pinctrl/clk/eth/NMBM/2.5G PHY）。OpenWrt 25.12 已经正式支持 `glinet_gl-mt3600be`，DTS 为 `mt7987a-glinet-gl-mt3600be.dts`。在它的内核配置上补齐 systemd/LXC 需要的选项（cgroups、namespaces、seccomp、BPF、autofs、fhandle 等）。
2. **WiFi 驱动从闭源 `mt_wifi` 换成开源 mt76**。闭源驱动绑死 MTK SDK 6.6，不能移植。MT7990 用的 mt76 和 mac80211 来自 OpenWrt 的 backports，所以直接在 OpenWrt buildroot 里编译 kmod，装进 Debian 的 `/lib/modules/<ver>`（同一次构建，vermagic 一致）。
3. **刷写方式 = 借用当前系统的 `sysupgrade`**。已在设备上核实 `/lib/upgrade/nand.sh`：tar 包里的 `root` 如果是 **UBIFS 镜像**，会建一个吃满剩余空间的 `rootfs` 卷（`-m`），并且**不建 `rootfs_data`**；`kernel` 卷写我们的 FIT。全程不碰 BL2/FIP/Factory，U-Boot failsafe 一直可用。
   - tar 结构：`sysupgrade-glinet_gl-mt3600be/{CONTROL,kernel,root}`
   - `root` 用 `mkfs.ubifs -m 4096 -e 253952 -c <max> -x zstd` 生成（LEB 大小按实测 18 LEB = 4571136 B 算出）
   - FIT：lzma 压缩的 Image + dtb，load 地址 `0x40000000`，DTB 的 `bootargs` 里加 `root=ubi0:rootfs rootfstype=ubifs rw`（U-Boot 不覆盖 bootargs，已核实当前 cmdline 和 DTS 里的完全一致）
4. **Debian 内核升级**：放一个 `/etc/kernel/postinst.d` 钩子，用 mkimage 重新打 FIT，再 `ubiupdatevol` 写入 `kernel` 卷。
5. **防失联**：host 上的 `rescue-net.service` 会在 LXC 启动 90 秒后还没起来时，把 `eth1` 直接配成 192.168.39.1/24 并开 sshd。网线插在 LAN 口上就一定能连回来。
6. **NAND 寿命**：journald 用 `Storage=volatile`，挂载加 `noatime`，不用 swap。大数据放 USB 3.0 盘。

## 4. 阶段

| # | 阶段 | 产物 | 状态 |
|---|---|---|---|
| 0 | 备份全部 mtd | `backup/` | ✅ |
| 1 | Docker(debian:trixie) 构建环境 + OpenWrt v25.12.6 全量编译 | toolchain、6.12 内核树、mt76/mac80211 kmod、固件，以及**官方同款 OpenWrt 镜像（作为救援备份）** | 🔄 进行中 |
| 2 | 改内核配置（Debian/LXC 选项）后重编内核 + kmod | `Image`、`dtb`、`modules/`、FIT | ⏳ |
| 3 | mmdebstrap arm64 trixie 根文件系统 | 已预配置 ssh 公钥、网络、lxc、救援服务、FIT 钩子 | ⏳ |
| 4 | 预置 LXC 容器：images.linuxcontainers.org 的 openwrt/25.12 arm64 | 容器配置：phys eth0/eth1、veth、WiFi phy 迁移 hook、/dev/ppp、/dev/net/tun、模块预加载列表、OpenWrt 网络/无线预设 | ⏳ |
| 5 | 打包 UBIFS + sysupgrade tar | `debian13-mt3600be-sysupgrade.tar` | ⏳ |
| 6 | **刷机（要你确认后才执行）**：`sysupgrade -n -F` | — | ⏳ |
| 7 | 首启验证：host ssh → 容器 → WAN/LAN/WiFi → 调优 | — | ⏳ |

## 5. 风险和回退

- **没有串口时首启是盲启**。内核起不来的话只能走 U-Boot Web failsafe：断电，按住 reset 上电，浏览器打开 192.168.1.1，刷 GL 官方固件或 OpenWrt 镜像。BL2/FIP 不动，所以不会变砖。**强烈建议备一个 3.3V USB-TTL**（115200 8N1）。
- **2.5G WAN 口（外置 PHY）在 OpenWrt 25.12 上有已知问题**：TX 极慢（openwrt issue #20967）。社区分支 plcharriere/gl-mt3600be-openwrt 有修复，必要时 cherry-pick 进我们的内核。
- **WiFi 换成 mt76 后**，性能和 MLO 可能不如闭源驱动。phy 移进容器 netns 后 WiFi 的可用性要实测（理论上可行，ieee80211 sysfs 支持 netns）。
- **容器内的硬件 offload（PPE/WED）** 属于实验性质，先保证软件转发能用，再试 flow offload。
- 空间：UBIFS（zstd）大约 440 MB。Debian 最小系统加 LXC 再加 OpenWrt，预计压缩后占 150–200 MB。
