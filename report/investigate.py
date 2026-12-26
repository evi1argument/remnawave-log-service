#!/usr/bin/env python3
"""Stream Loki or local archive events into a private, sorted TSV."""
import argparse
from contextlib import closing
from collections import Counter
import csv
from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
from urllib.parse import urlencode
from urllib.request import build_opener, ProxyHandler

# Keep in sync with dashboards built by render.py. Source transport and
# destination protocol are independent. Named groups use RE2-compatible syntax.
PAT = (r'from (?:(?:tcp|udp):)?(?P<source_ip>\[[0-9a-fA-F:.]+\]|[0-9.]+):[0-9]+ '
       r'accepted (?P<proto>[a-z0-9]+):(?P<dest>.+):(?P<dport>[0-9]+) '
       r'\[(?P<inbound>[^\]]+) -> (?P<outbound>[^\]]+)\](?: email: (?P<tid>[0-9]+)\b)?')
ACCESS = re.compile(PAT)
ARCHIVED = re.compile(r'[0-9]{2}(?:\.segment\.[a-zA-Z0-9]+\.[0-9a-f]{64})?\.log')
STAMP = re.compile(r'^(\d{4}/\d\d/\d\d \d\d:\d\d:\d\d)(?:\.(\d+))?')
UTC = timezone.utc
NS = 10**9
LIMIT = 5000
OPEN = build_opener(ProxyHandler({}))
FIELDS = ('event_utc','observed_utc','node','source_ip','bridge','tid','proto','dest',
          'dport','inbound','outbound','classification','origin','copies')


def event_time(line):
    m = STAMP.match(line)
    if m:
        try:
            dt = datetime.fromisoformat(m[1].replace('/', '-')).replace(tzinfo=UTC)
            return int(dt.timestamp()) * NS + int(((m[2] or '')+'000000000')[:9])
        except ValueError:
            pass


def parse(line):
    match = ACCESS.search(line)
    if not match:
        return {}, 'rejected' if ' rejected ' in line else 'unparsed'
    data = match.groupdict('')
    data['source_ip'] = data['source_ip'].strip('[]')
    return data, 'identified' if data['tid'] else 'no_id'


def bridge_for(ip, stamp, rules):
    for rule in rules:
        if ip == rule['ip'] and rule.get('since',0) <= stamp/NS < rule.get('until',2**33):
            return rule['name']
    return ''


def pages(start, end, fetch):
    """Split saturated half-open ranges. Never skip ties with last_ns+1."""
    rows = fetch(start, end)
    if len(rows) < LIMIT:
        yield from rows
    else:
        if end-start <= 1:
            raise ValueError('single timestamp hits the page limit; narrow the node selection')
        middle = (start+end)//2
        del rows
        yield from pages(start, middle, fetch)
        yield from pages(middle, end, fetch)


def loki(start, end, node, endpoint):
    selector = '{service="xray",stream="access",node=~'+json.dumps(node)+'}'
    def fetch(lo, hi):
        params = urlencode(dict(query=selector,start=lo,end=hi,limit=LIMIT,direction='forward'))
        with OPEN.open(endpoint.rstrip('/')+'/loki/api/v1/query_range?'+params,timeout=45) as res:
            data = json.load(res)
        if data['status'] != 'success' or data.get('warnings') or data['data']['resultType']!='streams':
            raise ValueError('incomplete Loki result')
        return [(int(t), group['stream']['node'], text, 'loki')
                for group in data['data']['result'] for t,text in group['values']]
    while start < end:
        hi = min(end, start+3600*NS)
        yield from pages(start,hi,fetch)
        start = hi


