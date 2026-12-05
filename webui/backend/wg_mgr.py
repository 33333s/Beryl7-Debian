"""WireGuard for the GL-MT3600BE (systemd-networkd + wireguard-tools).

Server (wg0): remote access into the LAN. The router generates the keys of every peer so it
can hand out a ready-made client config / QR code; wg0 is trusted like the LAN and its UDP
port is opened on the WAN.
Client (wgc0): connect to a remote WireGuard server (paste a wg-quick .conf). With a default
route in AllowedIPs the LAN's IPv4 traffic goes through the tunnel (policy routing, table
51820, the router's own traffic stays on the WAN); otherwise only the remote subnets are
routed. wgc0 is an untrusted, masqueraded WAN-like interface.

Source of truth: /etc/mt3600be-webui/wireguard.json (0600, holds private keys).
CLI: wg_mgr.py apply | status
"""

import base64
import ipaddress
import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

import net_mgr

CONFIG_DIR = Path("/etc/mt3600be-webui")
WG_CONFIG_FILE = CONFIG_DIR / "wireguard.json"
NETWORKD_DIR = Path("/etc/systemd/network")
SERVER_IF, CLIENT_IF = "wg0", "wgc0"
CLIENT_TABLE = 51820
FILES = {
    "server_netdev": NETWORKD_DIR / "30-wg0.netdev",
    "server_network": NETWORKD_DIR / "30-wg0.network",
    "client_netdev": NETWORKD_DIR / "32-wgc0.netdev",
    "client_network": NETWORKD_DIR / "32-wgc0.network",
}
KEY_RE = re.compile(r"^[A-Za-z0-9+/]{42}[AEIMQUYcgkosw480]=$")
NAME_RE = re.compile(r"^[^\x00-\x1f\x7f\"\\]{1,32}$")
HOST_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}$")

DEFAULT_CONFIG = {
    "server": {"enabled": False, "port": 51820, "address": "10.8.0.1/24", "endpoint": "",
               "dns": "", "client_route": "full", "private_key": "", "peers": []},
    "client": {"enabled": False, "private_key": "", "address": "", "dns": "", "mtu": 1420,
               "peer_public_key": "", "preshared_key": "", "endpoint": "", "allowed_ips": "0.0.0.0/0",
               "keepalive": 25},
}


# ----------------------------------------------------------------------------- helpers
def _run(cmd, timeout=20, inp=None):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=inp)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except Exception as e:  # noqa: BLE001
        return 1, "", str(e)


def genkey() -> str:
    rc, out, _ = _run(["wg", "genkey"])
    if rc == 0 and KEY_RE.match(out.strip()):
        return out.strip()
    # fallback: a clamped X25519 private key (same as wg genkey)
    b = bytearray(secrets.token_bytes(32))
    b[0] &= 248
    b[31] = (b[31] & 127) | 64
    return base64.b64encode(bytes(b)).decode()


def pubkey(priv: str) -> str:
    rc, out, _ = _run(["wg", "pubkey"], inp=priv + "\n")
    return out.strip() if rc == 0 else ""


def genpsk() -> str:
    return base64.b64encode(secrets.token_bytes(32)).decode()


def _nets(s, allow_v6=True):
    """'a, b c' -> [ip_network...] or None on any invalid entry."""
    out = []
    for part in re.split(r"[\s,]+", str(s or "").strip()):
        if not part:
            continue
        try:
            n = ipaddress.ip_network(part, strict=False)
        except ValueError:
            return None
        if n.version == 6 and not allow_v6:
            return None
        out.append(n)
    return out


def _ifaces(s):
    out = []
    for part in re.split(r"[\s,]+", str(s or "").strip()):
        if not part:
            continue
        try:
            out.append(ipaddress.ip_interface(part if "/" in part else part + ("/128" if ":" in part else "/32")))
        except ValueError:
            return None
    return out


