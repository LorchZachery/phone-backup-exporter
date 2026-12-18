"""AES for encrypted phone backups, standard library only.

Backups use AES-256: RFC 3394 key unwrap for the keybag and per-file keys, and AES-CBC with a zero IV
for Manifest.db and every file. Bulk CBC decryption uses the `cryptography` package or the `openssl`
command when one is available (fast), and falls back to the pure-Python cipher below (about 1 MB/s).
"""
import os
import shutil
import struct
import subprocess

__all__ = ["aes_unwrap", "aes_wrap", "cbc_decrypt", "cbc_encrypt", "engine", "WrongKey"]


class WrongKey(ValueError):
    """Key unwrap integrity check failed: wrong password or damaged keybag."""


def _xt(a):
    a <<= 1
    return (a ^ 0x11B) if a & 0x100 else a


def _mul(a, b):
    r = 0
    while b:
        if b & 1:
            r ^= a
        a = _xt(a)
        b >>= 1
    return r


def _tables():
    sbox = [0] * 256
    inv = [0] * 256
    p = q = 1
    while True:
        p = p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)
        q ^= q << 1
        q ^= q << 2
        q ^= q << 4
        q &= 0xFF
        if q & 0x80:
            q ^= 0x09
        x = q ^ ((q << 1) | (q >> 7)) ^ ((q << 2) | (q >> 6)) ^ ((q << 3) | (q >> 5)) ^ ((q << 4) | (q >> 4))
        x = (x ^ 0x63) & 0xFF
        sbox[p] = x
        inv[x] = p
        if p == 1:
            break
    sbox[0] = 0x63
    inv[0x63] = 0
    te = [[0] * 256 for _ in range(4)]
    td = [[0] * 256 for _ in range(4)]
    for i in range(256):
        s = sbox[i]
        w = (_mul(s, 2) << 24) | (s << 16) | (s << 8) | _mul(s, 3)
        si = inv[i]
        v = (_mul(si, 14) << 24) | (_mul(si, 9) << 16) | (_mul(si, 13) << 8) | _mul(si, 11)
        for k in range(4):
            te[k][i] = ((w >> (8 * k)) | (w << (32 - 8 * k))) & 0xFFFFFFFF
            td[k][i] = ((v >> (8 * k)) | (v << (32 - 8 * k))) & 0xFFFFFFFF
    return sbox, inv, te, td


_SBOX, _INV, _TE, _TD = _tables()


def _expand(key):
    nk = len(key) // 4
    if nk not in (4, 6, 8):
        raise ValueError("AES key must be 16, 24 or 32 bytes")
    nr = nk + 6
    w = list(struct.unpack(">%dI" % nk, key))
    rcon = 1
    for i in range(nk, 4 * (nr + 1)):
        t = w[i - 1]
        if i % nk == 0:
            t = ((t << 8) & 0xFFFFFFFF) | (t >> 24)
            t = (_SBOX[t >> 24] << 24) | (_SBOX[(t >> 16) & 255] << 16) | (_SBOX[(t >> 8) & 255] << 8) | _SBOX[t & 255]
            t ^= rcon << 24
            rcon = _xt(rcon) & 0xFF
        elif nk > 6 and i % nk == 4:
            t = (_SBOX[t >> 24] << 24) | (_SBOX[(t >> 16) & 255] << 16) | (_SBOX[(t >> 8) & 255] << 8) | _SBOX[t & 255]
        w.append(w[i - nk] ^ t)
    enc = [w[4 * r:4 * r + 4] for r in range(nr + 1)]
    # decryption round keys: reverse order, InvMixColumns on the middle ones
    dec = [enc[nr]]
    for r in range(nr - 1, 0, -1):
        rk = []
        for x in enc[r]:
            rk.append(_TD[0][_SBOX[x >> 24]] ^ _TD[1][_SBOX[(x >> 16) & 255]] ^ _TD[2][_SBOX[(x >> 8) & 255]] ^ _TD[3][_SBOX[x & 255]])
        dec.append(rk)
    dec.append(enc[0])
    return nr, enc, dec


