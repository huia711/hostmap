#!/usr/bin/env python3
"""hostmap: open the web_replica replica sites under their source addresses (https://www.zhihu.com/ ...) in an
evaluation sandbox. Standard library only (Python 3.8+), run as root.

    python3 hostmap.py up [--directory URL]    read the site directory, make a local root and certificate here,
                                               point the source hosts at a relay on 127.0.0.1:80/443, trust the root
    python3 hostmap.py round --episode E [--scope S] [--flags SITE=a.b ...]
                                               the round the relay adds to every request (pages never see it); the
                                               same as GET http://127.0.0.1/__hostmap/round?episode=E&scope=S.
                                               Optional: without it the sandbox keeps one episode of its own
                                               (box-<random>, see status), enough for plain browsing.
    python3 hostmap.py check                   each site's entry page through the relay
    python3 hostmap.py follow [--port 8899]    no root: keep reading the directory in the background and
                                               serve one address per site that never changes,
                                               http://127.0.0.1:8899/go/<slug> -> the site's sandbox now
    python3 hostmap.py status / down

The directory (DIRECTORY below) lists every site's hosts and the gateway address of its current sandbox. It is
published again whenever a site moves; the relay reads it every minute and follows. The root key is made here and
never leaves this machine.

Trust: the root goes into the system CA bundle (curl, Python, most tools), Chromium / Chrome enterprise policy
(CACertificates under /etc/chromium and /etc/opt/chrome: no launch flag), the NSS store when certutil exists, and
NODE_EXTRA_CA_CERTS in env.sh. A browser that reads none of these can be started with the flag `up` prints.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import time
import threading
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
DIRECTORY = os.environ.get("HOSTMAP_DIRECTORY", "https://raw.githubusercontent.com/huia711/hostmap/main/directory.json")
WITH_PROXY = urllib.request.build_opener()
MARK = ("# hostmap begin", "# hostmap end")
BUNDLES = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt", "/etc/ssl/cert.pem")
NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def block(path: str, lines: list[str]) -> bool:
    """Replace our marked block in PATH in place (/etc/hosts is often a single-file mount that cannot be renamed)."""
    if not os.path.exists(path) and not lines:
        return False
    old = open(path).read() if os.path.exists(path) else ""
    keep = re.sub(re.escape(MARK[0]) + r".*?" + re.escape(MARK[1]) + r"\n?", "", old, flags=re.S)
    if keep and not keep.endswith("\n"):
        keep += "\n"
    new = keep + (MARK[0] + "\n" + "".join(l + "\n" for l in lines) + MARK[1] + "\n" if lines else "")
    if new == old:
        return False
    with open(path, "r+" if os.path.exists(path) else "w") as f:
        f.seek(0)
        f.write(new)
        f.truncate()
    return True


def cfg_path() -> Path:
    return HERE / "hostmap.json"


def load() -> dict:
    return json.loads(cfg_path().read_text("utf-8"))


def save(cfg: dict) -> None:
    tmp = cfg_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False))
    os.chmod(tmp, 0o600)
    os.replace(tmp, cfg_path())


def relay_pid() -> int | None:
    try:
        pid = int((HERE / "relay.pid").read_text())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def health() -> dict:
    return json.loads(NO_PROXY.open("http://127.0.0.1/__hostmap/health", timeout=5).read())


def trust_nss(ca: Path) -> str:
    certutil = shutil.which("certutil") or next((p for p in ("/opt/pwchrome/bin/certutil",) if os.path.exists(p)), None)
    if not certutil:
        return "no certutil"
    home = Path(os.path.expanduser("~"))
    db = home / ".pki" / "nssdb"
    db.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    if certutil.startswith("/opt/pwchrome/"):
        env["LD_LIBRARY_PATH"] = "/opt/pwchrome/lib"
    if not (db / "cert9.db").exists():
        subprocess.run([certutil, "-d", f"sql:{db}", "-N", "--empty-password"], env=env, check=True)
    subprocess.run([certutil, "-d", f"sql:{db}", "-D", "-n", "hostmap-root"], env=env,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run([certutil, "-d", f"sql:{db}", "-A", "-n", "hostmap-root", "-t", "C,,", "-i", str(ca)], env=env,
                   check=True)
    return f"added to {db}"


POLICY_DIRS = ("/etc/chromium/policies/managed", "/etc/opt/chrome/policies/managed",
               "/etc/opt/chrome_for_testing/policies/managed")


def trust_chrome_policy(ca: Path, remove: bool = False) -> list[str]:
    """Chromium / Chrome on Linux read enterprise policy files; CACertificates adds a trusted root without NSS tools."""
    done = []
    for d in POLICY_DIRS:
        f = Path(d) / "hostmap.json"
        if remove:
            if f.exists():
                f.unlink()
                done.append(str(f))
            continue
        Path(d).mkdir(parents=True, exist_ok=True)
        der_b64 = "".join(l for l in ca.read_text().splitlines() if "CERTIFICATE" not in l)
        f.write_text(json.dumps({"CACertificates": [der_b64]}))
        done.append(str(f))
    return done


def start_relay() -> int:
    pid = relay_pid()
    if pid:
        os.kill(pid, signal.SIGTERM)
        time.sleep(1)
    log = open(HERE / "relay.out", "a")
    env = dict(os.environ)
    p = subprocess.Popen([sys.executable, "-u", str(HERE / "relay.py"), str(cfg_path())], stdout=log,
                         stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True, env=env, cwd=HERE)
    (HERE / "relay.pid").write_text(str(p.pid))
    for _ in range(40):
        try:
            health()
            return p.pid
        except OSError:
            time.sleep(0.25)
    raise SystemExit("relay did not come up: " + (HERE / "relay.out").read_text()[-800:])


def fetch_directory(url: str) -> dict:
    # a path or file:// first: urllib.request.Request raises "unknown url type" on a plain path
    if url.startswith("file://") or os.path.exists(url):
        return json.loads(Path(url[7:] if url.startswith("file://") else url).read_text("utf-8"))
    req = urllib.request.Request(url, headers={"Cache-Control": "no-cache", "User-Agent": "hostmap"})
    return json.loads(WITH_PROXY.open(req, timeout=30).read())


def default_round() -> dict:
    """Without a round call, this sandbox still gets its own episode (box-<random>): what someone browses here (a
    login, a favourite, a cart) stays apart from every other sandbox, and survives until a round is set."""
    return {"episode": "box-" + os.urandom(4).hex(), "scope": "", "flags": {}}


#: follow mode (no root). An evaluation that cannot install the relay (no root, so no /etc/hosts and no local root
#: certificate) opens the sites by their sandbox addresses, and those change whenever a site moves to another
#: sandbox. `hostmap.py follow` reads the directory every --every seconds, keeps the current table in sites.json,
#: and serves one address per site that never changes, http://127.0.0.1:8899/go/<slug>, redirecting to wherever the
#: site is now: the same auto-update as the relay, without root, a certificate or /etc/hosts.
FOLLOW_PORT = int(os.environ.get("HOSTMAP_FOLLOW_PORT", "8899"))


def state_dir() -> Path:
    """Where follow mode keeps sites.json and its pid: next to this file when that is writable (/opt/hostmap after
    install.sh), else ~/.hostmap."""
    value = os.environ.get("HOSTMAP_STATE")
    path = Path(value).expanduser() if value else (HERE if os.access(HERE, os.W_OK) else Path.home() / ".hostmap")
    path.mkdir(parents=True, exist_ok=True)
    return path


def follow_table(directory: dict) -> dict:
    """What an evaluation needs to open each site by its sandbox address: slug -> the address it has now, its name
    and its round cookie. A site the directory lists without an address is left out."""
    sites = {slug: {"name": s.get("name") or slug, "url": s["url"], "entry": s.get("entry") or "",
                    "episode_cookie": s.get("episode_cookie") or "", "hosts": list(s.get("hosts") or [])}
             for slug, s in sorted((directory.get("sites") or {}).items()) if s.get("url")}
    return {"built": directory.get("built"), "fetched": time.strftime("%Y-%m-%d %H:%M:%S"), "sites": sites}


def follow_target(table: dict, slug: str, rest: str = "", query: str = "") -> str | None:
    """Where /go/SLUG/REST?QUERY points now; None when the table has no such site.

    /go/SLUG alone is the site's entry, which is not always the root of its sandbox: the国家法律法规数据库 opens at
    /index, 国家公务员局 at /pp/gkweb/....  A path after the slug is a path in the site, counted from the root of its
    sandbox, so the links inside a page can be followed: /go/ctrip/hotels/hotel/shanghai2.
    """
    site = (table.get("sites") or {}).get(slug)
    if not site:
        return None
    tail = ("?" + query) if query else ""
    if not rest.strip("/"):
        return site["url"] + tail
    parts = urllib.parse.urlsplit(site["url"])
    return f"{parts.scheme}://{parts.netloc}/{rest.lstrip('/')}{tail}"


def write_table(table: dict) -> Path:
    path = state_dir() / "sites.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(table, ensure_ascii=False, indent=1), "utf-8")
    os.replace(tmp, path)
    return path


def follow_pid() -> int | None:
    try:
        pid = int((state_dir() / "follow.pid").read_text())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


class FollowHandler(BaseHTTPRequestHandler):
    """/go/<slug>/<path> -> where the site is now (307, so a POST stays a POST); /sites.json and /status for a
    script; / lists the fixed addresses. Bound to 127.0.0.1."""
    protocol_version = "HTTP/1.1"
    server_version = "hostmap-follow"

    def log_message(self, fmt, *args) -> None:
        if os.environ.get("HOSTMAP_FOLLOW_LOG"):
            sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def reply(self, status: int, body: bytes, kind: str = "application/json; charset=utf-8", **headers) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in headers.items():
            self.send_header(key.replace("_", "-"), value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self) -> None:
        table = self.server.state["table"]
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path
        if path in ("/sites.json", "/directory.json"):
            return self.reply(200, json.dumps(table, ensure_ascii=False, indent=1).encode())
        if path in ("/status", "/__hostmap/health"):
            return self.reply(200, json.dumps({"mode": "follow", "pid": os.getpid(), "built": table.get("built"),
                                               "fetched": table.get("fetched"),
                                               "sites": len(table.get("sites") or {}),
                                               "errors": self.server.state.get("errors", 0)}).encode())
        if path == "/":
            rows = "".join(f"<tr><td>{s['name']}</td><td><a href='/go/{slug}'>/go/{slug}</a></td>"
                           f"<td>{s['url']}</td></tr>" for slug, s in (table.get("sites") or {}).items())
            html = ("<!doctype html><meta charset=utf-8><title>hostmap follow</title>"
                    f"<p>directory {table.get('built')} (read {table.get('fetched')})</p>"
                    f"<table border=1 cellpadding=4>{rows}</table>")
            return self.reply(200, html.encode(), "text/html; charset=utf-8")
        if path.startswith("/go/"):
            slug, _, rest = path[4:].partition("/")
            target = follow_target(table, urllib.parse.unquote(slug), rest, parts.query)
            if target:
                return self.reply(307, b"", "text/plain", Location=target)
            known = ", ".join(sorted(table.get("sites") or {}))
            return self.reply(404, f"no site {slug!r} in the directory; known: {known}".encode(), "text/plain")
        self.reply(404, b"hostmap follow: /go/<slug>, /sites.json, /status", "text/plain")

    do_HEAD = do_GET
    do_POST = do_GET
    do_PUT = do_GET
    do_DELETE = do_GET


class FollowServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, state: dict):
        self.state = state
        super().__init__(address, FollowHandler)


def follow_refresh(state: dict, url: str) -> bool:
    """Read the directory once; an unreadable directory keeps the table we have (the sites answer meanwhile)."""
    try:
        table = follow_table(fetch_directory(url))
    except Exception as exc:  # noqa: BLE001 - tried again next round
        state["errors"] = state.get("errors", 0) + 1
        state["last_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        return False
    if not table["sites"]:
        state["errors"] = state.get("errors", 0) + 1
        state["last_error"] = "a directory without addresses"
        return False
    before = {k: v["url"] for k, v in (state["table"].get("sites") or {}).items()}
    moved = sorted(k for k, v in table["sites"].items() if before.get(k) not in (None, v["url"]))
    state["table"] = table
    write_table(table)
    if moved:
        print(f"{table['fetched']}: new address for {', '.join(moved)}", flush=True)
    return True


def follow_start(a, url: str) -> None:
    """Start the daemon in its own session and print the fixed addresses once it answers."""
    running = follow_pid()
    if running:
        os.kill(running, signal.SIGTERM)
        time.sleep(0.5)
    out = open(state_dir() / "follow.out", "a")
    argv = [sys.executable, "-u", str(Path(__file__).resolve()), "follow", "--foreground",
            "--port", str(a.port), "--every", str(a.every)] + (["--directory", a.directory] if a.directory else [])
    proc = subprocess.Popen(argv, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                            start_new_session=True, cwd=str(state_dir()))
    status = None
    for _ in range(80):
        try:
            status = json.loads(NO_PROXY.open(f"http://127.0.0.1:{a.port}/status", timeout=5).read())
            break
        except OSError:
            time.sleep(0.25)
    if status is None:
        raise SystemExit("follow did not come up: " + (state_dir() / "follow.out").read_text()[-800:])
    table = json.loads(NO_PROXY.open(f"http://127.0.0.1:{a.port}/sites.json", timeout=10).read())
    print(f"{status['sites']} sites (directory {status['built']}); follow pid {proc.pid}, reading it every "
          f"{a.every:.0f} s. These addresses stay the same when a site moves to another sandbox:")
    print("".join(f"  {slug:<26} http://127.0.0.1:{a.port}/go/{slug}\n" for slug in table["sites"]), end="")


def cmd_follow(a) -> None:
    url = a.directory or DIRECTORY
    if a.stop:
        pid = follow_pid()
        if pid:
            os.kill(pid, signal.SIGTERM)
        print("follow stopped" if pid else "follow was not running")
        return
    if a.status:
        table_file = state_dir() / "sites.json"
        table = json.loads(table_file.read_text("utf-8")) if table_file.exists() else {}
        print(json.dumps({"pid": follow_pid(), "port": a.port, "built": table.get("built"),
                          "fetched": table.get("fetched"),
                          "sites": {k: f"http://127.0.0.1:{a.port}/go/{k}" for k in (table.get("sites") or {})}},
                         ensure_ascii=False, indent=1))
        return
    state = {"table": {"sites": {}}, "errors": 0}
    if a.once:
        if not follow_refresh(state, url):
            raise SystemExit(f"cannot read the directory {url}: {state.get('last_error')}")
        table = state["table"]
        print(f"{len(table['sites'])} sites, directory {table.get('built')} -> {state_dir() / 'sites.json'}")
        print("".join(f"  {slug:<26} {s['url']}\n" for slug, s in table["sites"].items()), end="")
        return
    if not a.foreground:
        return follow_start(a, url)
    (state_dir() / "follow.pid").write_text(str(os.getpid()))
    if not follow_refresh(state, url):
        raise SystemExit(f"cannot read the directory {url}: {state.get('last_error')}")
    try:
        server = FollowServer(("127.0.0.1", a.port), state)
    except OSError as exc:
        raise SystemExit(f"cannot listen on 127.0.0.1:{a.port} ({exc}); another port: follow --port NNNN")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"follow: {len(state['table']['sites'])} sites on 127.0.0.1:{a.port}/go/<slug> pid {os.getpid()}", flush=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    while True:
        time.sleep(a.every)
        follow_refresh(state, url)


def cmd_up(a) -> None:
    if os.geteuid() != 0:
        raise SystemExit("run as root (writes /etc/hosts and the system CA bundle)")
    import minica
    url = a.directory or DIRECTORY
    d = fetch_directory(url)
    hosts = sorted(d["hosts"])
    keys = HERE / "keys"
    made = minica.ensure(keys, hosts)
    old = load() if cfg_path().exists() else {}
    cfg = {"built": d.get("built"), "directory": url if not os.path.exists(url) else "", "directory_built": d.get("built"),
           "hosts": d["hosts"], "sites": d["sites"], "covered": hosts, "round": old.get("round") or default_round(),
           "log": old.get("log", "errors"), "cert": made["cert"], "key": made["key"], "spki": made["spki"],
           "log_file": str(HERE / "relay.jsonl")}
    save(cfg)
    block("/etc/hosts", ["127.0.0.1 " + h for h in hosts])
    ca_file = Path(made["ca"])
    ca = ca_file.read_text().strip()
    for b in dict.fromkeys(os.path.realpath(x) for x in BUNDLES if os.path.exists(x)):
        block(b, [ca])
    nss = trust_nss(ca_file)
    policy = trust_chrome_policy(ca_file)
    flag = f"--ignore-certificate-errors-spki-list={made['spki']}"
    no_proxy = ",".join(["localhost", "127.0.0.1"] + hosts)
    (HERE / "env.sh").write_text(
        f"export NO_PROXY={no_proxy} no_proxy={no_proxy}\n"
        f"export NODE_EXTRA_CA_CERTS={ca_file}\n"
        f"export HOSTMAP_CHROME_FLAG={flag}\n")
    pid = start_relay()
    print(f"{len(d['sites'])} sites, {len(hosts)} hosts (directory {d.get('built')}); relay pid {pid}")
    print(f"root made here ({'new certificate' if made['issued'] else 'certificate kept'}): system bundle; "
          f"Chromium/Chrome policy: {len(policy)} file(s); NSS: {nss}")
    print(f"a browser that reads neither (custom builds): start it with {flag}")
    print("sites:\n" + "".join(f"  {k:<26} {v['entry']}\n" for k, v in sorted(d["sites"].items())), end="")


def parse_flags(items: list[str]) -> dict:
    out = {}
    for item in items or []:
        slug, sep, value = item.partition("=")
        if not sep:
            raise SystemExit(f"--flags {item!r}: SITE=a.b")
        out[slug] = value
    return out


def reload() -> None:
    pid = relay_pid()
    if not pid:
        raise SystemExit("relay not running: install.py up")
    os.kill(pid, signal.SIGHUP)
    time.sleep(0.3)


def cmd_round(a) -> None:
    if not relay_pid():
        raise SystemExit("relay not running: hostmap.py up")
    flags = parse_flags(a.flags)
    q = urllib.parse.urlencode({"episode": a.episode, "scope": a.scope or "",
                                "flags": ",".join(f"{k}:{v}" for k, v in flags.items())})
    r = json.loads(NO_PROXY.open(f"http://127.0.0.1/__hostmap/round?{q}", timeout=10).read())
    print("round", json.dumps(r.get("round"), ensure_ascii=False))


def cmd_check(a) -> None:
    cfg = load()
    ctx = ssl.create_default_context(cafile=str(HERE / "keys" / "ca.pem"))
    tell = re.compile(rb"nexus-[0-9a-f]{12,}|hyrl-sandbox|21\.91\.205\.39|_web_replay")
    bad = 0
    for slug, s in sorted(cfg["sites"].items()):
        if a.sites and slug not in a.sites.split(","):
            continue
        url = s["entry"]
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        path = (parts.path or "/") + ("?" + parts.query if parts.query else "")
        t = time.time()
        try:
            conn = http.client.HTTPSConnection(host, 443, context=ctx, timeout=60)
            conn.sock = ctx.wrap_socket(socket.create_connection(("127.0.0.1", 443), 60), server_hostname=host)
            conn.request("GET", path, headers={"Host": host})
            r = conn.getresponse()
            body = r.read()
            found = sorted({m.group(0).decode()[:20] for m in tell.finditer(body)})
            ok = r.status < 400 and not found
            print(f"{'ok  ' if ok else 'FAIL'} {slug:<26} {r.status} {time.time() - t:5.2f}s {url}" + (f"  {found}" if found else ""))
        except Exception as exc:  # noqa: BLE001
            ok = False
            print(f"FAIL {slug:<26} {type(exc).__name__}: {str(exc)[:80]}")
        bad += not ok
    print(f"{bad} problem(s)")


def cmd_status(a) -> None:
    cfg = load()
    print(json.dumps({"relay_pid": relay_pid(), "health": health() if relay_pid() else None,
                      "directory": cfg.get("directory"), "sites": {k: v["entry"] for k, v in sorted(cfg["sites"].items())}},
                     ensure_ascii=False, indent=1))


def cmd_down(a) -> None:
    pid = relay_pid()
    if pid:
        os.kill(pid, signal.SIGTERM)
    block("/etc/hosts", [])
    for b in dict.fromkeys(os.path.realpath(x) for x in BUNDLES if os.path.exists(x)):
        block(b, [])
    trust_chrome_policy(HERE / "keys" / "ca.pem", remove=True)
    print("relay stopped" if pid else "relay was not running", "; /etc/hosts, CA bundle and browser policy restored")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("up")
    p.add_argument("--directory", default="", help="site directory URL or file (default: the published one)")
    p.set_defaults(fn=cmd_up)
    p = sub.add_parser("round")
    p.add_argument("--episode", required=True)
    p.add_argument("--scope", default="")
    p.add_argument("--flags", action="append", default=[])
    p.set_defaults(fn=cmd_round)
    p = sub.add_parser("follow")
    p.add_argument("--directory", default="", help="site directory URL or file (default: the published one)")
    p.add_argument("--port", type=int, default=FOLLOW_PORT)
    p.add_argument("--every", type=float, default=60.0, help="seconds between two reads of the directory")
    p.add_argument("--once", action="store_true", help="write sites.json once and exit, no daemon")
    p.add_argument("--foreground", action="store_true")
    p.add_argument("--status", action="store_true")
    p.add_argument("--stop", action="store_true")
    p.set_defaults(fn=cmd_follow)
    p = sub.add_parser("check")
    p.add_argument("--sites", default="")
    p.set_defaults(fn=cmd_check)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("down").set_defaults(fn=cmd_down)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