def _endpoint_ok(ep: str) -> bool:
    m = re.match(r"^\[([0-9a-fA-F:]+)\]:(\d{1,5})$", ep) or re.match(r"^([^:\[\]]+):(\d{1,5})$", ep)
    if not m or not 1 <= int(m.group(2)) <= 65535:
        return False
    host = m.group(1)
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return bool(HOST_RE.match(host)) and not host.startswith("-")


def _host_or_endpoint_ok(ep: str) -> bool:
    """'host', 'host:port', 'v4', 'v6', '[v6]:port'."""
    if _endpoint_ok(ep):
        return True
    try:
        ipaddress.ip_address(ep)
        return True
    except ValueError:
        return bool(HOST_RE.match(ep)) and not ep.startswith("-")


def _with_port(ep: str, port: int) -> str:
    if _endpoint_ok(ep):
        return ep
    return f"[{ep}]:{port}" if ":" in ep else f"{ep}:{port}"


def _write_secret_unit(path: Path, text: str) -> bool:
    """networkd reads .netdev files as user systemd-network: root:systemd-network 0640."""
    changed = net_mgr._write_if_changed(path, text, 0o640)
    try:
        import grp
        os.chown(path, 0, grp.getgrnam("systemd-network").gr_gid)
    except (KeyError, OSError):
        pass
    return changed


# ----------------------------------------------------------------------------- config
def load_config() -> dict:
    try:
        raw = json.loads(WG_CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        raw = {}
    cfg = net_mgr._merge(DEFAULT_CONFIG, raw)
    if not isinstance(cfg["server"].get("peers"), list):
        cfg["server"]["peers"] = []
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = WG_CONFIG_FILE.with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, WG_CONFIG_FILE)


def _lan_nets():
    ncfg = net_mgr.load_config()
    nets = [ipaddress.IPv4Interface(ncfg["lan"]["address"]).network]
    if ncfg["guest"].get("enabled"):
        nets.append(ipaddress.IPv4Interface(ncfg["guest"]["address"]).network)
    return ncfg, nets


def validate(cfg: dict) -> str:
    s, c = cfg["server"], cfg["client"]
    ncfg, lan_nets = _lan_nets()
    if s["enabled"] or s["peers"]:
        if not isinstance(s.get("port"), int) or not 1 <= s["port"] <= 65535:
            return "WireGuard 监听端口无效"
        try:
            itf = ipaddress.IPv4Interface(s.get("address"))
        except ValueError:
            return "WireGuard 服务器地址无效（例：10.8.0.1/24）"
        if not 16 <= itf.network.prefixlen <= 30 or itf.ip in (itf.network.network_address, itf.network.broadcast_address):
            return "WireGuard 服务器地址需是 /16-/30 网段内的主机地址"
        if any(itf.network.overlaps(n) for n in lan_nets):
            return "WireGuard 网段不能和 LAN / 访客网段重叠"
        if s.get("endpoint") and not _host_or_endpoint_ok(s["endpoint"]):
            return "对外地址无效（域名或 IP，可带 :端口）"
        if s.get("dns") and _nets(s["dns"]) is None:
            return "下发给客户端的 DNS 无效"
        if s.get("client_route") not in ("full", "lan"):
            return "客户端路由方式无效"
        names, ips = set(), {itf.ip}
        for p in s["peers"]:
            if not NAME_RE.match(p.get("name", "")):
                return "客户端名称无效（1-32 个字符）"
            if p["name"] in names:
                return f"客户端名称重复：{p['name']}"
            names.add(p["name"])
            if not KEY_RE.match(p.get("public_key", "")):
                return f"{p['name']} 的公钥无效"
            try:
                ip = ipaddress.IPv4Address(p.get("ip"))
            except ValueError:
                return f"{p['name']} 的地址无效"
            if ip not in itf.network or ip in ips or ip == itf.network.broadcast_address:
                return f"{p['name']} 的地址必须在 {itf.network} 内且不重复"
            ips.add(ip)
            if _nets(p.get("routes", "")) is None:
                return f"{p['name']} 的子网路由无效"
    if c["enabled"]:
        if not KEY_RE.match(c.get("private_key", "")):
            return "客户端私钥无效"
        if not KEY_RE.match(c.get("peer_public_key", "")):
            return "服务器公钥无效"
        if c.get("preshared_key") and not KEY_RE.match(c["preshared_key"]):
            return "预共享密钥无效"
        addrs = _ifaces(c.get("address"))
        if not addrs:
            return "隧道地址无效（例：10.0.0.2/32）"
        if any(a.network.overlaps(n) for a in addrs if a.version == 4 for n in lan_nets):
            return "隧道地址不能和 LAN / 访客网段重叠"
        if not _endpoint_ok(str(c.get("endpoint", ""))):
            return "服务器地址无效（host:port）"
        allowed = _nets(c.get("allowed_ips"))
        if not allowed:
            return "AllowedIPs 无效"
        if c.get("dns") and _nets(c["dns"]) is None:
            return "DNS 无效"
        if not isinstance(c.get("keepalive"), int) or not 0 <= c["keepalive"] <= 65535:
            return "保活间隔无效"
        if not isinstance(c.get("mtu"), int) or not 1280 <= c["mtu"] <= 1500:
            return "MTU 需在 1280-1500"
    return ""


