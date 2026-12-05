"""Background 1-second hardware & network telemetry collector for GL.iNet GL-MT3600BE."""

import threading
import time
from collections import deque
from pathlib import Path

# eth0 = WAN (RTL8221B 2.5G), eth1 = LAN (MT7987 internal 2.5G PHY); Wi-Fi netdevs are added dynamically
WAN_IFACE = "eth0"
LAN_IFACE = "eth1"
BASE_IFACES = [WAN_IFACE, LAN_IFACE]

# hwmon name -> (display name, source tag)
HWMON_LABELS = {
    "mdio_bus:07": ("WAN PHY (RTL8221B)", "phy"),
    "mt7996_phy0.0": ("Wi-Fi 2.4G", "wifi"),
    "mt7996_phy0.1": ("Wi-Fi 5G", "wifi"),
}


def _read_text(path: str, default: str = "") -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="ignore").strip()
    except Exception:
        return default


def _read_int(path: str, default: int = 0) -> int:
    try:
        return int(_read_text(path))
    except Exception:
        return default


def is_wifi_iface(name: str) -> bool:
    return Path(f"/sys/class/net/{name}/phy80211").exists()


def hwmon_name(hw) -> str:
    """hwmon name with the wiphy index normalised (mt7996_phyN.x -> mt7996_phy0.x after a driver reload)."""
    n = _read_text(str(Path(hw) / "name"))
    return ("mt7996_phy0" + n[n.index("."):]) if n.startswith("mt7996_phy") and "." in n else n


def find_hwmon(name: str):
    root = Path("/sys/class/hwmon")
    if root.exists():
        for hw in sorted(root.glob("hwmon*")):
            if hwmon_name(hw) == name:
                return hw
    return None


def count_ppe_bound(max_lines: int = 20000) -> dict:
    """Count PPE FOE entries per state from MediaTek debugfs (ppe0/ppe1)."""
    out = {}
    for ppe in sorted(Path("/sys/kernel/debug").glob("ppe[0-9]")):
        bound = unbound = total = 0
        try:
            with open(ppe / "entries", "r", encoding="utf-8", errors="ignore") as f:
                for i, line in enumerate(f):
                    if i >= max_lines:
                        break
                    total += 1
                    if " BND " in line:
                        bound += 1
                    elif " UNB " in line:
                        unbound += 1
        except Exception:
            pass
        out[ppe.name] = {"bound": bound, "unbound": unbound, "total": total}
    return out


