"""OpenWrt-style network manager for the GL-MT3600BE on Debian (systemd-networkd).

Features: WAN/LAN port roles (swap, or both ports LAN when the WAN is the Wi-Fi STA uplink),
WAN protocols DHCP / static / PPPoE (pppd) with optional VLAN, MTU and MAC clone, IPv6
(DHCPv6 prefix delegation on the WAN, router advertisements on LAN and guest), DHCP server
with static leases and lease time, DNS upstream override + local host names, and an
isolated guest network (br-guest, its Wi-Fi BSSes are added by wifi_mgr).

Source of truth: /etc/mt3600be-webui/network.json. render() turns it into networkd files,
a pppd peer, a resolved drop-in, an /etc/hosts block and the firewall zones. Changes that
can lock the admin out (LAN address, port roles) arm a 120 s rollback that restores the
previous network.json unless confirmed from the new address.
CLI: net_mgr.py apply | rollback | status
"""

import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

CONFIG_DIR = Path("/etc/mt3600be-webui")
NET_CONFIG_FILE = CONFIG_DIR / "network.json"
NETWORKD_DIR = Path("/etc/systemd/network")
RESOLVED_FILE = Path("/etc/systemd/resolved.conf.d/10-lan.conf")
PPP_PEER = Path("/etc/ppp/peers/mt3600be-wan")
PPP_UNIT = "mt3600be-pppoe.service"
HOSTS_FILE = Path("/etc/hosts")
DNS_OVERRIDE_FLAG = Path("/run/mt3600be/dns-override")
STATE_DIR = Path("/var/lib/mt3600be-webui")
RB_DIR = STATE_DIR / "net-rollback"
RB_UNIT = "mt3600be-net-rollback"
RB_SECONDS = 120
PORTS = ("eth0", "eth1")
LAN_BR, GUEST_BR, PPP_IF, STA_IF = "br-lan", "br-guest", "ppp0", "wlsta0"
HOSTS_BEGIN, HOSTS_END = "# >>> mt3600be-webui (managed) >>>", "# <<< mt3600be-webui (managed) <<<"

# every file render() may produce; anything else in NETWORKD_DIR is left alone
MANAGED = ("05-br-lan.netdev", "06-br-guest.netdev", "08-wan-vlan.netdev", "09-lan-port.network",
           "10-lan.network", "11-guest.network", "20-wan.network", "22-wan-l3.network", "25-ppp.network")

DEFAULT_CONFIG = {
    "wan_port": "eth0",          # eth0 | eth1 | none (both ports LAN; WAN = Wi-Fi STA only)
    "wan": {"proto": "dhcp", "vlan": 0, "mtu": 0, "macaddr": "",
            "address": "", "gateway": "", "dns": "",
            "pppoe_user": "", "pppoe_pass": "", "pppoe_service": ""},
    "lan": {"address": "192.168.26.1/24", "dhcp": True, "pool_offset": 100, "pool_size": 150,
            "lease_hours": 12, "dns": ""},
    "ipv6": {"enabled": True, "pd_length": 60},
    "static_leases": [],         # [{"mac", "ip", "name"}]
    "aliases": {},               # mac -> name shown in the client list
    "dns": {"upstream": "", "hosts": [], "domain": "lan"},   # upstream "" = from the WAN
    "guest": {"enabled": False, "address": "192.168.27.1/24", "pool_offset": 100, "pool_size": 100,
              "ssid": "MT3600BE-Guest", "key": "", "encryption": "sae-mixed", "bands": ["2g", "5g"]},
}

MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
NAME_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,62})$")


# ----------------------------------------------------------------------------- helpers
def _run(cmd, timeout=20):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except Exception as e:  # noqa: BLE001
        return 1, "", str(e)


def _read(path, default=""):
    try:
        return Path(path).read_text(encoding="utf-8", errors="ignore")
    except Exception:  # noqa: BLE001
        return default


def _write_if_changed(path: Path, text: str, mode=0o644) -> bool:
    if path.exists() and _read(path) == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    return True


def _merge(base, over):
    out = json.loads(json.dumps(base))
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


# ----------------------------------------------------------------------------- config
def _import_legacy() -> dict:
    """First start on a box configured before network.json existed: keep LAN/WAN as they are."""
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    lan = _read(NETWORKD_DIR / "10-lan.network")
    for key, rx, conv in (("address", r"^Address=(\S+)", str), ("pool_offset", r"^PoolOffset=(\d+)", int),
                          ("pool_size", r"^PoolSize=(\d+)", int), ("dns", r"^DNS=(.+)$", str)):
        m = re.search(rx, lan, re.M)
        if m:
            cfg["lan"][key] = conv(m.group(1).strip())
    if lan:
        cfg["lan"]["dhcp"] = bool(re.search(r"^DHCPServer=yes\b", lan, re.M))
    ip = cfg["lan"]["address"].split("/")[0]
    if cfg["lan"]["dns"] == ip:
        cfg["lan"]["dns"] = ""
    wan = _read(NETWORKD_DIR / "20-wan.network")
    if re.search(r"^Address=", wan, re.M):
        cfg["wan"]["proto"] = "static"
        for key, rx in (("address", r"^Address=(\S+)"), ("gateway", r"^Gateway=(\S+)"), ("dns", r"^DNS=(.+)$")):
            m = re.search(rx, wan, re.M)
            if m:
                cfg["wan"][key] = m.group(1).strip()
    return cfg


