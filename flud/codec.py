"""
codec.py -- in-memory segment encryption and erasure coding.

A file's data is cut into segments (<= SEGMENT_SIZE plaintext bytes).  Each
segment is processed independently, entirely in memory, in one pass:

    segK  = HMAC-SHA256(convergence_secret, plaintext)        convergent key
    SI    = SHA-256("flud-si-v1" || segK)                     storage index
    ct    = AES-256-GCM(segK, nonce=0, plaintext, aad=SI)     authenticated
    shares= zfec(k, n).encode(ct split into k pieces)         n shares
    share = header(k, n, shnum, ct_len) || piece
    key   = fencode(SHA-256(share))                           content address

Convergent encryption: identical plaintext under the same convergence
secret yields an identical key, ciphertext, shares and share keys -- so a
re-stored or partially modified file only uploads segments that changed,
and identical content stored by different nodes is stored once by each
storage node.  The deterministic GCM nonce is safe because a key is only
ever reused with the identical plaintext.  The convergence secret is
derived from the group's private ID: anyone outside the group can't run
confirmation-of-file attacks against stored shares; members of a group can
(the usual convergent-encryption trade-off -- documented in
flud/docs/file-operation-performance.md).

The GCM tag authenticates every decrypted segment, and every share is
checked against its content address before use, so corrupt or malicious
shares are detected and replaced with others.

zfec and AES-GCM both release the GIL, so segments are processed on a
thread pool (see encode_segment / decode_segment) without blocking the
event loop.
"""

import hashlib
import hmac
import struct

import zfec
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from flud.fencode import fencode

SEGMENT_SIZE = 4 * 1024 * 1024
DEFAULT_K = 15
DEFAULT_N = 30     # 15 parity shares: survives 15 simultaneous node losses, 2x

_NONCE = b"\x00" * 12
_SHARE_MAGIC = b"FS1"
_SHARE_HDR = struct.Struct(">3sBBBQ")   # magic, k, n, shnum, ct_len
SHARE_HEADER_LEN = _SHARE_HDR.size


class CorruptShare(ValueError):
    pass


class CorruptSegment(ValueError):
    pass


def convergence_secret(group_secret):
    return hashlib.sha256(b"flud-convergence-v1|" + str(group_secret).encode()).digest()


def segment_key(secret, plaintext):
    return hmac.new(secret, plaintext, hashlib.sha256).digest()


def storage_index(seg_key):
    return hashlib.sha256(b"flud-si-v1|" + seg_key).hexdigest()


def share_key(share_bytes):
    """Content address of a share, in the block-key format storage nodes
    verify (fencode of the SHA-256 as an int)."""
    return fencode(int(hashlib.sha256(share_bytes).hexdigest(), 16))


def code_params(n_nodes, k=DEFAULT_K, n=DEFAULT_N):
    """Coding parameters for a network with n_nodes candidate storage nodes.
    Shares go to distinct nodes when there are enough; on smaller networks
    n shrinks to the node count and k shrinks with it, keeping the code
    rate (k/n, i.e. the storage overhead and the fraction of nodes that may
    fail) rather than silently piling many shares onto few nodes."""
    if n_nodes >= n:
        return k, n
    small_n = max(2, n_nodes)
    small_k = min(small_n - 1, max(1, (small_n * k + n // 2) // n))
    return small_k, small_n


def encrypt(seg_key, plaintext, si):
    return AESGCM(seg_key).encrypt(_NONCE, plaintext, si.encode("ascii"))


def decrypt(seg_key, ciphertext, si):
    try:
        return AESGCM(seg_key).decrypt(_NONCE, ciphertext, si.encode("ascii"))
    except InvalidTag as exc:
        raise CorruptSegment("segment %s failed authentication" % si[:16]) from exc


def erasure_encode(ciphertext, k, n):
    piece = -(-len(ciphertext) // k) if ciphertext else 1
    padded = ciphertext.ljust(piece * k, b"\x00")
    blocks = [padded[i * piece:(i + 1) * piece] for i in range(k)]
    out = zfec.Encoder(k, n).encode(blocks)
    shares = []
    for shnum, block in enumerate(out):
        shares.append(_SHARE_HDR.pack(_SHARE_MAGIC, k, n, shnum, len(ciphertext))
                + bytes(block))
    return shares


def parse_share(share_bytes):
    if len(share_bytes) < SHARE_HEADER_LEN:
        raise CorruptShare("short share")
    magic, k, n, shnum, ct_len = _SHARE_HDR.unpack_from(share_bytes)
    if magic != _SHARE_MAGIC or not (0 < k <= n) or shnum >= n:
        raise CorruptShare("bad share header")
    return k, n, shnum, ct_len, share_bytes[SHARE_HEADER_LEN:]


def erasure_decode(shares):
    """shares: list of share bytes (any >= k distinct share numbers)."""
    parsed = {}
    params = None
    for share in shares:
        k, n, shnum, ct_len, body = parse_share(share)
        if params is None:
            params = (k, n, ct_len, len(body))
        elif params != (k, n, ct_len, len(body)):
            raise CorruptShare("inconsistent shares")
        parsed.setdefault(shnum, body)
    if params is None:
        raise CorruptShare("no shares")
    k, n, ct_len, _ = params
    if len(parsed) < k:
        raise CorruptShare("need %d shares, have %d" % (k, len(parsed)))
    nums = sorted(parsed)[:k]
    blocks = zfec.Decoder(k, n).decode([parsed[i] for i in nums], nums)
    return b"".join(bytes(b) for b in blocks)[:ct_len]


def encode_segment(secret, plaintext, k, n):
    """CPU-bound; run in a worker thread.  Returns (seg_key, si, shares,
    share_keys)."""
    seg_key = segment_key(secret, plaintext)
    si = storage_index(seg_key)
    ciphertext = encrypt(seg_key, plaintext, si)
    shares = erasure_encode(ciphertext, k, n)
    return seg_key, si, shares, [share_key(s) for s in shares]


def decode_segment(seg_key, si, shares):
    """CPU-bound; run in a worker thread.  Returns plaintext."""
    return decrypt(seg_key, erasure_decode(shares), si)


def verify_share(share_bytes, expected_key):
    return share_key(share_bytes) == expected_key
