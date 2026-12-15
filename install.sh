#!/bin/sh
# hostmap: open the web_replica replica sites under their source addresses in this evaluation sandbox.
#   curl -fsSL https://raw.githubusercontent.com/huia711/hostmap/main/install.sh | sh
# Needs root and python3 (Alpine: apk add python3; Debian/Ubuntu: apt-get install -y python3; installed if missing).
#
# Without root, install the address follower instead: the sites keep their sandbox addresses, and this program
# follows them when a site moves, under fixed local addresses http://127.0.0.1:8899/go/<slug>.
#   curl -fsSL https://raw.githubusercontent.com/huia711/hostmap/main/install.sh | sh -s follow
set -eu
BASE="${HOSTMAP_BASE:-https://raw.githubusercontent.com/huia711/hostmap/main}"
MODE="${1:-up}"
if [ "$MODE" = follow ]; then DEFAULT_DIR="${HOME:-/root}/.hostmap"; else DEFAULT_DIR=/opt/hostmap; fi
DIR="${HOSTMAP_DIR:-$DEFAULT_DIR}"
[ "$MODE" = follow ] || [ "$(id -u)" = 0 ] || { echo "hostmap: run as root, or install the follower: sh install.sh follow" >&2; exit 1; }
if ! command -v python3 >/dev/null 2>&1; then
  if [ "$(id -u)" != 0 ]; then echo "hostmap: install python3 first" >&2; exit 1
  elif command -v apk >/dev/null 2>&1; then apk add --no-cache python3 >/dev/null
  elif command -v apt-get >/dev/null 2>&1; then apt-get update -qq >/dev/null && apt-get install -y -qq python3 >/dev/null
  elif command -v dnf >/dev/null 2>&1; then dnf install -y -q python3 >/dev/null
  elif command -v yum >/dev/null 2>&1; then yum install -y -q python3 >/dev/null
  else echo "hostmap: install python3 first" >&2; exit 1; fi
fi
fetch() {
  if command -v curl >/dev/null 2>&1; then curl -fsSL "$1" -o "$2"
  elif command -v wget >/dev/null 2>&1; then wget -q "$1" -O "$2"
  else python3 -c 'import sys,urllib.request;open(sys.argv[2],"wb").write(urllib.request.urlopen(sys.argv[1],timeout=30).read())' "$1" "$2"; fi
}
mkdir -p "$DIR"
if [ "$MODE" = follow ]; then
  shift
  fetch "$BASE/hostmap.py" "$DIR/hostmap.py"   # follow mode uses no certificate and no relay
  chmod 700 "$DIR"
  exec python3 "$DIR/hostmap.py" follow "$@"
fi
for f in hostmap.py relay.py minica.py; do fetch "$BASE/$f" "$DIR/$f"; done
chmod 700 "$DIR"
exec python3 "$DIR/hostmap.py" up "$@"
