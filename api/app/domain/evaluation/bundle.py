"""Portable suite bundle (schema v1): one JSON manifest plus content-addressed objects.

A bundle is untrusted input on import. The manifest only names objects by digest
(``objects/<sha256>``); every identity, scope or owner in it is re-bound to the
importing caller, and every digest is recomputed before anything is written.
"""

import re
from typing import Literal
from uuid import UUID

from pydantic import Field, JsonValue, model_validator

from app.domain.evaluation.dataset import MAX_IMPORT_BYTES, ImmutableModel
from app.domain.evaluation.recording import MAX_RECORDING_BYTES

BUNDLE_SCHEMA_VERSION = 1
MANIFEST_NAME = "bundle.json"
OBJECTS_DIR = "objects"
DIGEST_PATTERN = r"^[0-9a-f]{64}$"
# Use with fullmatch only: "$" would also accept a trailing newline.
OBJECT_PATH = re.compile(r"objects/[0-9a-f]{64}")

# Explicit caps, reusing the existing per-kind object limits.
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
# A dataset case manifest object may reach 2 * MAX_IMPORT_BYTES (dataset_service._put).
MAX_OBJECT_BYTES = 2 * MAX_IMPORT_BYTES
MAX_RECORDING_OBJECT_BYTES = MAX_RECORDING_BYTES
# Cassettes are kept as JSON rows; bounded like one recording object.
MAX_CASSETTE_BYTES = MAX_RECORDING_BYTES
MAX_BUNDLE_BYTES = 256 * 1024 * 1024  # total uncompressed bytes (manifest + objects)
MAX_ARCHIVE_BYTES = MAX_BUNDLE_BYTES  # compressed upload limit
MAX_BUNDLE_OBJECTS = 20_000
MAX_ARCHIVE_ENTRIES = MAX_BUNDLE_OBJECTS + 2  # bundle.json + optional objects/ directory entry
# Central directory bytes per accepted entry: 46-byte header + name (<= 80) + extras (<= 32).
MAX_CENTRAL_DIRECTORY_BYTES = MAX_ARCHIVE_ENTRIES * (46 + 80 + 32)
# At most this many bundle imports/exports hold their in-memory working set at once.
MAX_CONCURRENT_BUNDLE_OPERATIONS = 2
# Inflation beyond this ratio (checked once an entry passes 1 MiB) is a zip bomb; the
# byte caps above already bound the damage, so the ratio only cuts work short.
MAX_COMPRESSION_RATIO = 1000
COMPRESSION_RATIO_FLOOR = 1024 * 1024

# Deployment-private locators never leave the source deployment.
PUBLIC_IDENTITY_FIELDS = ("model_id", "configured_model", "provider")
PUBLIC_SNAPSHOT_FIELDS = (
    "settings",
    "capabilities",
    "prompt_digest",
    "skill_digest",
    "contract_digest",
    "legacy_catalog_fingerprint",
)


def object_path(digest: str) -> str:
    return OBJECTS_DIR + "/" + digest


def public_config_snapshot(snapshot) -> dict:
    """Portable, secret-free projection of a resolved configuration snapshot.

    Drops credential/endpoint locators, prices, policy revisions, budgets, prompt
    text, skill bodies and contract bodies; keeps only identity names and digests
    the importer re-derives in its own scope.
    """
    identity = snapshot.get("identity") if isinstance(snapshot, dict) else None
    if not isinstance(identity, dict):
        raise TypeError("config_snapshot_invalid")
    return {
        "identity": {key: identity.get(key) for key in PUBLIC_IDENTITY_FIELDS},
        **{key: snapshot.get(key) for key in PUBLIC_SNAPSHOT_FIELDS},
    }


class _Entry(ImmutableModel):
    """Read-only mapping access keeps manifest consumers simple (``entry["digest"]``)."""

    def __getitem__(self, key):
        if key not in type(self).model_fields:
            raise KeyError(key)
        return getattr(self, key)