def _full_tunnel(c) -> bool:
    return any(n.prefixlen == 0 and n.version == 4 for n in (_nets(c.get("allowed_ips")) or []))


# ----------------------------------------------------------------------------- render
def render(cfg: dict) -> dict:
    s, c = cfg["server"], cfg["client"]
    files = {k: None for k in FILES}
    if s["enabled"] and s.get("private_key"):
        L = ["[NetDev]", f"Name={SERVER_IF}", "Kind=wireguard", "MTUBytes=1420", "",
             "[WireGuard]", f"PrivateKey={s['private_key']}", f"ListenPort={s['port']}", "RouteTable=main"]
        for p in s["peers"]:
            if not p.get("enabled", True):
                continue
            allowed = [f"{p['ip']}/32"] + [str(n) for n in _nets(p.get("routes", "")) or []]
            L += ["", "[WireGuardPeer]", f"# {p['name']}", f"PublicKey={p['public_key']}",
                  f"AllowedIPs={','.join(allowed)}"]
            if p.get("preshared_key"):
                L.append(f"PresharedKey={p['preshared_key']}")
        files["server_netdev"] = "\n".join(L) + "\n"
        files["server_network"] = "\n".join([
            "[Match]", f"Name={SERVER_IF}", "", "[Link]", "RequiredForOnline=no", "", "[Network]",
            f"Address={s['address']}", "IPv4Forwarding=yes", "LinkLocalAddressing=no", ""])
    if c["enabled"]:
        full = _full_tunnel(c)
        L = ["[NetDev]", f"Name={CLIENT_IF}", "Kind=wireguard", f"MTUBytes={c['mtu']}", "",
             "[WireGuard]", f"PrivateKey={c['private_key']}", f"RouteTable={CLIENT_TABLE if full else 'main'}",
             "", "[WireGuardPeer]", f"PublicKey={c['peer_public_key']}", f"Endpoint={c['endpoint']}",
             f"AllowedIPs={','.join(str(n) for n in _nets(c['allowed_ips']))}"]
        if c.get("preshared_key"):
            L.append(f"PresharedKey={c['preshared_key']}")
        if c.get("keepalive"):
            L.append(f"PersistentKeepalive={c['keepalive']}")
        files["client_netdev"] = "\n".join(L) + "\n"
        N = ["[Match]", f"Name={CLIENT_IF}", "", "[Link]", "RequiredForOnline=no", "", "[Network]",
             "IPv4Forwarding=yes", "LinkLocalAddressing=no"]
        N += [f"Address={a.with_prefixlen}" for a in _ifaces(c["address"])]
        if full:
            ncfg, lan_nets = _lan_nets()
            # main table first, but without its default route: local / LAN / VPN routes still win
            N += ["", "[RoutingPolicyRule]", "Table=main", "SuppressPrefixLength=0", "Priority=31000"]
            for n in lan_nets[:1]:
                N += ["", "[RoutingPolicyRule]", f"From={n}", f"Table={CLIENT_TABLE}", "Priority=31001"]
        files["client_network"] = "\n".join(N) + "\n"
    return {FILES[k]: v for k, v in files.items()}


