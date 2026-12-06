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
import urllib.parse
import urllib.request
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
    req = urllib.request.Request(url, headers={"Cache-Control": "no-cache", "User-Agent": "hostmap"})
    if url.startswith("file://") or os.path.exists(url):
        return json.loads(Path(url[7:] if url.startswith("file://") else url).read_text("utf-8"))
    return json.loads(WITH_PROXY.open(req, timeout=30).read())


def default_round() -> dict:
    """Without a round call, this sandbox still gets its own episode (box-<random>): what someone browses here (a
    login, a favourite, a cart) stays apart from every other sandbox, and survives until a round is set."""
    return {"episode": "box-" + os.urandom(4).hex(), "scope": "", "flags": {}}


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
    p = sub.add_parser("check")
    p.add_argument("--sites", default="")
    p.set_defaults(fn=cmd_check)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("down").set_defaults(fn=cmd_down)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
