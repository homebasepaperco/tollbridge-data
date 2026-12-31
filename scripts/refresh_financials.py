#!/usr/bin/env python3
"""Tollbridge Investing - automatic financial data refresh (plain Python, zero AI/LLM).

Sources (all free, no API keys):
  * SEC EDGAR submissions + XBRL companyfacts  (reported 10-Q / 10-K / 8-K item 2.02)
  * Yahoo Finance chart JSON                   (quarter-end share prices, ^GSPC level)

Modes:
  (default)    check every company for a newer reported quarter than the last real slot
               in data/<id>.json; if found, window-shift the series, then refresh
               data/manifest.json and the static tile fallbacks in index.html.
  --dry-run    same detection + computation, print what would change, write nothing.
  --validate   recompute the latest published quarter (Q3 2026) for all 7 companies plus
               the S&P 500 index level from live data, compare to data/*.json, print a
               table and write scripts/validation_report.md. Writes no data files.

Rules: never estimate. Anything that cannot be sourced keeps its prior value and is logged.
"""
import argparse
import datetime as dt
import json
import math
import os
import re
import sys
import time

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
INDEX_HTML = os.path.join(ROOT, "index.html")
REPORT = os.path.join(ROOT, "scripts", "validation_report.md")
SP500_MANUAL = os.path.join(ROOT, "scripts", "sp500_manual.json")

SEC_UA = {"User-Agent": "Tollbridge Investing raheim@arnonriverpartners.com",
          "Accept-Encoding": "gzip, deflate"}
PX_UA = {"User-Agent": "Mozilla/5.0 (compatible; TollbridgeRefresh/1.0)"}
SEC_SLEEP = 0.15

ORDER = ["googl", "amzn", "cost", "jpm", "meta", "msft", "nvda", "sp500"]

# Concept lists are tried in order for every period (first concept with a value wins).
COMPANIES = {
    "googl": dict(cik=1652044, ticker="GOOGL", fiscal=False,
                  rev=["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax"],
                  cogs=["CostOfRevenue"],
                  capex=["PaymentsToAcquirePropertyPlantAndEquipment"]),
    "amzn": dict(cik=1018724, ticker="AMZN", fiscal=False,
                 rev=["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues"],
                 cogs=["CostOfGoodsAndServicesSold"],
                 capex=["PaymentsToAcquireProductiveAssets", "PaymentsToAcquirePropertyPlantAndEquipment"]),
    # Costco: 52/53-week fiscal year ending the Sunday nearest Aug 31; 12/12/12/16-week quarters.
    "cost": dict(cik=909832, ticker="COST", fiscal=True,
                 rev=["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues"],
                 cogs=["CostOfGoodsAndServicesSold"],
                 capex=["PaymentsToAcquirePropertyPlantAndEquipment"]),
    # JPMorgan: revenue = gross interest income + noninterest revenue; "operating income" =
    # pre-tax income (bank convention used by the published series). No gross margin / FCF.
    "jpm": dict(cik=19617, ticker="JPM", fiscal=False, bank=True,
                rev_parts=[["InterestIncomeOperating", "InterestAndDividendIncomeOperating"],
                           ["NoninterestIncome"]],
                opinc=["IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest"]),
    "meta": dict(cik=1326801, ticker="META", fiscal=False,
                 rev=["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues"],
                 cogs=["CostOfRevenue"],
                 capex=["PaymentsToAcquirePropertyPlantAndEquipment"]),
    # Microsoft: fiscal year ends Jun 30.
    "msft": dict(cik=789019, ticker="MSFT", fiscal=True,
                 rev=["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues"],
                 gp=["GrossProfit"],
                 capex=["PaymentsToAcquirePropertyPlantAndEquipment"]),
    # NVIDIA: fiscal year ends the last Sunday of January.
    "nvda": dict(cik=1045810, ticker="NVDA", fiscal=True,
                 rev=["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax"],
                 gp=["GrossProfit"],
                 capex=["PaymentsToAcquireProductiveAssets", "PaymentsToAcquirePropertyPlantAndEquipment"]),
}
NI = ["NetIncomeLoss"]
OPINC = ["OperatingIncomeLoss"]
EPS = ["EarningsPerShareDiluted"]
EQUITY = ["StockholdersEquity"]
ASSETS = ["Assets"]
OCF = ["NetCashProvidedByUsedInOperatingActivities"]

MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
WARN = []


def warn(msg):
    WARN.append(msg)
    print("WARNING: " + msg, file=sys.stderr)


# --------------------------------------------------------------------------- dates
def d(s):
    return dt.date.fromisoformat(s)


def cal_key(end):
    """Map a fiscal period end to the nearest calendar quarter end, as 'YYYY-MM'."""
    e = d(end) if isinstance(end, str) else end
    cands = []
    for y in (e.year - 1, e.year, e.year + 1):
        for m, dd in ((3, 31), (6, 30), (9, 30), (12, 31)):
            cands.append(dt.date(y, m, dd))
    best = min(cands, key=lambda c: abs((c - e).days))
    return "%04d-%02d" % (best.year, best.month)


def next_key(k):
    y, m = int(k[:4]), int(k[5:])
    m += 3
    if m > 12:
        y, m = y + 1, m - 12
    return "%04d-%02d" % (y, m)


def key_end(k):
    y, m = int(k[:4]), int(k[5:])
    return dt.date(y, m, {3: 31, 6: 30, 9: 30, 12: 31}[m])


def part_of_month(day):
    return "early " if day <= 10 else ("mid-" if day <= 20 else "late ")


def r2(x):
    return None if x is None else round(x + 0.0, 2)


# --------------------------------------------------------------------------- HTTP
_last_sec = [0.0]


def sec_get(url):
    wait = SEC_SLEEP - (time.time() - _last_sec[0])
    if wait > 0:
        time.sleep(wait)
    for attempt in range(3):
        try:
            r = requests.get(url, headers=SEC_UA, timeout=60)
            _last_sec[0] = time.time()
            if r.status_code == 200:
                return r.json()
            if r.status_code in (429, 503):
                time.sleep(2 + attempt * 3)
                continue
            raise RuntimeError("SEC %s -> HTTP %s" % (url, r.status_code))
        except requests.RequestException as e:
            if attempt == 2:
                raise RuntimeError("SEC %s -> %s" % (url, e))
            time.sleep(2)
    raise RuntimeError("SEC %s -> rate limited" % url)


_px_cache = {}


def yahoo_series(symbol):
    """Daily bars since 2012 -> list of (date, close, adjclose)."""
    if symbol in _px_cache:
        return _px_cache[symbol]
    p1 = int(dt.datetime(2012, 1, 1).timestamp())
    p2 = int(time.time()) + 86400
    out = []
    for host in ("query1", "query2"):
        url = ("https://%s.finance.yahoo.com/v8/finance/chart/%s?period1=%d&period2=%d"
               "&interval=1d&events=div%%2Csplit" % (host, requests.utils.quote(symbol), p1, p2))
        try:
            r = requests.get(url, headers=PX_UA, timeout=60)
            if r.status_code != 200:
                continue
            res = r.json()["chart"]["result"][0]
            ts = res["timestamp"]
            q = res["indicators"]["quote"][0]["close"]
            adj = (res["indicators"].get("adjclose") or [{}])[0].get("adjclose") or q
            off = res["meta"].get("gmtoffset", 0)
            for t, c, a in zip(ts, q, adj):
                if c is None:
                    continue
                out.append((dt.datetime.fromtimestamp(t + off, dt.timezone.utc).date(), c, a if a is not None else c))
            break
        except (requests.RequestException, KeyError, IndexError, TypeError, ValueError):
            continue
    if not out:
        warn("no price data from Yahoo for %s" % symbol)
    _px_cache[symbol] = out
    return out


def price_on(symbol, day, adjusted=True):
    """Close on the last trading day on/before `day` (must be within 7 days)."""
    best = None
    for dd, c, a in yahoo_series(symbol):
        if dd <= day:
            best = (dd, a if adjusted else c)
        else:
            break
    if best is None or (day - best[0]).days > 7:
        return None, None
    return best[1], best[0]