# ----------------------------------------------------------------------------- apply
def apply(cfg=None) -> dict:
    cfg = cfg or load_config()
    err = validate(cfg)
    if err:
        return {"ok": False, "error": err}
    changed = set()
    for path, text in render(cfg).items():
        if text is None:
            if path.exists():
                path.unlink()
                changed.add(path)
        elif _write_secret_unit(path, text):
            changed.add(path)
    # networkd does not rewrite an existing WireGuard netdev: recreate it when its file changed
    for ifname, keys in ((SERVER_IF, ("server_netdev", "server_network")), (CLIENT_IF, ("client_netdev", "client_network"))):
        if any(FILES[k] in changed for k in keys) and Path(f"/sys/class/net/{ifname}").exists():
            _run(["ip", "link", "del", ifname])
    if changed:
        _run(["networkctl", "reload"])
    s, c = cfg["server"], cfg["client"]
    from firewall_mgr import set_owned
    fw = set_owned(vpn_ifaces=[SERVER_IF] if s["enabled"] else [],
                   extra_wan_ifaces=[CLIENT_IF] if c["enabled"] else [],
                   service_ports=[f"udp:{s['port']}"] if s["enabled"] else [])
    return {"ok": bool(fw.get("ok")), "changed": sorted(str(p) for p in changed), "firewall_error": fw.get("error", "")}


# ----------------------------------------------------------------------------- status
def wg_dump() -> dict:
    rc, out, _ = _run(["wg", "show", "all", "dump"])
    res = {}
    for line in out.splitlines() if rc == 0 else []:
        f = line.split("\t")
        if len(f) == 5:
            res[f[0]] = {"public_key": f[2], "port": int(f[3]) if f[3].isdigit() else 0, "peers": {}}
        elif len(f) == 9 and f[0] in res:
            res[f[0]]["peers"][f[1]] = {
                "endpoint": "" if f[3] == "(none)" else f[3], "allowed_ips": f[4],
                "handshake": int(f[5]) if f[5].isdigit() else 0,
                "rx": int(f[6]) if f[6].isdigit() else 0, "tx": int(f[7]) if f[7].isdigit() else 0}
    return res


def suggest_endpoint() -> str:
    try:
        import ddns_mgr
        for e in ddns_mgr.load_config()["entries"]:
            if e.get("enabled") and e.get("host"):
                return e["host"]
        return ddns_mgr.public_ip(4, max_age=1800)
    except Exception:  # noqa: BLE001
        pass
    return ""


def status() -> dict:
    cfg = load_config()
    s, c = cfg["server"], cfg["client"]
    dump = wg_dump()
    now = int(time.time())
    srv = dump.get(SERVER_IF, {})
    peers = []
    for p in s["peers"]:
        live = srv.get("peers", {}).get(p["public_key"], {})
        hs = live.get("handshake", 0)
        peers.append({"id": p["id"], "name": p["name"], "ip": p["ip"], "routes": p.get("routes", ""),
                      "enabled": p.get("enabled", True), "endpoint": live.get("endpoint", ""),
                      "handshake_ago": now - hs if hs else None, "online": bool(hs and now - hs < 180),
                      "rx": live.get("rx", 0), "tx": live.get("tx", 0)})
    cl = dump.get(CLIENT_IF, {})
    cpeer = next(iter(cl.get("peers", {}).values()), {}) if cl else {}
    chs = cpeer.get("handshake", 0)
    safe_c = {k: v for k, v in c.items() if k not in ("private_key", "preshared_key")}
    safe_c["private_key_set"] = bool(c.get("private_key"))
    safe_c["preshared_key_set"] = bool(c.get("preshared_key"))
    return {
        "server": {**{k: v for k, v in s.items() if k not in ("private_key", "peers")},
                   "public_key": pubkey(s["private_key"]) if s.get("private_key") else "",
                   "up": SERVER_IF in dump, "peers": peers, "suggest_endpoint": suggest_endpoint() if not s.get("endpoint") else ""},
        "client": {**safe_c, "up": CLIENT_IF in dump, "full_tunnel": _full_tunnel(c),
                   "public_key": pubkey(c["private_key"]) if c.get("private_key") else "",
                   "endpoint_live": cpeer.get("endpoint", ""), "handshake_ago": now - chs if chs else None,
                   "connected": bool(chs and now - chs < 180), "rx": cpeer.get("rx", 0), "tx": cpeer.get("tx", 0)},
    }