class TelemetryCollector:
    def __init__(self, history_len: int = 90):
        self.history_len = history_len
        self.history = deque(maxlen=history_len)
        self.latest = {}
        self._lock = threading.Lock()
        self._prev_cpu = {}
        self._prev_net = {}
        self._prev_time = 0.0
        self._hwmon_cache = (0.0, [], None)
        self._ppe_cache = (0.0, {})
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self._sample()
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _read_cpu_times(self) -> dict:
        out = {}
        for line in _read_text("/proc/stat").splitlines():
            if not line.startswith("cpu"):
                break
            parts = line.split()
            nums = [int(x) for x in parts[1:9]]
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
            out[parts[0]] = (sum(nums), idle)
        return out

    def _read_net_bytes(self) -> dict:
        out = {}
        for line in _read_text("/proc/net/dev").splitlines()[2:]:
            if ":" not in line:
                continue
            name, rest = line.split(":", 1)
            name = name.strip()
            cols = rest.split()
            if len(cols) >= 16:
                out[name] = {
                    "rx_bytes": int(cols[0]),
                    "rx_packets": int(cols[1]),
                    "rx_errs": int(cols[2]),
                    "rx_drop": int(cols[3]),
                    "tx_bytes": int(cols[8]),
                    "tx_packets": int(cols[9]),
                    "tx_errs": int(cols[10]),
                    "tx_drop": int(cols[11]),
                }
        return out

    def _read_memory(self) -> dict:
        info = {}
        for line in _read_text("/proc/meminfo").splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                parts = v.strip().split()
                if parts and parts[0].isdigit():
                    info[k] = int(parts[0]) * 1024
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", 0)
        used = max(0, total - avail)
        swap_total = info.get("SwapTotal", 0)
        swap_used = max(0, swap_total - info.get("SwapFree", 0))
        return {
            "total": total,
            "used": used,
            "available": avail,
            "free": info.get("MemFree", 0),
            "buffers_cached": info.get("Buffers", 0) + info.get("Cached", 0) + info.get("SReclaimable", 0),
            "percent": round((used / total) * 100, 1) if total else 0.0,
            "swap_total": swap_total,
            "swap_used": swap_used,
            "swap_percent": round((swap_used / swap_total) * 100, 1) if swap_total else 0.0,
        }

    def _read_thermals(self, now: float) -> tuple:
        sensors = []
        for p in sorted(Path("/sys/class/thermal").glob("thermal_zone*")):
            t_val = _read_int(str(p / "temp"), -1)
            if t_val >= 0:
                t_type = _read_text(str(p / "type"), p.name)
                sensors.append({
                    "id": p.name,
                    "name": "CPU (SoC)" if "cpu" in t_type else t_type,
                    "temp_c": round(t_val / 1000.0, 1),
                    "source": "soc",
                })
        # hwmon sensors (PHY, Wi-Fi bands) and fan: refresh every 5s
        if now - self._hwmon_cache[0] >= 5.0:
            hw_sensors = []
            fan = None
            root = Path("/sys/class/hwmon")
            if root.exists():
                for hw in sorted(root.glob("hwmon*")):
                    name = hwmon_name(hw)
                    if name in HWMON_LABELS:
                        t = _read_int(str(hw / "temp1_input"), -1)
                        if t > 0:
                            label, src = HWMON_LABELS[name]
                            hw_sensors.append({"id": hw.name, "name": label, "temp_c": round(t / 1000.0, 1), "source": src})
                    elif name == "pwmfan":
                        fan = {
                            "rpm": _read_int(str(hw / "fan1_input"), 0),
                            "pwm": _read_int(str(hw / "pwm1"), 0),
                            "enable": _read_int(str(hw / "pwm1_enable"), 1),
                        }
            self._hwmon_cache = (now, hw_sensors, fan)
        sensors.extend(self._hwmon_cache[1])
        return sensors, self._hwmon_cache[2]

    def _read_conntrack_summary(self) -> dict:
        count = _read_int("/proc/sys/net/netfilter/nf_conntrack_count", 0)
        maximum = _read_int("/proc/sys/net/netfilter/nf_conntrack_max", 65536)
        tcp = udp = icmp = other = hw_offloaded = sw_offloaded = 0
        try:
            with open("/proc/net/nf_conntrack", "r", encoding="utf-8", errors="ignore") as f:
                for i, line in enumerate(f):
                    if i >= 4096:
                        break
                    if "[HW_OFFLOAD]" in line:
                        hw_offloaded += 1
                    elif "[OFFLOAD]" in line:
                        sw_offloaded += 1
                    parts = line.split()
                    if len(parts) >= 3:
                        proto = parts[2]
                        if proto == "tcp":
                            tcp += 1
                        elif proto == "udp":
                            udp += 1
                        elif proto in ("icmp", "icmpv6"):
                            icmp += 1
                        else:
                            other += 1
        except Exception:
            pass
        return {
            "count": count,
            "max": maximum,
            "percent": round((count / maximum) * 100, 1) if maximum else 0.0,
            "tcp": tcp,
            "udp": udp,
            "icmp": icmp,
            "other": other,
            "hw_offloaded": hw_offloaded,
            "sw_offloaded": sw_offloaded,
            "offloaded": hw_offloaded + sw_offloaded,
        }

    def _read_ppe_quick(self, now: float) -> dict:
        if now - self._ppe_cache[0] >= 5.0:
            self._ppe_cache = (now, count_ppe_bound())
        return self._ppe_cache[1]

    def _sample(self):
        now = time.monotonic()  # rates and caches: immune to the NTP jump at boot
        dt = now - self._prev_time if self._prev_time else 1.0
        if dt <= 0.05:
            dt = 1.0

        cur_cpu = self._read_cpu_times()
        cpu_pct = {}
        for k, (tot, idle) in cur_cpu.items():
            if k in self._prev_cpu:
                ptot, pidle = self._prev_cpu[k]
                dtot = tot - ptot
                pct = ((dtot - (idle - pidle)) / dtot * 100.0) if dtot > 0 else 0.0
                cpu_pct[k] = round(max(0.0, min(100.0, pct)), 1)
            else:
                cpu_pct[k] = 0.0
        self._prev_cpu = cur_cpu

        cores = []
        for idx in range(4):
            cname = f"cpu{idx}"
            online = 1 if idx == 0 else _read_int(f"/sys/devices/system/cpu/{cname}/online", 1)
            freq_khz = _read_int(f"/sys/devices/system/cpu/{cname}/cpufreq/scaling_cur_freq", 0)
            cores.append({
                "id": idx,
                "name": cname,
                "online": bool(online),
                "usage": cpu_pct.get(cname, 0.0),
                "freq_mhz": round(freq_khz / 1000.0) if freq_khz else 0,
            })

        load_parts = _read_text("/proc/loadavg").split()
        loadavg = [float(load_parts[i]) for i in range(3)] if len(load_parts) >= 3 else [0.0, 0.0, 0.0]
        uptime_raw = _read_text("/proc/uptime")
        uptime_s = float(uptime_raw.split()[0]) if uptime_raw else 0.0

        cur_net = self._read_net_bytes()
        net_rates = {}
        try:
            import net_mgr
            rl = net_mgr.roles()
        except Exception:  # noqa: BLE001
            rl = {"wan_l3": WAN_IFACE, "lan_ports": [LAN_IFACE]}
        base = set(BASE_IFACES) | {rl.get("wan_l3") or WAN_IFACE}
        for iface, stats in cur_net.items():
            if iface not in base and not is_wifi_iface(iface):
                continue
            prev = self._prev_net.get(iface)
            if prev:
                rx_bps = max(0.0, (stats["rx_bytes"] - prev["rx_bytes"]) / dt)
                tx_bps = max(0.0, (stats["tx_bytes"] - prev["tx_bytes"]) / dt)
                rx_pps = max(0.0, (stats["rx_packets"] - prev["rx_packets"]) / dt)
                tx_pps = max(0.0, (stats["tx_packets"] - prev["tx_packets"]) / dt)
            else:
                rx_bps = tx_bps = rx_pps = tx_pps = 0.0
            net_rates[iface] = {
                "rx_Bps": round(rx_bps, 1),
                "tx_Bps": round(tx_bps, 1),
                "rx_mbps": round(rx_bps * 8 / 1_000_000, 2),
                "tx_mbps": round(tx_bps * 8 / 1_000_000, 2),
                "rx_pps": round(rx_pps, 1),
                "tx_pps": round(tx_pps, 1),
                "rx_bytes": stats["rx_bytes"],
                "tx_bytes": stats["tx_bytes"],
                "rx_errs": stats["rx_errs"],
                "tx_errs": stats["tx_errs"],
            }
        self._prev_net = cur_net
        self._prev_time = now

        thermals, fan = self._read_thermals(now)
        cpu_temp = next((s["temp_c"] for s in thermals if s["source"] == "soc"), 0.0)
        wifi_temp = max((s["temp_c"] for s in thermals if s["source"] == "wifi"), default=None)
        mem = self._read_memory()
        ct = self._read_conntrack_summary()
        ppe_q = self._read_ppe_quick(now)
        wifi_rx = sum(v["rx_mbps"] for k, v in net_rates.items() if is_wifi_iface(k))
        wifi_tx = sum(v["tx_mbps"] for k, v in net_rates.items() if is_wifi_iface(k))
        wan_if = rl.get("wan_l3") or ""
        lan_ifs = rl.get("lan_ports") or [LAN_IFACE]

        snap = {
            "ts": int(time.time()),
            "uptime": int(uptime_s),
            "cpu": {
                "total": cpu_pct.get("cpu", 0.0),
                "cores": cores,
                "freq_mhz": cores[0]["freq_mhz"] if cores else 0,
                "governor": _read_text("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor", "unknown"),
                "loadavg": loadavg,
            },
            "memory": mem,
            "thermals": thermals,
            "fan": fan,
            "conntrack": ct,
            "net": net_rates,
            "ppe": ppe_q,
        }

        hist_pt = {
            "ts": int(now),
            "cpu": snap["cpu"]["total"],
            "mem": mem["percent"],
            "cpu_temp": cpu_temp,
            "wifi_temp": wifi_temp,
            "fan_rpm": (fan or {}).get("rpm", 0),
            "ct": ct["count"],
            "ct_offload": ct["offloaded"],
            "wan_rx_mbps": net_rates.get(wan_if, {}).get("rx_mbps", 0.0),
            "wan_tx_mbps": net_rates.get(wan_if, {}).get("tx_mbps", 0.0),
            "lan_rx_mbps": round(sum(net_rates.get(i, {}).get("rx_mbps", 0.0) for i in lan_ifs), 2),
            "lan_tx_mbps": round(sum(net_rates.get(i, {}).get("tx_mbps", 0.0) for i in lan_ifs), 2),
            "wifi_rx_mbps": round(wifi_rx, 2),
            "wifi_tx_mbps": round(wifi_tx, 2),
        }

        with self._lock:
            self.latest = snap
            self.history.append(hist_pt)

    def _loop(self):
        while not self._stop.wait(1.0):
            try:
                self._sample()
            except Exception:
                pass

    def get_snapshot(self) -> dict:
        with self._lock:
            return {"latest": self.latest, "history": list(self.history)}
