#!/usr/bin/env python3
"""Tollbridge Investing - automatic financial data refresh (plain Python, zero AI/LLM).

Sources (all free, no API keys):
  * SEC EDGAR submissions + XBRL companyfacts  (reported 10-Q / 10-K / 8-K item 2.02)
  * Yahoo Finance chart JSON                   (quarter-end share prices, ^GSPC level)

Modes:
  (default)    check every company for a newer reported quarter than the last slot in
               data/<id>.json; if found, append it (dropping the oldest quarter once the
               series is longer than WINDOW), back-fill quarter-end prices that were not
               final yet, then refresh data/manifest.json and the static tiles in index.html.
  --dry-run    same detection + computation, print what would change, write nothing.
  --validate   recompute the latest reported quarter for every company plus the S&P 500
               index level from live data, compare to data/*.json, print a table and write
               scripts/validation_report.md. Writes no data files.
  --check      offline structural check of data/*.json (no network). Exits non-zero when a
               series length differs from `dates`, dates are not consecutive quarters, a
               trailing placeholder slot exists (last quarter identical to the one before
               across every metric), or any quarter duplicates the previous quarter across
               all metrics.
  --rebuild ID recompute the full quarterly series for one company from EDGAR + Yahoo and
               print it as JSON (used to build new company files and to audit history).
               Writes no data files.

Series conventions:
  * The last element of every array is the newest REPORTED quarter. There is no
    placeholder / mirror slot.
  * Never estimate and never carry a prior value forward: anything that cannot be sourced
    is written as null and logged.

Set TB_CACHE=/path/to/dir to read cf_<cik>.json / sub_<cik>.json / yh_<symbol>.json from a
local cache instead of the network (development only).
"""
import argparse
import datetime as dt
import json
import math
import os
import re
import sys
import time

try:
    import requests
except ImportError:          # --check works without requests
    requests = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
INDEX_HTML = os.path.join(ROOT, "index.html")
REPORT = os.path.join(ROOT, "scripts", "validation_report.md")
SP500_MANUAL = os.path.join(ROOT, "scripts", "sp500_manual.json")
CACHE = os.environ.get("TB_CACHE")

SEC_UA = {"User-Agent": "Tollbridge Investing raheim@arnonriverpartners.com",
          "Accept-Encoding": "gzip, deflate"}
PX_UA = {"User-Agent": "Mozilla/5.0 (compatible; TollbridgeRefresh/1.0)"}
SEC_SLEEP = 0.15
WINDOW = 57          # max quarters kept per series (~14 years); oldest dropped beyond this

ORDER = ["googl", "amzn", "cost", "jpm", "meta", "msft", "nvda",
         "aapl", "avgo", "dell", "nflx", "sp500"]

