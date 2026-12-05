"""Persistent nftables + MediaTek PPE hardware flowtable manager for GL.iNet GL-MT3600BE."""

import ipaddress
import json
import os
import re
import subprocess
from pathlib import Path

CONFIG_DIR = Path("/etc/mt3600be-webui")
FW_CONFIG_FILE = CONFIG_DIR / "firewall.json"
NFT_CONF_FILE = Path("/etc/nftables.conf")

DEFAULT_FIREWALL = {
    "nat_enabled": True,
    "nat_type": "nat3",        # "nat3" = plain masquerade (port-restricted cone) | "nat1" = full cone (UDP)
    "wan_ifaces": ["eth0", "wlsta0"],   # wlsta0 = Wi-Fi STA uplink (only exists when enabled)
    "lan_ifaces": ["br-lan", "eth1"],   # bridge of eth1 + Wi-Fi APs (eth1 kept as fallback)
    "guest_ifaces": [],                 # br-guest when the guest network is on (set by net_mgr)
    "ppe_offload_mode": "hw",  # "hw" (MediaTek PPE flow offload) | "sw" | "off"
    # ppe_auto: offload every Ethernet / Wi-Fi / USB netdev present (hotplugged ones are added by
    # mt3600be-ft-sync); Ethernet and WED Wi-Fi go to the PPE, the rest use the software fast path
    "ppe_auto": True,
    "ppe_devices": ["eth0", "eth1"],
    "syn_flood_protect": True,
    "wan_allow_ping": True,
    "wan_allow_ssh": False,
    "wan_allow_webui": False,
    "mss_clamping": True,
    "port_forwards": [],
    "custom_rules": [],
    # owned by the service managers (wg_mgr / upnp_mgr / sqm_mgr / wifi_mgr), not the firewall page
    "vpn_ifaces": [],          # WireGuard server interfaces: trusted like the LAN
    "extra_wan_ifaces": [],    # WireGuard client tunnel: untrusted + masqueraded like the WAN
    "service_ports": [],       # "udp:51820" opened on the WAN for router services
    "upnp": False,             # miniupnpd chains (upnp_forward + table inet mt_upnp_nat)
    "sqm_active": False,       # CAKE shaping on the WAN: PPE hardware offload would bypass it
    "bridge_isolate": [],      # Wi-Fi interface groups that must not talk to each other via the bridge
}

UPNP_UNIT = "mt3600be-upnp.service"
FULLCONE_TIMEOUT = "30m"


def fullcone_on(cfg: dict) -> bool:
    return bool(cfg.get("nat_enabled", True)) and cfg.get("nat_type") == "nat1"

SAFE_IFACE_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,20}$")
SAFE_PORT_RE = re.compile(r"^\d{1,5}(-\d{1,5})?$")
SAFE_IP_RE = re.compile(r"^[0-9a-fA-F:./]{3,45}$")


def _valid_iface(name: str) -> bool:
    return bool(name and SAFE_IFACE_RE.match(name))


def _valid_port(port) -> bool:
    s = str(port).strip()
    if not SAFE_PORT_RE.match(s):
        return False
    for p in s.split("-"):
        n = int(p)
        if n < 1 or n > 65535:
            return False
    return True


def _valid_ip(ip: str) -> bool:
    """Strict: a real IPv4/IPv6 address or network (every octet 0-255)."""
    try:
        ipaddress.ip_network(str(ip).strip(), strict=False)
        return True
    except ValueError:
        return False


def _valid_ip_regex_unused(ip: str) -> bool:
    return bool(ip and SAFE_IP_RE.match(ip.strip()))


def load_firewall_config() -> dict:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if not FW_CONFIG_FILE.exists():
        save_firewall_config(DEFAULT_FIREWALL, apply_now=False)
        return json.loads(json.dumps(DEFAULT_FIREWALL))
    try:
        data = json.loads(FW_CONFIG_FILE.read_text(encoding="utf-8"))
        merged = json.loads(json.dumps(DEFAULT_FIREWALL))
        merged.update(data)
        # migrate configs from before the br-lan bridge / Wi-Fi STA uplink
        lan = merged.get("lan_ifaces") or []
        if "eth1" in lan and "br-lan" not in lan:
            merged["lan_ifaces"] = ["br-lan"] + lan
        if merged.get("wan_ifaces") == ["eth0"]:
            merged["wan_ifaces"] = ["eth0", "wlsta0"]
        return merged
    except Exception:
        return json.loads(json.dumps(DEFAULT_FIREWALL))


def existing_netdevs() -> set:
    try:
        return set(os.listdir("/sys/class/net"))
    except Exception:
        return set()


