"""Read bounded local aggregates. No client data in health snapshots."""
import datetime as dt
import json
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import build_opener, ProxyHandler

BASE=Path('/opt/logcollector')
QUERY='http://127.0.0.1:3100/loki/api/v1/query?'
OPEN=build_opener(ProxyHandler({}))


def counts(selector, window, now):
    query='sum by(node) (count_over_time({'+selector+'}['+window+']))'
    return vector(query,now)


def last_timestamp(selector,now):
    query=('max by(node) (max_over_time({'+selector+
           '} | label_format ts="{{unixEpoch __timestamp__}}" | unwrap ts | __error__="" [5m]))')
    return vector(query,now)


def vector(query,now):
    params=urlencode(dict(query=query,time=str(int(now*1_000_000)*1000)))
    with OPEN.open(QUERY+params,timeout=8) as response:
        payload=json.load(response)
    if payload['status']!='success' or payload.get('warnings') or payload['data']['resultType']!='vector':
        raise ValueError('incomplete Loki query')
    values={}
    for row in payload['data']['result']:
        name=row['metric']['node']
        count=int(row['value'][1])
        if count<0 or name in values or not re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}',name):
            raise ValueError('bad Loki result')
        values[name]=count
    return values


def telemetry():
    pid=subprocess.check_output(['docker','inspect','-f','{{.State.Pid}}','logcollector-vector'],
                                text=True,timeout=4).strip()
    if not pid.isdigit() or int(pid)<2:
        raise ValueError('Vector is not running')
    raw=subprocess.check_output(['nsenter','-t',pid,'-n','curl','--noproxy','*','-fsS','-m','3',
                                 'http://127.0.0.1:9598/metrics'],text=True,timeout=5)
    metrics={}
    for line in raw.splitlines():
        if not line.startswith('vector_'):
            continue
        component=re.search(r'component_id="(spool|loki)"',line)
        key=line.partition('{')[0].removeprefix('vector_')
        if component and key in ('buffer_size_bytes','buffer_max_size_bytes','component_errors_total',
                                 'component_discarded_events_total','component_sent_events_total'):
            row=metrics.setdefault(component[1],{})
            row[key]=row.get(key,0)+int(float(line.split('} ')[1].split()[0]))
    if not all(metrics.get(k,{}).get('buffer_max_size_bytes',0)>0 for k in ('spool','loki')):
        raise ValueError('missing buffer metrics')
    return metrics


def utc(stamp):
    return dt.datetime.fromtimestamp(stamp,dt.timezone.utc).strftime('%d.%m %H:%M UTC') if stamp else '—'


def batch_text(batch,lang):
    total=batch.get('expected')
    verified=batch.get('verified',0)
    todo=max(0,total-verified) if total is not None else '—'
    done=f"{verified}/{total if total is not None else '—'}"
    stamp=utc(batch.get('at'))
    # Read the scheduled time if known. Never promise that a disabled timer will retry.
    try:
        retry=subprocess.check_output(['systemctl','show','archive-upload.timer',
            '-p','NextElapseUSecRealtime','--value'],text=True,timeout=3,stderr=subprocess.DEVNULL).strip()
    except (OSError,subprocess.SubprocessError):
        retry=''
    if lang=='ru':
        return f"партия {stamp} · проверено {done} · осталось {todo} · таймер {retry or '—'}"
    return f"batch {stamp} · verified {done} · remaining {todo} · timer {retry or '—'}"


def level(key,value):
    if key.startswith('buffer-'):
        return 2 if value>=95 else 1
    if key in ('pending','gaps') or key.startswith('difference-'):
        return 3 if value>=10 else 2 if value>=3 else 1
    return 1


def loki_metrics():
    with OPEN.open('http://127.0.0.1:3100/metrics',timeout=4) as response:
        return parse_metrics(response.read().decode())


def parse_metrics(raw):
    result={}
    for line in raw.splitlines():
        if line.startswith('loki_request_duration_seconds_count{'):
            if not re.search('status_code="5[0-9][0-9]"',line) or 'route="loki_api_v1_' not in line:
                continue
            key='http5xx'
        elif line.startswith(('loki_ingester_wal_disk_full_failures_total','loki_ingester_wal_corruptions_total')):
            key='wal'
        elif line.startswith(('loki_ingester_wal_discarded_samples_total','loki_discarded_samples_total')):
            key='discarded'
        elif line.startswith('loki_compactor_apply_retention_last_successful_run_timestamp_seconds '):
            key='retention'
        else:
            continue
        result[key]=result.get(key,0)+int(float(line.rsplit(' ',1)[1]))
    return result


def hour_path(stamp):
    return dt.datetime.fromtimestamp(stamp,dt.timezone.utc).strftime('%Y/%m/%d/%H')


