"""Password-protected node recovery credentials."""

import os
from ast import literal_eval
from configparser import ConfigParser
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from flud.fencode import fdecode, fencode

_CONTEXT = b"flud-recovery-credentials-v1"


def _key(passphrase, salt):
    if isinstance(passphrase, str):
        passphrase = passphrase.encode("utf-8")
    if not passphrase:
        raise ValueError("a recovery passphrase is required")
    return Scrypt(salt=salt, length=32, n=2**17, r=8, p=1).derive(passphrase)


def encrypt_credentials(credentials, passphrase):
    salt, nonce = os.urandom(16), os.urandom(12)
    encrypted = AESGCM(_key(passphrase, salt)).encrypt(
            nonce, fencode(credentials).encode("utf-8"), _CONTEXT)
    return fencode(salt + nonce + encrypted)


def decrypt_credentials(payload, passphrase):
    envelope = fdecode(payload.strip())
    if not isinstance(envelope, bytes) or len(envelope) < 44:
        raise ValueError("invalid recovery credential envelope")
    salt, nonce, encrypted = envelope[:16], envelope[16:28], envelope[28:]
    decoded = AESGCM(_key(passphrase, salt)).decrypt(nonce, encrypted, _CONTEXT)
    return fdecode(decoded)


def export_credentials(home, bundle, passphrase):
    """Write an encrypted recovery bundle from a Flud home."""
    home = Path(home)
    config = ConfigParser(interpolation=None)
    with (home / "flud.conf").open() as source:
        config.read_file(source)
    section = config["identification"]
    credentials = literal_eval(section["Kr"])
    credentials["g"] = section["groupIDr"]
    credentials["id"] = (home / "identity.key").read_text()
    payload = encrypt_credentials(credentials, passphrase)
    fd = os.open(bundle, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as output:
        output.write(payload + "\n")
        output.flush()
        os.fsync(output.fileno())


def restore_credentials(home, payload, passphrase):
    """Initialize a new Flud home from an authenticated recovery bundle."""
    from flud.FludCrypto import FludRSA
    from flud.identity import NodeIdentity

    recovered = decrypt_credentials(payload, passphrase)
    identity = NodeIdentity.from_text(recovered.pop("id"))
    group_secret = recovered.pop("g")
    rsa_key = FludRSA.importPrivateKey(recovered)
    config = ConfigParser(interpolation=None)
    config["identification"] = {
        "groupIDr": group_secret,
        "Kr": repr(rsa_key.exportPrivateKey()),
        "Ku": repr(rsa_key.publickey().exportPublicKey()),
    }
    home = Path(home)
    home.mkdir(mode=0o700)
    try:
        identity.save(home / "identity.key")
        fd = os.open(home / "flud.conf", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as output:
            config.write(output)
    except BaseException:
        for filename in ("identity.key", "flud.conf"):
            (home / filename).unlink(missing_ok=True)
        home.rmdir()
        raise
    return identity.node_id


def _main():
    import argparse
    from getpass import getpass
    parser = argparse.ArgumentParser(description="Export or restore Flud recovery credentials")
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export")
    export.add_argument("home", type=Path)
    export.add_argument("bundle", type=Path)
    restore = commands.add_parser("restore")
    restore.add_argument("bundle", type=Path)
    restore.add_argument("home", type=Path)
    args = parser.parse_args()
    passphrase = getpass("Recovery passphrase: ")
    if args.command == "export":
        if passphrase != getpass("Confirm recovery passphrase: "):
            parser.error("recovery passphrases differ")
        export_credentials(args.home, args.bundle, passphrase)
    else:
        print(restore_credentials(args.home, args.bundle.read_text(), passphrase))


if __name__ == "__main__":
    _main()
