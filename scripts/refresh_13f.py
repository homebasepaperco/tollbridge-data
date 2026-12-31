"""Refresh long-share portfolios from modern (USD, post-2022) EDGAR tables."""
import argparse
import json
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from statistics import median

import requests

DATA = Path(__file__).resolve().parents[1] / 'data'
OUT = DATA / '13f'
HEADERS = {'User-Agent': 'Tollbridge Investing raheim@arnonriverpartners.com'}
SYMBOLS = dict(pair.split(':') for pair in """
71531U102:PS 02079K305:GOOGL 02079K107:GOOG 023135106:AMZN 22160K105:COST 46625H100:JPM
30303M102:META 594918104:MSFT 67066G104:NVDA 036752103:ELV 76131D103:QSR
372460105:GPC 31488V107:FERG 92826C839:V 907818108:UNP G0403H108:AON
12572Q105:CME 43849R105:HON 392709101:GRBK 343412102:FLR 218937100:CNR
10922N103:BHF 69331C108:PCG 15135B101:CNC 90353T100:UBER 11271J107:BN
44267T102:HHH 64110L106:NFLX 57636Q104:MA 78409V104:SPGI 91529Y106:UNM
G25508105:CRH 852234103:XYZ Y2573F102:FLEX 14040H105:COF 49338L103:KEYS
538034109:LYV 874039100:TSM 632307104:NTRA G7997R103:STX 35137L105:FOXA
984245100:YPF 91332U101:U 81141R100:SE 457669307:INSM 76155X100:RVMD
722304102:PDD 084670702:BRK.B 084670108:BRK.A 27579R104:EWBC 88034P109:TME
227046109:CROX 037833100:AAPL 615369105:MCO 48251W104:KKR 776696106:ROP
22160N109:CSGP 303250104:FICO 217204106:CPRT 67103H107:ORLY 81762P102:NOW
244199105:DE 032654105:ADI 38141G104:GS 595112103:MU 92840M102:VST
512807306:LRCX 01609W102:BABA 95082P105:WCC
""".split())
# Filer-scoped CUSIP->ticker mappings. Kept separate from SYMBOLS so adding a
# new investor does not change tickers already published for the others.
# Tickers checked against SEC company_tickers.json issuer names.
FILER_SYMBOLS = {
    '0001017918': dict(pair.split(':') for pair in """
84615Q103:SPCX 88160R101:TSLA 55354G100:MSCI 82509L107:SHOP G0450A105:ACGL
366651107:IT 40171V100:GWRE L8681T102:SPOT 448579102:H 303075105:FDS
808513105:SCHW 45168D104:IDXX 169905106:CHH 49714P108:KNSL 30260D103:FIGS
75700L108:RRR 91879Q109:MTN 617700109:MORN 92345Y106:VRSK H5919C104:ONON
M2029K104:BIRK 45841N107:IBKR 79589L106:IOT 95040Q104:WELL 60770K107:MRNA
009066101:ABNB 032095101:APH 92537N108:VRT 592688105:MTD 74762E102:PWR
29444U700:EQIX 82982L103:SITE 11135F101:AVGO 53947R105:LOAR 34631F102:FPS
759916109:RGEN 12504L109:CBRE 04016X101:ARGX 422806208:HEI.A 42238D107:HTFL
530909308:LLYVK 74164M108:PRI 23804L103:DDOG 29355X107:NPO 781154109:RBRK
18915M107:NET 36165L108:GDS 74340W103:PLD 74275K108:PCOR 833445109:SNOW
532457108:LLY 22788C105:CRWD 67000B104:NOVT 14167L103:CDNA
""".split()),  # BAMCO Inc. (Baron Capital)
}


def get(url):
    time.sleep(.15)
    response = requests.get(url, headers=HEADERS, timeout=35)
    response.raise_for_status()
    return response