def _is_usb_netdev(name: str) -> bool:
    try:
        return "/usb" in os.path.realpath(f"/sys/class/net/{name}/device")
    except Exception:
        return False


def flowtable_devices(cfg: dict, devs: set = None) -> list:
    """Netdevs hooked by the flowtable: with ppe_auto every Ethernet port, Wi-Fi interface and
    USB network adapter that exists right now, else the hand-picked ppe_devices."""
    devs = existing_netdevs() if devs is None else devs
    if cfg.get("ppe_auto", True):
        out = [d for d in ("eth0", "eth1") if not devs or d in devs]
        out += sorted(d for d in devs if d not in out and _valid_iface(d)
                      and (os.path.exists(f"/sys/class/net/{d}/phy80211") or _is_usb_netdev(d)))
        return out
    return [i for i in cfg.get("ppe_devices", ["eth0", "eth1"]) if _valid_iface(i) and (not devs or i in devs)]


def live_ppe_mode(cfg: dict, boot_safe: bool = False) -> str:
    mode = cfg.get("ppe_offload_mode", "hw")
    if (boot_safe or cfg.get("sqm_active")) and mode == "hw":
        mode = "sw"
    return mode


def sync_flowtable() -> dict:
    """Hook netdevs that appeared after the ruleset was loaded (Wi-Fi APs, USB tethering) into the
    live flowtable. Removed netdevs drop out of it by themselves."""
    cfg = load_firewall_config()
    mode = live_ppe_mode(cfg)
    if mode not in ("hw", "sw"):
        return {"ok": True, "added": []}
    res = subprocess.run(["nft", "-j", "list", "flowtable", "inet", "mt_fw", "ft_ppe"], capture_output=True, text=True)
    if res.returncode != 0:
        # early boot (udev fires before nftables.service) or offload off: the next full
        # apply renders every netdev that exists by then
        return {"ok": True, "added": [], "note": "no flowtable loaded"}
    live = set()
    try:
        for obj in json.loads(res.stdout).get("nftables", []):
            dev = (obj.get("flowtable") or {}).get("dev")
            if dev:
                live |= {dev} if isinstance(dev, str) else set(dev)
    except Exception:
        pass
    added, errors = [], []
    flags = " flags offload;" if mode == "hw" else ""
    for d in flowtable_devices(cfg):
        if d in live:
            continue
        r = subprocess.run(["nft", f"add flowtable inet mt_fw ft_ppe {{ hook ingress priority filter; devices = {{ {d} }};{flags} }}"],
                           capture_output=True, text=True)
        (added if r.returncode == 0 else errors).append(d if r.returncode == 0 else f"{d}: {r.stderr.strip()}")
    return {"ok": not errors, "added": added, "errors": errors}


