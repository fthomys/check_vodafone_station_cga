#!/usr/bin/env python3
"""Only Tested on Vodafone/Technicolor CGA6444VF in Bridge Mode"""

import sys, json, time, argparse, re, statistics, urllib.parse
from urllib.request import Request, build_opener, HTTPCookieProcessor
from http.cookiejar import CookieJar
import hashlib, binascii

BASE_DEFAULT = "http://192.168.100.1"

NAGIOS_OK = 0
NAGIOS_WARN = 1
NAGIOS_CRIT = 2
NAGIOS_UNKNOWN = 3

UNIT_NUM = re.compile(r"([-+]?\d+(?:\.\d+)?)")

def pbkdf2_hex(password: bytes, salt: bytes, iterations: int = 1000, dklen: int = 16) -> str:
    key = hashlib.pbkdf2_hmac("sha256", password, salt, iterations, dklen)
    return binascii.hexlify(key).decode()

def derive_challenge(salt: str, saltwebui: str, password: str) -> str:
    a_hex = pbkdf2_hex(password.encode(), salt.encode())
    b_hex = pbkdf2_hex(a_hex.encode(), saltwebui.encode())
    return b_hex

def req(opener, method, url, data=None, token=None, timeout=10):
    # build a root Referer like "http://192.168.100.1/"
    parsed = urllib.parse.urlsplit(url)
    root = f"{parsed.scheme}://{parsed.netloc}/"
    headers = {
        "User-Agent": "Mozilla/5.0",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": root,
    }
    if token:
        headers["X-Csrf-Token"] = token
    if isinstance(data, dict):
        data = urllib.parse.urlencode(data).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
    r = Request(url, data=data, headers=headers, method=method)
    return opener.open(r, timeout=timeout)

def read_json(resp):
    raw = resp.read()
    try:
        js = json.loads(raw.decode(errors="replace"))
    except Exception:
        js = {}
    return js, raw

def parse_unit(s: str, *, freq_to_hz=False) -> float:
    """Parse strings like '690 MHz', '8.6 dBmV', '41.5 dB' to float; optionally scale MHz/kHz/GHz to Hz."""
    if isinstance(s, (int, float)):
        return float(s)
    if not isinstance(s, str):
        return 0.0
    t = s.strip().replace(",", ".")
    m = UNIT_NUM.search(t)
    if not m:
        return 0.0
    val = float(m.group(1))
    if freq_to_hz:
        low = t.lower()
        if "ghz" in low:   val *= 1e9
        elif "mhz" in low: val *= 1e6
        elif "khz" in low: val *= 1e3
    return val

def median_safe(arr):
    arr = [x for x in arr if x is not None]
    return statistics.median(arr) if arr else 0.0

def pct(n, d):
    return (100.0 * n / d) if d else 0.0


def api_login(opener, base, user, password):
    js, _ = read_json(req(opener, "POST", f"{base}/api/v1/session/login",
                          {"username": user, "password": "seeksalthash", "logout": "true"}))
    if js.get("error") != "ok":
        raise RuntimeError(f"login(salt) failed: {js}")
    challenge = derive_challenge(js["salt"], js["saltwebui"], password)
    js, _ = read_json(req(opener, "POST", f"{base}/api/v1/session/login",
                          {"username": user, "password": challenge, "logout": "true"}))
    if js.get("error") != "ok":
        raise RuntimeError(f"login(challenge) failed: {js}")
    js, _ = read_json(req(opener, "GET", f"{base}/api/v1/session/menu"))
    if js.get("error") != "ok":
        raise RuntimeError(f"menu init failed: {js}")

def api_logout(opener, base):
    try:
        js, _ = read_json(req(opener, "GET", f"{base}/api/v1/host/hostTbl"))
        token = js.get("token", "")
        if token:
            req(opener, "POST", f"{base}/api/v1/session/logout", token=token).close()
    except Exception:
        pass


def fetch_sta_docsis(opener, base, timeout):
    ts = int(time.time() * 1000)
    qs = urllib.parse.urlencode({"_": ts})           # -> "_=1761083213203"
    url = f"{base}/api/v1/sta_docsis_status?{qs}"    # no spaces
    js, _ = read_json(req(opener, "GET", url, timeout=timeout))
    if js.get("error") != "ok":
        raise RuntimeError(f"sta_docsis_status failed: {js}")
    return js.get("data", {})