# Concept lists are tried in order for every period (first concept with a value wins).
# calmap: "nearest" (default) maps a fiscal period end to the nearest calendar quarter end;
#         "contain" maps it to the calendar quarter that contains (end - 7 days).
# splits: (effective date, ratio) used to restate per-share XBRL values filed before a split.
COMPANIES = {
    # Alphabet: history before the Oct 2015 holding-company reorganisation comes from the
    # predecessor registrant Google Inc. (CIK 1288776).
    "googl": dict(cik=1652044, ciks=[1652044, 1288776], ticker="GOOGL", fiscal=False,
                  rev=["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax"],
                  cogs=["CostOfRevenue"],
                  capex=["PaymentsToAcquirePropertyPlantAndEquipment"],
                  splits=[("2014-04-03", 2.0), ("2022-07-18", 20.0)]),
    "amzn": dict(cik=1018724, ticker="AMZN", fiscal=False,
                 rev=["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet"],
                 cogs=["CostOfGoodsAndServicesSold"],
                 capex=["PaymentsToAcquireProductiveAssets", "PaymentsToAcquirePropertyPlantAndEquipment"],
                 splits=[("2022-06-06", 20.0)]),
    # Costco: 52/53-week fiscal year ending the Sunday nearest Aug 31; 12/12/12/16-week
    # quarters ending ~late Nov, mid-Feb, early/mid-May and ~Aug 31. Nearest-quarter mapping
    # would send both the Feb and the May quarter to -03, so Costco uses "contain":
    # Nov -> -12, Feb -> -03, May -> -06, Aug/Sep 1 -> -09.
    # (SalesRevenueNet is merchandise sales only, excluding membership fees, so it is not
    # used as a fallback for total revenue.)
    "cost": dict(cik=909832, ticker="COST", fiscal=True, calmap="contain",
                 rev=["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues"],
                 cogs=["CostOfGoodsAndServicesSold", "CostOfGoodsSold"],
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
                 rev=["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet"],
                 gp=["GrossProfit"],
                 capex=["PaymentsToAcquirePropertyPlantAndEquipment"]),
    # NVIDIA: fiscal year ends the last Sunday of January.
    "nvda": dict(cik=1045810, ticker="NVDA", fiscal=True,
                 rev=["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet"],
                 gp=["GrossProfit"],
                 capex=["PaymentsToAcquireProductiveAssets", "PaymentsToAcquirePropertyPlantAndEquipment"],
                 splits=[("2021-07-20", 4.0), ("2024-06-10", 10.0)]),
    # Apple: 52/53-week fiscal year ending the last Saturday of September.
    "aapl": dict(cik=320193, ticker="AAPL", fiscal=True,
                 rev=["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet"],
                 gp=["GrossProfit"],
                 cogs=["CostOfGoodsAndServicesSold", "CostOfRevenue"],
                 capex=["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets"],
                 splits=[("2014-06-09", 7.0), ("2020-08-31", 4.0)]),
    # Broadcom: 52/53-week fiscal year ending the Sunday closest to Oct 31 (quarters end
    # ~early Feb/May/Aug/Nov -> -12/-03/-06/-09). History before the 2018 redomicile comes
    # from the predecessor registrants Broadcom Ltd (CIK 1649338) and Avago Technologies
    # (CIK 1441634), which used the same fiscal calendar.
    # Net income: NetIncomeLoss, else ProfitLoss (Broadcom tags quarterly net income as
    # ProfitLoss since FY2020; it has no noncontrolling interests, so the two are equal).
    "avgo": dict(cik=1730168, ciks=[1730168, 1649338, 1441634], ticker="AVGO", fiscal=True,
                 ni=["NetIncomeLoss", "ProfitLoss"],
                 equity=["StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"],
                 rev=["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet"],
                 gp=["GrossProfit"],
                 cogs=["CostOfGoodsAndServicesSold", "CostOfRevenue"],
                 capex=["PaymentsToAcquirePropertyPlantAndEquipment"],
                 splits=[("2024-07-15", 10.0)]),
    # Dell Technologies: 52/53-week fiscal year ending the Friday nearest Jan 31 (quarters end
    # ~early May/Aug/Nov and ~Feb 1 -> -03/-06/-09/-12... see cal_key). Class C common stock
    # began trading Dec 28 2018; earlier prices (Class V tracking stock) are a different
    # security and are never used. Yahoo treats the Nov 2021 VMware spin-off as a 1.973:1
    # "split"; that factor is removed so prices before Nov 2 2021 are as traded.
    "dell": dict(cik=1571996, ticker="DELL", fiscal=True,
                 rev=["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet"],
                 gp=["GrossProfit"],
                 cogs=["CostOfGoodsAndServicesSold", "CostOfRevenue"],
                 capex=["PaymentsToAcquirePropertyPlantAndEquipment"],
                 listed="2018-12-28", px_unsplit=[("2021-11-02", 1.973)]),
    # Netflix: calendar fiscal year.
    "nflx": dict(cik=1065280, ticker="NFLX", fiscal=False,
                 rev=["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues"],
                 cogs=["CostOfRevenue"],
                 capex=["PaymentsToAcquirePropertyPlantAndEquipment"],
                 splits=[("2015-07-15", 7.0), ("2025-11-17", 10.0)]),
}
NI = ["NetIncomeLoss"]
OPINC = ["OperatingIncomeLoss"]
EPS = ["EarningsPerShareDiluted"]
EQUITY = ["StockholdersEquity"]
ASSETS = ["Assets"]
OCF = ["NetCashProvidedByUsedInOperatingActivities",
       "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"]
PER_SHARE = set(EPS)

MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
WARN = []


def warn(msg):
    WARN.append(msg)
    print("WARNING: " + msg, file=sys.stderr)


# --------------------------------------------------------------------------- dates
def d(s):
    return dt.date.fromisoformat(s)


def cal_key(end, cid=None):
    """Map a fiscal period end to a calendar quarter key 'YYYY-MM'."""
    e = d(end) if isinstance(end, str) else end
    if cid and COMPANIES.get(cid, {}).get("calmap") == "contain":
        x = e - dt.timedelta(days=7)
        q = (x.month - 1) // 3 + 1
        return "%04d-%02d" % (x.year, q * 3)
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


def _cache_file(name):
    if CACHE:
        p = os.path.join(CACHE, name)
        if os.path.exists(p):
            with open(p) as f:
                return json.load(f)
    return None