def coverage(root,node,hour):
    prefix=hour_path(hour)
    total=0
    files=list((root/'receipts/raw'/node).glob(prefix+'.segment.*.json'))
    for f in files:
        r=json.loads(f.read_bytes())
        if (r['key']+'.json'!=f.relative_to(root/'receipts').as_posix()
                or type(r['lines'])!=int or r['lines']<1 or r['verified_at']<=0):
            raise ValueError('bad receipt')
        total+=r['lines']
    return total


def snapshot(nodes,now,previous,base=BASE,delay_hours=4):
    root=base/'archive-state'
    spool=base/'spool'
    if not spool.is_dir():
        raise ValueError('spool not found')
    hour=int(now)//3600*3600
    state={'at':int(now),'nodes':{},'issues':{},'gaps':dict(previous.get('gaps',{}))}
    batch=root/'batch.json'
    if batch.is_file():
        state['batch']=json.loads(batch.read_bytes())
    pending=[f for f in (spool/'.archive-pending').glob('*/*/*/*/*/*.log')]
    state['pending']=len(pending)
    state['oldest_pending']=int(min((p.stat().st_mtime for p in pending if p.exists()),default=0))
    if state['oldest_pending'] and now-state['oldest_pending']>delay_hours*3600:
        state['issues']['pending']=len(pending)
    try:
        stats=telemetry()
    except (ValueError,OSError,subprocess.SubprocessError):
        state['issues']['metrics']=1
        stats={}
    state['metrics']=stats
    try:
        counters=loki_metrics()
    except (OSError,ValueError):
        counters={}
    if not counters:
        state['issues']['loki-metrics']=1
    state['loki_metrics']=counters
    last=previous.get('loki_metrics',{})
    if counters.get('retention') and now-counters['retention']>7200:
        state['issues']['loki-retention']=1
    for name in ('http5xx','discarded','wal'):
        key='loki-'+name
        delta=counters.get(name,0)-last.get(name,0)
        if last and delta>0:
            state[key]=now
        else:
            state[key]=previous.get(key,0)
        if state[key] and now-state[key]<300:
            state['issues'][key]=max(delta,1)
    elapsed=now-previous.get('at',now)
    for name,row in stats.items():
        prev=previous.get('metrics',{}).get(name,{})
        if prev and 0<elapsed<300:
            row['sent_per_second']=round(max(0,row.get('component_sent_events_total',0)
                                          -prev.get('component_sent_events_total',0))/elapsed,2)
        pct=100*row.get('buffer_size_bytes',0)//row['buffer_max_size_bytes']
        if row.get('buffer_size_bytes',0) and row.get('component_sent_events_total',0)==prev.get('component_sent_events_total',0):
            since=previous.get('stalled_'+name,now)
            state['stalled_'+name]=since
            if now-since>=600:
                state['issues']['stalled-'+name]=int((now-since)//60)
        if pct>=80:
            state['issues']['buffer-'+name]=pct
        for key in ('component_errors_total','component_discarded_events_total'):
            delta=row.get(key,0)-prev.get(key,0)
            last=previous.get('last_'+key+name,0)
            if delta>0 and prev:
                last=now
            state['last_'+key+name]=last
            if now-last<300 and last:
                state['issues'][key+'-'+name]=max(delta,1)
    canary=counts('service="log-service",stream="canary"','5m',now)
    access=counts('service="xray",stream="access"','10m',now)
    errors=counts('service="xray",stream="error"','5m',now)
    markers=last_timestamp('service="log-service",stream="canary"',now)
    events=last_timestamp('service="xray",stream="access"',now)
    # Compare one complete ingestion hour per hour. Keep holes across empty runs.
    target=hour-delay_hours*3600
    if previous.get('target')!=target or set(previous.get('comparison',{}))!=set(nodes):
        comparison=counts('service="xray"','1h',target+3599.999)
        state['comparison']={n:comparison.get(n,0) for n in nodes}
    else:
        state['comparison']=previous['comparison']
    state['target']=target
    for node in nodes:
        if not re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}',node):
            raise ValueError('invalid node')
        latest=0
        for h in (hour,hour-3600):
            f=spool/node/(hour_path(h)+'.log')
            if f.is_file() and f.stat().st_size:
                latest=max(latest,int(f.stat().st_mtime))
        row={'access':access.get(node,0),'markers':canary.get(node,0),'errors':errors.get(node,0),
             'last_write':latest,'loki':state['comparison'][node],'verified':coverage(root,node,target)}
        old=previous.get('nodes',{}).get(node,{})
        row['last_access']=events.get(node,old.get('last_access',0))
        row['last_marker']=markers.get(node,old.get('last_marker',0))
        row['difference']=abs(row['loki']-row['verified'])
        state['nodes'][node]=row
        if row['access'] and now-latest>600:
            state['issues']['spool-'+node]=1
        if row['loki']>row['verified']:
            state['gaps'][node+'/'+str(target)]=row['loki']
        if row['verified'] and row['verified']!=row['loki']:
            state['issues']['difference-'+node]=abs(row['verified']-row['loki'])
    for key in list(state['gaps']):
        node,stamp=key.split('/')
        if node in nodes and coverage(root,node,int(stamp))>=state['gaps'][key]:
            del state['gaps'][key]
    for node,row in state['nodes'].items():
        row['gap']=sum(k.startswith(node+'/') for k in state['gaps'])
    if state['gaps']:
        state['issues']['gaps']=len(state['gaps'])
    # Aggregate once per closed hour. Avoid a daily raw Loki scan every minute.
    if previous.get('target') != target or set(previous.get('daily',{}))!=set(nodes) or previous.get('gaps')!=state['gaps']:
        daily={}
        for node in nodes:
            totals={'lines':0,'bytes':0,'duplicates':0,'hours':0,'measured':0,'segments':0}
            for h in range(target-23*3600,target+1,3600):
                paths=list((root/'receipts/raw'/node).glob(hour_path(h)+'.segment.*.json'))
                if paths:
                    totals['hours']+=1
                for path in paths:
                    data=json.loads(path.read_bytes())
                    totals['segments']+=1
                    if 'duplicates' in data:
                        totals['measured']+=1
                    for key in ('lines','bytes','duplicates'):
                        totals[key]+=data.get(key,0)
            daily[node]=totals
        state['daily']=daily
    else:
        state['daily']=previous['daily']
    # Estimate only the runway of raw files during an archive outage, assuming
    # yesterday's write rate. Loki and unrelated disk users can shorten it.
    free=shutil.disk_usage(spool).free
    rows=list(state['daily'].values())
    volume=sum(r['bytes'] for r in rows)
    state['free_bytes']=free
    if volume and all(r['hours']==24 for r in rows):
        state['raw_runway_hours']=free*24//volume
    return state