def load_config() -> dict:
    try:
        raw = json.loads(NET_CONFIG_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _import_legacy()
    except Exception:  # noqa: BLE001
        raw = {}
    return _merge(DEFAULT_CONFIG, raw)


def save_config(cfg: dict) -> None:
    _write_if_changed(NET_CONFIG_FILE, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", 0o600)
    os.sync()


def roles(cfg=None) -> dict:
    """Interface names derived from the config (also used by telemetry / firewall / ports)."""
    cfg = cfg or load_config()
    wan_port = cfg["wan_port"] if cfg["wan_port"] in PORTS else None
    w = cfg["wan"]
    vlan = int(w.get("vlan") or 0)
    wan_l2 = (f"{wan_port}.{vlan}" if vlan else wan_port) if wan_port else None
    wan_l3 = (PPP_IF if w.get("proto") == "pppoe" else wan_l2) if wan_port else None
    lan_ports = [p for p in PORTS if p != wan_port]
    return {"wan_port": wan_port, "wan_l2": wan_l2, "wan_l3": wan_l3, "lan_ports": lan_ports,
            "wan_zone": ([wan_l3] if wan_l3 else []) + [STA_IF],
            "lan_zone": [LAN_BR] + lan_ports,
            "guest_zone": [GUEST_BR] if cfg["guest"].get("enabled") else []}


# ----------------------------------------------------------------------------- validation
def _v4_iface(s, lo=8, hi=30):
    try:
        itf = ipaddress.IPv4Interface(str(s).strip())
    except ValueError:
        return None
    if "/" not in str(s) or not lo <= itf.network.prefixlen <= hi:
        return None
    ip = itf.ip
    if ip.is_multicast or ip.is_loopback or ip.is_unspecified or ip.is_reserved:
        return None
    if itf.network.prefixlen <= 30 and ip in (itf.network.network_address, itf.network.broadcast_address):
        return None
    return itf


def _ip_list(s, v4=False):
    out = []
    for tok in str(s or "").replace(",", " ").split():
        try:
            ip = ipaddress.ip_address(tok)
        except ValueError:
            return None
        if v4 and ip.version != 4:
            return None
        out.append(str(ip))
    return out


def _ppp_str_ok(s):
    return isinstance(s, str) and all(0x20 <= ord(c) <= 0x7E for c in s)


def validate(cfg: dict) -> str:
    if cfg.get("wan_port") not in PORTS + ("none",):
        return "WAN 口选择无效"
    w = cfg["wan"]
    if w.get("proto") not in ("dhcp", "static", "pppoe"):
        return "WAN 协议无效"
    try:
        vlan, mtu = int(w.get("vlan") or 0), int(w.get("mtu") or 0)
    except (TypeError, ValueError):
        return "VLAN / MTU 必须是整数"
    if not (vlan == 0 or 1 <= vlan <= 4094):
        return "VLAN ID 范围 1-4094（0 = 不打标签）"
    if not (mtu == 0 or 576 <= mtu <= (1492 if w["proto"] == "pppoe" else 1500)):
        return "MTU 范围 576-1500（PPPoE 最大 1492，0 = 默认）"
    mac = str(w.get("macaddr") or "").lower()
    if mac and (not MAC_RE.match(mac) or int(mac[:2], 16) & 1):
        return "MAC 地址无效（不能是组播地址）"
    if w["proto"] == "static":
        itf = _v4_iface(w.get("address"), 1, 32)
        if not itf:
            return "WAN 静态地址无效（如 192.168.1.2/24）"
        gw = _ip_list(w.get("gateway"), v4=True)
        if gw is None or len(gw) > 1:
            return "WAN 网关无效"
        if gw and ipaddress.IPv4Address(gw[0]) not in itf.network and itf.network.prefixlen < 32:
            return "网关不在 WAN 网段内"
    if _ip_list(w.get("dns")) is None:
        return "WAN DNS 无效"
    if w["proto"] == "pppoe":
        if not w.get("pppoe_user") or not _ppp_str_ok(w.get("pppoe_user")) or len(w["pppoe_user"]) > 128:
            return "PPPoE 账号不能为空，只能用英文字符"
        if not _ppp_str_ok(w.get("pppoe_pass") or "") or len(w.get("pppoe_pass") or "") > 128:
            return "PPPoE 密码只能用英文字母、数字和半角符号"
        if w.get("pppoe_service") and (not re.match(r"^[A-Za-z0-9._-]{1,64}$", w["pppoe_service"])):
            return "PPPoE 服务名无效"
    lan = cfg["lan"]
    litf = _v4_iface(lan.get("address"))
    if not litf:
        return "LAN 地址无效（如 192.168.26.1/24，每段 0-255，掩码 /8-/30）"
    for key in ("pool_offset", "pool_size", "lease_hours"):
        if not isinstance(lan.get(key), int):
            return "LAN 参数必须是整数"
    hosts = litf.network.num_addresses - 2
    if lan["pool_offset"] < 1 or lan["pool_size"] < 1 or lan["pool_offset"] + lan["pool_size"] > hosts:
        return f"地址池超出网段（可用主机 {hosts} 个）"
    if not 1 <= lan["lease_hours"] <= 168:
        return "租期范围 1-168 小时"
    if _ip_list(lan.get("dns")) is None:
        return "LAN 下发 DNS 无效"
    g = cfg["guest"]
    gitf = _v4_iface(g.get("address"))
    if not gitf:
        return "访客网络地址无效"
    if gitf.network.overlaps(litf.network):
        return "访客网段不能和 LAN 网段重叠"
    if g["pool_offset"] < 1 or g["pool_size"] < 1 or g["pool_offset"] + g["pool_size"] > gitf.network.num_addresses - 2:
        return "访客地址池超出网段"
    if g.get("enabled"):
        if not isinstance(g.get("ssid"), str) or not g["ssid"] or len(g["ssid"].encode()) > 32:
            return "访客 SSID 需 1-32 字节"
        if g.get("encryption") not in ("psk2", "sae-mixed", "sae", "none"):
            return "访客加密方式无效"
        if g["encryption"] != "none":
            k = g.get("key") or ""
            if not 8 <= len(k) <= 63 or any(not 0x20 <= ord(c) <= 0x7E for c in k):
                return "访客密码需 8-63 个英文字符"
        if not g.get("bands") or any(b not in ("2g", "5g") for b in g["bands"]):
            return "访客网络至少选一个频段"
    if w["proto"] == "static" and litf.network.overlaps(_v4_iface(w["address"], 1, 32).network):
        return "LAN 网段和 WAN 网段重叠"
    v6 = cfg["ipv6"]
    if not isinstance(v6.get("enabled"), bool) or v6.get("pd_length") not in (48, 52, 56, 60, 62, 63, 64):
        return "IPv6 参数无效"
    seen_mac, seen_ip = set(), set()
    for l in cfg["static_leases"]:
        mac = str(l.get("mac", "")).lower()
        if not MAC_RE.match(mac):
            return f"静态分配 MAC 无效: {mac}"
        try:
            ip = ipaddress.IPv4Address(str(l.get("ip", "")))
        except ValueError:
            return f"静态分配 IP 无效: {l.get('ip')}"
        if ip not in litf.network or ip in (litf.ip, litf.network.network_address, litf.network.broadcast_address):
            return f"{ip} 不在 LAN 网段内或是保留地址"
        if l.get("name") and not NAME_RE.match(l["name"]):
            return f"主机名只能用字母数字和 -: {l['name']}"
        if mac in seen_mac or str(ip) in seen_ip:
            return "静态分配里有重复的 MAC 或 IP"
        seen_mac.add(mac)
        seen_ip.add(str(ip))
    d = cfg["dns"]
    if _ip_list(d.get("upstream")) is None:
        return "上游 DNS 无效"
    if not re.match(r"^[a-z0-9]([a-z0-9-]{0,30})$", d.get("domain") or "lan"):
        return "本地域名后缀无效"
    for h in d.get("hosts", []):
        if not NAME_RE.match(str(h.get("name", ""))) or _ip_list(h.get("ip")) in (None, []):
            return f"本地解析条目无效: {h.get('name')} {h.get('ip')}"
    return ""


# ----------------------------------------------------------------------------- render
def _lan_like(name, addr, dhcp, offset, size, lease_h, dns, domain, v6, subnet_id, leases=()):
    itf = ipaddress.IPv4Interface(addr)
    L = ["[Match]", f"Name={name}", "", "[Link]", "RequiredForOnline=no", "", "[Network]",
         f"Address={itf.with_prefixlen}", "ConfigureWithoutCarrier=yes", "IgnoreCarrierLoss=yes",
         f"DHCPServer={'yes' if dhcp else 'no'}", "IPv4Forwarding=yes", "IPv6AcceptRA=no"]
    if v6:
        L += ["IPv6Forwarding=yes", "IPv6SendRA=yes", "DHCPPrefixDelegation=yes"]
    else:
        L += ["IPv6SendRA=no"]
    L += ["", "[DHCPServer]", f"PoolOffset={offset}", f"PoolSize={size}",
          f"DefaultLeaseTimeSec={lease_h * 3600}", f"MaxLeaseTimeSec={lease_h * 3600}",
          "EmitDNS=yes", f"DNS={' '.join(dns) if dns else itf.ip}", "EmitRouter=yes",
          f"SendOption=15:string:{domain}"]
    for l in leases:
        L += ["", "[DHCPServerStaticLease]", f"MACAddress={l['mac'].lower()}", f"Address={l['ip']}"]
    if v6:
        L += ["", "[DHCPPrefixDelegation]", "UplinkInterface=:auto", f"SubnetId={subnet_id}", "Announce=yes"]
    return "\n".join(L) + "\n"


def _wan_l3(name, cfg, link_extra):
    w, v6 = cfg["wan"], cfg["ipv6"]["enabled"]
    override = bool(_ip_list(cfg["dns"]["upstream"]))
    use_dns = "no" if override else "yes"
    L = ["[Match]", f"Name={name}", "", "[Link]", "RequiredForOnline=no"] + link_extra + ["", "[Network]",
         "IPv4Forwarding=yes", f"LinkLocalAddressing={'ipv6' if v6 else 'no'}",
         f"IPv6AcceptRA={'yes' if v6 else 'no'}"]
    if v6:
        L.append("IPv6Forwarding=yes")
    if w["proto"] == "dhcp":
        L.append(f"DHCP={'yes' if v6 else 'ipv4'}")
    else:  # static IPv4, IPv6 still automatic
        L.append(f"Address={ipaddress.IPv4Interface(w['address']).with_prefixlen}")
        gw = _ip_list(w.get("gateway"), v4=True)
        if gw:
            L.append(f"Gateway={gw[0]}")
        if v6:
            L.append("DHCP=ipv6")
    dns = _ip_list(w.get("dns")) or []
    if dns and not override:
        L.append(f"DNS={' '.join(dns)}")
    L += ["", "[DHCPv4]", f"UseDNS={use_dns}", "RouteMetric=100"]
    if v6:
        L += ["", "[DHCPv6]", f"UseDNS={use_dns}", f"PrefixDelegationHint=::/{cfg['ipv6']['pd_length']}",
              "WithoutRA=solicit", "", "[IPv6AcceptRA]", f"UseDNS={use_dns}"]
    return "\n".join(L) + "\n"


def _ppp_quote(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render(cfg: dict) -> dict:
    """Return {Path: (content, mode)}; None content = file must not exist."""
    r = roles(cfg)
    w, lan, g, v6 = cfg["wan"], cfg["lan"], cfg["guest"], cfg["ipv6"]["enabled"]
    domain = cfg["dns"].get("domain") or "lan"
    out = {NETWORKD_DIR / f: None for f in MANAGED}
    out[NETWORKD_DIR / "05-br-lan.netdev"] = (
        "# LAN bridge: LAN ports + Wi-Fi APs. MACAddress=none -> the kernel uses the lowest\n"
        "# port MAC (eth1), so the LAN MAC / IPv6 link-local stay stable.\n"
        "[NetDev]\nName=br-lan\nKind=bridge\nMACAddress=none\n\n[Bridge]\nSTP=no\n", 0o644)
    out[NETWORKD_DIR / "09-lan-port.network"] = (
        "[Match]\nName=" + " ".join(r["lan_ports"]) + "\n\n[Link]\nRequiredForOnline=no\n\n"
        "[Network]\nBridge=br-lan\nConfigureWithoutCarrier=yes\nLinkLocalAddressing=no\n", 0o644)
    out[NETWORKD_DIR / "10-lan.network"] = (_lan_like(
        LAN_BR, lan["address"], lan["dhcp"], lan["pool_offset"], lan["pool_size"], lan["lease_hours"],
        _ip_list(lan.get("dns")), domain, v6, 0, cfg["static_leases"]), 0o644)
    if g.get("enabled"):
        out[NETWORKD_DIR / "06-br-guest.netdev"] = (
            "[NetDev]\nName=br-guest\nKind=bridge\n\n[Bridge]\nSTP=no\n", 0o644)
        out[NETWORKD_DIR / "11-guest.network"] = (_lan_like(
            GUEST_BR, g["address"], True, g["pool_offset"], g["pool_size"], 2, None, domain, v6, 1), 0o644)
    link_extra = []
    mac = str(w.get("macaddr") or "").lower()
    mtu = int(w.get("mtu") or 0)
    vlan = int(w.get("vlan") or 0)
    if r["wan_port"]:
        port_link = ["RequiredForOnline=no"] + ([f"MACAddress={mac}"] if mac and not vlan else [])
        if vlan:
            out[NETWORKD_DIR / "08-wan-vlan.netdev"] = (
                f"[NetDev]\nName={r['wan_l2']}\nKind=vlan\n" + (f"MACAddress={mac}\n" if mac else "")
                + f"\n[VLAN]\nId={vlan}\n", 0o644)
            out[NETWORKD_DIR / "20-wan.network"] = (
                f"[Match]\nName={r['wan_port']}\n\n[Link]\nRequiredForOnline=no\n\n"
                f"[Network]\nLinkLocalAddressing=no\nVLAN={r['wan_l2']}\n", 0o644)
            l2_file = "22-wan-l3.network"
        else:
            l2_file = "20-wan.network"
        if w["proto"] == "pppoe":
            out[NETWORKD_DIR / l2_file] = (
                f"[Match]\nName={r['wan_l2']}\n\n[Link]\n" + "\n".join(port_link) + "\n\n"
                "[Network]\nLinkLocalAddressing=no\nIPv6AcceptRA=no\n", 0o644)
            L = ["[Match]", f"Name={PPP_IF}", "", "[Link]", "RequiredForOnline=no", "", "[Network]",
                 "KeepConfiguration=yes", "IPv4Forwarding=yes", "LinkLocalAddressing=no",
                 f"IPv6AcceptRA={'yes' if v6 else 'no'}"]
            if v6:
                override = bool(_ip_list(cfg["dns"]["upstream"]))
                L += ["IPv6Forwarding=yes", "DHCP=ipv6", "", "[DHCPv6]",
                      f"UseDNS={'no' if override else 'yes'}",
                      f"PrefixDelegationHint=::/{cfg['ipv6']['pd_length']}", "WithoutRA=solicit"]
            out[NETWORKD_DIR / "25-ppp.network"] = ("\n".join(L) + "\n", 0o644)
        else:
            extra = ([f"MACAddress={mac}"] if mac and not vlan else []) + ([f"MTUBytes={mtu}"] if mtu else [])
            out[NETWORKD_DIR / l2_file] = (_wan_l3(r["wan_l2"], cfg, extra), 0o644)
    # pppd peer (password inside: root only)
    if r["wan_port"] and w["proto"] == "pppoe":
        m = mtu or 1492
        P = ["# Managed by MT3600BE WebUI", "plugin pppoe.so", f"nic-{r['wan_l2']}"]
        if w.get("pppoe_service"):
            P.append(f"rp_pppoe_service {w['pppoe_service']}")
        P += [f"user {_ppp_quote(w['pppoe_user'])}", f"password {_ppp_quote(w.get('pppoe_pass') or '')}",
              f"ifname {PPP_IF}", "noauth", "hide-password", "noipdefault", "defaultroute",
              "replacedefaultroute", "persist", "maxfail 0", "holdoff 5", "lcp-echo-interval 10",
              "lcp-echo-failure 6", f"mtu {m}", f"mru {m}", "usepeerdns"]
        if cfg["ipv6"]["enabled"]:
            P.append("+ipv6")
        out[PPP_PEER] = ("\n".join(P) + "\n", 0o600)
    else:
        out[PPP_PEER] = None
    # resolved: stub on the LAN / guest addresses, optional upstream override
    R = ["[Resolve]", f"DNSStubListenerExtra={ipaddress.IPv4Interface(lan['address']).ip}"]
    if g.get("enabled"):
        R.append(f"DNSStubListenerExtra={ipaddress.IPv4Interface(g['address']).ip}")
    up = _ip_list(cfg["dns"]["upstream"])
    if up:
        R += [f"DNS={' '.join(up)}", "Domains=~."]
    out[RESOLVED_FILE] = ("\n".join(R) + "\n", 0o644)
    return out


def hosts_block(cfg: dict) -> str:
    domain = cfg["dns"].get("domain") or "lan"
    lan_ip = str(ipaddress.IPv4Interface(cfg["lan"]["address"]).ip)
    lines = [HOSTS_BEGIN, f"{lan_ip}\tmt3600be.{domain} mt3600be router.{domain}"]
    for l in cfg["static_leases"]:
        if l.get("name"):
            lines.append(f"{l['ip']}\t{l['name']}.{domain} {l['name']}")
    for h in cfg["dns"].get("hosts", []):
        for ip in _ip_list(h["ip"]) or []:
            lines.append(f"{ip}\t{h['name']}.{domain} {h['name']}")
    lines.append(HOSTS_END)
    return "\n".join(lines) + "\n"


def _write_hosts(cfg) -> bool:
    cur = _read(HOSTS_FILE)
    body = re.sub(re.escape(HOSTS_BEGIN) + r".*?" + re.escape(HOSTS_END) + r"\n?", "", cur, flags=re.S)
    if not body.endswith("\n"):
        body += "\n"
    return _write_if_changed(HOSTS_FILE, body + hosts_block(cfg))


# ----------------------------------------------------------------------------- apply
def apply(cfg=None) -> dict:
    """Render the config and bring the running system in line with it."""
    cfg = cfg or load_config()
    err = validate(cfg)
    if err:
        return {"ok": False, "error": err}
    files = render(cfg)
    changed = set()
    for path, val in files.items():
        if val is None:
            if path.exists():
                path.unlink()
                changed.add(path)
        else:
            if _write_if_changed(path, val[0], val[1]):
                changed.add(path)
    hosts_changed = _write_hosts(cfg)
    os.sync()
    r = roles(cfg)
    # netdevs that the config no longer wants
    try:
        present = os.listdir("/sys/class/net")
    except OSError:
        present = []
    for dev in present:
        stale_vlan = re.match(r"^eth[01]\.\d+$", dev) and dev != r["wan_l2"]
        if stale_vlan or (dev == GUEST_BR and not cfg["guest"].get("enabled")):
            _run(["ip", "link", "del", dev])
    _run(["networkctl", "reload"])
    time.sleep(1)
    devs = [d for d in list(PORTS) + [LAN_BR, GUEST_BR, r["wan_l2"] or ""] if d and Path(f"/sys/class/net/{d}").exists()]
    if devs:
        _run(["networkctl", "reconfigure"] + devs)
    # PPPoE
    if r["wan_port"] and cfg["wan"]["proto"] == "pppoe":
        _run(["systemctl", "enable", PPP_UNIT])
        if PPP_PEER in changed or _run(["systemctl", "is-active", PPP_UNIT])[1].strip() != "active":
            _run(["systemctl", "restart", PPP_UNIT])
    else:
        _run(["systemctl", "disable", "--now", PPP_UNIT])
        _run(["systemctl", "reset-failed", PPP_UNIT])
    # DNS override flag for the pppd ip-up hook
    if _ip_list(cfg["dns"]["upstream"]):
        DNS_OVERRIDE_FLAG.parent.mkdir(parents=True, exist_ok=True)
        DNS_OVERRIDE_FLAG.write_text("1\n")
    else:
        DNS_OVERRIDE_FLAG.unlink(missing_ok=True)
    if RESOLVED_FILE in changed or hosts_changed:
        _run(["systemctl", "restart", "systemd-resolved"])
    # firewall zones follow the roles
    from firewall_mgr import load_firewall_config, save_firewall_config
    fw = load_firewall_config()
    fw.update(wan_ifaces=r["wan_zone"], lan_ifaces=r["lan_zone"], guest_ifaces=r["guest_zone"],
              ppe_devices=list(PORTS))
    fwres = save_firewall_config(fw, apply_now=True)
    # the WAN device may have changed (port swap, VLAN, PPPoE): re-attach the SQM qdiscs
    _run(["systemctl", "--no-block", "try-restart", "mt3600be-sqm.service"])
    # ttyd binds to the LAN address; hostapd needs br-guest for the guest BSSes
    if NETWORKD_DIR / "10-lan.network" in changed:
        _run(["systemctl", "restart", "mt3600be-shell"])
    try:
        import wifi_mgr
        if wifi_mgr.driver_loaded():
            wifi_mgr.apply()
    except Exception as e:  # noqa: BLE001
        print(f"wifi apply: {e}", file=sys.stderr)
    return {"ok": bool(fwres.get("ok")), "changed": sorted(str(p) for p in changed),
            "firewall": fwres.get("ok"), "firewall_error": fwres.get("error", "")}


def _boot_id() -> str:
    return _read("/proc/sys/kernel/random/boot_id", "").strip()


def _rollback_pending() -> int:
    # deadline = "<monotonic seconds> <boot_id>": monotonic so the NTP jump at boot
    # can't skew it, boot_id because monotonic restarts at 0 on every boot (the
    # systemd-run timer that actually rolls back does not survive a reboot either)
    try:
        parts = _read(RB_DIR / "deadline", "0").split()
        if len(parts) > 1 and parts[1] != _boot_id():
            return 0
        left = int(parts[0]) - int(time.monotonic())
    except (ValueError, IndexError):
        return 0
    return max(0, left)


def arm_rollback() -> bool:
    RB_DIR.mkdir(parents=True, exist_ok=True)
    src = NET_CONFIG_FILE if NET_CONFIG_FILE.exists() else None
    if src:
        shutil.copy2(src, RB_DIR / "network.json")
    else:  # first change ever: snapshot the effective (imported) config
        (RB_DIR / "network.json").write_text(json.dumps(load_config(), indent=2), encoding="utf-8")
    (RB_DIR / "deadline").write_text(f"{int(time.monotonic()) + RB_SECONDS} {_boot_id()}")
    os.sync()
    _run(["systemctl", "stop", f"{RB_UNIT}.timer"])
    _run(["systemctl", "reset-failed", f"{RB_UNIT}.service"])
    rc, _, _ = _run(["systemd-run", f"--unit={RB_UNIT}", f"--on-active={RB_SECONDS}",
                     sys.executable, str(Path(__file__).resolve()), "rollback"])
    return rc == 0


def rollback() -> dict:
    snap = RB_DIR / "network.json"
    if not snap.exists():
        return {"ok": False, "error": "no rollback snapshot"}
    shutil.copy2(snap, NET_CONFIG_FILE)
    shutil.rmtree(RB_DIR, ignore_errors=True)
    os.sync()
    return apply(load_config())


def confirm() -> dict:
    _run(["systemctl", "stop", f"{RB_UNIT}.timer"])
    shutil.rmtree(RB_DIR, ignore_errors=True)
    os.sync()
    return {"ok": True}


def apply_async(delay=1.0):
    """Apply after the HTTP response went out (the client may lose its address)."""
    subprocess.Popen(["/bin/sh", "-c", f"sleep {delay}; exec {sys.executable} {Path(__file__).resolve()} apply"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def reset_defaults():
    """Reset button: default LAN/WAN/port roles (Wi-Fi and the rest are kept)."""
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    old = load_config()
    cfg["guest"] = old["guest"]
    cfg["guest"]["enabled"] = False
    save_config(cfg)
    files = render(cfg)
    for path, val in files.items():
        if val is None:
            path.unlink(missing_ok=True)
        else:
            _write_if_changed(path, val[0], val[1])
    _write_hosts(cfg)
    shutil.rmtree(RB_DIR, ignore_errors=True)
    os.sync()


# ----------------------------------------------------------------------------- status
def _addrs(dev, fam):
    rc, out, _ = _run(["ip", "-j", f"-{fam}", "addr", "show", "dev", dev])
    try:
        return [f"{a['local']}/{a['prefixlen']}" for i in json.loads(out) for a in i.get("addr_info", [])
                if a.get("scope") == "global"] if rc == 0 and out.strip() else []
    except Exception:  # noqa: BLE001
        return []


def _leases():
    """DHCP leases from systemd-networkd's lease files."""
    res = []
    for br in (LAN_BR, GUEST_BR):
        try:
            d = json.loads(_read(f"/var/lib/systemd/network/dhcp-server-lease/{br}", "{}") or "{}")
        except ValueError:
            d = {}
        for l in d.get("Leases", []):
            hw = l.get("HardwareAddress") or []
            if len(hw) >= 6:
                res.append({"mac": ":".join(f"{b:02x}" for b in hw[:6]),
                            "ip": ".".join(str(b) for b in l.get("Address", [])), "net": br})
    return res


def clients(cfg=None) -> list:
    """Known LAN / guest clients: DHCP leases + neighbour table + Wi-Fi stations + names."""
    cfg = cfg or load_config()
    names = {l["mac"].lower(): l.get("name", "") for l in cfg["static_leases"]}
    names.update({k.lower(): v for k, v in cfg.get("aliases", {}).items()})
    static = {l["mac"].lower(): l["ip"] for l in cfg["static_leases"]}
    by = {}

    def ent(mac):
        return by.setdefault(mac, {"mac": mac, "ipv4": "", "ipv6": [], "name": names.get(mac, ""),
                                   "net": "", "link": "wired", "online": False, "static_ip": static.get(mac, "")})
    for l in _leases():
        e = ent(l["mac"])
        e["ipv4"] = e["ipv4"] or l["ip"]
        e["net"] = "guest" if l["net"] == GUEST_BR else "lan"
    rc, out, _ = _run(["ip", "-j", "neigh", "show"])
    try:
        neigh = json.loads(out) if rc == 0 and out.strip() else []
    except ValueError:
        neigh = []
    for n in neigh:
        mac, dev, dst = (n.get("lladdr") or "").lower(), n.get("dev"), n.get("dst", "")
        if not mac or dev not in (LAN_BR, GUEST_BR):
            continue
        st = n.get("state") or []
        e = ent(mac)
        e["net"] = "guest" if dev == GUEST_BR else "lan"
        if ":" in dst:
            if not dst.startswith("fe80") and dst not in e["ipv6"]:
                e["ipv6"].append(dst)
        else:
            e["ipv4"] = dst
        if any(s in st for s in ("REACHABLE", "DELAY", "PROBE", "PERMANENT")):
            e["online"] = True
    try:
        import wifi_mgr
        for band, iface in wifi_mgr.AP_IFACE.items():
            for gi, gname in ((iface, "lan"), (f"{iface}-guest", "guest")):
                for s in wifi_mgr.stations(gi) if Path(f"/sys/class/net/{gi}").exists() else []:
                    e = ent(s["mac"].lower())
                    e.update(link=band, online=True, net=gname, signal_dbm=s.get("signal_dbm"),
                             rate_mbps=s.get("tx_rate"), connected_s=s.get("connected_s"))
                    if not e["ipv4"] and s.get("ip"):
                        e["ipv4"] = s["ip"]
    except Exception:  # noqa: BLE001
        pass
    return sorted(by.values(), key=lambda e: (not e["online"], e["net"], e["ipv4"] or "~"))


def status() -> dict:
    cfg = load_config()
    r = roles(cfg)
    wan = {"l3": r["wan_l3"], "port": r["wan_port"], "ipv4": [], "ipv6": [], "gateway": "", "up": False}
    if r["wan_l3"] and Path(f"/sys/class/net/{r['wan_l3']}").exists():
        wan["ipv4"], wan["ipv6"] = _addrs(r["wan_l3"], 4), _addrs(r["wan_l3"], 6)
        wan["up"] = bool(wan["ipv4"] or wan["ipv6"])
        rc, out, _ = _run(["ip", "-j", "route", "show", "default", "dev", r["wan_l3"]])
        try:
            routes = json.loads(out) if rc == 0 and out.strip() else []
            wan["gateway"] = routes[0].get("gateway", "") if routes else ""
        except ValueError:
            pass
    if cfg["wan"]["proto"] == "pppoe":
        wan["pppoe"] = _run(["systemctl", "is-active", PPP_UNIT])[1].strip()
        _, log, _ = _run(["journalctl", "-u", PPP_UNIT, "-n", "8", "--no-pager", "-o", "cat"])
        wan["pppoe_log"] = log.strip().splitlines()[-8:]
    lan6 = _addrs(LAN_BR, 6)
    safe = json.loads(json.dumps(cfg))
    if safe["wan"].get("pppoe_pass"):
        safe["wan"]["pppoe_pass_set"] = True
        safe["wan"]["pppoe_pass"] = ""
    return {"config": safe, "roles": r, "wan": wan, "lan_ipv6": lan6,
            "guest_ipv4": _addrs(GUEST_BR, 4) if cfg["guest"].get("enabled") else [],
            "rollback_pending": _rollback_pending(), "clients": clients(cfg)}


# ----------------------------------------------------------------------------- webui API
RISKY_KEYS = ("wan_port",)


def update(data: dict) -> dict:
    """Merge a partial config from the WebUI, validate, save and apply (async)."""
    action = data.get("action")
    cfg = load_config()
    new = json.loads(json.dumps(cfg))
    if action == "save_ports":
        new["wan_port"] = data.get("wan_port")
    elif action == "save_wan":
        w = new["wan"]
        for k in ("proto", "vlan", "mtu", "macaddr", "address", "gateway", "dns",
                  "pppoe_user", "pppoe_service"):
            if k in data:
                w[k] = data[k]
        if data.get("pppoe_pass"):          # empty = keep the stored password
            w["pppoe_pass"] = data["pppoe_pass"]
        for k in ("vlan", "mtu"):
            try:
                w[k] = int(w.get(k) or 0)
            except (TypeError, ValueError):
                return {"ok": False, "error": "VLAN / MTU 必须是整数"}
        w["macaddr"] = str(w.get("macaddr") or "").strip().lower()
    elif action == "save_lan":
        lan = new["lan"]
        for k in ("address", "dhcp", "pool_offset", "pool_size", "lease_hours", "dns"):
            if k in data:
                lan[k] = data[k]
        if "dhcp_server" in data:
            lan["dhcp"] = bool(data["dhcp_server"])
        try:
            for k in ("pool_offset", "pool_size", "lease_hours"):
                lan[k] = int(lan[k])
        except (TypeError, ValueError):
            return {"ok": False, "error": "地址池参数必须是整数"}
        lan["dhcp"] = bool(lan["dhcp"])
        itf = _v4_iface(lan.get("address"))
        if itf and str(lan.get("dns", "")).strip() == str(itf.ip):
            lan["dns"] = ""
        # a new LAN subnet invalidates static leases outside it: refuse instead of silently dropping
    elif action == "save_ipv6":
        new["ipv6"]["enabled"] = bool(data.get("enabled"))
        try:
            new["ipv6"]["pd_length"] = int(data.get("pd_length", new["ipv6"]["pd_length"]))
        except (TypeError, ValueError):
            return {"ok": False, "error": "前缀长度无效"}
    elif action == "save_dns":
        new["dns"]["upstream"] = str(data.get("upstream", "")).strip()
        new["dns"]["domain"] = str(data.get("domain", new["dns"]["domain"]) or "lan").strip().lower()
        if "hosts" in data:
            new["dns"]["hosts"] = [{"name": str(h.get("name", "")).strip(), "ip": str(h.get("ip", "")).strip()}
                                   for h in data["hosts"]]
    elif action == "lease_add":
        mac = str(data.get("mac", "")).strip().lower().replace("-", ":")
        new["static_leases"] = [l for l in new["static_leases"] if l["mac"] != mac]
        new["static_leases"].append({"mac": mac, "ip": str(data.get("ip", "")).strip(),
                                     "name": str(data.get("name", "")).strip()})
    elif action == "lease_del":
        mac = str(data.get("mac", "")).strip().lower()
        new["static_leases"] = [l for l in new["static_leases"] if l["mac"] != mac]
    elif action == "alias":
        mac = str(data.get("mac", "")).strip().lower()
        name = str(data.get("name", "")).strip()
        if not MAC_RE.match(mac) or (name and len(name) > 40):
            return {"ok": False, "error": "参数无效"}
        if name:
            new["aliases"][mac] = name
        else:
            new["aliases"].pop(mac, None)
        save_config(new)
        return {"ok": True}
    elif action == "save_guest":
        g = new["guest"]
        for k in ("enabled", "address", "ssid", "encryption", "bands", "pool_offset", "pool_size"):
            if k in data:
                g[k] = data[k]
        if data.get("key"):
            g["key"] = data["key"]
        if g.get("encryption") == "none":
            g["key"] = ""
        try:
            g["pool_offset"], g["pool_size"] = int(g["pool_offset"]), int(g["pool_size"])
        except (TypeError, ValueError):
            return {"ok": False, "error": "地址池参数必须是整数"}
        g["enabled"] = bool(g.get("enabled"))
    elif action == "confirm":
        return confirm()
    else:
        return {"ok": False, "error": f"unknown action {action}"}
    err = validate(new)
    if err:
        return {"ok": False, "error": err}
    risky = new["wan_port"] != cfg["wan_port"] or new["lan"]["address"] != cfg["lan"]["address"]
    rollback_s = 0
    if risky:
        if not arm_rollback():
            return {"ok": False, "error": "无法创建回滚定时器，未修改"}
        rollback_s = RB_SECONDS
    save_config(new)
    apply_async()
    return {"ok": True, "rollback_seconds": rollback_s,
            "new_ip": str(ipaddress.IPv4Interface(new["lan"]["address"]).ip)}


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "apply":
        print(json.dumps(apply(), ensure_ascii=False))
    elif cmd == "rollback":
        print(json.dumps(rollback(), ensure_ascii=False))
    elif cmd == "confirm":
        print(json.dumps(confirm()))
    else:
        print(json.dumps(status(), ensure_ascii=False, indent=2))