def sec_get(url):
    m = re.search(r"(companyfacts|submissions)/CIK0*(\d+)\.json", url)
    if m:
        c = _cache_file(("cf_%s.json" if m.group(1) == "companyfacts" else "sub_%s.json") % m.group(2))
        if c is not None:
            return c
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


def _parse_chart(js):
    res = js["chart"]["result"][0]
    ts = res["timestamp"]
    q = res["indicators"]["quote"][0]["close"]
    adj = (res["indicators"].get("adjclose") or [{}])[0].get("adjclose") or q
    off = res["meta"].get("gmtoffset", 0)
    out = []
    for t, c, a in zip(ts, q, adj):
        if c is None:
            continue
        out.append((dt.datetime.fromtimestamp(t + off, dt.timezone.utc).date(), c, a if a is not None else c))
    return out


def yahoo_series(symbol):
    """Daily bars since 2012 -> list of (date, close, adjclose). close is split-adjusted,
    adjclose is split- and dividend-adjusted."""
    if symbol in _px_cache:
        return _px_cache[symbol]
    out = []
    c = _cache_file("yh_%s.json" % symbol.replace("^", "%5E"))
    if c is not None:
        out = _parse_chart(c)
    else:
        p1 = int(dt.datetime(2012, 1, 1).timestamp())
        p2 = int(time.time()) + 86400
        for host in ("query1", "query2"):
            url = ("https://%s.finance.yahoo.com/v8/finance/chart/%s?period1=%d&period2=%d"
                   "&interval=1d&events=div%%2Csplit" % (host, requests.utils.quote(symbol), p1, p2))
            try:
                r = requests.get(url, headers=PX_UA, timeout=60)
                if r.status_code != 200:
                    continue
                out = _parse_chart(r.json())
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


def quarter_price(cid, key, adjusted=False):
    """Quarter-end price for calendar key `key`: close on the last trading day of the
    quarter. Returns (None, None) while the quarter has not closed yet, or before listing."""
    c = COMPANIES[cid]
    day = key_end(key)
    if day >= dt.date.today():
        return None, None                      # quarter-end close not final yet
    if c.get("listed") and day < d(c["listed"]):
        return None, None
    px, pday = price_on(c["ticker"], day, adjusted=adjusted)
    if px is None:
        return None, None
    for eff, ratio in c.get("px_unsplit", []):
        if pday < d(eff):
            px *= ratio
    return px, pday