# --------------------------------------------------------------------------- XBRL
class Facts:
    def __init__(self, cik):
        self.cik = cik
        cf = sec_get("https://data.sec.gov/api/xbrl/companyfacts/CIK%010d.json" % cik)
        self.raw = cf.get("facts", {}).get("us-gaap", {})
        self.sub = sec_get("https://data.sec.gov/submissions/CIK%010d.json" % cik)
        self._dur, self._inst = {}, {}

    def _load(self, concept):
        if concept in self._dur:
            return
        dur, inst = {}, {}
        node = self.raw.get(concept)
        if node:
            units = node["units"]
            unit = "USD" if "USD" in units else ("USD/shares" if "USD/shares" in units else None)
            for f in units.get(unit, []) if unit else []:
                if not str(f.get("form", "")).startswith(("10-Q", "10-K")):
                    continue
                if "start" in f:
                    k = (f["start"], f["end"])
                    if k not in dur or f["filed"] > dur[k][1]:
                        dur[k] = (f["val"], f["filed"], f.get("fy"), f.get("fp"), f.get("form"))
                else:
                    k = f["end"]
                    if k not in inst or f["filed"] > inst[k][1]:
                        inst[k] = (f["val"], f["filed"])
        self._dur[concept], self._inst[concept] = dur, inst

    def ttm1(self, concept, end):
        """Trailing-12-month value of a flow concept for the period ending `end`."""
        self._load(concept)
        dur = self._dur[concept]
        E = d(end)
        ytd = None
        for (s, e), v in dur.items():
            if e != end:
                continue
            days = (E - d(s)).days
            if 350 <= days <= 380:
                return v[0]
            if days < 350 and (ytd is None or days > ytd[1]):
                ytd = (s, days, v[0])
        if ytd is None:
            return None
        s, days, val = ytd
        S = d(s)
        fy_prev = ytd_prev = None
        for (s2, e2), v in dur.items():
            D1, D2 = d(s2), d(e2)
            span = (D2 - D1).days
            if 350 <= span <= 380 and abs((D2 - (S - dt.timedelta(days=1))).days) <= 7:
                fy_prev = v[0]
            if abs(span - days) <= 10 and abs((D2 - (E - dt.timedelta(days=364))).days) <= 10:
                ytd_prev = v[0]
        if fy_prev is None or ytd_prev is None:
            return None
        return val + fy_prev - ytd_prev

    def ttm(self, concepts, end):
        for c in concepts:
            v = self.ttm1(c, end)
            if v is not None:
                return v
        return None

    def inst(self, concepts, end, tol=7):
        E = d(end)
        for c in concepts:
            self._load(c)
            best = None
            for k, v in self._inst[c].items():
                diff = abs((d(k) - E).days)
                if diff <= tol and (best is None or diff < best[0]):
                    best = (diff, v[0])
            if best:
                return best[1]
        return None

    def avg_balance(self, concepts, end):
        """Average of the balance at the last four fiscal quarter ends (inclusive of `end`).
        Uses the actual reported period ends, so 12/16-week (Costco) and 13/14-week (NVIDIA)
        quarters are handled without calendar assumptions."""
        ends = sorted({rd for rd, f, fd in self.periods() if rd <= end}, reverse=True)
        ends = [e for e in ends if (d(end) - d(e)).days < 330][:4]
        if len(ends) < 4:
            return None
        vals = [self.inst(concepts, e, tol=3) for e in ends]
        return None if any(v is None for v in vals) else sum(vals) / 4.0

    def fiscal_label(self, end):
        """(fy, fp) of the filing that first reported the period ending `end`."""
        for c in NI:
            self._load(c)
            hits = [v for (s, e), v in self._dur[c].items() if e == end and v[2]]
            if hits:
                v = min(hits, key=lambda x: x[1])  # earliest filing = original report
                return v[2], v[3]
        return None, None

    def periods(self):
        """Report periods of 10-Q/10-K filings: list of (reportDate, form, filingDate), newest first."""
        rec = self.sub.get("filings", {}).get("recent", {})
        out = []
        for f, rd, fd in zip(rec.get("form", []), rec.get("reportDate", []), rec.get("filingDate", [])):
            if f in ("10-Q", "10-K") and rd:
                out.append((rd, f, fd))
        return sorted(set(out), reverse=True)

    def earnings_dates(self):
        """Filing dates of 8-K item 2.02 (results of operations)."""
        rec = self.sub.get("filings", {}).get("recent", {})
        return sorted(fd for f, fd, it in zip(rec.get("form", []), rec.get("filingDate", []), rec.get("items", []))
                      if f == "8-K" and "2.02" in (it or ""))