def fetch_sta_voice(opener, base, timeout):
    """Fetch voice status info."""
    ts = int(time.time() * 1000)
    qs = urllib.parse.urlencode({"_": ts})
    url = f"{base}/api/v1/sta_voice_status?{qs}"
    js, _ = read_json(req(opener, "GET", url, timeout=timeout))
    if js.get("error") != "ok":
        raise RuntimeError(f"sta_voice_status failed: {js}")
    return js.get("data", {})


def normalize_sta_data(root: dict):
    status = str(root.get("operational", root.get("status", "")))  # e.g., 'Docsis_Online'

    # Downstream SC-QAM
    ds_sc = []
    for m in root.get("downstream", []) or []:
        ds_sc.append({
            "ch": int(parse_unit(m.get("channelid", 0))),
            "freq_hz": parse_unit(m.get("CentralFrequency", 0), freq_to_hz=True),
            "pwr_dbmv": parse_unit(m.get("power", 0)),
            "snr_db": parse_unit(m.get("SNR", 0)),
            "mod": str(m.get("FFT", "")),
            "locked": str(m.get("locked", "")),
            "type": str(m.get("ChannelType", "")),
        })
    ds_sc.sort(key=lambda x: x["ch"])

    # Downstream OFDM
    ds_ofdm = []
    for m in root.get("ofdm_downstream", []) or []:
        ds_ofdm.append({
            "ch": int(parse_unit(m.get("channelid_ofdm", 0))),
            "start_hz": parse_unit(m.get("start_frequency", 0), freq_to_hz=True),
            "end_hz": parse_unit(m.get("end_frequency", 0), freq_to_hz=True),
            "center_hz": parse_unit(m.get("CentralFrequency_ofdm", 0), freq_to_hz=True),
            "bw_hz": parse_unit(m.get("bandwidth", 0), freq_to_hz=True),
            "pwr_dbmv": parse_unit(m.get("power_ofdm", 0)),
            "snr_db": parse_unit(m.get("SNR_ofdm", 0)),
            "mod": str(m.get("FFT_ofdm", "")),
            "locked": str(m.get("locked_ofdm", "")),
            "type": str(m.get("ChannelType", "")),
        })
    ds_ofdm.sort(key=lambda x: x["ch"])

    # Upstream SC-QAM
    us_sc = []
    for m in root.get("upstream", []) or []:
        us_sc.append({
            "ch": int(parse_unit(m.get("channelidup", 0))),
            "freq_hz": parse_unit(m.get("CentralFrequency", 0), freq_to_hz=True),
            "pwr_dbmv": parse_unit(m.get("power", 0)),
            "mod": str(m.get("FFT", "")),
            "type": str(m.get("ChannelType", "")),
            "ranging": str(m.get("RangingStatus", "")),
        })
    us_sc.sort(key=lambda x: x["ch"])

    # Upstream OFDMA
    us_ofdma = []
    for m in root.get("ofdma_upstream", []) or []:
        us_ofdma.append({
            "ch": int(parse_unit(m.get("channelidup", 0))),
            "start_hz": parse_unit(m.get("start_frequency", 0), freq_to_hz=True),
            "end_hz": parse_unit(m.get("end_frequency", 0), freq_to_hz=True),
            "center_hz": parse_unit(m.get("CentralFrequency", 0), freq_to_hz=True),
            "bw_hz": parse_unit(m.get("bandwidth", 0), freq_to_hz=True),
            "pwr_dbmv": parse_unit(m.get("power", 0)),
            "mod": str(m.get("FFT", "")),
            "type": str(m.get("ChannelType", "")),
            "ranging": str(m.get("RangingStatus", "")),
        })
    us_ofdma.sort(key=lambda x: x["ch"])

    return {
        "status": status,
        "ds_sc": ds_sc,
        "ds_ofdm": ds_ofdm,
        "us_sc": us_sc,
        "us_ofdma": us_ofdma,
    }


