#!/usr/bin/env python3
"""End-to-end self-test for the GL-MT3600BE WebUI. Run ON the device:

    MT_PW=debian python3 selftest.py

Every state-changing test restores the original value afterwards.
"""
import base64
import http.cookiejar
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
from pathlib import Path
import urllib.request

BASE = os.environ.get("MT_BASE", "http://127.0.0.1")
PW = os.environ.get("MT_PW", "debian")
LAN_IP = os.environ.get("MT_LAN_IP", "192.168.26.1")

results = []
jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def req(path, data=None, raw=False):
    body = json.dumps(data).encode() if data is not None else None
    r = urllib.request.Request(BASE + path, data=body, headers={"Content-Type": "application/json"})
    try:
        with opener.open(r, timeout=30) as resp:
            payload = resp.read()
            # the jar expires cookies by wall clock; on a fresh install the first NTP
            # sync jumps this clock by months mid-run, so keep the session cookie
            for c in jar:
                c.expires = None
            return resp.status, (payload if raw else json.loads(payload))
    except urllib.error.HTTPError as e:
        payload = e.read()
        try:
            return e.code, (payload if raw else json.loads(payload))
        except Exception:
            return e.code, payload


def get(path):
    return req(path)[1]


LOG = os.environ.get("MT_LOG", "/root/selftest.log")
SKIP = set(filter(None, os.environ.get("MT_SKIP", "").split(",")))
open(LOG, "w").close()


def trace(line):
    """Append to the on-flash log and fsync, so a hang leaves the last step behind."""
    with open(LOG, "a") as f:
        f.write(line + "\n")
        f.flush()
        os.fsync(f.fileno())


def post(path, data):
    trace(f"POST {path} {json.dumps(data, ensure_ascii=False)[:160]}")
    return req(path, data)[1]


def sh(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True).stdout.strip()


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    line = f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not cond else "")
    trace(line)
    print(line, flush=True)


def section(title):
    trace(f"== {title}")
    print(f"\n== {title}", flush=True)


def skipped(key):
    if key in SKIP:
        check(f"(skipped: {key})", True)
        return True
    return False


# ---------------------------------------------------------------- auth & static
section("auth / static")
st, d = req("/api/system")
check("unauthenticated API -> 401", st == 401, st)
st, d = req("/api/auth/login", {"username": "root", "password": "wrong-password"})
check("wrong password -> 401", st == 401, st)
st, d = req("/api/auth/login", {"username": "root", "password": PW})
check("login", st == 200 and d.get("ok"), d)
for p in ("/", "/app.js", "/style.css", "/icons/sprite.svg"):
    st, body = req(p, raw=True)
    check(f"static {p}", st == 200 and len(body) > 500, f"{st} {len(body)}")
st, body = req("/../../etc/shadow", raw=True)
check("path traversal blocked", b"root:" not in body, body[:40])
st, body = req("/%2e%2e/%2e%2e/etc/shadow", raw=True)
check("encoded path traversal blocked", b"root:" not in body, body[:40])

# ---------------------------------------------------------------- GET endpoints
section("read endpoints")
t1 = get("/api/telemetry")
time.sleep(2.2)
t2 = get("/api/telemetry")
L = t2.get("latest", {})
check("telemetry cpu/mem/thermals", L.get("cpu") and L.get("memory", {}).get("total", 0) > 3e9 and len(L.get("thermals", [])) >= 4, len(L.get("thermals", [])))
check("telemetry history grows", len(t2.get("history", [])) > len(t1.get("history", [])) or len(t2["history"]) >= 90)
check("telemetry fan rpm", (L.get("fan") or {}).get("rpm", 0) > 500, L.get("fan"))
check("telemetry eth0/eth1 rates", "eth0" in L.get("net", {}) and "eth1" in L.get("net", {}))
ov = get("/api/overview")
check("overview ports + wifi radios", len(ov["ports"]["ports"]) == 2 and len(ov["wifi"]["radios"]) == 2)
acc = get("/api/accel")
check("accel ppe0/ppe1 debugfs", set(acc.get("ppe", {})) >= {"ppe0", "ppe1"}, acc.get("ppe"))
check("accel nic offloads eth0/eth1", set(acc.get("nic_offloads", {})) == {"eth0", "eth1"})
check("accel irqs listed", any("ethernet" in i["name"] for i in acc.get("irqs", [])))
check("boot ruleset loaded by nftables.service this boot", sh("systemctl is-failed nftables") != "failed",
      sh("journalctl -u nftables -b --no-pager | grep -m3 Error"))
cpu = get("/api/cpu")
check("cpu freqs 0.5-2.0GHz", cpu.get("available_frequencies_khz") == [500000, 1300000, 1600000, 2000000], cpu.get("available_frequencies_khz"))
check("cpu leds", {l["name"] for l in cpu.get("leds", [])} >= {"blue:status", "white:status"})
check("cpu fan trips", len(cpu["fan"].get("trips", [])) >= 4 and cpu["fan"].get("present"))
wifi = get("/api/wifi")
bands = [b["label"] for p in wifi.get("phys", []) for b in p["bands"]]
check("wifi 2.4G + 5G bands", "2.4 GHz" in bands and "5 GHz" in bands, bands)
check("wifi EHT capable", all(b["eht"] for p in wifi["phys"] for b in p["bands"]))
check("wifi driver loaded", wifi.get("driver", "").startswith("mt76"))
ports = get("/api/ports")
pmap = {p["name"]: p for p in ports["ports"]}
check("ports eth1 link 2.5G", pmap["eth1"]["carrier"] and pmap["eth1"]["speed_mbps"] == 2500, pmap["eth1"]["speed_mbps"])
check("ports eth0 RTL8221B + temp", "RTL8221B" in pmap["eth0"]["phy_driver"] and (pmap["eth0"]["phy_temp_c"] or 0) > 10)
check("ports advertised 2500baseT", "2500baseT/Full" in pmap["eth1"]["advertised"])
sto = get("/api/storage")
check("storage ubi volumes kernel+rootfs", {v["name"] for v in sto["volumes"]} == {"kernel", "rootfs"})
check("storage nand ok (no bad/ecc fail)", sto["nand"]["ecc_failures"] == 0 and sto["ubi"]["bad_peb_count"] == 0, sto["nand"])
check("storage root mount", any(m["mountpoint"] == "/" for m in sto["mounts"]))
net = get("/api/network")
check("network lan config", net["lan_config"]["address"].startswith(LAN_IP))
check("network dhcp leases parsed", isinstance(net.get("leases"), list))
fw = get("/api/firewall")
check("firewall ruleset loaded", "table inet mt_fw" in fw.get("ruleset", "") and "table ip mt_nat" in fw["ruleset"])
check("firewall listening :80 + :22", any(p["local"].endswith(":80") for p in fw["listening_ports"]) and any(p["local"].endswith(":22") for p in fw["listening_ports"]))
ct = get("/api/conntrack?limit=20")
check("conntrack entries", ct.get("count", 0) >= 1 and isinstance(ct.get("entries"), list))
sysi = get("/api/system")
check("system info", "MT3600BE" in sysi.get("model", "") and not sysi.get("failed_units"), sysi.get("failed_units"))
for src in ("dmesg", "journal", "webui"):
    lg = get(f"/api/logs?source={src}&lines=30")
    check(f"logs {src}", len(lg.get("text", "")) > 20)

# ---------------------------------------------------------------- acceleration
section("hardware acceleration")
orig_mode, orig_devs = acc["offload_mode"], acc["ppe_devices"]
r = post("/api/accel", {"offload_mode": "sw", "ppe_devices": ["eth0", "eth1"]})
check("accel -> sw flowtable", r.get("ok") and "offload" not in r["status"]["live_flowtable"].split("devices")[1], r.get("errors"))
r = post("/api/accel", {"offload_mode": "off"})
check("accel -> off (no flowtable)", r.get("ok") and not r["status"]["live_flowtable"])
r = post("/api/accel", {"offload_mode": "hw", "ppe_auto": False, "ppe_devices": ["eth0"]})
ft = r["status"]["live_flowtable"]
check("manual device list: flowtable = eth0 only (hw)", r.get("ok") and "flags offload" in ft and "devices = { eth0 }" in ft, ft[:200])
r = post("/api/accel", {"ppe_auto": True})
ft = r["status"]["live_flowtable"]
check("auto devices: eth0 + eth1 (+ Wi-Fi/USB present)", r.get("ok") and "eth0" in ft and "eth1" in ft
      and all(d in ft for d in r["status"]["auto_devices"]), ft[:200])
r = post("/api/accel", {"offload_mode": orig_mode, "ppe_devices": orig_devs, "ppe_auto": acc.get("ppe_auto", True)})
check("accel -> restore original mode", r.get("ok") and (("flags offload" in r["status"]["live_flowtable"]) == (orig_mode == "hw")), r["status"]["live_flowtable"][:200])
orig_ctmax = acc["sysctls"]["nf_conntrack_max"]
r = post("/api/accel", {"nf_conntrack_max": 131072})
check("sysctl nf_conntrack_max set", sh("sysctl -n net.netfilter.nf_conntrack_max") == "131072")
post("/api/accel", {"nf_conntrack_max": orig_ctmax})
check("sysctl nf_conntrack_max restored", sh("sysctl -n net.netfilter.nf_conntrack_max") == str(orig_ctmax))
orig_cc = acc["sysctls"]["tcp_congestion_control"]
check("BBR available (tcp_bbr kmod)", "bbr" in sh("sysctl -n net.ipv4.tcp_available_congestion_control").split()
      or sh("modprobe tcp_bbr && echo y") == "y")
