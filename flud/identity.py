"""
identity.py -- node identity for the flud transport.

Each node has an Ed25519 signing key; its node ID is SHA-256(raw public key)
(256 bits, the same ID space the Kademlia layer already uses).  The key
signs the transport handshake and certifies a separate TLS key, so a connection to a node is pinned to its ID: a peer can't
claim an ID without holding the matching private key.

An X25519 key is kept alongside for sealing data to this node (file keys,
in the data-pipeline format).

PeerKey is the public half as seen by other nodes -- it replaces the RSA
public keys (and the ~617-digit decimal modulus) that used to travel in
every request.  On the wire a peer key is its 64-char hex public key.
"""

import datetime
import hashlib
import os
import ssl

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.x509.oid import NameOID, ObjectIdentifier

_RAW = serialization.Encoding.Raw
_RAWPUB = serialization.PublicFormat.Raw
_RAWPRIV = serialization.PrivateFormat.Raw
_NOENC = serialization.NoEncryption()

IDENTITY_OID = ObjectIdentifier("2.25.307333402209621174696551264363555181257")

AUTH_CONTEXT = b"flud-transport-auth-v1"


def node_id_for(pub_bytes):
    """Hex node ID (64 chars) for a raw Ed25519 public key."""
    return hashlib.sha256(pub_bytes).hexdigest()


def group_proof(pub_hex, group_secret):
    """Proof of group membership bound to a node's public key: knowing the
    group's private ID lets any member compute (and check) it."""
    return hashlib.sha256((pub_hex + str(group_secret)).encode("utf-8")).hexdigest()


class PeerKey:
    """A remote node's public identity."""

    __slots__ = ("pub", "_id")

    def __init__(self, pub_bytes):
        if len(pub_bytes) != 32:
            raise ValueError("peer key must be 32 bytes")
        self.pub = bytes(pub_bytes)
        self._id = None

    @classmethod
    def from_wire(cls, value):
        if isinstance(value, PeerKey):
            return value
        if isinstance(value, (bytes, bytearray)):
            if len(value) == 32:
                return cls(value)
            value = value.decode("ascii")
        if isinstance(value, str):
            return cls(bytes.fromhex(value))
        raise TypeError("can't build a PeerKey from %r" % type(value))

    def wire(self):
        return self.pub.hex()

    def id(self):
        """Hex node ID, as FludRSA.id() used to provide."""
        if self._id is None:
            self._id = node_id_for(self.pub)
        return self._id

    def int_id(self):
        return int(self.id(), 16)

    def verify(self, signature, message):
        try:
            Ed25519PublicKey.from_public_bytes(self.pub).verify(signature, message)
            return True
        except InvalidSignature:
            return False

    def __eq__(self, other):
        return isinstance(other, PeerKey) and other.pub == self.pub

    def __hash__(self):
        return hash(self.pub)

    def __repr__(self):
        return "PeerKey(%s...)" % self.id()[:8]


