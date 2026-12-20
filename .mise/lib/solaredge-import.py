#!/usr/bin/env python3
"""Import the SolarEdge history into the energy TimescaleDB.

Five phases, all idempotent (temp table + INSERT ... ON CONFLICT DO NOTHING,
so rows already in the database win and V1 is never overwritten by V2):

  V1 (offline)    --v1-dir <dir>: old Monitoring API V1 responses on disk
                  (<dir>/converter/*.json = monthly energyDetails, 15 min, Wh;
                  <dir>/battery/*.json = weekly storageData, ~5 min). V1 itself
                  is gone (HTTP 410 since 2026-11-03).
  portal file     --portal-file <json>: 15-minute data of the monitoring web portal for
                  the days that V2 can no longer serve at 15 minutes (see below), saved by
                  a one-off browser fetch. Wins over the V2 phases; V2's daily gap skips
                  every day the file covers (no request), so with the file the gap shrinks
                  to the days it lacks.
  V2 daily gap    Monitoring API V2 (OAuth 2.0 authorization code flow with
                  PKCE) at DAY resolution for the days after the last V1 day that
                  are too old for 15-minute data. Goes to solaredge_energy_daily
                  (never into the 15-minute table).
  V2 15 minutes   QUARTER_HOUR for the last year (minus a safety margin) up to now.
  evcc gap fill   --evcc-db <copy of evcc.db> or --evcc-from-cluster, with --from/--to and
                  --no-v2: fills 15-minute slots SolarEdge has no row for (see below).

evcc gap fill: SolarEdge sometimes has no data for an afternoon (null/0 in V2 and the portal).
evcc's SQLite database has the same quantities per 15-minute slot (meters.ts = slot start,
energy kWh; entities by group: pv energy = production, grid energy = purchased, grid
return_energy = feed_in, home energy = consumption; entity ids are looked up by group, the
grid entity is the one that has rows in the range). The database is read first: only
(time, meter) keys that solaredge_energy does not have are emitted (source "evcc"), so evcc
never lands in an interval meter SolarEdge has. self_consumption = max(production - feed_in, 0)
only where both come from evcc for that slot. The database read also happens in --dry-run.

Portal file: {"fetched": iso, "days": {"YYYY-MM-DD": {"energy": {...}|null, "battery": {...}|null}}}.
  energy  = portal /services/dashboard/energy/sites/<id>?chart-time-unit=quarter-hours for one
            day: chart.measurements[] with measurementTime (offset included, interval start),
            production, consumption, export, import, productionDistribution{productionToHome,
            productionToBattery, productionToGrid}, consumptionDistribution{consumptionFromBattery,
            consumptionFromSolar, consumptionFromGrid}; all Wh per 15 minutes, any field may be
            null (skipped). Mapped to solaredge_energy (source "portal"): production, consumption,
            feed_in (export), purchased (import), self_consumption (production - export, the V1
            definition: V1 SelfConsumption includes battery charging, checked on days with
            ~8 kWh charged) plus the extra meters production_to_home, production_to_battery,
            production_to_grid, consumption_from_battery, consumption_from_solar,
            consumption_from_grid (every consumer must filter by meter name; the dashboard does).
            A day counts as covered only with 92, 96 or 100 measurements (23/24/25 h); a partial
            day loads nothing and is left to the V2 daily gap.
  battery = portal /services/dashboard/battery/sites/<id>: measurements[] (5 min,
            stateOfCharge in percent) -> solaredge_storage.soc_pct only. productionToBattery and
            consumptionFromBattery of the energy part become charge_wh / discharge_wh on the same
            row at the quarter-hour timestamps (the table's key is (time, battery), so the 5-min soc
            rows and the 15-min energies share rows where the times coincide). The battery name is
            the V1 serial when --v1-dir has exactly one, else "portal".

V2 limits (live-verified 2026-12-20): QUARTER_HOUR and HOUR data exist only for the
last 365 days (HTTP 400, type ending /problems/resolution-history-limit; older data
only at DAY), QUARTER_HOUR allows at most 1 week per call (400 "maximum window"),
/storage/lifetime-energy only within the last year and needs from/to. The year
window moves every day: use --fetch-only to cache everything now and load later.

V2 endpoints (https://monitoringapi.solaredge.com/v2):
  /sites/{id}                          time zone
  /sites/{id}/energy                   production Wh per interval (QUARTER_HOUR, DAY)
  /sites/{id}/meters/telemetry         meters{<grid serial>: import/export Energy+Power,
                                       CONSUMPTION: consumptionEnergy/Power}; DAY has
                                       only the *Energy fields
  /sites/{id}/storage/telemetry        QUARTER_HOUR: charge/discharge Power+Energy,
                                       remainingEnergy, stateOfEnergy
  /sites/{id}/storage/lifetime-energy  best effort, 1 week window, usually empty
  /sites/{id}/overview                 totals for any range, only for --verify

Mapping to solaredge_energy (Wh per 15 min) / solaredge_energy_daily (Wh per local
day), `source` v1/v2: production from /energy; feed_in = exportEnergy, purchased =
importEnergy, consumption = consumptionEnergy (the Energy fields, never power times
0.25 h); self_consumption = production - feed_in (the V1 definition, identical to the
V1 meter on a checked month; it includes battery charging, unlike /overview's
toSelfConsumption which is PV used directly). The powers go to solaredge_power (15 min
only). solaredge_storage.power_w is positive when charging (V1 `power` as is, V2
chargePower - dischargePower); charge_wh/discharge_wh/remaining_wh are the V2 interval
energies. V2 stateOfEnergy is documented as PERCENTAGE but arrives as a 0..1 fraction:
when every value of a response is <= 1 it is multiplied by 100.

Credentials (sops file devices/solaredge.yaml): SOLAREDGE_CLIENT_ID,
SOLAREDGE_CLIENT_SECRET, SOLAREDGE_SITE_ID and, written by this script after
the browser login, SOLAREDGE_REFRESH_TOKEN. Raw V2 responses are cached in
~/.cache/solaredge-import/v2 (never inside the repository; chunks that include
today are not cached). On HTTP 429 the script loads what it has and says when
to rerun. An error in one endpoint does not discard what the others returned.
"""
import argparse
import base64
import datetime as dt
import hashlib
import http.server
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from zoneinfo import ZoneInfo