def filings(cik):
    recent = get(f'https://data.sec.gov/submissions/CIK{cik}.json').json()['filings']['recent']
    periods = {}
    for i, form in enumerate(recent['form']):
        if form != '13F-HR':
            continue
        row = {k: recent[k][i] for k in ('reportDate', 'filingDate', 'accessionNumber')}
        date = row['reportDate']
        if date and (date not in periods or row['filingDate'] > periods[date]['filingDate']):
            acc = row['accessionNumber']
            base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/"
            periods[date] = dict(row, filingUrl=base + acc + '-index.html')
    return [periods[d] for d in sorted(periods, reverse=True)[:2]]


def portfolio(report, symbols=SYMBOLS):
    url = report['filingUrl']
    base = url.rsplit('/', 1)[0] + '/'
    files = re.findall(r'href="([^"]+\.xml)"', get(url).text, re.I)
    rows = {}
    for path in files:
        if path.endswith('/primary_doc.xml') or '/xsl' in path:
            continue
        root = ET.fromstring(get(base + path.split('/')[-1]).content)
        for node in root.findall('{*}infoTable'):
            def field(tag):
                return node.findtext('.//{*}' + tag, '').strip()
            if field('putCall') or field('sshPrnamtType') != 'SH':
                continue
            key = field('cusip').upper()
            item = rows.setdefault(key, dict(cusip=key, issuer=field('nameOfIssuer'),
                                             ticker=symbols.get(key), shares=0, value=0))
            item['shares'] += int(field('sshPrnamt'))
            item['value'] += int(field('value'))
    # Baupost and Duquesne have used thousands even after the USD transition.
    # Only scale for these filers when implied prices still show that convention.
    multiplier = 1
    if report['accessionNumber'][:10] in {'0001061768', '0001536411'}:
        prices = [h['value'] / h['shares'] for h in rows.values() if h['shares']]
        if prices and median(prices) < 1:
            multiplier = 1000
    report['valueMultiplier'] = multiplier
    for h in rows.values():
        h['value'] *= multiplier
    total = sum(h['value'] for h in rows.values())
    if not total:
        raise ValueError(f'No long shares found at {url}')
    for h in rows.values():
        h['weight'] = 100 * h['value'] / total
    return total, dict(sorted(rows.items(), key=lambda pair: -pair[1]['value']))


def save(path, obj):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + '\n')
    temp.replace(path)


def refresh(person, force):
    path = OUT / (person['id'] + '.json')
    latest, previous = filings(person['cik'])
    if path.exists() and not force:
        cached = json.loads(path.read_text())
        if cached['accessionNumber'] == latest['accessionNumber']:
            print(person['id'], 'unchanged, skipping XML')
            return cached
    symbols = {**SYMBOLS, **FILER_SYMBOLS.get(person['cik'], {})}
    total, positions = portfolio(latest, symbols)
    _, prior = portfolio(previous, symbols)
    for key, holding in positions.items():
        old = prior.get(key, {}).get('shares', 0)
        delta = holding['shares'] - old
        holding['status'] = ('new' if not old else 'added' if delta > 0 else
                             'trimmed' if delta < 0 else 'unchanged')
        holding['shareChangePct'] = 100 * delta / old if old else None
    sold = [h for k, h in prior.items() if k not in positions and h['weight'] >= .5]
    result = dict(latest, id=person['id'], previous=previous, totalValue=total,
                  holdings=list(positions.values()), sold=sold)
    save(path, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--force', action='store_true')
    args = parser.parse_args()
    OUT.mkdir(exist_ok=True)
    index = []
    errors = []
    for person in json.loads((DATA / 'investors.json').read_text()):
        try:
            data = refresh(person, args.force)
            summary = {k: data[k] for k in ('reportDate', 'filingDate', 'accessionNumber', 'totalValue')}
            index.append(dict(person, **summary, top=data['holdings'][:3]))
            print(person['name'], data['reportDate'], len(data['holdings']), data['totalValue'])
        except (requests.RequestException, ValueError, ET.ParseError, KeyError) as exc:
            errors.append(f"{person['id']}: {exc}")
    if errors:
        raise SystemExit('\n'.join(errors))
    save(OUT / 'index.json', index)


if __name__ == '__main__':
    main()
