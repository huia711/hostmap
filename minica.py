#!/usr/bin/env python3
"""A local root and server certificates made in the evaluation sandbox itself, standard library only (sandbox/eval_alias).

The kit used to carry a root and a server key made on our side; anyone holding the kit could impersonate every mapped
host. Now the root is made where it is trusted and its key never leaves that machine. RSA-2048 keys come from
Miller-Rabin primes, certificates are DER built by hand and signed with PKCS#1 v1.5 / SHA-256.

    python3 minica.py DIR host [host ...]     write DIR/ca.pem ca.key leaf.pem leaf.key for these hosts
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import os
import secrets
import sys
import time
from pathlib import Path

_SMALL = [p for p in range(3, 2000, 2) if all(p % d for d in range(3, int(p ** 0.5) + 1, 2))]


def _probable_prime(n: int, rounds: int = 40) -> bool:
    for p in _SMALL:
        if n % p == 0:
            return n == p
    d, s = n - 1, 0
    while d % 2 == 0:
        d //= 2
        s += 1
    for _ in range(rounds):
        a = secrets.randbelow(n - 3) + 2
        x = pow(a, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(s - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _prime(bits: int) -> int:
    while True:
        n = secrets.randbits(bits) | (3 << (bits - 2)) | 1
        if _probable_prime(n):
            return n


def rsa_key(bits: int = 2048) -> dict:
    e = 65537
    while True:
        p, q = _prime(bits // 2), _prime(bits // 2)
        if p == q:
            continue
        phi = (p - 1) * (q - 1)
        try:
            d = pow(e, -1, phi)
        except ValueError:
            continue
        n = p * q
        if n.bit_length() == bits:
            return {"n": n, "e": e, "d": d, "p": p, "q": q, "dp": d % (p - 1), "dq": d % (q - 1), "qi": pow(q, -1, p)}


# ---- DER ------------------------------------------------------------------------------------------------------------
def _len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def tlv(tag: int, content: bytes) -> bytes:
    return bytes([tag]) + _len(len(content)) + content


def INT(v: int) -> bytes:
    return tlv(0x02, v.to_bytes(max(1, (v.bit_length() + 8) // 8), "big"))


def SEQ(*xs: bytes) -> bytes:
    return tlv(0x30, b"".join(xs))


def SET(*xs: bytes) -> bytes:
    return tlv(0x31, b"".join(xs))


def OID(s: str) -> bytes:
    parts = [int(x) for x in s.split(".")]
    out = bytearray([40 * parts[0] + parts[1]])
    for v in parts[2:]:
        chunk = [v & 0x7F]
        v >>= 7
        while v:
            chunk.append(0x80 | (v & 0x7F))
            v >>= 7
        out += bytes(reversed(chunk))
    return tlv(0x06, bytes(out))


NULL = b"\x05\x00"
RSA_ENC, SHA256_RSA = "1.2.840.113549.1.1.1", "1.2.840.113549.1.1.11"
DIGEST_INFO_SHA256 = bytes.fromhex("3031300d060960864801650304020105000420")


def _time(t: dt.datetime) -> bytes:
    if t.year < 2050:
        return tlv(0x17, t.strftime("%y%m%d%H%M%SZ").encode())
    return tlv(0x18, t.strftime("%Y%m%d%H%M%SZ").encode())


def _name(cn: str, org: str = "Local Trust") -> bytes:
    return SEQ(SET(SEQ(OID("2.5.4.10"), tlv(0x0C, org.encode()))), SET(SEQ(OID("2.5.4.3"), tlv(0x0C, cn.encode()))))


def _spki(k: dict) -> bytes:
    return SEQ(SEQ(OID(RSA_ENC), NULL), tlv(0x03, b"\x00" + SEQ(INT(k["n"]), INT(k["e"]))))


def _key_id(k: dict) -> bytes:
    return hashlib.sha1(SEQ(INT(k["n"]), INT(k["e"]))).digest()


def _ext(oid: str, value: bytes, critical: bool = False) -> bytes:
    return SEQ(OID(oid), *([tlv(0x01, b"\xff")] if critical else []), tlv(0x04, value))


def _sign(k: dict, data: bytes) -> bytes:
    size = (k["n"].bit_length() + 7) // 8
    t = DIGEST_INFO_SHA256 + hashlib.sha256(data).digest()
    m = int.from_bytes(b"\x00\x01" + b"\xff" * (size - len(t) - 3) + b"\x00" + t, "big")
    m1, m2 = pow(m, k["dp"], k["p"]), pow(m, k["dq"], k["q"])  # CRT
    s = m2 + k["q"] * ((k["qi"] * (m1 - m2)) % k["p"])
    return s.to_bytes(size, "big")


def certificate(subject_key: dict, issuer_key: dict, subject_cn: str, issuer_cn: str, *, ca: bool,
                hosts: list[str] = (), days: int = 30) -> bytes:
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    exts = [_ext("2.5.29.14", tlv(0x04, _key_id(subject_key)))]
    if ca:
        exts += [_ext("2.5.29.19", SEQ(tlv(0x01, b"\xff"), INT(0)), True),
                 _ext("2.5.29.15", tlv(0x03, b"\x01\x06"), True)]                    # keyCertSign, cRLSign
    else:
        exts += [_ext("2.5.29.19", SEQ(), True),
                 _ext("2.5.29.15", tlv(0x03, b"\x05\xa0"), True),                    # digitalSignature, keyEncipherment
                 _ext("2.5.29.37", SEQ(OID("1.3.6.1.5.5.7.3.1"))),                   # serverAuth
                 _ext("2.5.29.17", SEQ(*[tlv(0x82, h.encode()) for h in hosts])),
                 _ext("2.5.29.35", SEQ(tlv(0x80, _key_id(issuer_key))))]
    tbs = SEQ(tlv(0xA0, INT(2)), INT(secrets.randbits(62) | (1 << 62)), SEQ(OID(SHA256_RSA), NULL), _name(issuer_cn),
              SEQ(_time(now - dt.timedelta(days=1)), _time(now + dt.timedelta(days=days))), _name(subject_cn),
              _spki(subject_key), tlv(0xA3, SEQ(*exts)))
    return SEQ(tbs, SEQ(OID(SHA256_RSA), NULL), tlv(0x03, b"\x00" + _sign(issuer_key, tbs)))


# ---- PEM ------------------------------------------------------------------------------------------------------------
def pem(label: str, der: bytes) -> bytes:
    b = base64.b64encode(der).decode()
    return (f"-----BEGIN {label}-----\n" + "\n".join(b[i:i + 64] for i in range(0, len(b), 64))
            + f"\n-----END {label}-----\n").encode()


def key_pem(k: dict) -> bytes:
    return pem("RSA PRIVATE KEY", SEQ(INT(0), *[INT(k[x]) for x in ("n", "e", "d", "p", "q", "dp", "dq", "qi")]))


def _read_key(path: Path) -> dict:
    """Parse our own PKCS#1 PEM back (only what key_pem writes)."""
    der = base64.b64decode("".join(l for l in path.read_text().splitlines() if not l.startswith("-----")))
    pos, vals = 0, []

    def read_tl(i):
        tag, n = der[i], der[i + 1]
        i += 2
        if n & 0x80:
            k = n & 0x7F
            n = int.from_bytes(der[i:i + k], "big")
            i += k
        return tag, n, i
    _, _, pos = read_tl(0)
    while pos < len(der):
        _, n, pos = read_tl(pos)
        vals.append(int.from_bytes(der[pos:pos + n], "big"))
        pos += n
    return dict(zip(("v", "n", "e", "d", "p", "q", "dp", "dq", "qi"), vals))


