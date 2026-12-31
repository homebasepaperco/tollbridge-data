"""Refresh with python3 scripts/refresh_news.py. Only requests is required.

Optional: set NEWS_SCORER=llm and NEWS_LLM_API_KEY and supply a news_llm
module implementing score(title, api_key=...) -> float in [-1, 1].
"""
import hashlib
import html
import json
import math
import os
import re
import sys
import xml.etree.ElementTree as ET
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

import requests

OUT = Path(__file__).resolve().parents[1] / "data/news"
COMPANIES = {
    "aapl": ("Apple", 320193), "avgo": ("Broadcom", 1730168),
    "dell": ("Dell Technologies", 1571996), "nflx": ("Netflix", 1065280),
    "googl": ('Alphabet OR Google', 1652044), "amzn": ('Amazon', 1018724),
    "cost": ('Costco', 909832), "jpm": ('JPMorgan', 19617),
    "meta": ('"Meta Platforms" OR "Meta stock"', 1326801),
    "msft": ('Microsoft', 789019), "nvda": ('Nvidia', 1045810),
    "sp500": ('"S&P 500"', None),
}
SUBJECTS = {
    "aapl": r"apple|aapl|iphone|ipad|macbook", "avgo": r"broadcom|avgo|vmware",
    "dell": r"dell|poweredge", "nflx": r"netflix|nflx",
    "googl": r"alphabet|googl[e]?|goog|gemini|waymo|youtube",
    "amzn": r"amazon|amzn|aws", "cost": r"costco|kirkland signature",
    "jpm": r"jp\s*morgan|j\.p\.\s*morgan|jpm|dimon",
    "meta": r"meta|facebook|instagram|whatsapp|zuckerberg",
    "msft": r"microsoft|msft|azure|copilot|xbox",
    "nvda": r"nvidia|nvda|jensen huang", "sp500": r"s\s*&\s*p\s*500|spx|spy",
}
LABELS = ["Most Bearish", "Bearish", "Lean Bearish", "Balanced",
          "Lean Bullish", "Bullish", "Most Bullish"]
CUTS = [-.55, -.25, -.08, .08, .25, .55]
WEIGHTS = {
    .78: "beats estimates|beats expectations|beats forecasts|earnings beat|record revenue|record profits|raises guidance|guidance raised|blowout|soars|soar|skyrockets|surges|surge|all time high|record high|strong buy|breakthrough",
    .50: "price target raised|raises price target|upgrade|upgraded|upgrades|buyback|buybacks|outperform|outperforms|bullish|rallies|rally|jumps|jump|beats|beat|wins|winner|winners|rebounds|record highs|tops estimates|profit growth|margin expansion|accelerates|booms|boom|outpaces|dominates|best",
    .33: "gains|gain|rises|rise|climbs|climb|higher|upside|boost|boosts|strong|positive|growth|grows|growing|raises|expands|expansion|optimism|recovery|undervalued|cheap|buy rating|tops|advances|improves|strength|bounces|outperformance|adds|highs",
    .17: "buy|buys|buying|bought|up|pushes|invests|investment|dividend|dividends|opportunity|opportunities|potential|partnership|launch|launches|unveils|deal|deals|leads|leading|new high|approval|approved|secures|momentum|promising|favorite|top|picks|progress|innovation|optimistic",
    -.17: "risk|risks|risky|challenge|challenges|uncertainty|concerns|concern|pressure|threat|threatens|worries|fears|fear|caution|competition|sell|sells|sold|selling|trims|delay|delays|tensions|scrutiny|headwinds|costly|expensive|struggle|struggles",
    -.34: "falls|fall|slips|slip|drops|drop|loss|losses|down|lower|loses|lose|lost|declines|decline|dips|dip|slides|slide|weak|weakness|slows|slowdown|cuts|cut|warns|warning|probe|investigation|lawsuit|sues|sued|antitrust|outage|backlash|disappoints|overvalued|lags|negative|hits trouble|pullback|retreat|retreats|fine|fined|blocks|blocked",
    -.52: "price target cut|cuts price target|downgrade|downgrades|downgraded|layoffs|layoff|job cuts|cuts jobs|growing concerns|margin compression|bearish|downside|slump|slumps|underperform|underperforms|miss|misses|breach|hack|hacked|fraud|losers|worst|tumbles|tumble|selloff|sell off|slashes|plunge risk|recall|recalls",
    -.80: "misses revenue|misses estimates|misses expectations|earnings miss|guidance cut|cuts guidance|lowers guidance|antitrust lawsuit|plunges|plunge|crashes|crash|collapses|bankruptcy|collapsing|sinks|tanks|disaster|crisis|plummets",
}
LEXICON = {phrase: weight for weight, terms in WEIGHTS.items() for phrase in terms.split("|")}
NEGATE = {"no", "never", "not", "without", "denies", "avoids", "unlikely", "fails", "cannot"}
BOOST = {"very", "sharply", "massive", "major", "big", "huge", "significant", "steep"}


def score(title):
    words = re.findall(r"[a-z0-9]+|[,:;!?]", re.sub(r"n['’]t\b", " not", title.lower()))
    total = 0
    i = 0
    while i < len(words):
        for length in range(min(3, len(words) - i), 0, -1):
            phrase = " ".join(words[i:i + length])
            if phrase not in LEXICON:
                continue
            value = LEXICON[phrase]
            for modifier in reversed(words[max(0, i - 3):i]):
                if modifier in (",", ":", ";", "!", "?", "but", "and", "as"):
                    break
                if modifier in NEGATE:
                    value *= -.85
                    break
                if modifier in BOOST:
                    value *= 1.4
                if modifier in ("slightly", "modest", "may", "could"):
                    value *= .65
            total += value
            i += length
            break
        else:
            i += 1
    return round(math.tanh(total), 2)