def summary(data,lang='en'):
    ru=lang=='ru'
    def stamp(t):
        return dt.datetime.fromtimestamp(t,dt.timezone.utc).strftime('%d.%m %H:%M') if t else '—'
    lines=['Логирование · UTC' if ru else 'Log delivery · UTC',
           'Нода · за 10 мин · вход · метка · файл' if ru else 'Node · 10m · access · marker · file']
    for node,r in data['nodes'].items():
        lines.append(' · '.join([node,str(r['access'])]+[stamp(r.get(k)) for k in ('last_access','last_marker','last_write')]))
    lines.append(('Loki / архив · ' if ru else 'Loki / archive · ')+stamp(data['target']))
    for node,r in data['nodes'].items():
        lines.append(f"{node}  {r['loki']} / {r['verified']}")
    batch=data.get('batch',{})
    lines.append(('Архив' if ru else 'Archive')+f"  ✓ {batch.get('verified','—')}  × {batch.get('failed','—')}")
    lines.append(('В очереди' if ru else 'Pending')+f"  {data['pending']}")
    lines.append(('Пробелы' if ru else 'Gaps')+f"  {len(data['gaps'])}")
    if 'raw_runway_hours' in data:
        label='Запас под логи при остановке архива, ч' if ru else 'Raw log headroom if archiving stops, hours'
        lines.append(label+' · '+str(data['raw_runway_hours']))
    for name,row in data.get('metrics',{}).items():
        lines.append(name+' · '+str(row.get('buffer_size_bytes',0)//1024)+' KiB · '+str(row.get('sent_per_second','—'))+'/s')
    for key in data['issues']:
        lines.append(description(key,lang))
    return '\n'.join(lines)


def description(name,lang):
    node=name.partition('-')[2]
    choices=[
        ('loki-metrics','Cannot read Loki metrics','Нет метрик Loki'),
        ('loki-http5xx','Loki API returned 5xx','Ошибки 5xx у Loki'),
        ('loki-wal','Loki WAL write failure','Ошибка журнала WAL в Loki'),
        ('loki-discarded','Loki discarded samples','Loki отбросил записи'),
        ('loki-retention','Loki retention overdue','Очистка Loki задерживается'),
        ('pending','Old unverified segments','В очереди есть просроченные сегменты'),
        ('metrics','Vector metrics unavailable','Метрики Vector недоступны'),
        ('stalled-','No delivery from nonempty buffer, min','Буфер не пуст, отправки нет, мин'),
        ('buffer-','Vector buffer above 80%','Буфер Vector заполнен на 80% или больше'),
        ('component_errors','Vector sink errors','Ошибка выхода Vector'),
        ('component_discarded','Dropped events','Vector отбросил записи'),
        ('spool-','Loki active, no file writes for 10 min','В Loki есть трафик, файл не обновлялся 10 минут'),
        ('difference-','Archive count differs from Loki','Число строк архива отличается от Loki'),
        ('gaps','Hourly receipts missing or incomplete','Отсутствуют или неполны квитанции за час')]
    for prefix,en,ru in choices:
        if name.startswith(prefix):
            return (ru if lang=='ru' else en)+(' · '+node if '-' in name and not name.startswith('loki-') else '')
    return name
