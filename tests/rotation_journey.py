"""Run only on the disposable VM created by install_journey.sh."""
from pathlib import Path
import collections
import json
import shutil
import subprocess
import time
from urllib.parse import urlencode
from urllib.request import build_opener, ProxyHandler


log=Path('/var/log/remnanode/access.log')
spool=Path('/opt/logcollector/spool/journey')
opener=build_opener(ProxyHandler({}))
start=time.time_ns()-10**9


def send(data):
    with log.open('a') as f:
        f.writelines(row+'\n' for row in data)


def read_loki():
    params=urlencode(dict(query='{service="xray",node="journey",stream="access"} |= "rotation-test-"',
                          start=start,end=time.time_ns(),limit=5000))
    with opener.open('http://127.0.0.1:3100/loki/api/v1/query_range?'+params,timeout=5) as response:
        payload=json.load(response)
    assert payload['status']=='success'
    return collections.Counter(text for group in payload['data']['result'] for _,text in group['values'])


def wait(expected):
    for i in range(60):
        send(['progress-'+str(i)])
        time.sleep(1)
        file_rows=collections.Counter(line for f in spool.rglob('*.log') for line in f.read_text().splitlines()
                                      if line.startswith('rotation-test-'))
        groups={'loki':read_loki(),'spool':file_rows}
        if all(set(actual)==set(expected) for actual in groups.values()):
            break
    for name,rows in groups.items():
        missing=len(set(expected)-rows.keys())
        extra=sum(rows.values())-len(rows)
        print(name,'unique',len(rows),'missing',missing,'extra copies',extra,flush=True)
        if missing or rows.keys()-set(expected):
            raise RuntimeError(name+' did not deliver the complete sequence')


if __name__=='__main__':
    expected=[f'rotation-test-{n:04}' for n in range(200)]
    send(expected[:100])
    wait(expected[:100])
    subprocess.run(['docker','restart','--time','70','logship-vector'],check=True)
    time.sleep(3)
    subprocess.run(['docker','pause','logcollector-vector'],check=True)
    try:
        shutil.copyfile(log,log.with_name('access.log.1'))
        log.write_text('')
        time.sleep(2)
        send(expected[100:])
        time.sleep(3)
    finally:
        subprocess.run(['docker','unpause','logcollector-vector'],check=True)
    wait(expected)
