#!/bin/sh
# hostmap: open the web_replica replica sites under their source addresses in this evaluation sandbox.
#   curl -fsSL https://raw.githubusercontent.com/huia711/hostmap/main/install.sh | sh
# Needs root and python3 (Alpine: apk add python3; Debian/Ubuntu: apt-get install -y python3; installed if missing).
set -eu
BASE="${HOSTMAP_BASE:-https://raw.githubusercontent.com/huia711/hostmap/main}"
DIR="${HOSTMAP_DIR:-/opt/hostmap}"
[ "$(id -u)" = 0 ] || { echo "hostmap: run as root" >&2; exit 1; }
if ! command -v python3 >/dev/null 2>&1; then
  if command -v apk >/dev/null 2>&1; then apk add --no-cache python3 >/dev/null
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
for f in hostmap.py relay.py minica.py; do fetch "$BASE/$f" "$DIR/$f"; done
chmod 700 "$DIR"
exec python3 "$DIR/hostmap.py" up "$@"
