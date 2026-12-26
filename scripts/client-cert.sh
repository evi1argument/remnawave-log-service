#!/usr/bin/env bash
# Run only on the agent. Do not copy key.pem to the collector.
set -euo pipefail
umask 077
dir="${1:-/opt/logship/identity}"
name="${2:?node name required}"
[[ "$name" =~ ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$ ]] || exit 1
mkdir -m 700 -- "$dir"
openssl req -new -x509 -nodes -days 730 -newkey rsa:3072 \
  -keyout "$dir/key.pem" -out "$dir/cert.pem" -subj "/CN=$name" \
  -addext 'basicConstraints=critical,CA:FALSE' \
  -addext 'extendedKeyUsage=clientAuth' -addext 'keyUsage=critical,digitalSignature'
openssl verify -purpose sslclient -CAfile "$dir/cert.pem" "$dir/cert.pem"