# --------------------------------------------------------------------------- metrics
def company_metrics(cid, fx, end, price_day=None):
    """Compute every series value for the fiscal period ending `end` ($B / % / $)."""
    c = COMPANIES[cid]
    out = {}
    if c.get("bank"):
        parts = [fx.ttm(p, end) for p in c["rev_parts"]]
        rev = None if any(p is None for p in parts) else sum(parts)
    else:
        rev = fx.ttm(c["rev"], end)
    opinc = fx.ttm(c.get("opinc", OPINC), end)
    ni = fx.ttm(NI, end)
    eps = fx.ttm(EPS, end)
    eq_avg, as_avg = fx.avg_balance(EQUITY, end), fx.avg_balance(ASSETS, end)

    out["rev"] = r2(rev / 1e9) if rev else None
    out["opInc"] = r2(opinc / 1e9) if opinc is not None else None
    out["opm"] = r2(opinc / rev * 100) if rev and opinc is not None else None
    out["nm"] = r2(ni / rev * 100) if rev and ni is not None else None
    out["eps"] = r2(eps)
    out["roe"] = r2(ni / eq_avg * 100) if ni is not None and eq_avg else None
    out["roa"] = r2(ni / as_avg * 100) if ni is not None and as_avg else None
    if not c.get("bank"):
        if c.get("gp"):
            gp = fx.ttm(c["gp"], end)
        else:
            cogs = fx.ttm(c["cogs"], end)
            gp = rev - cogs if rev is not None and cogs is not None else None
        out["gm"] = r2(gp / rev * 100) if rev and gp is not None else None
        ocf, capex = fx.ttm(OCF, end), fx.ttm(c["capex"], end)
        out["fcf"] = r2((ocf - capex) / 1e9) if ocf is not None and capex is not None else None
    # Share price: actual close on the last trading day of the mapped calendar quarter
    # (matches how the newest published slot was built; NVDA/COST fiscal ends map to it).
    day = price_day or key_end(cal_key(end))
    if day >= dt.date.today():
        day = dt.date.today() - dt.timedelta(days=1)   # only reached in --validate; refresh waits
    px, px_day = price_on(c["ticker"], day, adjusted=False)
    out["px"] = r2(px)
    out["_px_day"] = px_day.isoformat() if px_day else None
    out["pe"] = r2(px / eps) if px and eps and eps > 0 else None
    return out


def fiscal_text(cid, fx, end):
    """Build the two currency strings for a company's newest reported quarter."""
    c = COMPANIES[cid]
    E = d(end)
    fy, fp = fx.fiscal_label(end)
    qn = {"Q1": 1, "Q2": 2, "Q3": 3, "FY": 4}.get(fp or "", None)
    if qn is None:
        return None
    ed = [x for x in fx.earnings_dates() if 0 <= (d(x) - E).days <= 75]
    rep = d(ed[0]) if ed else None
    if rep is None:
        filed = [p for p in fx.periods() if p[0] == end]
        rep = d(filed[-1][2]) if filed else None
    if rep is None:
        return None
    nq, nfy = (qn % 4) + 1, fy + (1 if qn == 4 else 0)
    # Next report date: the same fiscal quarter's 8-K 2.02 a year earlier, shifted one year.
    prev_end_lo, prev_end_hi = E - dt.timedelta(days=365 - 70), E - dt.timedelta(days=365 - 110)
    nxt = None
    for x in fx.earnings_dates():
        X = d(x)
        if prev_end_lo + dt.timedelta(days=20) <= X <= prev_end_hi + dt.timedelta(days=75):
            nxt = dt.date(X.year + 1, X.month, min(X.day, 28))
            break
    mon = MON[E.month - 1] + " %d" % E.year
    when = "%s%s %d" % (part_of_month(rep.day), MON[rep.month - 1], rep.year)
    if c["fiscal"]:
        kind = "fiscal year" if qn == 4 else "fiscal quarter"
        lab = "FY%02d Q%d" % (fy % 100, qn)
        nlab = "FY%02d Q%d" % (nfy % 100, nq)
    else:
        kind, lab, nlab = "quarter", "Q%d" % qn, "Q%d %d" % (nq, nfy)
    now = "Latest: %s ended %s (%s), reported %s" % (kind, mon, lab, when)
    nxt_s = ("Next expected: %s results, %s%s %d" % (nlab, part_of_month(nxt.day), MON[nxt.month - 1], nxt.year)
             if nxt else "Next expected: %s results" % nlab)
    return [now, nxt_s]