def evaluate(data, th):
    """
    Decide state by thresholds.
    Returns (state_code, list_of_issues_strings)
    """
    issues_crit = []
    issues_warn = []

    status = data["status"]
    if th.require_online and status.lower() not in ("docsis_online", "docsis_online".lower(), "docsis_online".replace("_", " ")):
        # tolerate variants: 'Docsis_Online'
        if "online" not in status.lower():
            issues_crit.append(f"status={status}")

    # DS SC-QAM thresholds (applied only if provided)
    ds_snr = [x["snr_db"] for x in data["ds_sc"] if x["snr_db"]]
    ds_pwr = [x["pwr_dbmv"] for x in data["ds_sc"] if x["pwr_dbmv"] or x["pwr_dbmv"] == 0.0]

    if ds_snr:
        mn = min(ds_snr)
        if th.ds_snr_min_crit is not None and mn < th.ds_snr_min_crit:
            issues_crit.append(f"ds_snr_min<{th.ds_snr_min_crit}")
        elif th.ds_snr_min_warn is not None and mn < th.ds_snr_min_warn:
            issues_warn.append(f"ds_snr_min<{th.ds_snr_min_warn}")

    if ds_pwr:
        mn = min(ds_pwr); mx = max(ds_pwr)
        crit_hit = False
        if th.ds_pwr_min_crit is not None and mn < th.ds_pwr_min_crit:
            crit_hit = True
        if th.ds_pwr_max_crit is not None and mx > th.ds_pwr_max_crit:
            crit_hit = True
        if crit_hit:
            issues_crit.append("ds_power_out_of_range(crit)")
        else:
            warn_hit = False
            if th.ds_pwr_min_warn is not None and mn < th.ds_pwr_min_warn:
                warn_hit = True
            if th.ds_pwr_max_warn is not None and mx > th.ds_pwr_max_warn:
                warn_hit = True
            if warn_hit:
                issues_warn.append("ds_power_out_of_range(warn)")

    # DS OFDM thresholds (if present)
    if data["ds_ofdm"]:
        ofdm_snr_vals = [x["snr_db"] for x in data["ds_ofdm"] if x["snr_db"]]
        ofdm_pwr_vals = [x["pwr_dbmv"] for x in data["ds_ofdm"] if x["pwr_dbmv"] or x["pwr_dbmv"] == 0.0]
        if ofdm_snr_vals:
            mn = min(ofdm_snr_vals)
            if th.ofdm_snr_min_crit is not None and mn < th.ofdm_snr_min_crit:
                issues_crit.append(f"ofdm_snr_min<{th.ofdm_snr_min_crit}")
            elif th.ofdm_snr_min_warn is not None and mn < th.ofdm_snr_min_warn:
                issues_warn.append(f"ofdm_snr_min<{th.ofdm_snr_min_warn}")
        if ofdm_pwr_vals:
            mn = min(ofdm_pwr_vals); mx = max(ofdm_pwr_vals)
            crit_hit = False
            if th.ds_pwr_min_crit is not None and mn < th.ds_pwr_min_crit:
                crit_hit = True
            if th.ds_pwr_max_crit is not None and mx > th.ds_pwr_max_crit:
                crit_hit = True
            if crit_hit:
                issues_crit.append("ofdm_power_out_of_range")
            else:
                warn_hit = False
                if th.ds_pwr_min_warn is not None and mn < th.ds_pwr_min_warn:
                    warn_hit = True
                if th.ds_pwr_max_warn is not None and mx > th.ds_pwr_max_warn:
                    warn_hit = True
                if warn_hit:
                    issues_warn.append("ofdm_power_out_of_range(warn)")

    # US SC-QAM power (too high is bad)
    us_pwr = [x["pwr_dbmv"] for x in data["us_sc"] if x["pwr_dbmv"] or x["pwr_dbmv"] == 0.0]
    if us_pwr:
        mx = max(us_pwr)
        if th.us_pwr_max_crit is not None and mx > th.us_pwr_max_crit:
            issues_crit.append(f"us_power_max>{th.us_pwr_max_crit}")
        elif th.us_pwr_max_warn is not None and mx > th.us_pwr_max_warn:
            issues_warn.append(f"us_power_max>{th.us_pwr_max_warn}")

    # US OFDMA power
    if data["us_ofdma"]:
        ofdma_pwr = [x["pwr_dbmv"] for x in data["us_ofdma"] if x["pwr_dbmv"] or x["pwr_dbmv"] == 0.0]
        if ofdma_pwr:
            mx = max(ofdma_pwr)
            if th.us_pwr_max_crit is not None and mx > th.us_pwr_max_crit:
                issues_crit.append("ofdma_power_max>crit")
            elif th.us_pwr_max_warn is not None and mx > th.us_pwr_max_warn:
                issues_warn.append("ofdma_power_max>warn")

    if issues_crit:
        return NAGIOS_CRIT, issues_crit
    if issues_warn:
        return NAGIOS_WARN, issues_warn
    return NAGIOS_OK, []

