#!/usr/bin/env python3
"""Build data for every NYSE / Nasdaq company from the SEC's free API (no key).

  python3 tools/fetch_all.py "<app name> <contact email>" out_dir [limit]

Reads the SEC ticker list, fetches each company's facts (under the SEC's 10 requests/second limit),
and writes out_dir/index.json plus out_dir/s/NNN.json shards of 25 companies each.
"""
import json, os, sys, time
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sec_common
from sec_common import Skip, build_company, listing, other_tickers, primary_ticker, tidy

sec_common.UA, OUT = sys.argv[1], sys.argv[2]
LIMIT = int(sys.argv[3]) if len(sys.argv) > 3 else None
SHARD = 25

by_cik = listing()
ciks = list(by_cik)[:LIMIT]
print(len(ciks), "companies to fetch", flush=True)

skipped, done = {}, [0]
def work(cik):
    res = None
    try: res = build_company(cik, by_cik[cik])
    except Skip as e: skipped[cik] = str(e)
    except Exception as e: skipped[cik] = "error: " + type(e).__name__
    done[0] += 1
    if done[0] % 250 == 0: print(done[0], "fetched,", len(skipped), "skipped", flush=True)
    return res

with ThreadPoolExecutor(8) as ex: results = [r for r in ex.map(work, ciks) if r]
results.sort(key=lambda o: o["ticker"])
os.makedirs(os.path.join(OUT, "s"), exist_ok=True)
index = []
for n in range(0, len(results), SHARD):
    chunk = results[n:n + SHARD]
    json.dump({o["ticker"]: o for o in chunk}, open(os.path.join(OUT, "s", f"{n // SHARD:03d}.json"), "w"), separators=(",", ":"))
    for o in chunk: index.append([o["ticker"], o["name"], n // SHARD, o["exchange"], other_tickers(by_cik[o["cik"]], o["ticker"])])
for cik, why in skipped.items():   # still listed, so still searchable: the page explains there is nothing to chart
    info = by_cik[cik]; t = primary_ticker(info); index.append([t, tidy(info["name"]), -1, info["exch"], other_tickers(info, t), why])
order = {primary_ticker(by_cik[c]): i for i, c in enumerate(ciks)}   # SEC lists largest companies first
index.sort(key=lambda r: order[r[0]])
json.dump({"built": time.strftime("%Y-%m-%d"), "companies": index}, open(os.path.join(OUT, "index.json"), "w"), separators=(",", ":"))
reasons = {}
for r in skipped.values(): reasons[r] = reasons.get(r, 0) + 1
json.dump({"reasons": reasons, "ciks": skipped}, open(os.path.join(OUT, "..", "skipped.json"), "w"))
print("DONE", len(results), "companies,", len(skipped), "skipped:", reasons, flush=True)
