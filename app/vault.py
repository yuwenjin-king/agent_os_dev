"""At-rest encryption for long-lived provider credentials.

Uses only the standard library: HMAC-SHA256 in counter mode for encryption plus
an encrypt-then-MAC SHA-256 tag. The master key comes from CREDENTIAL_KEY and
is never stored in the database or returned through the API.
"""
import base64
import hashlib
import hmac
import os
import secrets as pysecrets
import struct

VERSION = b"v1"
SALT = b"agent-os-credential-v1"


class VaultError(Exception):
    pass


def _keys():
    raw = os.getenv("CREDENTIAL_KEY", "")
    if len(raw) < 16:
        raise VaultError("未配置凭证主密钥 CREDENTIAL_KEY（至少 16 字符）")
    derived = hashlib.pbkdf2_hmac("sha256", raw.encode(), SALT, 100_000, dklen=64)
    return derived[:32], derived[32:]


def _keystream(key, nonce, length):
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(hmac.new(key, nonce + struct.pack(">I", counter), hashlib.sha256).digest())
        counter += 1
    return bytes(out[:length])


def encrypt(plaintext):
    if not isinstance(plaintext, str) or not plaintext:
        raise VaultError("凭证内容为空")
    enc_key, mac_key = _keys()
    nonce = pysecrets.token_bytes(16)
    data = plaintext.encode()
    cipher = bytes(a ^ b for a, b in zip(data, _keystream(enc_key, nonce, len(data))))
    tag = hmac.new(mac_key, VERSION + nonce + cipher, hashlib.sha256).digest()
    return "v1:" + base64.urlsafe_b64encode(nonce + cipher + tag).decode()


def decrypt(blob):
    try:
        if not isinstance(blob, str) or not blob.startswith("v1:"):
            raise ValueError("bad format")
        raw = base64.urlsafe_b64decode(blob[3:].encode())
        if len(raw) < 48:
            raise ValueError("short payload")
        nonce, cipher, tag = raw[:16], raw[16:-32], raw[-32:]
        enc_key, mac_key = _keys()
        expected = hmac.new(mac_key, VERSION + nonce + cipher, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected):
            raise ValueError("bad tag")
        data = bytes(a ^ b for a, b in zip(cipher, _keystream(enc_key, nonce, len(cipher))))
        return data.decode()
    except VaultError:
        raise
    except Exception as exc:
        raise VaultError("凭证无法解密") from exc


def hint(secret):
    if len(secret) >= 8:
        return "****" + secret[-4:]
    return "****"