def iso(ns):
    if ns is None:
        return ''
    return datetime.fromtimestamp(ns//NS,UTC).strftime('%Y-%m-%dT%H:%M:%S')+f'.{ns%NS:09}Z'


def when(value, now):
    if value == 'now':
        return now
    match = re.fullmatch(r'-(\d+)([dhms])', value)
    if match:
        return now-int(match[1])*dict(d=86400,h=3600,m=60,s=1)[match[2]]*NS
    dt = datetime.fromisoformat(value.replace('Z','+00:00'))
    if dt.tzinfo is None:
        raise ValueError('explicit UTC offset required')
    return int(dt.timestamp()*1_000_000)*1000


def archive_index(root,start,end,pattern,expected,receipts=False):
    """Return one row per required UTC hour, including holes and all late segments."""
    root=root/'raw' if (root/'raw').is_dir() else root
    if not root.is_dir():
        raise ValueError('missing archive or receipt directory')
    valid=r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}'
    names=expected.split(',') if expected else [p.name for p in root.iterdir()
        if p.is_dir() and re.fullmatch(valid,p.name) and not p.is_symlink()]
    if re.fullmatch(valid,pattern) and not expected:
        names=[pattern]
    if not names or any(not re.fullmatch(valid,n) for n in names):
        raise ValueError('supply --expect node1,node2')
    names=sorted({n for n in names if re.fullmatch(pattern,n)})
    if not names:
        raise ValueError('no matching nodes')
    for h in range(start//(3600*NS),(end-1)//(3600*NS)+1):
        hour=datetime.fromtimestamp(h*3600,UTC).strftime('%Y/%m/%d/%H')
        for n in names:
            prefix=n+'/'+hour
            files=[]
            suffix='*.log*.json' if receipts else '*.log'
            for path in sorted(root.glob(prefix+suffix)):
                if path.is_symlink() or root.resolve() not in path.resolve().parents:
                    raise ValueError('unsafe archive path')
                key=path.relative_to(root).as_posix()
                plain=path.name.removesuffix('.json').removesuffix('.age') if receipts else path.name
                if not ARCHIVED.fullmatch(plain):
                    continue
                if receipts:
                    receipt=json.loads(path.read_bytes())
                    if receipt['key']+'.json'!='raw/'+key or not receipt.get('verified_at'):
                        raise ValueError('receipt mismatch')
                    key=key[:-5]
                files.append('raw/'+key)
            yield prefix,files


def archive_plan(args,start,cut,end,out,counts):
    if args.plan:
        writer=csv.writer(out,delimiter='\t',lineterminator='\n')
        writer.writerow(['source','hour_or_start','key_or_end'])
    if start<cut:
        root=args.receipts if args.plan else args.archive
        if not root:
            raise ValueError('supply --receipts or --archive for the cold part of this period')
        for hour,keys in archive_index(root,start,cut,args.node,args.expect,args.plan):
            if not keys:
                counts['missing_hours']+=1
                if args.plan:
                    writer.writerow(['missing',hour,''])
                else:
                    print('Missing hour:',hour,file=sys.stderr)
            if args.plan:
                for key in keys:
                    writer.writerow(['archive',hour,key])
                    counts['segments']+=1
    if args.plan and cut<end:
        writer.writerow(['loki',iso(cut),iso(end)])
    if not args.plan and counts['missing_hours'] and not args.allow_gaps:
        raise ValueError('incomplete archive; inspect --plan or explicitly use --allow-gaps')


def archives(root, start, end, node, counts):
    # Both raw/node/YYYY/MM/DD/HH.log and segmented restores are accepted.
    root = root/'raw' if (root/'raw').is_dir() else root
    if not root.is_dir():
        raise ValueError('missing archive directory')
    for f in sorted(root.glob('*/*/*/*/*.log')):
        name, year, month, day, leaf = f.relative_to(root).parts
        if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}',name) or not re.fullmatch(node,name) or f.is_symlink() or root.resolve() not in f.resolve().parents:
            continue
        if not ARCHIVED.fullmatch(leaf):
            continue
        hour = datetime(int(year),int(month),int(day),int(leaf[:2]),tzinfo=UTC)
        t = int(hour.timestamp())*NS
        if not start-2*3600*NS <= t < end+2*3600*NS:
            continue
        counts['archive_files'] += 1
        with f.open(encoding='utf8',errors='replace') as stream:
            for line in stream:
                text = line.rstrip('\r\n')
                stamp = event_time(text)
                if stamp is None:
                    counts['archive_no_time'] += 1
                elif start <= stamp < end:
                    yield None,name,text,'archive'


def safe(value):
    return "'"+value if value.startswith(('=','+','-','@','\t','\r')) else value