class _AES:
    def __init__(self, key):
        self.nr, self.ek, self.dk = _expand(bytes(key))

    def encrypt_block(self, b):
        t0, t1, t2, t3 = _TE
        k = self.ek
        s0, s1, s2, s3 = struct.unpack(">4I", b)
        s0 ^= k[0][0]; s1 ^= k[0][1]; s2 ^= k[0][2]; s3 ^= k[0][3]
        for r in range(1, self.nr):
            rk = k[r]
            a0 = t0[s0 >> 24] ^ t1[(s1 >> 16) & 255] ^ t2[(s2 >> 8) & 255] ^ t3[s3 & 255] ^ rk[0]
            a1 = t0[s1 >> 24] ^ t1[(s2 >> 16) & 255] ^ t2[(s3 >> 8) & 255] ^ t3[s0 & 255] ^ rk[1]
            a2 = t0[s2 >> 24] ^ t1[(s3 >> 16) & 255] ^ t2[(s0 >> 8) & 255] ^ t3[s1 & 255] ^ rk[2]
            a3 = t0[s3 >> 24] ^ t1[(s0 >> 16) & 255] ^ t2[(s1 >> 8) & 255] ^ t3[s2 & 255] ^ rk[3]
            s0, s1, s2, s3 = a0, a1, a2, a3
        S = _SBOX
        rk = k[self.nr]
        out = []
        for a, b_, c, d, x in ((s0, s1, s2, s3, rk[0]), (s1, s2, s3, s0, rk[1]), (s2, s3, s0, s1, rk[2]), (s3, s0, s1, s2, rk[3])):
            out.append(((S[a >> 24] << 24) | (S[(b_ >> 16) & 255] << 16) | (S[(c >> 8) & 255] << 8) | S[d & 255]) ^ x)
        return struct.pack(">4I", *out)

    def decrypt_block(self, b):
        t0, t1, t2, t3 = _TD
        k = self.dk
        s0, s1, s2, s3 = struct.unpack(">4I", b)
        s0 ^= k[0][0]; s1 ^= k[0][1]; s2 ^= k[0][2]; s3 ^= k[0][3]
        for r in range(1, self.nr):
            rk = k[r]
            a0 = t0[s0 >> 24] ^ t1[(s3 >> 16) & 255] ^ t2[(s2 >> 8) & 255] ^ t3[s1 & 255] ^ rk[0]
            a1 = t0[s1 >> 24] ^ t1[(s0 >> 16) & 255] ^ t2[(s3 >> 8) & 255] ^ t3[s2 & 255] ^ rk[1]
            a2 = t0[s2 >> 24] ^ t1[(s1 >> 16) & 255] ^ t2[(s0 >> 8) & 255] ^ t3[s3 & 255] ^ rk[2]
            a3 = t0[s3 >> 24] ^ t1[(s2 >> 16) & 255] ^ t2[(s1 >> 8) & 255] ^ t3[s0 & 255] ^ rk[3]
            s0, s1, s2, s3 = a0, a1, a2, a3
        S = _INV
        rk = k[self.nr]
        out = []
        for a, b_, c, d, x in ((s0, s3, s2, s1, rk[0]), (s1, s0, s3, s2, rk[1]), (s2, s1, s0, s3, rk[2]), (s3, s2, s1, s0, rk[3])):
            out.append(((S[a >> 24] << 24) | (S[(b_ >> 16) & 255] << 16) | (S[(c >> 8) & 255] << 8) | S[d & 255]) ^ x)
        return struct.pack(">4I", *out)


_IV = b"\xa6" * 8