# --------------------------------------------------------------------------- XBRL
class Facts:
    def __init__(self, cid):
        c = COMPANIES[cid]
        self.cid = cid
        self.cik = c["cik"]
        self.splits = [(d(s), r) for s, r in c.get("splits", [])]
        self.raw = []
        for k in c.get("ciks", [c["cik"]]):
            cf = sec_get("https://data.sec.gov/api/xbrl/companyfacts/CIK%010d.json" % k)
            self.raw.append(cf.get("facts", {}).get("us-gaap", {}))
        self.sub = sec_get("https://data.sec.gov/submissions/CIK%010d.json" % self.cik)
        self._dur, self._inst = {}, {}

    def _split_factor(self, filed):
        f = 1.0
        for sd, r in self.splits:
            if d(filed) < sd:
                f *= r
        return f

    def _load(self, concept):
        if concept in self._dur:
            return
        dur, inst = {}, {}
        for raw in self.raw:
            node = raw.get(concept)
            if not node:
                continue
            units = node["units"]
            unit = "USD" if "USD" in units else ("USD/shares" if "USD/shares" in units else None)
            for f in units.get(unit, []) if unit else []:
                if not str(f.get("form", "")).startswith(("10-Q", "10-K")):
                    continue
                val = f["val"]
                if concept in PER_SHARE:
                    val = val / self._split_factor(f["filed"])
                if "start" in f:
                    k = (f["start"], f["end"])
                    if k not in dur or f["filed"] > dur[k][1]:
                        dur[k] = (val, f["filed"], f.get("fy"), f.get("fp"), f.get("form"))
                else:
                    k = f["end"]
                    if k not in inst or f["filed"] > inst[k][1]:
                        inst[k] = (val, f["filed"])
        self._dur[concept], self._inst[concept] = dur, inst

    def ttm1(self, concept, end):
        """Trailing-12-month value of a flow concept for the period ending `end`:
        annual value if `end` is a fiscal year end, else YTD + prior FY - prior-year YTD."""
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

    def quarter_ends(self):
        """Every fiscal quarter end reported in a 10-Q/10-K (current or comparative period),
        oldest first. Taken from the net income facts, so it reaches back further than the
        submissions 'recent' list."""
        if getattr(self, "_qends", None) is not None:
            return self._qends
        ends = set()
        conf = COMPANIES[self.cid]
        for c in conf.get("ni", NI) + conf.get("rev", [])[:1]:
            self._load(c)
            for (s, e), v in self._dur[c].items():
                span = (d(e) - d(s)).days
                if 77 <= span <= 120 or 350 <= span <= 380 or 160 <= span <= 290:
                    ends.add(e)
        for rd, f, fd in self.periods():
            ends.add(rd)
        out = []
        for e in sorted(ends):
            if out and (d(e) - d(out[-1])).days <= 10:
                out[-1] = e          # same period reported with a slightly different end date
                continue
            out.append(e)
        self._qends = out
        return out

    def _last4(self, concepts, end):
        ends = sorted({e for e in self.quarter_ends() if e <= end}, reverse=True)
        ends = [e for e in ends if (d(end) - d(e)).days < 330][:4]
        if len(ends) < 4:
            return None
        vals = [self.inst(concepts, e, tol=3) for e in ends]
        return None if any(v is None for v in vals) else vals

    def min_balance(self, concepts, end):
        v = self._last4(concepts, end)
        return None if v is None else min(v)

    def avg_balance(self, concepts, end):
        """Average of the balance at the last four fiscal quarter ends (inclusive of `end`).
        Uses the actual reported period ends, so 12/16-week (Costco) and 13/14-week (NVIDIA)
        quarters are handled without calendar assumptions."""
        v = self._last4(concepts, end)
        return None if v is None else sum(v) / 4.0

    def fiscal_label(self, end):
        """(fy, fp) of the filing that first reported the period ending `end`."""
        for c in COMPANIES[self.cid].get("ni", NI):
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
def company_metrics(cid, fx, end, key=None, adjusted_px=False):
    """Compute every series value for the fiscal period ending `end` ($B / % / $).
    Anything that cannot be sourced is None (never a prior value)."""
    c = COMPANIES[cid]
    out = {}
    if c.get("bank"):
        parts = [fx.ttm(p, end) for p in c["rev_parts"]]
        rev = None if any(p is None for p in parts) else sum(parts)
    else:
        rev = fx.ttm(c["rev"], end)
    opinc = fx.ttm(c.get("opinc", OPINC), end)
    ni = fx.ttm(c.get("ni", NI), end)
    eps = fx.ttm(EPS, end)
    eqc = c.get("equity", EQUITY)
    eq_avg, as_avg = fx.avg_balance(eqc, end), fx.avg_balance(ASSETS, end)
    eq_min = fx.min_balance(eqc, end)

    out["rev"] = r2(rev / 1e9) if rev else None
    out["opInc"] = r2(opinc / 1e9) if opinc is not None else None
    out["opm"] = r2(opinc / rev * 100) if rev and opinc is not None else None
    out["nm"] = r2(ni / rev * 100) if rev and ni is not None else None
    out["eps"] = r2(eps)
    # ROE is not meaningful when equity was negative (a deficit) at any of the four
    # quarter ends being averaged (Dell) -> null.
    out["roe"] = r2(ni / eq_avg * 100) if ni is not None and eq_avg and eq_min is not None and eq_min > 0 else None
    out["roa"] = r2(ni / as_avg * 100) if ni is not None and as_avg else None
    if not c.get("bank"):
        gp = fx.ttm(c["gp"], end) if c.get("gp") else None
        if gp is None and c.get("cogs"):
            cogs = fx.ttm(c["cogs"], end)
            gp = rev - cogs if rev is not None and cogs is not None else None
        out["gm"] = r2(gp / rev * 100) if rev and gp is not None else None
        ocf, capex = fx.ttm(OCF, end), fx.ttm(c["capex"], end)
        out["fcf"] = r2((ocf - capex) / 1e9) if ocf is not None and capex is not None else None
    # Share price: close on the last trading day of the mapped calendar quarter. Null while
    # that quarter has not closed yet (e.g. Costco's Nov quarter, reported mid-Dec); the
    # refresh back-fills it once the close is final.
    key = key or cal_key(end, cid)
    px, px_day = quarter_price(cid, key, adjusted=adjusted_px)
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
    # Next report date: the next fiscal quarter's 8-K 2.02 a year earlier, shifted one year.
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


