#!/usr/bin/env bash
# Isolated TLS handshake, identity binding and rotation test; no public ports.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
img="${VECTOR_IMAGE:-$(docker compose -f node/docker-compose.yml config --images)}"
work="$(mktemp -d /var/tmp/identity-test.XXXXXX)"
tag="log-identity-${work##*.}"
cleanup(){
  docker unpause "$tag" >/dev/null 2>&1 || true
  docker rm -vf "$tag-agent" "$tag" >/dev/null 2>&1 || true
  rm -rf -- "$work"
}
trap cleanup EXIT
mkdir "$work"/{tls,logs,spool}
bash scripts/gen-tls.sh "$work/tls" 2>/dev/null
for id in demo stranger; do
  bash scripts/client-cert.sh "$work/$id" "$id" 2>/dev/null
done
cp "$work/demo/cert.pem" "$work/tls/peer-demo.pem"
export work PYTHONDONTWRITEBYTECODE=1
python3 - <<'PY'
from scripts.identity import agent,listener,rotation
import yaml,os,pathlib
p=pathlib.Path(os.environ['work'])
c=rotation(yaml.safe_load(open('collector/vector/vector.aggregator.yaml')))
c=listener(c,{'demo':{'ip':'192.0.2.1','port':6101}})
c['sinks'].pop('loki')
c['sinks']['events']={'inputs':['loki_meta'],'type':'blackhole'}
c['sinks']['spool']['idle_timeout_secs']=1
(p/'collector.yaml').write_text(yaml.safe_dump(c))
a=agent(rotation(yaml.safe_load(open('node/vector/vector.agent.yaml'))),6101)
a['sinks']['to_collector']['address']='127.0.0.1:6101'
a['sinks']['local_metrics']['address']='127.0.0.1:9599'
(p/'agent.yaml').write_text(yaml.safe_dump(a).replace('__NODE_NAME__','spoofed'))
PY
opts=(--memory=128m --cpus=0.45 --user 0 -v /vector-data -v "$work/tls:/tls:ro")
docker run -d --name "$tag" --network none "${opts[@]}" \
  -v "$work/spool:/spool" -v "$work/collector.yaml:/etc/vector/vector.yaml:ro" "$img" >/dev/null
cp "$work/tls/cert.pem" "$work/tls/collector.crt"
sleep 3
pid=$(docker inspect -f '{{.State.Pid}}' "$tag")
if [ "$pid" = 0 ]; then docker logs "$tag" 2>&1 |tail -15; exit 1; fi
# Use TLS 1.2 so the handshake itself reports a rejected client.
handshake(){
 nsenter -t "$pid" -n openssl s_client -connect 127.0.0.1:6101 -alpn h2 -tls1_2 \
   -verify_return_error -CAfile "$work/tls/cert.pem" "$@" </dev/null >/dev/null 2>&1
}
if handshake || handshake -cert "$work/stranger/cert.pem" -key "$work/stranger/key.pem"; then
 echo "untrusted client accepted"; exit 1
fi
handshake -cert "$work/demo/cert.pem" -key "$work/demo/key.pem"
docker run -d --name "$tag-agent" --network "container:$tag" "${opts[@]}" \
  -v "$work/logs:/var/log/remnanode:ro" -v "$work/demo:/identity:ro" \
  -v "$work/agent.yaml:/etc/vector/vector.yaml:ro" "$img" >/dev/null
verify(){
 for i in $(seq 1 40); do
  if grep -qR -F "$1" "$work/spool/demo" 2>/dev/null; then return; fi
  # The disk reader may retain the tail of an idle stream until its next write.
  printf 'probe-%s-%d\n' "$1" "$i" >>"$work/logs/access.log"
  sleep 1
 done
 echo "Timed out waiting for $1" >&2
 for n in "$tag" "$tag-agent"; do
   docker logs --tail 16 "$n"
 done
 for port in 9598 9599; do
   nsenter -t "$pid" -n curl -fsS "http://127.0.0.1:$port/metrics" |
     grep -E '^vector_(component_(received|sent)_events_total|buffer_size_bytes)' || true
 done
 exit 1
}
produce(){
  for i in $(seq 1 10); do
    seq -f "test-$1-%04g" "$((i*10-9))" "$((i*10))" >>"$work/logs/access.log"
    sleep 0.5
  done
}
sleep 3
produce before
verify test-before-0100
docker pause "$tag" >/dev/null
cp "$work/logs/access.log" "$work/logs/access.log.1"
: >"$work/logs/access.log"
sleep 2
produce after
docker unpause "$tag" >/dev/null
# Keep the stream live while the queue drains.
verify test-after-0100
test ! -d "$work/spool/spoofed"
for side in before after; do seq -f "test-$side-%04g" 100; done | sort > "$work/expected"
grep -h "^test-" "$work"/spool/demo/*/*/*/*.log | sort -u | cmp - "$work/expected"
wc -l "$work"/spool/demo/*/*/*/*.log
echo "Trusted peer, rejected missing/wrong cert, bound label, all 200 sequence numbers present"
