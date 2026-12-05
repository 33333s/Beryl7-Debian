"""Hardware and OS control operations for GL.iNet GL-MT3600BE Native Debian WebUI.

Adapted from the er2-debian WebUI (MIT). Hardware pages map to MT7987A + MT7990:
  accel   - MediaTek PPE (ppe0/ppe1) nft flowtable offload, WED, IRQ/RPS, sysctls
  cpu     - mtk-cpufreq (0.5-2.0 GHz), pwm-fan (thermal cooling device), status LEDs
  wifi    - MT7990 (PCI 14c3:7993) via mt76/mt7996e: radios, bands, temps, regdomain
  ports   - eth0 WAN (RTL8221B 2.5G), eth1 LAN (MT7987 internal 2.5G PHY)
  storage - SPI-NAND / NMBM / UBI health, UBIFS root, USB mass storage
"""

import ipaddress
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from firewall_mgr import (
    flowtable_devices,
    fullcone_mappings,
    live_ppe_mode,
    get_live_ruleset,
    load_firewall_config,
    save_firewall_config,
)
from telemetry import count_ppe_bound, find_hwmon, is_wifi_iface
import wifi_mgr
import net_mgr

SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9_.:-]{1,32}$")
SAFE_CIDR_RE = re.compile(r"^[0-9a-fA-F:./]{3,45}$")
SAFE_HOST_RE = re.compile(r"^[a-zA-Z0-9._:-]{1,128}$")
SAFE_DEV_RE = re.compile(r"^/dev/sd[a-z]\d*$")          # USB mass storage only
SAFE_MNT_RE = re.compile(r"^/mnt/[a-zA-Z0-9_-]{1,32}$")

WAN_IFACE = "eth0"
LAN_IFACE = "eth1"          # physical LAN port (member of br-lan)
LAN_BRIDGE = "br-lan"       # L3 LAN interface: eth1 + Wi-Fi APs
ETH_PORTS = {
    WAN_IFACE: {"role": "WAN", "phy": "Realtek RTL8221B 2.5G (external, C45)"},
    LAN_IFACE: {"role": "LAN", "phy": "MediaTek MT7987 2.5GbE (internal)"},
}
LAN_NET_FILE = Path("/etc/systemd/network/10-lan.network")
WAN_NET_FILE = Path("/etc/systemd/network/20-wan.network")
RESOLVED_LAN_FILE = Path("/etc/systemd/resolved.conf.d/10-lan.conf")
CONFIG_DIR = Path("/etc/mt3600be-webui")


def _run(cmd: list, timeout: int = 10) -> tuple:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "Command timed out"
    except Exception as e:
        return 1, "", str(e)


def _read(path: str, default: str = "") -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="ignore").strip()
    except Exception:
        return default


def _read_int(path: str, default: int = 0) -> int:
    try:
        return int(_read(path))
    except Exception:
        return default


def _write(path: str, val: str) -> tuple:
    try:
        Path(path).write_text(str(val), encoding="utf-8")
        return True, ""
    except Exception as e:
        return False, str(e)


def _dmesg_lines(pattern: str, limit: int = 20) -> list:
    rc, out, _ = _run(["dmesg"])
    if rc != 0:
        return []
    rx = re.compile(pattern, re.I)
    return [re.sub(r"^\[\s*[\d.]+\]\s*", "", l) for l in out.splitlines() if rx.search(l)][:limit]


def wifi_ifaces() -> list:
    try:
        return sorted(n for n in os.listdir("/sys/class/net") if is_wifi_iface(n))
    except Exception:
        return []


# -----------------------------------------------------------------------------
# Crash guard: risky operations (PPE HW offload, IRQ affinity, CPU hotplug, boot-time
# re-apply) write a marker to flash first and remove it once they returned. If the box
# hangs and gets reset by the watchdog / softlockup panic, the marker survives and the
# next WebUI start enters safe mode instead of re-applying the culprit.
# -----------------------------------------------------------------------------
STATE_DIR = Path("/var/lib/mt3600be-webui")
GUARD_FILE = STATE_DIR / "pending-apply"
SAFE_MODE_FILE = STATE_DIR / "last-safe-mode"


def guard_begin(what: str) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(GUARD_FILE, "w", encoding="utf-8") as f:
        f.write(f"{int(__import__('time').time())} {what}\n")
        f.flush()
        os.fsync(f.fileno())
    os.sync()


def guard_end() -> None:
    try:
        GUARD_FILE.unlink()
        os.sync()
    except FileNotFoundError:
        pass


def guard_pending() -> str:
    return _read(str(GUARD_FILE))


def enter_safe_mode(reason: str) -> None:
    """Disable the settings that can hang the SoC; keep everything else."""
    fw_cfg = load_firewall_config()
    if fw_cfg.get("ppe_offload_mode") == "hw":
        fw_cfg["ppe_offload_mode"] = "sw"
        save_firewall_config(fw_cfg, apply_now=False)
    hw_cfg = load_hw_config()
    hw_cfg["irq_balance"] = False
    save_hw_config(hw_cfg)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    SAFE_MODE_FILE.write_text(f"{__import__('time').strftime('%Y-%m-%d %H:%M:%S')} after: {reason}\n", encoding="utf-8")
    os.sync()


def _persist_sysctl(updates: dict):
    conf = Path("/etc/sysctl.d/99-mt3600be-webui.conf")
    existing = {}
    if conf.exists():
        for line in conf.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                existing[k.strip()] = v.strip()
    existing.update(updates)
    conf.write_text("\n".join(f"{k} = {v}" for k, v in existing.items()) + "\n", encoding="utf-8")


def _eth_irqs() -> list:
    irqs = []
    for line in _read("/proc/interrupts").splitlines():
        if any(tag in line for tag in ("ethernet", "mt7996e", "xhci")):
            parts = line.split()
            if len(parts) >= 6 and parts[0].endswith(":"):
                irq_num = parts[0].rstrip(":")
                cpus = [int(x) for x in parts[1:5] if x.isdigit()]
                irqs.append({
                    "irq": irq_num,
                    "cpus": cpus + [0] * (4 - len(cpus)),
                    "name": parts[-1],
                    "affinity": _read(f"/proc/irq/{irq_num}/smp_affinity_list"),
                })
    return irqs


def _balance_irqs():
    for idx, irq in enumerate(i for i in _eth_irqs() if "xhci" not in i["name"]):
        _write(f"/proc/irq/{irq['irq']}/smp_affinity_list", str(idx % 4))


# =============================================================================
# 1. HARDWARE ACCELERATION: MediaTek PPE flow offload + WED
# =============================================================================
TRACKED_FEATURES = [
    "hw-tc-offload", "rx-checksumming", "tx-checksumming",
    "tcp-segmentation-offload", "generic-receive-offload",
    "rx-gro-list", "rx-udp-gro-forwarding",
]
FEATURE_FLAGS = {
    "hw-tc-offload": "hw-tc-offload",
    "rx-checksumming": "rx",
    "tx-checksumming": "tx",
    "tcp-segmentation-offload": "tso",
    "generic-receive-offload": "gro",
    "rx-gro-list": "rx-gro-list",
    "rx-udp-gro-forwarding": "rx-udp-gro-forwarding",
}


