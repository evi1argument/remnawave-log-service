#!/usr/bin/env python3
"""Verify local or versioned S3 objects against trusted uploader receipts."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


def sha(path):
    digest=hashlib.sha256()
    with path.open('rb') as src:
        for chunk in iter(lambda:src.read(1024*1024),b''):
            digest.update(chunk)
    return digest.hexdigest()


def restore(receipt, store, dest, identity=None, bucket=None, endpoint=None, check=False):
    key=receipt['key']
    if not re.fullmatch(r'raw/[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}/\d{4}/\d\d/\d\d/\d\d(?:\.segment\.[A-Za-z0-9]{8}\.[0-9a-f]{64})?\.log(?:\.age)?',key):
        raise ValueError('unsupported segment name')
    if '.segment.' in key and key.split('.segment.')[1].split('.')[1]!=receipt['sha256']:
        raise ValueError('digest in object name does not match receipt')
    target=dest/key.removesuffix('.age')
    if dest.resolve() not in target.resolve().parents:
        raise ValueError('invalid output')
    target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        tmp=Path(temp)
        if store:
            src=store/key
            if store.resolve() not in src.resolve().parents:
                raise ValueError('invalid source')
        else:
            src=tmp/'download'
            args=['aws','s3api','get-object','--bucket',bucket,'--key',key]
            if endpoint:
                if not endpoint.startswith('https://'):
                    raise ValueError('HTTPS required')
                args+=['--endpoint-url',endpoint]
            version=receipt.get('object',{}).get('x-amz-version-id')
            if version:
                args+=['--version-id',version]
            subprocess.run(args+[str(src)],check=True,stdout=subprocess.DEVNULL)
        if src.stat().st_size!=receipt['stored_bytes'] or sha(src)!=receipt['stored_sha256']:
            raise ValueError('stored segment failed integrity check')
        plain=tmp/'plain'
        if key.endswith('.age'):
            if not identity:
                raise ValueError('offline identity required')
            subprocess.run(['age','-d','-i',str(identity),'-o',str(plain),str(src)],check=True)
        else:
            import shutil
            shutil.copyfile(src,plain)
        with plain.open('rb') as stream:
            if (plain.stat().st_size!=receipt['bytes'] or sha(plain)!=receipt['sha256']
                    or sum(1 for _ in stream)!=receipt['lines']):
                raise ValueError('restored segment failed integrity check')
        if not check:
            os.chmod(plain,0o600)
            os.link(plain,target)


if __name__=='__main__':
    os.umask(0o077)
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('receipts',nargs='+',type=Path)
    src=ap.add_mutually_exclusive_group(required=True)
    src.add_argument('--store',type=Path)
    src.add_argument('--bucket')
    ap.add_argument('--endpoint')
    ap.add_argument('--identity',type=Path)
    ap.add_argument('--dest',required=True,type=Path)
    ap.add_argument('--check-only',action='store_true')
    a=ap.parse_args()
    for path in a.receipts:
        restore(json.loads(path.read_bytes()),a.store,a.dest,a.identity,a.bucket,a.endpoint,a.check_only)
    print('Verified segments:',len(a.receipts))
