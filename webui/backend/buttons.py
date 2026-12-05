"""Side slide switch + reset button daemon for the GL-MT3600BE (mt3600be-buttons.service).

gpiochip0 line 3 = "mode" slide switch (high in the factory position)
gpiochip0 line 4 = "reset" button (active low: reads 0 while pressed)
Lines are watched with gpiomon (libgpiod); the kernel gpio-keys driver is not used.

Slide switch actions (hw.json "buttons"):
  none      - only shown in the WebUI
  wifi_off  - switch moved away from the factory position: all Wi-Fi off
  led_off   - switch moved away from the factory position: LEDs off
  switch_invert swaps which position counts as "engaged".
Reset button: hold >= 5 s and release -> default port roles + WAN DHCP + LAN 192.168.26.1/24, WebUI login
root/debian and the default firewall, then reboot. Shorter presses do nothing.
"""

import json
import os
import selectors
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import system_ops  # noqa: E402
import wifi_mgr  # noqa: E402
import net_mgr  # noqa: E402

CHIP = "gpiochip0"
LINE_SWITCH, LINE_RESET = 3, 4
RESET_HOLD_S = 5.0
RUN = Path("/run/mt3600be")
STATE_FILE = RUN / "buttons.json"
WIFI_OFF_FLAG = RUN / "switch-wifi-off"
LED_OFF_FLAG = RUN / "switch-led-off"
LED_DIR = Path("/sys/class/leds")

state = {"switch_level": None, "switch_engaged": False, "reset_pressed": False,
         "last_event": "", "last_reset": ""}
_reload = False


def log(msg):
    print(msg, flush=True)


def save_state():
    RUN.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def gpio_levels():
    p = subprocess.run(["gpioget", "-c", CHIP, "--numeric", str(LINE_SWITCH), str(LINE_RESET)],
                       capture_output=True, text=True, timeout=5)
    vals = p.stdout.split()
    return int(vals[0]), int(vals[1])


def cfg():
    return system_ops.load_hw_config().get("buttons") or {}


def _flag(path: Path, on: bool) -> bool:
    """Set/clear a flag file, return True if it changed."""
    if on and not path.exists():
        RUN.mkdir(parents=True, exist_ok=True)
        path.write_text(time.strftime("%F %T") + "\n", encoding="utf-8")
        return True
    if not on and path.exists():
        path.unlink()
        return True
    return False


def apply_switch(boot=False):
    c = cfg()
    level = state["switch_level"]
    engaged = (level == 0) != bool(c.get("switch_invert", False))
    state["switch_engaged"] = engaged
    action = c.get("switch_action", "none")
    wifi_changed = _flag(WIFI_OFF_FLAG, engaged and action == "wifi_off")
    led_changed = _flag(LED_OFF_FLAG, engaged and action == "led_off")
    save_state()
    log(f"switch level={level} engaged={engaged} action={action}")
    # at boot mt3600be-wifi / the WebUI start after us and read the flags themselves
    if wifi_changed and not boot and wifi_mgr.driver_loaded():
        subprocess.Popen([sys.executable, str(Path(wifi_mgr.__file__)), "apply"])
    if led_changed and not boot:
        system_ops.apply_saved_hw_config_leds()


def led_feedback(on: bool):
    """Fast blink while a long reset press is armed; restore the configured LEDs after."""
    if on:
        for name in ("blue:status", "white:status"):
            p = LED_DIR / name
            if p.exists():
                (p / "trigger").write_text("timer")
                for k in ("delay_on", "delay_off"):
                    if (p / k).exists():
                        (p / k).write_text("100")
    else:
        system_ops.apply_saved_hw_config_leds()


def network_reset():
    log("reset button held: restoring LAN / login / firewall defaults and rebooting")
    state["last_reset"] = time.strftime("%F %T")
    save_state()
    # default port roles (eth0 WAN / eth1 LAN), WAN DHCP, LAN 192.168.26.1/24 + DHCP, guest off
    subprocess.run(["systemctl", "stop", "mt3600be-net-rollback.timer"], capture_output=True)
    subprocess.run(["systemctl", "disable", "mt3600be-pppoe.service"], capture_output=True)
    try:
        net_mgr.reset_defaults()
    except Exception as e:  # noqa: BLE001
        log(f"net reset failed: {e}")
    for f in ("/etc/mt3600be-webui/auth.json", "/etc/mt3600be-webui/firewall.json"):
        Path(f).unlink(missing_ok=True)
    os.sync()
    subprocess.run(["systemctl", "reboot"])


def on_hup(*_):
    global _reload
    _reload = True


def main():
    global _reload
    signal.signal(signal.SIGHUP, on_hup)
    sw, rst = gpio_levels()
    state["switch_level"], state["reset_pressed"] = sw, rst == 0
    apply_switch(boot=True)
    # no -p: pinctrl_moore rejects a debounce config (EOPNOTSUPP); debounced below instead
    proc = subprocess.Popen(["gpiomon", "-c", CHIP, "-e", "both", "-F", "%o %e",
                             str(LINE_SWITCH), str(LINE_RESET)],
                            stdout=subprocess.PIPE)
    fd = proc.stdout.fileno()
    sel = selectors.DefaultSelector()
    sel.register(fd, selectors.EVENT_READ)
    buf = b""
    pressed_at, armed, switch_due = None, False, None
    while True:
        if _reload:
            _reload = False
            apply_switch()
        if proc.poll() is not None:
            log("gpiomon exited")
            return 1
        lines = []
        if sel.select(timeout=0.1):
            chunk = os.read(fd, 4096)
            buf += chunk
            *done, buf = buf.split(b"\n")
            lines = [l.decode(errors="ignore") for l in done]
        for line in lines:
            try:
                off, edge = (int(x) for x in line.split())
            except ValueError:
                continue
            level = 1 if edge == 1 else 0  # 1 = rising, 2 = falling
            state["last_event"] = f"{time.strftime('%F %T')} line{off} {'rising' if level else 'falling'}"
            if off == LINE_SWITCH:
                # the slide switch bounces: act on the last edge after 300 ms of quiet
                state["switch_level"] = level
                switch_due = time.monotonic() + 0.3
            elif off == LINE_RESET:
                if level == 0:
                    if pressed_at is None:
                        pressed_at, armed = time.monotonic(), False
                    state["reset_pressed"] = True
                    save_state()
                else:
                    held = time.monotonic() - pressed_at if pressed_at else 0
                    if held < 0.05:  # contact bounce, not a release
                        continue
                    pressed_at = None
                    state["reset_pressed"] = False
                    state["last_event"] += f" (held {held:.1f}s)"
                    save_state()
                    log(f"reset released after {held:.1f}s")
                    if armed:
                        led_feedback(False)
                    if held >= RESET_HOLD_S and cfg().get("reset_action", "network") == "network":
                        network_reset()
        if switch_due and time.monotonic() >= switch_due:
            switch_due = None
            apply_switch()
        if pressed_at and not armed and time.monotonic() - pressed_at >= RESET_HOLD_S \
                and cfg().get("reset_action", "network") == "network":
            armed = True
            led_feedback(True)
            log("reset held 5 s: release now to restore network defaults")


if __name__ == "__main__":
    sys.exit(main())