def accel_candidates() -> list:
    return list(dict.fromkeys(list(ETH_PORTS.keys()) + wifi_ifaces() + flowtable_devices({"ppe_auto": True})))


WED_OFF_FLAG = Path("/etc/mt3600be-webui/wifi-wed-off")
WED_FAILED = Path("/var/lib/mt3600be/wed-failed")


def wifi_wed_status() -> dict:
    """Wi-Fi hardware offload (MT7987 WED v3.1): Wi-Fi <-> Ethernet flows forwarded
    by the PPE straight into the MT7990 DMA rings, bypassing the CPU."""
    loaded = Path("/sys/module/mt7996e").exists()
    param = _read("/sys/module/mt7996e/parameters/wed_enable") if loaded else ""
    rc, out, _ = _run(["dmesg"])
    attach_failed = rc == 0 and "failed to attach wed" in out
    return {
        "enabled": not WED_OFF_FLAG.exists(),
        "active": loaded and param == "Y" and not attach_failed,
        "failed": _read(str(WED_FAILED)) if WED_FAILED.exists() else "",
    }


def set_wifi_wed(on: bool) -> None:
    """Switch WED on/off and reload the Wi-Fi driver in the background (APs drop for ~30 s)."""
    if on:
        WED_OFF_FLAG.unlink(missing_ok=True)
        WED_FAILED.unlink(missing_ok=True)
    else:
        WED_OFF_FLAG.parent.mkdir(parents=True, exist_ok=True)
        WED_OFF_FLAG.write_text("off\n")
    _run(["systemd-run", "--no-block", "--collect", "--unit=mt3600be-wifi-reload",
          "/usr/local/sbin/mt3600be-wifi", "reload"])


def get_accel_status() -> dict:
    fw_cfg = load_firewall_config()

    nic_offloads = {}
    for dev in ETH_PORTS:
        rc, out, _ = _run(["ethtool", "-k", dev])
        feats = {}
        if rc == 0:
            for line in out.splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    k = k.strip()
                    if k in TRACKED_FEATURES:
                        feats[k] = {"on": v.strip().startswith("on"), "fixed": "[fixed]" in v, "raw": v.strip()}
        nic_offloads[dev] = feats

    sysctls = {
        "ip_forward": _read("/proc/sys/net/ipv4/ip_forward") == "1",
        "ipv6_forward": _read("/proc/sys/net/ipv6/conf/all/forwarding") == "1",
        "tcp_congestion_control": _read("/proc/sys/net/ipv4/tcp_congestion_control"),
        "available_cc": _read("/proc/sys/net/ipv4/tcp_available_congestion_control").split(),
        "default_qdisc": _read("/proc/sys/net/core/default_qdisc"),
        "nf_conntrack_max": _read_int("/proc/sys/net/netfilter/nf_conntrack_max", 65536),
        "nf_conntrack_count": _read_int("/proc/sys/net/netfilter/nf_conntrack_count", 0),
        "nf_conntrack_tcp_be_liberal": _read("/proc/sys/net/netfilter/nf_conntrack_tcp_be_liberal") == "1",
    }

    rps = {}
    for dev in ETH_PORTS:
        qdir = Path(f"/sys/class/net/{dev}/queues")
        rps[dev] = [{"queue": rq.name, "rps_cpus": _read(str(rq / "rps_cpus"))} for rq in sorted(qdir.glob("rx-*"))] if qdir.exists() else []

    ppe_raw = {}
    for ppe in sorted(Path("/sys/kernel/debug").glob("ppe[0-9]")):
        lines = []
        try:
            with open(ppe / "entries", "r", encoding="utf-8", errors="ignore") as f:
                for i, line in enumerate(f):
                    if i >= 40:
                        break
                    lines.append(line.rstrip())
        except Exception:
            pass
        ppe_raw[ppe.name] = "\n".join(lines)

    wed = {}
    wed_root = Path("/sys/kernel/debug/wed0")
    if wed_root.exists():
        for f in sorted(wed_root.iterdir()):
            if f.name in ("txinfo", "rxinfo", "rtqm", "rro", "amsdu"):
                wed[f.name] = _read(str(f))[:3000]

    rc, live_ft, _ = _run(["nft", "list", "flowtable", "inet", "mt_fw", "ft_ppe"])
    return {
        "offload_mode": fw_cfg.get("ppe_offload_mode", "hw"),
        "ppe_devices": fw_cfg.get("ppe_devices", list(ETH_PORTS.keys())),
        "ppe_auto": fw_cfg.get("ppe_auto", True),
        "auto_devices": flowtable_devices(dict(fw_cfg, ppe_auto=True)),
        "live_mode": live_ppe_mode(fw_cfg),
        "candidates": accel_candidates(),
        "live_flowtable": live_ft.strip() if rc == 0 else "",
        "ppe": count_ppe_bound(),
        "ppe_raw": ppe_raw,
        "wed": wed,
        "nic_offloads": nic_offloads,
        "irqs": _eth_irqs(),
        "rps": rps,
        "sysctls": sysctls,
        "irq_balance": load_hw_config().get("irq_balance", False),
        "wifi_wed": wifi_wed_status(),
    }


def update_accel_config(data: dict) -> dict:
    errors = []
    risky = data.get("offload_mode") == "hw" or data.get("irq_balance") is True
    if risky:
        guard_begin(f"accel {json.dumps({k: data[k] for k in ('offload_mode', 'irq_balance') if k in data})}")
    try:
        return _update_accel(data, errors)
    finally:
        if risky:
            guard_end()


