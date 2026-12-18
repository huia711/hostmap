"""One isolated Chrome context for Search. No AGS credentials, CA or system DNS changes."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import html
import http.client
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import sys
from urllib.parse import urljoin, urlsplit

from playwright.async_api import async_playwright

HERE = Path(__file__).resolve().parent
FILE = HERE / "ags_hosts.json"
CATALOG = json.loads((FILE if FILE.is_file() else HERE/"ags"/FILE.name).read_text())
SITES = CATALOG["sites"]
START = "https://search.test/"
PRIVATE = Path.home()/".config"/"ags-search"
NO_PROVIDER = "此账号没有可用的 AGS 授权服务。请在已接入的评测机上运行。"
SKIP = {"connection","host","transfer-encoding","content-length","proxy-connection",
        "proxy-authorization","x-access-token","x-sandbox-id","x-sandbox-port","x-search-round"}


def provider():
    for name in ("broker.sock", "provider"):
        path = PRIVATE/name
        if not path.exists():
            continue
        for p in (PRIVATE, path):
            if p.is_symlink() or p.stat().st_uid != os.geteuid() or p.stat().st_mode & 0o077:
                raise RuntimeError("授权服务目录的属主或权限不符合要求。")
        if path.is_socket() or (name == "provider" and path.is_file() and os.access(path, os.X_OK)):
            return path
    raise RuntimeError(NO_PROVIDER)


def chrome_path():
    candidates = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                  "/Applications/Chromium.app/Contents/MacOS/Chromium",
                  "google-chrome","google-chrome-stable","chromium","chromium-browser"]
    return next((exe for candidate in candidates if (exe := shutil.which(candidate))), None)


class SiteHTTP(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=60)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def redirect_page(target, reply):
    # Chromium does not route the next request in a 3xx chain through Playwright.
    # A document navigation starts a fresh routed request and honors Set-Cookie.
    keep = {k:v for k,v in reply["headers"].items() if k in ("set-cookie","x-search-backend")}
    keep.update({"content-type":"text/html; charset=utf-8","cache-control":"no-store"})
    return dict(status=200,headers=keep,body=(
        '<!doctype html><meta charset=utf-8><meta http-equiv="refresh" content="0;url='+
        html.escape(target,quote=True)+'">'))


def exchange(address, method, url, headers, body):
    conn = SiteHTTP(address)
    try:
        req = {k:v for k,v in headers.items() if k.lower() not in SKIP}
        req["Host"] = url.hostname
        path = (url.path or "/") + ("?"+url.query if url.query else "")
        conn.request(method, path, body, req)
        res = conn.getresponse()
        if res.getheader("x-search-backend") != "AGS":
            raise RuntimeError("代理未能连接 AGS")
        out = {}
        for key, val in res.getheaders():
            key = key.lower()
            if key in SKIP or key in {"content-encoding","alt-svc","report-to","nel"}:
                continue
            if key in out and key == "set-cookie":
                out[key] += "\n"+val
            else:
                out[key] = val
        data = res.read()
        if res.getheader("Content-Encoding","identity").lower() != "identity":
            raise RuntimeError("Unexpected upstream encoding")
        return dict(status=res.status, headers=out, body=data)
    finally:
        conn.close()


class Round:
    def __init__(self, site, scope):
        self.site, self.scope = site,scope
        self.proc = self.writer = self.reader = None
        self.episode = self.address = None

    async def start(self):
        target = provider()
        if target.is_socket():
            self.reader, self.writer = await asyncio.open_unix_connection(str(target))
        else:
            self.proc = await asyncio.create_subprocess_exec(str(target), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, env={"HOME":str(Path.home()),"PATH":"/usr/bin:/bin:/opt/homebrew/bin"})
            self.reader,self.writer = self.proc.stdout,self.proc.stdin
        try:
            self.writer.write(json.dumps(dict(site=self.site,scope=self.scope)).encode()+b"\n")
            await self.writer.drain()
            data = json.loads(await asyncio.wait_for(self.reader.readline(), 80))
            hosts = {k for k,v in CATALOG["hosts"].items() if v["slug"] == self.site}
            if data.get("site")!=self.site or set(data["hosts"]) != hosts:
                raise RuntimeError("站点授权失败，请核对站名、题号和评测服务状态。")
            self.episode,self.address = data["episode"],data["socket"]
            return self
        except BaseException:
            self.writer.close()
            if self.proc:
                await self.proc.wait()
            raise

    async def close(self):
        try:
            self.writer.write(b"close\n")
            await self.writer.drain()
            result=json.loads(await asyncio.wait_for(self.reader.readline(), 175))
            if result.get("reset") is not True:
                raise RuntimeError("reset")
        finally:
            self.writer.close()
            if self.proc:
                await self.proc.wait()


def home_page(sites):
    links = "".join(f'<a href="{html.escape(SITES[s]["entry"])}"><b>{html.escape(s)}</b>'
                    f'<small>{html.escape(urlsplit(SITES[s]["entry"]).hostname)}</small></a>' for s in sites)
    return """<!DOCTYPE html><html lang=zh-CN><meta charset=utf-8><title>Search · 评测浏览器</title>
