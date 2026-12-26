#!/usr/bin/env python3
"""Verify a complete archived UTC hour on a trusted host. Retain only aggregate results."""
import argparse
import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from investigate import NS, archive_index, iso, when
from restore import restore


def main():
    os.umask(0o077)
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--receipts',required=True,type=Path,help='directory containing raw/')
    parser.add_argument('--node',required=True)
    parser.add_argument('--hour',help='ISO 8601 UTC hour, default 48 hours ago')
    src=parser.add_mutually_exclusive_group(required=True)
    src.add_argument('--store',type=Path)
    src.add_argument('--bucket')
    parser.add_argument('--endpoint')
    parser.add_argument('--identity',type=Path)
    parser.add_argument('--work',type=Path,required=True,help='private scratch space')
    args=parser.parse_args()
    now=int(datetime.now(timezone.utc).timestamp())*NS
    step=3600*NS
    start=when(args.hour,now) if args.hour else (now//step-48)*step
    if start%step or not 0<start<=now-step or ',' in args.node:
        parser.error('specify one node and a completed hour')
    prefix,keys=next(archive_index(args.receipts,start,start+step,args.node,args.node,True))
    if not keys:
        sys.exit('No receipts for '+prefix)
    with tempfile.TemporaryDirectory(dir=args.work) as temp:
        dest=Path(temp)
        lines=0
        for key in keys:
            receipt=json.loads((args.receipts/(key+'.json')).read_bytes())
            restore(receipt,args.store,dest,args.identity,args.bucket,args.endpoint)
            lines+=receipt['lines']
        out=dest/'sample.tsv'
        subprocess.run([sys.executable,str(Path(__file__).with_name('investigate.py')),
                        '--offline','--archive',str(dest),'--node',args.node,
                        '--from',iso(start),'--to',iso(start+step),'--out',str(out)],check=True)
        with out.open(encoding='utf8') as stream:
            matches=sum(r['classification'] in ('identified','no_id') for r in csv.DictReader(stream,delimiter='\t'))
        if not matches:
            sys.exit('Integrity verified, but no searchable access events. Inspect the selected hour.')
        print(json.dumps(dict(hour=prefix,segments=len(keys),lines=lines,access_matches=matches)))


if __name__=='__main__':
    main()
