"""Ed25519 evidence-manifest signing (``cryptography``).

``Ed25519EvidenceSigner`` signs the exact ``manifest.json`` bytes of an evidence
package; the signature is hex. ``Ed25519KeyAlgorithm`` is the key-material port
of ``EvidenceSigningKeyring``: generate a private key, derive its public key and
build a signer. Private key bytes only ever pass through these objects in
memory; neither ``repr`` nor any exception carries them.
"""

from __future__ import annotations

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from app.application.ports.reporting import EvidenceSignerPort

ED25519 = "ed25519"
ED25519_KEY_BYTES = 32


def _private_key(raw: bytes | bytearray) -> Ed25519PrivateKey:
    if len(raw) != ED25519_KEY_BYTES:
        raise ValueError("Ed25519 private key must be 32 bytes")
    return Ed25519PrivateKey.from_private_bytes(raw)


class Ed25519EvidenceSigner(EvidenceSignerPort):
    __slots__ = ("_key_id", "_private_key")

    algorithm = ED25519

    def __init__(self, *, key_id: str, private_key: bytes | bytearray) -> None:
        self._key_id = key_id
        self._private_key = _private_key(private_key)

    def __repr__(self) -> str:
        return f"Ed25519EvidenceSigner(key_id={self._key_id!r})"

    @property
    def key_id(self) -> str:
        return self._key_id

    @property
    def public_key(self) -> bytes:
        return self._private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)

    def sign(self, payload: bytes) -> str:
        return self._private_key.sign(payload).hex()


class Ed25519KeyAlgorithm:
    """Key material for ``EvidenceSigningKeyring`` (raw 32-byte keys)."""

    __slots__ = ()

    algorithm = ED25519

    def generate_private_key(self) -> bytes:
        return Ed25519PrivateKey.generate().private_bytes(
            Encoding.Raw, PrivateFormat.Raw, NoEncryption()
        )

    def public_key(self, private_key: bytes | bytearray) -> bytes:
        return _private_key(private_key).public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)

    def signer(self, *, key_id: str, private_key: bytes | bytearray) -> Ed25519EvidenceSigner:
        return Ed25519EvidenceSigner(key_id=key_id, private_key=private_key)


def verify_ed25519(*, public_key: bytes, payload: bytes, signature_hex: str) -> bool:
    """Offline check of an evidence signature against a published public key."""
    try:
        signature = bytes.fromhex(signature_hex)
        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, payload)
    except (ValueError, InvalidSignature):
        return False
    return True
