#!/usr/bin/env python3
"""Runs in an evaluation sandbox: serves the source hosts of the replica sites on 127.0.0.1:80/443 and forwards each
request to the gateway of the site's own sandbox (sandbox/eval_alias/README.md).

The browser asks for https://www.zhihu.com/...; /etc/hosts sends www.zhihu.com to 127.0.0.1; this relay answers with
a certificate for that host (signed by the sandbox's local root) and forwards to the site with the gateway's Host,
naming the origin the browser used in X-Web-Replay-Origin / X-Forwarded-Host so the site writes its own links under
that origin. The round cookies (bench_scope, <prefix>_flags, <prefix>_episode) are added here from the config's
"round", so the page never holds them. Standard library only. SIGHUP reloads the config (a site moved, a new round).

    python3 relay.py CONFIG.json
"""
from __future__ import annotations

import http.client
import json
import os
import re
import signal
import socket
import ssl
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

HOP = {"connection", "keep-alive", "proxy-connection", "transfer-encoding", "upgrade", "te", "trailer", "host",
       "content-length", "accept-encoding"}
TEXT = ("text/", "application/javascript", "application/x-javascript", "application/json", "application/xml",
        "application/xhtml", "image/svg")
#: the platform gateway address of a site sandbox, also with escaped slashes as it appears inside JSON / JS strings
GATEWAY_URL = re.compile(rb"https?:(?:\\?/){2}nexus-[0-9a-f]{32}\.[0-9]+\.hyrl-sandbox\.prod\.woa\.com:18888")
GATEWAY_HOST = re.compile(rb"nexus-[0-9a-f]{32}\.[0-9]+\.hyrl-sandbox\.prod\.woa\.com:18888")


def plan(entry: dict, path: str) -> tuple[str, str | None]:
    """(path to ask the site for, fallback when that is a 404). A host served under a prefix (hotels.ctrip.com ->
    /hotels) maps its root to the prefix; other paths are tried as they are first (assets, /_next, /api, links the site
    already wrote with the prefix) and with the contract's rewrite after a 404."""
    prefix = entry.get("prefix") or ""
    if prefix and path == "/":
        return prefix, None
    alt = None
    for pattern, target in entry.get("rewrites") or []:
        if re.match(pattern, path):
            alt = re.sub(pattern, target, path, count=1)
            break
    if alt == path:
        alt = None
    if alt and not prefix:
        return alt, None
    return path, alt


#: second-level labels under a two-letter country code (www.stats.gov.cn -> stats.gov.cn, not gov.cn)
SLD = {"com", "gov", "org", "net", "edu", "ac", "co"}
COOKIE_DOMAIN = re.compile(r";\s*domain=[^;]*", re.I)


def base_domain(host: str) -> str:
    parts = host.split(".")
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in SLD:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def cookie_domains(hosts: dict) -> dict[str, str]:
    """host -> the domain its site's cookies go to. A site runs on one address, so the cookies it sets carry no
    Domain and would stay on the host that set them (log in on passport.ctrip.com, still logged out on
    hotels.ctrip.com). The source sites set them on the base domain; so does the relay, for a base domain whose hosts
    all belong to one site (two sites never share a cookie jar)."""
    owners: dict[str, set] = {}
    for h, e in hosts.items():
        owners.setdefault(base_domain(h), set()).add(e["slug"])
    return {h: base_domain(h) for h in hosts if len(owners[base_domain(h)]) == 1}


def widen_cookie(value: str, domain: str | None) -> str:
    if not domain:
        return value
    return COOKIE_DOMAIN.sub("", value) + "; Domain=" + domain


def scrub(body: bytes, origin: str, host: str) -> bytes:
    """Gateway addresses a page still carries become the origin the browser used."""
    body = GATEWAY_URL.sub(origin.encode(), body)
    return GATEWAY_HOST.sub(host.encode(), body)


def round_cookies(entry: dict, rnd: dict) -> tuple[set[str], dict[str, str]]:
    """(every round cookie name of the host's site, the values this round sets). Names follow the portal: the
    site's cookie prefixes (sites.toml cookie_prefix, the slug, the slug with "_") with _episode / _flags, and
    bench_scope shared by all sites."""
    prefixes = entry.get("cookie_prefixes") or [entry["slug"]]
    names = {"bench_scope"} | {f"{p}_{k}" for p in prefixes for k in ("episode", "flags")}
    values = {}
    if rnd.get("episode"):
        values[f"{prefixes[0]}_episode"] = rnd["episode"]
    if rnd.get("scope"):
        values["bench_scope"] = rnd["scope"]
    flags = (rnd.get("flags") or {}).get(entry["slug"])
    if flags:
        values[f"{prefixes[0]}_flags"] = flags
    return names, values