API = "https://monitoringapi.solaredge.com/v2"
AUTHORIZE = "https://connect.solaredge.com/authorize"
REDIRECT = "http://localhost:8765/callback"
SCOPE = "SITE_DATA DEVICE_DATA"
ROOT = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True).stdout.strip()
SOPS_FILE = os.path.join(ROOT, "devices/solaredge.yaml")
METER_NAMES = {
    "Production": "production",
    "Consumption": "consumption",
    "SelfConsumption": "self_consumption",
    "FeedIn": "feed_in",
    "Purchased": "purchased",
}
# V2 meters/telemetry series -> meter name used in solaredge_energy/_power. The
# keys of "meters" are the grid meter serials plus the virtual meter CONSUMPTION;
# they are not interpreted, every series of every meter is matched by its kind.
ENERGY_KINDS = {
    "importEnergy": "purchased",
    "exportEnergy": "feed_in",
    "consumptionEnergy": "consumption",
}
POWER_KINDS = {
    "productionPower": "production",
    "consumptionPower": "consumption",
    "importPower": "purchased",
    "exportPower": "feed_in",
}
ENERGY_UNITS = {"WH": 1.0, "KWH": 1e3, "MWH": 1e6}
POWER_UNITS = {"W": 1.0, "KW": 1e3, "MW": 1e6}
FMT = "%Y-%m-%d %H:%M:%S"
CALL_INTERVAL = 6.5  # 10 calls/minute per application
QH = {"resolution": "QUARTER_HOUR"}
DAY = {"resolution": "DAY"}
QH_DAYS = 7  # QUARTER_HOUR: at most 1 week per call
DAY_DAYS = 31  # DAY: tried first, halved on a "maximum window" error
HISTORY_DAYS = 365  # QUARTER_HOUR/HOUR history limit
SAFETY_DAYS = 2  # stay this far inside the limit
BERLIN = ZoneInfo("Europe/Berlin")


class Stop(Exception):
    """Stop an endpoint cleanly; what was fetched is still loaded. fatal: stop every further call (rate limit, auth, network)."""

    def __init__(self, msg, fatal=False):
        super().__init__(msg)
        self.msg = msg
        self.fatal = fatal


class RangeTooLarge(Exception):
    """400 "maximum window": retry with a shorter range."""


class NotAvailable(Exception):
    """400 resolution-history-limit / data older than 1 year: nothing to fetch at this resolution, not a range problem."""


def sops_get(key, required=True):
    out = subprocess.run(["sops", "-d", "--extract", f'["data"]["{key}"]', SOPS_FILE], capture_output=True, text=True)
    v = out.stdout.strip() if out.returncode == 0 else ""
    if required and (not v or v == "changeme"):
        sys.exit(f"{key} missing or a placeholder in devices/solaredge.yaml: sops devices/solaredge.yaml")
    return v or None


def sops_set(key, value):
    """Value goes through stdin as JSON, never argv."""
    r = subprocess.run(
        ["sops", "set", "--value-stdin", SOPS_FILE, f'["data"]["{key}"]'],
        input=json.dumps(value), capture_output=True, text=True,
    )
    if r.returncode != 0:
        print(f"warning: could not store {key} in devices/solaredge.yaml (not fatal, next run logs in again)", file=sys.stderr)


# ---------------------------------------------------------------- time helpers

class Localizer:
    """Local wall-clock time -> UTC, with the ambiguous October hour.

    The V1 API repeats 02:00-02:59 on the day the clocks go back. Within one
    series (in order) the second pass through the hour is fold=1.
    """

    def __init__(self, tz):
        self.tz = tz
        self.prev = None
        self.fold = 0

    def _ambiguous(self, naive):
        a = naive.replace(tzinfo=self.tz, fold=0).utcoffset()
        b = naive.replace(tzinfo=self.tz, fold=1).utcoffset()
        return a != b

    def utc(self, text):
        naive = dt.datetime.strptime(text, FMT)
        amb = self._ambiguous(naive)
        if self.prev is not None and naive < self.prev and amb:
            self.fold = 1
        elif self.fold and not amb:
            self.fold = 0
        self.prev = naive
        return naive.replace(tzinfo=self.tz, fold=self.fold if amb else 0).astimezone(dt.timezone.utc)


def iso(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00")


def parse_ts(text, tz):
    """V2 timestamps carry an offset or Z; a naive one is taken as site-local time."""
    t = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=tz)


# ------------------------------------------------------------------- V1 (disk)

def v1_rows(v1_dir):
    """-> energy, storage rows (first occurrence of a key wins; files overlap)."""
    energy, storage = {}, {}
    files = sorted(f for f in os.listdir(os.path.join(v1_dir, "converter")) if f.endswith(".json"))
    for f in files:
        with open(os.path.join(v1_dir, "converter", f)) as fh:
            data = json.load(fh)
        for m in data["energyDetails"]["meters"]:
            name = METER_NAMES.get(m["type"], m["type"].lower())
            loc = Localizer(BERLIN)
            for v in m.get("values", []):
                t = loc.utc(v["date"])  # advance the fold state even for empty values
                if v.get("value") is None:
                    continue
                energy.setdefault((iso(t), name), (iso(t), name, v["value"], "v1"))
    bdir = os.path.join(v1_dir, "battery")
    for f in sorted(f for f in os.listdir(bdir) if f.endswith(".json")):
        with open(os.path.join(bdir, f)) as fh:
            data = json.load(fh)
        for b in data["storageData"].get("batteries", []):
            serial = str(b.get("serialNumber") or "battery")
            loc = Localizer(BERLIN)
            for t in b.get("telemetries", []):
                if not t.get("timeStamp"):
                    continue
                ts = iso(loc.utc(t["timeStamp"]))
                storage.setdefault((ts, serial), (
                    ts, serial, t.get("power"), t.get("batteryPercentageState"),
                    t.get("lifeTimeEnergyCharged"), t.get("lifeTimeEnergyDischarged"), None, None, None, "v1"))
    return list(energy.values()), list(storage.values())


# ------------------------------------------------------------------ portal file

PORTAL_DIST = {
    "productionDistribution": {"productionToHome": "production_to_home", "productionToBattery": "production_to_battery",
                               "productionToGrid": "production_to_grid"},
    "consumptionDistribution": {"consumptionFromBattery": "consumption_from_battery", "consumptionFromSolar": "consumption_from_solar",
                                "consumptionFromGrid": "consumption_from_grid"},
}
PORTAL_QUARTERS = (92, 96, 100)  # 23/24/25-hour days


