"""Encrypt everything Arbiter writes into Temporal history.

Temporal stores every workflow input, activity result, signal and failure message in
its history. For Arbiter that would include the very payloads the gate flagged: source
code, secrets, personal data. This codec encrypts each payload with AES-256-GCM on the
client and worker side, so the Temporal server (and its database, and whoever operates
it) only ever stores ciphertext. Paired with the failure converter that encodes error
messages, nothing readable reaches the server except IDs, timestamps, event types and
search attributes, and Arbiter puts no payload data in those.

The key lives only with clients and workers: ``ARBITER_CODEC_KEY`` (base64, 32 bytes),
or ``~/.arbiter/codec.key``, created with mode 0600 on first use. Each ciphertext is
tagged with its key ID; ``ARBITER_CODEC_OLD_KEYS`` (comma-separated base64) keeps older
keys readable after rotation.
"""

from __future__ import annotations

import base64
import hashlib
import os
from collections.abc import Sequence
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from temporalio.api.common.v1 import Payload
from temporalio.converter import PayloadCodec

ENCODING = b"binary/encrypted"
KEY_ID = "encryption-key-id"


def key_id(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:12]


class EncryptionCodec(PayloadCodec):
    def __init__(self, key: bytes, old_keys: Sequence[bytes] = ()):
        if len(key) != 32:
            raise ValueError("codec key must be 32 bytes (AES-256)")
        self._active = key_id(key)
        self._keys = {key_id(k): AESGCM(k) for k in (key, *old_keys)}

    async def encode(self, payloads: Sequence[Payload]) -> list[Payload]:
        aes = self._keys[self._active]
        out = []
        for p in payloads:
            nonce = os.urandom(12)
            out.append(
                Payload(
                    metadata={"encoding": ENCODING, KEY_ID: self._active.encode()},
                    data=nonce + aes.encrypt(nonce, p.SerializeToString(), None),
                )
            )
        return out

    async def decode(self, payloads: Sequence[Payload]) -> list[Payload]:
        out = []
        for p in payloads:
            if p.metadata.get("encoding") != ENCODING:
                out.append(p)
                continue
            kid = p.metadata.get(KEY_ID, b"").decode()
            aes = self._keys.get(kid)
            if aes is None:
                raise ValueError(f"no codec key with id {kid!r}; set ARBITER_CODEC_OLD_KEYS")
            plain = aes.decrypt(p.data[:12], p.data[12:], None)
            decoded = Payload()
            decoded.ParseFromString(plain)
            out.append(decoded)
        return out


def default_key_path() -> Path:
    return Path(os.environ.get("ARBITER_CODEC_KEY_FILE", Path.home() / ".arbiter" / "codec.key"))


def load_key() -> bytes:
    env = os.environ.get("ARBITER_CODEC_KEY")
    if env:
        return base64.b64decode(env)
    path = default_key_path()
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(base64.b64encode(os.urandom(32)))
    return base64.b64decode(path.read_bytes().strip())


def load_codec() -> EncryptionCodec:
    old = [
        base64.b64decode(k)
        for k in os.environ.get("ARBITER_CODEC_OLD_KEYS", "").split(",")
        if k.strip()
    ]
    return EncryptionCodec(load_key(), old)