def aes_unwrap(kek, wrapped):
    """RFC 3394 key unwrap. Raises WrongKey when the integrity check fails."""
    n = len(wrapped) // 8 - 1
    if n < 1 or len(wrapped) % 8:
        raise WrongKey("wrapped key has a bad length")
    c = _AES(kek)
    a = wrapped[:8]
    r = [wrapped[8 * (i + 1):8 * (i + 2)] for i in range(n)]
    for j in range(5, -1, -1):
        for i in range(n, 0, -1):
            t = n * j + i
            a = (int.from_bytes(a, "big") ^ t).to_bytes(8, "big")
            b = c.decrypt_block(a + r[i - 1])
            a, r[i - 1] = b[:8], b[8:]
    if a != _IV:
        raise WrongKey("key unwrap check failed")
    return b"".join(r)


def aes_wrap(kek, key):
    """RFC 3394 key wrap (used by the test fixture builder)."""
    n = len(key) // 8
    c = _AES(kek)
    a = _IV
    r = [key[8 * i:8 * i + 8] for i in range(n)]
    for j in range(6):
        for i in range(1, n + 1):
            b = c.encrypt_block(a + r[i - 1])
            t = n * j + i
            a = (int.from_bytes(b[:8], "big") ^ t).to_bytes(8, "big")
            r[i - 1] = b[8:]
    return a + b"".join(r)


def _py_cbc_decrypt(key, data, iv=bytes(16)):
    c = _AES(key)
    out = bytearray()
    prev = iv
    dec = c.decrypt_block
    for i in range(0, len(data) - len(data) % 16, 16):
        blk = data[i:i + 16]
        p = dec(blk)
        out += bytes(x ^ y for x, y in zip(p, prev))
        prev = blk
    return bytes(out)


def _py_cbc_encrypt(key, data, iv=bytes(16)):
    c = _AES(key)
    out = bytearray()
    prev = iv
    for i in range(0, len(data), 16):
        blk = bytes(x ^ y for x, y in zip(data[i:i + 16], prev))
        prev = c.encrypt_block(blk)
        out += prev
    return bytes(out)


_ENGINE = None


def engine():
    """Which bulk AES engine is in use: cryptography, openssl or python."""
    global _ENGINE
    if _ENGINE is None:
        _ENGINE = "python"
        if os.environ.get("PBX_AES_ENGINE") in ("python", "openssl", "cryptography"):
            _ENGINE = os.environ["PBX_AES_ENGINE"]
            return _ENGINE
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher  # noqa: F401
            _ENGINE = "cryptography"
        except Exception:
            exe = shutil.which("openssl")
            if exe:
                try:
                    k = bytes(range(32))
                    got = subprocess.run([exe, "enc", "-d", "-aes-256-cbc", "-K", k.hex(), "-iv", "00" * 16, "-nopad"],
                                         input=_py_cbc_encrypt(k, b"x" * 32), capture_output=True, timeout=20).stdout
                    if got == b"x" * 32:
                        _ENGINE = "openssl"
                except Exception:
                    pass
    return _ENGINE


def cbc_decrypt(key, data, iv=bytes(16)):
    """AES-CBC decrypt without removing padding. Uses the fastest engine available."""
    data = data[:len(data) - len(data) % 16]
    if not data:
        return b""
    e = engine()
    if e == "cryptography":
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        d = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        return d.update(data) + d.finalize()
    if e == "openssl" and len(data) > 4096:
        r = subprocess.run(["openssl", "enc", "-d", "-aes-%d-cbc" % (len(key) * 8), "-K", key.hex(), "-iv", iv.hex(), "-nopad"],
                           input=data, capture_output=True)
        if r.returncode == 0 and len(r.stdout) == len(data):
            return r.stdout
    return _py_cbc_decrypt(key, data, iv)


def cbc_encrypt(key, data, iv=bytes(16)):
    """AES-CBC encrypt of block-aligned data (test fixtures only)."""
    if len(data) % 16:
        raise ValueError("data must be padded to 16 bytes")
    return _py_cbc_encrypt(key, data, iv)
