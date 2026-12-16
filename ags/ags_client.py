"""AGS Search. One trusted runner per evaluation, credentials via inherited pipe only."""
from __future__ import annotations
import argparse
import contextlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import resource
import signal
import ssl
import stat
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
import ags_routes
import ags_transport
import compat

def catalog():
    if hasattr(__loader__, "archive"):
        import zipfile
        with zipfile.ZipFile(__loader__.archive) as z:
            return json.loads(z.read("ags_hosts.json"))
    return json.loads(Path(__file__).with_name("ags_hosts.json").read_text())


CATALOG=catalog()
DROP=ags_transport.RESERVED | {"host","connection","proxy-connection","keep-alive","upgrade","transfer-encoding",
      "te","trailer","content-length","accept-encoding","x-search-backend","x-search-round","x-real-ip",
      "x-rednote-namespace","x-forwarded-for","x-forwarded-proto","x-portal-probe"}
TEXT=("text/","application/json","application/javascript","application/x-javascript","application/xml","image/svg")
ROUND=re.compile("ags-[0-9a-f]{32}")

def read_config(fd):
    if not stat.S_ISFIFO(os.fstat(fd).st_mode) and not stat.S_ISSOCK(os.fstat(fd).st_mode):
        raise ValueError("trusted pipe required")
    with os.fdopen(fd,"rb") as buf:
        data=json.loads(buf.readline(1048576))
    if not data or not isinstance(data,dict) or not data.keys() <= CATALOG['sites'].keys():
        raise ValueError()
    for s,g in data.items():
        if not ROUND.fullmatch(g['episode']) or not re.fullmatch(r'(?:[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,79})?',g.get('scope','')):
            raise ValueError()
    return data

class App:
    def __init__(self, grants, port=8899, source=False):
        self.source=source
        self.port=port
        self.sites={s:CATALOG["sites"][s] for s in grants}
        self.rounds={s:(g['episode'],g.get("scope","")) for s,g in grants.items()}
        self.hosts=({h:r for h,r in CATALOG["hosts"].items() if r["slug"] in grants} if source else
                    {s+".localhost:"+str(port):{'slug':s} for s in grants})
        self.domains=ags_routes.cookie_domains(self.hosts) if source else {}
        self.transport=ags_transport.Transport({'hosts':self.hosts,'ags_instances':{s:g['instance'] for s,g in grants.items()}})
        self.transport.install(grants)

    def entry(self, slug):
        url=self.sites[slug]["entry"]
        if self.source:
            return url
        parsed=urlsplit(url)
        return "http://"+slug+".localhost:"+str(self.port)+(parsed.path or "/")+("?"+parsed.query if parsed.query else "")

    def cookies(self,slug,raw):
        ep,task=self.rounds[slug]
        incoming=[]
        for field in raw.split(";"):
            name=field.strip().partition("=")[0]
            if not name or name.endswith(("_episode","_flags")) or name=="bench_scope" or name.startswith("wr_nav_"):
                continue
            incoming.append(field.strip())
        incoming.append(self.sites[slug]["episode_cookie"]+"="+ep)
        if task:
            incoming.append("bench_scope="+task)
        return "; ".join(incoming)

