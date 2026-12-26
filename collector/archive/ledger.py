#!/usr/bin/env python3
"""Immutable segment receipts. Never log credentials, request URLs or object bodies."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote, urlsplit

def hashes(path):
    sha, md5, lines, size = hashlib.sha256(), hashlib.md5(usedforsecurity=False), 0, 0
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            sha.update(block)
            md5.update(block)
            size += len(block)
            lines += block.count(b'\n')
        lines += int(size > 0 and not last_byte(stream, size) == b'\n')
    return sha.hexdigest(), md5.digest(), lines, size


def last_byte(stream, size):
    stream.seek(size - 1)
    return stream.read(1)


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)
    if os.name == "nt":
        return
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class S3:
    def __init__(self):
        cfg = {k: v.strip() for k, v in (line.split('=', 1) for line in
               Path(os.environ['S3_ENV']).read_text().splitlines() if line.startswith('AWS_'))}
        user = cfg['AWS_ACCESS_KEY_ID'] + ':' + cfg['AWS_SECRET_ACCESS_KEY']
        self.region = cfg.get('AWS_DEFAULT_REGION') or os.environ['S3_REGION']
        endpoint = os.environ['S3_ENDPOINT'].rstrip('/')
        bucket = os.environ['S3_BUCKET']
        u = urlsplit(endpoint)
        if (u.scheme != 'https' or not u.hostname or u.username or u.query or u.fragment
                or not re.fullmatch(r'[A-Za-z0-9._-]+', bucket) or bucket in ('.','..')
                or not re.fullmatch(r'[A-Za-z0-9+/=_:.-]+', user)
                or not re.fullmatch(r'[\w-]+', self.region)):
            raise ValueError('unsupported S3 configuration')
        self.url = endpoint + '/' + bucket + '/'
        self.auth = ('user = "' + user + '"\n').encode()
        if 'AWS_SESSION_TOKEN' in cfg:
            token = cfg['AWS_SESSION_TOKEN']
            if not re.fullmatch(r'[A-Za-z0-9+/=_:.-]+', token):
                raise ValueError('bad session token')
            self.auth += ('header = "x-amz-security-token: ' + token + '"\n').encode()

    def request(self, key, src=None, sha=None, md5=None):
        cmd = ['curl', '-q', '-s', '--proto', '=https', '--connect-timeout', '6',
               '--max-time', '60', '-K', '-', '--aws-sigv4', 'aws:amz:'+self.region+':s3',
               '-w', '\n%{http_code}', '-o', os.devnull, '-D', '-']
        if src is None:
            cmd += ['-I']
        else:
            cmd += ['-T', str(src), '-H', 'If-None-Match: *', '-H', 'Expect:',
                    '-H', 'Content-MD5: '+base64.b64encode(md5).decode(),
                    '-H', 'x-amz-content-sha256: '+sha, '-H', 'x-amz-meta-sha256: '+sha]
        result = subprocess.run(cmd + [self.url + quote(key)], input=self.auth, capture_output=True)
        headers, _, status = result.stdout.decode('latin1').rpartition('\n')
        values = {k.lower(): v.strip() for k,v in (line.split(':',1)
                  for line in headers.splitlines() if ':' in line)}
        return int(status) if status.isdigit() and not result.returncode else 0, values

    def put(self, key, src, resume):
        sha, md5, _, size = hashes(src)
        for attempt in range(4):
            if attempt:
                time.sleep(2**attempt)
            status = None
            if not resume or attempt:
                status, _ = self.request(key, src, sha, md5)
            code, headers = self.request(key)
            if code == 200:
                etag = headers.get('etag','').strip('"')
                meta = headers.get('x-amz-meta-sha256')
                if (headers.get('content-length') != str(size)
                        or (meta != sha if meta else etag.lower() != md5.hex())):
                    raise ValueError('remote object differs')
                return {k: headers[k] for k in ('etag','x-amz-version-id','x-amz-object-lock-mode',
                        'x-amz-object-lock-retain-until-date') if k in headers}
            print(f'S3 attempt {attempt+1}, PUT {status}, HEAD {code}', file=sys.stderr)
            # A write-only bucket can return 403 for a missing object. A resumed
            # upload must still get one conditional PUT before treating it as fatal.
            if status in (400,401,403) or (status in (200,412) and code in (401,403)):
                raise PermissionError()
        raise TimeoutError()


def record(backend, root, source, artifact, key, digest):
    plain, _, lines, size = hashes(source)
    if plain != digest or not size:
        raise ValueError('changed or empty segment')
    encrypted, _, _, length = hashes(artifact)
    path = root/'receipts'/(key+'.json')
    receipt = dict(key=key, backend=backend, lines=lines, bytes=size, sha256=plain,
                   stored_bytes=length, stored_sha256=encrypted)
    # Keep only hashes, never raw lines. Bound RAM for unusually large segments.
    if size <= 16*1024*1024:
        with source.open('rb') as stream:
            seen=set()
            for line in stream:
                seen.add(hashlib.sha256(line).digest())
                if len(seen)>150000:
                    break
            else:
                receipt['duplicates']=lines-len(seen)
    pending = source.with_suffix('.receipt')
    if pending.exists():
        saved = json.loads(pending.read_bytes())
        if any(saved.get(k) != v for k,v in receipt.items()):
            raise ValueError('pending data changed')
        receipt = saved
    elif backend == 's3':
        s3 = S3()
        receipt['object'] = s3.put(key, artifact, False)
    if not pending.exists():
        receipt['verified_at'] = int(time.time())
        atomic(pending, (json.dumps(receipt, sort_keys=True)+'\n').encode())
    if backend == 's3':
        S3().put('raw/.receipts/'+key[4:]+'.json', pending, False)
    if hashes(source)[0] != digest:
        raise ValueError('changed after upload')
    atomic(path, pending.read_bytes())


def main():
    os.umask(0o077)
    backend, root, src, artifact, key, digest = sys.argv[1:]
    record(backend, Path(root), Path(src), Path(artifact), key, digest)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        sys.exit('Segment retained: '+type(exc).__name__)
