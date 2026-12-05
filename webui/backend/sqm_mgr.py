"""SQM (smart queue management) for the GL-MT3600BE: CAKE on the WAN.

Upload: cake as the root qdisc of the WAN L3 interface (eth0 / eth0.VLAN / ppp0 / wlsta0).
Download: the WAN's ingress is redirected to an IFB device that runs a second cake.
PPE hardware flow offload would bypass the qdiscs, so while SQM is on the firewall
downgrades it to the software flowtable (which still goes through the qdiscs).
The pppd ip-up hook and net_mgr.apply re-run start() when the WAN device is recreated.
CLI: sqm_mgr.py start | stop | status
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import net_mgr

CONFIG_DIR = Path("/etc/mt3600be-webui")
SQM_CONFIG_FILE = CONFIG_DIR / "sqm.json"
STATE_FILE = Path("/run/mt3600be/sqm-dev")
IFB = "ifb-wan"
UNIT = "mt3600be-sqm.service"

# link-layer presets -> cake keywords
OVERHEAD = {
    "none": [],
    "ethernet": ["ethernet"],                         # fibre / Ethernet hand-off: 38 B, mpu 84
    "pppoe": ["overhead", "46", "mpu", "84", "noatm"],  # PPPoE over Ethernet (FTTH dial-up)
    "docsis": ["docsis"],                             # cable modem
    "vdsl": ["bridged-ptm"],                          # VDSL2 (PTM)
    "adsl": ["atm", "overhead", "44"],                # ADSL (ATM cells)
}
DIFFSERV = ("diffserv4", "diffserv3", "besteffort")

DEFAULT_CONFIG = {"enabled": False, "download": 0, "upload": 0, "overhead": "ethernet",
                  "diffserv": "diffserv4", "nat": True}


def _run(cmd, timeout=15):
    return net_mgr._run(cmd, timeout)


def load_config() -> dict:
    try:
        raw = json.loads(SQM_CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        raw = {}
    return net_mgr._merge(DEFAULT_CONFIG, raw)


def save_config(cfg: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    net_mgr._write_if_changed(SQM_CONFIG_FILE, json.dumps(cfg, indent=2) + "\n", 0o644)


def validate(cfg: dict) -> str:
    for k in ("download", "upload"):
        v = cfg.get(k)
        if not isinstance(v, int) or not 0 <= v <= 10_000_000:
            return "带宽需是 0-10000000 kbit/s 的整数（0 = 该方向不限速）"
    if cfg["enabled"] and not cfg["download"] and not cfg["upload"]:
        return "启用 SQM 至少要填一个方向的带宽"
    if cfg.get("overhead") not in OVERHEAD:
        return "链路类型无效"
    if cfg.get("diffserv") not in DIFFSERV:
        return "优先级模式无效"
    return ""


def wan_dev() -> str:
    r = net_mgr.roles()
    if r["wan_l3"]:
        return r["wan_l3"]
    return net_mgr.STA_IF  # both ports LAN: the Wi-Fi STA uplink is the WAN


def _exists(dev) -> bool:
    return bool(dev) and Path(f"/sys/class/net/{dev}").exists()


def stop() -> dict:
    devs = {wan_dev()}
    try:
        devs.add(STATE_FILE.read_text().strip())
    except OSError:
        pass
    for d in devs:
        if _exists(d):
            _run(["tc", "qdisc", "del", "dev", d, "root"])
            _run(["tc", "qdisc", "del", "dev", d, "ingress"])
    if _exists(IFB):
        _run(["ip", "link", "del", IFB])
    STATE_FILE.unlink(missing_ok=True)
    return {"ok": True}


def start() -> dict:
    stop()
    cfg = load_config()
    if not cfg["enabled"]:
        return {"ok": True, "note": "disabled"}
    dev = wan_dev()
    if not _exists(dev):
        return {"ok": True, "note": f"{dev} 不存在（WAN 未连接），连上后自动启用"}
    common = [cfg["diffserv"]] + OVERHEAD[cfg["overhead"]]
    errs = []
    if cfg["upload"]:
        cmd = ["tc", "qdisc", "replace", "dev", dev, "root", "cake", "bandwidth", f"{cfg['upload']}kbit"] + common
        cmd += ["dual-srchost", "nat"] if cfg["nat"] else ["triple-isolate"]
        rc, _, err = _run(cmd)
        if rc:
            errs.append(err.strip())
    if cfg["download"]:
        _run(["modprobe", "ifb", "numifbs=0"])
        rc, _, err = _run(["ip", "link", "add", IFB, "type", "ifb"])
        if rc and not _exists(IFB):
            errs.append(err.strip())
        else:
            _run(["ip", "link", "set", IFB, "up"])
            cmd = ["tc", "qdisc", "replace", "dev", IFB, "root", "cake", "bandwidth", f"{cfg['download']}kbit"] + common
            cmd += ["dual-dsthost", "nat", "ingress"] if cfg["nat"] else ["triple-isolate", "ingress"]
            for c in (cmd,
                      ["tc", "qdisc", "replace", "dev", dev, "handle", "ffff:", "ingress"],
                      ["tc", "filter", "replace", "dev", dev, "parent", "ffff:", "protocol", "all", "prio", "10",
                       "matchall", "action", "mirred", "egress", "redirect", "dev", IFB]):
                rc, _, err = _run(c)
                if rc:
                    errs.append(err.strip())
                    break
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(dev + "\n")
    if errs:
        stop()
        return {"ok": False, "error": "; ".join(e for e in errs if e) or "tc 失败"}
    return {"ok": True, "dev": dev}


def _cake_stats(dev) -> dict:
    rc, out, _ = _run(["tc", "-s", "-j", "qdisc", "show", "dev", dev, "root"])
    try:
        q = json.loads(out)[0] if rc == 0 and out.strip() else {}
    except (ValueError, IndexError):
        return {}
    if q.get("kind") != "cake":
        return {}
    opts = q.get("options", {})
    tins = q.get("tins", [])
    return {"bandwidth_kbit": int(opts.get("bandwidth", 0)) * 8 // 1000 if isinstance(opts.get("bandwidth"), int) else 0,
            "bytes": q.get("bytes", 0), "packets": q.get("packets", 0), "drops": q.get("drops", 0),
            "backlog": q.get("backlog", 0), "memory": q.get("memory_used", 0),
            "tins": [{"pk_delay_us": t.get("peak_delay_us", 0), "av_delay_us": t.get("avg_delay_us", 0),
                      "drops": t.get("drops", 0), "ecn": t.get("ecn_mark", 0), "bytes": t.get("sent_bytes", 0)} for t in tins]}


def status() -> dict:
    cfg = load_config()
    dev = wan_dev()
    try:
        active_dev = STATE_FILE.read_text().strip()
    except OSError:
        active_dev = ""
    up = _cake_stats(active_dev) if active_dev and _exists(active_dev) else {}
    down = _cake_stats(IFB) if _exists(IFB) else {}
    _, unit, _ = _run(["systemctl", "is-active", UNIT])
    return {"config": cfg, "wan_dev": dev, "active_dev": active_dev, "service": unit.strip(),
            "upload": up, "download": down, "active": bool(up or down)}


def update(data: dict) -> dict:
    cfg = load_config()
    new = dict(cfg)
    for k in ("enabled", "overhead", "diffserv", "nat"):
        if k in data:
            new[k] = data[k]
    new["enabled"], new["nat"] = bool(new["enabled"]), bool(new["nat"])
    try:
        for k in ("download", "upload"):
            if k in data:
                new[k] = int(float(data[k] or 0))
    except (TypeError, ValueError):
        return {"ok": False, "error": "带宽必须是数字"}
    err = validate(new)
    if err:
        return {"ok": False, "error": err}
    save_config(new)
    return apply(new)


def apply(cfg=None) -> dict:
    cfg = cfg or load_config()
    from firewall_mgr import set_owned
    fw = set_owned(sqm_active=bool(cfg["enabled"]))
    if cfg["enabled"]:
        _run(["systemctl", "enable", UNIT])
        _run(["systemctl", "restart", UNIT])
    else:
        _run(["systemctl", "disable", "--now", UNIT])
        stop()
    st = status()
    ok = bool(fw.get("ok")) and (st["active"] or not cfg["enabled"] or not _exists(st["wan_dev"]))
    res = {"ok": ok, "status": st}
    if not ok:
        _, log, _ = _run(["journalctl", "-u", UNIT, "-n", "5", "--no-pager", "-o", "cat"])
        res["error"] = fw.get("error") or log.strip() or "SQM 启动失败"
    return res


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "start":
        r = start()
        print(json.dumps(r, ensure_ascii=False))
        sys.exit(0 if r.get("ok") else 1)
    elif cmd == "stop":
        print(json.dumps(stop()))
    else:
        print(json.dumps(status(), ensure_ascii=False, indent=2))