def rebuild_series(cid, start="2012-12"):
    """Full quarterly series from EDGAR + Yahoo, keyed by calendar quarter. Every quarter but
    the newest uses the split- and dividend-adjusted close (like the published history); the
    newest uses the actual close. Returns (keys, {key: metrics}, {key: fiscal end})."""
    fx = Facts(cid)
    by_key = {}
    for e in fx.quarter_ends():
        k = cal_key(e, cid)
        if k in by_key and by_key[k] != e:
            warn("%s: period ends %s and %s both map to %s" % (cid, by_key[k], e, k))
        by_key[k] = e
    keys = sorted(k for k in by_key if k >= start)
    vals, ends = {}, {}
    for i, k in enumerate(keys):
        m = company_metrics(cid, fx, by_key[k], key=k, adjusted_px=(i < len(keys) - 1))
        vals[k], ends[k] = m, by_key[k]
    return fx, keys, vals, ends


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
    return len(obj["dates"]) - 1   # the last slot is the newest reported quarter


def append_quarter(cid, obj, newkey, vals):
    """Append a newly reported quarter. Values that cannot be sourced are written as null
    (never the prior quarter's value). Drops the oldest quarter beyond WINDOW."""
    dates = obj["dates"]
    if newkey != next_key(dates[-1]):
        raise ValueError("%s: new quarter %s does not follow %s" % (cid, newkey, dates[-1]))
    for k in series_keys(obj):
        v = vals.get("pe") if k in ("pe", "peRaw") else vals.get(k)
        if v is None:
            warn("%s %s: %s could not be sourced; written as null" % (cid, newkey, k))
        obj[k] = obj[k] + [v]
    obj["dates"] = dates + [newkey]
    drop = len(obj["dates"]) - WINDOW
    if drop > 0:
        for k in series_keys(obj) + ["dates"]:
            obj[k] = obj[k][drop:]
        if isinstance(obj.get("revEstFrom"), int):
            obj["revEstFrom"] = max(0, obj["revEstFrom"] - drop)
    return obj


def backfill_prices(cid, obj, recent=4):
    """Fill quarter-end prices (and P/E) left null because the quarter had not closed when
    the quarter was appended. Only touches null slots among the last `recent` quarters."""
    changed = False
    pek = "pe" if isinstance(obj.get("pe"), list) else ("peRaw" if isinstance(obj.get("peRaw"), list) else None)
    n = len(obj["dates"])
    for i in range(max(0, n - recent), n):
        if obj["px"][i] is not None:
            continue
        k = obj["dates"][i]
        if cid == "sp500":
            px, _ = price_on("^GSPC", key_end(k), adjusted=False) if key_end(k) < dt.date.today() else (None, None)
        else:
            px, _ = quarter_price(cid, k)
        if px is None:
            continue
        obj["px"][i] = r2(px)
        eps = obj["eps"][i]
        if pek:
            obj[pek][i] = r2(px / eps) if eps and eps > 0 else None
        print("%-6s back-filled %s quarter-end price %s" % (cid, k, obj["px"][i]))
        changed = True
    return changed


def pending_periods(cid, fx, obj):
    """Fiscal period ends newer than the last slot, oldest first, one per calendar key."""
    last = obj["dates"][-1]
    seen, out = set(), []
    filed = {rd: (form, fd) for rd, form, fd in fx.periods()}
    for rd in fx.quarter_ends():
        k = cal_key(rd, cid)
        if k > last and k not in seen and rd in filed:
            seen.add(k)
            out.append((k, rd, filed[rd][0], filed[rd][1]))
    return out


# --------------------------------------------------------------------------- S&P 500
def sp500_quarters(obj):
    """Calendar quarters that have fully closed after the last slot."""
    out, k = [], next_key(obj["dates"][-1])
    while key_end(k) < dt.date.today():
        out.append(k)
        k = next_key(k)
    return out


def sp500_manual():
    if os.path.exists(SP500_MANUAL):
        with open(SP500_MANUAL) as f:
            return json.load(f)
    return {}


def sp500_values(k, manual):
    """Index level is sourced live; EPS / sales per share / opm / roe are semi-manual
    (scripts/sp500_manual.json). Missing values are null, never the prior quarter's."""
    m = manual.get(k, {})
    px, _ = price_on("^GSPC", key_end(k), adjusted=False)
    vals = {"px": r2(px)}
    eps, sps = m.get("eps"), m.get("salesPerShare")
    if eps is None:
        warn("sp500 %s: TTM EPS not sourced (add to scripts/sp500_manual.json); written as null" % k)
    if sps is None:
        warn("sp500 %s: sales per share not sourced; written as null" % k)
    vals["eps"] = eps
    vals["rev"] = sps
    vals["pe"] = r2(px / eps) if px and eps else None
    vals["nm"] = r2(eps / sps * 100) if eps is not None and sps else None
    for x in ("opm", "roe"):
        vals[x] = m.get(x)
    return vals


