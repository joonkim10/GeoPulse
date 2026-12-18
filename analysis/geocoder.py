"""Cache candidate sets, never an event-specific interpretation of a name."""

import csv
import json
import re
import sqlite3
import time
import unicodedata
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Protocol

import geonamescache
import requests
from countryinfo import all_countries

CACHE = Path(__file__).resolve().parents[1] / "data/cache/geocoding.sqlite3"
ALIASES = {
    "us": "united states",
    "usa": "united states",
    "uk": "united kingdom",
    "britain": "united kingdom",
    "turkiye": "turkey",
    "washington dc": "washington",
    "washington state": "washington",
    "georgia state": "georgia",
    "new york city": "new york",
}


def norm(s):
    s = "".join(
        c
        for c in unicodedata.normalize("NFKD", s.casefold())
        if not unicodedata.combining(c)
    )
    return re.sub(
        r"^the ", "", re.sub(r"\s+", " ", s.replace(".", "").replace(",", " ")).strip()
    )


def key(s):
    return ALIASES.get(norm(s), norm(s))


def valid(p):
    return (
        p.get("precision") in {"country", "region", "city", "district", "exact"}
        and p.get("country_code") in countries()
        and bool(p.get("name"))
        and all(
            type(p.get(k)) in (float, int) and -limit <= p[k] <= limit
            for k, limit in [("latitude", 90), ("longitude", 180)]
        )
    )


@lru_cache
def countries():
    return geonamescache.GeonamesCache().get_countries()


def place(name, cc, admin, lat, lon, precision, source):
    return {
        "name": name,
        "country": countries()[cc]["name"],
        "country_code": cc,
        "admin_region": admin,
        "latitude": float(lat),
        "longitude": float(lon),
        "precision": precision,
        "geocoding_source": source,
    }


@lru_cache
def index():
    data = defaultdict(list)
    for c in all_countries():
        cc = (c.iso() or {}).get("alpha2")
        coords = c.latlng()
        if cc in countries() and coords and len(coords) == 2:
            name = countries()[cc]["name"]
            data[key(name)].append(
                place(name, cc, None, *coords, "country", "countryinfo")
            )
    gc = geonamescache.GeonamesCache()
    states = {k: v["name"] for k, v in gc.get_us_states().items()}
    with Path(__file__).with_name("us_state_centers.csv").open() as f:
        for name, lat, lon in list(csv.reader(f))[1:]:
            if name in states.values() and name != "District of Columbia":
                data[key(name)].append(
                    place(name, "US", name, lat, lon, "region", "us_census_2020")
                )
    for c in gc.get_cities().values():
        cc, admin, name = c["countrycode"], c["admin1code"], c["name"]
        if cc not in countries():
            continue
        if cc == "US":
            admin = states.get(admin, admin)
        if cc == "CA" and admin == "08":
            admin = "Ontario"
        if cc == "GB" and admin == "ENG":
            admin = "England"
        label = (
            "Washington, D.C."
            if (cc, name, admin) == ("US", "Washington", "District of Columbia")
            else name
        )
        data[key(name)].append(
            place(
                label,
                cc,
                admin,
                c["latitude"],
                c["longitude"],
                "city",
                "geonames_local",
            )
        )
    return data


class Provider(Protocol):
    source: str

    def search(self, name: str, cc: str, timeout: float) -> list[dict]: ...


class GeoNames:
    source = "geonames"

    def __init__(self, user):
        self.user = user

    def search(self, name, cc, timeout):
        params = {"name_equals": name, "username": self.user, "maxRows": 20}
        if cc:
            params["country"] = cc
        r = requests.get(
            "https://secure.geonames.org/searchJSON",
            params=params,
            timeout=timeout,
            allow_redirects=False,
        )
        r.raise_for_status()
        payload = r.json()
        if "status" in payload:
            raise ValueError("GeoNames error")
        rows = payload["geonames"]
        if payload.get("totalResultsCount", 0) > len(rows):
            return []
        result = []
        for row in rows:
            code = row.get("countryCode")
            precision = {"ADM1": "region", "ADM2": "district", "PCLI": "country"}.get(
                row.get("fcode"), {"P": "city", "S": "exact"}.get(row.get("fcl"))
            )
            if precision and code in countries():
                result.append(
                    place(
                        row["name"],
                        code,
                        row.get("adminName1"),
                        row["lat"],
                        row["lng"],
                        precision,
                        self.source,
                    )
                )
        return result


class Geocoder:
    def __init__(self, path=CACHE, provider: Provider | None = None, limit=10):
        Path(path).parent.mkdir(exist_ok=True, parents=True)
        self.db = sqlite3.connect(path)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS candidates(key TEXT PRIMARY KEY, payload TEXT)"
        )
        self.provider = provider
        self.limit = limit
        self.stats = Counter()
        self.failed = {}
        self.next_call = 0

    def reserve_credit(self):
        """Enforce rolling GeoNames limits across jobs sharing this database."""
        now = time.time()
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS geonames_requests (at REAL)")
            self.db.execute(
                "DELETE FROM geonames_requests WHERE at <= ?", (now - 86400,)
            )
            day, hour = self.db.execute(
                "SELECT count(*),count(*) FILTER (WHERE at>?) FROM geonames_requests",
                (now - 3600,),
            ).fetchone()
            if day >= 10000 or hour >= 1000:
                return False
            self.db.execute("INSERT INTO geonames_requests VALUES (?)", (now,))
        return True

    def lookup(self, name, cc=""):
        name = key(name)
        cc = cc.upper()
        cache_key = json.dumps([1, name, cc, getattr(self.provider, "source", None)])
        log = {"cache_hit": False, "attempts": [], "country_hint": cc}
        row = self.db.execute(
            "SELECT payload FROM candidates WHERE key=?", (cache_key,)
        ).fetchone()
        if row:
            log["cache_hit"] = True
            self.stats["geocoding_cache_hits"] += 1
            return [p for p in json.loads(row[0]) if valid(p)], log
        if cache_key in self.failed:
            log["skipped"] = self.failed[cache_key]
            return [], log
        options = [
            p
            for p in index().get(name, [])
            if valid(p) and (not cc or p["country_code"] == cc)
        ]
        if not options and self.provider:
            for attempt in range(2):
                if self.stats["geocoding_api_calls"] >= self.limit:
                    log["skipped"] = "budget"
                    return [], log
                if self.provider.source == "geonames" and not self.reserve_credit():
                    log["skipped"] = "provider quota"
                    return [], log
                time.sleep(max(0, self.next_call - time.monotonic()))
                self.next_call = time.monotonic() + 1
                self.stats["geocoding_api_calls"] += 1
                try:
                    options = [
                        p
                        for p in self.provider.search(name, cc, 5)
                        if valid(p) and (not cc or p["country_code"] == cc)
                    ]
                    log["attempts"].append("success")
                    break
                except Exception as exc:
                    log["attempts"].append(type(exc).__name__)
                    status = getattr(getattr(exc, "response", None), "status_code", 0)
                    if status == 429 or isinstance(exc, ValueError):
                        self.limit = 0
                    if attempt or 400 <= status < 500 or isinstance(exc, ValueError):
                        self.failed[cache_key] = "previous_failure"
                        return [], log
        if options:
            with self.db:
                self.db.execute(
                    "INSERT OR REPLACE INTO candidates VALUES (?,?)",
                    (cache_key, json.dumps(options)),
                )
        else:
            self.failed[cache_key] = "no_match"
        return options, log
