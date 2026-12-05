"""Wi-Fi AP (hostapd) + STA uplink (wpa_supplicant) manager for the GL-MT3600BE.

MT7990 via mt76/mt7996e is ONE wiphy (phy0) with a 2.4 GHz and a 5 GHz radio. Each radio
allows a single channel, so an AP and a STA on the same band must share the channel:
when the STA uplink is connected the AP of that band follows the STA's channel.

Interfaces: wl2g / wl5g (AP, bridged into br-lan by hostapd), wlsta0 (STA = extra WAN).
Generated configs live in /run/mt3600be (tmpfs); the source of truth is wifi.json.
CLI (used by mt3600be-wifi and the timer):  wifi_mgr.py apply | sta-check | status
"""

import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

CONFIG_DIR = Path("/etc/mt3600be-webui")
WIFI_CONFIG_FILE = CONFIG_DIR / "wifi.json"
RUN_DIR = Path("/run/mt3600be")
SWITCH_OFF_FLAG = RUN_DIR / "switch-wifi-off"
APPLY_STATE = RUN_DIR / "wifi-apply.json"
def _phy() -> str:
    """The MT7990 wiphy: phy0 at boot, phyN after a driver reload."""
    try:
        names = sorted(os.listdir("/sys/class/ieee80211"))
    except OSError:
        names = []
    return names[0] if names else "phy0"

LAN_BRIDGE = "br-lan"
GUEST_BR = "br-guest"
AP_IFACE = {"2g": "wl2g", "5g": "wl5g"}
STA_IFACE = "wlsta0"
AP_UNIT = "mt3600be-hostapd@{}.service"
STA_UNIT = "mt3600be-wpa.service"
STA_CONNECT_WAIT = 25

CH_2G = list(range(1, 14))
CH_5G = [36, 40, 44, 48, 52, 56, 60, 64, 100, 104, 108, 112, 116, 120, 124, 128, 132, 136, 140, 144,
         149, 153, 157, 161, 165]
GROUP_80 = {42: range(36, 49), 58: range(52, 65), 106: range(100, 113), 122: range(116, 129),
            138: range(132, 145), 155: range(149, 162)}
GROUP_160 = {50: range(36, 65), 114: range(100, 129)}
ENCRYPTIONS = ("psk2", "sae-mixed", "sae", "none")
MODES = ("be", "ax")  # be = Wi-Fi 7 (EHT, hostapd 2.12), ax = Wi-Fi 6 only
HOSTAPD = "/usr/local/sbin/hostapd"  # hostapd 2.12.1 built with CONFIG_IEEE80211BE
STA_ENCRYPTIONS = ("auto", "none")

DEFAULT_CONFIG = {
    "country": "CN",
    "radios": {
        "2g": {"enabled": False, "ssid": "MT3600BE", "key": "", "encryption": "sae-mixed",
               "channel": "auto", "width": 20, "hidden": False, "mode": "be", "txpower": 0},
        "5g": {"enabled": False, "ssid": "MT3600BE-5G", "key": "", "encryption": "sae-mixed",
               "channel": 36, "width": 80, "hidden": False, "mode": "be", "txpower": 0},
    },
    "sta": {"enabled": False, "ssid": "", "key": "", "encryption": "auto", "band": "5g"},
    # isolate: Wi-Fi clients can't reach each other (same BSS: ap_isolate, across bands: bridge rule)
    "isolate": False,
    # MAC filter for every BSS (main + guest): off | allow (only listed) | deny (listed blocked)
    "macfilter": {"mode": "off", "list": []},
    # APs off from `off` to `on` (next day when on <= off), starting on the listed weekdays (1 = Mon)
    "schedule": {"enabled": False, "days": [1, 2, 3, 4, 5, 6, 7], "off": "00:00", "on": "07:00"},
}
SCHEDULE_OFF_FLAG = RUN_DIR / "schedule-wifi-off"
MAC_FILE = {"allow": RUN_DIR / "hostapd.accept", "deny": RUN_DIR / "hostapd.deny"}
TXPOWER_MAX = {"2g": 30, "5g": 30}
HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")

_apply_lock = threading.Lock()


# ----------------------------------------------------------------------------- helpers
def _run(cmd, timeout=15):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except Exception as e:  # noqa: BLE001
        return 1, "", str(e)


def _read(path, default=""):
    try:
        return Path(path).read_text(encoding="utf-8", errors="ignore").strip()
    except Exception:  # noqa: BLE001
        return default


def driver_loaded() -> bool:
    return Path(f"/sys/class/ieee80211/{_phy()}").exists()


def _iface_exists(name) -> bool:
    return Path(f"/sys/class/net/{name}").exists()


def _mac(offset: int, local: bool = False) -> str:
    base = _read(f"/sys/class/ieee80211/{_phy()}/macaddress", "02:00:00:00:00:00")
    b = [int(x, 16) for x in base.split(":")]
    b[5] = (b[5] + offset) & 0xFF
    if local:
        b[0] |= 0x02
    return ":".join(f"{x:02x}" for x in b)


IFACE_MAC = {"wl2g": (0, False), "wl5g": (1, False), STA_IFACE: (0, True)}