def sp500_apply_manual(sp, manual):
    """Fill null S&P slots from scripts/sp500_manual.json once the values are published."""
    changed = False
    for i, k in enumerate(sp["dates"]):
        m = manual.get(k)
        if not m:
            continue
        for src, dst in (("eps", "eps"), ("salesPerShare", "rev"), ("opm", "opm"), ("roe", "roe")):
            if m.get(src) is not None and sp[dst][i] is None:
                sp[dst][i] = m[src]
                changed = True
        if sp["eps"][i] and sp["px"][i] and sp["pe"][i] is None:
            sp["pe"][i] = r2(sp["px"][i] / sp["eps"][i])
            changed = True
        if sp["eps"][i] is not None and sp["rev"][i] and sp["nm"][i] is None:
            sp["nm"][i] = r2(sp["eps"][i] / sp["rev"][i] * 100)
            changed = True
    return changed


# --------------------------------------------------------------------------- manifest / index
def last_valid(arr):
    for i in range(len(arr) - 1, -1, -1):
        if arr[i] is not None:
            return i
    return None


def update_sp500_display(sp):
    i = last_valid(sp["pe"])
    if i is None:
        return False
    actual = last_valid(sp["nm"])
    fields = {"latestIndex": i}
    if actual is not None:
        fields["salesActualThrough"] = sp["dates"][actual]
        fields["revEstFrom"] = actual + 1
    changed = any(sp.get(k) != v for k, v in fields.items())
    sp.update(fields)
    note = "approx aggregate" if sp["roe"][i] is not None else "ROE unavailable · disregard rounded zero"
    changed |= sp["cardNotes"][3] != note
    sp["cardNotes"][3] = note
    return changed


def manifest_entry(cid, obj, updated):
    L = latest_idx(obj)
    pe = obj.get("pe") or obj.get("peRaw")
    rev = obj["rev"]
    e = {"id": cid, "name": obj["name"].replace("&amp;", "&"),
         "ticker": "SPX" if cid == "sp500" else obj["mkt"].split(":")[-1].strip(),
         "latestQuarter": obj["dates"][L],
         "revenue": rev[L],
         "revYoY": r2((rev[L] / rev[L - 4] - 1) * 100) if L >= 4 and rev[L] and rev[L - 4] else None,
         "opMargin": obj["opm"][L], "netMargin": obj["nm"][L], "roe": obj["roe"][L],
         "pe": pe[L] if pe else None,
         "currency": obj.get("currency"),
         "researchSlug": obj.get("research") or None,
         "updatedAt": updated}
    if cid == "sp500":
        a = last_valid(obj["nm"])  # last quarter with exact sales/share
        e.update({"revenueUnit": "sales per share, $", "indexLevel": obj["px"][L],
                  "salesPerShare": rev[a] if a is not None else None,
                  "salesPerShareThrough": obj["dates"][a] if a is not None else None,
                  "netMargin": obj["nm"][a] if a is not None else None,
                  "revenue": rev[a] if a is not None else None,
                  "revYoY": r2((rev[a] / rev[a - 4] - 1) * 100) if a is not None and a >= 4 and rev[a - 4] else None})
        if e["opMargin"] is None:
            e["opMargin"] = obj["opm"][last_valid(obj["opm"])]
        if e["roe"] is None:
            e["roe"] = obj["roe"][last_valid(obj["roe"])]
    else:
        e["revenueUnit"] = "TTM revenue, $B"
        if e["pe"] is None and pe:
            j = last_valid(pe)
            if j is not None:
                e["pe"], e["peAsOf"] = pe[j], obj["dates"][j]
    return e


