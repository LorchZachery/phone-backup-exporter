"""Unlock password-protected notes: PBKDF2-SHA256 -> AES key unwrap -> AES-GCM, all standard library."""
import hashlib

import aeskit

__all__ = ["gcm_decrypt", "gcm_encrypt", "decrypt_note", "WrongPassword"]


class WrongPassword(ValueError):
    pass


_R = 0xE1000000000000000000000000000000


def _gmul(x, y):
    z = 0
    v = y
    for i in range(127, -1, -1):
        if (x >> i) & 1:
            z ^= v
        v = (v >> 1) ^ _R if v & 1 else v >> 1
    return z


def _ghash(h, data):
    y = 0
    for i in range(0, len(data), 16):
        blk = data[i:i + 16].ljust(16, b"\0")
        y = _gmul(y ^ int.from_bytes(blk, "big"), h)
    return y


def _pad(b):
    return b + b"\0" * (-len(b) % 16)


def _j0(c, h, iv):
    if len(iv) == 12:
        return iv + b"\0\0\0\1"
    s = _pad(iv) + (0).to_bytes(8, "big") + (len(iv) * 8).to_bytes(8, "big")
    return _ghash(h, s).to_bytes(16, "big")


def _ctr(c, j0, data):
    out = bytearray()
    ctr = int.from_bytes(j0, "big")
    for i in range(0, len(data), 16):
        ctr = (ctr & ~0xFFFFFFFF) | ((ctr + 1) & 0xFFFFFFFF)
        ks = c.encrypt_block(ctr.to_bytes(16, "big"))
        out += bytes(a ^ b for a, b in zip(data[i:i + 16], ks))
    return bytes(out)


def _tag(c, h, j0, ct, aad=b""):
    s = _pad(aad) + _pad(ct) + (len(aad) * 8).to_bytes(8, "big") + (len(ct) * 8).to_bytes(8, "big")
    t = _ghash(h, s) ^ int.from_bytes(c.encrypt_block(j0), "big")
    return t.to_bytes(16, "big")


def gcm_decrypt(key, iv, ct, tag, aad=b""):
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.exceptions import InvalidTag
        if len(iv) >= 8:
            try:
                return AESGCM(key).decrypt(iv, ct + tag, aad or None)
            except InvalidTag:
                raise WrongPassword("note did not decrypt (wrong password?)")
    except ImportError:
        pass
    c = aeskit._AES(key)
    h = int.from_bytes(c.encrypt_block(bytes(16)), "big")
    j0 = _j0(c, h, iv)
    if tag and _tag(c, h, j0, ct, aad)[:len(tag)] != tag:
        raise WrongPassword("note did not decrypt (wrong password?)")
    return _ctr(c, j0, ct)


def gcm_encrypt(key, iv, pt, aad=b""):
    c = aeskit._AES(key)
    h = int.from_bytes(c.encrypt_block(bytes(16)), "big")
    j0 = _j0(c, h, iv)
    ct = _ctr(c, j0, pt)
    return ct, _tag(c, h, j0, ct, aad)


def decrypt_note(crypto, data, password):
    if not crypto or not crypto.get("salt") or not crypto.get("wrapped") or data is None:
        raise WrongPassword("this locked note has no encryption details in the database")
    kek = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes(crypto["salt"]), int(crypto["iterations"] or 20000), 16)
    try:
        key = aeskit.aes_unwrap(kek, bytes(crypto["wrapped"]))
    except aeskit.WrongKey:
        raise WrongPassword("wrong notes password")
    return gcm_decrypt(key, bytes(crypto["iv"]), bytes(data), bytes(crypto["tag"] or b""))