def search(args, out):
    now = int(datetime.now(UTC).timestamp()*NS)
    start, end = when(args.start,now), when(args.to,now)
    if not 0 < start < end <= 2**63-1:
        raise ValueError('invalid range')
    rules = json.loads(args.bridges.read_text()) if args.bridges.is_file() else []
    counts = Counter()
    filters = {k:re.compile(v) for k,v in [('tid',args.user),('source_ip',args.ip),
               ('dest',args.domain),('proto',args.protocol)] if v}
    cut = end if args.offline else min(end,max(start,now-args.hot_hours*3600*NS))
    archive_plan(args,start,cut,end,out,counts)
    if args.plan:
        print(json.dumps(dict(counts),sort_keys=True),file=sys.stderr)
        return
    if args.expect:
        args.node='('+'|'.join(n for n in args.expect.split(',') if re.fullmatch(args.node,n))+')'
    if cut > start and not args.archive:
        raise ValueError('range requires --archive DIR or explicit --hot-hours')
    def inputs():
        if cut > start:
            yield from archives(args.archive,start,cut,args.node,counts)
            if not counts['archive_files']:
                raise ValueError('no archive files in requested period')
        if end > cut:
            yield from loki(cut,end,args.node,args.loki)
    with tempfile.TemporaryDirectory() as work, closing(sqlite3.connect(str(Path(work)/'rows.db'))) as db:
        db.execute('pragma temp_store=MEMORY')
        db.execute('create table events(t integer, observed integer, node text, line text, src text, n integer)')
        if args.group:
            db.execute('create unique index same on events(node,line)')
        for stamp,node,line,origin in inputs():
            fields,kind = parse(line)
            counts[kind] += 1
            if args.kind and args.kind != kind:
                continue
            if any(not rx.fullmatch(fields.get(k,'')) for k,rx in filters.items()):
                continue
            ts = event_time(line) or stamp
            sql = 'insert into events values(?,?,?,?,?,1)'
            if args.group:
                sql += ' on conflict(node,line) do update set n=n+1'
            db.execute(sql,(ts,stamp,node,line,origin))
        db.execute('create index chronology on events(t,observed)')
        writer = csv.writer(out,delimiter='\t',lineterminator='\n')
        writer.writerow(FIELDS)
        for t,stamp,node,line,origin,n in db.execute('select * from events order by t,observed'):
            fields,kind = parse(line)
            ip = fields.get('source_ip','')
            bridge = bridge_for(ip,t,rules)
            row = [iso(event_time(line)),iso(stamp),node,ip,bridge]+[
                fields.get(k,'') for k in FIELDS[5:11]]+[kind,origin,str(n)]
            writer.writerow([safe(v) for v in row])
            counts['rows'] += 1
            counts['grouped'] += n-1
    print(json.dumps(dict(counts),sort_keys=True),file=sys.stderr)


def main():
    os.umask(0o077)
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--from',dest='start',required=True)
    ap.add_argument('--to',default='now')
    ap.add_argument('--node',default='.+')
    for key in ('ip','domain','protocol','user'):
        ap.add_argument('--'+key)
    ap.add_argument('--kind',choices=['identified','no_id','rejected','unparsed'])
    ap.add_argument('--plan',action='store_true',help='show required objects and missing hours, without reading logs')
    ap.add_argument('--receipts',type=Path,default=Path('/opt/logcollector/archive-state/receipts'))
    ap.add_argument('--expect',help='comma-separated node names, including nodes with no objects')
    ap.add_argument('--allow-gaps',action='store_true')
    ap.add_argument('--archive',type=Path)
    ap.add_argument('--offline',action='store_true')
    ap.add_argument('--hot-hours',type=int,default=int(os.environ.get('HOT_HOURS',720)))
    ap.add_argument('--group',action='store_true')
    ap.add_argument('--out',type=Path)
    ap.add_argument('--bridges',type=Path,default=Path(__file__).with_name('bridges.json'))
    ap.add_argument('--loki',default=os.environ.get('LOKI','http://127.0.0.1:3100'))
    # argparse otherwise treats negative relative durations as optional arguments.
    args=ap.parse_args([' '+s if re.fullmatch(r'-\d+[smhd]',s) else s for s in sys.argv[1:]])
    args.start,args.to=args.start.strip(),args.to.strip()
    if args.hot_hours <= 0 or args.offline and not (args.archive or args.plan):
        ap.error('check --hot-hours and --archive')
    if args.expect and (not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}(,[a-zA-Z0-9][a-zA-Z0-9_-]{0,63})*',args.expect)
                        or not any(re.fullmatch(args.node,n) for n in args.expect.split(','))):
        ap.error('invalid --expect or no matching --node')
    if args.out:
        with tempfile.NamedTemporaryFile('w',encoding='utf8',dir=args.out.parent,delete=False) as out:
            try:
                search(args,out)
                out.close()
                os.link(out.name,args.out)
            finally:
                out.close()
                Path(out.name).unlink(missing_ok=True)
    else:
        search(args,sys.stdout)


if __name__=='__main__':
    try:
        main()
    except (OSError,ValueError,KeyError,re.error,sqlite3.Error) as e:
        sys.exit('Report incomplete: '+str(e))