def build_manifest(objs, changed, today):
    path = os.path.join(DATA, "manifest.json")
    old = {}
    if os.path.exists(path):
        with open(path) as f:
            old = {c["id"]: c for c in json.load(f).get("companies", [])}
    comps = []
    for cid in ORDER:
        if cid not in objs:
            continue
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
    p1 = lambda v: "%.1f%%" % jr(v, 1) if v is not None else "—"
    if e["id"] == "sp500":
        return ("PE %.2f" % jr(e["pe"], 2) if e["pe"] is not None else "PE —",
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
            continue          # not every series has a homepage tile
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
    objs = {cid: load(cid) for cid in ORDER if os.path.exists(os.path.join(DATA, cid + ".json"))}
    changed = set()
    for cid in COMPANIES:
        if cid not in objs:
            warn("%s: data/%s.json missing; skipped" % (cid, cid))
            continue
        obj = objs[cid]
        try:
            fx = Facts(cid)
        except RuntimeError as e:
            warn("%s: SEC fetch failed (%s); skipped" % (cid, e))
            continue
        if backfill_prices(cid, obj):
            changed.add(cid)
        pend = pending_periods(cid, fx, obj)
        if not pend:
            print("%-6s up to date (latest %s)" % (cid, obj["dates"][-1]))
            continue
        for k, end, form, filed in pend:
            if k != next_key(obj["dates"][-1]):
                warn("%s: period %s maps to %s but next slot is %s; skipped (gap)"
                     % (cid, end, k, next_key(obj["dates"][-1])))
                break
            vals = company_metrics(cid, fx, end, key=k)
            core = [vals.get(x) for x in ("rev", "nm", "eps")]
            if any(v is None for v in core):
                warn("%s: %s %s filed %s but TTM rev/NI/EPS not yet computable from XBRL; waiting"
                     % (cid, form, end, filed))
                break
            print("%-6s NEW %s %s (period end %s, filed %s): rev %s opm %s eps %s px %s pe %s"
                  % (cid, form, k, end, filed, vals["rev"], vals["opm"], vals["eps"], vals["px"], vals["pe"]))
            append_quarter(cid, obj, k, vals)
            cur = fiscal_text(cid, fx, end)
            if cur:
                obj["currency"] = cur
            else:
                warn("%s: currency text not derivable; kept prior" % cid)
            changed.add(cid)
    sp = objs["sp500"]
    manual = sp500_manual()
    if sp500_apply_manual(sp, manual):
        changed.add("sp500")
    if backfill_prices("sp500", sp):
        changed.add("sp500")
    for k in sp500_quarters(sp):
        vals = sp500_values(k, manual)
        if vals["px"] is None:
            warn("sp500 %s: index level unavailable; waiting" % k)
            break
        print("sp500  NEW %s index level %s" % (k, vals["px"]))
        append_quarter("sp500", sp, k, vals)
        E = key_end(k)
        sp["currency"][0] = re.sub(r"index level at [A-Z][a-z]{2} \d{1,2} \d{4}",
                                   "index level at %s %d %d" % (MON[E.month - 1], E.day, E.year), sp["currency"][0])
        changed.add("sp500")
    # Benchmark sales lag earnings. The dashboard needs a priced P/E slot,
    # independently of the last available sales observation.
    if update_sp500_display(sp):
        changed.add("sp500")
    problems = check_objs(objs)
    if problems:
        for p in problems:
            warn("check: " + p)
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
    if problems:
        print("Refusing to write: series check failed.", file=sys.stderr)
        return 1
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


# --------------------------------------------------------------------------- --check
def check_objs(objs):
    """Structural checks. Returns a list of problems (empty = pass)."""
    probs = []
    for cid, obj in objs.items():
        D = obj.get("dates") or []
        ks = series_keys(obj)
        if not D:
            probs.append("%s: no dates" % cid)
            continue
        for k in ks:
            if len(obj[k]) != len(D):
                probs.append("%s: series %s has %d values but %d dates" % (cid, k, len(obj[k]), len(D)))
        for i in range(1, len(D)):
            if D[i] != next_key(D[i - 1]):
                probs.append("%s: dates not consecutive quarters at %s -> %s" % (cid, D[i - 1], D[i]))
        if len(D) > WINDOW:
            probs.append("%s: %d quarters exceeds WINDOW %d" % (cid, len(D), WINDOW))
        if any(len(obj[k]) != len(D) for k in ks):
            continue
        for i in range(1, len(D)):
            pairs = [(obj[k][i], obj[k][i - 1]) for k in ks]
            nonnull = [(a, b) for a, b in pairs if a is not None or b is not None]
            if nonnull and all(a == b for a, b in nonnull):
                kind = "trailing placeholder" if i == len(D) - 1 else "duplicate quarter"
                probs.append("%s: %s %s is identical to %s across all %d metrics"
                             % (cid, kind, D[i], D[i - 1], len(nonnull)))
        # A future quarter can never have been reported.
        if key_end(D[-1]) - dt.timedelta(days=120) > dt.date.today():
            probs.append("%s: last quarter %s is in the future" % (cid, D[-1]))
    return probs


def check():
    objs = {}
    for fn in sorted(os.listdir(DATA)):
        if fn.endswith(".json") and fn[:-5] in ORDER:
            objs[fn[:-5]] = load(fn[:-5])
    missing = [c for c in ORDER if c not in objs]
    probs = check_objs(objs)
    probs += ["%s: data/%s.json missing" % (c, c) for c in missing]
    with open(os.path.join(DATA, "manifest.json")) as f:
        man = {c["id"]: c for c in json.load(f).get("companies", [])}
    for cid, obj in objs.items():
        m = man.get(cid)
        if not m:
            probs.append("%s: no manifest entry" % cid)
        elif m.get("latestQuarter") != obj["dates"][-1]:
            probs.append("%s: manifest latestQuarter %s != last date %s" % (cid, m.get("latestQuarter"), obj["dates"][-1]))
    for cid in sorted(objs):
        obj = objs[cid]
        print("%-6s %s .. %s  (%d quarters)" % (cid, obj["dates"][0], obj["dates"][-1], len(obj["dates"])))
    if probs:
        print("\nCHECK FAILED (%d problem(s)):" % len(probs))
        for p in probs:
            print("  - " + p)
        return 1
    print("\nCHECK PASSED: lengths match dates, quarters consecutive, no trailing placeholder, "
          "no fully duplicated quarter.")
    return 0


# --------------------------------------------------------------------------- --validate
VAL_FIELDS = ["rev", "opInc", "opm", "nm", "eps", "gm", "roe", "roa", "fcf", "px", "pe"]


def validate():
    rows, notes = [], []
    for cid in COMPANIES:
        if not os.path.exists(os.path.join(DATA, cid + ".json")):
            continue
        obj = load(cid)
        target = obj["dates"][-1]
        i = len(obj["dates"]) - 1
        try:
            fx = Facts(cid)
        except RuntimeError as e:
            warn("%s: SEC fetch failed: %s" % (cid, e))
            continue
        ends = [rd for rd in fx.quarter_ends() if cal_key(rd, cid) == target]
        if not ends:
            warn("%s: no 10-Q/10-K period maps to %s" % (cid, target))
            continue
        end = ends[-1]
        vals = company_metrics(cid, fx, end, key=target)
        notes.append("%s: quarter %s = fiscal period end %s, price date %s; generated currency: %s"
                     % (cid, target, end, vals["_px_day"], " | ".join(fiscal_text(cid, fx, end) or ["n/a"])))
        for k in VAL_FIELDS:
            pk = ("pe" if obj.get("pe") else "peRaw") if k == "pe" else k
            pub = obj[pk][i] if isinstance(obj.get(pk), list) else None
            if pub is None and vals.get(k) is None:
                continue
            rows.append((cid, k, pub, vals.get(k)))
    sp = load("sp500")
    i = len(sp["dates"]) - 1
    target = sp["dates"][i]
    px, pday = price_on("^GSPC", key_end(target), adjusted=False)
    rows.append(("sp500", "px", sp["px"][i], r2(px)))
    rows.append(("sp500", "pe", sp["pe"][i], r2(px / sp["eps"][i]) if px and sp["eps"][i] else None))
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
    summary = "%d/%d metrics within 2%% of the published latest-quarter values." % (ok, tot)
    print("\n" + summary)
    with open(REPORT, "w") as f:
        f.write("# Validation report — latest reported quarter per company\n\n")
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


def rebuild(cid, start):
    fx, keys, vals, ends = rebuild_series(cid, start)
    out = {"id": cid, "dates": keys, "ends": [ends[k] for k in keys]}
    for m in ["rev", "opInc", "opm", "nm", "eps", "gm", "roe", "roa", "fcf", "px", "pe", "_px_day"]:
        out[m] = [vals[k].get(m) for k in keys]
    if keys:
        out["currency"] = fiscal_text(cid, fx, ends[keys[-1]])
    json.dump(out, sys.stdout, indent=None)
    print()
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="detect and compute, write nothing")
    g.add_argument("--validate", action="store_true", help="compare live recomputation to the latest published quarter")
    g.add_argument("--check", action="store_true", help="offline series check; non-zero exit on failure")
    g.add_argument("--rebuild", metavar="ID", help="print the full recomputed series for one company")
    ap.add_argument("--start", default="2012-12", help="first calendar quarter for --rebuild")
    a = ap.parse_args()
    if a.check:
        return check()
    if requests is None and not CACHE:
        print("requests is required (pip install requests)", file=sys.stderr)
        return 2
    if a.rebuild:
        rc = rebuild(a.rebuild, a.start)
    else:
        rc = validate() if a.validate else refresh(a.dry_run)
    if WARN:
        print("%d warning(s) logged." % len(WARN), file=sys.stderr)
    return rc


if __name__ == "__main__":
    sys.exit(main())