def render_nftables(cfg: dict, boot_safe: bool = False) -> str:
    """boot_safe=True downgrades PPE hardware offload to a software flowtable: that
    variant is what nftables.service loads at boot, so a hardware-offload problem can
    never hang the box before the network is up (HW offload is applied live later)."""
    devs = existing_netdevs()
    wan_ifaces = [i for i in cfg.get("wan_ifaces", ["eth0"]) + cfg.get("extra_wan_ifaces", []) if _valid_iface(i)]
    lan_ifaces = [i for i in cfg.get("lan_ifaces", ["eth1"]) + cfg.get("vpn_ifaces", []) if _valid_iface(i)]
    guest_ifaces = [i for i in cfg.get("guest_ifaces", []) if _valid_iface(i)]
    ppe_mode = live_ppe_mode(cfg, boot_safe)
    ppe_devs = flowtable_devices(cfg, devs)
    if boot_safe:
        # nftables.service runs before the Wi-Fi driver / USB adapters exist: a missing
        # flowtable device fails the WHOLE ruleset (no firewall at all until the WebUI
        # re-applies). Boot with the built-in ports only; ft-sync hooks the rest on hotplug.
        ppe_devs = [d for d in ppe_devs if d in ("eth0", "eth1")]

    wan_set = "{ " + ", ".join(f'"{i}"' for i in wan_ifaces) + " }" if wan_ifaces else ""
    lan_set = "{ " + ", ".join(f'"{i}"' for i in lan_ifaces) + " }" if lan_ifaces else ""
    guest_set = "{ " + ", ".join(f'"{i}"' for i in guest_ifaces) + " }" if guest_ifaces else ""

    lines = [
        "#!/usr/sbin/nft -f",
        "# Managed by MT3600BE WebUI (/etc/mt3600be-webui/firewall.json)",
        "flush ruleset",
        "",
        "table inet mt_fw {",
    ]

    if ppe_mode in ("hw", "sw") and ppe_devs:
        lines.append("    flowtable ft_ppe {")
        lines.append("        hook ingress priority filter")
        lines.append("        devices = { " + ", ".join(ppe_devs) + " }")
        if ppe_mode == "hw":
            lines.append("        flags offload")
        lines.append("    }")
        lines.append("")

    # Input chain
    lines += [
        "    chain input {",
        "        type filter hook input priority filter; policy drop;",
        "        iifname \"lo\" accept",
        "        ct state established,related accept",
        "        ct state invalid drop",
    ]
    if lan_set:
        lines.append(f"        iifname {lan_set} accept")
    if guest_set:
        # guests may only use DHCP / DNS / ICMP on the router itself
        lines.append(f"        iifname {guest_set} udp dport {{ 53, 67, 547 }} accept")
        lines.append(f"        iifname {guest_set} tcp dport 53 accept")
        lines.append(f"        iifname {guest_set} meta l4proto {{ icmp, ipv6-icmp }} accept")
        lines.append(f"        iifname {guest_set} drop")
    if cfg.get("syn_flood_protect", True):
        lines.append("        tcp flags syn / fin,syn,rst,ack limit rate over 100/second burst 200 packets drop")
    if cfg.get("wan_allow_ping", True):
        lines.append("        ip protocol icmp icmp type echo-request limit rate 20/second accept")
        lines.append("        ip6 nexthdr ipv6-icmp accept")
    else:
        lines.append("        ip6 nexthdr ipv6-icmp icmpv6 type { nd-router-advert, nd-neighbor-solicit, nd-neighbor-advert, nd-router-solicit } accept")
    if wan_set:
        lines.append(f"        iifname {wan_set} udp dport 68 accept")
        lines.append(f"        iifname {wan_set} udp dport 546 accept")
        if cfg.get("wan_allow_ssh", False):
            lines.append(f"        iifname {wan_set} tcp dport 22 accept")
        if cfg.get("wan_allow_webui", False):
            lines.append(f"        iifname {wan_set} tcp dport {{ 80, 443 }} accept")
        for sp in cfg.get("service_ports", []):
            m = re.match(r"^(tcp|udp):(\d{1,5})$", str(sp))
            if m and _valid_port(m.group(2)):
                lines.append(f"        iifname {wan_set} {m.group(1)} dport {m.group(2)} accept")

    # Custom input rules
    for r in cfg.get("custom_rules", []):
        if not r.get("enabled", True) or r.get("chain") != "input":
            continue
        rule_str = _build_custom_rule(r)
        if rule_str:
            lines.append(f"        {rule_str}")

    lines.append("    }")
    lines.append("")

    # Forward chain
    lines += [
        "    chain forward {",
        "        type filter hook forward priority filter; policy drop;",
    ]
    if cfg.get("mss_clamping", True):
        lines.append("        tcp flags syn tcp option maxseg size set rt mtu")
    if ppe_mode in ("hw", "sw") and ppe_devs:
        lines.append("        ip protocol { tcp, udp } flow add @ft_ppe")
        lines.append("        ip6 nexthdr { tcp, udp } flow add @ft_ppe")
    lines += [
        "        ct state established,related accept",
        "        ct state invalid drop",
    ]
    if cfg.get("upnp"):
        lines.append("        jump upnp_forward")
    if lan_set:
        lines.append(f"        iifname {lan_set} accept")
    if guest_set and wan_set:
        lines.append(f"        iifname {guest_set} oifname {wan_set} accept")
    # ICMPv6 that IPv6 needs end to end (as OpenWrt's default forward rules)
    lines.append("        meta l4proto ipv6-icmp icmpv6 type { destination-unreachable, packet-too-big, time-exceeded, parameter-problem, echo-request, echo-reply } accept")
    lines.append("        ct status dnat accept")

    for r in cfg.get("custom_rules", []):
        if not r.get("enabled", True) or r.get("chain") != "forward":
            continue
        rule_str = _build_custom_rule(r)
        if rule_str:
            lines.append(f"        {rule_str}")

    lines.append("    }")
    lines.append("")

    if cfg.get("upnp"):
        lines += ["    chain upnp_forward {", "    }", ""]

    # Output chain
    lines += [
        "    chain output {",
        "        type filter hook output priority filter; policy accept;",
        "    }",
        "}",
        "",
        "table ip mt_nat {",
    ]
    fullcone = fullcone_on(cfg) and bool(wan_set)
    if fullcone:
        # Full cone (NAT1) for UDP with stock nftables: every new masqueraded UDP flow records
        # "external port -> LAN ip . port" (delete first, so a port re-used by another host
        # takes the entry over); any WAN host's packet to that port is DNATed back.
        lines += [
            "    map fullcone {",
            "        type inet_service : ipv4_addr . inet_service",
            "        flags dynamic, timeout",
            f"        timeout {FULLCONE_TIMEOUT}",
            "        size 65535",
            "    }",
            "",
        ]
    lines += [
        "    chain prerouting {",
        "        type nat hook prerouting priority dstnat; policy accept;",
    ]

    # Port forwards (DNAT)
    for pf in cfg.get("port_forwards", []):
        if not pf.get("enabled", True):
            continue
        ext_port = str(pf.get("ext_port", "")).strip()
        dst_ip = str(pf.get("dest_ip", "")).strip()
        dst_port = str(pf.get("dest_port", ext_port)).strip()
        proto = pf.get("proto", "tcp").lower()
        iface = pf.get("in_iface", "any").strip()
        if not (_valid_port(ext_port) and _valid_ip(dst_ip) and _valid_port(dst_port)):
            continue
        if ":" in dst_ip:
            continue  # IPv4 DNAT table
        if_clause = ""
        if iface == "any" and wan_set:
            if_clause = f"iifname {wan_set} "
        elif iface != "any" and _valid_iface(iface):
            if_clause = f'iifname "{iface}" '
        protos = ["tcp", "udp"] if proto in ("both", "tcp+udp", "tcp/udp") else [proto]
        for pr in protos:
            if pr not in ("tcp", "udp"):
                continue
            target = f"{dst_ip}:{dst_port}" if "-" not in dst_port else dst_ip
            lines.append(f"        {if_clause}{pr} dport {ext_port} dnat to {target}")

    if fullcone:
        # after the port forwards; never steal the router's own UDP services
        own = {"68", "546"}
        for sp in cfg.get("service_ports", []):
            m = re.match(r"^udp:(\d{1,5})$", str(sp))
            if m and _valid_port(m.group(1)):
                own.add(m.group(1))
        own_set = "{ " + ", ".join(sorted(own, key=int)) + " }"
        lines.append(f"        iifname {wan_set} udp dport != {own_set} dnat ip to udp dport map @fullcone")

    lines += [
        "    }",
        "",
        "    chain postrouting {",
        "        type nat hook postrouting priority srcnat; policy accept;",
    ]
    if cfg.get("nat_enabled", True) and wan_set:
        lines.append(f"        oifname {wan_set} masquerade")
    lines += ["    }"]
    if fullcone:
        # a filter chain after srcnat sees the NAT binding (ct reply proto-dst = external port);
        # "ct status snat" skips the router's own traffic (no address change)
        val = "ct reply proto-dst : ct original ip saddr . ct original proto-src"
        lines += [
            "",
            "    chain fullcone_track {",
            "        type filter hook postrouting priority srcnat + 10; policy accept;",
            f"        oifname {wan_set} meta l4proto udp ct state new ct status snat "
            f"delete @fullcone {{ {val} }} add @fullcone {{ {val} }}",
            "    }",
        ]
    lines += [
        "}",
        "",
    ]
    if cfg.get("upnp"):
        # miniupnpd (nftables backend, inet family) adds its DNAT / SNAT rules to these chains
        lines += [
            "table inet mt_upnp_nat {",
            "    chain prerouting {",
            "        type nat hook prerouting priority dstnat; policy accept;",
            "        jump upnp_prerouting",
            "    }",
            "    chain postrouting {",
            "        type nat hook postrouting priority srcnat; policy accept;",
            "        jump upnp_postrouting",
            "    }",
            "    chain upnp_prerouting {",
            "    }",
            "    chain upnp_postrouting {",
            "    }",
            "}",
            "",
        ]
    groups = [[i for i in g if _valid_iface(i)] for g in cfg.get("bridge_isolate", []) if isinstance(g, list)]
    groups = [g for g in groups if len(g) > 1]
    if groups:
        # Wi-Fi clients of different BSSes (2.4 / 5 GHz) meet in the bridge: ap_isolate alone
        # only separates clients of the same BSS
        lines += ["table bridge mt_br {", "    chain forward {",
                  "        type filter hook forward priority filter; policy accept;"]
        for g in groups:
            s = "{ " + ", ".join(f'"{i}"' for i in g) + " }"
            lines.append(f"        iifname {s} oifname {s} drop")
        lines += ["    }", "}", ""]
    return "\n".join(lines)