<style>body{font:16px/1.55 system-ui;background:#f5f7fa;color:#203042;margin:5vh auto;padding:0 5%;max-width:1060px}
h1{font-size:25px;margin:0}p,small{color:#56697c}section{display:grid;grid-template-columns:repeat(auto-fit,minmax(225px,1fr));gap:10px}
a{color:#165480;background:white;border:1px solid #d8e1ec;border-radius:9px;padding:12px 18px;text-decoration:none}
a:hover,a:focus{border-color:#127573;background:#f3fffc}small{display:block}</style>
<h1>Search · 评测浏览器</h1><p>选择复刻站点，或输入已接入的原网址。仅使用测试账号。关闭浏览器后会清空本次回合。</p>
<section>""" + links + "</section></html>"


def initial_link(history, sites):
    """Only a brand-new, known test link may be retried. Never resubmit forms."""
    entries = history.get("entries", [])
    if len(entries) != 1 or history.get("currentIndex") != 0:
        return None
    entry = entries[0]
    if entry.get("transitionType") != "link":
        return None
    target = entry.get("url", "")
    try:
        parsed = urlsplit(target)
        if (parsed.scheme not in ("http", "https") or parsed.username is not None
                or parsed.password is not None
                or parsed.port not in (None, 443 if parsed.scheme == "https" else 80)
                or CATALOG["hosts"].get(parsed.hostname, {}).get("slug") not in sites):
            return None
    except ValueError:
        return None
    return target


async def recover_first_link(page, sites, errors):
    # Chromium can start a modifier/middle click before attaching the new target.
    # The restricted resolver then produces an error document with no route event.
    # A new GET after attachment goes through the ordinary AGS route and checks.
    try:
        cdp = await page.context.new_cdp_session(page)
        try:
            history = await cdp.send("Page.getNavigationHistory")
        finally:
            await cdp.detach()
        target = initial_link(history, sites)
        if target and not page.is_closed() and page.url.startswith("chrome-error://"):
            # Replace the native error immediately, even if the first authorization is slow.
            opening = START + "opening/" + urlsplit(target).hostname
            await page.goto(opening, wait_until="domcontentloaded", timeout=10000)
            if not page.is_closed() and page.url == opening:
                await page.goto(target, wait_until="commit", timeout=90000)
    except Exception as exc:
        if not page.is_closed() and page.url.startswith(("chrome-error://", START+"opening/")):
            errors.add("first-link:"+type(exc).__name__)


def watch_new_page(page, session):
    # One shot per tab, including targets announced as about:blank first.
    def initial(frame):
        if frame != page.main_frame or frame.url in ("", "about:blank"):
            return
        page.remove_listener("framenavigated", initial)
        if frame.url.startswith("chrome-error://"):
            task = asyncio.create_task(recover_first_link(page, session.sites, session.errors))
            session.recoveries.add(task)
            task.add_done_callback(session.recoveries.discard)
    page.on("framenavigated", initial)
    initial(page.main_frame)


class Session:
    def __init__(self, sites, scope="", on_open=None):
        self.sites = tuple(sites)
        self.scope = scope
        self.on_open = on_open
        self.rounds = {}
        self.pending = {}
        self.recoveries = set()
        self.blocked = set()
        self.errors = set()
        self.limit = asyncio.Semaphore(32)

    async def _open(self, site):
        task = await Round(site,self.scope).start()
        self.rounds[site]=task
        if self.on_open:
            self.on_open(site, task.episode)
        return task

    async def get(self, site):
        if site not in self.sites:
            raise ValueError("Unlisted site")
        if site not in self.pending:
            self.pending[site]=asyncio.create_task(self._open(site))
        task = self.pending[site]
        try:
            return await asyncio.shield(task)
        except Exception:
            # A transient provider failure must not poison future reloads.
            if self.pending.get(site) is task:
                self.pending.pop(site, None)
            raise

    async def handle(self, route):
        request = route.request
        try:
            url = urlsplit(request.url)
            if request.url==START:
                return await route.fulfill(status=200,content_type="text/html; charset=utf-8",body=home_page(self.sites))
            if request.url.startswith(START + "opening/"):
                host = url.path.removeprefix("/opening/")
                if CATALOG["hosts"].get(host,{}).get("slug") in self.sites:
                    message = ("<!doctype html><meta charset=utf-8><title>正在打开评测站点</title>"
                               "<body style='font:16px system-ui;color:#356176;margin:12vh 10%'>"
                               "正在连接评测站点 " + html.escape(host) + "…</body>")
                    return await route.fulfill(status=200,content_type="text/html; charset=utf-8",body=message)
            site=CATALOG["hosts"].get(url.hostname,{}).get("slug")
            if (site not in self.sites or url.scheme not in ("http","https") or url.username or url.password
                    or url.port not in (None,443 if url.scheme=="https" else 80)):
                if url.hostname not in self.blocked:
                    print("外网隔离拦截",url.hostname,request.resource_type,file=sys.stderr,flush=True)
                self.blocked.add(url.hostname)
                return await route.abort("blockedbyclient")
            if url.scheme=="http" and request.is_navigation_request() and request.method=="GET":
                target="https://"+url.hostname+(url.path or "/")+("?"+url.query if url.query else "")
                return await route.fulfill(**redirect_page(target,{"headers":{}}))
            session=await self.get(site)
            async with self.limit:
                reply = await asyncio.to_thread(exchange,session.address,request.method,url,
                                                await request.all_headers(),request.post_data_buffer)
            if reply["status"] in (301,302,303,307,308) and reply["headers"].get("location"):
                location=urljoin(request.url,reply["headers"]["location"])
                dest=urlsplit(location)
                if (dest.scheme not in ("http","https") or dest.username or dest.password or
                        CATALOG["hosts"].get(dest.hostname,{}).get("slug")!=site):
                    if dest.hostname not in self.blocked:
                        print("外网隔离拦截跳转",dest.hostname,request.resource_type,file=sys.stderr,flush=True)
                    self.blocked.add(dest.hostname)
                    return await route.abort("blockedbyclient")
                if request.is_navigation_request() and (request.method=="GET" or reply["status"] in (301,302,303)):
                    reply=redirect_page(location,reply)
                elif request.method in ("GET","HEAD") and dest.hostname==url.hostname:
                    reply=await asyncio.to_thread(exchange,session.address,request.method,dest,
                                                  await request.all_headers(),None)
                    if reply["status"] in (301,302,303,307,308):
                        return await route.abort("blockedbyclient")
                else:
                    return await route.abort("blockedbyclient")
            if not any(k.lower()=="x-search-backend" and v=="AGS" for k,v in reply["headers"].items()):
                raise RuntimeError("代理未能连接 AGS")
            return await route.fulfill(**reply)
        except Exception as exc:
            if type(exc).__name__ != "TargetClosedError":
                cause = str(exc) if str(exc) in {"Unexpected upstream encoding","代理未能连接 AGS"} else type(exc).__name__
                label=(urlsplit(request.url).hostname or "unknown")+":"+request.resource_type+":"+cause
                if label not in self.errors:
                    print("AGS 转发失败", label, file=sys.stderr, flush=True)
                self.errors.add(label)
            try:
                await route.fulfill(status=502,content_type="text/plain; charset=utf-8",
                                    headers={"X-Search-Error":"ags-unavailable","Cache-Control":"no-store"},
                                    body="AGS 转发失败（502）。外网已隔离，请检查授权服务和回合状态。")
            except Exception:
                pass

    async def close(self):
        if self.recoveries:
            await asyncio.gather(*self.recoveries, return_exceptions=True)
        await asyncio.gather(*self.pending.values(),return_exceptions=True)
        rounds=list(self.rounds.values())
        results=await asyncio.gather(*(r.close() for r in rounds),return_exceptions=True)
        failed=[r.site for r,res in zip(rounds,results) if isinstance(res, BaseException)]
        if failed:
            raise RuntimeError("这些站的回合尚未确认清理完成 "+", ".join(failed))


@asynccontextmanager
async def search_browser(sites=None, scope="", *, headless=True, on_open=None):
    """Yield (context, session). Read session.rounds[site].episode and grade before leaving."""
    provider()
    sites=tuple(sites or sorted(SITES))
    if not set(sites)<=SITES.keys() or (scope and len(sites)!=1):
        raise ValueError("Pass exactly one supported site for a scope")
    session = Session(sites,scope,on_open)
    try:
        async with async_playwright() as pw:
            # AGS requests use the broker socket outside Chrome. Keep the browser
            # offline even before routing attaches or if a controller loses its routes.
            browser=await pw.chromium.launch(executable_path=chrome_path(),headless=headless,
                args=["--host-resolver-rules=MAP * ~NOTFOUND","--disable-background-networking",
                      "--disable-dev-shm-usage","--disable-quic"])
            try:
                ctx=await browser.new_context(offline=True,locale="zh-CN",timezone_id="Asia/Shanghai",
                         service_workers="block",accept_downloads=False,viewport=None)
                await ctx.route("**/*",session.handle)
                await ctx.route_web_socket("**/*",lambda ws:ws.close())
                ctx.on("page", lambda page: watch_new_page(page,session))
                yield ctx,session
            finally:
                await browser.close()
    finally:
        await session.close()


async def run(args):
    def opened(site,ep):
        print(f"{site}  {ep}" if not args.check else f"{site} 已开题",flush=True)
    sites=[args.site] if args.site else sorted(SITES)
    if args.url:
        host=urlsplit(args.url).hostname
        slug=CATALOG["hosts"].get(host,{}).get("slug")
        if slug not in sites:
            raise RuntimeError("网址不在当前评测范围内")
        sites=[slug]
    if args.scope and len(sites)!=1:
        raise RuntimeError("带题号时需指定站名")
    async with search_browser(sites,args.scope,headless=args.check,on_open=opened) as (ctx,session):
        print("外网隔离已开启。评测浏览器仅通过 AGS 访问已接入站点。", flush=True)
        if args.check:
            lock=asyncio.Semaphore(3)
            async def check(s):
                async with lock:
                    page=await ctx.new_page()
                    try:
                        res=await page.goto(args.url or SITES[s]["entry"],wait_until="domcontentloaded",timeout=90000)
                        await page.wait_for_function("document.body && document.body.innerText.trim().length>30",timeout=12000)
                        await page.wait_for_timeout(1200)
                        text=(await page.locator("body").inner_text(timeout=10000)).strip()
                        good=bool(res and res.ok and res.headers.get("x-search-backend")=="AGS" and
                            CATALOG['hosts'].get(urlsplit(page.url).hostname,{}).get('slug')==s and len(text)>30
                            and await page.locator("a[href],button,input,[role=button]").count())
                    except Exception as e:
                        print(s,type(e).__name__,flush=True)
                        good=False
                    finally:
                        await page.close()
                    print(s,"PASS" if good else "FAIL",flush=True)
                    return good
            results=await asyncio.gather(*(check(s) for s in sites))
            print("AGS",sum(results),"/",len(results),"blocked hosts",len(session.blocked),"errors",sorted(session.errors),flush=True)
            if not all(results):
                raise RuntimeError("存在未通过的入口")
        else:
            page=await ctx.new_page()
            if len(sites)==1:
                await session.get(sites[0])
            target=args.url or (SITES[sites[0]]["entry"] if len(sites)==1 else START)
            await page.goto(target,wait_until="domcontentloaded",timeout=90000)
            print("已打开独立评测浏览器。关闭窗口或按 Ctrl-C 结束并清理回合。",flush=True)
            while ctx.browser.is_connected() and ctx.pages:
                await asyncio.sleep(.5)
    print("已清理本次回合",flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("site",nargs="?",choices=sorted(SITES))
    parser.add_argument("--scope",default="")
    parser.add_argument("--url")
    parser.add_argument("--check",action="store_true",help="headless entry test and reset")
    args=parser.parse_args()
    try:
        signal.signal(signal.SIGTERM,signal.default_int_handler)
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass
    except RuntimeError as exc:
        sys.exit(str(exc))
    except Exception as exc:
        sys.exit("评测浏览器启动失败 "+type(exc).__name__)