# ----------------------------------------------------------------------------- peer config
def peer_conf(cfg: dict, pid: str):
    s = cfg["server"]
    p = next((x for x in s["peers"] if x["id"] == pid), None)
    if not p or not p.get("private_key"):
        return None, "找不到该客户端（或它是导入的公钥，没有私钥）"
    endpoint = s.get("endpoint") or suggest_endpoint()
    if not endpoint:
        return None, "请先填写「对外地址」（公网 IP 或 DDNS 域名）"
    endpoint = _with_port(endpoint, s["port"])
    ncfg, lan_nets = _lan_nets()
    lan_ip = str(ipaddress.IPv4Interface(ncfg["lan"]["address"]).ip)
    srv_net = ipaddress.IPv4Interface(s["address"]).network
    if s.get("client_route") == "lan":
        allowed = ", ".join([str(srv_net), str(lan_nets[0])])
    else:
        allowed = "0.0.0.0/0, ::/0"
    L = ["[Interface]", f"# {p['name']}", f"PrivateKey = {p['private_key']}", f"Address = {p['ip']}/32",
         f"DNS = {s.get('dns') or lan_ip}", "", "[Peer]", f"PublicKey = {pubkey(s['private_key'])}"]
    if p.get("preshared_key"):
        L.append(f"PresharedKey = {p['preshared_key']}")
    L += [f"Endpoint = {endpoint}", f"AllowedIPs = {allowed}", "PersistentKeepalive = 25"]
    return "\n".join(L) + "\n", ""


def qr_svg(text: str) -> str:
    rc, out, _ = _run(["qrencode", "-t", "SVG", "-l", "L", "-m", "2", "-o", "-"], inp=text)
    return out if rc == 0 else ""


def parse_wg_quick(text: str) -> dict:
    """[Interface]/[Peer] of a wg-quick .conf -> client fields (first peer only)."""
    sec, iface, peer = None, {}, {}
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        m = re.match(r"^\[(\w+)\]$", line)
        if m:
            sec = m.group(1).lower()
            if sec == "peer" and peer:
                sec = "skip"
            continue
        if "=" not in line:
            continue
        k, v = (x.strip() for x in line.split("=", 1))
        k = k.lower()
        if sec == "interface":
            iface[k] = v if k not in iface else iface[k] + ", " + v
        elif sec == "peer":
            peer[k] = v if k not in peer else peer[k] + ", " + v
    out = {"private_key": iface.get("privatekey", ""), "address": iface.get("address", ""),
           "dns": ", ".join(x for x in re.split(r"[\s,]+", iface.get("dns", "")) if re.match(r"^[0-9a-fA-F:.]+$", x)),
           "peer_public_key": peer.get("publickey", ""), "preshared_key": peer.get("presharedkey", ""),
           "endpoint": peer.get("endpoint", ""), "allowed_ips": peer.get("allowedips", "")}
    try:
        out["mtu"] = int(iface.get("mtu", 1420))
    except ValueError:
        out["mtu"] = 1420
    try:
        out["keepalive"] = int(peer.get("persistentkeepalive", 25))
    except ValueError:
        out["keepalive"] = 25
    return out