def ensure(directory: str | Path, hosts: list[str], *, leaf_days: int = 30) -> dict:
    """Root (made once, ten years) and a server certificate for HOSTS (reissued when the hosts change or it is within
    a week of expiry). Returns {"ca": path, "cert": path, "key": path, "spki": base64 sha256, "issued": bool}."""
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    ca_pem, ca_key, leaf_pem, leaf_key, meta = (d / "ca.pem", d / "ca.key", d / "leaf.pem", d / "leaf.key",
                                                 d / "leaf.hosts")
    old = os.umask(0o077)
    try:
        if ca_pem.exists() and ca_key.exists():
            ck = _read_key(ca_key)
        else:
            ck = rsa_key()
            ca_key.write_bytes(key_pem(ck))
            ca_pem.write_bytes(pem("CERTIFICATE", certificate(ck, ck, "Local Root CA", "Local Root CA", ca=True,
                                                               days=3650)))
            for f in (leaf_pem, meta):
                if f.exists():
                    f.unlink()
        if leaf_key.exists():
            lk = _read_key(leaf_key)
        else:
            lk = rsa_key()
            leaf_key.write_bytes(key_pem(lk))
        want = "\n".join(sorted(set(hosts)))
        fresh = (leaf_pem.exists() and meta.exists() and meta.read_text() == want
                 and time.time() - leaf_pem.stat().st_mtime < (leaf_days - 7) * 86400)
        if not fresh:
            der = certificate(lk, ck, sorted(hosts)[0], "Local Root CA", ca=False, hosts=sorted(set(hosts)), days=leaf_days)
            tmp = leaf_pem.with_suffix(".tmp")
            tmp.write_bytes(pem("CERTIFICATE", der) + ca_pem.read_bytes())
            os.replace(tmp, leaf_pem)
            meta.write_text(want)
    finally:
        os.umask(old)
    return {"ca": str(ca_pem), "cert": str(leaf_pem), "key": str(leaf_key),
            "spki": base64.b64encode(hashlib.sha256(_spki(lk)).digest()).decode(), "issued": not fresh}


if __name__ == "__main__":
    print(ensure(sys.argv[1], sys.argv[2:]))
