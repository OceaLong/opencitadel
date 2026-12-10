#!/usr/bin/env bash
# Regenerate the RFC 3161 fixtures used by the anchor adapter and offline
# verifier tests (run from anywhere; needs openssl >= 3 and the api venv with
# the `anchor` extra).
#
#   tsa-root.pem    test root CA that issued the TSA certificate
#   other-root.pem  unrelated root (wrong-trust-anchor tests)
#   manifest.json   manifest.json of the anchored fixture package (evidence_fixture.py)
#   receipt.tsr     DER TimeStampResp over sha256(manifest.json); the request is
#                   built by api/app/infrastructure/adapters/anchor_adapters.py
#
# Private keys stay in a temporary directory and are discarded.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../../../.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

cat >"$WORK/tsa.cnf" <<'EOF'
[ tsa ]
default_tsa = tsa_config
[ tsa_config ]
serial = $ENV::WORK/serial
crypto_device = builtin
signer_digest = sha256
default_policy = 1.3.6.1.4.1.55555.1
digests = sha256
accuracy = secs:1
ordering = no
tsa_name = no
ess_cert_id_chain = no
ess_cert_id_alg = sha256
[ tsa_ext ]
basicConstraints = critical,CA:false
keyUsage = critical,digitalSignature
extendedKeyUsage = critical,timeStamping
[ ca_ext ]
basicConstraints = critical,CA:true
keyUsage = critical,keyCertSign,cRLSign
EOF
export WORK
echo 01 >"$WORK/serial"

make_root() {
  openssl req -x509 -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
    -keyout "$WORK/$1.key" -out "$WORK/$1.pem" -days 36500 -subj "/CN=$2" \
    -config "$WORK/tsa.cnf" -extensions ca_ext 2>/dev/null
}
make_root root "OpenCitadel Test TSA Root"
make_root other "Unrelated Test Root"

openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
  -keyout "$WORK/tsa.key" -out "$WORK/tsa.csr" -subj "/CN=OpenCitadel Test TSA" 2>/dev/null
openssl x509 -req -in "$WORK/tsa.csr" -CA "$WORK/root.pem" -CAkey "$WORK/root.key" \
  -set_serial 4242 -days 36500 -extfile "$WORK/tsa.cnf" -extensions tsa_ext \
  -out "$WORK/tsa.pem" 2>/dev/null

cd "$ROOT/api"
uv run python - "$HERE" "$WORK/request.tsq" <<'EOF'
import hashlib, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).parents[1]))
from evidence_fixture import anchored_manifest
from app.infrastructure.adapters.anchor_adapters import build_timestamp_request
manifest = anchored_manifest()
Path(sys.argv[1], "manifest.json").write_bytes(manifest)
Path(sys.argv[2]).write_bytes(
    build_timestamp_request(hashlib.sha256(manifest).digest(), nonce=0x0123456789ABCDEF)
)
EOF

openssl ts -reply -config "$WORK/tsa.cnf" -queryfile "$WORK/request.tsq" \
  -signer "$WORK/tsa.pem" -inkey "$WORK/tsa.key" -chain "$WORK/root.pem" \
  -out "$HERE/receipt.tsr" 2>/dev/null
cp "$WORK/root.pem" "$HERE/tsa-root.pem"
cp "$WORK/other.pem" "$HERE/other-root.pem"
openssl ts -verify -in "$HERE/receipt.tsr" -queryfile "$WORK/request.tsq" \
  -CAfile "$HERE/tsa-root.pem" -untrusted "$WORK/tsa.pem"