# --------------------------------------------------------------------------- data files
def load(cid):
    with open(os.path.join(DATA, cid + ".json")) as f:
        return json.load(f)


def save(cid, obj):
    with open(os.path.join(DATA, cid + ".json"), "w") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")


SERIES_SKIP = {"dates", "cardNotes", "currency"}


def series_keys(obj):
    return [k for k, v in obj.items() if isinstance(v, list) and k not in SERIES_SKIP]


def latest_idx(obj):
    return len(obj["dates"]) - 2   # final slot is a placeholder mirroring the newest quarter


def window_shift(cid, obj, newkey, vals):
    """Raheim's rule: append the new quarter before the trailing placeholder slot, drop the
    oldest quarter so the array length is unchanged, and keep the placeholder (mirror) slot."""
    dates = obj["dates"]
    if newkey != dates[-1]:
        raise ValueError("%s: new quarter %s is not the next slot %s" % (cid, newkey, dates[-1]))
    L = latest_idx(obj)
    for k in series_keys(obj):
        arr = obj[k]
        v = vals.get("pe") if k in ("pe", "peRaw") else vals.get(k)
        if v is None:
            v = arr[L]
            warn("%s %s: %s could not be sourced; kept prior value %r" % (cid, newkey, k, v))
        obj[k] = arr[1:L + 1] + [v, v]
    obj["dates"] = dates[1:] + [next_key(newkey)]
    if isinstance(obj.get("revEstFrom"), int):
        obj["revEstFrom"] = max(0, obj["revEstFrom"] - 1)
    return obj


def pending_periods(cid, fx, obj):
    """Fiscal period ends newer than the last real slot, oldest first, one per calendar key."""
    last = obj["dates"][latest_idx(obj)]
    seen, out = set(), []
    for rd, form, fd in sorted(fx.periods()):
        k = cal_key(rd)
        if k > last and k not in seen:
            seen.add(k)
            out.append((k, rd, form, fd))
    return out


# --------------------------------------------------------------------------- S&P 500
def sp500_quarters(obj):
    """Calendar quarters that have fully closed after the last real slot."""
    out, k = [], obj["dates"][-1]
    while key_end(k) < dt.date.today():
        out.append(k)
        k = next_key(k)
    return out


def sp500_values(k, prev):
    """Index level is sourced live; EPS / sales per share are semi-manual."""
    manual = {}
    if os.path.exists(SP500_MANUAL):
        with open(SP500_MANUAL) as f:
            manual = json.load(f).get(k, {})
    px, _ = price_on("^GSPC", key_end(k), adjusted=False)
    vals = {"px": r2(px)}
    eps, sps = manual.get("eps"), manual.get("salesPerShare")
    if eps is None:
        warn("sp500 %s: TTM EPS not sourced (add to scripts/sp500_manual.json); prior value kept" % k)
    vals["eps"] = eps
    vals["rev"] = sps
    if sps is None:
        warn("sp500 %s: sales per share not sourced; prior value kept (shown as estimated)" % k)
    e = eps if eps is not None else prev["eps"]
    vals["pe"] = r2(px / e) if px and e else None
    vals["nm"] = r2(eps / sps * 100) if eps is not None and sps else None
    for m in ("opm", "roe"):
        vals[m] = manual.get(m)
    return vals