def num_or_none(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def portal_rows(data, battery="portal"):
    """Portal file (parsed JSON) -> (energy rows, storage rows, covered local dates, notes).

    energy rows (utc, meter, wh, "portal"), storage rows in solaredge_storage column order. A day is covered when
    its energy part has a complete set of quarter hours; a partial day yields no energy rows (the V2 daily gap
    fills it). Duplicate days or timestamps: the first one wins."""
    energy, storage, covered, notes = {}, {}, set(), []

    def srow(ts):
        return storage.setdefault((ts, battery), [ts, battery, None, None, None, None, None, None, None, "portal"])

    for day, d in sorted((data.get("days") or {}).items()):
        d = d or {}
        day_date = dt.date.fromisoformat(day)
        en = d.get("energy")
        ms = ((en or {}).get("chart") or {}).get("measurements") or []
        if en is not None and ms:
            if len(ms) not in PORTAL_QUARTERS:
                notes.append(f"{day}: {len(ms)} measurements (expected 92, 96 or 100), energy ignored")
            else:
                covered.add(day_date)
                for m in ms:
                    t = dt.datetime.fromisoformat(m["measurementTime"].replace("Z", "+00:00"))
                    if t.tzinfo is None:
                        t = t.replace(tzinfo=BERLIN)
                    ts = iso(t)
                    vals = {"production": num_or_none(m.get("production")), "consumption": num_or_none(m.get("consumption")),
                            "feed_in": num_or_none(m.get("export")), "purchased": num_or_none(m.get("import"))}
                    for grp, names in PORTAL_DIST.items():
                        sub = m.get(grp) or {}
                        for key, name in names.items():
                            vals[name] = num_or_none(sub.get(key))
                    if vals["production"] is not None and vals["feed_in"] is not None:
                        vals["self_consumption"] = max(vals["production"] - vals["feed_in"], 0.0)
                    for name, v in vals.items():
                        if v is not None:
                            energy.setdefault((ts, name), (ts, name, v, "portal"))
                    ch, dis = vals["production_to_battery"], vals["consumption_from_battery"]
                    if ch is not None or dis is not None:
                        row = srow(ts)
                        row[6], row[7] = row[6] if row[6] is not None else ch, row[7] if row[7] is not None else dis
        elif en is None:
            notes.append(f"{day}: no energy data")
        bat = d.get("battery")
        for m in (bat or {}).get("measurements") or []:
            soc = num_or_none(m.get("stateOfCharge"))
            if soc is None:
                continue
            t = dt.datetime.fromisoformat(m["measurementTime"].replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = t.replace(tzinfo=BERLIN)
            row = srow(iso(t))
            if row[3] is None:
                row[3] = soc
    return list(energy.values()), [tuple(r) for r in storage.values()], covered, notes


def day_runs(start, end, skip):
    """Contiguous runs of days start..end that are not in skip."""
    runs, d, cur = [], start, None
    while d <= end:
        if d in skip:
            cur = None
        elif cur is None:
            cur = [d, d]
            runs.append(cur)
        else:
            cur[1] = d
        d += dt.timedelta(days=1)
    return [(a, b) for a, b in runs]


# ------------------------------------------------------------------- V2 client

class OAuth:
    def __init__(self, client_id, client_secret):
        self.cid, self.secret = client_id, client_secret
        self.access = None

    def _token(self, body):
        body = {**body, "client_id": self.cid, "client_secret": self.secret}
        req = urllib.request.Request(
            f"{API}/oauth2/token", data=json.dumps(body).encode(), method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            return {"_error": e.code}

    def _store(self, tok):
        self.access = tok["access_token"]
        new = tok.get("refresh_token")
        if new and new != sops_get("SOLAREDGE_REFRESH_TOKEN", required=False):
            sops_set("SOLAREDGE_REFRESH_TOKEN", new)

    def login(self):
        """Refresh token if there is a working one, else the browser flow."""
        rt = sops_get("SOLAREDGE_REFRESH_TOKEN", required=False)
        if rt:
            tok = self._token({"grant_type": "refresh_token", "refresh_token": rt})
            if "access_token" in tok:
                self._store(tok)
                return
            print(f"refresh token rejected (HTTP {tok.get('_error')}), starting the browser login")
        self.browser_login()

    def browser_login(self):
        verifier = base64.urlsafe_b64encode(secrets.token_bytes(64)).rstrip(b"=").decode()
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(24)
        got = {}

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                u = urllib.parse.urlparse(self.path)
                if u.path != "/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                got.update({k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()})
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"SolarEdge login done, you can close this tab.\n")

            def log_message(self, *a):
                pass

        # The browser may resolve localhost to ::1 first, so listen dual-stack.
        class Dual(http.server.HTTPServer):
            address_family = socket.AF_INET6

            def server_bind(self):
                self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                super().server_bind()

        srv = Dual(("::", 8765), H)
        srv.timeout = 5
        deadline = time.monotonic() + 300
        url = AUTHORIZE + "?" + urllib.parse.urlencode({
            "response_type": "code", "client_id": self.cid, "redirect_uri": REDIRECT, "scope": SCOPE,
            "state": state, "code_challenge": challenge, "code_challenge_method": "S256"})
        print("open this URL to authorize the import (listening on 127.0.0.1:8765 for 5 minutes):\n" + url)
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
        while "code" not in got and "error" not in got and time.monotonic() < deadline:
            srv.handle_request()
        srv.server_close()
        if not got:
            sys.exit("OAuth login failed: no callback within 5 minutes")
        if "error" in got:
            sys.exit(f"OAuth login failed: {got['error']}: {got.get('error_description', '')}")
        # SolarEdge does not echo `state` (the callback carries only code and
        # site_id); PKCE still binds the code to this run, so a missing state is
        # accepted and only a different one is refused.
        if "state" in got and got["state"] != state:
            sys.exit(f"OAuth login failed: state mismatch (callback had {sorted(got)})")
        if "code" not in got:
            sys.exit(f"OAuth login failed: no code (callback had {sorted(got)})")
        tok = self._token({"grant_type": "authorization_code", "code": got["code"],
                           "redirect_uri": REDIRECT, "code_verifier": verifier})
        if "access_token" not in tok:
            sys.exit(f"token exchange failed: HTTP {tok.get('_error')}")
        self._store(tok)


class V2:
    def __init__(self, site, oauth, cache):
        self.site, self.oauth, self.cache = site, oauth, cache
        self.last = 0.0
        self.requests = 0
        self.phase = "-"
        self.by_phase = {}
        self.cached_hits = 0
        self.limits_path = os.path.join(cache, "limits.json")
        try:
            with open(self.limits_path) as f:
                self.limits = json.load(f)
        except (OSError, ValueError):
            self.limits = {}

    def count(self):
        self.requests += 1
        self.by_phase[self.phase] = self.by_phase.get(self.phase, 0) + 1

    def set_limit(self, key, days):
        self.limits[key] = days
        os.makedirs(self.cache, exist_ok=True)
        with open(self.limits_path, "w") as f:
            json.dump(self.limits, f)

    def call(self, path, params):
        for attempt in (0, 1):
            wait = CALL_INTERVAL - (time.monotonic() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.monotonic()
            url = f"{API}/sites/{self.site}{path}"
            if params:
                url += "?" + urllib.parse.urlencode(params)
            req = urllib.request.Request(url, headers={"Accept": "application/json", "Authorization": f"Bearer {self.oauth.access}"})
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    self.count()
                    left = r.headers.get("x-ratelimit-remaining-month")
                    if left is not None and left.isdigit() and int(left) < 20:
                        print(f"warning: {left} requests left this month", file=sys.stderr)
                    return json.load(r)
            except urllib.error.HTTPError as e:
                raw = e.read()[:4000].decode("utf-8", "replace")
                body = raw[:300]
                if e.code == 401 and attempt == 0:
                    self.oauth.login()
                    continue
                if e.code == 429:
                    ra = e.headers.get("Retry-After", "")
                    if ra.isdigit():
                        when = dt.datetime.now().astimezone() + dt.timedelta(seconds=int(ra))
                        raise Stop(f"rate limited (HTTP 429): rerun after {when:%Y-%m-%d %H:%M %Z} (Retry-After {ra}s)", True)
                    raise Stop(f"rate limited (HTTP 429), Retry-After {ra or 'not given'}: rerun later (the monthly allowance may be used up)", True)
                low = raw.lower()
                if e.code in (400, 422):
                    # Not a range problem: the data does not exist at this resolution.
                    if "resolution-history-limit" in low or "exceeds data availability" in low or "older than 1 year" in low:
                        raise NotAvailable(body)
                    if "maximum window" in low:
                        raise RangeTooLarge(body)
                raise Stop(f"{path}: HTTP {e.code} {body!r}", e.code in (401, 403))
            except urllib.error.URLError as e:
                raise Stop(f"{path}: {e.reason}", True)
        raise Stop(f"{path}: HTTP 401 after login", True)

    def get(self, endpoint, path, a, b, tz, extra=None, dry=False):
        """Cached GET of the local days a..b (inclusive). Chunks that include today are not cached.
        Returns the response, or None in a dry run when it is not cached (counted in self.requests)."""
        today = dt.datetime.now(tz).date()
        cacheable = b < today
        res = (extra or {}).get("resolution", "")
        p = os.path.join(self.cache, f"{endpoint}_{a}_{b}_{res}.json")
        if cacheable and os.path.exists(p):
            self.cached_hits += 1
            with open(p) as f:
                return json.load(f)
        if dry:
            self.count()
            return None
        start = dt.datetime.combine(a, dt.time(), tz)
        end = min(dt.datetime.combine(b + dt.timedelta(days=1), dt.time(), tz), dt.datetime.now(tz).replace(microsecond=0))
        params = {"from": start.isoformat(), "to": end.isoformat(), **(extra or {})}
        data = self.call(path, params)
        if cacheable:
            os.makedirs(self.cache, exist_ok=True)
            with open(p, "w") as f:
                json.dump(data, f)
        return data

    def series(self, endpoint, path, start, end, tz, extra, dry, default_days):
        """Chunked over start..end; the chunk length starts at the remembered limit (default_days at most)
        and halves only on a "maximum window" error. A chunk without data at this resolution yields None."""
        res = extra.get("resolution", "")
        limkey = f"{endpoint}_{res}"
        d = start
        while d <= end:
            n = min(self.limits.get(limkey, default_days), default_days)
            while True:
                b = min(d + dt.timedelta(days=n - 1), end)
                try:
                    data = self.get(endpoint, path, d, b, tz, extra, dry)
                    break
                except RangeTooLarge as e:
                    if n == 1:
                        raise Stop(f"{endpoint}: range error even for one day: {e}")
                    n = max(1, n // 2)
                    self.set_limit(limkey, n)
                    print(f"{endpoint}: maximum window exceeded ({e}), now {n} days per call")
                except NotAvailable as e:
                    print(f"{endpoint} {d}..{b} ({res}): not available at this resolution, skipped ({e})")
                    data = None
                    break
            yield d, b, data
            d = b + dt.timedelta(days=1)


# ------------------------------------------------------------------- V2 parsing

def factor(units, unit, what):
    f = units.get(str(unit or "").upper())
    if f is None:
        raise Stop(f"unknown {what} unit {unit!r}")
    return f


def points(obj, units, what, tz, default_unit):
    """{"unit", "values":[{timestamp, value}]} -> [(local datetime, value in base unit)]."""
    if not obj:
        return []
    f = factor(units, obj.get("unit", default_unit), what)
    return [(parse_ts(v["timestamp"], tz), v["value"] * f) for v in obj.get("values", []) if v.get("value") is not None]


def v2_energy_rows(data, tz):
    """/energy -> {utc: Wh} (production)."""
    return {iso(t): wh for t, wh in points(data, ENERGY_UNITS, "energy", tz, "WH")}


def v2_meters(data, tz):
    """/meters/telemetry -> ({(time, meter): Wh}, {(time, meter): W}) by series kind, summed over the meters
    that report the same kind. Times are datetimes (UTC via iso(), local date via .astimezone(tz))."""
    energy, power = {}, {}
    for series in (data.get("meters") or {}).values():
        for kind, obj in (series or {}).items():
            if kind in ENERGY_KINDS:
                out, pts = energy, points(obj, ENERGY_UNITS, "energy", tz, "WH")
                name = ENERGY_KINDS[kind]
            elif kind in POWER_KINDS:
                out, pts = power, points(obj, POWER_UNITS, "power", tz, "W")
                name = POWER_KINDS[kind]
            else:
                continue
            for t, v in pts:
                out[(t, name)] = out.get((t, name), 0.0) + v
    return energy, power


# stateOfEnergy etc. per (time, battery): [power_w, soc, charged_total, discharged_total, charge_wh, discharge_wh, remaining_wh]
def v2_storage(data, tz):
    out = {}
    soc_all = []
    for serial, s in (data.get("storage") or {}).items():
        s = s or {}
        ch = dict(points(s.get("chargePower"), POWER_UNITS, "power", tz, "W"))
        dis = dict(points(s.get("dischargePower"), POWER_UNITS, "power", tz, "W"))
        for t in set(ch) | set(dis):
            out.setdefault((iso(t), str(serial)), [None] * 7)[0] = ch.get(t, 0.0) - dis.get(t, 0.0)
        for key, idx in (("chargeEnergy", 4), ("dischargeEnergy", 5), ("remainingEnergy", 6)):
            for t, v in points(s.get(key), ENERGY_UNITS, "energy", tz, "WH"):
                out.setdefault((iso(t), str(serial)), [None] * 7)[idx] = v
        for t, v in points(s.get("stateOfEnergy"), {"PERCENTAGE": 1.0, "PERCENT": 1.0, "%": 1.0, "": 1.0}, "state of energy", tz, "PERCENTAGE"):
            out.setdefault((iso(t), str(serial)), [None] * 7)[1] = v
            soc_all.append(v)
        # acGridChargingEnergy is ignored (its timestamps are off the quarter hour)
    if soc_all and max(soc_all) <= 1.0:
        # a 0..1 fraction despite the PERCENTAGE unit
        for row in out.values():
            if row[1] is not None:
                row[1] *= 100
    return out


def v2_lifetime(data, tz, out):
    """/storage/lifetime-energy -> fills out[(utc, serial)][2:4]; returns the number of values."""
    n = 0
    for b in data.get("batteries", []):
        serial = str(b.get("serialNumber") or "battery")
        f = factor(ENERGY_UNITS, b.get("unit", "WH"), "energy")
        for key, idx in (("lifetimeEnergyCharged", 2), ("lifetimeEnergyDischarged", 3)):
            series = b.get(key) or []
            if isinstance(series, dict):
                series = series.get("values", [])
            for v in series:
                if v.get("value") is not None:
                    row = out.setdefault((iso(parse_ts(v["timestamp"], tz)), serial), [None] * 7)
                    row[idx] = v["value"] * f
                    n += 1
    return n


class Result:
    def __init__(self):
        self.energy, self.power, self.storage, self.daily = {}, {}, {}, {}
        self.msgs = []  # one line per endpoint that stopped early


def run_v2(c, start, end, tz, dry, skip_days=frozenset()):
    """Daily gap + 15-minute phase. Never raises: a Stop is recorded per endpoint, the other endpoints and the
    rows fetched so far are kept; a fatal Stop (rate limit, auth, network) ends the run."""
    r = Result()
    edge = dt.datetime.now(tz).date() - dt.timedelta(days=HISTORY_DAYS - SAFETY_DAYS)
    daily_end = min(end, edge - dt.timedelta(days=1))
    qh_start = max(start, edge)
    prod15, feed15 = {}, {}
    prod_d, feed_d = {}, {}
    life = {"calls": 0, "values": 0}
    gap_runs = day_runs(start, daily_end, skip_days)  # days a portal file covers need no request

    def daily_energy():
        for ra, rb in gap_runs:
            for a, b, data in c.series("energy", "/energy", ra, rb, tz, DAY, dry, DAY_DAYS):
                for t, wh in points(data, ENERGY_UNITS, "energy", tz, "WH"):
                    r.daily[(t.astimezone(tz).date().isoformat(), "production")] = wh

    def daily_meters():
        for ra, rb in gap_runs:
            for a, b, data in c.series("meters", "/meters/telemetry", ra, rb, tz, DAY, dry, DAY_DAYS):
                if data:
                    e, _ = v2_meters(data, tz)
                    for (t, name), wh in e.items():
                        r.daily[(t.astimezone(tz).date().isoformat(), name)] = wh

    def q_energy():
        for a, b, data in c.series("energy", "/energy", qh_start, end, tz, QH, dry, QH_DAYS):
            if data:
                for t, wh in v2_energy_rows(data, tz).items():
                    r.energy[(t, "production")] = wh

    def q_meters():
        for a, b, data in c.series("meters", "/meters/telemetry", qh_start, end, tz, QH, dry, QH_DAYS):
            if data:
                e, p = v2_meters(data, tz)
                for (t, name), wh in e.items():
                    r.energy[(iso(t), name)] = wh
                for (t, name), w in p.items():
                    r.power[(iso(t), name)] = w

    def q_storage():
        for a, b, data in c.series("storage", "/storage/telemetry", qh_start, end, tz, QH, dry, QH_DAYS):
            if data:
                for k, row in v2_storage(data, tz).items():
                    r.storage[k] = row
            # Best effort: lifetime counters (1 week window, only within the last year). Give up after two
            # empty answers in a row without any value so far; never fail the run on it.
            if life["values"] == 0 and life["calls"] >= 2 and not dry:
                continue
            try:
                life["calls"] += 1
                ld = c.get("lifetime", "/storage/lifetime-energy", a, b, tz, {}, dry)
            except (NotAvailable, RangeTooLarge, Stop) as e:
                if isinstance(e, Stop) and e.fatal:
                    raise
                continue
            if ld:
                lt = {}
                life["values"] += v2_lifetime(ld, tz, lt)
                for k, row in lt.items():
                    cur = r.storage.setdefault(k, [None] * 7)
                    cur[2], cur[3] = row[2], row[3]

    steps = []
    if gap_runs:
        steps += [("daily gap", "energy", daily_energy), ("daily gap", "meters", daily_meters)]
    if qh_start <= end:
        steps += [("15 min", "energy", q_energy), ("15 min", "meters", q_meters), ("15 min", "storage", q_storage)]
    for phase, name, fn in steps:
        c.phase = phase
        try:
            fn()
        except Stop as e:
            r.msgs.append(f"{phase} {name}: {e.msg}")
            if e.fatal:
                break

    # self_consumption = production - feed_in (the V1 meter's definition)
    for (t, name), wh in list(r.energy.items()):
        if name == "feed_in" and (t, "production") in r.energy:
            r.energy[(t, "self_consumption")] = max(r.energy[(t, "production")] - wh, 0.0)
    for (day, name), wh in list(r.daily.items()):
        if name == "feed_in" and (day, "production") in r.daily:
            r.daily[(day, "self_consumption")] = max(r.daily[(day, "production")] - wh, 0.0)
    return r, daily_end, qh_start, gap_runs


# ------------------------------------------------------------------- database

def primary_pod():
    r = subprocess.run(["kubectl", "-n", "energy", "get", "cluster", "energy-db", "-o", "jsonpath={.status.currentPrimary}"],
                       capture_output=True, text=True)
    pod = r.stdout.strip()
    if r.returncode != 0 or not pod:
        sys.exit(f"cannot find the primary of cluster energy-db: {r.stderr.strip()}")
    return pod


def psql(sql, pod=None):
    r = subprocess.run(["kubectl", "-n", "energy", "exec", "-i", pod or primary_pod(), "-c", "postgres", "--", "psql", "-X", "-At", "-F", "|", "-d", "energy"],
                       input=sql, capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"psql failed: {r.stderr.strip()}")
    return [line.split("|") for line in r.stdout.splitlines() if line]


def csv_line(vals):
    out = []
    for v in vals:
        s = "" if v is None else str(v)
        out.append('"' + s.replace('"', '""') + '"' if any(ch in s for ch in ',"\n') else s)
    return ",".join(out)


def load(tables):
    """tables: name -> (columns, conflict key, rows). One psql session, temp table + INSERT ... DO NOTHING."""
    pod = primary_pod()
    sql = ["\\set ON_ERROR_STOP on", "BEGIN;"]
    for name, (cols, key, rows) in tables.items():
        if not rows:
            continue
        names = ", ".join(c for c, _ in cols)
        defs = ", ".join(f"{c} {t}" for c, t in cols)
        sql.append(f"CREATE TEMP TABLE tmp_{name} ({defs}) ON COMMIT DROP;")
        sql.append(f"COPY tmp_{name} ({names}) FROM STDIN WITH (FORMAT csv);")
        sql.extend(csv_line(r) for r in rows)
        sql.append("\\.")
        sql.append(f"INSERT INTO {name} ({names}) SELECT {names} FROM tmp_{name} ON CONFLICT ({key}) DO NOTHING;")
        sql.append(f"SELECT '{name}' AS table, count(*) AS read, (SELECT count(*) FROM {name}) AS total FROM tmp_{name};")
    sql.append("COMMIT;")
    r = subprocess.run(["kubectl", "-n", "energy", "exec", "-i", pod, "-c", "postgres", "--", "psql", "-X", "-d", "energy"],
                       input="\n".join(sql) + "\n", text=True)
    if r.returncode != 0:
        sys.exit("psql failed (nothing was committed)")


def tables(energy, power, storage, daily):
    return {
        "solaredge_energy": ([("time", "timestamptz"), ("meter", "text"), ("wh", "double precision"), ("source", "text")], "time, meter", energy),
        "solaredge_energy_daily": ([("day", "date"), ("meter", "text"), ("wh", "double precision"), ("source", "text")], "day, meter", daily),
        "solaredge_power": ([("time", "timestamptz"), ("meter", "text"), ("w", "double precision"), ("source", "text")], "time, meter", power),
        "solaredge_storage": (
            [("time", "timestamptz"), ("battery", "text"), ("power_w", "double precision"), ("soc_pct", "double precision"),
             ("charged_wh_total", "double precision"), ("discharged_wh_total", "double precision"),
             ("charge_wh", "double precision"), ("discharge_wh", "double precision"), ("remaining_wh", "double precision"),
             ("source", "text")],
            "time, battery", storage),
    }


def summary(label, energy, power, storage, daily=()):
    def span(rows):
        ts = [r[0] for r in rows]
        return f"{min(ts)} .. {max(ts)}" if ts else "-"
    print(f"{label}: energy {len(energy)}, daily {len(daily)}, power {len(power)}, storage {len(storage)} rows")
    for tab, rows in (("solaredge_energy", energy), ("solaredge_energy_daily", daily)):
        by = {}
        for r in rows:
            by[r[1]] = by.get(r[1], 0) + 1
        for m, n in sorted(by.items()):
            print(f"  {tab} {m}: {n}")
    print(f"  energy range:  {span(energy)}")
    if daily:
        print(f"  daily range:   {span(daily)}")
    print(f"  storage range: {span(storage)}")
    if power:
        print(f"  power range:   {span(power)}")


# ------------------------------------------------------------------- verify

def num(o):
    return o.get("value") if isinstance(o, dict) else o


def verify(c, start, end, tz):
    """Compare V2 /overview monthly totals (one call per month) with the view energy_daily (all sources)."""
    rows = psql("SELECT to_char(date_trunc('month', day), 'YYYY-MM-DD'), meter, round(sum(kwh) * 1000) "
                "FROM energy_daily GROUP BY 1, 2;")
    db = {(m, meter): float(v) for m, meter, v in rows}
    pairs = [("production", ("production", "total")), ("feed_in", ("production", "toGrid")),
             ("purchased", ("consumption", "fromGrid")), ("consumption", ("consumption", "total"))]
    d = start.replace(day=1)
    c.phase = "verify"
    print(f"{'month':<10}{'meter':<13}{'overview Wh':>14}{'database Wh':>14}{'diff %':>9}")
    while d <= end:
        nxt = (d + dt.timedelta(days=32)).replace(day=1)
        last = min(nxt - dt.timedelta(days=1), end)
        try:
            ov = c.get("overview", "/overview", d, last, tz)
        except (RangeTooLarge, NotAvailable) as e:
            print(f"{d:%Y-%m}  overview range rejected: {e}")
            ov = None
        except Stop as e:
            sys.exit(e.msg)
        if ov:
            f = factor(ENERGY_UNITS, ov.get("unit", "WH"), "overview")
            for meter, (grp, key) in pairs:
                v = num((ov.get(grp) or {}).get(key))
                if v is None:
                    continue
                v *= f
                mine = db.get((d.isoformat(), meter))
                diff = "" if not mine or not v else f"{100 * (mine - v) / v:+.1f}"
                print(f"{d:%Y-%m}    {meter:<13}{v:>14.0f}{(mine if mine is not None else float('nan')):>14.0f}{diff:>9}")
        d = nxt


# ---------------------------------------------------------------- evcc gap fill

def evcc_copy_from_cluster(dest):
    """Copy evcc's SQLite database and WAL out of the pod (no sqlite3/tar in the image)."""
    for name in ("evcc.db", "evcc.db-wal"):
        with open(os.path.join(dest, name), "wb") as fh:
            r = subprocess.run(["kubectl", "-n", "evcc", "exec", "evcc-0", "-c", "evcc", "--", "cat", f"/root/.evcc/{name}"], stdout=fh, stderr=subprocess.PIPE)
        if r.returncode != 0:
            if name.endswith("-wal"):
                os.remove(os.path.join(dest, name))  # no WAL file: nothing uncommitted
                continue
            sys.exit(f"cannot copy {name} from evcc-0: {r.stderr.decode().strip()}")


def evcc_rows(dbfile, start, end, tz, have):
    """Rows for solaredge_energy from evcc for the local days start..end, only (time, meter) not in `have`.

    have: set of (UTC "YYYY-MM-DD HH:MM:SS+00", meter). Returns (rows, per-day counts by meter)."""
    import sqlite3
    lo = dt.datetime.combine(start, dt.time(), tz)
    hi = dt.datetime.combine(end + dt.timedelta(days=1), dt.time(), tz)
    lo_ts, hi_ts = int(lo.timestamp()), int(hi.timestamp())
    con = sqlite3.connect(dbfile)
    try:
        groups = {}
        for ident, group in con.execute('SELECT id, "group" FROM entities WHERE "group" IN (\'pv\', \'grid\', \'home\')'):
            groups.setdefault(group, []).append(ident)
        series = {}
        for group in ("pv", "grid", "home"):
            best = None
            for ident in groups.get(group, []):
                n = con.execute("SELECT count(*) FROM meters WHERE meter = ? AND ts >= ? AND ts < ?", (ident, lo_ts, hi_ts)).fetchone()[0]
                if n and (best is None or n > best[1]):
                    best = (ident, n)
            series[group] = {}
            if best:
                for ts, energy, ret in con.execute("SELECT ts, energy, return_energy FROM meters WHERE meter = ? AND ts >= ? AND ts < ?", (best[0], lo_ts, hi_ts)):
                    series[group][ts] = (energy, ret)
    finally:
        con.close()

    def wh(v):
        return None if v is None else float(v) * 1000.0

    slots = {}  # ts -> meter -> Wh (evcc values)
    for ts, (e, _) in series["pv"].items():
        if wh(e) is not None:
            slots.setdefault(ts, {})["production"] = wh(e)
    for ts, (e, r) in series["grid"].items():
        if wh(e) is not None:
            slots.setdefault(ts, {})["purchased"] = wh(e)
        if wh(r) is not None:
            slots.setdefault(ts, {})["feed_in"] = wh(r)
    for ts, (e, _) in series["home"].items():
        if wh(e) is not None:
            slots.setdefault(ts, {})["consumption"] = wh(e)
    rows, counts = [], {}
    for ts in sorted(slots):
        m = slots[ts]
        if "production" in m and "feed_in" in m:
            m["self_consumption"] = max(m["production"] - m["feed_in"], 0.0)
        t = dt.datetime.fromtimestamp(ts, dt.timezone.utc)
        for meter, v in sorted(m.items()):
            if (iso(t), meter) in have:
                continue
            rows.append((iso(t), meter, round(v, 3), "evcc"))
            day = t.astimezone(tz).date()
            counts.setdefault(day, {}).setdefault(meter, 0)
            counts[day][meter] += 1
    return rows, counts, {g: len(v) for g, v in series.items()}


def evcc_gap_fill(a, tz):
    import tempfile
    if not a.start or not a.end:
        sys.exit("the evcc gap fill needs an explicit --from and --to")
    if a.fetch_only:
        sys.exit("--fetch-only does not combine with the evcc gap fill")
    if not a.no_v2:
        sys.exit("the evcc gap fill needs --no-v2 (rows already in the database win, so run V2 first, separately)")
    with tempfile.TemporaryDirectory(prefix="evcc-db-") as tmp:
        if a.evcc_db:
            dbfile = os.path.abspath(os.path.expanduser(a.evcc_db))
            if not os.path.isfile(dbfile):
                sys.exit(f"no such file: {dbfile}")
            if os.path.commonpath([dbfile, ROOT]) == ROOT:
                sys.exit("refusing to read the evcc database from inside the repository")
        else:
            evcc_copy_from_cluster(tmp)
            dbfile = os.path.join(tmp, "evcc.db")
        lo = dt.datetime.combine(a.start, dt.time(), tz).astimezone(dt.timezone.utc)
        hi = dt.datetime.combine(a.end + dt.timedelta(days=1), dt.time(), tz).astimezone(dt.timezone.utc)
        have = {(iso(dt.datetime.strptime(t[:19], FMT).replace(tzinfo=dt.timezone.utc)), m) for t, m in
                psql(f"SELECT to_char(time AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'), meter FROM solaredge_energy "
                     f"WHERE time >= '{iso(lo)}' AND time < '{iso(hi)}';")}
        rows, counts, seen = evcc_rows(dbfile, a.start, a.end, tz, have)
    print(f"evcc: {seen['pv']} pv, {seen['grid']} grid, {seen['home']} home slots in {a.start} .. {a.end}; {len(have)} (time, meter) keys already in the database")
    print(f"evcc gap fill: {len(rows)} rows to fill" + (" (dry run, nothing loaded)" if a.dry_run else ""))
    totals = {}
    for day in sorted(counts):
        print(f"  {day}: " + ", ".join(f"{m} {n}" for m, n in sorted(counts[day].items())))
        for m, n in counts[day].items():
            totals[m] = totals.get(m, 0) + n
    print("  total: " + (", ".join(f"{m} {n}" for m, n in sorted(totals.items())) or "-"))
    if rows and not a.dry_run:
        load(tables(rows, [], [], []))


# ------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--v1-dir", help="directory with the old V1 responses (converter/, battery/); offline phase")
    ap.add_argument("--portal-file", help="JSON file from the one-off portal fetch (15-minute data for the days V2 only has daily); loaded after V1, V2's daily gap skips the days it covers")
    ap.add_argument("--evcc-db", help="local copy of evcc.db (and evcc.db-wal next to it): fill 15-minute slots SolarEdge lacks; needs --from, --to, --no-v2")
    ap.add_argument("--evcc-from-cluster", action="store_true", help="like --evcc-db, but copy the database out of pod evcc-0 into a temp dir")
    ap.add_argument("--no-v2", action="store_true", help="skip the V2 phases")
    ap.add_argument("--from", dest="start", type=dt.date.fromisoformat, help="V2 range start (local date)")
    ap.add_argument("--to", dest="end", type=dt.date.fromisoformat, help="V2 range end (local date), default today")
    ap.add_argument("--dry-run", action="store_true", help="no network, no database: row counts and ranges, V2 requests that would be made per phase")
    ap.add_argument("--fetch-only", action="store_true", help="fetch and cache the V2 responses, skip the database (the 15-minute window is only the last year and moves daily)")
    ap.add_argument("--verify", action="store_true", help="compare V2 /overview monthly totals with the database (view energy_daily)")
    ap.add_argument("--cache-dir", default=os.path.expanduser("~/.cache/solaredge-import"))
    a = ap.parse_args()
    cache = os.path.abspath(os.path.expanduser(a.cache_dir))
    if os.path.commonpath([cache, ROOT]) == ROOT:
        sys.exit("refusing to cache API responses inside the repository")
    v2cache = os.path.join(cache, "v2")
    if a.evcc_db and a.evcc_from_cluster:
        sys.exit("--evcc-db and --evcc-from-cluster are alternatives")
    if a.evcc_db or a.evcc_from_cluster:
        if a.v1_dir or a.portal_file or a.verify:
            sys.exit("the evcc gap fill runs on its own (no --v1-dir, --portal-file, --verify)")
        evcc_gap_fill(a, BERLIN)
        return

    energy, power, storage, daily = [], [], [], []
    last_v1 = None
    if a.v1_dir:
        e, s = v1_rows(os.path.expanduser(a.v1_dir))
        summary("V1", e, [], s)
        energy += e
        storage += s
        last_v1 = max(dt.datetime.strptime(r[0][:19], FMT).replace(tzinfo=dt.timezone.utc) for r in e).astimezone(BERLIN).date()

    covered = set()
    if a.portal_file:
        with open(os.path.expanduser(a.portal_file)) as fh:
            pdata = json.load(fh)
        serials = {r[1] for r in storage if r[9] == "v1"}
        pe, ps, covered, notes = portal_rows(pdata, serials.pop() if len(serials) == 1 else "portal")
        summary("portal", pe, [], ps)
        for n in notes:
            print(f"  portal: {n}")
        if covered:
            print(f"  portal days covered: {len(covered)} ({min(covered)} .. {max(covered)})")
        energy += pe
        storage += ps

    tz = BERLIN
    msgs = []
    offline = a.dry_run or a.fetch_only
    if not a.no_v2 or a.verify:
        end = a.end or dt.datetime.now(tz).date()
        start = a.start
        if start is None and last_v1:
            start = last_v1 + dt.timedelta(days=1)
        if start is None and not offline:
            r = psql("SELECT to_char(max(day), 'YYYY-MM-DD') FROM energy_daily;")
            if r and r[0][0]:
                start = dt.date.fromisoformat(r[0][0]) + dt.timedelta(days=1)
        if start is None and covered:
            # the file's days need no request; whatever the file lacks, and the days after it, are fetched
            start = min(covered)
        if start is None:
            sys.exit("no V2 start: pass --from, or --v1-dir (the day after its last data point is used)")
        oauth = site = None
        if not a.dry_run:
            oauth = OAuth(sops_get("SOLAREDGE_CLIENT_ID"), sops_get("SOLAREDGE_CLIENT_SECRET"))
            site = sops_get("SOLAREDGE_SITE_ID")
            oauth.login()
        c = V2(site or "dry", oauth, v2cache)
        if site:
            try:
                tzname = c.call("", {}).get("location", {}).get("timezone")
                tz = ZoneInfo(tzname) if tzname else BERLIN
            except Stop as e:
                sys.exit(e.msg)
        print(f"V2 range {start} .. {end}, time zone {tz.key}, cache {v2cache}")
        if a.verify:
            verify(c, start, end, tz)
            return
        res, daily_end, qh_start, gap_runs = run_v2(c, start, end, tz, a.dry_run, covered)
        gap_days = sum((b - a_).days + 1 for a_, b in gap_runs)
        print(f"V2 daily gap: {start} .. {daily_end}, {gap_days} days to fetch" + (f" ({len(covered)} portal days skipped)" if covered else "") + ("" if gap_runs else " (none)"))
        print(f"V2 15 min:    {qh_start} .. {end}" + ("" if qh_start <= end else " (none)"))
        e = [(t, m, wh, "v2") for (t, m), wh in res.energy.items()]
        p = [(t, m, w, "v2") for (t, m), w in res.power.items()]
        st = [(t, b, r[0], r[1], r[2], r[3], r[4], r[5], r[6], "v2") for (t, b), r in res.storage.items()]
        dl = [(d, m, wh, "v2") for (d, m), wh in res.daily.items()]
        energy += e
        power += p
        storage += st
        daily += dl
        summary("V2" + (" (cached responses only)" if a.dry_run else ""), e, p, st, dl)
        if a.dry_run:
            for ph, n in c.by_phase.items():
                print(f"V2 {ph}: {n} requests would go to the API (about {n * CALL_INTERVAL / 60:.0f} min at 10/min), not cached yet")
            print(f"V2: {c.cached_hits} chunks already cached")
        else:
            print(f"V2: {c.requests} requests made " + ", ".join(f"{ph} {n}" for ph, n in c.by_phase.items()) + f", {c.cached_hits} chunks from the cache")
        msgs = res.msgs

    # Stop messages first, so they are not lost behind the load output.
    for m in msgs:
        print(f"V2 stopped: {m}", file=sys.stderr)
    if a.dry_run:
        print("dry run: nothing loaded")
    elif a.fetch_only:
        print(f"fetch only: responses are cached in {v2cache}; nothing loaded. Rerun without --fetch-only (cached chunks cost no requests) once the database is up.")
    else:
        # first occurrence wins (V1, portal, V2 in this order), the same rule as ON CONFLICT DO NOTHING
        energy = list({(r[0], r[1]): r for r in reversed(energy)}.values())[::-1]
        storage = list({(r[0], r[1]): r for r in reversed(storage)}.values())[::-1]
        load(tables(energy, power, storage, daily))
    if msgs:
        print("V2 did not finish: rerun (cached chunks are free)", file=sys.stderr)
        sys.exit(3)


if __name__ == "__main__":
    main()