class NodeIdentity:
    def __init__(self, signing_key, sealing_key):
        self._sk = signing_key
        self._xk = sealing_key
        self.pub = signing_key.public_key().public_bytes(_RAW, _RAWPUB)
        self.xpub = sealing_key.public_key().public_bytes(_RAW, _RAWPUB)
        self.peer_key = PeerKey(self.pub)
        self.node_id = node_id_for(self.pub)
        self._cert_paths = None

    # -- persistence ---------------------------------------------------------
    @classmethod
    def generate(cls):
        return cls(Ed25519PrivateKey.generate(), X25519PrivateKey.generate())

    @classmethod
    def load_or_create(cls, path):
        """Loads the identity from `path` (two hex lines: Ed25519 seed,
        X25519 private key), creating and saving a new one if absent."""
        if os.path.exists(path):
            with open(path, "r") as f:
                return cls.from_text(f.read())
        ident = cls.generate()
        ident.save(path)
        return ident

    @classmethod
    def from_text(cls, text):
        signing, sealing = (line.strip() for line in text.splitlines() if line.strip())
        return cls(Ed25519PrivateKey.from_private_bytes(bytes.fromhex(signing)),
                   X25519PrivateKey.from_private_bytes(bytes.fromhex(sealing)))

    def save(self, path):
        raw_sk = self._sk.private_bytes(_RAW, _RAWPRIV, _NOENC)
        raw_xk = self._xk.private_bytes(_RAW, _RAWPRIV, _NOENC)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(raw_sk.hex() + "\n" + raw_xk.hex() + "\n")
            f.flush()
            os.fsync(f.fileno())

    def secret_seed(self):
        """The raw Ed25519 private seed.  Used to derive local secrets
        (e.g. the record vault key); never sent anywhere."""
        return self._sk.private_bytes(_RAW, _RAWPRIV, _NOENC)

    # -- signing -------------------------------------------------------------
    def sign(self, message):
        return self._sk.sign(message)

    def x25519_exchange(self, peer_xpub):
        return self._xk.exchange(X25519PublicKey.from_public_bytes(peer_xpub))

    # -- TLS -----------------------------------------------------------------
    def tls_cert_paths(self, directory):
        """Writes a certificate for a separate TLS key, signed by this identity
        and returns (cert_path, key_path) for ssl.load_cert_chain."""
        if self._cert_paths is not None:
            return self._cert_paths
        os.makedirs(directory, mode=0o700, exist_ok=True)
        cert_path = os.path.join(directory, "node-cert.pem")
        key_path = os.path.join(directory, "node-key.pem")
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,
                "flud-" + self.node_id[:16])])
        now = datetime.datetime.now(datetime.timezone.utc)
        tls_key = Ed25519PrivateKey.generate()
        cert = (x509.CertificateBuilder()
                .subject_name(name).issuer_name(name)
                .public_key(tls_key.public_key())
                .add_extension(x509.UnrecognizedExtension(IDENTITY_OID, self.pub),
                               critical=False)
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - datetime.timedelta(days=1))
                .not_valid_after(now + datetime.timedelta(days=3650))
                .sign(self._sk, None))
        with open(cert_path, "wb") as f:
            f.write(cert.public_bytes(serialization.Encoding.PEM))
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(tls_key.private_bytes(serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8, _NOENC))
        self._cert_paths = (cert_path, key_path)
        return self._cert_paths

    def server_ssl_context(self, directory):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.load_cert_chain(*self.tls_cert_paths(directory))
        return ctx

    @staticmethod
    def client_ssl_context():
        # Peer certificates are self-signed; authenticity comes from pinning
        # the certificate's key to the expected node ID (see peer_key_from_ssl)
        # plus the in-channel signed handshake, not from a CA.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx


def peer_key_from_ssl(ssl_object):
    """Extracts the Ed25519 PeerKey from a TLS peer's certificate."""
    der = ssl_object.getpeercert(binary_form=True)
    if not der:
        raise ValueError("peer presented no certificate")
    cert = x509.load_der_x509_certificate(der)
    try:
        identity = cert.extensions.get_extension_for_oid(IDENTITY_OID).value.value
    except x509.ExtensionNotFound:
        # Earlier v3 certificates used the identity itself as the TLS key.
        identity = None
    if identity is not None:
        key = Ed25519PublicKey.from_public_bytes(identity)
        key.verify(cert.signature, cert.tbs_certificate_bytes)
        return PeerKey(identity)
    pub = cert.public_key()
    if not isinstance(pub, Ed25519PublicKey):
        raise ValueError("peer certificate key is not Ed25519")
    return PeerKey(pub.public_bytes(_RAW, _RAWPUB))


def auth_message(server_pub, server_nonce, client_pub, client_port):
    """What a connecting client signs: binds its key to this specific
    server (so a relayed challenge fails), this connection's fresh nonce
    (no replay), and the port it advertises for inbound connections."""
    return b"|".join([AUTH_CONTEXT, server_pub, server_nonce, client_pub,
            str(int(client_port)).encode("ascii")])