class Thresholds:
    def __init__(self, args):
        self.ds_snr_min_warn = args.ds_snr_min_warn
        self.ds_snr_min_crit = args.ds_snr_min_crit
        self.ds_pwr_min_warn = args.ds_power_min_warn
        self.ds_pwr_max_warn = args.ds_power_max_warn
        self.ds_pwr_min_crit = args.ds_power_min_crit
        self.ds_pwr_max_crit = args.ds_power_max_crit
        self.us_pwr_max_warn = args.us_power_max_warn
        self.us_pwr_max_crit = args.us_power_max_crit
        self.ofdm_snr_min_warn = args.ofdm_snr_min_warn
        self.ofdm_snr_min_crit = args.ofdm_snr_min_crit
        self.require_online = args.require_online

# -------------------- Perfdata --------------------

def add_perf(perf, label, value, warn=None, crit=None, uom="", minv=None, maxv=None):
    """Append a perfdata token, sanitizing unit per Nagios guidelines.
    Allowed UOM: s, ms, us, %, B, KB, MB, GB, TB, c. Anything else is dropped.
    """
    allowed_uom = {"s", "ms", "us", "%", "B", "KB", "MB", "GB", "TB", "c"}
    uom2 = uom if (isinstance(uom, str) and uom in allowed_uom) else ""
    label_esc = label.replace(" ", "_")
    s = f"'{label_esc}'={value:.3f}{uom2}"
    if warn is not None or crit is not None or minv is not None or maxv is not None:
        w = "" if warn is None else str(warn)
        c = "" if crit is None else str(crit)
        mn = "" if minv is None else str(minv)
        mx = "" if maxv is None else str(maxv)
        s += f";{w};{c};{mn};{mx}"
    perf.append(s)

def build_perfdata(data, th, mode):
    perf = []
    # Summary metrics
    ds_snr_vals = [x["snr_db"] for x in data["ds_sc"] if x["snr_db"]]
    ds_pwr_vals = [x["pwr_dbmv"] for x in data["ds_sc"] if isinstance(x["pwr_dbmv"], (int, float))]
    us_pwr_vals = [x["pwr_dbmv"] for x in data["us_sc"] if isinstance(x["pwr_dbmv"], (int, float))]

    add_perf(perf, "ds_sc_locked", float(sum(1 for x in data["ds_sc"] if x.get("locked", "").lower() == "locked")))
    add_perf(perf, "us_sc_count", float(len(data["us_sc"])))
    add_perf(perf, "ds_ofdm_count", float(len(data["ds_ofdm"])))
    add_perf(perf, "us_ofdma_count", float(len(data["us_ofdma"])))

    if ds_snr_vals:
        add_perf(perf, "ds_snr_min_db", min(ds_snr_vals), th.ds_snr_min_warn, th.ds_snr_min_crit)
        add_perf(perf, "ds_snr_med_db", median_safe(ds_snr_vals))
    if ds_pwr_vals:
        add_perf(perf, "ds_power_min_dbmv", min(ds_pwr_vals), th.ds_pwr_min_warn, th.ds_pwr_min_crit)
        add_perf(perf, "ds_power_med_dbmv", median_safe(ds_pwr_vals))
        add_perf(perf, "ds_power_max_dbmv", max(ds_pwr_vals), th.ds_pwr_max_warn, th.ds_pwr_max_crit)
    if us_pwr_vals:
        add_perf(perf, "us_power_med_dbmv", median_safe(us_pwr_vals))
        add_perf(perf, "us_power_max_dbmv", max(us_pwr_vals), th.us_pwr_max_warn, th.us_pwr_max_crit)

    # OFDM summary if present
    if data["ds_ofdm"]:
        ofdm_snr_vals = [x["snr_db"] for x in data["ds_ofdm"] if x["snr_db"]]
        ofdm_pwr_vals = [x["pwr_dbmv"] for x in data["ds_ofdm"] if isinstance(x["pwr_dbmv"], (int, float))]
        if ofdm_snr_vals:
            add_perf(perf, "ofdm_snr_min_db", min(ofdm_snr_vals), th.ofdm_snr_min_warn, th.ofdm_snr_min_crit)
            add_perf(perf, "ofdm_snr_med_db", median_safe(ofdm_snr_vals))
        if ofdm_pwr_vals:
            add_perf(perf, "ofdm_power_med_dbmv", median_safe(ofdm_pwr_vals))

    # OFDMA summary if present
    if data["us_ofdma"]:
        ofdma_pwr_vals = [x["pwr_dbmv"] for x in data["us_ofdma"] if isinstance(x["pwr_dbmv"], (int, float))]
        if ofdma_pwr_vals:
            add_perf(perf, "ofdma_power_med_dbmv", median_safe(ofdma_pwr_vals))
            add_perf(perf, "ofdma_power_max_dbmv", max(ofdma_pwr_vals), th.us_pwr_max_warn, th.us_pwr_max_crit)

    # Full per-channel in 'all' mode
    if mode == "all":
        for x in data["ds_sc"]:
            ch = x["ch"]
            if isinstance(x["pwr_dbmv"], (int, float)):
                add_perf(perf, f"ds{ch}_pwr_dbmv", x["pwr_dbmv"], th.ds_pwr_max_warn, th.ds_pwr_max_crit)
            if x["snr_db"]:
                add_perf(perf, f"ds{ch}_snr_db", x["snr_db"], th.ds_snr_min_warn, th.ds_snr_min_crit)
        for x in data["ds_ofdm"]:
            ch = x["ch"]
            if x["snr_db"]:
                add_perf(perf, f"ofdm{ch}_snr_db", x["snr_db"], th.ofdm_snr_min_warn, th.ofdm_snr_min_crit)
            if isinstance(x["pwr_dbmv"], (int, float)):
                add_perf(perf, f"ofdm{ch}_pwr_dbmv", x["pwr_dbmv"], th.ds_pwr_max_warn, th.ds_pwr_max_crit)
        for x in data["us_sc"]:
            ch = x["ch"]
            if isinstance(x["pwr_dbmv"], (int, float)):
                add_perf(perf, f"us{ch}_pwr_dbmv", x["pwr_dbmv"], th.us_pwr_max_warn, th.us_pwr_max_crit)
        for x in data["us_ofdma"]:
            ch = x["ch"]
            if isinstance(x["pwr_dbmv"], (int, float)):
                add_perf(perf, f"ofdma{ch}_pwr_dbmv", x["pwr_dbmv"], th.us_pwr_max_warn, th.us_pwr_max_crit)

    return " ".join(perf)


