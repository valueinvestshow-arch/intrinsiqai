#!/usr/bin/env python3
"""Nightly refresh of the company data: rebuild only the companies that filed new financials.

  python3 tools/update_data.py site/data [--max-new 400] [--cik 796343,320193] [--dry-run]

Where new filings are found (10-K, 10-Q, 20-F, 40-F and their amendments):
  1. the SEC's latest-filings feed (the last business day or two, so reports show up the next morning), and
  2. the SEC's daily form index (complete, but published a few days late), which catches anything
     the feed missed. The last day read is kept in tools/data_state.json.
It also refreshes the NYSE / Nasdaq list: tickers and names are updated, and new listings are built.

Each affected company is rebuilt from its SEC company facts and put back into the same shard;
companies that had no financials before, and new listings, go into the last shard or a new one.
Only files that changed are written, so the commit stays small.
"""
import argparse, json, os, re, sys, time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sec_common
from sec_common import Skip, build_company, fetch, listing, other_tickers, primary_ticker

FORMS = ("10-K", "10-Q", "20-F", "40-F")        # also matches 10-K/A, 10-KT, 10-Q/A, 20-F/A ...
SHARD = 25
STATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data_state.json")
SEP = (",", ":")


def is_report(form): return form.startswith(FORMS)


def feed_ciks():
    """CIKs in the SEC's latest-filings feed for our form types."""
    ciks = set()
    for form in FORMS:
        for start in range(0, 2000, 100):
            xml = fetch(f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type={form}&owner=include&start={start}&count=100&output=atom", as_json=False)
            hits = re.findall(r"<title>([^<]+?) - .*?\((\d{10})\) \((?:Filer|Subject)\)</title>", xml or "")
            for f, cik in hits:
                if is_report(f): ciks.add(int(cik))
            if (xml or "").count("<entry>") < 100: break     # pages of 100; a short page is the last one
    return ciks


def index_ciks(since):
    """CIKs with reports in the SEC daily form index on days after `since` (YYYY-MM-DD); returns (ciks, last day read)."""
    ciks, last = set(), since
    d0 = date.fromisoformat(since)
    quarters = sorted({(y, q) for y, q in ((d.year, (d.month - 1) // 3 + 1) for d in (d0 + timedelta(days=n) for n in range(0, (date.today() - d0).days + 1)))})
    for y, q in quarters:
        listing_ = fetch(f"https://www.sec.gov/Archives/edgar/daily-index/{y}/QTR{q}/index.json")
        days = sorted(m.group(1) for i in ((listing_ or {}).get("directory", {}).get("item", [])) for m in [re.fullmatch(r"form\.(\d{8})\.idx", i["name"])] if m)
        for day in days:
            iso = f"{day[:4]}-{day[4:6]}-{day[6:]}"
            if iso <= since: continue
            text = fetch(f"https://www.sec.gov/Archives/edgar/daily-index/{y}/QTR{q}/form.{day}.idx", as_json=False)
            if text is None: break          # read the days in order, so a gap is retried next time
            for line in text.splitlines():
                m = re.match(r"(\S+(?: \S+)*?)\s{2,}.*?\s(\d{1,10})\s+\d{8}\s+edgar/", line)
                if m and is_report(m.group(1)): ciks.add(int(m.group(2)))
            last = max(last, iso)
    return ciks, last


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("data_dir")
    ap.add_argument("--max-new", type=int, default=400, help="new listings to build per run")
    ap.add_argument("--cik", help="rebuild only these CIKs (comma separated); skips the feeds")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--user-agent", default=sec_common.UA)
    a = ap.parse_args()
    sec_common.UA = a.user_agent
    out, t0 = a.data_dir, time.time()

    index = json.load(open(os.path.join(out, "index.json")))
    rows = index["companies"]
    shard_files = sorted(int(f[:3]) for f in os.listdir(os.path.join(out, "s")) if re.fullmatch(r"\d{3}\.json", f))
    shards = {n: json.load(open(os.path.join(out, "s", f"{n:03d}.json"))) for n in shard_files}
    dirty, index_changed = set(), False

    by_cik = listing()
    order = {c: i for i, c in enumerate(by_cik)}
    cik_of_ticker = {t: c for c, info in by_cik.items() for t in info["tickers"]}
    row_of_cik = {}     # cik -> index row (the list itself, edited in place)
    for r in rows:
        if r[2] >= 0 and r[0] in shards.get(r[2], {}): row_of_cik[shards[r[2]][r[0]]["cik"]] = r
        elif r[2] < 0 and r[0] in cik_of_ticker: row_of_cik.setdefault(cik_of_ticker[r[0]], r)
    known = set(row_of_cik)

    # 1. Which companies to rebuild
    state = json.load(open(STATE)) if os.path.exists(STATE) else {}
    if a.cik:
        changed, new_day, sources = {int(c) for c in a.cik.split(",")}, state.get("indexDay"), "requested"
    else:
        since = state.get("indexDay") or (date.fromisoformat(index["built"]) - timedelta(days=1)).isoformat()
        from_feed = feed_ciks()
        from_index, new_day = index_ciks(since)
        changed = from_feed | from_index
        sources = f"feed {len(from_feed)}, daily index since {since} {len(from_index)} (now read to {new_day})"
    # A new listing that took over the ticker of a delisted company with charts is usually the same business
    # re-registered (a new holding company, a change of domicile): carry the old filings over, and remember it.
    merges = {int(k): v for k, v in state.get("merges", {}).items()}
    delisted = {r[0]: shards[r[2]][r[0]]["cik"] for r in rows if r[2] >= 0 and r[0] in shards.get(r[2], {}) and shards[r[2]][r[0]]["cik"] not in by_cik}
    for c, info in by_cik.items():
        t = primary_ticker(info)
        if (c not in known or row_of_cik[c][2] < 0) and c not in sec_common.MERGE and c not in merges and t in delisted:
            merges[c] = [delisted[t]]; changed.add(c); print(f"{t}: new registrant {c} carries on {delisted[t]}", flush=True)
    sec_common.MERGE.update(merges)
    inverse_merge = {old: new for new, olds in sec_common.MERGE.items() for old in olds}
    changed = {inverse_merge.get(c, c) for c in changed}
    changed |= {c for c in sec_common.MERGE if c in by_cik and (c not in row_of_cik or row_of_cik[c][2] < 0)}
    rebuild = sorted((changed & set(by_cik)), key=lambda c: order[c])
    new = [c for c in by_cik if c not in known and c not in changed and c not in inverse_merge][: 0 if a.cik else a.max_new]
    print(f"Filings found: {len(changed)} companies ({sources}); {len(rebuild)} are NYSE/Nasdaq listings to rebuild; {len(new)} new listings to try", flush=True)

    # 2. Rebuild
    def work(cik):
        row = row_of_cik.get(cik)
        try: return cik, build_company(cik, by_cik[cik], primary_ticker(by_cik[cik], row and row[0])), None
        except Skip as e: return cik, None, str(e)
        except Exception as e: return cik, None, "error: " + type(e).__name__
    with ThreadPoolExecutor(8) as ex: results = list(ex.map(work, rebuild + new))

    # 3. Put results back
    def free_shard():
        last = max(shards) if shards else -1
        if last >= 0 and len(shards[last]) < SHARD: return last
        shards[last + 1] = {}
        return last + 1

    def drop_ticker_clash(ticker, cik):
        """A ticker now used by another company: drop the old holder's row if it is no longer listed."""
        for r in [r for r in rows if r[0] == ticker]:
            other = shards[r[2]][r[0]]["cik"] if r[2] >= 0 and r[0] in shards.get(r[2], {}) else cik_of_ticker.get(r[0])
            if other != cik and other not in by_cik:
                rows.remove(r)
                if r[2] >= 0: shards[r[2]].pop(r[0], None); dirty.add(r[2])

    updated, added, kept, skipped_new, errors = [], [], [], 0, []
    for cik, obj, why in results:
        info, row = by_cik[cik], row_of_cik.get(cik)
        alt = other_tickers(info, obj["ticker"] if obj else primary_ticker(info, row and row[0]))
        if obj:
            t = obj["ticker"]
            if row is not None and row[2] >= 0:
                n = row[2]
                if row[0] != t: shards[n].pop(row[0], None)
            else:
                n = free_shard()
            drop_ticker_clash(t, cik)
            shards[n][t] = obj; dirty.add(n)
            new_row = [t, obj["name"], n, obj["exchange"], alt]
            if row is None: rows.append(new_row); row_of_cik[cik] = new_row; added.append(t)
            else:
                (updated if row[2] >= 0 else added).append(t)
                row[:] = new_row
            index_changed = True
        elif why.startswith("error"):
            errors.append(f"{info['tickers'][0]} ({why})")
        elif row is not None and row[2] >= 0:
            kept.append(f"{row[0]} ({why})")      # had charts before: keep the last good data
        else:
            new_row = [primary_ticker(info, row and row[0]), sec_common.tidy(info["name"]), -1, info["exch"], alt, why]
            if row is None: rows.append(new_row); row_of_cik[cik] = new_row; skipped_new += 1; index_changed = True
            elif row != new_row: row[:] = new_row; index_changed = True

    # The older registrant of a merged pair is shown under the new company: drop its own row
    for old, newc in inverse_merge.items():
        row = row_of_cik.get(old)
        if row is not None and newc in row_of_cik and row_of_cik[newc][2] >= 0:
            if row in rows: rows.remove(row)
            if row[2] >= 0 and shards[row[2]].get(row[0], {}).get("cik") == old: shards[row[2]].pop(row[0]); dirty.add(row[2])
            del row_of_cik[old]; index_changed = True

    # 4. Tickers, other share classes and exchanges change without a new filing: follow the SEC list
    renamed = []
    for cik, row in row_of_cik.items():
        if row is None or cik not in by_cik: continue
        info = by_cik[cik]
        t = primary_ticker(info, row[0]); alt = other_tickers(info, t)
        if row[0] != t and row[2] >= 0 and row[0] in shards[row[2]] and t not in shards[row[2]]:
            drop_ticker_clash(t, cik)
            obj = shards[row[2]].pop(row[0]); obj["ticker"] = t; shards[row[2]][t] = obj; dirty.add(row[2])
            renamed.append(f"{row[0]}->{t}"); row[0] = t; index_changed = True
        elif row[0] != t and row[2] < 0:
            row[0] = t; index_changed = True
        if row[3] != info["exch"] or row[4] != alt:
            row[3], row[4] = info["exch"], alt; index_changed = True
            if row[2] >= 0 and row[0] in shards[row[2]]: shards[row[2]][row[0]]["exchange"] = info["exch"]; dirty.add(row[2])

    # 5. Largest companies first, as the SEC lists them (search ranks by this order)
    cik_of_row = {id(r): c for c, r in row_of_cik.items() if r is not None}
    sorted_rows = sorted(rows, key=lambda r: order.get(cik_of_row.get(id(r)), len(order)))
    if sorted_rows != rows: rows[:] = sorted_rows; index_changed = True

    # 6. Write
    for n in list(dirty):    # a rebuilt company often comes out the same: only count files that really change
        path = os.path.join(out, "s", f"{n:03d}.json")
        if os.path.exists(path) and open(path).read() == json.dumps(shards[n], separators=SEP): dirty.discard(n)
    summary = [f"Rebuilt {len(updated)} companies with filings, added {len(added)} with financials"
               f" and {skipped_new} without; {len(renamed)} ticker changes; {len(dirty)} data files changed; {time.time() - t0:.0f}s."]
    if updated: summary.append("Updated: " + ", ".join(updated[:60]) + (" ..." if len(updated) > 60 else ""))
    if added: summary.append("Added: " + ", ".join(added[:60]) + (" ..." if len(added) > 60 else ""))
    if renamed: summary.append("Ticker changes: " + ", ".join(renamed))
    if kept: summary.append("Kept last good data (new build failed): " + ", ".join(kept[:30]))
    if errors: summary.append(f"Network or parse errors, retried next run: {len(errors)} " + ", ".join(errors[:20]))
    print("\n".join(summary), flush=True)
    if a.dry_run: return
    for n in sorted(dirty):
        with open(os.path.join(out, "s", f"{n:03d}.json"), "w") as f: json.dump(shards[n], f, separators=SEP)
    if index_changed or dirty:
        index["built"] = date.today().isoformat()
        with open(os.path.join(out, "index.json"), "w") as f: json.dump(index, f, separators=SEP)
    if (new_day and new_day != state.get("indexDay")) or merges != {int(k): v for k, v in state.get("merges", {}).items()}:
        if new_day: state["indexDay"] = new_day
        state["merges"] = {str(k): v for k, v in sorted(merges.items())}
        with open(STATE, "w") as f: json.dump(state, f, indent=1); f.write("\n")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f: f.write("\n\n".join(summary) + "\n")


if __name__ == "__main__":
    main()
