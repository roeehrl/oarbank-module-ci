"""RS256 signing for GitHub App JWTs, standard library only.

GitHub hands an App's private key out as a PEM file, PKCS#1 ("BEGIN RSA PRIVATE KEY") or PKCS#8 ("BEGIN PRIVATE
KEY"). This module reads either and signs with RSASSA-PKCS1-v1_5 over SHA-256 (RFC 8017 section 8.2), which is all a
JWT with "alg": "RS256" needs. A pure-Python signer keeps the bundle free of platform wheels; one signature every
few minutes costs nothing.
"""
from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass

# DigestInfo prefix for SHA-256 (RFC 8017 section 9.2, note 1)
_SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")
_RSA_OID = bytes.fromhex("2a864886f70d010101")


class KeyError_(ValueError):
    """The key file is not an RSA private key this module can read."""


@dataclass(frozen=True)
class PrivateKey:
    n: int
    e: int
    d: int
    p: int
    q: int
    dp: int
    dq: int
    qinv: int

    @property
    def size_bytes(self) -> int:
        return (self.n.bit_length() + 7) // 8

    def sign_sha256(self, message: bytes) -> bytes:
        k = self.size_bytes
        t = _SHA256_PREFIX + hashlib.sha256(message).digest()
        if k < len(t) + 11:
            raise KeyError_("the RSA key is too short for SHA-256 signatures")
        em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
        m = int.from_bytes(em, "big")
        # CRT (RFC 8017 section 5.1.2), then a check against the public key: a fault never leaks a wrong signature
        s1, s2 = pow(m, self.dp, self.p), pow(m, self.dq, self.q)
        h = (self.qinv * (s1 - s2)) % self.p
        s = s2 + self.q * h
        if pow(s, self.e, self.n) != m:
            raise KeyError_("RSA signature self-check failed")
        return s.to_bytes(k, "big")


def _read_len(buf: bytes, i: int) -> tuple[int, int]:
    first = buf[i]
    i += 1
    if first < 0x80:
        return first, i
    count = first & 0x7F
    if count == 0 or count > 4:
        raise KeyError_("unsupported DER length")
    return int.from_bytes(buf[i:i + count], "big"), i + count


def _tlv(buf: bytes, i: int) -> tuple[int, bytes, int]:
    """(tag, value, next index) of the DER element at i."""
    if i >= len(buf):
        raise KeyError_("truncated DER")
    tag = buf[i]
    length, j = _read_len(buf, i + 1)
    if j + length > len(buf):
        raise KeyError_("truncated DER")
    return tag, buf[j:j + length], j + length


def _sequence(buf: bytes) -> list[tuple[int, bytes]]:
    tag, body, _ = _tlv(buf, 0)
    if tag != 0x30:
        raise KeyError_("expected a DER SEQUENCE")
    out, i = [], 0
    while i < len(body):
        t, v, i = _tlv(body, i)
        out.append((t, v))
    return out


def _pkcs1(der: bytes) -> PrivateKey:
    items = _sequence(der)
    if len(items) < 9 or any(t != 0x02 for t, _ in items[:9]):
        raise KeyError_("not a PKCS#1 RSAPrivateKey")
    ints = [int.from_bytes(v, "big") for _, v in items[:9]]
    if ints[0] != 0:
        raise KeyError_("multi-prime RSA keys are not supported")
    return PrivateKey(*ints[1:])


def _pkcs8(der: bytes) -> PrivateKey:
    items = _sequence(der)
    if len(items) < 3 or items[0][0] != 0x02 or items[1][0] != 0x30 or items[2][0] != 0x04:
        raise KeyError_("not a PKCS#8 PrivateKeyInfo")
    alg = items[1][1]
    _, oid, _ = _tlv(alg, 0)
    if oid != _RSA_OID:
        raise KeyError_("the PKCS#8 key is not an RSA key")
    return _pkcs1(items[2][1])


def load_pem(text: str) -> PrivateKey:
    """Read an RSA private key from PEM text (PKCS#1 or PKCS#8, unencrypted)."""
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    if len(lines) < 3 or not lines[0].startswith("-----BEGIN ") or not lines[-1].startswith("-----END "):
        raise KeyError_("not a PEM file")
    label = lines[0][len("-----BEGIN "):].rstrip("-")
    if "ENCRYPTED" in label or any(ln.startswith("Proc-Type:") for ln in lines):
        raise KeyError_("encrypted keys are not supported: use the key file GitHub gave you")
    try:
        der = base64.b64decode("".join(lines[1:-1]), validate=True)
    except ValueError as e:
        raise KeyError_(f"bad base64 in PEM: {e}") from None
    if label == "RSA PRIVATE KEY":
        return _pkcs1(der)
    if label == "PRIVATE KEY":
        return _pkcs8(der)
    raise KeyError_(f"unsupported PEM type {label!r}")


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def jwt_rs256(key: PrivateKey, claims: dict) -> str:
    import json

    header = b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64url(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode())
    signing_input = f"{header}.{body}".encode("ascii")
    return f"{header}.{body}.{b64url(key.sign_sha256(signing_input))}"
