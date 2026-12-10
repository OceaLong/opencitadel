"""Deployment key-encryption key (``SECRETS_KEK``) for integration secrets.

Fernet with the same key derivation as ``ApiKeyCipher`` (see
``api_key_cipher._derive_fernet_key``). The current key encrypts; previous keys
(``SECRETS_PREVIOUS_KEKS``) only decrypt, until a rotation has re-encrypted
every row. Key material, plaintext and ciphertext are never logged nor carried
by an exception.
"""

import hashlib
import hmac
from collections.abc import Mapping

from cryptography.fernet import Fernet, InvalidToken

from app.application.ports.crypto import SecretCipherError
from app.application.services.integration_secret_service import IntegrationSecretsUnavailable
from app.infrastructure.security.api_key_cipher import _derive_fernet_key
from core.config import KEK_GENERATION_HINT, is_valid_kek_id, kek_material_problem

# Key check value (KCV): HMAC-SHA256 keyed with the derived Fernet key over a
# fixed label and the kek id. It identifies which key an id stands for without
# revealing it (HMAC is one-way), and binds the value to its id.
_KCV_LABEL = b"opencitadel:integration-secrets:kek-check:v1:"


def _check_value(fernet_key: bytes, kek_id: str) -> bytes:
    return hmac.new(fernet_key, _KCV_LABEL + kek_id.encode(), hashlib.sha256).digest()


class KekUnavailableError(IntegrationSecretsUnavailable, ValueError):
    """``SECRETS_KEK`` is not configured."""


class KekDecryptError(SecretCipherError):
    """A ciphertext cannot be decrypted with the configured KEKs."""

    def __init__(self, message: str, *, kek_id: str) -> None:
        super().__init__(message)
        self.kek_id = kek_id


class KekCipher:
    __slots__ = ("_check_values", "_current_kek_id", "_fernets")

    def __init__(self, *, kek: str, kek_id: str, previous: Mapping[str, str]) -> None:
        if not kek:
            raise KekUnavailableError("SECRETS_KEK 未配置，无法加解密集成凭据")
        if not is_valid_kek_id(kek_id):
            raise ValueError("SECRETS_KEK_ID 是无效的 kek id（1-32 位小写字母、数字、- 或 _）")
        # _derive_fernet_key is a single SHA-256: the input must already be key material.
        if problem := kek_material_problem(kek):
            raise ValueError(f"SECRETS_KEK {problem}; generate it with {KEK_GENERATION_HINT}")
        # Validate every id before interpolating any (a swapped map holds keys as ids).
        if not all(is_valid_kek_id(previous_id) for previous_id in previous):
            raise ValueError('SECRETS_PREVIOUS_KEKS 含无效的 kek id（格式 {"<id>": "<key>"}）')
        keys = {kek_id: _derive_fernet_key(kek)}
        for previous_id, previous_kek in previous.items():
            if not previous_kek:
                raise ValueError(f"历史 kek id[{previous_id}]未配置密钥")
            if problem := kek_material_problem(previous_kek):
                raise ValueError(f"SECRETS_PREVIOUS_KEKS[{previous_id}] {problem}")
            if previous_id == kek_id:
                raise ValueError("当前 kek id 不能同时出现在历史 KEK 中")
            keys[previous_id] = _derive_fernet_key(previous_kek)
        self._current_kek_id = kek_id
        self._fernets = {key_id: Fernet(key) for key_id, key in keys.items()}
        self._check_values = {key_id: _check_value(key, key_id) for key_id, key in keys.items()}

    def __repr__(self) -> str:
        return (
            f"KekCipher(current_kek_id={self._current_kek_id!r}, kek_ids={sorted(self._fernets)!r})"
        )

    @property
    def current_kek_id(self) -> str:
        return self._current_kek_id

    @property
    def readable_kek_ids(self) -> frozenset[str]:
        return frozenset(self._fernets)

    def check_value(self, kek_id: str) -> bytes:
        """Key check value of the key configured under ``kek_id`` (not secret)."""
        return self._check_values[kek_id]

    def encrypt(self, plain: bytes) -> tuple[bytes, str]:
        return self._fernets[self._current_kek_id].encrypt(plain), self._current_kek_id

    def decrypt(self, cipher: bytes, kek_id: str) -> bytes:
        fernet = self._fernets.get(kek_id)
        if fernet is None:
            raise KekDecryptError(f"未配置 kek id[{kek_id}]，无法解密集成凭据", kek_id=kek_id)
        try:
            return fernet.decrypt(cipher)
        except InvalidToken:
            # ``from None``: the Fernet error carries no data, but never chain it.
            raise KekDecryptError(f"无法使用 kek id[{kek_id}]解密集成凭据", kek_id=kek_id) from None


class UnavailableKekCipher:
    """Stand-in when ``SECRETS_KEK`` is empty (development/test only: production
    refuses to start). Every use fails with a clear ``KekUnavailableError``."""

    __slots__ = ()

    @property
    def current_kek_id(self) -> str:
        raise KekUnavailableError("SECRETS_KEK 未配置，无法加解密集成凭据")

    @property
    def readable_kek_ids(self) -> frozenset[str]:
        raise KekUnavailableError("SECRETS_KEK 未配置，无法加解密集成凭据")

    def check_value(self, kek_id: str) -> bytes:
        raise KekUnavailableError("SECRETS_KEK 未配置，无法加解密集成凭据")

    def encrypt(self, plain: bytes) -> tuple[bytes, str]:
        raise KekUnavailableError("SECRETS_KEK 未配置，无法加解密集成凭据")

    def decrypt(self, cipher: bytes, kek_id: str) -> bytes:
        raise KekUnavailableError("SECRETS_KEK 未配置，无法加解密集成凭据")


def kek_cipher_from_settings(
    *, kek: str, kek_id: str, previous: Mapping[str, str]
) -> "KekCipher | UnavailableKekCipher":
    if not kek:
        return UnavailableKekCipher()
    return KekCipher(kek=kek, kek_id=kek_id, previous=previous)
