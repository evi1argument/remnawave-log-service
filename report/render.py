#!/usr/bin/env python3
"""Regenerate a provisioned dashboard in place, optionally using local bridge history."""
import json
import ipaddress
from pathlib import Path
import re
import sys
from investigate import PAT


def bridge_template(rules):
    result = []
    for rule in rules:
        address = str(ipaddress.ip_address(rule['ip']))
        name = rule['name']
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,48}',name):
            raise ValueError('invalid bridge alias')
        # Historical lookups with time intervals are resolved by the exporter.
        if 'since' in rule or 'until' in rule:
            continue
        if ':' in address:
            address = '['+address+']'
        result.append('{{' + ('else ' if result else '') + 'if eq .source_ip "' + address + '"}}'+name)
    return ''.join(result)+'{{else}}—{{end}}' if result else '—'


def render(d, rules):
    d['version']=d.get('version',0)+1
    d['title']='Журнал соединений' if 'evidence' not in d['uid'] else 'Проверка соединений'
    for v in d['templating']['list']:
        if v['name']=='node':
            v['label']='Нода'
        else:
            v['label']={'tid':'ID','client_ip':'Источник на входе','domain':'Назначение'}[v['name']]
            v.update(query='.*',current={'text':'.*','value':'.*'})
    header,table,raw=d['panels'][:3]
    header['title']='Поиск за период · UTC'
    header['options']['content']=(
        'Оставьте .* для всех значений. Адрес на входе может принадлежать мосту или NAT. '
        'По нему нельзя определить устройство. Для истории адресов используйте TSV. '
        'В таблице до 5 000 строк. Если счётчик больше, сузьте период или выгрузите отчёт. '
        'Нижняя панель показывает исходные строки по ноде без фильтра по пользователю.')
    base='{service="xray",stream="access",node=~"$node"}'
    parsed=base+' |= " accepted " | regexp '+json.dumps(PAT)+(
        ' | source_ip!="" | tid=~"$tid" | source_ip=~"$client_ip" | dest=~"$domain"')
    table['title']='Соединения · до 5 000 строк'
    fields = ['node','source_ip','bridge','tid','proto','dest','dport','inbound','outbound','event_utc']
    row = '{ '+', '.join('"'+key+'": {{printf "%q" (default "" .'+key+')}}' for key in fields)+' }'
    clock = r'^(?P<event_utc>[0-9/]{10} [0-9:.]+)'
    expression = (parsed+' | regexp '+json.dumps(clock)+' | label_format bridge='
                  +json.dumps(bridge_template(rules),ensure_ascii=False)+' | line_format '+json.dumps(row))
    table['targets'][0].update(expr=expression,maxLines=5000)
    names={'event_utc':'Xray UTC','Time':'Время Vector','node':'Выход','source_ip':'Источник','bridge':'Мост*',
           'tid':'ID','proto':'Протокол','dest':'Назначение','dport':'Порт','inbound':'Вход','outbound':'Маршрут'}
    table['transformations']=[
        {'id':'extractFields','options':{'source':'Line','format':'json','keepTime':True,'replace':False}},
        {'id':'organize','options':{'includeByName':{k:True for k in names},
                                   'indexByName':{k:i for i,k in enumerate(names)},'renameByName':names}}]
    raw['title']='Исходный журнал ноды · включая отказы и неизвестный формат'
    raw['targets'][0].update(expr=base,maxLines=5000)
    for panel,y in [(table,9),(raw,23)]:
        panel['gridPos']['y']=y
    stats=[]
    for i,(label,expression) in enumerate([
        ('Найдено',parsed+' | keep node'),
        ('Без ID · вся нода',base+' |= " accepted " != "email:"'),
        ('Не разобрано · вся нода',base+' |= " accepted " !~ '+json.dumps(PAT)),
        ('Отказы · вся нода',base+' |= " rejected "')]):
        stats.append(dict(id=10+i,title=label,type='stat',datasource=table['datasource'],
            gridPos=dict(w=6,h=4,x=i*6,y=5),
            targets=[dict(refId='A',queryType='instant',expr='sum(count_over_time('+expression+' [$__range])) or vector(0)')],
            options=dict(colorMode='none',graphMode='none',textMode='value')))
    d['panels']=[header,table,raw]+stats
    return d


if __name__=='__main__':
    target=Path(sys.argv[1])
    rules=json.loads(Path(sys.argv[2]).read_text()) if len(sys.argv)>2 else []
    target.write_text(json.dumps(render(json.loads(target.read_text(encoding='utf8')),rules),
                                 ensure_ascii=False,indent=2)+'\n',encoding='utf8')