def _build_custom_rule(r: dict) -> str:
    action = r.get("action", "accept").lower()
    if action not in ("accept", "drop", "reject"):
        return ""
    parts = []
    iface = str(r.get("in_iface", "")).strip()
    if iface and iface != "any" and _valid_iface(iface):
        parts.append(f'iifname "{iface}"')
    src_ip = str(r.get("src_ip", "")).strip()
    if src_ip and _valid_ip(src_ip):
        fam = "ip6" if ":" in src_ip else "ip"
        parts.append(f"{fam} saddr {src_ip}")
    dst_ip = str(r.get("dst_ip", "")).strip()
    if dst_ip and _valid_ip(dst_ip):
        fam = "ip6" if ":" in dst_ip else "ip"
        parts.append(f"{fam} daddr {dst_ip}")
    proto = str(r.get("proto", "any")).lower().strip()
    dport = str(r.get("dst_port", "")).strip()
    if proto in ("tcp", "udp"):
        if dport and _valid_port(dport):
            parts.append(f"{proto} dport {dport}")
        else:
            parts.append(f"meta l4proto {proto}")
    elif proto in ("tcp+udp", "both") and dport and _valid_port(dport):
        parts.append(f"meta l4proto {{ tcp, udp }} th dport {dport}")
    elif proto == "icmp":
        parts.append("meta l4proto { icmp, ipv6-icmp }")
    parts.append(action)
    return " ".join(parts)