# --------------------------------------------------------------------------- manifest / index
def manifest_entry(cid, obj, updated):
    L = latest_idx(obj)
    pe = obj.get("pe") or obj.get("peRaw")
    rev = obj["rev"]
    e = {"id": cid, "name": obj["name"].replace("&amp;", "&"),
         "ticker": "SPX" if cid == "sp500" else obj["mkt"].split(":")[-1].strip(),
         "latestQuarter": obj["dates"][L],
         "revenue": rev[L],
         "revYoY": r2((rev[L] / rev[L - 4] - 1) * 100) if rev[L - 4] else None,
         "opMargin": obj["opm"][L], "netMargin": obj["nm"][L], "roe": obj["roe"][L],
         "pe": pe[L] if pe else None,
         "currency": obj.get("currency"),
         "researchSlug": obj.get("research") or None,
         "updatedAt": updated}
    if cid == "sp500":
        a = max(i for i, v in enumerate(obj["nm"]) if v is not None)  # last exact sales/share quarter
        e.update({"revenueUnit": "sales per share, $", "indexLevel": obj["px"][L],
                  "salesPerShare": rev[a], "salesPerShareThrough": obj["dates"][a],
                  "netMargin": obj["nm"][a]})
    else:
        e["revenueUnit"] = "TTM revenue, $B"
    return e


def build_manifest(objs, changed, today):
    path = os.path.join(DATA, "manifest.json")
    old = {}
    if os.path.exists(path):
        with open(path) as f:
            old = {c["id"]: c for c in json.load(f).get("companies", [])}
    comps = []
    for cid in ORDER:
        upd = today if (cid in changed or cid not in old) else old[cid].get("updatedAt", today)
        comps.append(manifest_entry(cid, objs[cid], upd))
    return {"schema": 1, "source": "scripts/refresh_financials.py",
            "updatedAt": max(c["updatedAt"] for c in comps), "companies": comps}


def jr(v, nd=0):
    """JavaScript Math.round semantics (half rounds up), matching the site's formatting."""
    f = 10 ** nd
    return math.floor(v * f + 0.5 + 1e-9) / f


def fmt_tile(e):
    sign = lambda v: ("+" if v >= 0 else "−") + "%d%%" % jr(abs(v))
    p1 = lambda v: "%.1f%%" % jr(v, 1)
    if e["id"] == "sp500":
        return ("PE %.2f" % jr(e["pe"], 2),
                ["{:,}".format(int(jr(e["indexLevel"]))), "${:,}".format(int(jr(e["salesPerShare"]))),
                 p1(e["netMargin"]), "~%d%%" % jr(e["roe"])], None)
    return ("PE %.2f" % jr(e["pe"], 2) if e["pe"] is not None else "PE —",
            ["$%dB" % jr(e["revenue"]), sign(e["revYoY"]), p1(e["opMargin"]), p1(e["roe"])],
            "pos" if e["revYoY"] >= 0 else "neg")


def update_index(manifest, html):
    for e in manifest["companies"]:
        m = re.search(r'<div class="tile"><a class="tile-link" href="dashboard\.html\?c=%s".*?<div class="tile-foot">'
                      % e["id"], html, re.S)
        if not m:
            warn("index.html: tile for %s not found" % e["id"])
            continue
        block = m.group(0)
        pe, vals, cls = fmt_tile(e)
        block = re.sub(r'(<span class="tile-pe">)[^<]*', lambda x: x.group(1) + pe, block, count=1)
        it = iter(range(len(vals)))

        def rep(x):
            i = next(it)
            c = x.group(2)
            if i == 1 and cls and e["id"] != "sp500":
                c = re.sub(r"\b(pos|neg)\b", cls, c)
            return x.group(1) + c + '">' + vals[i]
        block = re.sub(r'(<span class="tr-val)([^"]*)">[^<]*', rep, block, count=len(vals))
        html = html[:m.start()] + block + html[m.end():]
    return html


