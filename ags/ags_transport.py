"""AGS Header routing for a private hostmap deployment. No credentials in the directory."""
from __future__ import annotations

import http.client
import json
import re
import ssl
import threading
import time
import urllib.request
from urllib.parse import urlsplit

GATEWAY = "miniprogram.ap-guangzhou.tencentags.com"
RESERVED = {"x-access-token", "x-sandbox-id", "x-sandbox-port", "x-cs-sandbox-id",
            "x-cs-sandbox-port", "proxy-authorization", "proxy-authenticate",
            "forwarded","x-forwarded-for","x-forwarded-host", "x-forwarded-proto", "x-web-replay-origin"}


def rewrite(body, origin, host):
    return body.replace(("https://" + GATEWAY).encode(), origin.encode()).replace(
        ("http://" + GATEWAY).encode(), origin.encode()).replace(GATEWAY.encode(), host.encode())


class Transport:
    def __init__(self, cfg):
        if cfg.get("directory") or cfg.get("bind", "127.0.0.1") != "127.0.0.1":
            raise ValueError("AGS requires a private loopback directory")
        self.routes = dict(cfg["ags_instances"])
        if not self.routes or len(set(self.routes.values())) != len(self.routes):
            raise ValueError("One instance per site required")
        if set(self.routes) != {entry["slug"] for entry in cfg["hosts"].values()}:
            raise ValueError("Missing or unexpected site")
        if any(not re.fullmatch(r"[a-z0-9-]{8,80}", iid) for iid in self.routes.values()):
            raise ValueError("Invalid AGS instance")
        self.local = threading.local()
        self.credentials = {}
        self.generation = 0
        self.lock = threading.Lock()
        self.context = ssl.create_default_context()
        self.proxy = None
        proxy = urllib.request.getproxies().get("https")
        if proxy and not urllib.request.proxy_bypass(GATEWAY):
            self.proxy = urlsplit(proxy)
            if self.proxy.scheme != "http" or not self.proxy.hostname or self.proxy.username:
                raise ValueError("Expected platform HTTP CONNECT proxy")

    def install(self, batch):
        if set(batch) != set(self.routes):
            raise ValueError("Incomplete AGS refresh")
        fresh = {}
        for slug, row in batch.items():
            if row["instance"] != self.routes[slug] or not re.fullmatch(r"[!-~]{1,16384}",row["token"]):
                raise ValueError("Wrong route")
            expiry = int(row["expires"])
            if not time.time()+5 < expiry:
                raise ValueError("Invalid lifetime")
            fresh[slug] = (row["token"], expiry)
        with self.lock:
            self.credentials = fresh
            self.generation += 1
            return self.generation

    def fetch(self, slug, method, target, data, original):
        import compat
        paths=compat.requests_for(slug,method,target)
        return compat.combine(paths,lambda url:self._fetch(slug,method,url,data,original))

    def _fetch(self, slug, method, target, data, original):
        with self.lock:
            token, expiry = self.credentials.get(slug, ("", 0))
        if expiry <= time.time():
            raise OSError("No current grant")
        headers = {key:value for key,value in original.items() if key.lower() not in RESERVED}
        headers.update({"Host": GATEWAY, "X-Sandbox-ID":self.routes[slug],
                        "X-Sandbox-Port":"8080", "X-Access-Token":token, "Accept-Encoding":"identity"})
        pool = getattr(self.local,"pool",None)
        if pool is None:
            pool = self.local.pool = {}
        for attempt in range(2):
            conn = pool.get(slug)
            if not conn:
                dest = (self.proxy.hostname,self.proxy.port or 80) if self.proxy else (GATEWAY,443)
                conn = http.client.HTTPSConnection(*dest,timeout=45,context=self.context)
                if self.proxy:
                    conn.set_tunnel(GATEWAY,443)
                pool[slug] = conn
            try:
                conn.request(method,target,body=data,headers=headers)
                response = conn.getresponse()
                return response,response.read()
            except (OSError,http.client.HTTPException):
                pool.pop(slug).close()
                if attempt or method not in ("GET","HEAD","OPTIONS"):
                    raise