post("/api/accel", {"tcp_congestion_control": "bbr"})
check("sysctl tcp cc -> bbr", sh("sysctl -n net.ipv4.tcp_congestion_control") == "bbr")
check("bbr persisted in sysctl.d", "net.ipv4.tcp_congestion_control = bbr" in sh("cat /etc/sysctl.d/99-mt3600be-webui.conf"))
post("/api/accel", {"tcp_congestion_control": "cubic"})
check("sysctl tcp cc -> cubic", sh("sysctl -n net.ipv4.tcp_congestion_control") == "cubic")
post("/api/accel", {"tcp_congestion_control": orig_cc if orig_cc in ("bbr", "cubic", "reno") else "cubic"})
check("sch_fq available (for default_qdisc fq)", sh("modprobe sch_fq && echo y") == "y")
r = post("/api/accel", {"irq_balance": True})
aff = {i["name"] + i["irq"]: i["affinity"] for i in r["status"]["irqs"] if "xhci" not in i["name"]}
check("irq balance spreads over cores", len(set(aff.values())) >= 2, aff)
r = post("/api/accel", {"irq_balance": acc.get("irq_balance", False)})
check("irq balance restored", r.get("ok"))
feat = acc["nic_offloads"]["eth0"].get("rx-udp-gro-forwarding", {})
if feat and not feat.get("fixed"):
    r = post("/api/accel", {"nic_feature": {"dev": "eth0", "feature": "rx-udp-gro-forwarding", "on": not feat["on"]}})
    now = r["status"]["nic_offloads"]["eth0"]["rx-udp-gro-forwarding"]["on"]
    check("ethtool -K toggle", now == (not feat["on"]), r.get("errors"))
    post("/api/accel", {"nic_feature": {"dev": "eth0", "feature": "rx-udp-gro-forwarding", "on": feat["on"]}})

# ---------------------------------------------------------------- cpu / fan / led
section("cpu / fan / led")
orig_cpu = cpu
r = post("/api/cpu", {"preset": "performance"})
time.sleep(0.5)
check("preset performance", r["status"]["governor"] == "performance" and r["status"]["cur_freq_khz"] == 2000000, (r["status"]["governor"], r["status"]["cur_freq_khz"]))
r = post("/api/cpu", {"preset": "powersave"})
check("preset powersave (max 1.3G)", r["status"]["max_freq_khz"] == 1300000 and r["status"]["governor"] == "schedutil")
r = post("/api/cpu", {"preset": "balanced"})
check("preset balanced", r["status"]["min_freq_khz"] == 500000 and r["status"]["max_freq_khz"] == 2000000)
post("/api/cpu", {"governor": orig_cpu["governor"], "min_freq_khz": orig_cpu["min_freq_khz"], "max_freq_khz": orig_cpu["max_freq_khz"]})
rpm0 = cpu["fan"]["rpm"]
r = post("/api/cpu", {"fan": {"mode": "full", "pwm": 128}})
time.sleep(4)
f = get("/api/cpu")["fan"]
check("fan full speed (pwm 255, rpm up)", f["pwm"] == 255 and f["rpm"] > rpm0, (rpm0, f["pwm"], f["rpm"]))
r = post("/api/cpu", {"fan": {"mode": "manual", "pwm": 70}})
time.sleep(4)
f = get("/api/cpu")["fan"]
check("fan manual pwm 70", f["pwm"] == 70 and f["pwm_enable"] == 1, (f["pwm"], f["rpm"]))
post("/api/cpu", {"fan": {"mode": orig_cpu["fan"].get("mode", "auto"), "pwm": 128}})
f = get("/api/cpu")["fan"]
check("fan restored to auto", f["mode"] == "auto" and f["pwm_enable"] == 1)
check("fan auto re-applies thermal PWM (not stuck at 255, not stopped while hot)", 0 < f["pwm"] < 255 if int(sh("cat /sys/class/thermal/thermal_zone0/temp")) >= 40000 else f["pwm"] < 255, f["pwm"])
post("/api/cpu", {"led": {"name": "white:status", "trigger": "heartbeat"}})
check("led trigger heartbeat", "[heartbeat]" in sh("cat /sys/class/leds/white:status/trigger"))
post("/api/cpu", {"led": {"name": "white:status", "trigger": "none", "brightness": 0}})
check("led restored", "[none]" in sh("cat /sys/class/leds/white:status/trigger"))
if not skipped("cpuhotplug") and cpu.get("hotplug_supported"):
    post("/api/cpu", {"core_online": {"id": 3, "online": False}})
    check("cpu3 offline", sh("cat /sys/devices/system/cpu/cpu3/online") == "0")
    post("/api/cpu", {"core_online": {"id": 3, "online": True}})
    check("cpu3 online again", sh("cat /sys/devices/system/cpu/cpu3/online") == "1")
if not cpu.get("hotplug_supported"):
    r = post("/api/cpu", {"core_online": {"id": 3, "online": False}})
    check("cpu hotplug unsupported -> refused, all cores stay online", not r.get("ok") and sh("cat /sys/devices/system/cpu/online") == "0-3", r.get("errors"))
r = post("/api/cpu", {"rps_enable": True})
check("rps on", sh("cat /sys/class/net/eth0/queues/rx-0/rps_cpus").endswith("f"))
post("/api/cpu", {"rps_enable": orig_cpu.get("rps_enable", False)})

# ---------------------------------------------------------------- wifi
section("wifi")
orig_cc = wifi.get("country") or "00"
had_cfg = os.path.exists("/etc/mt3600be-webui/wifi.json")
r = post("/api/wifi", {"country": "CN"})
check("regdomain -> CN", r.get("ok") and "country CN" in sh("iw reg get"), r.get("error"))
check("regdomain persisted for the loader", '"CN"' in sh("cat /etc/mt3600be-webui/wifi.json"))
r = post("/api/wifi", {"country": "XYZ"})
check("regdomain invalid rejected", not r.get("ok"))
post("/api/wifi", {"country": orig_cc})
if not had_cfg:
    sh("rm -f /etc/mt3600be-webui/wifi.json")
check("regdomain restored", f"country {orig_cc}" in sh("iw reg get"))
check("still reachable after regdomain changes", LAN_IP in sh("ip -4 -br addr show br-lan"))
ds = get("/api/wifi").get("driver_state", {})
check("wifi driver loaded via guarded service", ds.get("loaded") and not ds.get("disabled_reason") and ds.get("service") == "active", ds)
check("mt7996e not in early-boot module list", "mt7996e" not in sh("grep -vh '^#' /etc/modules-load.d/*.conf"))

# ---------------------------------------------------------------- wifi AP / STA manager
section("wifi AP / STA")
WIFIF = "/etc/mt3600be-webui/wifi.json"
wcfg_before = sh(f"cat {WIFIF} 2>/dev/null")
m = get("/api/wifi").get("manager", {})
check("wifi manager status", m.get("driver_loaded") and set(m.get("aps", {})) == {"2g", "5g"} and "sta" in m, list(m))
bad_inputs = [
    ("short key", {"band": "2g", "ssid": "x", "encryption": "psk2", "key": "1234567"}),
    ("ssid > 32 bytes", {"band": "2g", "ssid": "测" * 11, "encryption": "none"}),
    ("non-ascii key", {"band": "2g", "ssid": "x", "encryption": "psk2", "key": "密码密码密码密码"}),
    ("2.4G channel 14", {"band": "2g", "ssid": "x", "encryption": "none", "channel": 14}),
    ("2.4G 80 MHz", {"band": "2g", "ssid": "x", "encryption": "none", "width": 80}),
    ("5G ch165 @80", {"band": "5g", "ssid": "x", "encryption": "none", "channel": 165, "width": 80}),
    ("5G ch149 @160", {"band": "5g", "ssid": "x", "encryption": "none", "channel": 149, "width": 160}),
    ("bad encryption", {"band": "5g", "ssid": "x", "encryption": "wep"}),
    ("bad band", {"band": "6g", "ssid": "x", "encryption": "none"}),
]
for name, d in bad_inputs:
    r = post("/api/wifi", {"action": "save_ap", **d})
    check(f"AP invalid ({name}) rejected", not r.get("ok"), r.get("error"))
r = post("/api/wifi", {"action": "save_sta", "enabled": True, "ssid": "x", "encryption": "auto", "key": "short"})
check("STA invalid key rejected", not r.get("ok"))
check("wifi.json untouched by rejected input", sh(f"cat {WIFIF} 2>/dev/null") == wcfg_before)
r = post("/api/wifi", {"action": "scan"})
check("wifi scan", r.get("ok") and isinstance(r.get("networks"), list), (r.get("error"), len(r.get("networks", []))))