def _ensure_iface(name, kind):
    off, local = IFACE_MAC[name]
    want = _mac(off, local)
    if _iface_exists(name):
        # an interface left with the phy's base MAC (e.g. created while hostapd already had it
        # up) clashes with wl2g: "Name not unique on network" -> fix it while down
        if _read(f"/sys/class/net/{name}/address").lower() != want:
            _run(["ip", "link", "set", name, "down"])
            _run(["ip", "link", "set", name, "address", want])
        return True, ""
    rc, _, err = _run(["iw", "phy", _phy(), "interface", "add", name, "type", kind])
    if rc != 0:
        return False, err.strip() or f"iw interface add {name} failed"
    _run(["ip", "link", "set", name, "address", want])
    return True, ""


def _del_iface(name):
    if _iface_exists(name):
        _run(["iw", "dev", name, "del"])


def _svc(action, unit):
    return _run(["systemctl", action, unit], timeout=30)


# ----------------------------------------------------------------------------- config
def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        raw = json.loads(WIFI_CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        raw = {}
    if isinstance(raw.get("country"), str):
        cfg["country"] = raw["country"]
    for band in ("2g", "5g"):
        cfg["radios"][band].update((raw.get("radios") or {}).get(band) or {})
    cfg["sta"].update(raw.get("sta") or {})
    if isinstance(raw.get("isolate"), bool):
        cfg["isolate"] = raw["isolate"]
    for k in ("macfilter", "schedule"):
        if isinstance(raw.get(k), dict):
            cfg[k].update(raw[k])
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = WIFI_CONFIG_FILE.with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, WIFI_CONFIG_FILE)
    os.sync()


def _valid_ssid(s) -> str:
    if not isinstance(s, str) or not s:
        return "SSID 不能为空"
    if len(s.encode("utf-8")) > 32:
        return "SSID 最长 32 字节（一个汉字占 3 字节）"
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in s):
        return "SSID 不能包含控制字符"
    return ""


def _valid_key(k) -> str:
    if not isinstance(k, str) or not 8 <= len(k) <= 63:
        return "密码长度需 8-63 个字符"
    if any(not 0x20 <= ord(c) <= 0x7E for c in k):
        return "密码只能包含英文字母、数字和半角符号"
    return ""


def center_for(band, channel, width):
    """Return the VHT/HE center channel index for 80/160 MHz, None if impossible, 0 if n/a."""
    if band == "2g" or width <= 40:
        return 0
    groups = GROUP_80 if width == 80 else GROUP_160
    for center, rng in groups.items():
        if channel in rng:
            return center
    return None


def validate_radio(band, r) -> str:
    if r.get("encryption") not in ENCRYPTIONS:
        return "加密方式无效"
    err = _valid_ssid(r.get("ssid"))
    if err:
        return err
    if r["encryption"] != "none":
        err = _valid_key(r.get("key"))
        if err:
            return err
    width = r.get("width")
    if width not in ((20, 40) if band == "2g" else (20, 40, 80, 160)):
        return "频宽无效"
    ch = r.get("channel")
    if ch != "auto":
        if not isinstance(ch, int) or ch not in (CH_2G if band == "2g" else CH_5G):
            return "信道无效"
        if band == "5g" and ch == 165 and width > 20:
            return "165 信道只支持 20 MHz"
        if center_for(band, ch, width) is None:
            return f"信道 {ch} 不支持 {width} MHz（160 MHz 只能用 36-64 / 100-128）"
    if r.get("mode", "be") not in MODES:
        return "无线标准无效"
    if not isinstance(r.get("hidden", False), bool) or not isinstance(r.get("enabled", False), bool):
        return "参数类型错误"
    tx = r.get("txpower", 0)
    if not isinstance(tx, int) or not (tx == 0 or 1 <= tx <= TXPOWER_MAX[band]):
        return "发射功率无效（0 = 自动 / 最大）"
    return ""


def validate_extras(cfg) -> str:
    mf = cfg["macfilter"]
    if mf.get("mode") not in ("off", "allow", "deny"):
        return "MAC 过滤模式无效"
    if not isinstance(mf.get("list"), list) or len(mf["list"]) > 256:
        return "MAC 列表无效"
    seen = set()
    for e in mf["list"]:
        if not isinstance(e, dict) or not MAC_RE.match(str(e.get("mac", ""))):
            return f"MAC 地址无效：{e.get('mac') if isinstance(e, dict) else e}"
        if e["mac"] in seen:
            return f"MAC 重复：{e['mac']}"
        seen.add(e["mac"])
        if len(str(e.get("name", ""))) > 40:
            return "备注最长 40 个字符"
    if mf["mode"] == "allow" and not mf["list"]:
        return "白名单模式下列表不能为空（否则所有设备都连不上）"
    sc = cfg["schedule"]
    if not HHMM_RE.match(str(sc.get("off", ""))) or not HHMM_RE.match(str(sc.get("on", ""))):
        return "时间格式需为 HH:MM"
    if sc["off"] == sc["on"]:
        return "关闭和开启时间不能相同"
    days = sc.get("days")
    if not isinstance(days, list) or not days or any(d not in range(1, 8) for d in days):
        return "请至少选择一天"
    if not isinstance(sc.get("enabled"), bool) or not isinstance(cfg.get("isolate"), bool):
        return "参数类型错误"
    return ""


