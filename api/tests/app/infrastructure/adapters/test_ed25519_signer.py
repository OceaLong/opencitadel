"""Ed25519 evidence signer: signs exact bytes, verifies with the published public key."""

import pytest

from app.application.ports.reporting import EvidenceSignerPort
from app.infrastructure.adapters.ed25519_evidence_signer import (
    Ed25519EvidenceSigner,
    Ed25519KeyAlgorithm,
    verify_ed25519,
)
from app.infrastructure.adapters.reporting_ports import HmacEvidenceSigner


def test_sign_and_verify_with_public_key():
    algorithm = Ed25519KeyAlgorithm()
    private_key = algorithm.generate_private_key()
    signer = algorithm.signer(key_id="ed25519-test", private_key=private_key)
    manifest = b'{\n  "session_id": "s-1"\n}'

    signature = signer.sign(manifest)

    assert isinstance(signer, EvidenceSignerPort)
    assert (signer.algorithm, signer.key_id) == ("ed25519", "ed25519-test")
    assert len(bytes.fromhex(signature)) == 64
    # Deterministic (RFC 8032): the same bytes give the same signature.
    assert signer.sign(manifest) == signature
    public_key = algorithm.public_key(private_key)
    assert signer.public_key == public_key
    assert len(public_key) == 32
    assert verify_ed25519(public_key=public_key, payload=manifest, signature_hex=signature)
    # One changed byte, a foreign key or a malformed signature fail verification.
    assert not verify_ed25519(
        public_key=public_key, payload=manifest + b" ", signature_hex=signature
    )
    other = algorithm.public_key(algorithm.generate_private_key())
    assert not verify_ed25519(public_key=other, payload=manifest, signature_hex=signature)
    assert not verify_ed25519(public_key=public_key, payload=manifest, signature_hex="zz")


def test_private_key_is_validated_and_never_rendered():
    with pytest.raises(ValueError, match="32 bytes") as error:
        Ed25519EvidenceSigner(key_id="k", private_key=b"\x01" * 31)
    assert "\\x01" not in str(error.value)
    private_key = Ed25519KeyAlgorithm().generate_private_key()
    signer = Ed25519EvidenceSigner(key_id="k", private_key=private_key)
    assert repr(signer) == "Ed25519EvidenceSigner(key_id='k')"
    assert private_key.hex() not in repr(signer)


def test_hmac_signer_declares_its_algorithm():
    assert HmacEvidenceSigner(key_id="primary", secret="s").algorithm == "hmac-sha256"
