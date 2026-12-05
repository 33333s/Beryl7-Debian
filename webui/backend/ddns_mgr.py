"""Dynamic DNS for the GL-MT3600BE (pure Python, no ddclient).

Providers: Cloudflare (API token), Aliyun DNS (AccessKey), DNSPod (legacy token "ID,Token"),
DuckDNS, dynv6, dyndns2 (No-IP, Dynu, ... ) and a custom URL. Each entry can update A and/or
AAAA. The address comes from the web (what the internet sees: correct behind another
router) or from the WAN interface. mt3600be-ddns.timer runs `ddns_mgr.py run` every 5 min;
a record is only sent when the address changed or the last success is older than 24 h.
CLI: ddns_mgr.py run [--force] | status
"""

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import net_mgr

CONFIG_DIR = Path("/etc/mt3600be-webui")
DDNS_CONFIG_FILE = CONFIG_DIR / "ddns.json"
STATE_FILE = Path("/var/lib/mt3600be-webui/ddns-state.json")
TIMER = "mt3600be-ddns.timer"
UA = "mt3600be-ddns/1.0"
REFRESH_S = 86400

IP_SOURCES = {
    4: ["https://ipv4.ddnspod.com", "https://v4.ident.me", "https://ipv4.icanhazip.com", "http://ip.3322.net"],
    6: ["https://ipv6.ddnspod.com", "https://v6.ident.me", "https://ipv6.icanhazip.com"],
}

# provider -> (label, fields, secret fields)
PROVIDERS = {
    "cloudflare": ("Cloudflare", ["zone", "record", "token"], ["token"]),
    "aliyun": ("阿里云 DNS", ["domain", "rr", "key_id", "key_secret"], ["key_secret"]),
    "dnspod": ("DNSPod（腾讯云）", ["domain", "rr", "token"], ["token"]),
    "duckdns": ("DuckDNS", ["domain", "token"], ["token"]),
    "dynv6": ("dynv6", ["zone", "token"], ["token"]),
    "dyndns2": ("dyndns2（No-IP / Dynu 等）", ["server", "hostname", "username", "password"], ["password"]),
    "custom": ("自定义 URL", ["url", "username", "password"], ["password"]),
}
SECRET_FIELDS = {f for p in PROVIDERS.values() for f in p[2]}
FIELD_RE = re.compile(r"^[^\x00-\x1f\x7f]{0,300}$")
HOST_RE = re.compile(r"^(?=.{1,253}$)([A-Za-z0-9_*]([A-Za-z0-9_-]{0,62})?)(\.[A-Za-z0-9_]([A-Za-z0-9_-]{0,62})?)*\.?$")