def apply_firewall(cfg: dict) -> dict:
    nft_text = render_nftables(cfg)
    boot_text = render_nftables(cfg, boot_safe=True)
    tmp_path = Path("/tmp/mt3600be-nftables-check.conf")

    # Validate both variants first
    for text in (nft_text, boot_text):
        tmp_path.write_text(text, encoding="utf-8")
        chk = subprocess.run(["nft", "-c", "-f", str(tmp_path)], capture_output=True, text=True)
        if chk.returncode != 0:
            return {"ok": False, "error": chk.stderr.strip() or chk.stdout.strip(), "nft": text}

    # Persist the boot-safe ruleset, then apply the live one (may include HW offload)
    NFT_CONF_FILE.write_text(boot_text, encoding="utf-8")
    tmp_path.write_text(nft_text, encoding="utf-8")
    res = subprocess.run(["nft", "-f", str(tmp_path)], capture_output=True, text=True)
    if res.returncode != 0:
        return {"ok": False, "error": res.stderr.strip() or res.stdout.strip(), "nft": nft_text}

    subprocess.run(["systemctl", "enable", "nftables.service"], capture_output=True)
    if cfg.get("upnp"):
        # "flush ruleset" dropped miniupnpd's rules: restart it, it re-adds them from its lease file
        subprocess.run(["systemctl", "--no-block", "try-restart", UPNP_UNIT], capture_output=True)
    return {"ok": True, "nft": nft_text}


def set_owned(**kw) -> dict:
    """Service managers update their own keys (vpn_ifaces, upnp, ...) and re-apply."""
    cfg = load_firewall_config()
    if all(cfg.get(k) == v for k, v in kw.items()):
        return {"ok": True, "unchanged": True}
    cfg.update(kw)
    return save_firewall_config(cfg, apply_now=True)


def save_firewall_config(cfg: dict, apply_now: bool = True) -> dict:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    FW_CONFIG_FILE.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    if apply_now:
        return apply_firewall(cfg)
    return {"ok": True}


def fullcone_mappings() -> list:
    """Current NAT1 mappings: [{ext_port, ip, port, expires}] (empty when NAT1 is off)."""
    res = subprocess.run(["nft", "-j", "list", "map", "ip", "mt_nat", "fullcone"], capture_output=True, text=True)
    if res.returncode != 0:
        return []
    out = []
    try:
        for obj in json.loads(res.stdout).get("nftables", []):
            for el in (obj.get("map") or {}).get("elem", []) or []:
                key, val = el
                expires = None
                if isinstance(key, dict) and "elem" in key:
                    expires = key["elem"].get("expires")
                    key = key["elem"].get("val")
                conc = (val or {}).get("concat", [])
                if len(conc) == 2:
                    out.append({"ext_port": key, "ip": conc[0], "port": conc[1], "expires": expires})
    except Exception:
        return []
    return sorted(out, key=lambda m: m["ext_port"] if isinstance(m["ext_port"], int) else 0)


def get_live_ruleset() -> str:
    res = subprocess.run(["nft", "list", "ruleset"], capture_output=True, text=True)
    return res.stdout if res.returncode == 0 else res.stderr


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["sync-ft"]:
        r = sync_flowtable()
        print(json.dumps(r))
        sys.exit(0 if r.get("ok") else 1)
    print("usage: firewall_mgr.py sync-ft")
    sys.exit(2)
