#!/usr/bin/env python3
"""Build a staged Vector configuration. One pinned client per input, never trust its node field."""
import argparse
import copy
import ipaddress
import json
from pathlib import Path
import re
import yaml


def listener(config, peers, transitional=False):
    base=config['sources'].pop('nodes')
    check=config['transforms']['checked_nodes']
    check['inputs']=[]
    used=set()
    if not peers:
        raise ValueError('empty peer list')
    for index,(name,peer) in enumerate(sorted(peers.items())):
        port=peer['port']
        if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}',name)
                or type(port)!=int or not 6101<=port<=6199 or port in used):
            raise ValueError('invalid peer or duplicate port')
        ipaddress.IPv4Address(peer['ip'])
        used.add(port)
        src='listener_'+str(port)
        pin='verified_'+str(port)
        inp=copy.deepcopy(base)
        inp['address']='0.0.0.0:'+str(port)
        inp['tls'].update(enabled=True,verify_certificate=True,ca_file='/tls/peer-'+name+'.pem')
        config['sources'][src]=inp
        config['transforms'][pin]=dict(type='remap',inputs=[src],source='.node = '+json.dumps(name))
        check['inputs'].append(pin)
    if transitional:
        config['sources']['nodes']=base
        check['inputs'].append('nodes')
    return config


def agent(config, port):
    if not 6101<=port<=6199:
        raise ValueError('invalid port')
    dst=config['sinks']['to_collector']
    dst['address']=dst['address'].rsplit(':',1)[0]+':'+str(port)
    dst['tls'].update(crt_file='/identity/cert.pem',key_file='/identity/key.pem',
                      enabled=True,verify_certificate=True,verify_hostname=True)
    return config


def rotation(cfg):
    for src in cfg['sources'].values():
        if src['type']=='file':
            for name in list(src['include']):
                if name.endswith('.log') and name+'.1' not in src['include']:
                    src['include'].append(name+'.1')
    for key in ('local_meta','meta'):
        if key in cfg['transforms']:
            t=cfg['transforms'][key]
            t['source']=t['source'].replace('file = string!(.file)\n',
                "file = replace(string!(.file), r'\\.1$', \"\")\n")
    cfg['sources']['internal_metrics']={'type':'internal_metrics','scrape_interval_secs':30}
    cfg['sinks']['local_metrics']=dict(type='prometheus_exporter',inputs=['internal_metrics'],
                                      address='127.0.0.1:9598')
    return cfg


def firewall(peers):
    # Before Docker DNAT. Never modify unrelated rules or the SSH listener.
    rows=['table inet log_service_peers {',' chain input_ports {',
          '  type filter hook prerouting priority -110; policy accept;']
    for spec in peers.values():
        ip=ipaddress.IPv4Address(spec['ip'])
        port=int(spec['port'])
        rows.append(f'  fib daddr type local tcp dport {port} ip saddr != {ip} drop')
        rows.append(f'  fib daddr type local meta nfproto ipv6 tcp dport {port} drop')
    return '\n'.join(rows+[' }','}',''])


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source',type=Path)
    parser.add_argument('compose',type=Path)
    parser.add_argument('output',type=Path)
    role=parser.add_mutually_exclusive_group(required=True)
    role.add_argument('--peers',type=Path)
    role.add_argument('--port',type=int)
    parser.add_argument('--transitional',action='store_true')
    a=parser.parse_args()
    cfg=rotation(yaml.safe_load(a.source.read_text()))
    docker=yaml.safe_load(a.compose.read_text())
    v=docker['services']['vector']
    a.output.mkdir(mode=0o700,parents=True,exist_ok=True)
    if a.peers:
        peers=json.loads(a.peers.read_bytes())
        cfg=listener(cfg,peers,a.transitional)
        if not a.transitional:
            v['ports']=[]
        v['ports'].extend('0.0.0.0:{0}:{0}'.format(p['port']) for p in peers.values())
        (a.output/'peers.nft').write_text(firewall(peers))
    else:
        cfg=agent(cfg,a.port)
        if './identity:/identity:ro' not in v['volumes']:
            v['volumes'].append('./identity:/identity:ro')
    for name,obj in [('vector.yaml',cfg),('docker-compose.yml',docker)]:
        (a.output/name).write_text(yaml.safe_dump(obj,sort_keys=False,allow_unicode=True))


if __name__=='__main__':
    main()