# ----------------------------------------------------------------------------- config / state
def load_config() -> dict:
    try:
        raw = json.loads(DDNS_CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        raw = {}
    entries = raw.get("entries") if isinstance(raw.get("entries"), list) else []
    return {"entries": entries}


def save_config(cfg: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = DDNS_CONFIG_FILE.with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, DDNS_CONFIG_FILE)


def _load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _save_state(st: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def host_of(e: dict) -> str:
    p = e.get("provider")
    if p == "cloudflare":
        rec, zone = e.get("record", ""), e.get("zone", "")
        return rec if rec.endswith(zone) else (f"{rec}.{zone}" if rec and rec != "@" else zone)
    if p in ("aliyun", "dnspod"):
        rr = e.get("rr") or "@"
        return e.get("domain", "") if rr == "@" else f"{rr}.{e.get('domain', '')}"
    if p == "duckdns":
        d = e.get("domain", "")
        return d if d.endswith(".duckdns.org") else f"{d}.duckdns.org"
    if p == "dynv6":
        return e.get("zone", "")
    if p == "dyndns2":
        return e.get("hostname", "")
    return e.get("host", "")


def validate_entry(e: dict) -> str:
    p = e.get("provider")
    if p not in PROVIDERS:
        return "DDNS 服务商无效"
    label, fields, _ = PROVIDERS[p]
    for f in fields:
        v = e.get(f, "")
        if not isinstance(v, str) or not FIELD_RE.match(v):
            return f"{label}：{f} 含非法字符"
    required = [f for f in fields if f not in ("username", "password")]
    if p == "aliyun":
        required = ["domain", "key_id", "key_secret"]
    for f in required:
        if not e.get(f):
            return f"{label}：请填写 {f}"
    for f in ("zone", "domain", "hostname", "server"):
        if e.get(f) and f in fields and not HOST_RE.match(e[f]):
            return f"{label}：{f} 不是有效的域名"
    if p == "custom" and not re.match(r"^https?://", e.get("url", "")):
        return "自定义 URL 需以 http:// 或 https:// 开头"
    if not (e.get("ipv4") or e.get("ipv6")):
        return "至少选择 IPv4 或 IPv6 中的一种"
    if e.get("ip_source") not in ("web", "iface"):
        return "IP 来源无效"
    return ""


# ----------------------------------------------------------------------------- IP detection
def _http(url, method="GET", data=None, headers=None, timeout=12, auth=None):
    hdr = {"User-Agent": UA}
    hdr.update(headers or {})
    if auth:
        hdr["Authorization"] = "Basic " + base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
    body = data.encode() if isinstance(data, str) else data
    req = urllib.request.Request(url, data=body, method=method, headers=hdr)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


_ip_cache = {}


def public_ip(ver: int, max_age=0) -> str:
    """What the internet sees (the IP_SOURCES host names are single-family)."""
    hit = _ip_cache.get(ver)
    if max_age and hit and time.time() - hit[1] < max_age:
        return hit[0]
    for url in IP_SOURCES[ver]:
        try:
            code, body = _http(url, timeout=6)
        except Exception:  # noqa: BLE001
            continue
        m = re.search(r"[0-9a-fA-F:.]{7,45}", body or "")
        if code == 200 and m:
            try:
                ip = ipaddress.ip_address(m.group(0))
            except ValueError:
                continue
            if ip.version == ver and ip.is_global:
                _ip_cache[ver] = (str(ip), time.time())
                return str(ip)
    return ""


def iface_ip(ver: int) -> str:
    r = net_mgr.roles()
    for dev in (r["wan_l3"], net_mgr.STA_IF):
        if not dev:
            continue
        for a in net_mgr._addrs(dev, ver):
            ip = ipaddress.ip_interface(a).ip
            if ip.is_global:
                return str(ip)
    return ""


# ----------------------------------------------------------------------------- providers
class DDNSError(Exception):
    pass


def _json(code, body):
    try:
        return json.loads(body)
    except ValueError:
        raise DDNSError(f"HTTP {code}: {body[:120]}") from None


def _cloudflare(e, rtype, ip):
    api = "https://api.cloudflare.com/client/v4"
    h = {"Authorization": f"Bearer {e['token']}", "Content-Type": "application/json"}
    name = host_of(e)
    code, body = _http(f"{api}/zones?name={urllib.parse.quote(e['zone'])}", headers=h)
    j = _json(code, body)
    if not j.get("success") or not j.get("result"):
        raise DDNSError(f"Cloudflare: 找不到 zone {e['zone']}（{_cf_err(j)}）")
    zid = j["result"][0]["id"]
    q = urllib.parse.urlencode({"type": rtype, "name": name})
    j = _json(*_http(f"{api}/zones/{zid}/dns_records?{q}", headers=h))
    if not j.get("success"):
        raise DDNSError(f"Cloudflare: {_cf_err(j)}")
    recs = j.get("result") or []
    payload = {"type": rtype, "name": name, "content": ip, "ttl": 1,
               "proxied": recs[0].get("proxied", False) if recs else False}
    if recs and recs[0].get("content") == ip:
        return "记录已是最新"
    if recs:
        j = _json(*_http(f"{api}/zones/{zid}/dns_records/{recs[0]['id']}", "PUT", json.dumps(payload), h))
    else:
        j = _json(*_http(f"{api}/zones/{zid}/dns_records", "POST", json.dumps(payload), h))
    if not j.get("success"):
        raise DDNSError(f"Cloudflare: {_cf_err(j)}")
    return "已更新"


def _cf_err(j):
    errs = j.get("errors") or []
    return "; ".join(str(x.get("message", x)) for x in errs) or "未知错误"


def _aliyun_call(e, params):
    p = {"Format": "JSON", "Version": "2015-01-09", "AccessKeyId": e["key_id"], "SignatureMethod": "HMAC-SHA1",
         "Timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "SignatureVersion": "1.0",
         "SignatureNonce": secrets.token_hex(12)}
    p.update(params)
    p["Signature"] = aliyun_signature(p, e["key_secret"])
    code, body = _http("https://alidns.aliyuncs.com/?" + urllib.parse.urlencode(p, quote_via=_pct))
    j = _json(code, body)
    if code != 200:
        raise DDNSError(f"阿里云: {j.get('Code', code)} {j.get('Message', '')}")
    return j


def _pct(s, safe="", encoding=None, errors=None):
    return urllib.parse.quote(str(s), safe="~")


def aliyun_signature(params: dict, secret: str) -> str:
    """RPC signature v1: HMAC-SHA1 over GET&%2F&<percent-encoded canonical query>."""
    canon = "&".join(f"{_pct(k)}={_pct(v)}" for k, v in sorted(params.items()) if k != "Signature")
    sts = "GET&%2F&" + _pct(canon)
    return base64.b64encode(hmac.new((secret + "&").encode(), sts.encode(), hashlib.sha1).digest()).decode()


def _aliyun(e, rtype, ip):
    rr = e.get("rr") or "@"
    j = _aliyun_call(e, {"Action": "DescribeSubDomainRecords", "SubDomain": host_of(e), "Type": rtype})
    recs = (j.get("DomainRecords") or {}).get("Record") or []
    if recs and recs[0].get("Value") == ip:
        return "记录已是最新"
    if recs:
        _aliyun_call(e, {"Action": "UpdateDomainRecord", "RecordId": recs[0]["RecordId"], "RR": rr, "Type": rtype, "Value": ip})
    else:
        _aliyun_call(e, {"Action": "AddDomainRecord", "DomainName": e["domain"], "RR": rr, "Type": rtype, "Value": ip})
    return "已更新"


def _dnspod_call(e, action, params):
    p = {"login_token": e["token"], "format": "json", "lang": "cn", "error_on_empty": "no"}
    p.update(params)
    code, body = _http(f"https://dnsapi.cn/{action}", "POST", urllib.parse.urlencode(p),
                       {"Content-Type": "application/x-www-form-urlencoded"})
    j = _json(code, body)
    st = j.get("status", {})
    if str(st.get("code")) != "1":
        raise DDNSError(f"DNSPod: {st.get('code')} {st.get('message', '')}")
    return j


def _dnspod(e, rtype, ip):
    rr = e.get("rr") or "@"
    j = _dnspod_call(e, "Record.List", {"domain": e["domain"], "sub_domain": rr, "record_type": rtype})
    recs = j.get("records") or []
    if recs and recs[0].get("value") == ip:
        return "记录已是最新"
    if recs:
        _dnspod_call(e, "Record.Modify", {"domain": e["domain"], "record_id": recs[0]["id"], "sub_domain": rr,
                                         "record_type": rtype, "record_line_id": recs[0].get("line_id", "0"), "value": ip})
    else:
        _dnspod_call(e, "Record.Create", {"domain": e["domain"], "sub_domain": rr, "record_type": rtype,
                                         "record_line": "默认", "value": ip})
    return "已更新"


def _duckdns(e, rtype, ip):
    dom = e["domain"].replace(".duckdns.org", "")
    q = {"domains": dom, "token": e["token"], "verbose": "true"}
    q["ip" if rtype == "A" else "ipv6"] = ip
    code, body = _http("https://www.duckdns.org/update?" + urllib.parse.urlencode(q))
    if not body.startswith("OK"):
        raise DDNSError(f"DuckDNS: {body.strip()[:80] or code}")
    return "已更新" if "UPDATED" in body else "记录已是最新"


def _dynv6(e, rtype, ip):
    q = {"zone": e["zone"], "token": e["token"], ("ipv4" if rtype == "A" else "ipv6"): ip}
    code, body = _http("https://dynv6.com/api/update?" + urllib.parse.urlencode(q))
    if code != 200:
        raise DDNSError(f"dynv6: HTTP {code} {body.strip()[:80]}")
    return "记录已是最新" if "unchanged" in body else "已更新"


def _dyndns2(e, rtype, ip):
    server = e["server"]
    q = urllib.parse.urlencode({"hostname": e["hostname"], "myip": ip})
    code, body = _http(f"https://{server}/nic/update?{q}", auth=(e.get("username", ""), e.get("password", "")))
    b = body.strip()
    if b.startswith("good"):
        return "已更新"
    if b.startswith("nochg"):
        return "记录已是最新"
    raise DDNSError(f"dyndns2: {b[:80] or code}")


def _custom(e, rtype, ip):
    url = e["url"].replace("[IP]", ip).replace("{ip}", ip).replace("[HOST]", host_of(e))
    auth = (e["username"], e.get("password", "")) if e.get("username") else None
    code, body = _http(url, auth=auth)
    if not 200 <= code < 300:
        raise DDNSError(f"HTTP {code}: {body.strip()[:80]}")
    return f"HTTP {code}: {body.strip()[:60]}"


HANDLERS = {"cloudflare": _cloudflare, "aliyun": _aliyun, "dnspod": _dnspod, "duckdns": _duckdns,
            "dynv6": _dynv6, "dyndns2": _dyndns2, "custom": _custom}


# ----------------------------------------------------------------------------- run
def run(force=False, only=None) -> dict:
    cfg = load_config()
    state = _load_state()
    cache = {}
    results = {}
    now = int(time.time())
    for e in cfg["entries"]:
        if not e.get("enabled") or (only and e.get("id") != only) or validate_entry(e):
            continue
        st = state.setdefault(e["id"], {})
        for ver, rtype, on in ((4, "A", e.get("ipv4")), (6, "AAAA", e.get("ipv6"))):
            if not on:
                continue
            key = (e.get("ip_source", "web"), ver)
            if key not in cache:
                cache[key] = public_ip(ver) if key[0] == "web" else iface_ip(ver)
            ip = cache[key]
            rs = st.setdefault(rtype, {})
            if not ip:
                rs.update(ok=False, msg=f"获取不到公网 IPv{ver} 地址", time=now)
                continue
            fresh = rs.get("ok") and rs.get("ip") == ip and now - rs.get("success", 0) < REFRESH_S
            if fresh and not force:
                continue
            try:
                msg = HANDLERS[e["provider"]](e, rtype, ip)
                rs.update(ok=True, ip=ip, msg=msg, time=now, success=now)
            except DDNSError as ex:
                rs.update(ok=False, msg=str(ex)[:200], time=now)
            except Exception as ex:  # noqa: BLE001
                rs.update(ok=False, msg=f"{type(ex).__name__}: {str(ex)[:160]}", time=now)
            results[f"{e['id']}/{rtype}"] = dict(rs)
    ids = {e.get("id") for e in cfg["entries"]}
    state = {k: v for k, v in state.items() if k in ids}
    _save_state(state)
    return {"ok": True, "results": results}


def status() -> dict:
    cfg = load_config()
    state = _load_state()
    entries = []
    for e in cfg["entries"]:
        safe = {k: ("" if k in SECRET_FIELDS else v) for k, v in e.items()}
        for f in SECRET_FIELDS:
            if e.get(f):
                safe[f + "_set"] = True
        safe["host_display"] = host_of(e)
        safe["state"] = state.get(e.get("id"), {})
        entries.append(safe)
    _, t, _ = net_mgr._run(["systemctl", "is-active", TIMER])
    return {"entries": entries, "timer": t.strip(),
            "providers": {k: {"label": v[0], "fields": v[1], "secrets": v[2]} for k, v in PROVIDERS.items()}}


def update(data: dict) -> dict:
    action = data.get("action", "")
    cfg = load_config()
    if action == "save":
        eid = data.get("id") or secrets.token_hex(4)
        old = next((x for x in cfg["entries"] if x.get("id") == eid), {})
        p = data.get("provider")
        if p not in PROVIDERS:
            return {"ok": False, "error": "DDNS 服务商无效"}
        e = {"id": eid, "provider": p, "enabled": bool(data.get("enabled", True)),
             "ipv4": bool(data.get("ipv4", True)), "ipv6": bool(data.get("ipv6", False)),
             "ip_source": data.get("ip_source", "web"), "host": str(data.get("host", "")).strip()}
        for f in PROVIDERS[p][1]:
            v = str(data.get(f, "") or "").strip()
            if f in PROVIDERS[p][2] and not v and old.get("provider") == p:
                v = old.get(f, "")      # empty = keep the stored secret
            e[f] = v
        err = validate_entry(e)
        if err:
            return {"ok": False, "error": err}
        if p != "custom":
            e["host"] = host_of(e)
        cfg["entries"] = [x for x in cfg["entries"] if x.get("id") != eid] + [e]
        save_config(cfg)
        _sync_timer(cfg)
        res = run(force=True, only=eid) if e["enabled"] else {}
        return {"ok": True, "id": eid, "run": res, "status": status()}
    if action == "delete":
        cfg["entries"] = [x for x in cfg["entries"] if x.get("id") != data.get("id")]
        save_config(cfg)
        _sync_timer(cfg)
        return {"ok": True, "status": status()}
    if action == "run":
        res = run(force=True, only=data.get("id"))
        return {"ok": True, "run": res, "status": status()}
    return {"ok": False, "error": f"unknown action {action}"}


def _sync_timer(cfg):
    if any(e.get("enabled") for e in cfg["entries"]):
        net_mgr._run(["systemctl", "enable", "--now", TIMER])
    else:
        net_mgr._run(["systemctl", "disable", "--now", TIMER])


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "run":
        print(json.dumps(run(force="--force" in sys.argv), ensure_ascii=False))
    else:
        print(json.dumps(status(), ensure_ascii=False, indent=2))
