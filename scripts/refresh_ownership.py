"""Python 3, requests and beautifulsoup4. Run from anywhere."""
import json, re, sys, time, datetime, os
from pathlib import Path
from xml.etree import ElementTree as ET
import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT/'data/ownership'
TODAY = datetime.date.today().isoformat()
UA = 'Tollbridge Investing raheim@arnonriverpartners.com'
BASE = Path(os.getenv('TOLLBRIDGE_13F', ROOT.parent.parent/'v5/data/13f'))
BARON = Path(os.getenv('BARON_13F', ROOT.parent/'baron/13f-baron.json'))
MANAGERS = 'klarman einhorn ackman loeb druckenmiller li-lu akre gayner tepper baron'.split()

def get(url,sec=False):
    if sec:
        time.sleep(.18)
    r=requests.get(url,headers={'User-Agent':UA},timeout=25)
    r.raise_for_status()
    return r.content

def number(x,cast=float):
    try:
        return cast(x.replace(',','').strip('% '))
    except ValueError:
        return None

def market(i,key,url):
    soup=BeautifulSoup(get(url),'html.parser')
    def rows(selector):
        return [[c.get_text(' ',strip=True) for c in tr.select('td')] for tr in soup.select(selector)]
    if key=='hist':
        trend=[]
        for row in rows('table tr'):
            if len(row)!=8 or not re.fullmatch(r'\d{4}-\d\d-\d\d',row[0]):
                continue
            date,pct,shares,days,_,_,out,flt=row
            trend.append(dict(date=date,shares=number(shares,int),floatPct=number(pct),
                              daysToCover=number(days),sharesOutstanding=number(out,int),floatShares=number(flt,int)))
        if len(trend)<6 or not trend[0]['shares']:
            raise ValueError('Missing short history')
        return dict(source=url,checked=TODAY,latest=trend[0],trend=trend[:12])
    if key=='inst':
        holders=[dict(name=r[0],sharesDisplay=r[1],period=' '.join(r[4].split()))
                 for r in rows('table:first-of-type tr.position-row') if len(r)>=5 and re.fullmatch(r'[A-Za-z]{3}\s+\d{4}',r[4])]
        period=max((h['period'] for h in holders),key=lambda v:datetime.datetime.strptime(v,'%b %Y'))
        holders=[h for h in holders if h['period']==period][:10]
        if len(holders)!=10:
            raise ValueError('Incomplete holder list')
        return dict(source=url,checked=TODAY,holders=holders)
    fields=dict(r for r in rows('table tr') if len(r)==2)
    a,b=[number(fields['Owned by '+k+' (%)']) for k in ('Insiders','Institutions')]
    other=round(100-a-b,4) if None not in (a,b) and 0<=a<=100-b<=100 else None
    return dict(source=url,checked=TODAY,insiderPct=a,institutionalPct=b,otherPct=other)

def schedules(i,cik,cusips,previous):
    url=f'https://data.sec.gov/submissions/CIK{cik:010}.json'
    r=json.loads(get(url,True))['filings']['recent']
    filings={x['url']:x for x in previous}
    for form,date,acc in zip(r['form'],r['filingDate'],r['accessionNumber']):
        if not form.startswith('SCHEDULE 13') or date<'2026-01-01' or acc.startswith(f'{cik:010}-'):
            continue
        u=f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-','')}/primary_doc.xml"
        if u in filings and all(p['shares'] is not None for p in filings[u]['owners']):
            continue
        try:
            doc=ET.fromstring(get(u,True))
            for e in doc.iter():
                e.tag=e.tag.split('}')[-1]
            cusip=doc.findtext('.//issuerCusipNumber') or doc.findtext('.//issuerCusip')
            if cusip not in cusips:
                continue
            owners=[]
            for node in doc.iter():
                name=node.findtext('reportingPersonName')
                if not name or node.tag=='signatureInformation':
                    continue
                shares=number(node.findtext('aggregateAmountOwned') or node.findtext('reportingPersonBeneficiallyOwnedAggregateNumberOfShares',''))
                pct=number(node.findtext('percentOfClass') or node.findtext('classPercent',''))
                if shares is None and pct is None:
                    continue
                owners.append(dict(name=name.strip(),shares=int(shares) if shares is not None else None,classPct=pct))
            if not owners:
                raise ValueError('Missing reporting persons')
            filings[u]=dict(form=form,filed=date,url=u,cusip=cusip,owners=owners)
        except Exception as exc:
            print(i,acc,exc,file=sys.stderr)
    return sorted(filings.values(),key=lambda f:f['filed'],reverse=True)

def conviction(cusips):
    result=[]
    for name in MANAGERS:
        d=json.loads((BARON if name=='baron' else BASE/(name+'.json')).read_text())
        positions=[dict(cusip=h['cusip'],shares=h['shares']) for h in d['holdings'] if h['cusip'] in cusips and h['shares']>0]
        result.append(dict(id=name,reportDate=d['reportDate'],url=d['filingUrl'],held=bool(positions),positions=positions))
    return result

def refresh(i,proxy):
    path=OUT/(i+'.json')
    d=json.loads(path.read_text()) if path.exists() else {}
    d.update(id=i,proxy=proxy)
    exchange='nyse' if i in ('dell','jpm') else 'nasdaq'
    tasks={
        'shortInterest':lambda:market(i,'hist',f'https://chartexchange.com/symbol/{exchange}-{i}/short-interest/'),
        'split':lambda:market(i,'stat',f'https://stockanalysis.com/stocks/{i}/statistics/'),
        'institutions':lambda:market(i,'inst',f'https://stockzoa.com/ticker/{i}/'),
        'conviction':lambda:conviction(proxy['cusips']),
        'schedules':lambda:schedules(i,proxy['cik'],proxy['cusips'],d.get('schedules') or [])}
    for key,fn in tasks.items():
        try:
            d[key]=fn()
        except Exception as exc:
            print(i,key,exc,file=sys.stderr)
            d.setdefault(key,None)
    d['sharesOutstanding']=d['shortInterest']['latest']['sharesOutstanding'] if d['shortInterest'] else None
    temp=path.with_suffix('.tmp')
    temp.write_text(json.dumps(d,indent=2,ensure_ascii=False)+'\n')
    temp.replace(path)

if __name__=='__main__':
    OUT.mkdir(parents=True,exist_ok=True)
    for ticker,record in json.loads(Path(__file__).with_name('proxy.json').read_text()).items():
        refresh(ticker,record)
