"""Shared helpers for reading the SEC's free APIs (no key): paced requests, the NYSE/Nasdaq listing,
and building one company's data file. Used by fetch_all.py (full rebuild) and update_data.py (nightly)."""
import gzip, json, os, sys, threading, time, urllib.error, urllib.request
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build_company_data import build, Skip

UA = "BuyBelow research valueinvestshow@gmail.com"   # the SEC asks every client to name itself with a contact
# New holding companies that carry on an older registrant's history (and took over its ticker):
# the new company's page shows the old one's filings until its own arrive.
MERGE = {2115436: [34088], 2161815: [1001085], 2155396: [1406234]}   # ..., Brookfield Corp (BN), Brookfield Infrastructure (BIP)
EXCHANGES = ("Nasdaq", "NYSE")
_lock, _last = threading.Lock(), [0.0]


def fetch(url, as_json=True):
    """GET with a shared pace of 8 requests a second (the SEC allows 10). None on 404 or repeated failure."""
    for attempt in range(5):
        with _lock:
            wait = _last[0] + 0.125 - time.time()
            if wait > 0: time.sleep(wait)
            _last[0] = time.time()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req, timeout=60) as r:
                body = r.read()
                if r.headers.get("Content-Encoding") == "gzip": body = gzip.decompress(body)
                return json.loads(body) if as_json else body.decode("latin-1")
        except urllib.error.HTTPError as e:
            if e.code == 404: return None
            time.sleep(2 ** attempt)
        except Exception:
            time.sleep(2 ** attempt)
    return None


def tidy(name):
    small = {"Inc", "Corp", "Co", "Ltd", "Plc", "Lp", "Llc", "Sa", "Nv", "De", "Of", "And", "The"}
    out = " ".join(w if (w.isupper() and len(w) <= 4 and w.title() not in small) else w.title() for w in name.replace("/DE/", "").replace("/DE", "").split())
    return out.replace(" Inc", " Inc.").replace("Inc..", "Inc.").replace(" Corp", " Corp.").replace("Corp..", "Corp.").replace("Corp.oration", "Corporation")


def listing():
    """{cik: {"name", "tickers", "exch"}} for every NYSE and Nasdaq company, largest first (the SEC's order)."""
    data = fetch("https://www.sec.gov/files/company_tickers_exchange.json")
    if not data: raise RuntimeError("could not read the SEC ticker list")
    by_cik = {}
    for cik, name, ticker, exch in data["data"]:
        if exch in EXCHANGES: by_cik.setdefault(cik, {"name": name, "tickers": [], "exch": exch})["tickers"].append(ticker)
    return by_cik


def primary_ticker(info, current=None):
    """Keep the ticker we already use while the company still trades under it; otherwise its first ticker
    that is not a preferred share, unit or warrant line (those carry a dash, e.g. GPMT-PA)."""
    tickers = info["tickers"]
    if current in tickers: return current
    return next((t for t in tickers if "-" not in t), tickers[0])


def other_tickers(info, primary): return [t for t in info["tickers"] if t != primary][:3]


def build_company(cik, info, ticker=None):
    """The company's data object, or raises Skip with the reason there is nothing to chart."""
    raw = fetch(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json")
    if raw is None: raise Skip("no structured data filed")
    for old in MERGE.get(cik, []):
        prior = fetch(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{old:010d}.json") or {}
        for tx, tags in (prior.get("facts") or {}).items():
            for tag, node in tags.items():
                mine = raw["facts"].setdefault(tx, {}).setdefault(tag, {"units": {}})
                for unit, arr in node["units"].items():
                    have = {(f.get("start"), f["end"]) for f in mine["units"].get(unit, [])}
                    mine["units"].setdefault(unit, []).extend(f for f in arr if (f.get("start"), f["end"]) not in have)
    obj = build(raw, ticker or primary_ticker(info), tidy(info["name"]), max_quarters=48)
    obj["exchange"] = info["exch"]; obj["cik"] = cik
    return obj