class BundleObject(_Entry):
    digest: str = Field(pattern=DIGEST_PATTERN)
    size_bytes: int = Field(gt=0, le=MAX_RECORDING_OBJECT_BYTES)
    path: str

    @model_validator(mode="after")
    def addressed(self):
        if self.path != object_path(self.digest):
            raise ValueError("bundle_object_path_invalid")
        return self


class BundleSuite(_Entry):
    name: str = Field(min_length=1, max_length=255)
    fingerprint: str = Field(pattern=DIGEST_PATTERN)
    definition: dict[str, JsonValue]


class BundleCase(_Entry):
    """Exactly the persisted membership facts that dataset_membership_digest covers."""

    id: UUID
    revision: int = Field(ge=1)
    case_key: str = Field(min_length=1, max_length=255)
    object_id: UUID
    object_index: int = Field(ge=0, le=999)
    digest: str = Field(pattern=DIGEST_PATTERN)


class BundleDataset(_Entry):
    name: str = Field(min_length=1, max_length=255)
    version_id: UUID
    revision: int = Field(ge=1)
    membership_digest: str = Field(pattern=DIGEST_PATTERN)
    cases: tuple[BundleCase, ...] = Field(min_length=1, max_length=1000)


class BundleConfig(_Entry):
    version_id: UUID
    name: str = Field(min_length=1, max_length=255)
    fingerprint: str = Field(pattern=DIGEST_PATTERN)
    selection: dict[str, JsonValue]
    snapshot: dict[str, JsonValue]


class BundleRubric(_Entry):
    version_id: UUID
    name: str = Field(min_length=1, max_length=255)
    fingerprint: str = Field(pattern=DIGEST_PATTERN)
    definition: dict[str, JsonValue]


class BundleRecording(_Entry):
    manifest: dict[str, JsonValue]
    objects: tuple[BundleObject, ...] = Field(max_length=10_000)


class BundleCassette(_Entry):
    digest: str = Field(pattern=DIGEST_PATTERN)
    path: str

    @model_validator(mode="after")
    def addressed(self):
        if self.path != object_path(self.digest):
            raise ValueError("bundle_object_path_invalid")
        return self


class PendingCase(_Entry):
    """A gate case that cannot run yet (for example ``blocked_by: phase-3``)."""

    case_key: str = Field(min_length=1, max_length=255)
    blocked_by: str = Field(min_length=1, max_length=64)
    reason: str | None = Field(default=None, min_length=1, max_length=500)


class BundleManifest(ImmutableModel):
    schema_version: Literal[1] = BUNDLE_SCHEMA_VERSION
    suite: BundleSuite
    dataset: BundleDataset
    configs: tuple[BundleConfig, ...] = Field(min_length=2, max_length=6)
    rubric: BundleRubric
    recordings: tuple[BundleRecording, ...] = Field(default=(), max_length=100)
    cassettes: tuple[BundleCassette, ...] = Field(default=(), max_length=100)
    judge_cassettes: tuple[BundleCassette, ...] = Field(default=(), max_length=10_000)
    pending_cases: tuple[PendingCase, ...] = Field(default=(), max_length=1000)

    @model_validator(mode="after")
    def unique(self):
        def distinct(values):
            values = list(values)
            return len(values) == len(set(values))

        if not (
            distinct(c.version_id for c in self.configs)
            and distinct(c.digest for c in self.cassettes)
            and distinct(c.digest for c in self.judge_cassettes)
            and distinct(p.case_key for p in self.pending_cases)
            and distinct(c.case_key for c in self.dataset.cases)
            and distinct(c.id for c in self.dataset.cases)
        ):
            raise ValueError("bundle_duplicate_entry")
        return self


class BundleBusy(RuntimeError):
    """Too many bundle operations in this process; retry later (never queued)."""


class ImportedSuite(ImmutableModel):
    suite_version_id: UUID
    fingerprint: str
    membership_digest: str