# ----------------------------------------------------------------------------- webui API
def _next_ip(s) -> str:
    itf = ipaddress.IPv4Interface(s["address"])
    used = {itf.ip} | {ipaddress.IPv4Address(p["ip"]) for p in s["peers"]}
    for h in itf.network.hosts():
        if h not in used:
            return str(h)
    return ""


def update(data: dict) -> dict:
    action = data.get("action", "")
    cfg = load_config()
    new = json.loads(json.dumps(cfg))
    s, c = new["server"], new["client"]
    extra = {}
    if action == "save_server":
        for k in ("enabled", "endpoint", "dns", "client_route"):
            if k in data:
                s[k] = data[k] if k != "enabled" else bool(data[k])
        s["endpoint"] = str(s.get("endpoint") or "").strip()
        s["dns"] = str(s.get("dns") or "").strip()
        if "address" in data:
            new_addr = str(data["address"]).strip()
            if new_addr != s["address"] and s["peers"]:
                return {"ok": False, "error": "已有客户端时不能改网段，请先删除客户端"}
            s["address"] = new_addr
        try:
            s["port"] = int(data.get("port", s["port"]))
        except (TypeError, ValueError):
            return {"ok": False, "error": "端口必须是整数"}
        if s["enabled"] and not s.get("private_key"):
            s["private_key"] = genkey()
    elif action == "regen_server_key":
        s["private_key"] = genkey()
    elif action == "add_peer":
        if not s.get("private_key"):
            s["private_key"] = genkey()
        name = str(data.get("name", "")).strip()
        ip = str(data.get("ip") or "").strip() or _next_ip(s)
        priv = genkey()
        peer = {"id": secrets.token_hex(4), "name": name, "ip": ip, "routes": str(data.get("routes", "")).strip(),
                "enabled": True, "private_key": priv, "public_key": pubkey(priv), "preshared_key": genpsk()}
        if data.get("public_key"):  # bring your own key: no config / QR export then
            peer.update(private_key="", public_key=str(data["public_key"]).strip())
        s["peers"].append(peer)
        extra["id"] = peer["id"]
    elif action == "del_peer":
        s["peers"] = [p for p in s["peers"] if p["id"] != data.get("id")]
    elif action == "toggle_peer":
        for p in s["peers"]:
            if p["id"] == data.get("id"):
                p["enabled"] = bool(data.get("enabled"))
    elif action == "peer_conf":
        text, err = peer_conf(cfg, str(data.get("id", "")))
        if err:
            return {"ok": False, "error": err}
        return {"ok": True, "conf": text, "svg": qr_svg(text)}
    elif action in ("save_client", "import_client"):
        src = parse_wg_quick(str(data.get("text", ""))) if action == "import_client" else data
        if action == "import_client" and not src.get("private_key"):
            return {"ok": False, "error": "没有找到 [Interface] PrivateKey，配置文件不完整"}
        for k in ("address", "dns", "peer_public_key", "endpoint", "allowed_ips"):
            if k in src:
                c[k] = str(src[k] or "").strip()
        for k in ("private_key", "preshared_key"):
            if src.get(k):          # empty = keep the stored secret
                c[k] = str(src[k]).strip()
        if data.get("clear_psk"):
            c["preshared_key"] = ""
        for k in ("mtu", "keepalive"):
            if k in src:
                try:
                    c[k] = int(src[k])
                except (TypeError, ValueError):
                    return {"ok": False, "error": "MTU / 保活间隔必须是整数"}
        if "enabled" in data:
            c["enabled"] = bool(data["enabled"])
    else:
        return {"ok": False, "error": f"unknown action {action}"}
    err = validate(new)
    if err:
        return {"ok": False, "error": err}
    save_config(new)
    res = apply(new)
    return {**res, **extra, "status": status()}


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "apply":
        print(json.dumps(apply(), ensure_ascii=False))
    else:
        print(json.dumps(status(), ensure_ascii=False, indent=2))