def _mhz(hz):
    try:
        return float(hz or 0.0) / 1e6
    except Exception:
        return 0.0


def _dbuv(dbmv):
    try:
        if dbmv is None:
            return 0.0
        return float(dbmv) + 60.0
    except Exception:
        return 0.0


def build_table_view(data) -> str:
    lines = []
    # Downstream OFDM
    if data.get("ds_ofdm"):
        lines.append("Downstream OFDM:")
        lines.append("Ch  Center [MHz]  BW [MHz]  Power [dBmV]  Power [dBµV]  SNR [dB]   Modulation             Locked")
        for r in data["ds_ofdm"]:
            p_dbmv = r['pwr_dbmv'] if r['pwr_dbmv'] is not None else 0.0
            p_dbuv = _dbuv(p_dbmv)
            lines.append(f"{r['ch']:2d}  {_mhz(r['center_hz']):10.3f}  {_mhz(r['bw_hz']):8.3f}  "
                         f"{p_dbmv:11.2f}  {p_dbuv:12.2f}  "
                         f"{(r['snr_db'] if r['snr_db'] is not None else 0.0):7.2f}   "
                         f"{str(r.get('mod','')):<20} {str(r.get('locked',''))}")
        lines.append("")
    # Downstream SC-QAM
    if data.get("ds_sc"):
        lines.append("Downstream SC-QAM:")
        lines.append("Ch  Freq [MHz]   Power [dBmV]  Power [dBµV]  SNR [dB]  Modulation  Locked")
        for r in data["ds_sc"]:
            p_dbmv = r['pwr_dbmv'] if r['pwr_dbmv'] is not None else 0.0
            p_dbuv = _dbuv(p_dbmv)
            lines.append(f"{r['ch']:2d}  {_mhz(r['freq_hz']):9.3f}   {p_dbmv:11.2f}  {p_dbuv:12.2f}  "
                         f"{(r['snr_db'] if r['snr_db'] is not None else 0.0):7.2f}  {str(r.get('mod','')):<10} {str(r.get('locked',''))}")
        lines.append("")
    # Upstream OFDMA
    if data.get("us_ofdma"):
        lines.append("Upstream OFDMA:")
        lines.append("Ch  Center [MHz]  BW [MHz]  Power [dBmV]  Power [dBµV]  Modulation  Ranging")
        for r in data["us_ofdma"]:
            p_dbmv = r['pwr_dbmv'] if r['pwr_dbmv'] is not None else 0.0
            p_dbuv = _dbuv(p_dbmv)
            lines.append(f"{r['ch']:2d}  {_mhz(r['center_hz']):10.3f}  {_mhz(r['bw_hz']):8.3f}  "
                         f"{p_dbmv:11.2f}  {p_dbuv:12.2f}  {str(r.get('mod','')):<10} {str(r.get('ranging',''))}")
        lines.append("")
    # Upstream SC-QAM
    if data.get("us_sc"):
        lines.append("Upstream SC-QAM:")
        lines.append("Ch  Freq [MHz]   Power [dBmV]  Power [dBµV]  Modulation  Ranging")
        for r in data["us_sc"]:
            p_dbmv = r['pwr_dbmv'] if r['pwr_dbmv'] is not None else 0.0
            p_dbuv = _dbuv(p_dbmv)
            lines.append(f"{r['ch']:2d}  {_mhz(r['freq_hz']):9.3f}   {p_dbmv:11.2f}  {p_dbuv:12.2f}  "
                         f"{str(r.get('mod','')):<10} {str(r.get('ranging',''))}")
    return "\n".join(lines)


