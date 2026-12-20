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
if [ "$MODE" = ags-auto ]; then DEFAULT_DIR="${HOME:-/root}/.hostmap/auto"
elif [ "$MODE" = ags ]; then DEFAULT_DIR="${HOME:-/root}/.hostmap/ags"
elif [ "$MODE" = follow ]; then DEFAULT_DIR="${HOME:-/root}/.hostmap"; else DEFAULT_DIR=/opt/hostmap; fi
DIR="${HOSTMAP_DIR:-$DEFAULT_DIR}"
[ "$MODE" = ags-auto ] || [ "$MODE" = ags ] || [ "$MODE" = follow ] || [ "$(id -u)" = 0 ] || { echo "hostmap: run as root, or install the follower: sh install.sh follow" >&2; exit 1; }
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
if [ "$MODE" = ags-auto ]; then
  shift
  umask 077
  private="$HOME/.config/ags-search"
  if [ ! -S "$private/broker.sock" ] && [ ! -x "$private/provider" ]; then
    echo "此账号未接入 AGS 授权服务。请在已配置的评测机上运行，无需输入 Token。" >&2
    exit 1
  fi
  python3 -I -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else "Python 3.10+ required")'
  mkdir -p "$DIR"
  build=$(mktemp -d "$DIR/setup.XXXXXX")
  fetch "$BASE/ags/ags_browser.py" "$build/ags_browser.py"
  fetch "$BASE/ags/ags_hosts.json" "$build/ags_hosts.json"
  py="$DIR/venv/bin/python"
  if ! "$py" -I -c 'from playwright.async_api import BrowserContext; assert hasattr(BrowserContext,"route_web_socket")' 2>/dev/null; then
    python3 -m venv "$DIR/venv"
    "$py" -m pip install -q --disable-pip-version-check 'playwright>=1.51,<2'
  fi
  if ! "$py" -I - "$build" <<'PY_CHECK'
import os,runpy,sys
from playwright.sync_api import sync_playwright
env=runpy.run_path(sys.argv[1]+"/ags_browser.py")
if not env["chrome_path"]():
    with sync_playwright() as pw:
        if not os.path.isfile(pw.chromium.executable_path):sys.exit(1)
PY_CHECK
  then "$py" -m playwright install chromium; fi
  mv "$build/ags_hosts.json" "$DIR/ags_hosts.json"
  mv "$build/ags_browser.py" "$DIR/ags_browser.py"
  rmdir "$build"
  cat > "$DIR/search" <<'PY_LAUNCH'
#!/bin/sh
set -eu
cd "$(dirname "$0")"
# Nexus Alpine shells need the Nix C++ runtime and Node path for Playwright.
if [ -x /nix/runtime/nix-env/bin/node ]; then
  export PLAYWRIGHT_NODEJS_PATH=/nix/runtime/nix-env/bin/node
  [ -f /nix/runtime/nix-env/etc/fonts/fonts.conf ] && export FONTCONFIG_FILE=/nix/runtime/nix-env/etc/fonts/fonts.conf
  for d in /nix/store/*-gcc-*-lib/lib; do
    if [ -f "$d/libstdc++.so.6" ]; then export LD_LIBRARY_PATH="$d${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"; break; fi
  done
fi
if [ "$(uname)" = Linux ] && [ -z "${DISPLAY:-}" ] && [ -z "${WAYLAND_DISPLAY:-}" ]; then
  exec ./venv/bin/python -I ./ags_browser.py --check "$@"
fi
exec ./venv/bin/python -I ./ags_browser.py "$@"
PY_LAUNCH
  chmod 700 "$DIR/search"
  echo "再次启动可直接运行 $DIR/search" >&2
  exec "$DIR/search" "$@"
fi
if [ "$MODE" = ags ]; then
  umask 077
  mkdir -p "$DIR"
  build=$(mktemp -d "$DIR/new.XXXXXX")
  for f in ags_client.py ags_transport.py ags_routes.py compat.py ags_hosts.json; do
    fetch "$BASE/ags/$f" "$build/$f"
  done
  fetch "$BASE/minica.py" "$build/minica.py"
  python3 -I - "$build" "$DIR" <<'END_INSTALL'
from pathlib import Path
import sys,zipfile,os,subprocess
src,dest = map(Path,sys.argv[1:])
pkg=src/"ags.pyz"
with zipfile.ZipFile(pkg,"w",compression=zipfile.ZIP_DEFLATED) as z:
    for f in sorted(src.iterdir()):
        if f.suffix in {".py",".json"}:
            z.writestr(zipfile.ZipInfo(f.name),f.read_bytes())
    z.writestr(zipfile.ZipInfo('__main__.py'),'import runpy; runpy.run_module("ags_client",run_name="__main__")')
subprocess.run([sys.executable, str(pkg), "--list"],check=True,stdout=subprocess.DEVNULL)
pkg.replace(dest/"ags.pyz")
for f in src.iterdir():
    f.unlink()
src.rmdir()
END_INSTALL
  echo "Installed $DIR/ags.pyz. Start with the private round pipe from your evaluator."
  exit 0
fi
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