class Handler(BaseHTTPRequestHandler):
    protocol_version="HTTP/1.1"
    def log_message(self,*_):
        pass
    def forward(self):
        app=self.server.app
        host=self.headers.get("Host","").lower()
        if len(self.headers.get_all('Host',[]))!=1 or not self.path.startswith('/') or self.path.startswith('//'):
            return self.send_error(400)
        if host not in app.hosts:
            if not app.source and host in {"127.0.0.1:"+str(app.port),"localhost:"+str(app.port)} and self.command=='GET':
                u=urlsplit(self.path)
                m=re.fullmatch(r"/go/([a-z0-9-]+)(/.*)?",u.path)
                if m and m[1] in app.sites:
                    target=app.entry(m[1])
                    if m[2]:
                        target="http://"+m[1]+".localhost:"+str(app.port)+m[2]
                    self.send_response(307)
                    self.send_header('Location',target+('?'+u.query if u.query else ''))
                    self.send_header('Content-Length','0')
                    self.end_headers()
                    return
            return self.send_error(404)
        entry=app.hosts[host]
        slug=entry['slug']
        https = isinstance(self.connection,ssl.SSLSocket) or getattr(self.server,'test_https',False)
        origin=('https://' if https else 'http://')+host
        if self.command not in ('GET','HEAD','OPTIONS') and (self.headers.get("Sec-Fetch-Site")=="cross-site" or
                self.headers.get("Origin",origin)!=origin):
            return self.send_error(403)
        if self.headers.get('Transfer-Encoding') or len(self.headers.get_all("Content-Length",[]))>1:
            return self.send_error(400)
        try:
            n=int(self.headers.get("Content-Length","0"))
            if not 0<=n<=16*1024*1024:
                return self.send_error(413)
            body=self.rfile.read(n) if n else None
            if n and len(body)!=n:
                return self.send_error(400)
            path,sep,query=self.path.partition("?")
            first,alt=ags_routes.plan(entry,path)
            headers={k:v for k,v in self.headers.items() if k.lower() not in DROP|{'cookie'}}
            headers["Cookie"]=app.cookies(slug,'; '.join(self.headers.get_all('Cookie',[])))
            compat.forward_origin(slug,headers,origin)
            def fetch(t):
                return app.transport.fetch(slug,self.command,t+sep+query,body,headers)
            res,data=fetch(first)
            if res.status==404 and alt and self.command in ('GET','HEAD'):
                res,data=fetch(alt)
            ctype=res.getheader('Content-Type','').lower()
            if ctype.startswith(TEXT) and res.getheader("Content-Encoding","identity")=="identity":
                data=ags_transport.rewrite(data,origin,host)
                # The recorded city and mobile bundles select their beta API on *.localhost.
                if slug == "dianping" and "javascript" in ctype:
                    data = data.replace(b'beta:"m.51ping.com"', b'beta:location.host+"/ext/m.dianping.com"')
                    data = data.replace(b'https://w.51ping.com',origin.encode()).replace(b'//w.51ping.com',b'//'+host.encode())
                if slug=='amap' and origin.startswith('http:') and path in ('/amap-jsapi/maps.js','/_amap/webapi/maps','/_amap/jsvc/mapsplugincdn','/_amap/webapi/mapsplugin','/_amap/jsvc/mapsplugin'):
                    data=data.replace(b',"https",',b',"http",')
        except (OSError,ValueError,http.client.HTTPException):
            return self.send_error(502,"AGS unavailable")
        self.send_response(res.status)
        self.send_header('X-Search-Backend','AGS')
        for k,v in res.getheaders():
            name=k.lower()
            if name in DROP or name in ('strict-transport-security','etag','content-md5','digest','server','alt-svc'):
                continue
            if name=="location":
                v=compat.location(v,origin)
            if name=="set-cookie":
                key=v.partition('=')[0].strip()
                if key.endswith(('_episode','_flags')) or key=='bench_scope':
                    continue
                v=ags_routes.widen_cookie(ags_routes.COOKIE_DOMAIN.sub('',v),app.domains.get(host))
            self.send_header(k,v)
        self.send_header('Content-Length',str(len(data)))
        self.end_headers()
        if self.command!='HEAD':
            self.wfile.write(data)
    do_GET=do_POST=do_PATCH=do_PUT=do_DELETE=do_HEAD=do_OPTIONS=forward

class Server(ThreadingHTTPServer):
    request_queue_size=128
    def handle_error(self,*_):
        pass

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port",type=int,default=8899)
    parser.add_argument("--source",action="store_true",help="serve original hosts on loopback :80/:443 for an isolated test browser")
    parser.add_argument("--fd",type=int,default=0,help="inherited pipe with the private round configuration")
    parser.add_argument("--list",action="store_true")
    args=parser.parse_args()
    if args.list:
        for s in CATALOG['sites']:
            print(s,CATALOG['sites'][s]['entry'] if args.source else f'http://127.0.0.1:{args.port}/go/{s}')
        return
    resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    os.umask(0o077)
    app=App(read_config(args.fd),args.port,args.source)
    stop=threading.Event()
    for sig in (signal.SIGINT,signal.SIGTERM):
        signal.signal(sig,lambda *_:stop.set())
    with contextlib.ExitStack() as stack:
        info=dict(urls={s:app.entry(s) for s in app.sites})
        servers=[]
        for port in ([80,443] if app.source else [args.port]):
            srv=stack.enter_context(Server(("127.0.0.1",port),Handler))
            srv.app=app
            if app.source and port==443:
                import minica
                work=stack.enter_context(tempfile.TemporaryDirectory())
                keys=minica.ensure(work,sorted(app.hosts))
                tls=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                tls.load_cert_chain(keys['cert'],keys['key'])
                srv.socket=tls.wrap_socket(srv.socket,server_side=True)
                info.update(ca=keys['ca'],resolver_rules=','.join('MAP '+h+' 127.0.0.1' for h in sorted(app.hosts)))
            servers.append(srv)
        for srv in servers:
            threading.Thread(target=srv.serve_forever,daemon=True).start()
            stack.callback(srv.shutdown)
        print(json.dumps(info),flush=True)
        stop.wait()

if __name__=='__main__':
    try:
        main()
    except Exception as exc:
        sys.exit("Cannot start AGS Search. Check the private input pipe, route and ports ("+type(exc).__name__+").")