def wait_for(pred, timeout=25):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if pred():
                return True
        except Exception:
            pass
        time.sleep(1)
    return False


def wait_wifi(pred, timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        mm = get("/api/wifi").get("manager", {})
        if not mm.get("applying") and pred(mm):
            return mm
        time.sleep(3)
    return get("/api/wifi").get("manager", {})


# Wi-Fi hardware offload (MT7987 WED v3.1, kernel patch 980 + mt76 patch 995)
wed = get("/api/accel").get("wifi_wed", {})
check("WED on by default and attached", wed.get("enabled") and wed.get("active") and not wed.get("failed"), wed)
boot_apply = re.findall(r'"seconds": ([0-9.]+)', sh("journalctl -u mt3600be-wifi -b --no-pager -o cat"))
check("boot AP apply not stalled behind the loader unit (< 20 s)", boot_apply and float(boot_apply[-1]) < 20, boot_apply)
check("WED v3.1 attach logged", "attaching wed device 0 version 3.1" in sh("dmesg") or wed.get("active"), sh("dmesg | grep -i wed | tail -3"))
if not skipped("wifi_wed"):
    def wed_param(want):
        return wait_for(lambda: sh("systemctl is-active mt3600be-wifi-reload 2>/dev/null") not in ("active", "activating")
                        and sh("cat /sys/module/mt7996e/parameters/wed_enable 2>/dev/null") == want
                        and "phy" in sh("ls /sys/class/ieee80211/"), 90)
    r = post("/api/accel", {"wifi_wed": False})
    ok_off = r.get("ok") and wed_param("N")
    wo = get("/api/accel").get("wifi_wed", {})
    check("WED switch off -> driver reloaded without WED", ok_off and not wo.get("enabled") and not wo.get("active"), wo)
    r = post("/api/accel", {"wifi_wed": True})
    ok_on = r.get("ok") and wed_param("Y")
    wo = get("/api/accel").get("wifi_wed", {})
    check("WED switch on -> driver reloaded with WED", ok_on and wo.get("enabled") and wo.get("active"), wo)
    check("no WED reload left a hung-load marker", "wifi-loading" not in sh("ls /var/lib/mt3600be/") and not wo.get("failed"), sh("ls /var/lib/mt3600be/"))

if not skipped("wifi_ap"):
    r = post("/api/wifi", {"action": "save_ap", "band": "2g", "enabled": True, "ssid": "MT-selftest-2G", "encryption": "sae-mixed", "key": "selftest-key-1", "channel": 6, "width": 20})
    r2 = post("/api/wifi", {"action": "save_ap", "band": "5g", "enabled": True, "ssid": "MT-selftest-5G", "encryption": "sae", "key": "selftest-key-1", "channel": 36, "width": 80})
    m = wait_wifi(lambda x: x["aps"]["2g"].get("up") and x["aps"]["5g"].get("up"))
    a2, a5 = m["aps"]["2g"], m["aps"]["5g"]
    check("AP 2.4G up (ch 6 / 20 MHz)", r.get("ok") and a2.get("up") and a2.get("ssid") == "MT-selftest-2G" and a2.get("channel") == 6, (a2.get("service"), a2.get("channel"), a2.get("log")))
    check("AP 5G up (ch 36 / 80 MHz, WPA3)", r2.get("ok") and a5.get("up") and a5.get("channel") == 36 and a5.get("width") == 80, (a5.get("service"), a5.get("log")))
    br = sh("bridge link")
    check("APs bridged into br-lan", "wl2g" in br and "wl5g" in br and "master br-lan" in br, br)
    check("hostapd configs are root-only", sh("stat -c %a /run/mt3600be/hostapd-2g.conf") == "600")
    check("hostapd 2.12 with Wi-Fi 7 (EHT) on both bands", "v2.12" in sh("/usr/local/sbin/hostapd -v 2>&1") and all("ieee80211be=1" in sh(f"hostapd_cli -p /run/hostapd -i {i} status") for i in ("wl2g", "wl5g")))
    check("A-MPDU stall watchdog running", sh("systemctl is-active mt3600be-wifi-watchdog") == "active")
    if get("/api/firewall")["config"].get("ppe_auto", True):
        check("APs joined the offload flowtable (hotplug sync)",
              wait_for(lambda: all(i in sh("nft list flowtable inet mt_fw ft_ppe") for i in ("wl2g", "wl5g")), 20),
              sh("nft list flowtable inet mt_fw ft_ppe"))
        post("/api/accel", {"ppe_auto": True})   # re-render while the APs exist
        boot_ft = sh("grep -m1 'devices =' /etc/nftables.conf")
        check("boot ruleset hooks only built-in ports (Wi-Fi joins on hotplug)",
              "eth0" in boot_ft and "wl" not in boot_ft, boot_ft)
    if not skipped("wifi_sta"):
        r = post("/api/wifi", {"action": "save_sta", "enabled": True, "ssid": "MT-selftest-nonexistent", "encryption": "auto", "key": "selftest-key-1", "band": "5g"})
        m = wait_wifi(lambda x: x.get("last_apply", {}).get("notes") and x["sta"].get("exists"), 60)
        notes = " ".join(m.get("last_apply", {}).get("notes", []))
        check("STA to missing network: not connected, reported", r.get("ok") and not m["sta"].get("connected") and "未连上" in notes, notes)
        m = wait_wifi(lambda x: x["aps"]["5g"].get("up"), 30)
        check("5G AP back up while STA cannot connect", m["aps"]["5g"].get("up"), m["aps"]["5g"].get("log"))
        check("wpa_supplicant running on wlsta0", m["sta"].get("service") == "active" and m["sta"].get("exists"))
        r = post("/api/wifi", {"action": "save_sta", "enabled": False})
        m = wait_wifi(lambda x: not x["sta"].get("exists"), 40)
        check("STA disabled -> wlsta0 removed", not m["sta"].get("exists"))
    # ---- Wi-Fi extras: TX power, isolation, MAC filter, schedule
    r = post("/api/wifi", {"action": "save_ap", "band": "5g", "enabled": True, "ssid": "MT-selftest-5G", "encryption": "sae", "key": "selftest-key-1", "channel": 36, "width": 80, "txpower": 15})
    m = wait_wifi(lambda x: x["aps"]["5g"].get("up") and x["aps"]["5g"].get("txpower_dbm") == 15.0, 60)
    check("5G TX power limited to 15 dBm", r.get("ok") and m["aps"]["5g"].get("txpower_dbm") == 15.0, (r.get("error"), m["aps"]["5g"].get("txpower_dbm")))
    for name, d in [("txpower 99", {"action": "save_ap", "band": "2g", "ssid": "x", "encryption": "none", "txpower": 99}),
                    ("allow list empty", {"action": "save_extras", "macfilter": {"mode": "allow", "list": []}}),
                    ("bad MAC", {"action": "save_extras", "macfilter": {"mode": "deny", "list": [{"mac": "zz:00:00:00:00:00"}]}}),
                    ("schedule off == on", {"action": "save_extras", "schedule": {"enabled": True, "off": "07:00", "on": "07:00", "days": [1]}}),
                    ("schedule no days", {"action": "save_extras", "schedule": {"enabled": True, "off": "01:00", "on": "07:00", "days": []}})]:
        r = post("/api/wifi", d)
        check(f"wifi extras invalid ({name}) rejected", not r.get("ok"), r.get("error"))
    r = post("/api/wifi", {"action": "save_extras", "isolate": True, "macfilter": {"mode": "deny", "list": [{"mac": "02:5e:1f:00:00:01", "name": "selftest"}]}})
    m = wait_wifi(lambda x: x["aps"]["2g"].get("up") and x["aps"]["5g"].get("up"), 60)
    conf5 = sh("cat /run/mt3600be/hostapd-5g.conf")
    check("isolation: ap_isolate in hostapd + cross-band bridge rule", r.get("ok") and "ap_isolate=1" in conf5
          and '"wl2g", "wl5g"' in sh("nft list table bridge mt_br 2>&1"), sh("nft list table bridge mt_br 2>&1")[:200])
    check("MAC deny list active in hostapd", "deny_mac_file=" in conf5 and "02:5e:1f:00:00:01" in sh("cat /run/mt3600be/hostapd.deny"))
    r = post("/api/wifi", {"action": "block_mac", "mac": "02:5e:1f:00:00:02"})
    check("block client applied live (no hostapd restart)", r.get("ok") and r.get("live") and "02:5e:1f:00:00:02" in sh("cat /run/mt3600be/hostapd.deny"), r)
    now = time.localtime()
    t_off = time.strftime("%H:%M", time.localtime(time.time() - 120))
    t_on = time.strftime("%H:%M", time.localtime(time.time() + 600))
    r = post("/api/wifi", {"action": "save_extras", "schedule": {"enabled": True, "off": t_off, "on": t_on, "days": [1, 2, 3, 4, 5, 6, 7]}})
    m = wait_wifi(lambda x: not x["aps"]["2g"].get("up") and not x["aps"]["5g"].get("up"), 40)
    check("schedule window -> APs off", r.get("ok") and m.get("schedule_off") and not m["aps"]["5g"].get("up"), (r.get("error"), m.get("schedule_off")))
    check("schedule timer installed", sh("systemctl is-active mt3600be-wifi-schedule.timer") == "active")
    r = post("/api/wifi", {"action": "save_extras", "isolate": False, "macfilter": {"mode": "off", "list": []},
                           "schedule": {"enabled": False, "off": t_off, "on": t_on, "days": [1, 2, 3, 4, 5, 6, 7]}})
    m = wait_wifi(lambda x: x["aps"]["2g"].get("up") and x["aps"]["5g"].get("up"), 60)
    check("schedule off -> APs back, isolation rule gone", m["aps"]["5g"].get("up") and '"wl2g", "wl5g"' not in sh("nft list ruleset"))
    # restore the original Wi-Fi config (selftest values must not stay on the device)
    if wcfg_before:
        sh(f"cat > {WIFIF} <<'EOF'\n{wcfg_before}\nEOF")
    else:
        sh(f"rm -f {WIFIF}")
    post("/api/wifi", {"action": "apply"})
    orig = json.loads(wcfg_before) if wcfg_before else {}
    want2 = bool(((orig.get("radios") or {}).get("2g") or {}).get("enabled"))
    m = wait_wifi(lambda x: bool(x["aps"]["2g"].get("up")) == want2, 60)
    check("wifi config restored", sh(f"cat {WIFIF} 2>/dev/null") == wcfg_before and bool(m["aps"]["2g"].get("up")) == want2)
check("still reachable after Wi-Fi changes", LAN_IP in sh("ip -4 -br addr show br-lan"))

# ---------------------------------------------------------------- buttons / LED defaults
section("slide switch / reset button")
cpu = get("/api/cpu")
bt = cpu.get("buttons", {})
check("button daemon running", bt.get("service") == "active" and bt.get("live", {}).get("switch_level") in (0, 1), bt)
check("gpiomon watches lines 3+4", "gpiomon" in sh("pgrep -a gpiomon"))
orig_bt = dict(bt.get("config") or {})
r = post("/api/cpu", {"buttons": {"switch_action": "reboot"}})
check("invalid switch action rejected", not r.get("ok"))
r = post("/api/cpu", {"buttons": {"switch_action": "led_off", "switch_invert": True}})
time.sleep(1.5)
eng = r.get("status", {}).get("buttons", {})
live = get("/api/cpu")["buttons"]["live"]
# inverted: the factory position (level 1) now counts as engaged -> LEDs must be off
if live.get("switch_level") == 1:
    check("switch led_off + invert turns LEDs off", live.get("switch_engaged") and sh("cat /sys/class/leds/blue:status/brightness") == "0", live)
post("/api/cpu", {"buttons": {"switch_action": orig_bt.get("switch_action", "none"), "switch_invert": bool(orig_bt.get("switch_invert")), "reset_action": orig_bt.get("reset_action", "network")}})
time.sleep(1.5)
check("button config restored, LEDs back", get("/api/cpu")["buttons"]["config"] == orig_bt and (sh("cat /sys/class/leds/blue:status/brightness") != "0" or orig_bt.get("switch_action") == "led_off"), get("/api/cpu")["buttons"])
check("running LED (blue) on by default", "[default-on]" in sh("cat /sys/class/leds/blue:status/trigger") or os.path.exists("/run/mt3600be/switch-led-off"), sh("cat /sys/class/leds/blue:status/trigger"))

# ---------------------------------------------------------------- LAN bridge
section("LAN bridge")
check("eth1 is a br-lan port", "eth1" in sh("ip -br link show master br-lan"))
check("br-lan keeps eth1's MAC", sh("cat /sys/class/net/br-lan/address") == sh("cat /sys/class/net/eth1/address"))
check("DHCP server on br-lan", "DHCPServer=yes" in sh("cat /etc/systemd/network/10-lan.network") and "Name=br-lan" in sh("cat /etc/systemd/network/10-lan.network"))

# ---------------------------------------------------------------- network manager
section("network manager (OpenWrt-style)")
NETF, LANF0 = "/etc/mt3600be-webui/network.json", "/etc/systemd/network/10-lan.network"
net_before = sh(f"cat {NETF} 2>/dev/null")


ns = get("/api/network")["net"]
ncfg = ns["config"]
check("net status: roles + config + clients", ns["roles"]["lan_ports"] and "lan" in ncfg and isinstance(ns.get("clients"), list), ns.get("roles"))
check("PPPoE password is never returned", not ncfg["wan"].get("pppoe_pass"))
for name, d in [
        ("WAN port eth9", {"action": "save_ports", "wan_port": "eth9"}),
        ("VLAN 5000", {"action": "save_wan", "proto": "dhcp", "vlan": 5000}),
        ("MTU 100", {"action": "save_wan", "proto": "dhcp", "mtu": 100}),
        ("multicast MAC", {"action": "save_wan", "proto": "dhcp", "macaddr": "01:00:5e:00:00:01"}),
        ("PPPoE without user", {"action": "save_wan", "proto": "pppoe", "pppoe_user": ""}),
        ("PPPoE user with newline", {"action": "save_wan", "proto": "pppoe", "pppoe_user": "a\nplugin x.so"}),
        ("lease outside LAN", {"action": "lease_add", "mac": "02:00:00:00:00:01", "ip": "10.9.9.9"}),
        ("lease bad MAC", {"action": "lease_add", "mac": "zz:zz", "ip": "192.168.26.77"}),
        ("guest overlaps LAN", {"action": "save_guest", "enabled": True, "address": "192.168.26.200/24", "ssid": "g", "key": "12345678", "bands": ["5g"]}),
        ("guest without band", {"action": "save_guest", "enabled": True, "ssid": "g", "key": "12345678", "bands": []}),
        ("bad upstream DNS", {"action": "save_dns", "upstream": "1.2.3.999"}),
        ("bad local host", {"action": "save_dns", "upstream": "", "hosts": [{"name": "bad name", "ip": "192.168.26.9"}]}),
        ("IPv6 PD /47", {"action": "save_ipv6", "enabled": True, "pd_length": 47})]:
    r = post("/api/network", d)
    check(f"net invalid ({name}) rejected", not r.get("ok"), r.get("error"))
check("network.json untouched by rejected input", sh(f"cat {NETF} 2>/dev/null") == net_before)

r = post("/api/network", {"action": "lease_add", "mac": "02:5e:1f:00:00:42", "ip": "192.168.26.242", "name": "selftest-host"})
check("static lease rendered for networkd", r.get("ok") and wait_for(lambda: "02:5e:1f:00:00:42" in sh(f"cat {LANF0}")), r.get("error"))
check("static lease host name resolves", wait_for(lambda: "192.168.26.242" in sh("resolvectl query selftest-host 2>&1")), sh("resolvectl query selftest-host 2>&1"))
r = post("/api/network", {"action": "lease_del", "mac": "02:5e:1f:00:00:42"})
check("static lease removed", r.get("ok") and wait_for(lambda: "02:5e:1f:00:00:42" not in sh(f"cat {LANF0}")))
d0 = ncfg["dns"]
r = post("/api/network", {"action": "save_dns", "upstream": d0.get("upstream", ""), "domain": d0.get("domain", "lan"),
                          "hosts": d0.get("hosts", []) + [{"name": "selftest-nas", "ip": "192.168.26.243"}]})
check("local DNS name resolves (name and name.domain)", r.get("ok") and wait_for(lambda: "192.168.26.243" in sh("resolvectl query selftest-nas 2>&1")
      and "192.168.26.243" in sh(f"resolvectl query selftest-nas.{d0.get('domain', 'lan')} 2>&1")))
post("/api/network", {"action": "save_dns", "upstream": d0.get("upstream", ""), "domain": d0.get("domain", "lan"), "hosts": d0.get("hosts", [])})
check("local DNS name removed", wait_for(lambda: "selftest-nas" not in sh("cat /etc/hosts")))

g0 = ncfg["guest"]
gaddr = g0.get("address", "192.168.27.1/24")
r = post("/api/network", {"action": "save_guest", "enabled": True, "ssid": "MT-selftest-guest", "key": "selftest-guest-1",
                          "encryption": "sae-mixed", "bands": ["2g", "5g"], "address": gaddr})
check("guest network up (br-guest + DHCP)", r.get("ok") and wait_for(lambda: gaddr.split("/")[0] in sh("ip -4 -br addr show br-guest")), r.get("error"))
check("guest firewall zone: DNS/DHCP only, internet allowed", wait_for(lambda:
      'iifname "br-guest" drop' in sh("nft list chain inet mt_fw input") and 'iifname "br-guest" oifname' in sh("nft list chain inet mt_fw forward")))
check("DNS stub listens on the guest address", wait_for(lambda: gaddr.split("/")[0] + ":53" in sh("ss -lunH")))
check("guests isolated across bands (bridge rule)", wait_for(lambda: '"wl2g-guest", "wl5g-guest"' in sh("nft list table bridge mt_br 2>&1"), 40))
if any(a.get("up") for a in get("/api/wifi")["manager"]["aps"].values()):
    check("guest BSS on the running APs", wait_for(lambda: "-guest" in sh("iw dev"), 40), sh("iw dev | grep Interface"))
post("/api/network", {"action": "save_guest", **{k: v for k, v in g0.items() if k != "key"}, "key": g0.get("key") or "", "enabled": bool(g0.get("enabled"))})
if not g0.get("enabled"):
    check("guest network removed again", wait_for(lambda: not os.path.exists("/sys/class/net/br-guest")))

out = sh("cd /opt/mt3600be-webui/backend && python3 -c \"import net_mgr as n; "
         "c = n._merge(n.DEFAULT_CONFIG, {'wan': {'proto': 'pppoe', 'vlan': 7, 'pppoe_user': 'u@isp', 'pppoe_pass': 'p\\\\\\\"w'}}); "
         "f = n.render(c); p = f[n.PPP_PEER]; print(n.validate(c) or 'OK', oct(p[1]), 'nic-eth0.7' in p[0], 'user \\\"u@isp\\\"' in p[0], "
         "'Name=ppp0' in f[n.NETWORKD_DIR / '25-ppp.network'][0], n.roles(c)['wan_zone'])\"")
check("PPPoE render: peer 0600, VLAN nic, quoted user, ppp0 network, ppp0 in WAN zone",
      out.startswith("OK 0o600 True True True") and "'ppp0'" in out, out)
r_now = get("/api/network")["net"]["roles"]
check("firewall WAN/LAN zones follow the port roles",
      all(f'"{i}"' in sh("nft list chain ip mt_nat postrouting") for i in r_now["wan_zone"]) and
      all(f'"{i}"' in sh("nft list chain inet mt_fw input") for i in r_now["lan_zone"]), r_now)
# restore the exact network config
if sh(f"cat {NETF} 2>/dev/null") != net_before:
    if net_before:
        sh(f"cat > {NETF} <<'EOF'\n{net_before}\nEOF")
    else:
        sh(f"rm -f {NETF}")
    sh("cd /opt/mt3600be-webui/backend && python3 net_mgr.py apply >/dev/null")
check("network config restored", sh(f"cat {NETF} 2>/dev/null") == net_before and LAN_IP in sh("ip -4 -br addr show br-lan"))

# ---------------------------------------------------------------- services
BK = "cd /opt/mt3600be-webui/backend && "


def restore_file(path, before):
    if before:
        with open(path, "w") as f:
            f.write(before + "\n")
        os.chmod(path, 0o600)
    else:
        sh(f"rm -f {path}")


def svc(data):
    return post("/api/services", data)


section("WireGuard")
WGF = "/etc/mt3600be-webui/wireguard.json"
wg_before = sh(f"cat {WGF} 2>/dev/null")
st = get("/api/services")
check("services status (wg / sqm / upnp / ddns)", all(k in st and "error" not in st[k] for k in ("wg", "sqm", "upnp", "ddns")),
      {k: st.get(k, {}).get("error") for k in ("wg", "sqm", "upnp", "ddns")})
for name, d in [("port 0", {"action": "save_server", "enabled": True, "port": 0}),
                ("server net = LAN", {"action": "save_server", "enabled": True, "address": "192.168.26.1/24"}),
                ("server /31", {"action": "save_server", "enabled": True, "address": "10.208.0.1/31"}),
                ("client bad key", {"action": "save_client", "enabled": True, "private_key": "abc", "address": "10.1.0.2/32",
                                    "peer_public_key": "x", "endpoint": "1.2.3.4:51820", "allowed_ips": "0.0.0.0/0"}),
                ("import garbage", {"action": "import_client", "text": "hello"})]:
    r = svc({"service": "wg", **d})
    check(f"wg invalid ({name}) rejected", not r.get("ok"), r.get("error"))
check("wireguard.json untouched by rejected input", sh(f"cat {WGF} 2>/dev/null") == wg_before)

NS = ("ip netns del wgt 2>/dev/null; ip link del vwgt0 2>/dev/null; ip netns add wgt && ip link add vwgt0 type veth peer name vwgt1 && "
      "ip link set vwgt1 netns wgt && ip addr add 10.99.0.1/24 dev vwgt0 && ip link set vwgt0 up && "
      "ip -n wgt addr add 10.99.0.2/24 dev vwgt1 && ip -n wgt link set vwgt1 up && ip -n wgt link set lo up")
sh(NS)
r = svc({"service": "wg", "action": "save_server", "enabled": True, "port": 51820, "address": "10.208.0.1/24",
         "endpoint": "10.99.0.1", "client_route": "lan", "dns": ""})
check("WG server up (wg0 10.208.0.1/24)", r.get("ok") and wait_for(lambda: "10.208.0.1/24" in sh("ip -br addr show wg0")), r.get("error"))
inp = sh("nft list chain inet mt_fw input")
check("WG: UDP 51820 open on WAN, wg0 trusted like LAN", "udp dport 51820 accept" in inp and '"wg0"' in inp, inp[-300:])
r = svc({"service": "wg", "action": "add_peer", "name": "selftest-phone"})
pid = r.get("id")
r2 = svc({"service": "wg", "action": "peer_conf", "id": pid})
conf = r2.get("conf", "")
check("WG peer config + QR", r.get("ok") and "Endpoint = 10.99.0.1:51820" in conf and "AllowedIPs = 10.208.0.0/24, 192.168.26.0/24" in conf
      and "Address = 10.208.0.2/32" in conf and "<svg" in r2.get("svg", ""), (r.get("error"), r2.get("error"), conf[:200]))
r = svc({"service": "wg", "action": "add_peer", "name": "selftest-phone"})
check("WG duplicate peer name rejected", not r.get("ok"), r.get("error"))
# a phone in the netns using the generated config
kv_ = dict(re.findall(r"^(\w+) = (.+)$", conf, re.M))
sh("nft insert rule inet mt_fw input iifname vwgt0 udp dport 51820 accept")
sh(f"echo '{kv_.get('PrivateKey', '')}' > /tmp/wgt.key; echo '{kv_.get('PresharedKey', '')}' > /tmp/wgt.psk; "
   "ip -n wgt link add wgc type wireguard && "
   f"ip netns exec wgt wg set wgc private-key /tmp/wgt.key peer {kv_.get('PublicKey', 'x')} preshared-key /tmp/wgt.psk "
   "endpoint 10.99.0.1:51820 allowed-ips 10.208.0.0/24,192.168.26.0/24 && "
   "ip -n wgt addr add 10.208.0.2/32 dev wgc && ip -n wgt link set wgc up && "
   "ip -n wgt route add 10.208.0.0/24 dev wgc && ip -n wgt route add 192.168.26.0/24 dev wgc")
ok_ping = wait_for(lambda: " 0% packet loss" in sh("ip netns exec wgt ping -c 2 -W 2 10.208.0.1"), 15)
check("WG remote client reaches the router through wg0", ok_ping, sh("ip netns exec wgt wg show"))
check("WG remote client reaches the LAN address", " 0% packet loss" in sh(f"ip netns exec wgt ping -c 2 -W 2 {LAN_IP}"))
p = next((x for x in get("/api/services")["wg"]["server"]["peers"] if x["id"] == pid), {})
check("WG status: peer online with traffic", p.get("online") and p.get("rx", 0) > 0, p)

# router as a client of a WireGuard server in the netns
srv_priv = sh("wg genkey")
srv_pub = sh(f"echo {srv_priv} | wg pubkey")
cli_priv = sh("wg genkey")
cli_pub = sh(f"echo {cli_priv} | wg pubkey")
sh(f"echo {srv_priv} > /tmp/wgs.key; ip -n wgt link add wgs type wireguard && "
   f"ip netns exec wgt wg set wgs listen-port 51999 private-key /tmp/wgs.key peer {cli_pub} allowed-ips 10.209.0.2/32 && "
   "ip -n wgt addr add 10.209.0.1/24 dev wgs && ip -n wgt link set wgs up")
r = svc({"service": "wg", "action": "import_client", "enabled": True, "text":
         f"[Interface]\nPrivateKey = {cli_priv}\nAddress = 10.209.0.2/32\nDNS = 10.209.0.1\n\n"
         f"[Peer]\nPublicKey = {srv_pub}\nEndpoint = 10.99.0.2:51999\nAllowedIPs = 10.209.0.0/24\nPersistentKeepalive = 5\n"})
check("WG client imported from a wg-quick config", r.get("ok") and wait_for(lambda: "10.209.0.2/32" in sh("ip -br addr show wgc0")), r.get("error"))
check("WG client tunnel passes traffic", wait_for(lambda: " 0% packet loss" in sh("ping -c 2 -W 2 10.209.0.1"), 15), sh("wg show wgc0"))
check("WG client is a masqueraded WAN-like interface", '"wgc0"' in sh("nft list chain ip mt_nat postrouting"))
c = get("/api/services")["wg"]["client"]
check("WG client status: connected, private key hidden", c.get("connected") and not c.get("private_key") and c.get("private_key_set"), c)
r = svc({"service": "wg", "action": "save_client", "enabled": True, "allowed_ips": "0.0.0.0/0"})
rules = sh("ip rule")
check("WG full tunnel: LAN via table 51820, router itself via WAN",
      r.get("ok") and wait_for(lambda: "lookup 51820" in sh("ip rule") and "suppress_prefixlength 0" in sh("ip rule"))
      and "dev wgc0" in sh("ip route get 1.1.1.1 from 192.168.26.77 iif br-lan") and "wgc0" not in sh("ip route get 1.1.1.1"),
      (r.get("error"), sh("ip rule"), sh("ip route get 1.1.1.1 from 192.168.26.77 iif br-lan")))
# clean up: test config off, netns gone, original file back
svc({"service": "wg", "action": "save_client", "enabled": False})
svc({"service": "wg", "action": "del_peer", "id": pid})
svc({"service": "wg", "action": "save_server", "enabled": False})
sh("ip netns del wgt; ip link del vwgt0 2>/dev/null; rm -f /tmp/wgt.key /tmp/wgt.psk /tmp/wgs.key")
restore_file(WGF, wg_before)
sh(BK + "python3 wg_mgr.py apply >/dev/null")
want_wg = json.loads(wg_before) if wg_before else {}
check("WireGuard config restored", sh(f"cat {WGF} 2>/dev/null") == wg_before
      and os.path.exists("/sys/class/net/wg0") == bool(want_wg.get("server", {}).get("enabled"))
      and os.path.exists("/sys/class/net/wgc0") == bool(want_wg.get("client", {}).get("enabled"))
      and "lookup 51820" not in sh("ip rule") and "vwgt0" not in sh("nft list ruleset"))

section("SQM (CAKE)")
SQF = "/etc/mt3600be-webui/sqm.json"
sqm_before = sh(f"cat {SQF} 2>/dev/null")
for name, d in [("no bandwidth", {"enabled": True, "download": 0, "upload": 0}),
                ("bad link type", {"enabled": True, "download": 1000, "overhead": "carrier-pigeon"}),
                ("negative", {"enabled": True, "download": -5})]:
    r = svc({"service": "sqm", **d})
    check(f"SQM invalid ({name}) rejected", not r.get("ok"), r.get("error"))
r = svc({"service": "sqm", "enabled": True, "download": 300000, "upload": 60000, "overhead": "ethernet", "diffserv": "diffserv4", "nat": True})
dev = (r.get("status") or {}).get("wan_dev", "eth0")
q = sh(f"tc qdisc show dev {dev}")
qi = sh("tc qdisc show dev ifb-wan")
check(f"SQM: cake egress on {dev} (60 Mbit) + ingress via ifb-wan (300 Mbit)",
      r.get("ok") and "cake" in q and "60Mbit" in q and "cake" in qi and "300Mbit" in qi and "mirred" in sh(f"tc filter show dev {dev} ingress"),
      (r.get("error"), q, qi))
check("SQM: PPE hardware offload downgraded while active", "flags offload" not in sh("nft list ruleset") and
      sh("python3 -c \"import json;print(json.load(open('/etc/mt3600be-webui/firewall.json')).get('sqm_active'))\"") == "True")
sh("ping -c 3 -W 1 223.5.5.5 >/dev/null")
st = get("/api/services")["sqm"]
check("SQM status: both directions active with counters", st.get("active") and st["upload"].get("packets", 0) > 0
      and st["download"].get("packets", 0) > 0, {k: st.get(k) for k in ("active", "service")})
sh("systemctl restart mt3600be-sqm")
check("SQM survives a service restart", "cake" in sh(f"tc qdisc show dev {dev}") and "cake" in sh("tc qdisc show dev ifb-wan"))
check("internet still works through SQM", " 0% packet loss" in sh("ping -c 3 -W 2 223.5.5.5"))
r = svc({"service": "sqm", "enabled": False, "download": 0, "upload": 0})
check("SQM disabled: qdiscs + ifb removed", r.get("ok") and "cake" not in sh(f"tc qdisc show dev {dev}")
      and not os.path.exists("/sys/class/net/ifb-wan"), r.get("error"))
restore_file(SQF, sqm_before)
os.chmod(SQF, 0o644) if sqm_before else None
if sqm_before:
    svc({"service": "sqm", **json.loads(sqm_before)})
check("SQM config restored", sh(f"cat {SQF} 2>/dev/null") == sqm_before)

section("UPnP / NAT-PMP")
UPF = "/etc/mt3600be-webui/upnp.json"
upnp_before = sh(f"cat {UPF} 2>/dev/null")
r = svc({"service": "upnp", "enabled": True, "port_min": 2000, "port_max": 1000})
check("UPnP invalid port range rejected", not r.get("ok"))
r = svc({"service": "upnp", "enabled": True, "natpmp": True, "secure_mode": True, "port_min": 1024, "port_max": 65535})
check("miniupnpd running", r.get("ok") and wait_for(lambda: sh("systemctl is-active mt3600be-upnp") == "active", 15), r.get("error"))
# a LAN host in a netns on br-lan asks for a NAT-PMP mapping + finds the IGD over SSDP
sh("ip netns del upt 2>/dev/null; ip link del vupt0 2>/dev/null; ip netns add upt && ip link add vupt0 type veth peer name vupt1 && "
   "ip link set vupt1 netns upt && ip link set vupt0 master br-lan up && ip -n upt addr add 192.168.26.250/24 dev vupt1 && "
   "ip -n upt link set vupt1 up && ip -n upt link set lo up && ip -n upt route add default via 192.168.26.1")
NATPMP = ("import socket,struct;s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.settimeout(3);"
          f"s.sendto(struct.pack('!BBHHHI',0,2,0,40123,40123,120),('{LAN_IP}',5351));"
          "d=s.recv(64);print(struct.unpack('!BBHIHHI',d[:16]))")
out = ""
for _ in range(5):
    out = sh(f"ip netns exec upt python3 -c \"{NATPMP}\" 2>&1")
    if out.startswith("(0, 130, 0"):
        break
    time.sleep(2)
check("NAT-PMP mapping granted (TCP 40123)", out.startswith("(0, 130, 0") and ", 40123, " in out, out)
check("UPnP DNAT rule in nftables", wait_for(lambda: "192.168.26.250" in sh("nft list chain inet mt_upnp_nat upnp_prerouting"), 5),
      sh("nft list table inet mt_upnp_nat"))
mp = get("/api/services")["upnp"]["mappings"]
check("UPnP mapping listed in status", any(x["ext_port"] == 40123 and x["ip"] == "192.168.26.250" for x in mp), mp)
SSDP = ("import socket;s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.settimeout(3);"
        "s.sendto(b'M-SEARCH * HTTP/1.1\\r\\nHOST: 239.255.255.250:1900\\r\\nMAN: \\\"ssdp:discover\\\"\\r\\nMX: 1\\r\\n"
        "ST: urn:schemas-upnp-org:device:InternetGatewayDevice:1\\r\\n\\r\\n',('239.255.255.250',1900));"
        "print(s.recv(2048).decode(errors='ignore'))")
out = sh(f"ip netns exec upt python3 -c \"{SSDP}\" 2>&1")
check("SSDP discovery answers with the IGD description", f"http://{LAN_IP}:5000/" in out, out[:200])
cfgfw = get("/api/firewall")["config"]
post("/api/firewall", cfgfw)
check("UPnP mapping survives a firewall reload", wait_for(lambda: "192.168.26.250" in sh("nft list chain inet mt_upnp_nat upnp_prerouting 2>&1"), 25),
      sh("nft list table inet mt_upnp_nat 2>&1"))
r = svc({"service": "upnp", "action": "clear"})
check("UPnP clear removes mappings", r.get("ok") and wait_for(lambda: "192.168.26.250" not in sh("nft list chain inet mt_upnp_nat upnp_prerouting"), 10))
sh("ip netns del upt; ip link del vupt0 2>/dev/null")
r = svc({"service": "upnp", "enabled": False})
check("UPnP disabled: daemon stopped, chains removed", r.get("ok") and sh("systemctl is-active mt3600be-upnp") != "active"
      and "mt_upnp_nat" not in sh("nft list tables"), r.get("error"))
restore_file(UPF, upnp_before)
if upnp_before:
    os.chmod(UPF, 0o644)
    svc({"service": "upnp", **json.loads(upnp_before)})
check("UPnP config restored", sh(f"cat {UPF} 2>/dev/null") == upnp_before)

section("DDNS")
DDF = "/etc/mt3600be-webui/ddns.json"
ddns_before = sh(f"cat {DDF} 2>/dev/null")
sig = sh(BK + "python3 -c \"import ddns_mgr as d; print(d.aliyun_signature({'Timestamp': '2016-02-23T12:46:24Z', 'Format': 'XML', "
         "'AccessKeyId': 'testid', 'Action': 'DescribeRegions', 'SignatureMethod': 'HMAC-SHA1', "
         "'SignatureNonce': '3ee8c1b8-83d3-44af-a94f-4e0ad82fd6cf', 'Version': '2014-05-26', 'SignatureVersion': '1.0'}, 'testsecret'))\"")
check("Aliyun signature matches the documented example", sig == "OLeaidS1JvxuMvnyHOwuJ+uX5qY=", sig)
for name, d in [("unknown provider", {"provider": "nope"}),
                ("cloudflare without token", {"provider": "cloudflare", "zone": "example.com", "record": "home", "token": ""}),
                ("bad domain", {"provider": "dnspod", "domain": "bad domain", "rr": "home", "token": "1,2"}),
                ("no IP family", {"provider": "duckdns", "domain": "x", "token": "t", "ipv4": False, "ipv6": False})]:
    r = svc({"service": "ddns", "action": "save", **d})
    check(f"DDNS invalid ({name}) rejected", not r.get("ok"), r.get("error"))
sh("rm -f /tmp/ddns-hits; (cd /tmp && python3 -c \"import http.server as h\n"
   "class H(h.BaseHTTPRequestHandler):\n"
   "  def do_GET(s):\n"
   "    open('/tmp/ddns-hits','a').write(s.path+'\\n'); s.send_response(200); s.end_headers(); s.wfile.write(b'good')\n"
   "  def log_message(s,*a): pass\n"
   "h.HTTPServer(('127.0.0.1',18099),H).serve_forever()\" >/dev/null 2>&1 &)")
time.sleep(1)
r = svc({"service": "ddns", "action": "save", "provider": "custom", "enabled": True, "ipv4": True, "ipv6": False,
         "ip_source": "web", "host": "selftest.example", "url": "http://127.0.0.1:18099/update?ip=[IP]&host=[HOST]", "password": "s3cret"})
eid = r.get("id")
hits = sh("cat /tmp/ddns-hits 2>/dev/null")
check("DDNS custom URL called with the public IPv4", r.get("ok") and bool(re.search(r"/update\?ip=\d+\.\d+\.\d+\.\d+&host=selftest.example", hits)), (r.get("error"), hits, r.get("run")))
e = next((x for x in get("/api/services")["ddns"]["entries"] if x["id"] == eid), {})
check("DDNS status ok, secret hidden", e.get("state", {}).get("A", {}).get("ok") and not e.get("password") and e.get("password_set"), e)
check("DDNS timer enabled with an active entry", sh("systemctl is-active mt3600be-ddns.timer") == "active")
n0 = len(sh("cat /tmp/ddns-hits").splitlines())
sh(BK + "python3 ddns_mgr.py run >/dev/null")
check("DDNS: unchanged IP is not re-sent", len(sh("cat /tmp/ddns-hits").splitlines()) == n0)
svc({"service": "ddns", "action": "run", "id": eid})
check("DDNS: manual update forces a request", len(sh("cat /tmp/ddns-hits").splitlines()) == n0 + 1)
r = svc({"service": "ddns", "action": "delete", "id": eid})
sh("pkill -f 'HTTPServer..127.0.0.1.,18099' ; rm -f /tmp/ddns-hits")
restore_file(DDF, ddns_before)
if not ddns_before:
    sh("systemctl disable --now mt3600be-ddns.timer >/dev/null 2>&1")
check("DDNS config restored", r.get("ok") and sh(f"cat {DDF} 2>/dev/null") == ddns_before)

# ---------------------------------------------------------------- ports
section("ports")
r = post("/api/ports", {"action": "port_state", "port": "eth1", "admin_up": False})
check("LAN shutdown refused", not r.get("ok") and sh("cat /sys/class/net/eth1/operstate") == "up")
r = post("/api/ports", {"action": "port_state", "port": "bogus0", "admin_up": False})
check("invalid port refused", not r.get("ok"))
e0 = pmap["eth0"]
r = post("/api/ports", {"action": "pause", "port": "eth0", "rx": True, "tx": True})
p0 = {p["name"]: p for p in r["status"]["ports"]}["eth0"]
check("eth0 pause on", r.get("ok") and p0["pause"]["rx"] and p0["pause"]["tx"], r.get("error"))
post("/api/ports", {"action": "pause", "port": "eth0", "rx": e0["pause"]["rx"], "tx": e0["pause"]["tx"]})
if not skipped("mtu"):
    r = post("/api/ports", {"action": "mtu", "port": "eth0", "mtu": 1492})
    check("eth0 mtu 1492", sh("cat /sys/class/net/eth0/mtu") == "1492", r.get("error"))
    post("/api/ports", {"action": "mtu", "port": "eth0", "mtu": e0["mtu"]})
    check("eth0 mtu restored", sh("cat /sys/class/net/eth0/mtu") == str(e0["mtu"]))
r = post("/api/ports", {"action": "port_speed", "port": "eth0", "mode": "1000"})
check("eth0 advertise <=1G", r.get("ok") and "2500baseT" not in sh("ethtool eth0 | sed -n '/Advertised link modes/,/Advertised pause/p'"), r.get("error"))
r = post("/api/ports", {"action": "port_speed", "port": "eth0", "mode": "auto"})
check("eth0 advertise auto (2.5G back)", "2500baseT" in sh("ethtool eth0 | sed -n '/Advertised link modes/,/Advertised pause/p'"))
if not skipped("portstate"):
    r = post("/api/ports", {"action": "port_state", "port": "eth0", "admin_up": False})
    check("eth0 admin down", int(sh("cat /sys/class/net/eth0/flags"), 16) & 1 == 0)
    post("/api/ports", {"action": "port_state", "port": "eth0", "admin_up": True})
    check("eth0 admin up", int(sh("cat /sys/class/net/eth0/flags"), 16) & 1 == 1)
if not skipped("eee"):
    r = post("/api/ports", {"action": "eee", "port": "eth0", "on": True})
    eee_ok = r.get("ok")
    post("/api/ports", {"action": "eee", "port": "eth0", "on": bool(e0["eee"])})
    check("eth0 EEE toggle (or unsupported, reported)", eee_ok or bool(r.get("error")), r.get("error"))

# ---------------------------------------------------------------- network
section("network")
LANF, WANF = "/etc/systemd/network/10-lan.network", "/etc/systemd/network/20-wan.network"
lan_before, wan_before = sh(f"cat {LANF}"), sh(f"cat {WANF}")
r = post("/api/network", {"action": "diag_ping", "host": LAN_IP, "iface": "br-lan"})
check("diag ping", r.get("ok") and "0% packet loss" in r.get("output", ""), r.get("output", "")[-80:])
r = post("/api/network", {"action": "diag_ping", "host": "1.1.1.1; reboot"})
check("diag ping injection rejected", not r.get("ok"), r)
r = post("/api/network", {"action": "route_add", "dst": "10.99.99.0/24", "dev": "br-lan"})
check("route add", any(x.get("dst") == "10.99.99.0/24" for x in r["status"]["routes"]), r.get("error"))
r = post("/api/network", {"action": "route_del", "dst": "10.99.99.0/24"})
check("route del", not any(x.get("dst") == "10.99.99.0/24" for x in r["status"]["routes"]))
r = post("/api/network", {"action": "route_add", "dst": "10.99.99.0/33"})
check("invalid route rejected", not r.get("ok"))
# invalid LAN/WAN input must be rejected AND must not touch the config files
for bad in ("999.1.1.1/24", "256.0.0.1/24", "192.168.26.0/24", "192.168.26.255/24", "192.168.26.1", "192.168.26.1/31", "abc"):
    r = post("/api/network", {"action": "save_lan", "address": bad})
    check(f"invalid LAN {bad} rejected", not r.get("ok"), r)
r = post("/api/network", {"action": "save_lan", "address": f"{LAN_IP}/24", "dns": "999.1.1.1"})
check("invalid LAN DNS rejected", not r.get("ok"))
r = post("/api/network", {"action": "save_lan", "address": f"{LAN_IP}/24", "pool_offset": 200, "pool_size": 200})
check("LAN pool outside subnet rejected", not r.get("ok"))
r = post("/api/network", {"action": "save_wan", "mode": "static", "address": "300.1.1.1/24"})
check("invalid WAN address rejected", not r.get("ok"))
check("config files untouched by rejected input", sh(f"cat {LANF}") == lan_before and sh(f"cat {WANF}") == wan_before)
check("LAN IP still present", LAN_IP in sh("ip -4 -br addr show br-lan"))
wan = net["wan_config"]
r = post("/api/network", {"action": "save_wan", **wan})
check("save wan (same config)", r.get("ok"), r.get("error"))
lan = net["lan_config"]
r = post("/api/network", {"action": "save_lan", **lan})
time.sleep(4)
check("save lan (same address) -> no rollback timer", r.get("ok") and r.get("rollback_seconds") == 0 and LAN_IP in sh("ip -4 -br addr show br-lan"), r)
check("resolved listens on LAN IP", f"{LAN_IP}:53" in sh("ss -lunH"), sh("ss -lunH | grep :53"))
if os.environ.get("MT_LAN_ROLLBACK_TEST") == "1" and not skipped("lanrollback"):
    alt = LAN_IP.rsplit(".", 1)[0] + ".2"
    lan_pre = sh(f"cat {LANF}")
    r = post("/api/network", {**lan, "action": "save_lan", "address": f"{alt}/24", "dns": alt})
    time.sleep(5)
    check(f"LAN moved to {alt} with rollback armed", r.get("ok") and r.get("rollback_seconds", 0) > 0 and alt in sh("ip -4 -br addr show br-lan"), r)
    trace("waiting for LAN auto-rollback")
    time.sleep(r.get("rollback_seconds", 120) + 15)
    check("LAN auto-rolled back to original address", LAN_IP in sh("ip -4 -br addr show br-lan") and sh(f"cat {LANF}") == lan_pre, sh("ip -4 -br addr show br-lan"))
    check("rollback state cleared", get("/api/network").get("lan_rollback_pending") == 0)

# ---------------------------------------------------------------- firewall
section("firewall")
cfg = get("/api/firewall")["config"]
c2 = json.loads(json.dumps(cfg))
c2["port_forwards"].append({"name": "selftest", "proto": "tcp", "in_iface": "any", "ext_port": "18080", "dest_ip": "192.168.26.200", "dest_port": "80", "enabled": True})
c2["custom_rules"].append({"name": "selftest", "chain": "input", "action": "accept", "proto": "tcp", "src_ip": "", "dst_port": "12345", "enabled": True})
c2["wan_allow_ping"] = not cfg["wan_allow_ping"]
r = post("/api/firewall", c2)
rs = sh("nft list ruleset")
check("port forward rendered", r.get("ok") and "dnat to 192.168.26.200:80" in rs, r.get("error"))
check("custom input rule rendered", "tcp dport 12345 accept" in rs)
c2["port_forwards"].append({"name": "bad", "proto": "tcp", "in_iface": "any", "ext_port": "1; drop", "dest_ip": "x", "dest_port": "80"})
r = post("/api/firewall", c2)
check("malformed rule ignored safely", r.get("ok") and "1; drop" not in sh("nft list ruleset"))
r = post("/api/firewall", cfg)
rs = sh("nft list ruleset")
check("firewall restored", r.get("ok") and "192.168.26.200" not in rs and "12345" not in rs)
check("LAN (br-lan + eth1) still accepted after firewall reload", bool(re.search(r'iifname \{[^}]*"br-lan"[^}]*\} accept', rs)) and '"eth1"' in rs)
check("Wi-Fi STA uplink is a WAN interface (masquerade)", bool(re.search(r'oifname \{[^}]*"wlsta0"[^}]*\} masquerade', rs)))

# NAT1 (full cone): a LAN host (netns on br-lan) talks to WAN peer .2; a *different* WAN host .3
# then sends to the mapped port. NAT1 must deliver it, NAT3 must not.
FC_NS = ("ip netns del fcl 2>/dev/null; ip netns del fcw 2>/dev/null; ip link del fcl0 2>/dev/null; ip link del fcw0 2>/dev/null; "
         "ip netns add fcl && ip netns add fcw && ip link add fcl0 type veth peer name fcl1 && ip link set fcl1 netns fcl && "
         "ip link set fcl0 master br-lan up && ip -n fcl addr add 192.168.26.249/24 dev fcl1 && ip -n fcl link set fcl1 up && "
         "ip -n fcl link set lo up && ip -n fcl route add default via 192.168.26.1 && "
         "ip link add fcw0 type veth peer name fcw1 && ip link set fcw1 netns fcw && ip addr add 198.51.100.1/24 dev fcw0 && "
         "ip link set fcw0 up && ip -n fcw addr add 198.51.100.2/24 dev fcw1 && ip -n fcw addr add 198.51.100.3/24 dev fcw1 && "
         "ip -n fcw link set fcw1 up && ip -n fcw link set lo up")
Path("/tmp/st_fc_peer.py").write_text(
    "import socket,sys\n"
    "s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.bind(('198.51.100.2',9000));s.settimeout(5)\n"
    "d,a=s.recvfrom(100);print('src',a[0],a[1],flush=True)\n"
    "t=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);t.bind(('198.51.100.3',9001));t.sendto(b'unsolicited',a)\n"
    "s.sendto(b'reply',a)\n")
Path("/tmp/st_fc_lan.py").write_text(
    "import socket,sys\n"
    "p=int(sys.argv[1]);s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.bind(('0.0.0.0',p));s.settimeout(2)\n"
    "s.sendto(b'hello',('198.51.100.2',9000));got=[]\n"
    "try:\n"
    "    while True: got.append(s.recv(100).decode())\n"
    "except socket.timeout: pass\n"
    "print(','.join(sorted(got)))\n")


def fc_probe(port):
    return sh(f"ip netns exec fcw python3 /tmp/st_fc_peer.py > /tmp/st_fc_peer.out 2>&1 & sleep 0.5; "
              f"ip netns exec fcl python3 /tmp/st_fc_lan.py {port}; wait")


sh(FC_NS)
c3 = json.loads(json.dumps(cfg))
c3["wan_ifaces"] = cfg["wan_ifaces"] + ["fcw0"]
c3["nat_type"] = "nat3"
r = post("/api/firewall", c3)
out = fc_probe(41001)
check("NAT3: reply from the contacted peer arrives", r.get("ok") and out == "reply", out)
check("NAT3: unsolicited packet from another WAN host dropped", "unsolicited" not in out, out)
c3["nat_type"] = "nat1"
r = post("/api/firewall", c3)
rs = sh("nft list table ip mt_nat")
check("NAT1 rules rendered (map + DNAT + track)", r.get("ok") and "map fullcone" in rs and "dnat ip to udp dport map @fullcone" in rs
      and "add @fullcone" in rs, r.get("error") or rs)
check("NAT1 never DNATs the router's own UDP services", "udp dport != { 68, 546" in rs, rs)
out = fc_probe(41002)
check("NAT1: unsolicited packet from another WAN host reaches the LAN host", out == "reply,unsolicited", out)
check("NAT1: external port preserved (endpoint-independent mapping)", "src 198.51.100.1 41002" in sh("cat /tmp/st_fc_peer.out"),
      sh("cat /tmp/st_fc_peer.out"))
fcm = get("/api/firewall").get("fullcone", [])
check("NAT1 mapping listed in firewall status", any(m["ext_port"] == 41002 and m["ip"] == "192.168.26.249" and m["port"] == 41002 for m in fcm), fcm)
sh("nft add element ip mt_nat fullcone '{ 41003 : 192.168.26.77 . 1234 }'")
out = fc_probe(41003)
check("NAT1: a new flow takes over a stale mapping of the same port", out == "reply,unsolicited"
      and "192.168.26.249 . 41003" in sh("nft list map ip mt_nat fullcone"), out)
c3["nat_type"] = "nat3"
r = post("/api/firewall", c3)
check("NAT3 again: full-cone map removed", r.get("ok") and "fullcone" not in sh("nft list table ip mt_nat"))
sh("ip netns del fcl; ip netns del fcw; ip link del fcl0 2>/dev/null; ip link del fcw0 2>/dev/null; rm -f /tmp/st_fc_*")
r = post("/api/firewall", cfg)
check("firewall restored after NAT test", r.get("ok") and "fcw0" not in sh("nft list ruleset")
      and get("/api/firewall")["config"].get("nat_type", "nat3") == cfg.get("nat_type", "nat3"))

r = post("/api/conntrack/flush", {})
check("conntrack flush", r.get("ok"), r.get("output"))

# ---------------------------------------------------------------- storage guards
section("storage guards")
r = post("/api/storage", {"action": "format_ext4", "device": "/dev/mtdblock6"})
check("format internal flash refused", not r.get("ok"))
r = post("/api/storage", {"action": "mount", "device": "/dev/ubi0_1", "mountpoint": "/mnt/x"})
check("mount non-USB refused", not r.get("ok"))
r = post("/api/storage", {"action": "umount", "mountpoint": "/"})
check("umount / refused", not r.get("ok"))
r = post("/api/storage", {"action": "fstrim", "mountpoint": "/"})
check("fstrim / refused (UBIFS)", not r.get("ok"))
usb = [b for b in get("/api/storage")["blockdevices"] if (b.get("path") or "").startswith("/dev/sd")]
check("usb storage present (info)", True, f"{len(usb)} device(s)")

# ---------------------------------------------------------------- system
section("system")
r = post("/api/system/password", {"password": "abc"})
check("short password rejected", not r.get("ok"))
r = post("/api/system/password", {"password": "selftest-pw-123"})
st, d = req("/api/auth/login", {"username": "root", "password": "selftest-pw-123"})
check("password change + login", r.get("ok") and st == 200)
post("/api/system/password", {"password": PW})
st, d = req("/api/auth/login", {"username": "root", "password": PW})
check("password restored", st == 200)

# ---------------------------------------------------------------- web shell
section("web shell (ttyd)")
try:
    s = socket.create_connection((LAN_IP, 7681), timeout=5)
    key = base64.b64encode(os.urandom(16)).decode()
    s.sendall((f"GET /ws HTTP/1.1\r\nHost: {LAN_IP}:7681\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Protocol: tty\r\n\r\n").encode())
    resp = s.recv(512).decode(errors="ignore")
    s.close()
    check("ttyd websocket handshake (101)", resp.startswith("HTTP/1.1 101"), resp.split("\r\n")[0])
except Exception as e:
    check("ttyd websocket handshake (101)", False, str(e))
check("ttyd bound to LAN address only", "192.168.26.1:7681" in sh("ss -ltnH | grep 7681"), sh("ss -ltnH | grep 7681"))

# ---------------------------------------------------------------- summary
fails = [r for r in results if not r[1]]
print(f"\n{len(results) - len(fails)}/{len(results)} passed")
for name, _, detail in fails:
    print(f"  FAIL {name}: {detail}")
sys.exit(1 if fails else 0)