def _update_accel(data: dict, errors: list) -> dict:
    if "offload_mode" in data or "ppe_devices" in data or "ppe_auto" in data:
        fw_cfg = load_firewall_config()
        if "ppe_auto" in data:
            fw_cfg["ppe_auto"] = bool(data["ppe_auto"])
        if data.get("offload_mode") in ("hw", "sw", "off"):
            fw_cfg["ppe_offload_mode"] = data["offload_mode"]
        if isinstance(data.get("ppe_devices"), list):
            allowed = accel_candidates()
            fw_cfg["ppe_devices"] = [d for d in data["ppe_devices"] if d in allowed]
        res = save_firewall_config(fw_cfg, apply_now=True)
        if not res.get("ok"):
            errors.append("nftables: " + res.get("error", "failed"))

    if "wifi_wed" in data:
        set_wifi_wed(bool(data["wifi_wed"]))

    if "nic_feature" in data:
        nf = data["nic_feature"]
        dev, feat = nf.get("dev", ""), nf.get("feature", "")
        if dev in ETH_PORTS and feat in FEATURE_FLAGS:
            rc, _, err = _run(["ethtool", "-K", dev, FEATURE_FLAGS[feat], "on" if nf.get("on") else "off"])
            if rc != 0:
                errors.append(f"ethtool -K {dev} {feat}: {err.strip()}")

    sysctl_updates = {}
    if "ip_forward" in data:
        sysctl_updates["net.ipv4.ip_forward"] = "1" if data["ip_forward"] else "0"
    if "ipv6_forward" in data:
        sysctl_updates["net.ipv6.conf.all.forwarding"] = "1" if data["ipv6_forward"] else "0"
    if data.get("tcp_congestion_control") in ("bbr", "cubic", "reno"):
        sysctl_updates["net.ipv4.tcp_congestion_control"] = data["tcp_congestion_control"]
    if data.get("default_qdisc") in ("fq", "fq_codel", "pfifo_fast", "cake"):
        sysctl_updates["net.core.default_qdisc"] = data["default_qdisc"]
    if "nf_conntrack_max" in data:
        sysctl_updates["net.netfilter.nf_conntrack_max"] = str(max(4096, min(524288, int(data["nf_conntrack_max"]))))
    if "nf_conntrack_tcp_be_liberal" in data:
        sysctl_updates["net.netfilter.nf_conntrack_tcp_be_liberal"] = "1" if data["nf_conntrack_tcp_be_liberal"] else "0"
    if sysctl_updates:
        for k, v in sysctl_updates.items():
            rc, _, err = _run(["sysctl", "-w", f"{k}={v}"])
            if rc != 0:
                errors.append(f"sysctl {k}: {err.strip()}")
        _persist_sysctl(sysctl_updates)

    if "irq_balance" in data:
        cfg = load_hw_config()
        cfg["irq_balance"] = bool(data["irq_balance"])
        save_hw_config(cfg)
        if data["irq_balance"]:
            _balance_irqs()
        else:
            for irq in _eth_irqs():
                _write(f"/proc/irq/{irq['irq']}/smp_affinity_list", "0-3")

    return {"ok": not errors, "errors": errors, "status": get_accel_status()}


# =============================================================================
# 2. CPU, FAN & LED
# =============================================================================
CPUFREQ = "/sys/devices/system/cpu/cpu0/cpufreq"
HW_CONFIG_FILE = CONFIG_DIR / "hw.json"
DEFAULT_HW_CONFIG = {
    "governor": "schedutil",
    "min_freq_khz": 500000,
    "max_freq_khz": 2000000,
    "rps_enable": False,
    "irq_balance": False,
    "fan": {"mode": "auto", "pwm": 128},
    # blue = led-running (on once the system is up), white = led-boot (lit while booting)
    "leds": {"blue:status": {"trigger": "default-on", "brightness": 1},
             "white:status": {"trigger": "none", "brightness": 0}},
    # side slide switch ("mode", gpio 3) and reset button (gpio 4), see buttons.py
    "buttons": {"switch_action": "none", "switch_invert": False, "reset_action": "network"},
}


def load_hw_config() -> dict:
    merged = json.loads(json.dumps(DEFAULT_HW_CONFIG))
    try:
        if HW_CONFIG_FILE.exists():
            merged.update(json.loads(HW_CONFIG_FILE.read_text(encoding="utf-8")))
    except Exception:
        pass
    return merged


