"""Route only known source hosts for an isolated test browser."""
import re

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