def _flatten_dict(d, parent_key="", sep="."):
    items = {}
    if isinstance(d, dict):
        for k, v in d.items():
            new_key = f"{parent_key}{sep}{k}" if parent_key else str(k)
            if isinstance(v, dict):
                items.update(_flatten_dict(v, new_key, sep=sep))
            elif isinstance(v, list):
                # index lists to make keys deterministic
                for i, vv in enumerate(v):
                    items.update(_flatten_dict(vv if isinstance(vv, dict) else {"_": vv}, f"{new_key}[{i}]", sep=sep))
            else:
                items[new_key] = v
    return items


def _parse_uptime_to_seconds(value) -> float:
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    days = 0
    m = re.search(r"(\d+)\s*day", s, re.IGNORECASE)
    if m:
        days = int(m.group(1))
    # Find H:M:S
    hm = re.search(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", s)
    if hm:
        h = int(hm.group(1)); m_ = int(hm.group(2)); sec = int(hm.group(3) or 0)
        return float(days*86400 + h*3600 + m_*60 + sec)
    # Fallback: integer in string
    m2 = UNIT_NUM.search(s)
    if m2:
        try:
            return float(m2.group(1))
        except Exception:
            return 0.0
    return 0.0


def fetch_basic_info(opener, base, timeout):
    """Try several endpoints to get firmware/version and uptime."""
    ts = int(time.time() * 1000)
    endpoints = [
        "/api/v1/sta_system_status",
        "/api/v1/status/overview",
        "/api/v1/device/info",
        "/api/v1/device/information",
        "/api/v1/system/status",
        "/api/v1/host/hostTbl",
        "/api/v1/sta_status",
    ]
    info = {"firmware": None, "version": None, "uptime_seconds": None}
    for path in endpoints:
        try:
            url = f"{base}{path}?_={ts}"
            js, _ = read_json(req(opener, "GET", url, timeout=timeout))
            data = js.get("data") if isinstance(js, dict) else None
            node = data if isinstance(data, dict) else (js if isinstance(js, dict) else {})
            flat = _flatten_dict(node)
            # Heuristics for firmware/version
            fw_key = next((k for k in flat.keys() if any(t in k.lower() for t in ("firmware", "software_version", "sw_version", "softwareversion"))), None)
            ver_key = next((k for k in flat.keys() if k.lower().endswith(".version") or k.lower().endswith("version") or ":version" in k.lower()), None)
            up_key = next((k for k in flat.keys() if "uptime" in k.lower() or k.lower().endswith("up_time") or k.lower().endswith("systemuptime")), None)
            if fw_key and not info["firmware"]:
                info["firmware"] = str(flat[fw_key]).strip()
                if not info["version"] and any(x in info["firmware"].lower() for x in ("v", ".")):
                    info["version"] = info["firmware"]
            if ver_key and not info["version"]:
                info["version"] = str(flat[ver_key]).strip()
            if up_key and info["uptime_seconds"] is None:
                info["uptime_seconds"] = _parse_uptime_to_seconds(flat[up_key])
            if info["firmware"] or info["version"]:
                if info["uptime_seconds"] is not None:
                    break
        except Exception:
            continue
    return info


def build_argparser():
    ap = argparse.ArgumentParser(
        description="Nagios/Icinga plugin: CGA6444VF",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    ap.add_argument("-H", "--host", default=BASE_DEFAULT, help="Base URL (HTTP). e.g. http://192.168.100.1")
    ap.add_argument("-u", "--user", default="admin", help="Username")
    ap.add_argument("-p", "--password", required=True, help="Password")
    ap.add_argument("-t", "--timeout", type=int, default=10, help="HTTP timeout seconds")
    ap.add_argument("--perf-mode", choices=["summary", "all"], default="summary", help="Perfdata verbosity (docsis mode)")
    ap.add_argument("--require-online", action="store_true", help="CRITICAL if status is not Docsis_Online (docsis mode)")

    ap.add_argument("--mode", choices=["docsis", "version", "uptime", "basic", "voice"], default="docsis", help="What to check/output")
    ap.add_argument("--docsis", action="store_true", help="Shortcut for --mode docsis")
    ap.add_argument("--version", dest="mode_version", action="store_true", help="Shortcut for --mode version")
    ap.add_argument("--uptime", dest="mode_uptime", action="store_true", help="Shortcut for --mode uptime")
    ap.add_argument("--basic", dest="mode_basic", action="store_true", help="Shortcut for --mode basic (firmware+uptime)")
    ap.add_argument("--voice", dest="mode_voice", action="store_true", help="Shortcut for --mode voice (voice line status)")
    ap.add_argument("--table-view", action="store_true", help="In docsis mode, append human-readable channel tables after the standard one-line output")

    ap.add_argument("--ds-snr-min-warn", type=float, default=None, help="DS SNR warn if below (dB)")
    ap.add_argument("--ds-snr-min-crit", type=float, default=None, help="DS SNR crit if below (dB)")
    ap.add_argument("--ds-power-min-warn", type=float, default=None, help="DS power warn if below (dBmV)")
    ap.add_argument("--ds-power-max-warn", type=float, default=None, help="DS power warn if above (dBmV)")
    ap.add_argument("--ds-power-min-crit", type=float, default=None, help="DS power crit if below (dBmV)")
    ap.add_argument("--ds-power-max-crit", type=float, default=None, help="DS power crit if above (dBmV)")
    ap.add_argument("--us-power-max-warn", type=float, default=None, help="US power warn if above (dBmV)")
    ap.add_argument("--us-power-max-crit", type=float, default=None, help="US power crit if above (dBmV)")
    ap.add_argument("--ofdm-snr-min-warn", type=float, default=None, help="OFDM DS SNR warn if below (dB)")
    ap.add_argument("--ofdm-snr-min-crit", type=float, default=None, help="OFDM DS SNR crit if below (dB)")

    return ap

def main():
    try:
        args = build_argparser().parse_args()
        base = args.host.rstrip("/")
        opener = build_opener(HTTPCookieProcessor(CookieJar()))

        mode = args.mode
        if getattr(args, "mode_basic", False):
            mode = "basic"
        if getattr(args, "mode_uptime", False):
            mode = "uptime"
        if getattr(args, "mode_version", False):
            mode = "version"
        if getattr(args, "mode_voice", False):
            mode = "voice"
        if getattr(args, "docsis", False):
            mode = "docsis"

        api_login(opener, base, args.user, args.password)

        try:
            if mode == "docsis":
                raw = fetch_sta_docsis(opener, base, args.timeout)
                data = normalize_sta_data(raw)

                th = Thresholds(args)
                state, issues = evaluate(data, th)

                ds_sc = data["ds_sc"]; us_sc = data["us_sc"]
                ds_ofdm = data["ds_ofdm"]; us_ofdma = data["us_ofdma"]

                ds_snr_vals = [x["snr_db"] for x in ds_sc if x["snr_db"]]
                ds_pwr_vals = [x["pwr_dbmv"] for x in ds_sc if isinstance(x["pwr_dbmv"], (int,float))]
                us_pwr_vals = [x["pwr_dbmv"] for x in us_sc if isinstance(x["pwr_dbmv"], (int,float))]
                ofdm_snr_vals = [x["snr_db"] for x in ds_ofdm if x["snr_db"]]

                summary = [
                    f"status={data['status']}",
                    f"DS_SC={len(ds_sc)}ch (locked={sum(1 for x in ds_sc if x.get('locked','').lower()=='locked')})",
                    f"US_SC={len(us_sc)}ch",
                ]
                if ds_snr_vals:
                    summary.append(f"DS_SNR_min={min(ds_snr_vals):.1f}dB")
                if ds_pwr_vals:
                    summary.append(f"DS_PWR_med={median_safe(ds_pwr_vals):.1f}dBmV")
                if us_pwr_vals:
                    summary.append(f"US_PWR_max={max(us_pwr_vals):.1f}dBmV")
                if ds_ofdm:
                    summary.append(f"OFDM={len(ds_ofdm)}")
                    if ofdm_snr_vals:
                        summary.append(f"OFDM_SNR_min={min(ofdm_snr_vals):.1f}dB")
                if us_ofdma:
                    summary.append(f"OFDMA={len(us_ofdma)}")

                perfdata = build_perfdata(data, th, args.perf_mode)

                state_txt = {0:"OK",1:"WARNING",2:"CRITICAL",3:"UNKNOWN"}.get(state, "UNKNOWN")
                msg = f"{state_txt} - " + "; ".join(summary)
                if issues:
                    msg += " | Issues: " + ", ".join(issues)
                msg += " | " + perfdata

                print(msg)
                if getattr(args, "table_view", False):
                    tbl = build_table_view(data)
                    if tbl:
                        print("\n" + tbl)
                sys.exit(state)

            elif mode == "voice":
                # Voice status mode
                d = fetch_sta_voice(opener, base, args.timeout)
                docsis = str(d.get("DocsisStatus", ""))
                ls1 = str(d.get("LineStatus1", ""))
                ls2 = str(d.get("LineStatus2", ""))
                st1 = str(d.get("status1", ""))
                st2 = str(d.get("status2", ""))
                cn1 = str(d.get("callnumber1", "") or "")
                cn2 = str(d.get("callnumber2", "") or "")
                pin = str(d.get("PinStatus", ""))
                umts = str(d.get("UMTSstatus", ""))

                def _count_nums(s: str) -> int:
                    s = s.strip()
                    if not s:
                        return 0
                    return len([x for x in s.split(",") if x.strip()])

                present = 0
                registered = 0
                if ls1 and ls1.lower() != "not present":
                    present += 1
                    if "registered" in ls1.lower():
                        registered += 1
                if ls2 and ls2.lower() != "not present":
                    present += 1
                    if "registered" in ls2.lower():
                        registered += 1

                perf = []
                add_perf(perf, "lines_present", float(present))
                add_perf(perf, "lines_registered", float(registered))
                add_perf(perf, "docsis_online", 1.0 if "online" in docsis.lower() else 0.0)

                parts = []
                parts.append(f"DocsisStatus={docsis}")
                parts.append(f"Line1={ls1} ({st1})")
                parts.append(f"Line2={ls2} ({st2})")
                if pin:
                    parts.append(f"Pin={pin}")
                if umts:
                    parts.append(f"UMTS={umts}")
                n1 = _count_nums(cn1)
                n2 = _count_nums(cn2)
                parts.append(f"numbers1={n1}")
                parts.append(f"numbers2={n2}")

                msg = "OK - " + "; ".join(parts)
                if perf:
                    msg += " | " + " ".join(perf)
                print(msg)
                sys.exit(NAGIOS_OK)

            else:
                # Basic info modes
                info = fetch_basic_info(opener, base, args.timeout)
                fw = info.get("firmware") or info.get("version")
                up = info.get("uptime_seconds")

                def fmt_uptime(sec):
                    s = int(sec or 0)
                    d, r = divmod(s, 86400)
                    h, r = divmod(r, 3600)
                    m, ss = divmod(r, 60)
                    if d:
                        return f"{d}d {h:02d}:{m:02d}:{ss:02d}"
                    else:
                        return f"{h:02d}:{m:02d}:{ss:02d}"

                perf = []
                state = NAGIOS_OK
                parts = []

                if mode == "version":
                    if fw:
                        parts.append(f"firmware={fw}")
                    else:
                        print("UNKNOWN - firmware/version not found | 'uptime_seconds'=0s")
                        sys.exit(NAGIOS_UNKNOWN)
                elif mode == "uptime":
                    if up is not None and up > 0:
                        parts.append(f"uptime={fmt_uptime(up)}")
                        add_perf(perf, "uptime_seconds", float(up), None, None, "s", 0)
                    else:
                        print("UNKNOWN - uptime not found | 'uptime_seconds'=0s")
                        sys.exit(NAGIOS_UNKNOWN)
                elif mode == "basic":
                    if fw:
                        parts.append(f"firmware={fw}")
                    if up is not None and up >= 0:
                        parts.append(f"uptime={fmt_uptime(up)}")
                        add_perf(perf, "uptime_seconds", float(up), None, None, "s", 0)
                    if not parts:
                        print("UNKNOWN - basic info not found | 'uptime_seconds'=0s")
                        sys.exit(NAGIOS_UNKNOWN)
                else:
                    print(f"UNKNOWN - unsupported mode: {mode}")
                    sys.exit(NAGIOS_UNKNOWN)

                msg = "OK - " + "; ".join(parts)
                if perf:
                    msg += " | " + " ".join(perf)
                print(msg)
                sys.exit(state)

        finally:
            api_logout(opener, base)

    except Exception as e:
        print(f"UNKNOWN - {e}")
        sys.exit(NAGIOS_UNKNOWN)

if __name__ == "__main__":
    main()