def with_round(cookie: str, names: set[str], values: dict[str, str]) -> str:
    """The request's Cookie header with this round's cookies. A round cookie the browser sends itself wins (the
    port-style protocol: one context per round, cookies set by the evaluation); the others come from the relay."""
    parts = [p.strip() for p in (cookie or "").split(";") if p.strip()]
    have = {p.split("=", 1)[0].strip() for p in parts if p.split("=", 1)[1:] and p.split("=", 1)[1].strip()}
    episode_set = any(n.endswith("_episode") and n in have for n in names)
    for name, value in values.items():
        if name in have or (name.endswith("_episode") and episode_set):
            continue
        parts.append(f"{name}={value}")
    return "; ".join(parts)


class State:
    def __init__(self, path: str):
        self.path = path
        self.lock = threading.Lock()
        self.load()

    def load(self) -> None:
        cfg = json.load(open(self.path, encoding="utf-8"))
        hosts = {h: dict(e, _gw=urlsplit(e["gw"])) for h, e in cfg["hosts"].items()}
        rnd = dict(cfg.get("round") or {})
        if cfg.get("episode") and not rnd.get("episode"):
            rnd["episode"] = cfg["episode"]
        with self.lock:
            self.cfg, self.hosts, self.round, self.loaded = cfg, hosts, rnd, time.time()
            self.cookie_domain = cookie_domains(hosts)


def directory_url(cfg: dict) -> str:
    return cfg.get("directory") or ""


def follow_directory(state: "State") -> None:
    """Every `directory_every` seconds read the published site directory (hosts -> current sandbox addresses) and,
    when an address changed, write it into the config and reload: sites move to new sandboxes after every release,
    and nobody has to hand the evaluation a new table. Hosts the local certificate does not cover are left out
    until `hostmap.py up` runs again (it reissues the certificate). Uses the sandbox's own proxy settings."""
    opener = urllib.request.build_opener()
    while True:
        cfg = state.cfg
        url, every = directory_url(cfg), float(cfg.get("directory_every", 60))
        if url:
            try:
                req = urllib.request.Request(url, headers={"Cache-Control": "no-cache", "User-Agent": "hostmap"})
                new = json.loads(opener.open(req, timeout=20).read())
                covered = set(cfg.get("covered") or cfg["hosts"])
                # a site missing from the directory (starting on another sandbox) keeps the address we have
                hosts = {h: new["hosts"].get(h) or cfg["hosts"][h] for h in covered
                         if h in new["hosts"] or h in cfg["hosts"]}
                changed = {h for h, e in hosts.items() if cfg["hosts"].get(h, {}).get("gw") != e["gw"]}
                if changed or set(hosts) != set(cfg["hosts"]):
                    disk = json.load(open(state.path, encoding="utf-8"))
                    sites = dict(cfg.get("sites") or {})
                    sites.update({k: v for k, v in new["sites"].items() if any(h in covered for h in v["hosts"])})
                    disk["hosts"], disk["sites"] = hosts, sites
                    disk["directory_built"] = new.get("built")
                    tmp = state.path + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(disk, f, ensure_ascii=False)
                    os.chmod(tmp, 0o600)
                    os.replace(tmp, state.path)
                    state.load()
                    sites = sorted({hosts[h]["slug"] for h in changed})
                    print(f"directory {new.get('built')}: {len(sites)} site(s) moved {', '.join(sites)}", flush=True)
                state.directory_ok = time.time()
            except Exception as exc:  # noqa: BLE001 - keep serving the addresses we have
                state.directory_error = f"{type(exc).__name__}: {str(exc)[:120]}"
        time.sleep(max(15.0, every))


STATE: State
LOCAL = threading.local()
LOG = None


def upstream(gw):
    pool = getattr(LOCAL, "pool", None)
    if pool is None:
        pool = LOCAL.pool = {}
    conn = pool.get(gw.netloc)
    if conn is None:
        conn = pool[gw.netloc] = http.client.HTTPConnection(gw.hostname, gw.port or 80, timeout=90)
    return conn


