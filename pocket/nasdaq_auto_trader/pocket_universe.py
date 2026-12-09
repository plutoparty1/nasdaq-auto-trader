"""Official Nasdaq membership refresh; no order or credential transport."""
from __future__ import annotations
import csv
import io
import json
import re
import ssl
from datetime import UTC, datetime
from pathlib import Path
from urllib.request import Request, urlopen
import certifi
from .quant_data.universe_snapshot import UniverseSymbol, universe_checksum, parse_universe_snapshot

SOURCE = 'https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt'

def parse_directory(text):
    lines=text.splitlines()
    footer=next((line for line in reversed(lines) if line.startswith('File Creation Time:')), '')
    stamp=re.search(r'File Creation Time:\s*(\d{10}):?(\d{2})(?=\||\s*$)', footer)
    if not stamp:raise ValueError('nasdaq_directory_timestamp_missing')
    effective=datetime.strptime(stamp.group(1)+stamp.group(2),'%m%d%Y%H%M').date()
    symbols=[]
    for row in csv.DictReader(io.StringIO(text),delimiter='|'):
        symbol=row.get('Symbol','')
        if (row.get('Test Issue')!='N' or row.get('Financial Status')!='N'
            or row.get('ETF')!='N' or not re.fullmatch(r'[A-Z]{1,5}',symbol)
            or re.search(r'(?i)\b(?:warrants?|rights?|units?|preferred|depositary shares)\b',row.get('Security Name',''))):continue
        symbols.append(symbol)
    if len(symbols)!=len(set(symbols)) or not 500<=len(symbols)<=10000:
        raise ValueError('nasdaq_directory_membership_invalid')
    members=tuple(UniverseSymbol(symbol) for symbol in sorted(symbols))
    result={'schema_version':1,'universe_id':'nasdaq_all','effective_date':effective.isoformat(),
            'source_url':SOURCE,'source_notes':['Official Nasdaq directory; normal status; non-test common securities; ETFs, warrants, rights, units and preferred shares excluded.'],
            'symbols':[{'symbol':m.symbol} for m in members],'checksum':universe_checksum(members)}
    parse_universe_snapshot(result)
    return result

def refresh_directory(path: Path, now=None, fetch=None):
    now=now or datetime.now(UTC)
    if fetch is None:
        with urlopen(Request(SOURCE,headers={'User-Agent':'NasdaqAutoTrader/20261018'}),
                     timeout=20,context=ssl.create_default_context(cafile=certifi.where())) as response:
            data=response.read(5_000_001)
        if len(data)>5_000_000:raise ValueError('nasdaq_directory_oversized')
        text=data.decode('utf-8-sig')
    else:text=fetch()
    result=parse_directory(text)
    age=(now.date()-datetime.fromisoformat(result['effective_date']).date()).days
    if not 0<=age<=7:raise ValueError('nasdaq_directory_stale')
    path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_suffix('.tmp');temp.write_text(json.dumps(result,ensure_ascii=False),encoding='utf-8');temp.replace(path)
    return {'symbols':len(result['symbols']),'effective_date':result['effective_date'],'source':SOURCE}
