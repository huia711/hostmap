"""Canonicalize local asset keys and split long read-only lookup lists to the site's supported batch size."""
from urllib.parse import parse_qsl,urlencode,urlsplit,urlunsplit
import json
NEXT={'ctrip','liepin','anjuke','cqvip','douban','gitlab','ke','ccgp'}
def forward_origin(slug,headers,public):
    # Next Server Actions compare Origin and X-Forwarded-Host. Preserve any
    # cross-site value so the normal server-side rejection stays in force.
    keys=[k for k in headers if k.lower()=='origin']
    if slug in NEXT and len(keys)==1 and headers[keys[0]]==public:
        headers[keys[0]]='https://miniprogram.ap-guangzhou.tencentags.com'
def location(value,origin):
    u=urlsplit(value)
    if u.netloc.lower() in ('localhost:8000','127.0.0.1:8000','miniprogram.ap-guangzhou.tencentags.com') and u.scheme in ('http','https',''):
        local=urlsplit(origin)
        return urlunsplit((local.scheme,local.netloc,u.path or '/',u.query,u.fragment))
    return value
def requests_for(site,method,path):
    if method!="GET":return [path]
    route,_,q=path.partition("?")
    if not q:return [path]
    if (site,route) in {("ths","/ext/s.thsi.cn/cb"),("googlepatents-archive100","/__s/origin/https/fonts.googleapis.com/css2")}:
        return [route+"?"+urlencode(parse_qsl(q,keep_blank_values=True))]
    if (site,route) not in {("weibo","/_wb/answers"),("bilibili","/_bili_api/routable")}:return [path]
    keys=parse_qsl(q,keep_blank_values=True)
    if any(k!="p" for k,_ in keys) or not keys:return [path]
    result=[]
    batch=[]
    for pair in keys:
        if batch and (len(batch)>=100 or len(urlencode(batch+[pair]))>1800):
            result.append(route+'?'+urlencode(batch))
            batch=[]
        batch.append(pair)
    result.append(route+"?"+urlencode(batch))
    return result
def combine(paths,fetch):
    values=[]
    wrapped=paths[0].startswith('/_bili_api/routable?')
    for path in paths:
        r,body=fetch(path)
        if len(paths)==1 or r.status!=200:return r,body
        fragment=json.loads(body)
        if wrapped:fragment=fragment.get("ok")
        if not isinstance(fragment,list) or len(fragment)!=len(parse_qsl(path.partition('?')[2],keep_blank_values=True)):
            raise OSError('incomplete result')
        values.extend(fragment)
    return r,json.dumps({"ok":values} if wrapped else values,separators=(',',':')).encode()