# --------------------------------------------------------------------------- modes
def refresh(dry):
    today = dt.date.today().isoformat()
    objs = {cid: load(cid) for cid in ORDER}
    changed = set()
    for cid in COMPANIES:
        obj = objs[cid]
        try:
            fx = Facts(COMPANIES[cid]["cik"])
        except RuntimeError as e:
            warn("%s: SEC fetch failed (%s); skipped" % (cid, e))
            continue
        pend = pending_periods(cid, fx, obj)
        if not pend:
            print("%-6s up to date (latest %s)" % (cid, obj["dates"][latest_idx(obj)]))
            continue
        for k, end, form, filed in pend:
            if key_end(k) >= dt.date.today():
                print("%-6s %s %s (period end %s) found; waiting for the %s quarter-end close"
                      % (cid, form, k, end, key_end(k).isoformat()))
                break
            if k != obj["dates"][-1]:
                warn("%s: period %s maps to %s but next slot is %s; skipped (gap)" % (cid, end, k, obj["dates"][-1]))
                break
            vals = company_metrics(cid, fx, end)
            core = [vals.get(x) for x in ("rev", "nm", "eps")]
            if any(v is None for v in core):
                warn("%s: %s %s filed %s but TTM rev/NI/EPS not yet computable from XBRL; waiting"
                     % (cid, form, end, filed))
                break
            print("%-6s NEW %s %s (period end %s, filed %s): rev %s opm %s eps %s pe %s"
                  % (cid, form, k, end, filed, vals["rev"], vals["opm"], vals["eps"], vals["pe"]))
            window_shift(cid, obj, k, vals)
            cur = fiscal_text(cid, fx, end)
            if cur:
                obj["currency"] = cur
            else:
                warn("%s: currency text not derivable; kept prior" % cid)
            changed.add(cid)
    sp = objs["sp500"]
    for k in sp500_quarters(sp):
        prev = {m: sp[m][latest_idx(sp)] for m in series_keys(sp)}
        vals = sp500_values(k, prev)
        if vals["px"] is None:
            warn("sp500 %s: index level unavailable; waiting" % k)
            break
        print("sp500  NEW %s index level %s" % (k, vals["px"]))
        window_shift("sp500", sp, k, vals)
        E = key_end(k)
        sp["currency"][0] = re.sub(r"index level at [A-Z][a-z]{2} \d{1,2} \d{4}",
                                   "index level at %s %d %d" % (MON[E.month - 1], E.day, E.year), sp["currency"][0])
        changed.add("sp500")
    if not changed:
        print("No newer reported data. Nothing to write.")
        return 0
    manifest = build_manifest(objs, changed, today)
    with open(INDEX_HTML) as f:
        html = f.read()
    new_html = update_index(manifest, html)
    if dry:
        print("[dry-run] would update: %s, data/manifest.json%s"
              % (", ".join("data/%s.json" % c for c in sorted(changed)), ", index.html" if new_html != html else ""))
        return 0
    for cid in changed:
        save(cid, objs[cid])
    write_manifest(manifest)
    if new_html != html:
        with open(INDEX_HTML, "w") as f:
            f.write(new_html)
    print("Updated: %s" % ", ".join(sorted(changed)))
    return 0


def write_manifest(manifest):
    with open(os.path.join(DATA, "manifest.json"), "w") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
        f.write("\n")


VAL_FIELDS = ["rev", "opInc", "opm", "nm", "eps", "gm", "roe", "roa", "fcf", "px", "pe"]