def save_hw_config(cfg: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    HW_CONFIG_FILE.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")


def _fan_status() -> dict:
    hw = find_hwmon("pwmfan")
    fan = {"present": hw is not None}
    if hw:
        fan.update({
            "rpm": _read_int(str(hw / "fan1_input"), 0),
            "pwm": _read_int(str(hw / "pwm1"), 0),
            "pwm_enable": _read_int(str(hw / "pwm1_enable"), 1),
        })
    for cd in sorted(Path("/sys/class/thermal").glob("cooling_device*")):
        if _read(str(cd / "type")) == "pwm-fan":
            fan["cooling_state"] = _read_int(str(cd / "cur_state"), 0)
            fan["cooling_max"] = _read_int(str(cd / "max_state"), 0)
    trips = []
    tz = Path("/sys/class/thermal/thermal_zone0")
    for t in sorted(tz.glob("trip_point_*_temp"), key=lambda p: int(p.name.split("_")[2])):
        trips.append({"temp_c": _read_int(str(t), 0) / 1000.0, "type": _read(str(t).replace("_temp", "_type"))})
    fan["trips"] = trips
    fan["mode"] = load_hw_config().get("fan", {}).get("mode", "auto")
    return fan


def get_cpu_status() -> dict:
    avail_freqs = [int(x) for x in _read(f"{CPUFREQ}/scaling_available_frequencies").split() if x.isdigit()]
    cores = []
    for i in range(4):
        cpath = f"/sys/devices/system/cpu/cpu{i}"
        cur_f = _read_int(f"{cpath}/cpufreq/scaling_cur_freq", 0)
        cores.append({
            "id": i,
            "online": True if i == 0 else _read(f"{cpath}/online", "1") == "1",
            "cur_freq_khz": cur_f,
            "cur_freq_mhz": round(cur_f / 1000),
        })
    time_in_state = []
    for line in _read(f"{CPUFREQ}/stats/time_in_state").splitlines():
        p = line.split()
        if len(p) == 2:
            time_in_state.append({"freq_khz": int(p[0]), "ticks": int(p[1])})

    leds = []
    led_root = Path("/sys/class/leds")
    if led_root.exists():
        for p in sorted(led_root.iterdir()):
            trig_raw = _read(str(p / "trigger"))
            m = re.search(r"\[([^\]]+)\]", trig_raw)
            leds.append({
                "name": p.name,
                "brightness": _read_int(str(p / "brightness"), 0),
                "max_brightness": _read_int(str(p / "max_brightness"), 1),
                "trigger": m.group(1) if m else "none",
                "available_triggers": [t.strip("[]") for t in trig_raw.split()],
            })

    return {
        "model": "MediaTek MT7987A (4x Cortex-A53)",
        "driver": _read(f"{CPUFREQ}/scaling_driver"),
        "governor": _read(f"{CPUFREQ}/scaling_governor"),
        "available_governors": _read(f"{CPUFREQ}/scaling_available_governors").split(),
        "available_frequencies_khz": avail_freqs,
        "min_freq_khz": _read_int(f"{CPUFREQ}/scaling_min_freq", 0),
        "max_freq_khz": _read_int(f"{CPUFREQ}/scaling_max_freq", 0),
        "cur_freq_khz": _read_int(f"{CPUFREQ}/scaling_cur_freq", 0),
        "time_in_state": time_in_state,
        "cores": cores,
        # MT7987 BL31/PSCI exposes no CPU_OFF: cpuN/online is read-only (0444)
        "hotplug_supported": bool(os.stat("/sys/devices/system/cpu/cpu1/online").st_mode & 0o200) if Path("/sys/devices/system/cpu/cpu1/online").exists() else False,
        "leds": leds,
        "fan": _fan_status(),
        "buttons": get_buttons_status(),
        "rps_enable": load_hw_config().get("rps_enable", False),
    }


def _apply_fan(mode: str, pwm: int) -> list:
    hw = find_hwmon("pwmfan")
    if not hw:
        return ["pwm-fan not found"]
    errors = []
    if mode == "full":
        # pwm1_enable=0 switches this pwm-fan OFF on 6.12; full speed = manual 255
        ok, err = _write(str(hw / "pwm1_enable"), "1")
        if ok:
            ok, err = _write(str(hw / "pwm1"), "255")
    elif mode == "manual":
        ok, err = _write(str(hw / "pwm1_enable"), "1")
        if ok:
            ok, err = _write(str(hw / "pwm1"), str(max(0, min(255, int(pwm)))))
    else:  # auto: back to thermal-zone control (step_wise drives the cooling device)
        ok, err = _write(str(hw / "pwm1_enable"), "1")
        # step_wise only moves the fan state on a temperature *trend*, so it will not fix
        # a wrong state while the temperature is stable. Put the fan on the level that
        # matches the current temperature: one level per active trip already passed.
        tz = Path("/sys/class/thermal/thermal_zone0")
        temp = _read_int(str(tz / "temp"), 0)
        active = sorted(_read_int(str(t), 0) for t in tz.glob("trip_point_*_temp")
                        if _read(str(t).replace("_temp", "_type")) == "active")
        for cd in Path("/sys/class/thermal").glob("cooling_device*"):
            if _read(str(cd / "type")) == "pwm-fan":
                want = min(sum(1 for t in active if temp >= t), _read_int(str(cd / "max_state"), 3))
                # pwm-fan ignores a write of its current state: bounce to force the PWM
                _write(str(cd / "cur_state"), "0" if want != 0 else "1")
                _write(str(cd / "cur_state"), str(want))
    if not ok:
        errors.append(f"fan: {err}")
    return errors


def apply_saved_hw_config() -> None:
    cfg = load_hw_config()
    update_cpu_config({
        "governor": cfg.get("governor"),
        "min_freq_khz": cfg.get("min_freq_khz"),
        "max_freq_khz": cfg.get("max_freq_khz"),
        "rps_enable": cfg.get("rps_enable", False),
        "_persist": False,
    })
    fan = cfg.get("fan") or {}
    _apply_fan(fan.get("mode", "auto"), fan.get("pwm", 128))
    if cfg.get("irq_balance"):
        _balance_irqs()
    apply_saved_hw_config_leds()


def apply_saved_hw_config_leds() -> None:
    if (Path("/run/mt3600be") / "switch-led-off").exists():
        _leds_off()
        return
    for lname, lcfg in (load_hw_config().get("leds") or {}).items():
        payload = {"name": lname}
        payload.update(lcfg)
        update_cpu_config({"led": payload, "_persist": False})


def _leds_off() -> None:
    for p in Path("/sys/class/leds").glob("*:*"):
        _write(str(p / "trigger"), "none")
        _write(str(p / "brightness"), "0")


BUTTON_STATE_FILE = Path("/run/mt3600be/buttons.json")
SWITCH_ACTIONS = ("none", "wifi_off", "led_off")
RESET_ACTIONS = ("network", "none")


def get_buttons_status() -> dict:
    try:
        live = json.loads(_read(str(BUTTON_STATE_FILE), "{}"))
    except ValueError:
        live = {}
    _, svc, _ = _run(["systemctl", "is-active", "mt3600be-buttons.service"])
    return {"config": load_hw_config().get("buttons", {}), "live": live, "service": svc.strip()}


def update_cpu_config(data: dict) -> dict:
    errors = []
    persist = data.get("_persist", True)
    hw_cfg = load_hw_config() if persist else None
    avail_freqs = [int(x) for x in _read(f"{CPUFREQ}/scaling_available_frequencies").split() if x.isdigit()]
    avail_govs = _read(f"{CPUFREQ}/scaling_available_governors").split()

    preset = data.get("preset")
    if avail_freqs:
        if preset == "performance":
            data.update(governor="performance", min_freq_khz=max(avail_freqs), max_freq_khz=max(avail_freqs))
        elif preset == "balanced":
            data.update(governor="schedutil", min_freq_khz=min(avail_freqs), max_freq_khz=max(avail_freqs))
        elif preset == "powersave":
            cap = max([f for f in avail_freqs if f <= 1300000] or [min(avail_freqs)])
            data.update(governor="schedutil", min_freq_khz=min(avail_freqs), max_freq_khz=cap)

    # widen max before min so the kernel accepts the new range in either direction
    for key, fname in (("max_freq_khz", "scaling_max_freq"), ("min_freq_khz", "scaling_min_freq"), ("max_freq_khz", "scaling_max_freq")):
        val = data.get(key)
        if val is not None and int(val) in avail_freqs:
            ok, err = _write(f"{CPUFREQ}/{fname}", str(int(val)))
            if ok and hw_cfg is not None:
                hw_cfg[key] = int(val)
    if data.get("governor") in avail_govs:
        ok, err = _write(f"{CPUFREQ}/scaling_governor", data["governor"])
        if not ok:
            errors.append(f"governor: {err}")
        elif hw_cfg is not None:
            hw_cfg["governor"] = data["governor"]

    if "core_online" in data:
        cid = int(data["core_online"].get("id", 0))
        if cid in (1, 2, 3):
            guard_begin(f"cpu hotplug cpu{cid}")
            try:
                ok, err = _write(f"/sys/devices/system/cpu/cpu{cid}/online", "1" if data["core_online"].get("online", True) else "0")
            finally:
                guard_end()
            if not ok:
                errors.append(f"cpu{cid}: {err}")

    if data.get("rps_enable") is not None:
        mask = "f" if data["rps_enable"] else "0"
        for dev in ETH_PORTS:
            for rq in Path(f"/sys/class/net/{dev}/queues").glob("rx-*"):
                _write(str(rq / "rps_cpus"), mask)
        if hw_cfg is not None:
            hw_cfg["rps_enable"] = bool(data["rps_enable"])

    if "fan" in data:
        mode = data["fan"].get("mode", "auto")
        if mode not in ("auto", "full", "manual"):
            return {"ok": False, "error": "invalid fan mode"}
        pwm = int(data["fan"].get("pwm", 128))
        errors += _apply_fan(mode, pwm)
        if hw_cfg is not None:
            hw_cfg["fan"] = {"mode": mode, "pwm": max(0, min(255, pwm))}

    if "led" in data:
        led = data["led"]
        lname = led.get("name", "")
        if SAFE_NAME_RE.match(lname) and Path(f"/sys/class/leds/{lname}").exists():
            if "trigger" in led and SAFE_NAME_RE.match(led["trigger"]):
                _write(f"/sys/class/leds/{lname}/trigger", led["trigger"])
            if "brightness" in led:
                _write(f"/sys/class/leds/{lname}/brightness", "1" if int(led["brightness"]) > 0 else "0")
            if hw_cfg is not None:
                hw_cfg.setdefault("leds", {})[lname] = {k: led[k] for k in ("trigger", "brightness") if k in led}

    if "buttons" in data:
        b = data["buttons"] or {}
        cur = dict((hw_cfg or load_hw_config()).get("buttons") or DEFAULT_HW_CONFIG["buttons"])
        if "switch_action" in b:
            if b["switch_action"] not in SWITCH_ACTIONS:
                return {"ok": False, "error": "拨钮动作无效"}
            cur["switch_action"] = b["switch_action"]
        if "switch_invert" in b:
            cur["switch_invert"] = bool(b["switch_invert"])
        if "reset_action" in b:
            if b["reset_action"] not in RESET_ACTIONS:
                return {"ok": False, "error": "复位键动作无效"}
            cur["reset_action"] = b["reset_action"]
        if hw_cfg is not None:
            hw_cfg["buttons"] = cur
            save_hw_config(hw_cfg)
            hw_cfg = None
            # the daemon re-evaluates the switch position with the new action
            _run(["systemctl", "kill", "--kill-whom=main", "-s", "HUP", "mt3600be-buttons.service"])

    if hw_cfg is not None:
        save_hw_config(hw_cfg)
    return {"ok": not errors, "errors": errors, "status": get_cpu_status()}


# =============================================================================
# 3. WI-FI (MT7990 via mt76 / mt7996e)
# =============================================================================
def _parse_iw_phy(text: str) -> list:
    phys, cur, band = [], None, None
    for line in text.splitlines():
        m = re.match(r"^Wiphy (\S+)", line)
        if m:
            cur = {"name": m.group(1), "bands": [], "modes": [], "combinations": ""}
            phys.append(cur)
            band = None
            continue
        if cur is None:
            continue
        m = re.match(r"^\tBand (\d+):", line)
        if m:
            band = {"band": int(m.group(1)), "channels": 0, "enabled": 0, "min_mhz": 0, "max_mhz": 0,
                    "max_dbm": 0.0, "ht": False, "vht": False, "he": False, "eht": False}
            cur["bands"].append(band)
            continue
        if re.match(r"^\t\S", line) and not line.startswith("\tBand"):
            band = None
        if band is not None:
            s = line.strip()
            if s.startswith("Capabilities: 0x"):
                band["ht"] = True
            elif s.startswith("VHT Capabilities"):
                band["vht"] = True
            elif s.startswith("HE Iftypes"):
                band["he"] = True
            elif s.startswith("EHT Iftypes"):
                band["eht"] = True
            mc = re.match(r"\* ([\d.]+) MHz \[(\d+)\](.*)", s)
            if mc:
                f = float(mc.group(1))
                band["channels"] += 1
                if "disabled" not in mc.group(3):
                    band["enabled"] += 1
                    band["min_mhz"] = f if not band["min_mhz"] else min(band["min_mhz"], f)
                    band["max_mhz"] = max(band["max_mhz"], f)
                    md = re.search(r"\(([\d.]+) dBm\)", mc.group(3))
                    if md:
                        band["max_dbm"] = max(band["max_dbm"], float(md.group(1)))
        if line.startswith("\tSupported interface modes:"):
            cur["_modes"] = True
            continue
        if cur.get("_modes"):
            mm = re.match(r"^\t\t \* (.+)$", line)
            if mm:
                cur["modes"].append(mm.group(1).strip())
            else:
                cur["_modes"] = False
    for p in phys:
        p.pop("_modes", None)
        for b in p["bands"]:
            b["label"] = "2.4 GHz" if b["max_mhz"] and b["max_mhz"] < 3000 else ("5 GHz" if b["max_mhz"] < 5950 else "6 GHz")
    return phys


def _parse_iw_dev(text: str) -> list:
    ifaces, cur = [], None
    for line in text.splitlines():
        s = line.strip()
        m = re.match(r"^Interface (\S+)", s)
        if m:
            cur = {"name": m.group(1), "type": "", "ssid": "", "channel": "", "txpower": "", "addr": ""}
            ifaces.append(cur)
        elif cur is not None:
            for key, prefix in (("type", "type "), ("ssid", "ssid "), ("channel", "channel "), ("txpower", "txpower "), ("addr", "addr ")):
                if s.startswith(prefix):
                    cur[key] = s[len(prefix):]
    return ifaces


def get_wifi_status() -> dict:
    _, phy_out, _ = _run(["iw", "phy"])
    _, dev_out, _ = _run(["iw", "dev"])
    _, reg_out, _ = _run(["iw", "reg", "get"])
    country = ""
    m = re.search(r"country (\S+):", reg_out)
    if m:
        country = m.group(1)
    ifaces = _parse_iw_dev(dev_out)
    for itf in ifaces:
        if itf["type"] == "AP":
            _, st, _ = _run(["iw", "dev", itf["name"], "station", "dump"])
            itf["stations"] = st.count("Station ")
    radios = []
    for name in ("mt7996_phy0.0", "mt7996_phy0.1"):
        hw = find_hwmon(name)
        if hw:
            radios.append({
                "name": "2.4 GHz" if name.endswith(".0") else "5 GHz",
                "hwmon": name,
                "temp_c": _read_int(str(hw / "temp1_input"), 0) / 1000.0,
                "max_c": _read_int(str(hw / "temp1_max"), 0) / 1000.0,
                "crit_c": _read_int(str(hw / "temp1_crit"), 0) / 1000.0,
                "throttle": _read(str(hw / "throttle1")),
            })
    _, lspci, _ = _run(["lspci", "-nn", "-d", "14c3:"])
    return {
        "chip": "MediaTek MT7990 (Wi-Fi 7, 2x2 dual-band, PCI 14c3:7993)",
        "driver": "mt76 / mt7996e" if Path("/sys/module/mt7996e").exists() else "not loaded",
        "pci": lspci.strip(),
        "firmware": _dmesg_lines(r"mt7996e.*(Version|Build Time)", 6),
        "phys": _parse_iw_phy(phy_out),
        "interfaces": ifaces,
        "country": country,
        "regdom_raw": reg_out.strip()[:4000],
        "radios": radios,
        "driver_state": _wifi_driver_state(),
        "manager": wifi_mgr.status(),
        "guest": net_mgr.load_config()["guest"],
        "guest_stations": sum(len(wifi_mgr.stations(i)) for i in ("wl2g-guest", "wl5g-guest")
                              if Path(f"/sys/class/net/{i}").exists()),
    }


WIFI_STATE_DIR = Path("/var/lib/mt3600be")
WIFI_CONFIG_FILE = CONFIG_DIR / "wifi.json"


def _wifi_driver_state() -> dict:
    _, svc, _ = _run(["systemctl", "is-active", "mt3600be-wifi.service"])
    return {
        "loaded": Path("/sys/module/mt7996e").exists(),
        "disabled_reason": _read(str(WIFI_STATE_DIR / "wifi-disabled")),
        "loading_since": _read(str(WIFI_STATE_DIR / "wifi-loading")),
        "service": svc.strip(),
    }


def update_wifi_config(data: dict) -> dict:
    if "country" in data:
        cc = str(data["country"]).strip().upper()
        if not re.match(r"^([A-Z]{2}|00)$", cc):
            return {"ok": False, "error": "国家码格式错误（如 CN、US、HK、00）"}
        rc, _, err = _run(["iw", "reg", "set", cc])
        if rc != 0:
            return {"ok": False, "error": err.strip() or "iw reg set 失败"}
        # persisted for mt3600be-wifi.service, which re-applies it after loading the driver
        wifi_mgr.set_country(cc)
        cfg = wifi_mgr.load_config()
        if any(r["enabled"] for r in cfg["radios"].values()) or cfg["sta"]["enabled"]:
            wifi_mgr.apply_async()  # hostapd / wpa_supplicant carry the country code too
        return {"ok": True, "status": get_wifi_status()}
    if data.get("action") in ("save_ap", "save_sta", "scan", "apply", "save_extras", "block_mac", "unblock_mac"):
        res = wifi_mgr.update(data)
        if res.get("ok") and data.get("action") != "scan":
            res["status"] = get_wifi_status()
        return res
    if data.get("action") == "enable_driver":
        (WIFI_STATE_DIR / "wifi-disabled").unlink(missing_ok=True)
        os.sync()
        # the loader is guarded by its own crash marker
        subprocess.Popen(["systemctl", "restart", "mt3600be-wifi.service"])
        return {"ok": True, "status": get_wifi_status()}
    return {"ok": False, "error": "unknown action"}


# =============================================================================
# 4. ETHERNET PORTS (eth0 WAN / eth1 LAN)
# =============================================================================
def _ethtool_kv(dev: str) -> dict:
    _, out, _ = _run(["ethtool", dev])
    kv, last = {}, None
    for line in out.splitlines()[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            last = k.strip()
            kv[last] = v.strip()
        elif last and line.strip():  # wrapped value (tab + spaces, no colon)
            kv[last] = (kv[last] + " " + line.strip()).strip()
    return kv


def _iface_ips(name: str) -> list:
    rc, out, _ = _run(["ip", "-j", "addr", "show", "dev", name])
    try:
        arr = json.loads(out) if rc == 0 and out.strip() else []
        return [f"{a.get('local')}/{a.get('prefixlen')}" for a in (arr[0].get("addr_info", []) if arr else [])]
    except Exception:
        return []


def get_ports_status() -> dict:
    ports = []
    for name, meta in ETH_PORTS.items():
        base = f"/sys/class/net/{name}"
        if not Path(base).exists():
            continue
        kv = _ethtool_kv(name)
        _, pause_out, _ = _run(["ethtool", "-a", name])
        pause = {"rx": False, "tx": False, "autoneg": False}
        for line in pause_out.splitlines():
            s = line.strip()
            if s.startswith("RX:"):
                pause["rx"] = "on" in s
            elif s.startswith("TX:"):
                pause["tx"] = "on" in s
            elif s.startswith("Autonegotiate:"):
                pause["autoneg"] = "on" in s
        _, eee_out, _ = _run(["ethtool", "--show-eee", name])
        eee = "enabled" in eee_out.split("EEE status:")[-1].split("\n")[0] if "EEE status:" in eee_out else None
        carrier = _read(f"{base}/carrier", "0") == "1"
        speed = _read_int(f"{base}/speed", -1) if carrier else 0
        phy_temp = None
        if name == "eth0":  # the external RTL8221B PHY sits on eth0 whatever its role
            hw = find_hwmon("mdio_bus:07")
            if hw:
                phy_temp = _read_int(str(hw / "temp1_input"), 0) / 1000.0
        drv = Path(f"{base}/phydev/driver")
        ports.append({
            "name": name,
            "role": "WAN" if name == net_mgr.roles()["wan_port"] else "LAN",
            "phy": meta["phy"],
            "phy_driver": os.path.basename(os.path.realpath(drv)) if drv.exists() else "",
            "phy_temp_c": phy_temp,
            "admin_up": bool(int(_read(f"{base}/flags", "0x0") or "0x0", 16) & 0x1),
            "operstate": _read(f"{base}/operstate", "down"),
            "carrier": carrier,
            "speed_mbps": speed if speed > 0 else 0,
            "duplex": _read(f"{base}/duplex", "-") if carrier else "-",
            "autoneg": kv.get("Auto-negotiation", ""),
            "advertised": kv.get("Advertised link modes", ""),
            "partner": kv.get("Link partner advertised link modes", ""),
            "mac": _read(f"{base}/address"),
            "mtu": _read_int(f"{base}/mtu", 1500),
            "ips": _iface_ips(name),
            "pause": pause,
            "eee": eee,
            "carrier_changes": _read_int(f"{base}/carrier_changes", 0),
            "rx_bytes": _read_int(f"{base}/statistics/rx_bytes", 0),
            "tx_bytes": _read_int(f"{base}/statistics/tx_bytes", 0),
            "rx_packets": _read_int(f"{base}/statistics/rx_packets", 0),
            "tx_packets": _read_int(f"{base}/statistics/tx_packets", 0),
            "rx_errors": _read_int(f"{base}/statistics/rx_errors", 0),
            "tx_errors": _read_int(f"{base}/statistics/tx_errors", 0),
            "rx_dropped": _read_int(f"{base}/statistics/rx_dropped", 0),
            "tx_dropped": _read_int(f"{base}/statistics/tx_dropped", 0),
        })
    return {"ports": ports}


def update_ports_config(data: dict) -> dict:
    port = data.get("port", "")
    if port not in ETH_PORTS:
        return {"ok": False, "error": "invalid port"}
    action = data.get("action", "")
    rc, err = 0, ""
    if action == "port_state":
        if port in net_mgr.roles()["lan_ports"]:
            return {"ok": False, "error": "LAN 口是管理口，禁止在网页上关闭"}
        rc, _, err = _run(["ip", "link", "set", port, "up" if data.get("admin_up") else "down"])
    elif action == "port_speed":
        mode = str(data.get("mode", "auto"))
        if mode == "auto":
            rc, _, err = _run(["ethtool", "-s", port, "autoneg", "on"])
        elif mode == "2500":
            rc, _, err = _run(["ethtool", "-s", port, "autoneg", "on", "advertise", "0x800000000000"])
        elif mode == "1000":
            rc, _, err = _run(["ethtool", "-s", port, "autoneg", "on", "advertise", "0x020"])
        elif mode == "100":
            rc, _, err = _run(["ethtool", "-s", port, "autoneg", "on", "advertise", "0x008"])
        else:
            return {"ok": False, "error": "invalid speed mode"}
    elif action == "pause":
        rc, _, err = _run(["ethtool", "-A", port, "rx", "on" if data.get("rx") else "off", "tx", "on" if data.get("tx") else "off"])
    elif action == "eee":
        rc, _, err = _run(["ethtool", "--set-eee", port, "eee", "on" if data.get("on") else "off"])
    elif action == "mtu":
        mtu = max(576, min(9000, int(data.get("mtu", 1500))))
        rc, _, err = _run(["ip", "link", "set", port, "mtu", str(mtu)])
    else:
        return {"ok": False, "error": "unknown action"}
    return {"ok": rc == 0, "error": err.strip(), "status": get_ports_status()}


# =============================================================================
# 5. STORAGE: SPI-NAND / NMBM / UBI / UBIFS + USB
# =============================================================================
def get_storage_status() -> dict:
    mtd = []
    for line in _read("/proc/mtd").splitlines()[1:]:
        m = re.match(r"(mtd\d+): ([0-9a-f]+) ([0-9a-f]+) \"(.+)\"", line)
        if m:
            idx = m.group(1)
            flags = int(_read(f"/sys/class/mtd/{idx}/flags", "0x0") or "0x0", 16)
            mtd.append({"dev": idx, "size": int(m.group(2), 16), "erasesize": int(m.group(3), 16),
                        "name": m.group(4), "readonly": not bool(flags & 0x400)})
    ubi_mtd = next((x["dev"] for x in mtd if x["name"] == "ubi"), "mtd6")
    nand = {k: _read_int(f"/sys/class/mtd/{ubi_mtd}/{k}", 0) for k in ("bad_blocks", "bbt_blocks", "ecc_failures", "corrected_bits", "ecc_strength", "writesize", "oobsize")}
    ubi_root = "/sys/class/ubi/ubi0"
    ubi = {k: _read_int(f"{ubi_root}/{k}", 0) for k in ("total_eraseblocks", "avail_eraseblocks", "eraseblock_size", "bad_peb_count", "reserved_for_bad", "max_ec")}
    volumes = []
    for v in sorted(Path("/sys/class/ubi").glob("ubi0_*")):
        volumes.append({"name": _read(str(v / "name")), "id": v.name, "bytes": _read_int(str(v / "data_bytes"), 0),
                        "lebs": _read_int(str(v / "reserved_ebs"), 0), "type": _read(str(v / "type"))})

    blocks = []
    rc, out, _ = _run(["lsblk", "-J", "-o", "NAME,PATH,SIZE,TYPE,FSTYPE,LABEL,MOUNTPOINT,MODEL,TRAN"])
    if rc == 0 and out.strip():
        try:
            blocks = [b for b in json.loads(out).get("blockdevices", []) if not b.get("name", "").startswith(("mtdblock", "ubiblock", "loop"))]
        except Exception:
            pass

    mounts = []
    mps = ["/"] + sorted(str(p) for p in Path("/mnt").glob("*") if os.path.ismount(p)) if Path("/mnt").exists() else ["/"]
    for mp in mps:
        try:
            u = shutil.disk_usage(mp)
            mounts.append({"mountpoint": mp, "total": u.total, "used": u.used, "free": u.free,
                           "percent": round(u.used / u.total * 100, 1) if u.total else 0.0})
        except Exception:
            pass

    return {
        "flash": _dmesg_lines(r"spi-nand.*(found|MiB)|NMBM", 6),
        "mtd": mtd,
        "nand": nand,
        "ubi": ubi,
        "volumes": volumes,
        "blockdevices": blocks,
        "mounts": mounts,
    }


def storage_action(data: dict) -> dict:
    action = data.get("action", "")
    dev = data.get("device", "")
    mp = data.get("mountpoint", "/mnt/usb")
    if action == "mount":
        if not SAFE_DEV_RE.match(dev) or not SAFE_MNT_RE.match(mp):
            return {"ok": False, "error": "只允许挂载 /dev/sdX 到 /mnt/..."}
        Path(mp).mkdir(parents=True, exist_ok=True)
        rc, out, err = _run(["mount", "-o", "noatime", dev, mp], timeout=30)
        if rc == 0 and data.get("persist_fstab"):
            _, uuid, _ = _run(["blkid", "-s", "UUID", "-o", "value", dev])
            _, fstype, _ = _run(["blkid", "-s", "TYPE", "-o", "value", dev])
            uuid, fstype = uuid.strip(), (fstype.strip() or "auto")
            if uuid:
                fstab = Path("/etc/fstab")
                lines = [l for l in fstab.read_text(encoding="utf-8").splitlines() if f" {mp} " not in l and f"UUID={uuid}" not in l]
                lines.append(f"UUID={uuid}  {mp}  {fstype}  defaults,noatime,nofail  0  2")
                fstab.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return {"ok": rc == 0, "output": out.strip(), "error": err.strip(), "status": get_storage_status()}
    if action == "umount":
        if not SAFE_MNT_RE.match(mp):
            return {"ok": False, "error": "只能卸载 /mnt/... 下的挂载点"}
        rc, out, err = _run(["umount", mp], timeout=30)
        return {"ok": rc == 0, "output": out.strip(), "error": err.strip(), "status": get_storage_status()}
    if action == "fstrim":
        if not SAFE_MNT_RE.match(mp):
            return {"ok": False, "error": "UBIFS 不需要 TRIM，仅支持 /mnt/..."}
        rc, out, err = _run(["fstrim", "-v", mp], timeout=60)
        return {"ok": rc == 0, "output": out.strip(), "error": err.strip()}
    if action == "format_ext4":
        label = data.get("label", "usb")
        if not SAFE_DEV_RE.match(dev):
            return {"ok": False, "error": "安全限制：只能格式化 /dev/sdX（USB 存储）"}
        if not re.match(r"^[a-zA-Z0-9_-]{1,16}$", label):
            return {"ok": False, "error": "卷标格式错误"}
        rc, out, err = _run(["mkfs.ext4", "-F", "-L", label, dev], timeout=300)
        return {"ok": rc == 0, "output": out.strip(), "error": err.strip(), "status": get_storage_status()}
    return {"ok": False, "error": f"Unknown action: {action}"}


# =============================================================================
# 6. NETWORK, DHCP & ROUTING
# =============================================================================
def get_network_status() -> dict:
    ifaces = []
    rc, out, _ = _run(["ip", "-j", "addr", "show"])
    if rc == 0 and out.strip():
        try:
            for item in json.loads(out):
                if item.get("ifname") in ("lo", "dummy0", "sit0", "teql0"):
                    continue
                ifaces.append({
                    "name": item.get("ifname"),
                    "operstate": item.get("operstate", "UNKNOWN"),
                    "mac": item.get("address", ""),
                    "mtu": item.get("mtu", 1500),
                    "master": item.get("master", ""),
                    "addrs": [{"family": a.get("family"), "local": a.get("local"), "prefixlen": a.get("prefixlen"), "scope": a.get("scope")} for a in item.get("addr_info", [])],
                })
        except Exception:
            pass

    routes = []
    for fam in ("-4", "-6"):
        rc, out, _ = _run(["ip", "-j", fam, "route", "show"])
        if rc == 0 and out.strip():
            try:
                routes += [dict(r, family=fam[1]) for r in json.loads(out)]
            except Exception:
                pass

    neighs = []
    rc, out, _ = _run(["ip", "-j", "neigh", "show"])
    if rc == 0 and out.strip():
        try:
            for n in json.loads(out):
                if n.get("state") and "FAILED" not in n.get("state"):
                    neighs.append({"ip": n.get("dst", ""), "dev": n.get("dev", ""), "mac": n.get("lladdr", ""), "state": ",".join(n.get("state", []))})
        except Exception:
            pass

    net = net_mgr.status()
    cfg = net["config"]
    lan_cfg = {"address": cfg["lan"]["address"], "dhcp_server": cfg["lan"]["dhcp"],
               "pool_offset": cfg["lan"]["pool_offset"], "pool_size": cfg["lan"]["pool_size"],
               "lease_hours": cfg["lan"]["lease_hours"], "dns": cfg["lan"]["dns"]}
    w = cfg["wan"]
    wan_cfg = {"mode": w["proto"], "address": w["address"], "gateway": w["gateway"], "dns": w["dns"]}
    return {"interfaces": ifaces, "routes": routes, "neighbors": neighs,
            "leases": [l for l in net_mgr._leases()],
            "lan_rollback_pending": net["rollback_pending"],
            "lan_config": lan_cfg, "wan_config": wan_cfg, "net": net}


NET_MGR_ACTIONS = ("save_ports", "save_wan", "save_lan", "save_ipv6", "save_dns", "lease_add",
                   "lease_del", "alias", "save_guest")


def update_network_config(data: dict) -> dict:
    action = data.get("action", "")
    if action in NET_MGR_ACTIONS:
        if action == "save_wan" and "mode" in data and "proto" not in data:
            data = dict(data, proto=data["mode"])      # old API name
        res = net_mgr.update(data)
        if res.get("ok") and action not in ("save_lan", "save_ports"):
            res["status"] = get_network_status()
        return res

    if action == "confirm_lan":
        net_mgr.confirm()
        return {"ok": True, "status": get_network_status()}

    if action == "route_add":
        try:
            dst = str(ipaddress.ip_network(str(data.get("dst", "")).strip(), strict=False))
        except ValueError:
            return {"ok": False, "error": "目标网段无效"}
        cmd = ["ip", "route", "replace", dst]
        gw = str(data.get("gateway", "")).strip()
        if gw:
            g = net_mgr._ip_list(gw)
            if not g or len(g) != 1:
                return {"ok": False, "error": "网关地址无效"}
            cmd += ["via", g[0]]
        dev = str(data.get("dev", "")).strip()
        if dev:
            if not SAFE_NAME_RE.match(dev):
                return {"ok": False, "error": "接口名无效"}
            cmd += ["dev", dev]
        rc, _, err = _run(cmd)
        return {"ok": rc == 0, "error": err.strip(), "status": get_network_status()}

    if action == "route_del":
        try:
            dst = str(ipaddress.ip_network(str(data.get("dst", "")).strip(), strict=False))
        except ValueError:
            return {"ok": False, "error": "目标网段无效"}
        rc, _, err = _run(["ip", "route", "del", dst])
        return {"ok": rc == 0, "error": err.strip(), "status": get_network_status()}

    if action == "diag_ping":
        host = str(data.get("host", "223.5.5.5")).strip()
        iface = str(data.get("iface", "")).strip()
        if not SAFE_HOST_RE.match(host):
            return {"ok": False, "error": "主机格式错误"}
        cmd = ["ping", "-c", "4", "-W", "2"]
        if iface and SAFE_NAME_RE.match(iface):
            cmd += ["-I", iface]
        rc, out, err = _run(cmd + [host], timeout=12)
        return {"ok": rc == 0, "output": (out + err).strip()}

    if action == "reload":
        rc, out, err = _run(["networkctl", "reload"])
        return {"ok": rc == 0, "output": (out + err).strip(), "status": get_network_status()}

    return {"ok": False, "error": f"Unknown network action: {action}"}


# =============================================================================
# 7. FIREWALL, LISTENING PORTS & CONNTRACK
# =============================================================================
def get_firewall_and_ports() -> dict:
    ports = []
    rc, out, _ = _run(["ss", "-tulnpH"])
    if rc == 0:
        for line in out.splitlines():
            cols = line.split()
            if len(cols) >= 5:
                proc = cols[6] if len(cols) >= 7 else ""
                m_p = re.search(r'"([^"]+)",pid=(\d+)', proc)
                ports.append({"proto": cols[0], "state": cols[1], "local": cols[4], "peer": cols[5] if len(cols) > 5 else "",
                              "process": m_p.group(1) if m_p else proc, "pid": int(m_p.group(2)) if m_p else 0})
    return {"config": load_firewall_config(), "ruleset": get_live_ruleset(), "listening_ports": ports,
            "fullcone": fullcone_mappings()}


def get_conntrack_entries(limit: int = 150) -> dict:
    entries = []
    try:
        with open("/proc/net/nf_conntrack", "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if len(entries) >= limit:
                    break
                parts = line.split()
                if len(parts) < 6:
                    continue
                kv, flags = {}, []
                for tok in parts[4:]:
                    if "=" in tok:
                        k, v = tok.split("=", 1)
                        kv.setdefault(k, v)
                    elif tok.startswith("[") and tok.endswith("]"):
                        flags.append(tok.strip("[]"))
                entries.append({
                    "family": parts[0],
                    "proto": parts[2],
                    "timeout": int(parts[4]) if parts[4].isdigit() else 0,
                    "state": parts[5] if parts[2] == "tcp" and "=" not in parts[5] else "",
                    "src": kv.get("src", ""), "dst": kv.get("dst", ""),
                    "sport": kv.get("sport", ""), "dport": kv.get("dport", ""),
                    "bytes": int(kv.get("bytes", "0") or 0),
                    "hw_offloaded": "HW_OFFLOAD" in flags,
                    "sw_offloaded": "OFFLOAD" in flags and "HW_OFFLOAD" not in flags,
                    "offloaded": "OFFLOAD" in flags or "HW_OFFLOAD" in flags,
                    "flags": flags,
                })
    except Exception:
        pass
    return {"count": _read_int("/proc/sys/net/netfilter/nf_conntrack_count", 0),
            "max": _read_int("/proc/sys/net/netfilter/nf_conntrack_max", 65536), "entries": entries}


def flush_conntrack() -> dict:
    rc, out, err = _run(["conntrack", "-F"])
    return {"ok": rc == 0, "output": (out + err).strip()}


# =============================================================================
# 8. SYSTEM INFO & LOGS
# =============================================================================
def get_system_info() -> dict:
    _, uname, _ = _run(["uname", "-a"])
    os_name = "Debian GNU/Linux 13 (trixie)"
    for line in _read("/etc/os-release").splitlines():
        if line.startswith("PRETTY_NAME="):
            os_name = line.split("=", 1)[1].strip('"')
    _, failed_out, _ = _run(["systemctl", "--failed", "--no-legend", "--no-pager"])
    return {
        "hostname": _read("/etc/hostname", "mt3600be"),
        "model": _read("/proc/device-tree/model", "GL.iNet GL-MT3600BE").rstrip("\x00"),
        "os": os_name,
        "kernel": uname.strip(),
        "failed_units": [l.strip() for l in failed_out.splitlines() if l.strip()],
        "rescue_flag": Path("/rescue").exists(),
        "last_safe_mode": _read(str(SAFE_MODE_FILE)),
        "watchdog": _read("/sys/class/watchdog/watchdog0/state", "n/a") + " / timeout " + _read("/sys/class/watchdog/watchdog0/timeout", "?") + "s",
        "mtd": _read("/proc/mtd"),
        "cmdline": _read("/proc/cmdline"),
    }


def get_logs(source: str = "dmesg", lines: int = 120) -> str:
    lines = max(20, min(500, int(lines)))
    if source == "journal":
        _, out, err = _run(["journalctl", "-n", str(lines), "--no-pager"])
        return out or err
    if source == "webui":
        _, out, err = _run(["journalctl", "-u", "mt3600be-webui", "-n", str(lines), "--no-pager"])
        return out or err
    _, out, err = _run(["dmesg", "-T"])
    return "\n".join((out or err).splitlines()[-lines:])
