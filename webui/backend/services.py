"""WebUI glue for the router services: WireGuard, SQM, UPnP, DDNS (/api/services)."""

import ddns_mgr
import sqm_mgr
import upnp_mgr
import wg_mgr

MODULES = {"wg": wg_mgr, "sqm": sqm_mgr, "upnp": upnp_mgr, "ddns": ddns_mgr}


def status() -> dict:
    out = {}
    for name, mod in MODULES.items():
        try:
            out[name] = mod.status()
        except Exception as e:  # noqa: BLE001
            out[name] = {"error": f"{type(e).__name__}: {e}"}
    return out


def update(data: dict) -> dict:
    mod = MODULES.get(data.get("service"))
    if not mod:
        return {"ok": False, "error": "unknown service"}
    return mod.update(data)


def firewall_keys() -> dict:
    """The firewall.json keys the services own, derived from their configs (boot / after a reset)."""
    import wifi_mgr
    wg = wg_mgr.load_config()
    s, c = wg["server"], wg["client"]
    wcfg = wifi_mgr.load_config()
    return {
        "vpn_ifaces": [wg_mgr.SERVER_IF] if s["enabled"] else [],
        "extra_wan_ifaces": [wg_mgr.CLIENT_IF] if c["enabled"] else [],
        "service_ports": [f"udp:{s['port']}"] if s["enabled"] else [],
        "upnp": bool(upnp_mgr.load_config()["enabled"]),
        "sqm_active": bool(sqm_mgr.load_config()["enabled"]),
        "bridge_isolate": wifi_mgr.bridge_groups(wcfg),
    }


def sync_firewall(fw: dict) -> dict:
    try:
        fw.update(firewall_keys())
    except Exception as e:  # noqa: BLE001
        print(f"services: firewall key sync failed: {e}", flush=True)
    return fw