def drop(gw):
    conn = getattr(LOCAL, "pool", {}).pop(gw.netloc, None)
    if conn is not None:
        conn.close()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "nginx"
    sys_version = ""

    def log_message(self, *args) -> None:
        pass

    def _plain(self, status: int, body: bytes = b"", ctype: str = "text/plain") -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def handle_any(self) -> None:
        started = time.time()
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        entry = STATE.hosts.get(host)
        if entry is None:
            if host in ("127.0.0.1", "localhost") and self.path.startswith("/__hostmap/"):
                return self.local_api()
            return self._plain(404)
        scheme = "https" if isinstance(self.connection, ssl.SSLSocket) else "http"
        origin = f"{scheme}://{host}"
        path, _, query = self.path.partition("?")
        first, fallback = plan(entry, path)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        gw = entry["_gw"]
        headers.update({"Host": gw.netloc, "Accept-Encoding": "identity", "X-Web-Replay-Origin": origin,
                        "X-Forwarded-Host": host, "X-Forwarded-Proto": scheme})
        round_names, round_values = round_cookies(entry, STATE.round)
        cookie = with_round(headers.pop("Cookie", "") or headers.pop("cookie", ""), round_names, round_values)
        if cookie:
            headers["Cookie"] = cookie

        def fetch(target):
            for attempt in (0, 1):
                conn = upstream(gw)
                try:
                    conn.request(self.command, target, body=body, headers=headers)
                    resp = conn.getresponse()
                    return resp, resp.read()
                except (http.client.HTTPException, OSError):
                    drop(gw)
                    if attempt:
                        raise

        target = first + ("?" + query if query else "")
        try:
            resp, data = fetch(target)
            if resp.status == 404 and fallback:
                target = fallback + ("?" + query if query else "")
                resp, data = fetch(target)
        except (http.client.HTTPException, OSError) as exc:
            self._log(host, target, 502, started, 0, type(exc).__name__)
            return self._plain(502)
        gw_origin = f"{gw.scheme}://{gw.netloc}"
        ctype = (resp.getheader("Content-Type") or "").lower()
        if data and ctype.startswith(TEXT):
            data = scrub(data, origin, host)
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            lk = k.lower()
            if lk in HOP or lk == "content-encoding" and v.lower() == "identity":
                continue
            if lk == "location":
                for base in (gw_origin, f"http://{gw.netloc}"):
                    if v.startswith(base):
                        v = origin + v[len(base):]
                        break
                else:
                    v = GATEWAY_URL.sub(origin.encode(), v.encode()).decode()
            if lk == "set-cookie":
                if v.split("=")[0].strip() in round_names:
                    continue
                v = widen_cookie(v, STATE.cookie_domain.get(host))
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
        self._log(host, target, resp.status, started, len(data))

    def local_api(self) -> None:
        """127.0.0.1 only (the browser never reaches it under a site host): health, and the round for the next task.

        GET /__hostmap/round?episode=E&scope=S&flags=site:a.b,site2:c   sets the round on every site at once."""
        path, _, query = self.path.partition("?")
        if path == "/__hostmap/round":
            q = dict(urllib.parse.parse_qsl(query, keep_blank_values=True))
            if not q.get("episode"):
                return self._plain(400, b"episode=...\n")
            flags = dict(p.split(":", 1) for p in (q.get("flags") or "").split(",") if ":" in p)
            disk = json.load(open(STATE.path, encoding="utf-8"))
            disk["round"] = {"episode": q["episode"], "scope": q.get("scope", ""), "flags": flags}
            tmp = STATE.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(disk, f, ensure_ascii=False)
            os.chmod(tmp, 0o600)
            os.replace(tmp, STATE.path)
            STATE.load()
        if path in ("/__hostmap/health", "/__hostmap/round"):
            body = json.dumps({"hosts": len(STATE.hosts), "sites": len(STATE.cfg.get("sites") or {}),
                               "loaded": STATE.loaded, "round": STATE.round,
                               "directory_built": STATE.cfg.get("directory_built"),
                               "directory_ok": getattr(STATE, "directory_ok", None),
                               "directory_error": getattr(STATE, "directory_error", None)}).encode()
            return self._plain(200, body, "application/json")
        return self._plain(404)

    def _log(self, host, target, status, started, size, error=None) -> None:
        if LOG is None or (STATE.cfg.get("log") != "all" and status < 400):
            return
        LOG.write(json.dumps({"t": round(started, 3), "host": host, "path": self.path[:300], "to": target[:300],
                              "status": status, "ms": round((time.time() - started) * 1000), "bytes": size,
                              **({"error": error} if error else {})}) + "\n")

    do_GET = do_POST = do_HEAD = do_PUT = do_DELETE = do_OPTIONS = do_PATCH = handle_any


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 1024
    allow_reuse_address = True


class TLSServer(Server):
    """TLS handshakes happen in the connection's own thread, so a slow client never holds up accept()."""

    def __init__(self, address, handler, context: ssl.SSLContext):
        self.context = context
        super().__init__(address, handler)

    def finish_request(self, request, client_address) -> None:
        request.settimeout(30)
        try:
            tls = self.context.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError):
            return
        try:
            tls.settimeout(None)
            self.RequestHandlerClass(tls, client_address, self)
        finally:
            try:
                tls.close()
            except OSError:
                pass


def main() -> None:
    global STATE, LOG
    STATE = State(sys.argv[1])
    cfg = STATE.cfg
    if cfg.get("log_file"):
        LOG = open(cfg["log_file"], "a", buffering=1)
    signal.signal(signal.SIGHUP, lambda *_: STATE.load())
    bind = cfg.get("bind", "127.0.0.1")
    plain = Server((bind, int(cfg.get("http_port", 80))), Handler)
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(cfg["cert"], cfg["key"])
    tls = TLSServer((bind, int(cfg.get("https_port", 443))), Handler, ctx)
    threading.Thread(target=plain.serve_forever, daemon=True).start()
    threading.Thread(target=follow_directory, args=(STATE,), daemon=True, name="directory").start()
    print(f"serving {len(STATE.hosts)} hosts on {bind}:80/443 pid {os.getpid()}", flush=True)
    tls.serve_forever()


if __name__ == "__main__":
    main()