def schedule_off_now(sc, now=None) -> bool:
    """True when `now` falls in an off window (a window may run past midnight)."""
    if not sc.get("enabled"):
        return False
    import datetime as dt
    now = now or dt.datetime.now()
    oh, om = map(int, sc["off"].split(":"))
    nh, nm = map(int, sc["on"].split(":"))
    for back in (0, 1):
        day = (now - dt.timedelta(days=back)).date()
        if day.isoweekday() not in sc["days"]:
            continue
        start = dt.datetime.combine(day, dt.time(oh, om))
        end = dt.datetime.combine(day, dt.time(nh, nm))
        if end <= start:
            end += dt.timedelta(days=1)
        if start <= now < end:
            return True
    return False


# ----------------------------------------------------------------------------- hostapd
def _ht40_plus(band, ch) -> bool:
    if band == "2g":
        return ch <= 7
    if ch >= 149:
        return ((ch - 149) // 4) % 2 == 0
    return ((ch - 36) // 4) % 2 == 0


def _freq_to_chan(freq: int) -> int:
    if freq == 2484:
        return 14
    if freq < 3000:
        return (freq - 2407) // 5
    return (freq - 5000) // 5


def hostapd_conf(band, r, country, follow=None, isolate=False, macmode="off") -> str:
    """follow = {"channel", "width", "center"} of the connected STA on this band."""
    L = [f"interface={AP_IFACE[band]}", "driver=nl80211", f"bridge={LAN_BRIDGE}",
         "ctrl_interface=/run/hostapd", "ctrl_interface_group=0",
         f"ssid2={r['ssid'].encode('utf-8').hex()}", "utf8_ssid=1",
         f"country_code={country}", "ieee80211d=1", "wmm_enabled=1",
         "ieee80211n=1", "ieee80211ax=1", "beacon_int=100", "max_num_sta=128",
         "logger_syslog=-1", "logger_syslog_level=2", "logger_stdout=-1", "logger_stdout_level=2"]
    if follow:
        ch, width, center = follow["channel"], follow["width"], follow.get("center", 0)
    else:
        ch = 0 if r["channel"] == "auto" else r["channel"]
        width = r["width"]
        center = 0 if ch == 0 else center_for(band, ch, width)
    ht = ["[SHORT-GI-20]", "[SHORT-GI-40]", "[LDPC]"]
    if band == "2g":
        L += ["hw_mode=g", f"channel={ch}"]
        if width >= 40:
            plus = (center > ch) if (follow and center) else _ht40_plus(band, ch or 1)
            ht.insert(0, "[HT40+]" if plus else "[HT40-]")
    else:
        L += ["hw_mode=a", f"channel={ch}", "ieee80211ac=1", "ieee80211h=1"]
        if width >= 40:
            ht.insert(0, "[HT40+]" if _ht40_plus(band, ch or 36) else "[HT40-]")
        vht = ["[RXLDPC]", "[SHORT-GI-80]"]
        chw = {20: 0, 40: 0, 80: 1, 160: 2}[width]
        if width == 160:
            vht += ["[VHT160]", "[SHORT-GI-160]"]
        L += [f"vht_capab={''.join(vht)}", f"vht_oper_chwidth={chw}", f"he_oper_chwidth={chw}"]
        if chw and center:
            L += [f"vht_oper_centr_freq_seg0_idx={center}", f"he_oper_centr_freq_seg0_idx={center}"]
        if r.get("mode", "be") == "be":
            L.append(f"eht_oper_chwidth={chw}")
            if chw and center:
                L.append(f"eht_oper_centr_freq_seg0_idx={center}")
    if r.get("mode", "be") == "be":
        # Wi-Fi 7 (EHT); with PMF (WPA3 / mixed) hostapd also turns on beacon protection
        L += ["ieee80211be=1", "eht_su_beamformer=1", "eht_su_beamformee=1", "eht_mu_beamformer=1"]
    L.append(f"ht_capab={''.join(ht)}")
    if ch == 0:
        L += ["acs_num_scans=3", "acs_exclude_dfs=1"]
    if r.get("hidden"):
        L.append("ignore_broadcast_ssid=1")
    if isolate:
        L.append("ap_isolate=1")
    L += _sec_lines(r["encryption"], r.get("key", ""))
    L += _acl_lines(macmode)
    g = guest_config()
    if g and band in g.get("bands", []):
        # guest BSS on the same radio: own SSID, bridged into the isolated br-guest
        L += ["", f"bss={AP_IFACE[band]}-guest", f"bssid={_mac(2 if band == '2g' else 3)}",
              f"bridge={GUEST_BR}", "ctrl_interface=/run/hostapd", "ctrl_interface_group=0",
              f"ssid2={g['ssid'].encode('utf-8').hex()}", "utf8_ssid=1", "wmm_enabled=1",
              "ap_isolate=1", "max_num_sta=64"]
        L += _sec_lines(g.get("encryption", "sae-mixed"), g.get("key", ""))
        L += _acl_lines(macmode)
    return "\n".join(L) + "\n"


def _acl_lines(mode):
    if mode == "allow":
        return ["macaddr_acl=1", f"accept_mac_file={MAC_FILE['allow']}"]
    if mode == "deny":
        return ["macaddr_acl=0", f"deny_mac_file={MAC_FILE['deny']}"]
    return []


def _write_mac_files(mf):
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    for mode, path in MAC_FILE.items():
        text = "".join(f"{e['mac']}\n" for e in mf["list"]) if mf["mode"] == mode else ""
        path.write_text(text, encoding="utf-8")


def _sec_lines(enc, key):
    if enc == "none":
        return []
    L = ["wpa=2", "rsn_pairwise=CCMP", f"wpa_passphrase={key}"]
    if enc == "psk2":
        L.append("wpa_key_mgmt=WPA-PSK")
    elif enc == "sae-mixed":
        L += ["wpa_key_mgmt=WPA-PSK SAE", "ieee80211w=1", "sae_require_mfp=1", "sae_pwe=2"]
    else:
        L += ["wpa_key_mgmt=SAE", "ieee80211w=2", "sae_pwe=2"]
    return L


def guest_config():
    """Guest network settings (from net_mgr's network.json) when enabled, else None."""
    try:
        import net_mgr
        g = net_mgr.load_config()["guest"]
    except Exception:  # noqa: BLE001
        return None
    if not g.get("enabled") or not g.get("ssid"):
        return None
    if g.get("encryption") != "none" and not 8 <= len(g.get("key") or "") <= 63:
        return None
    return g


def wpa_conf(sta, country) -> str:
    L = ["ctrl_interface=/run/wpa_supplicant", "ctrl_interface_group=0", f"country={country}",
         "sae_pwe=2", "network={", f"\tssid={sta['ssid'].encode('utf-8').hex()}", "\tscan_ssid=1"]
    if sta.get("encryption") == "none":
        L.append("\tkey_mgmt=NONE")
    else:
        L += ["\tkey_mgmt=WPA-PSK WPA-PSK-SHA256 SAE", "\tieee80211w=1", f"\tpsk=\"{sta['key']}\""]
    L.append("}")
    return "\n".join(L) + "\n"


def _write_secret(path: Path, text: str):
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(RUN_DIR, 0o700)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


# ----------------------------------------------------------------------------- status
def _iw_info(name) -> dict:
    _, out, _ = _run(["iw", "dev", name, "info"])
    info = {}
    m = re.search(r"channel (\d+) \((\d+) MHz\), width: (\d+) MHz(?:.*?center1: (\d+) MHz)?", out)
    if m:
        freq = int(m.group(2))
        info = {"channel": int(m.group(1)), "freq": freq, "width": int(m.group(3)),
                "center_freq": int(m.group(4) or freq)}
        info["center"] = _freq_to_chan(info["center_freq"])
        info["band"] = "2g" if freq < 3000 else "5g"
    m = re.search(r"ssid (.+)", out)
    if m:
        info["ssid"] = _unescape(m.group(1).strip())
    m = re.search(r"txpower ([\d.]+) dBm", out)
    if m:
        info["txpower_dbm"] = float(m.group(1))
    return info


def _unescape(s: str) -> str:
    try:
        raw = re.sub(rb"\\x([0-9a-fA-F]{2})", lambda m: bytes([int(m.group(1), 16)]), s.encode("latin-1", "backslashreplace"))
        return raw.decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return s


def _neighbors() -> dict:
    rc, out, _ = _run(["ip", "-j", "neigh", "show"])
    res = {}
    try:
        for n in json.loads(out) if rc == 0 and out.strip() else []:
            if n.get("lladdr") and "." in n.get("dst", ""):
                res[n["lladdr"].lower()] = n["dst"]
    except Exception:  # noqa: BLE001
        pass
    return res


def stations(name) -> list:
    _, out, _ = _run(["iw", "dev", name, "station", "dump"])
    neigh = _neighbors()
    res, cur = [], None
    for line in out.splitlines():
        m = re.match(r"^Station ([0-9a-f:]{17})", line)
        if m:
            cur = {"mac": m.group(1), "ip": neigh.get(m.group(1), "")}
            res.append(cur)
            continue
        if cur is None or ":" not in line:
            continue
        k, v = (x.strip() for x in line.split(":", 1))
        if k == "signal":
            mm = re.match(r"(-?\d+)", v)
            cur["signal_dbm"] = int(mm.group(1)) if mm else None
        elif k in ("tx bitrate", "rx bitrate"):
            mm = re.match(r"([\d.]+) MBit/s(.*)", v)
            key = k.split()[0] + "_rate"
            cur[key] = float(mm.group(1)) if mm else 0.0
            if k == "tx bitrate" and mm:
                mode = re.search(r"\b(EHT|HE|VHT)-MCS", mm.group(2))
                cur["mode"] = {"EHT": "Wi-Fi 7", "HE": "Wi-Fi 6", "VHT": "Wi-Fi 5"}.get(mode.group(1), "") if mode else ("Wi-Fi 4" if "MCS" in mm.group(2) else "")
                ww = re.search(r"(\d+)MHz", mm.group(2))
                cur["width"] = int(ww.group(1)) if ww else 20
        elif k == "connected time":
            mm = re.match(r"(\d+)", v)
            cur["connected_s"] = int(mm.group(1)) if mm else 0
        elif k in ("rx bytes", "tx bytes"):
            cur[k.replace(" ", "_")] = int(v) if v.isdigit() else 0
    return res


def _unit_state(unit) -> str:
    _, out, _ = _run(["systemctl", "is-active", unit])
    return out.strip() or "unknown"


def _unit_log(unit, n=6) -> list:
    _, out, _ = _run(["journalctl", "-u", unit, "-n", str(n), "--no-pager", "-o", "cat"])
    return [l for l in out.splitlines() if l.strip() and "rfkill" not in l][-n:]


def sta_status() -> dict:
    st = {"iface": STA_IFACE, "exists": _iface_exists(STA_IFACE), "service": _unit_state(STA_UNIT),
          "state": "", "connected": False}
    if not st["exists"]:
        return st
    rc, out, _ = _run(["wpa_cli", "-p", "/run/wpa_supplicant", "-i", STA_IFACE, "status"])
    if rc == 0:
        kv = dict(l.split("=", 1) for l in out.splitlines() if "=" in l)
        st.update(state=kv.get("wpa_state", ""), bssid=kv.get("bssid", ""), ssid=_unescape(kv.get("ssid", "")),
                  ip=kv.get("ip_address", ""), key_mgmt=kv.get("key_mgmt", ""))
        st["connected"] = st["state"] == "COMPLETED"
    if st["connected"]:
        st.update(_iw_info(STA_IFACE))
        _, link, _ = _run(["iw", "dev", STA_IFACE, "link"])
        m = re.search(r"signal: (-?\d+)", link)
        st["signal_dbm"] = int(m.group(1)) if m else None
        m = re.search(r"tx bitrate: ([\d.]+)", link)
        st["tx_rate"] = float(m.group(1)) if m else 0.0
        rc, out, _ = _run(["ip", "-4", "-o", "addr", "show", "dev", STA_IFACE])
        m = re.search(r"inet (\S+)", out)
        st["ipv4"] = m.group(1) if m else ""
    return st


def status() -> dict:
    cfg = load_config()
    aps = {}
    for band, name in AP_IFACE.items():
        unit = AP_UNIT.format(band)
        ap = {"iface": name, "exists": _iface_exists(name), "service": _unit_state(unit),
              "enabled": cfg["radios"][band]["enabled"]}
        if ap["exists"]:
            ap.update(_iw_info(name))
            ap["up"] = "ssid" in ap
            ap["stations"] = stations(name) if ap["up"] else []
        if ap["service"] not in ("active", "inactive") or (ap["enabled"] and not ap.get("up")):
            ap["log"] = _unit_log(unit)
        aps[band] = ap
    try:
        last_apply = json.loads(_read(str(APPLY_STATE), "{}"))
    except ValueError:
        last_apply = {}
    return {"config": cfg, "aps": aps, "sta": sta_status(), "driver_loaded": driver_loaded(),
            "switch_off": SWITCH_OFF_FLAG.exists(), "applying": _apply_lock.locked(),
            "schedule_off": SCHEDULE_OFF_FLAG.exists() and cfg["schedule"].get("enabled"),
            "last_apply": last_apply}


# ----------------------------------------------------------------------------- scan
def scan() -> dict:
    if not driver_loaded():
        return {"ok": False, "error": "Wi-Fi 驱动未加载"}
    created = False
    if not _iface_exists(STA_IFACE):
        ok, err = _ensure_iface(STA_IFACE, "managed")
        if not ok:
            return {"ok": False, "error": err}
        created = True
    _run(["ip", "link", "set", STA_IFACE, "up"])
    rc, out, err = _run(["iw", "dev", STA_IFACE, "scan"], timeout=30)
    if rc != 0:  # busy: a running wpa_supplicant may be scanning; use its cached results
        rc, out, err = _run(["iw", "dev", STA_IFACE, "scan", "dump"], timeout=10)
    if created and not load_config()["sta"]["enabled"]:
        _del_iface(STA_IFACE)
    if rc != 0:
        return {"ok": False, "error": err.strip() or "扫描失败"}
    nets, cur = [], None
    for line in out.splitlines():
        m = re.match(r"^BSS ([0-9a-f:]{17})", line)
        if m:
            cur = {"bssid": m.group(1), "ssid": "", "freq": 0, "signal_dbm": -100, "security": "open"}
            nets.append(cur)
            continue
        if cur is None:
            continue
        s = line.strip()
        if s.startswith("freq:"):
            cur["freq"] = int(float(s.split()[1]))
        elif s.startswith("signal:"):
            cur["signal_dbm"] = int(float(s.split()[1]))
        elif s.startswith("SSID:"):
            cur["ssid"] = _unescape(s[5:].strip())
        elif s.startswith("RSN:") or s.startswith("WPA:"):
            if cur["security"] == "open":
                cur["security"] = "WPA2" if s.startswith("RSN") else "WPA"
        elif "Authentication suites:" in s:
            if "SAE" in s:
                cur["security"] = "WPA2/WPA3" if "PSK" in s else "WPA3"
    best = {}
    for n in nets:
        if not n["ssid"] or "\x00" in n["ssid"]:
            continue
        n["band"] = "2g" if n["freq"] < 3000 else "5g"
        n["channel"] = _freq_to_chan(n["freq"])
        key = (n["ssid"], n["band"])
        if key not in best or n["signal_dbm"] > best[key]["signal_dbm"]:
            best[key] = n
    return {"ok": True, "networks": sorted(best.values(), key=lambda x: -x["signal_dbm"])}


# ----------------------------------------------------------------------------- apply
def _sta_wait(seconds) -> dict:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        st = sta_status()
        if st.get("connected") and st.get("channel"):
            return st
        time.sleep(1)
    return {}


APPLY_LOCK_FILE = "/run/mt3600be/wifi-apply.lock"


def apply() -> dict:
    """Bring APs / STA in line with wifi.json. Blocking (up to ~30 s with a STA).
    Serialised in-process (WebUI threads) and across processes (the driver loader runs
    `wifi_mgr.py apply` on its own, e.g. right after a WED switch reload)."""
    with _apply_lock:
        os.makedirs(os.path.dirname(APPLY_LOCK_FILE), exist_ok=True)
        with open(APPLY_LOCK_FILE, "w") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            return _apply()


def apply_async() -> None:
    threading.Thread(target=apply, daemon=True).start()


def _apply() -> dict:
    t0 = time.monotonic()   # not wall time: the first NTP sync jumps the clock at boot
    result = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "ok": True, "notes": []}
    if not driver_loaded():
        result.update(ok=False, notes=["Wi-Fi 驱动未加载"])
        _save_apply(result)
        return result
    cfg = load_config()
    country = cfg["country"] if re.match(r"^[A-Z]{2}$", cfg.get("country", "")) else "CN"
    _run(["iw", "reg", "set", country])
    off = SWITCH_OFF_FLAG.exists()
    if off:
        result["notes"].append("拨钮设置为关闭 Wi-Fi")
    sta = cfg["sta"]
    sta_on = bool(sta["enabled"] and sta.get("ssid") and not off)
    follow = None
    if sta_on:
        # the STA must be free to pick the upstream channel: stop the AP on its band first
        _svc("stop", AP_UNIT.format(sta.get("band", "5g")))
        ok, err = _ensure_iface(STA_IFACE, "managed")
        if ok:
            _write_secret(RUN_DIR / "wpa-wlsta0.conf", wpa_conf(sta, country))
            _svc("reset-failed", STA_UNIT)
            _svc("restart", STA_UNIT)
            st = _sta_wait(STA_CONNECT_WAIT)
            if st:
                follow = {"band": st["band"], "channel": st["channel"], "width": st["width"], "center": st["center"]}
                result["notes"].append(f"上级 Wi-Fi 已连接：信道 {st['channel']} / {st['width']} MHz，同频段 AP 跟随该信道")
            else:
                result["notes"].append("上级 Wi-Fi 未连上（密码/信号？），AP 按设置信道启动，稍后自动重试")
        else:
            result["ok"] = False
            result["notes"].append(f"STA 接口创建失败: {err}")
    else:
        _svc("stop", STA_UNIT)
        _del_iface(STA_IFACE)
    if not validate_extras(cfg):
        _sync_schedule_flag(cfg)
    sched_off = SCHEDULE_OFF_FLAG.exists() and cfg["schedule"].get("enabled")
    if sched_off and not off:
        result["notes"].append("定时关闭时段：AP 已关闭（无线上网 STA 不受影响）")
    extras_ok = not validate_extras(cfg)
    macmode = cfg["macfilter"]["mode"] if extras_ok else "off"
    if extras_ok:
        _write_mac_files(cfg["macfilter"])
    isolate = bool(cfg["isolate"]) and extras_ok
    for band in ("2g", "5g"):
        r, unit, name = cfg["radios"][band], AP_UNIT.format(band), AP_IFACE[band]
        if r["enabled"] and not off and not sched_off and not validate_radio(band, r):
            fol = follow if follow and follow["band"] == band else None
            if fol and fol["width"] > (40 if band == "2g" else 160):
                fol = dict(fol, width=40 if band == "2g" else 160)
            _write_secret(RUN_DIR / f"hostapd-{band}.conf",
                          hostapd_conf(band, r, country, fol, isolate=isolate, macmode=macmode))
            ok, err = _ensure_iface(name, "__ap")
            if not ok:
                result["ok"] = False
                result["notes"].append(f"{band} 接口创建失败: {err}")
                continue
            # mac80211 keeps the per-interface user power level across hostapd restarts
            tx = r.get("txpower", 0)
            _run(["iw", "dev", name, "set", "txpower"] + (["fixed", str(tx * 100)] if tx else ["auto"]))
            _svc("reset-failed", unit)  # frequent re-applies must not hit StartLimitBurst
            _svc("restart", unit)
        else:
            _svc("stop", unit)
            _del_iface(name)
    try:
        from firewall_mgr import set_owned
        fw = set_owned(bridge_isolate=bridge_groups(cfg))
        if not fw.get("ok"):
            result["notes"].append(f"隔离规则应用失败: {fw.get('error', '')}")
    except Exception as e:  # noqa: BLE001
        result["notes"].append(f"隔离规则应用失败: {e}")
    result["seconds"] = round(time.monotonic() - t0, 1)
    _save_apply(result)
    return result


def bridge_groups(cfg) -> list:
    """Clients of different BSSes meet in the bridge: block that too (guests always, LAN BSSes
    when isolate is on). Rendered by firewall_mgr as table bridge mt_br."""
    groups = [[f"{AP_IFACE[b]}-guest" for b in ("2g", "5g")]] if guest_config() else []
    if cfg.get("isolate") and not validate_extras(cfg):
        groups.append([AP_IFACE[b] for b in ("2g", "5g")])
    return groups


def _save_apply(result):
    try:
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        APPLY_STATE.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def sta_check() -> dict:
    """Timer hook: re-run apply when the STA uplink is configured but not connected."""
    cfg = load_config()
    if not cfg["sta"]["enabled"] or SWITCH_OFF_FLAG.exists() or not driver_loaded():
        return {"ok": True, "action": "none"}
    if sta_status().get("connected"):
        return {"ok": True, "action": "connected"}
    if _sta_wait(20):  # wpa_supplicant may still be retrying on its own
        return {"ok": True, "action": "connected"}
    return {"ok": True, "action": "reapplied", "result": apply()}


# ----------------------------------------------------------------------------- webui API
def update(data: dict) -> dict:
    action = data.get("action", "")
    cfg = load_config()
    if action == "save_ap":
        band = data.get("band")
        if band not in ("2g", "5g"):
            return {"ok": False, "error": "频段无效"}
        r = dict(cfg["radios"][band])
        for k in ("enabled", "ssid", "key", "encryption", "channel", "width", "hidden", "mode", "txpower"):
            if k in data:
                r[k] = data[k]
        if isinstance(r.get("txpower"), str):
            r["txpower"] = int(r["txpower"]) if r["txpower"].isdigit() else -1
        if isinstance(r.get("channel"), str) and r["channel"].isdigit():
            r["channel"] = int(r["channel"])
        if isinstance(r.get("width"), str) and r["width"].isdigit():
            r["width"] = int(r["width"])
        if r.get("encryption") == "none":
            r["key"] = ""
        err = validate_radio(band, r)
        if err:
            return {"ok": False, "error": err}
        cfg["radios"][band] = r
        save_config(cfg)
        apply_async()
        return {"ok": True, "status": status()}
    if action == "save_sta":
        s = dict(cfg["sta"])
        for k in ("enabled", "ssid", "key", "encryption", "band"):
            if k in data:
                s[k] = data[k]
        if s.get("band") not in ("2g", "5g") or s.get("encryption") not in STA_ENCRYPTIONS:
            return {"ok": False, "error": "参数无效"}
        if not isinstance(s.get("enabled"), bool):
            return {"ok": False, "error": "参数类型错误"}
        if s["enabled"] or s.get("ssid"):
            err = _valid_ssid(s.get("ssid"))
            if err:
                return {"ok": False, "error": err}
            if s["encryption"] != "none":
                err = _valid_key(s.get("key"))
                if err:
                    return {"ok": False, "error": err}
        if s["encryption"] == "none":
            s["key"] = ""
        cfg["sta"] = s
        save_config(cfg)
        apply_async()
        return {"ok": True, "status": status()}
    if action == "scan":
        return scan()
    if action == "apply":
        apply_async()
        return {"ok": True, "status": status()}
    if action in ("save_extras", "block_mac", "unblock_mac"):
        new = json.loads(json.dumps(cfg))
        if action == "save_extras":
            if "isolate" in data:
                new["isolate"] = bool(data["isolate"])
            if isinstance(data.get("macfilter"), dict):
                mf = data["macfilter"]
                new["macfilter"] = {"mode": mf.get("mode", "off"),
                                    "list": [{"mac": str(e.get("mac", "")).strip().lower().replace("-", ":"),
                                              "name": str(e.get("name", "")).strip()}
                                             for e in mf.get("list", []) if isinstance(e, dict)]}
            if isinstance(data.get("schedule"), dict):
                sc = data["schedule"]
                new["schedule"] = {"enabled": bool(sc.get("enabled")), "off": str(sc.get("off", "")),
                                   "on": str(sc.get("on", "")),
                                   "days": sorted({int(d) for d in sc.get("days", []) if str(d).isdigit()})}
        else:
            mac = str(data.get("mac", "")).strip().lower().replace("-", ":")
            if not MAC_RE.match(mac):
                return {"ok": False, "error": "MAC 地址无效"}
            mf = new["macfilter"]
            if action == "block_mac":
                if mf["mode"] == "allow":
                    mf["list"] = [e for e in mf["list"] if e["mac"] != mac]
                else:
                    mf["mode"] = "deny"
                    if not any(e["mac"] == mac for e in mf["list"]):
                        mf["list"].append({"mac": mac, "name": str(data.get("name", ""))[:40]})
            else:
                mf["list"] = [e for e in mf["list"] if e["mac"] != mac]
        err = validate_extras(new)
        if err:
            return {"ok": False, "error": err}
        save_config(new)
        if action == "block_mac" and _block_live(new, mac):
            return {"ok": True, "live": True, "status": status()}
        _sync_schedule_flag(new)
        apply_async()
        return {"ok": True, "status": status()}
    return {"ok": False, "error": "unknown action"}


def _block_live(cfg, mac) -> bool:
    """Deny list already active in the running hostapds: add the MAC and kick it, no restart."""
    if cfg["macfilter"]["mode"] != "deny" or _apply_lock.locked():
        return False
    _write_mac_files(cfg["macfilter"])
    done = False
    for band, iface in AP_IFACE.items():
        conf = _read(str(RUN_DIR / f"hostapd-{band}.conf"))
        if "deny_mac_file=" not in conf or _unit_state(AP_UNIT.format(band)) != "active":
            if cfg["radios"][band]["enabled"] and _iface_exists(iface):
                return False      # running without the deny list: needs a restart
            continue
        for bss in (iface, f"{iface}-guest"):
            if not _iface_exists(bss):
                continue
            rc, out, _ = _run(["hostapd_cli", "-p", "/run/hostapd", "-i", bss, "deny_acl", "ADD_MAC", mac])
            if rc != 0 or "OK" not in out:
                return False
            _run(["hostapd_cli", "-p", "/run/hostapd", "-i", bss, "deauthenticate", mac])
            done = True
    return done


def _sync_schedule_flag(cfg) -> bool:
    """Set / clear the schedule flag; True when it changed."""
    want = schedule_off_now(cfg["schedule"])
    have = SCHEDULE_OFF_FLAG.exists()
    if want == have:
        return False
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    if want:
        SCHEDULE_OFF_FLAG.write_text("1\n")
    else:
        SCHEDULE_OFF_FLAG.unlink(missing_ok=True)
    return True


def schedule_check() -> dict:
    """Timer hook (every minute): switch the APs at the schedule's edges."""
    cfg = load_config()
    if _sync_schedule_flag(cfg):
        return {"ok": True, "action": "off" if SCHEDULE_OFF_FLAG.exists() else "on", "result": apply()}
    return {"ok": True, "action": "none"}


def set_country(cc: str) -> None:
    cfg = load_config()
    cfg["country"] = cc
    save_config(cfg)




# ----------------------------------------------------------------------------- A-MPDU watchdog
def _sta_dump_min(text):
    """Yield (mac, tx_bytes, tx_bitrate) from `iw dev X station dump`."""
    mac = txb = None
    rate = ""
    for line in text.splitlines():
        m = re.match(r"^Station ([0-9a-f:]{17})", line)
        if m:
            if mac:
                yield mac, txb or 0, rate
            mac, txb, rate = m.group(1), None, ""
            continue
        s = line.strip()
        if s.startswith("tx bytes:"):
            txb = int(s.split(":", 1)[1].strip() or 0)
        elif s.startswith("tx bitrate:"):
            rate = s.split(":", 1)[1].strip()
    if mac:
        yield mac, txb or 0, rate


def ba_watchdog(interval=2.0, min_bytes=2_000_000, cooldown_s=8.0):
    """Workaround for the MT7990 firmware (mt76 2026-11): after a client's power-save /
    off-channel cycle (e.g. a Windows roaming scan) or a reassociation, the firmware sometimes
    stops A-MPDU aggregation towards that station - one MPDU per PPDU, ~70 Mbps, reported TX
    rate 6 Mbps - until the client's next PS cycle (~30 s). mac80211 and the firmware still hold
    the BA session, and re-sending the rate table or the BA session does not help; a short
    burst of AP-originated ICMP echo to the station reliably brings aggregation back (tested
    on a Realtek RTL8922AE Wi-Fi 7 client).
    Trigger: an HT/HE/EHT station receiving >= min_bytes per interval at a legacy (non-MCS) rate."""
    prev, hold = {}, {}
    while True:
        now = time.monotonic()
        phy = _phy()
        for iface in AP_IFACE.values():
            if not _iface_exists(iface):
                continue
            _, out, _ = _run(["iw", "dev", iface, "station", "dump"])
            for mac, txb, rate in _sta_dump_min(out):
                key = (iface, mac)
                last = prev.get(key)
                prev[key] = txb
                if last is None or txb < last or "MCS" in rate or hold.get(key, 0) > now:
                    continue
                if txb - last < min_bytes:
                    continue
                d = Path(f"/sys/kernel/debug/ieee80211/{phy}/netdev:{iface}/stations/{mac}")
                if "supported" not in _read(str(d / "ht_capa")):
                    continue  # a real legacy (11a/g) client: nothing to fix
                hold[key] = now + cooldown_s
                ip = _neighbors().get(mac)
                if not ip:
                    print(f"A-MPDU stall: {iface} {mac} at '{rate}' but no IPv4 known", flush=True)
                    continue
                subprocess.Popen(["ping", "-c", "5", "-i", "0.2", "-W", "1", "-q", "-I", LAN_BRIDGE, ip],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                print(f"A-MPDU stall: {iface} {mac} ({ip}) at '{rate}' moving {(txb - last) // 1000} kB/"
                      f"{interval:g}s -> ICMP kick", flush=True)
        time.sleep(interval)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "apply":
        print(json.dumps(apply(), ensure_ascii=False))
    elif cmd == "ba-watchdog":
        ba_watchdog()
    elif cmd == "sta-check":
        print(json.dumps(sta_check(), ensure_ascii=False))
    elif cmd == "schedule-check":
        print(json.dumps(schedule_check(), ensure_ascii=False))
    else:
        print(json.dumps(status(), ensure_ascii=False, indent=2))