def get(url, **params):
    response = requests.get(url, params=params, timeout=15, headers={
        "User-Agent": "TollbridgeInvesting/1.0 (raheim@arnonriverpartners.com)"})
    response.raise_for_status()
    return response


def rss(ticker, provider):
    name = COMPANIES[ticker][0]
    if provider == "Google":
        query = f"({name}) stock when:14d" if ticker != "sp500" else name + " when:14d"
        endpoint = "https://news.google.com/rss/search"
        try:
            response = get(endpoint, q=query, hl="en-US", gl="US", ceid="US:en")
        except requests.RequestException:
            response = get(endpoint, q=name + " stock")
    else:
        symbol = "^GSPC" if ticker == "sp500" else ticker.upper()
        response = get("https://feeds.finance.yahoo.com/rss/2.0/headline", s=symbol, region="US", lang="en-US")
    for item in ET.fromstring(response.content).iter("item"):
        title = html.unescape(item.findtext("title") or "").strip()
        url = (item.findtext("link") or "").strip()
        source = item.findtext("source") or urlsplit(url).hostname or provider
        if provider == "Google":
            title = title.removesuffix(" - " + source)
        elif "yahoo.com" in source:
            source = "Yahoo Finance"
        else:
            source = source.removeprefix("www.")
        if not re.search(r"\b(?:" + SUBJECTS[ticker] + r")\b", title, re.I):
            continue
        if ticker == "jpm" and "healthcare conference" in title.lower():
            continue
        try:
            date = parsedate_to_datetime(item.findtext("pubDate") or "")
        except (ValueError, TypeError):
            continue
        yield title, url, source, date


def sec(ticker):
    # EDGAR recent submissions include exact acceptance times and document paths.
    cik = COMPANIES[ticker][1]
    filings = get(f"https://data.sec.gov/submissions/CIK{cik:010}.json").json()
    recent = filings["filings"]["recent"]
    for i, form in enumerate(recent["form"][:100]):
        if form not in ("8-K", "10-Q", "10-K"):
            continue
        accession = recent["accessionNumber"][i]
        url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}/{accession}-index.htm"
        date = datetime.fromisoformat(recent["acceptanceDateTime"][i].replace("Z", "+00:00"))
        title = f"{filings['name']} files Form {form} on {date.date()}"
        yield title, url, "SEC EDGAR", date


def fetch(job):
    ticker, provider = job
    try:
        return list(sec(ticker) if provider == "SEC" else rss(ticker, provider))
    except (requests.RequestException, ET.ParseError, ValueError, KeyError, TypeError) as exc:
        print(ticker, provider, exc, file=sys.stderr)
        return []


def articles(items, now, scorer):
    rows, titles, urls = [], set(), set()
    for title, url, source, date in sorted(items, key=lambda row: row[3].timestamp(), reverse=True):
        date = date.astimezone(timezone.utc)
        if not now - timedelta(days=30) <= date <= now:
            continue
        # Exclude restricted publisher branding without rewriting article credits.
        if re.search(r"gu[r]u", source + " " + title, re.I):
            continue
        parts = urlsplit(url)
        key = re.sub(r"[\W_]+", "", title.casefold())
        path = (parts.hostname or "").removeprefix("www.") + parts.path.rstrip("/")
        if not key or not parts.hostname or parts.scheme not in ("http", "https"):
            continue
        if key in titles or path in urls:
            continue
        titles.add(key)
        urls.add(path)
        value = round(float(scorer(title)), 2)
        if not -1 <= value <= 1:
            raise ValueError("Invalid sentiment score")
        band = bisect_right(CUTS, value)
        rows.append(dict(id=hashlib.sha256(path.encode()).hexdigest()[:20], title=title,
                         url=url, source=source, publishedAt=date.isoformat(),
                         score=value, band=band, biasLabel=LABELS[band]))
        if len(rows) == 60:
            break
    return rows


def main():
    scorer = score
    if os.getenv("NEWS_SCORER") == "llm" and os.getenv("NEWS_LLM_API_KEY"):
        from functools import partial
        from news_llm import score as plugin
        scorer = partial(plugin, api_key=os.environ["NEWS_LLM_API_KEY"])
    jobs = [(t, p) for t, (_, cik) in COMPANIES.items()
            for p in ("Google", "Yahoo", "SEC") if cik or p != "SEC"]
    feeds = {t: [] for t in COMPANIES}
    with ThreadPoolExecutor(6) as pool:
        for (ticker, _), entries in zip(jobs, pool.map(fetch, jobs)):
            feeds[ticker].extend(entries)
    now = datetime.now(timezone.utc)
    summary = {"generatedAt": now.isoformat(), "tickers": {}}
    results = {}
    for ticker, items in feeds.items():
        rows = articles(items, now, scorer)
        bands = [sum(row["band"] == i for row in rows) for i in range(7)]
        print(ticker, len(rows), bands)
        summary["tickers"][ticker] = dict(count=len(rows), bands=bands)
        results[ticker] = rows
    if any(len(rows) < 30 for rows in results.values()):
        sys.exit("Insufficient recent headlines. Previous snapshot preserved.")
    OUT.mkdir(parents=True, exist_ok=True)
    results["index"] = summary
    for name, data in results.items():
        (OUT / f"{name}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    main()
