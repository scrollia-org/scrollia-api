#!/usr/bin/env bash
# One-time setup of the view-only Monero wallet the donation watcher reads.
# Interactive (asks for the key, hidden):
#   ssh -t scrollia-server sudo bash /opt/scrollia-api/donations/monero-setup.sh
# Or with the key in a file (mode 600), which is deleted afterwards:
#   sudo bash /opt/scrollia-api/donations/monero-setup.sh /path/to/viewkey
# Only the secret VIEW key: never the spend key or the seed.
set -euo pipefail

VERSION=v0.18.5.5
TARBALL="monero-linux-x64-$VERSION.tar.bz2"
# hashes.txt signed by binaryFate (81AC 591F E9C4 B65C 5806 AFC3 F0AF 4D46 2A0B DF92),
# verified 2026-12-07 (infra/tools/README.md).
SHA256=143522112e46ff2a878e96986302da732fa51a34411e4a3a75e75c3775f82978
PRIMARY=46XyUFsmtwkAzhkHTgHk4gEgKe7QtEekgcVmnMrMcTPEVp4yibg82XJbFa7DpR7PDVL2eRyKXtMhcModbjPNUXNQUsuJtLk
SUBADDRESS_1=8C7WbaeNzHg8kxfCvYuY7U8e7SS6tnxQt3dYMx86wCB3HgwYcn66itxRvnNsbJz7UyhUQT14Bg8SyG3MbajuoXCc9pRDmWV
RESTORE_HEIGHT=3821600   # one day before the wallet was created (2026-12-07)
DIR=/var/lib/scrollia/monero
PORT=18084               # temporary RPC used only while creating the wallet

[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
for cmd in curl tar sha256sum python3; do command -v "$cmd" >/dev/null || { echo "missing $cmd"; exit 1; }; done

if [ ! -x /opt/monero/monero-wallet-rpc ]; then
  echo "==> download and verify $TARBALL"
  tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
  curl -fL --proto '=https' -o "$tmp/$TARBALL" "https://downloads.getmonero.org/cli/$TARBALL"
  echo "$SHA256  $tmp/$TARBALL" | sha256sum -c -
  tar -xjf "$tmp/$TARBALL" -C "$tmp"
  install -D -m 755 "$tmp"/monero-*/monero-wallet-rpc /opt/monero/monero-wallet-rpc
fi
/opt/monero/monero-wallet-rpc --version

if [ -e "$DIR/scrollia-view" ]; then
  echo "$DIR/scrollia-view already exists; delete it first to recreate"; exit 1
fi
id scrollia-app >/dev/null 2>&1 || useradd --system --user-group --home-dir /var/lib/scrollia --no-create-home --shell /usr/sbin/nologin scrollia-app
install -d -m 750 -o scrollia-app -g scrollia-app /var/lib/scrollia
install -d -m 700 -o scrollia-app -g scrollia-app "$DIR"

if [ -n "${1:-}" ]; then
  VIEWKEY=$(tr -d ' \n\r' < "$1"); shred -u "$1" 2>/dev/null || rm -f "$1"
else
  read -rsp "Secret view key (64 hex characters, from KeePass «Scrollia · Monero»): " VIEWKEY; echo
fi
[[ "$VIEWKEY" =~ ^[0-9a-fA-F]{64}$ ]] || { echo "not a 64-character hex key"; exit 1; }

umask 077
python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > "$DIR/password"
chown scrollia-app:scrollia-app "$DIR/password"
PASSWORD=$(cat "$DIR/password")

echo "==> create the view-only wallet"
sudo -u scrollia-app /opt/monero/monero-wallet-rpc --wallet-dir "$DIR" --offline \
  --rpc-bind-ip 127.0.0.1 --rpc-bind-port "$PORT" --disable-rpc-login --non-interactive \
  --log-file "$DIR/setup.log" >/dev/null 2>&1 &
RPC_PID=$!
rpc() {  # body on stdin: printf is a builtin, so the key never shows up in ps
  curl -fsS --data @- -H 'content-type: application/json' "http://127.0.0.1:$PORT/json_rpc"
}
for _ in $(seq 30); do curl -fsS "http://127.0.0.1:$PORT/json_rpc" -o /dev/null -d '{}' 2>/dev/null && break; sleep 1; done

printf '{"jsonrpc":"2.0","id":0,"method":"generate_from_keys","params":{"restore_height":%d,"filename":"scrollia-view","address":"%s","viewkey":"%s","password":"%s","autosave_current":true}}' \
  "$RESTORE_HEIGHT" "$PRIMARY" "$VIEWKEY" "$PASSWORD" | rpc | grep -q '"address"' \
  || { echo "generate_from_keys failed (see $DIR/setup.log)"; kill "$RPC_PID"; exit 1; }
unset VIEWKEY

# Subaddresses derive from the view key: if index 1 matches the published one, the key is right.
derived=$(printf '{"jsonrpc":"2.0","id":0,"method":"create_address","params":{"account_index":0,"label":"Scrollia web"}}' \
  | rpc | python3 -c 'import sys, json; print(json.load(sys.stdin)["result"]["address"])')
printf '{"jsonrpc":"2.0","id":0,"method":"store"}' | rpc >/dev/null
printf '{"jsonrpc":"2.0","id":0,"method":"stop_wallet"}' | rpc >/dev/null || true
wait "$RPC_PID" 2>/dev/null || true
rm -f "$DIR/setup.log"
if [ "$derived" != "$SUBADDRESS_1" ]; then
  echo "WRONG KEY: subaddress 1 is $derived, expected $SUBADDRESS_1"
  rm -f "$DIR/scrollia-view" "$DIR/scrollia-view.keys"; exit 1
fi
echo "OK: the view key derives the published subaddress 1"

echo "==> start scrollia-monero-wallet"
install -m 644 /opt/scrollia-api/donations/scrollia-monero-wallet.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now scrollia-monero-wallet
sleep 15
printf '{"jsonrpc":"2.0","id":0,"method":"get_height"}' \
  | curl -fsS -m 10 --data @- -H 'content-type: application/json' http://127.0.0.1:18083/json_rpc \
  || echo "(the wallet RPC does not answer during its first sync; that is expected)"; echo
cat <<EOF

Done. The wallet syncs from block $RESTORE_HEIGHT through a public node (a few minutes).
Next, on the workstation:
  1. set "enabled": true for monero in repos/scrollia-api/donations/assets.json
  2. ./scripts/deploy-prod.sh
EOF