def validate():
    target = "2026-09"
    rows, notes = [], []
    for cid in COMPANIES:
        obj = load(cid)
        i = obj["dates"].index(target)
        try:
            fx = Facts(COMPANIES[cid]["cik"])
        except RuntimeError as e:
            warn("%s: SEC fetch failed: %s" % (cid, e))
            continue
        ends = [rd for rd, f, fd in fx.periods() if cal_key(rd) == target]
        if not ends:
            warn("%s: no 10-Q/10-K period maps to %s" % (cid, target))
            continue
        end = ends[0]
        vals = company_metrics(cid, fx, end)
        notes.append("%s: fiscal period end %s, price date %s; generated currency: %s"
                     % (cid, end, vals["_px_day"], " | ".join(fiscal_text(cid, fx, end) or ["n/a"])))
        for k in VAL_FIELDS:
            pk = ("pe" if obj.get("pe") else "peRaw") if k == "pe" else k
            pub = obj[pk][i] if isinstance(obj.get(pk), list) else None
            if pub is None and vals.get(k) is None:
                continue
            rows.append((cid, k, pub, vals.get(k)))
    sp = load("sp500")
    i = sp["dates"].index(target)
    px, pday = price_on("^GSPC", key_end(target), adjusted=False)
    rows.append(("sp500", "px", sp["px"][i], r2(px)))
    rows.append(("sp500", "pe", sp["pe"][i], r2(px / sp["eps"][i]) if px else None))
    notes.append("sp500: index close on %s from Yahoo ^GSPC; EPS/sales-per-share are semi-manual (not refetched)" % pday)

    def fmt(v):
        return "—" if v is None else ("%.2f" % v)

    def delta(p, c):
        if p is None or c is None:
            return "n/a", "n/a"
        diff = c - p
        rel = diff / abs(p) * 100 if p else 0.0
        flag = "OK" if abs(rel) <= 2 else ("~" if abs(rel) <= 10 else "DIFF")
        return "%+.2f (%+.1f%%)" % (diff, rel), flag
    hdr = "| Ticker | Metric | Published | Computed | Δ | |\n|---|---|---:|---:|---:|---|"
    lines, ok, tot = [], 0, 0
    print("\n%-6s %-6s %12s %12s %20s" % ("TICKER", "METRIC", "PUBLISHED", "COMPUTED", "DELTA"))
    for cid, k, p, c in rows:
        dl, flag = delta(p, c)
        tot += 1
        ok += flag == "OK"
        print("%-6s %-6s %12s %12s %20s %s" % (cid, k, fmt(p), fmt(c), dl, flag))
        lines.append("| %s | %s | %s | %s | %s | %s |" % (cid.upper(), k, fmt(p), fmt(c), dl, flag))
    summary = "%d/%d metrics within 2%% of published Q3 2026 values." % (ok, tot)
    print("\n" + summary)
    with open(REPORT, "w") as f:
        f.write("# Validation report — Q3 2026 (calendar quarter %s)\n\n" % target)
        f.write("Generated %s UTC by `scripts/refresh_financials.py --validate` from live SEC EDGAR XBRL "
                "and Yahoo Finance prices. No data files were modified.\n\n" % dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M"))
        f.write("Flags: OK = within 2%, ~ = within 10%, DIFF = larger gap (methodology difference vs the "
                "original Macrotrends-sourced series; see notes).\n\n")
        f.write(summary + "\n\n" + hdr + "\n" + "\n".join(lines) + "\n\n## Notes\n\n")
        f.write("\n".join("- " + n for n in notes) + "\n")
        f.write("- ROE/ROA = TTM net income / average of the last four fiscal quarter-end balances (equity / assets).\n")
        f.write("- Prices are Yahoo actual closes on the last trading day on/before the mapped calendar quarter "
                "end; P/E = price / TTM diluted EPS. Older history in the JSON is split/dividend adjusted and is never rewritten.\n")
        f.write("- Gross margin and FCF can differ slightly from the original source's definitions "
                "(e.g. AMZN capex is XBRL `PaymentsToAcquireProductiveAssets`, net of proceeds and incentives).\n")
        if WARN:
            f.write("\n## Warnings\n\n" + "\n".join("- " + w for w in WARN) + "\n")
    print("Wrote %s" % os.path.relpath(REPORT, ROOT))
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="detect and compute, write nothing")
    g.add_argument("--validate", action="store_true", help="compare live recomputation to published Q3 2026")
    a = ap.parse_args()
    rc = validate() if a.validate else refresh(a.dry_run)
    if WARN:
        print("%d warning(s) logged." % len(WARN))
    return rc


if __name__ == "__main__":
    sys.exit(main())
