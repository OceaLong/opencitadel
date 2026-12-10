"""Suite bundle export/import: portable, digest-verified and bound to the caller's scope.

Import treats the bundle as hostile. Archive and directory readers accept only
``bundle.json`` and ``objects/<sha256>`` regular files under explicit caps; every
fingerprint, membership digest, object digest and cassette digest is recomputed
before any write, and the whole import is one caller transaction. Identities,
scopes and owners in the bundle never select another scope's rows: every row is
written and every lookup is made in the caller's scope.

Object storage: case manifests and recording results are written under fresh
random storage keys inside the import; on any failure the transaction rolls back
and the keys written so far are deleted (best effort), so no row ever references
them and no other import shares them.
"""

import hashlib
import json
import logging
import os
import stat
import struct
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from pydantic import ValidationError

from app.application.evaluation.dataset_service import fingerprint as request_fingerprint
from app.domain.evaluation.bundle import (
    COMPRESSION_RATIO_FLOOR,
    MANIFEST_NAME,
    MAX_ARCHIVE_ENTRIES,
    MAX_BUNDLE_BYTES,
    MAX_BUNDLE_OBJECTS,
    MAX_CASSETTE_BYTES,
    MAX_CENTRAL_DIRECTORY_BYTES,
    MAX_COMPRESSION_RATIO,
    MAX_CONCURRENT_BUNDLE_OPERATIONS,
    MAX_MANIFEST_BYTES,
    MAX_OBJECT_BYTES,
    MAX_RECORDING_OBJECT_BYTES,
    OBJECT_PATH,
    OBJECTS_DIR,
    BundleBusy,
    BundleCase,
    BundleCassette,
    BundleConfig,
    BundleDataset,
    BundleManifest,
    BundleObject,
    BundleRecording,
    BundleRubric,
    BundleSuite,
    ImportedSuite,
    object_path,
    public_config_snapshot,
)
from app.domain.evaluation.cassette import JudgeCassette, ModelCassette, cassette_digest
from app.domain.evaluation.configuration import (
    ConfigVersion,
    SuiteDefinition,
    SuiteVersion,
    dataset_membership_digest,
    digest,
)
from app.domain.evaluation.dataset import CaseRevision, validate_publication
from app.domain.evaluation.errors import (
    DatasetNotFound,
    ImportInvalid,
    ReplayMismatch,
)
from app.domain.evaluation.recording import (
    MAX_RECORDING_TOTAL_BYTES,
    RecordingManifest,
    canonical,
)
from app.domain.evaluation.rubric import RubricDefinition, RubricVersion
from app.domain.models.audit_log import AuditLog
from app.domain.models.resource_pin import ResourceUnavailable

logger = logging.getLogger(__name__)

_CHUNK = 64 * 1024
MAX_JUDGE_CASSETTES = 10_000


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json(data: bytes):
    def reject(_constant):
        raise ValueError("non_finite_number")

    return json.loads(data, parse_constant=reject)


# --------------------------------------------------------------------- archives


def write_bundle_archive(source: Path, target) -> None:
    """Zip an exported bundle directory (``bundle.json`` + ``objects/*``)."""
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.write(source / MANIFEST_NAME, MANIFEST_NAME)
        for item in sorted((source / OBJECTS_DIR).iterdir()):
            archive.write(item, object_path(item.name))


def _entry_cap(name: str) -> int:
    return MAX_MANIFEST_BYTES if name == MANIFEST_NAME else MAX_OBJECT_BYTES


def _zipfile_end_record(stream):
    """The exact end record ``zipfile.ZipFile`` will use, read the way it reads it.

    Private CPython API on purpose: ``ZipFile.__init__`` calls ``_EndRecData`` and
    then materializes every central-directory record, so bounding any other reading
    of the tail (decoy EOCDs, sentinel-less ZIP64 locators) can be bypassed.
    ``test_zipfile_private_end_record_api_is_available`` fails if a Python upgrade
    removes these names, so the guard can never be silently disabled.
    """
    return (
        zipfile._EndRecData(stream),
        zipfile._ECD_SIZE,
        zipfile._ECD_ENTRIES_TOTAL,
    )


def check_central_directory(stream) -> None:
    """Bound the central directory ``ZipFile()`` would parse, before it parses it."""
    try:
        record, size_index, entries_index = _zipfile_end_record(stream)
    except (OSError, ValueError, EOFError, struct.error, zipfile.BadZipFile) as error:
        raise ImportInvalid("archive_invalid") from error
    if record is None:
        raise ImportInvalid("archive_invalid")
    if (
        record[entries_index] > MAX_ARCHIVE_ENTRIES
        or record[size_index] > MAX_CENTRAL_DIRECTORY_BYTES
    ):
        raise ImportInvalid("archive_too_many_entries")
    try:
        stream.seek(0)
    except (OSError, ValueError) as error:
        raise ImportInvalid("archive_invalid") from error


def read_bundle_archive(stream, target: Path) -> None:
    """Materialize an untrusted zip into an empty directory, entry by validated name.

    Never ``extractall``: only ``bundle.json`` and ``objects/<64-hex>`` regular
    entries are accepted, sizes are capped from the header and again while
    inflating, and a runaway compression ratio aborts before the entry is inflated.
    """
    check_central_directory(stream)
    try:
        archive = zipfile.ZipFile(stream)
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, ValueError) as error:
        raise ImportInvalid("archive_invalid") from error
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_ARCHIVE_ENTRIES:
            raise ImportInvalid("archive_too_many_entries")
        seen, files, declared = set(), [], 0
        for info in infos:
            name = info.filename
            if name in seen:
                raise ImportInvalid("archive_duplicate_entry")
            seen.add(name)
            kind = stat.S_IFMT(info.external_attr >> 16)
            if kind not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise ImportInvalid("archive_link_entry")
            if (
                name.startswith("/")
                or "\\" in name
                or ":" in name
                or any(part in ("", ".", "..") for part in name.rstrip("/").split("/"))
            ):
                raise ImportInvalid("archive_path_invalid")
            if info.is_dir():
                if name != OBJECTS_DIR + "/":
                    raise ImportInvalid("archive_unexpected_entry")
                continue
            if kind == stat.S_IFDIR:
                raise ImportInvalid("archive_unexpected_entry")
            if name != MANIFEST_NAME and not OBJECT_PATH.fullmatch(name):
                raise ImportInvalid("archive_unexpected_entry")
            if info.flag_bits & 0x1:
                raise ImportInvalid("archive_entry_encrypted")
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise ImportInvalid("archive_entry_invalid")
            if info.file_size > _entry_cap(name):
                raise ImportInvalid("archive_entry_too_large")
            declared += info.file_size
            if declared > MAX_BUNDLE_BYTES:
                raise ImportInvalid("archive_too_large")
            files.append(info)
        if MANIFEST_NAME not in seen:
            raise ImportInvalid("manifest_missing")
        (target / OBJECTS_DIR).mkdir()
        total = 0
        for info in files:
            cap = _entry_cap(info.filename)
            written = 0
            try:
                with archive.open(info) as source, open(target / info.filename, "xb") as sink:
                    while chunk := source.read(_CHUNK):
                        written += len(chunk)
                        total += len(chunk)
                        if written > info.file_size or written > cap:
                            raise ImportInvalid("archive_entry_too_large")
                        if total > MAX_BUNDLE_BYTES:
                            raise ImportInvalid("archive_too_large")
                        if (
                            written > COMPRESSION_RATIO_FLOOR
                            and written > max(info.compress_size, 1) * MAX_COMPRESSION_RATIO
                        ):
                            raise ImportInvalid("archive_compression_ratio")
                        sink.write(chunk)
            except (zipfile.BadZipFile, EOFError, OSError, ValueError) as error:
                if isinstance(error, ImportInvalid):
                    raise
                raise ImportInvalid("archive_invalid") from error
            if written != info.file_size:
                raise ImportInvalid("archive_entry_size_mismatch")


# ------------------------------------------------------------------ directories


def _read_regular(path: Path, cap: int) -> bytes:
    """Read one regular, non-linked file with a hard cap (no symlink is followed)."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as error:
        raise ImportInvalid("bundle_entry_unreadable") from error
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ImportInvalid("bundle_link_entry")
        if info.st_size > cap:
            raise ImportInvalid("bundle_entry_too_large")
        data = handle.read(cap + 1)
    if len(data) > cap:
        raise ImportInvalid("bundle_entry_too_large")
    return data


def load_bundle(path: Path) -> tuple[BundleManifest, dict[str, bytes]]:
    """Parse a bundle directory; returns the manifest and digest-verified object bytes."""
    root = Path(path)
    try:
        info = os.lstat(root)
    except OSError as error:
        raise ImportInvalid("bundle_unreadable") from error
    if not stat.S_ISDIR(info.st_mode):
        raise ImportInvalid("bundle_unreadable")
    names = set()
    with os.scandir(root) as entries:
        for entry in entries:
            if entry.name not in (MANIFEST_NAME, OBJECTS_DIR):
                raise ImportInvalid("bundle_unexpected_entry")
            if entry.is_symlink():
                raise ImportInvalid("bundle_link_entry")
            names.add(entry.name)
    if MANIFEST_NAME not in names:
        raise ImportInvalid("manifest_missing")
    blobs: dict[str, bytes] = {}
    total = 0
    if OBJECTS_DIR in names:
        if not stat.S_ISDIR(os.lstat(root / OBJECTS_DIR).st_mode):
            raise ImportInvalid("bundle_link_entry")
        with os.scandir(root / OBJECTS_DIR) as entries:
            for entry in entries:
                if not OBJECT_PATH.fullmatch(object_path(entry.name)):
                    raise ImportInvalid("bundle_unexpected_entry")
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    raise ImportInvalid("bundle_link_entry")
                if len(blobs) >= MAX_BUNDLE_OBJECTS:
                    raise ImportInvalid("bundle_too_many_objects")
                data = _read_regular(Path(entry.path), MAX_OBJECT_BYTES)
                total += len(data)
                if total > MAX_BUNDLE_BYTES:
                    raise ImportInvalid("bundle_too_large")
                # Content addressing: a file is only ever trusted under its own digest.
                if _sha256(data) != entry.name:
                    raise ImportInvalid("object_digest_mismatch")
                blobs[entry.name] = data
    raw = _read_regular(root / MANIFEST_NAME, MAX_MANIFEST_BYTES)
    if total + len(raw) > MAX_BUNDLE_BYTES:
        raise ImportInvalid("bundle_too_large")
    try:
        manifest = BundleManifest.model_validate(_json(raw))
    except (ValueError, TypeError, RecursionError, UnicodeDecodeError) as error:
        raise ImportInvalid("manifest_invalid") from error
    return manifest, blobs


# ------------------------------------------------------------------ verification


@dataclass
class _Plan:
    manifest: BundleManifest
    suite: SuiteDefinition
    rubric: RubricDefinition
    configs: dict[UUID, tuple[BundleConfig, object]]
    case_objects: dict[UUID, bytes]
    recordings: list[tuple[RecordingManifest, dict[UUID, tuple[str, int]]]]
    cassettes: dict[str, ModelCassette]
    judge_cassettes: dict[str, JudgeCassette]
    blobs: dict[str, bytes]
    digest: str
    written: list[tuple[object, str]] = field(default_factory=list)


def _validated(model, value, reason):
    try:
        return model.model_validate(value)
    except (ValidationError, ValueError, TypeError) as error:
        raise ImportInvalid(reason) from error


def _blob(blobs, value, reason="object_missing"):
    if value not in blobs:
        raise ImportInvalid(reason)
    return blobs[value]


def _integrity_violation(error) -> bool:
    """SQLSTATE 23505 (unique violation) from the driver, without a DB import.

    Only a preserved identity taken by another writer maps to identity_conflict;
    every other integrity error surfaces unchanged.
    """
    for value in (error, getattr(error, "orig", None)):
        state = getattr(value, "sqlstate", None) or getattr(value, "pgcode", None)
        if state == "23505":
            return True
    return False


def _portable_case(case: CaseRevision):
    if case.resources or case.attachments or case.knowledge_bindings or case.source_content_id:
        raise ImportInvalid("resources_unsupported")


def verify_bundle(manifest: BundleManifest, blobs: dict[str, bytes], suites) -> _Plan:
    """Every integrity check of the brief, before any write."""
    used = set()
    # Suite: the definition is the fingerprint input; ids inside are bundle-local refs.
    suite = _validated(SuiteDefinition, manifest.suite.definition, "suite_invalid")
    if digest(suite.model_dump(mode="json")) != manifest.suite.fingerprint:
        raise ImportInvalid("suite_fingerprint_mismatch")
    if suite.mode == "isolated" or suite.environment_version is not None:
        raise ImportInvalid("suite_mode_unsupported")
    rubric = _validated(RubricDefinition, manifest.rubric.definition, "rubric_invalid")
    if digest(rubric.model_dump(mode="json")) != manifest.rubric.fingerprint:
        raise ImportInvalid("rubric_fingerprint_mismatch")
    if (
        suite.rubric_version != manifest.rubric.version_id
        or suite.dataset_version != manifest.dataset.version_id
    ):
        raise ImportInvalid("bundle_reference_mismatch")
    configs = {}
    for entry in manifest.configs:
        try:
            selection = suites.definition("config", entry.selection)
        except (ValidationError, ValueError, TypeError) as error:
            raise ImportInvalid("config_invalid") from error
        if digest(entry.snapshot) != entry.fingerprint:
            raise ImportInvalid("config_fingerprint_mismatch")
        try:
            public = public_config_snapshot(entry.snapshot)
        except TypeError as error:
            raise ImportInvalid("config_snapshot_invalid") from error
        if public != entry.snapshot or public["identity"]["model_id"] != selection.model_id:
            raise ImportInvalid("config_snapshot_invalid")
        if selection.resources:
            raise ImportInvalid("resources_unsupported")
        configs[entry.version_id] = (entry, selection)
    if set(configs) != {*suite.config_versions, rubric.judge_config_version}:
        raise ImportInvalid("bundle_reference_mismatch")

    # Dataset: membership digest over exactly the persisted member facts.
    dataset = manifest.dataset
    members = [
        {**case.model_dump(mode="json"), "storage_key": "bundle", "cleaned_at": None}
        for case in dataset.cases
    ]
    if dataset_membership_digest({"members": members}) != dataset.membership_digest:
        raise ImportInvalid("membership_digest_mismatch")
    object_digests: dict[UUID, str] = {}
    parsed: dict[str, tuple[CaseRevision, ...]] = {}
    bodies = []
    for case in dataset.cases:
        if object_digests.setdefault(case.object_id, case.digest) != case.digest:
            raise ImportInvalid("case_object_conflict")
        if case.digest not in parsed:
            data = _blob(blobs, case.digest)
            try:
                values = _json(data)
                if not isinstance(values, list) or len(values) > 1000:
                    raise ValueError("case_manifest_shape")
                parsed[case.digest] = tuple(CaseRevision.model_validate(v) for v in values)
            except (ValidationError, ValueError, TypeError, RecursionError) as error:
                raise ImportInvalid("case_manifest_invalid") from error
            used.add(case.digest)
        cases = parsed[case.digest]
        if case.object_index >= len(cases):
            raise ImportInvalid("case_identity_mismatch")
        body = cases[case.object_index]
        if (body.id, body.revision, body.case_key) != (case.id, case.revision, case.case_key):
            raise ImportInvalid("case_identity_mismatch")
        _portable_case(body)
        bodies.append(body)

    try:
        # Same publication rules (and pluggable rule validator) as a dataset publish.
        validate_publication(
            tuple(bodies), rule_validator=getattr(suites.datasets, "rule_validator", None)
        )
    except (ValidationError, ValueError, TypeError) as error:
        raise ImportInvalid("dataset_invalid") from error

    # Cassettes: content-addressed bodies; recomputed digest must equal the address.
    def cassette(entry: BundleCassette, model):
        data = _blob(blobs, entry.digest)
        if len(data) > MAX_CASSETTE_BYTES:
            raise ImportInvalid("cassette_too_large")
        try:
            value = model.model_validate(_json(data))
        except (ValidationError, ValueError, TypeError, RecursionError) as error:
            raise ImportInvalid("cassette_invalid") from error
        if cassette_digest(value) != entry.digest:
            raise ImportInvalid("cassette_digest_mismatch")
        used.add(entry.digest)
        return value

    cassettes = {entry.digest: cassette(entry, ModelCassette) for entry in manifest.cassettes}
    judge = {entry.digest: cassette(entry, JudgeCassette) for entry in manifest.judge_cassettes}

    recordings, bound_cassettes, seen_ids = [], set(), set()
    for entry in manifest.recordings:
        recording = _validated(RecordingManifest, entry.manifest, "recording_invalid")
        if recording.pins:
            raise ImportInvalid("resources_unsupported")
        if recording.id in seen_ids or recording.job_id in seen_ids:
            raise ImportInvalid("bundle_duplicate_entry")
        seen_ids |= {recording.id, recording.job_id}
        by_digest = {item.digest: item for item in entry.objects}
        if len(by_digest) != len(entry.objects):
            raise ImportInvalid("bundle_duplicate_entry")
        objects: dict[UUID, tuple[str, int]] = {}
        for slot in recording.slots:
            item = by_digest.get(slot.result_digest)
            if item is None or item.size_bytes != slot.result_bytes:
                raise ImportInvalid("recording_object_missing")
            if objects.setdefault(slot.object_id, (item.digest, item.size_bytes)) != (
                item.digest,
                item.size_bytes,
            ):
                raise ImportInvalid("recording_object_conflict")
        if {value[0] for value in objects.values()} != set(by_digest):
            raise ImportInvalid("unexpected_object")
        size = 0
        for item in entry.objects:
            data = _blob(blobs, item.digest)
            if len(data) != item.size_bytes or len(data) > MAX_RECORDING_OBJECT_BYTES:
                raise ImportInvalid("object_size_mismatch")
            size += len(data)
            used.add(item.digest)
        if size > MAX_RECORDING_TOTAL_BYTES:
            raise ImportInvalid("recording_too_large")
        if recording.cassette_digest is not None:
            if recording.cassette_digest not in cassettes:
                raise ImportInvalid("cassette_missing")
            bound_cassettes.add(recording.cassette_digest)
        recordings.append((recording, objects))
    if {recording.id for recording, _ in recordings} != set(suite.recording_versions):
        raise ImportInvalid("bundle_reference_mismatch")
    if bound_cassettes != set(cassettes):
        raise ImportInvalid("unexpected_object")
    if set(blobs) != used:
        raise ImportInvalid("unexpected_object")
    case_objects = {object_id: blobs[value] for object_id, value in object_digests.items()}
    return _Plan(
        manifest=manifest,
        suite=suite,
        rubric=rubric,
        configs=configs,
        case_objects=case_objects,
        recordings=recordings,
        cassettes=cassettes,
        judge_cassettes=judge,
        blobs=blobs,
        digest=digest(manifest.model_dump(mode="json")),
    )


# ------------------------------------------------------------------- service


class _Admission:
    """Non-blocking per-process cap; a full gate refuses instead of queueing.

    Plain counter, not an asyncio primitive: acquisition never awaits, so the
    check-and-increment cannot interleave within one event loop.
    """

    def __init__(self, limit):
        self.limit, self.active = limit, 0

    @contextmanager
    def slot(self):
        if self.active >= self.limit:
            raise BundleBusy("bundle_busy")
        self.active += 1
        try:
            yield
        finally:
            self.active -= 1


# Imports and exports each hold up to MAX_BUNDLE_BYTES (memory/disk). The HTTP routes
# take a slot before reading any request body and keep it until the work is done.
ADMISSION = _Admission(MAX_CONCURRENT_BUNDLE_OPERATIONS)


class BundleService:
    """``objects`` stores dataset case manifests, ``recordings`` recording result bodies.

    Production wires both to the shared object storage; they stay separate seams
    because the two kinds have different readers (dataset service, replay adapter).
    """

    def __init__(self, uow_factory, suites, recordings, objects):
        self.uow_factory, self.suites = uow_factory, suites
        self.recordings, self.objects = recordings, objects

    # ------------------------------------------------------------- export

    async def export(self, scope, principal, suite_version_id: UUID, out: Path) -> BundleManifest:
        """Callers serving concurrent requests hold an ``ADMISSION.slot()`` around this."""
        out = Path(out)
        if out.exists() and (not out.is_dir() or any(out.iterdir())):
            raise ValueError("bundle_output_not_empty")
        blobs: dict[str, bytes] = {}
        async with self.uow_factory(self.suites.auth(scope, principal)) as uow:
            await uow.evaluation_dataset.authorize(scope, principal, write=False)
            configuration = uow.evaluation_configuration
            suite = SuiteVersion.model_validate(
                await configuration.get_version(scope, "suite", suite_version_id)
            )
            if suite.mode == "isolated" or suite.environment_version is not None:
                raise ValueError("bundle_mode_unsupported")
            dataset = await self._export_dataset(uow, scope, principal, suite, blobs)
            rubric = RubricVersion.model_validate(
                await configuration.get_version(scope, "rubric", suite.rubric_version)
            )
            configs = []
            for config_id in (*suite.config_versions, rubric.judge_config_version):
                config = ConfigVersion.model_validate(
                    await configuration.get_version(scope, "config", config_id)
                )
                if config.selection.resources:
                    raise ValueError("bundle_resources_unsupported")
                snapshot = public_config_snapshot(config.model_dump(mode="json")["snapshot"])
                configs.append(
                    BundleConfig(
                        version_id=config.id,
                        name=config.name,
                        fingerprint=digest(snapshot),
                        selection=config.selection.model_dump(mode="json"),
                        snapshot=snapshot,
                    )
                )
            recordings, cassettes = [], []
            for version_id in suite.recording_versions:
                recording, cassette = await self._export_recording(uow, scope, version_id, blobs)
                recordings.append(recording)
                if cassette is not None and cassette not in cassettes:
                    cassettes.append(cassette)
            judge = [
                self._cassette_entry(value, blobs)
                for value in await uow.evaluation_recording.judge_cassettes_for_suite(
                    scope, suite.id, limit=MAX_JUDGE_CASSETTES
                )
            ]
            await uow.evaluation_dataset.authorize(scope, principal, write=False)
        manifest = BundleManifest(
            suite=BundleSuite(
                name=suite.name,
                fingerprint=suite.fingerprint,
                definition=SuiteDefinition.model_validate(
                    suite.model_dump(include=set(SuiteDefinition.model_fields))
                ).model_dump(mode="json"),
            ),
            dataset=dataset,
            configs=tuple(configs),
            rubric=BundleRubric(
                version_id=rubric.id,
                name=rubric.name,
                fingerprint=rubric.fingerprint,
                definition=RubricDefinition.model_validate(
                    rubric.model_dump(include=set(RubricDefinition.model_fields))
                ).model_dump(mode="json"),
            ),
            recordings=tuple(recordings),
            cassettes=tuple(cassettes),
            judge_cassettes=tuple(judge),
        )
        if digest(manifest.suite.definition) != manifest.suite.fingerprint:
            raise ValueError("suite_fingerprint_changed")
        encoded = canonical(manifest.model_dump(mode="json"))
        # Never write a bundle the importer's caps would refuse.
        if (
            len(blobs) > MAX_BUNDLE_OBJECTS
            or len(encoded) > MAX_MANIFEST_BYTES
            or len(encoded) + sum(map(len, blobs.values())) > MAX_BUNDLE_BYTES
        ):
            raise ValueError("bundle_too_large")
        (out / OBJECTS_DIR).mkdir(parents=True, exist_ok=True)
        for value, data in sorted(blobs.items()):
            (out / OBJECTS_DIR / value).write_bytes(data)
        (out / MANIFEST_NAME).write_bytes(encoded)
        return manifest

    async def _export_dataset(self, uow, scope, principal, suite, blobs):
        version = await self.suites.datasets.get_version_in_uow(
            uow, scope, principal, suite.dataset_version
        )
        for case in version.cases:
            if case.resources or case.attachments or case.knowledge_bindings:
                raise ValueError("bundle_resources_unsupported")
            if case.source_content_id:
                raise ValueError("bundle_resources_unsupported")
        metadata = await uow.evaluation_dataset.get_version(scope, suite.dataset_version)
        membership = dataset_membership_digest(metadata)
        for member in metadata["members"]:
            if member["digest"] not in blobs:
                data = await self.objects.get_bytes(member["storage_key"])
                if _sha256(data) != member["digest"]:
                    raise ValueError("case_body_changed")
                blobs[member["digest"]] = data
        draft = await uow.evaluation_dataset.get_draft(scope, version.dataset_id)
        return BundleDataset(
            name=draft["name"],
            version_id=version.id,
            revision=version.revision,
            membership_digest=membership,
            cases=tuple(
                BundleCase(
                    id=m["id"],
                    revision=m["revision"],
                    case_key=m["case_key"],
                    object_id=m["object_id"],
                    object_index=m["object_index"],
                    digest=m["digest"],
                )
                for m in metadata["members"]
            ),
        )

    async def _export_recording(self, uow, scope, version_id, blobs):
        repo = uow.evaluation_recording
        manifest = await repo.version(scope, version_id)
        if manifest.pins:
            raise ValueError("bundle_resources_unsupported")
        objects, entries = {}, []
        for slot in manifest.slots:
            if slot.object_id in objects:
                continue
            row = await repo.object(scope, slot.object_id)
            data = await self.recordings.get_bytes(row["storage_key"])
            if (
                _sha256(data) != slot.result_digest
                or len(data) != slot.result_bytes
                or row["digest"] != slot.result_digest
            ):
                raise ReplayMismatch("recorded_object_changed")
            objects[slot.object_id] = slot.result_digest
            if slot.result_digest not in blobs:
                blobs[slot.result_digest] = data
            if all(entry.digest != slot.result_digest for entry in entries):
                entries.append(
                    BundleObject(
                        digest=slot.result_digest,
                        size_bytes=len(data),
                        path=object_path(slot.result_digest),
                    )
                )
        cassette = None
        if manifest.cassette_id is not None:
            value = await repo.cassette(scope, manifest.cassette_id)
            if cassette_digest(value) != manifest.cassette_digest:
                raise ReplayMismatch("cassette_changed")
            cassette = self._cassette_entry(value, blobs)
        return (
            BundleRecording(manifest=manifest.model_dump(mode="json"), objects=tuple(entries)),
            cassette,
        )

    @staticmethod
    def _cassette_entry(value, blobs):
        data = canonical(value.model_dump(mode="json"))
        address = _sha256(data)
        if address != cassette_digest(value):
            raise ReplayMismatch("cassette_unavailable")
        blobs[address] = data
        return BundleCassette(digest=address, path=object_path(address))

    # ------------------------------------------------------------- import

    async def import_(self, scope, principal, path: Path, *, request_id: str) -> ImportedSuite:
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 255:
            raise ValueError("invalid_request_id")
        # Callers serving concurrent requests hold an ``ADMISSION.slot()`` around the
        # whole upload -> extract -> import, so the in-memory working set stays bounded.
        manifest, blobs = load_bundle(path)
        plan = verify_bundle(manifest, blobs, self.suites)
        # The authority reader owns a separate connection; read before the business UoW.
        policy_pair = await self.suites.policies.load_active_pair()
        try:
            return await self._import(scope, principal, plan, request_id, policy_pair)
        except Exception as error:
            await self._compensate(plan)
            if _integrity_violation(error):
                # Another writer committed a preserved identity first; all rolled back.
                raise ImportInvalid("identity_conflict") from error
            raise
        except BaseException:
            await self._compensate(plan)
            raise

    @staticmethod
    async def _compensate(plan):
        written, plan.written[:] = list(plan.written), []
        for store, key in written:
            try:
                await store.delete_bytes(key)
            except Exception:  # noqa: BLE001 - compensation is best effort
                logger.warning("Bundle import object cleanup deferred")

    async def _import(self, scope, principal, plan, request_id, policy_pair):
        manifest = plan.manifest
        async with self.uow_factory(self.suites.auth(scope, principal, request_id)) as uow:
            repo = uow.evaluation_dataset
            await repo.authorize(scope, principal, write=True)
            await repo.lock_request(scope, request_id)
            operation = request_fingerprint("suite.import", [plan.digest])
            prior = await repo.receipt(scope, request_id, operation)
            if prior:
                return self._imported(
                    SuiteVersion.model_validate(
                        await uow.evaluation_configuration.get_version(
                            scope, "suite", UUID(prior["id"])
                        )
                    )
                )
            # Serialize bundle imports per scope: bundles may share preserved dataset,
            # recording and config ids, so existence checks must see committed state.
            await repo.lock_request(scope, "bundle-import")
            existing = await uow.evaluation_configuration.version_by_fingerprint(
                scope, "suite", manifest.suite.fingerprint
            )
            if existing is not None:
                suite = SuiteVersion.model_validate(existing)
                if suite.dataset_proof.membership_digest != manifest.dataset.membership_digest:
                    raise ImportInvalid("identity_conflict")
                return self._imported(suite)
            await self._import_dataset(uow, scope, principal, plan)
            cassettes = await self._import_cassettes(uow, scope, plan)
            for recording, objects in plan.recordings:
                await self._import_recording(
                    uow, scope, principal, plan, recording, objects, cassettes
                )
            judge_id = plan.rubric.judge_config_version
            for version_id in (judge_id, *plan.suite.config_versions):
                await self._import_config(uow, scope, principal, plan, version_id, policy_pair)
            await self._import_rubric(uow, scope, principal, plan)
            suite = await self._publish(
                uow,
                scope,
                principal,
                "suite",
                manifest.suite.name,
                plan.suite,
                uuid4(),
                reason="suite_invalid",
            )
            if suite.fingerprint != manifest.suite.fingerprint:
                raise ImportInvalid("suite_fingerprint_mismatch")
            if suite.dataset_proof.membership_digest != manifest.dataset.membership_digest:
                raise ImportInvalid("membership_digest_mismatch")
            await uow.evaluation_configuration.publish(scope, "suite", suite)
            await repo.authorize(scope, principal, write=True)
            await repo.save_receipt(
                scope,
                request_id,
                operation,
                {
                    "id": str(suite.id),
                    "revision": suite.revision,
                    # The closed audit bridge records an import as the suite's publication.
                    "operation": "suite.publish",
                    "audit_resource_id": str(suite.entity_id),
                },
            )
            await uow.audit.add_evaluation(
                AuditLog(
                    actor_user_id=principal.user_id,
                    team_id=scope.team_id,
                    action="evaluation.suite.publish",
                    resource_type="evaluation_suite",
                    resource_id=str(suite.entity_id),
                    request_id=request_id,
                    metadata={"revision": suite.revision},
                ),
                authorization=self.suites.auth(scope, principal, request_id),
            )
            await uow.commit()
            # Committed rows now reference the written keys: never compensate them.
            plan.written.clear()
            return self._imported(suite)

    @staticmethod
    def _imported(suite):
        return ImportedSuite(
            suite_version_id=suite.id,
            fingerprint=suite.fingerprint,
            membership_digest=suite.dataset_proof.membership_digest,
        )

    @staticmethod
    async def _put(plan, store, prefix, data):
        # A fresh random key per import: never shared, so compensation is safe.
        key = prefix + str(uuid4())
        plan.written.append((store, key))
        await store.put_bytes(key, data)
        if await store.get_bytes(key) != data:
            raise ImportInvalid("object_upload_mismatch")
        return key

    async def _import_dataset(self, uow, scope, principal, plan):
        dataset, repo = plan.manifest.dataset, uow.evaluation_dataset
        try:
            current = await repo.get_version(scope, dataset.version_id)
        except DatasetNotFound:
            current = None
        if current is not None:
            if dataset_membership_digest(current) != dataset.membership_digest:
                raise ImportInvalid("identity_conflict")
            return
        if await repo.identities_in_use(
            scope,
            case_ids=[case.id for case in dataset.cases],
            object_ids=list(plan.case_objects),
        ):
            raise ImportInvalid("identity_conflict")
        dataset_id = uuid4()
        await repo.create(scope, dataset_id, dataset.name)
        for object_id, data in plan.case_objects.items():
            key = await self._put(plan, self.objects, "evaluation/objects/", data)
            await repo.add_object(scope, dataset_id, object_id, key, _sha256(data))
        await repo.replace_cases(
            scope,
            dataset_id,
            [
                {
                    "id": case.id,
                    "case_key": case.case_key,
                    "revision": case.revision,
                    "object_id": case.object_id,
                    "object_index": case.object_index,
                }
                for case in dataset.cases
            ],
            expected_revision=1,
        )
        row = await repo.publish(scope, dataset_id, dataset.version_id, expected_revision=2)
        # Recomputed from the rows just written, not from the bundle's claim.
        if dataset_membership_digest(row) != dataset.membership_digest:
            raise ImportInvalid("membership_digest_mismatch")
        await uow.resource_pins.acquire(scope, "dataset_version", str(dataset.version_id), ())
        await repo.certify_analysis(scope, principal, dataset.version_id, ())

    async def _import_cassettes(self, uow, scope, plan):
        repo, bound = uow.evaluation_recording, {}
        jobs = {
            recording.cassette_digest: recording.job_id
            for recording, _ in plan.recordings
            if recording.cassette_digest is not None
        }
        for value, cassette in plan.cassettes.items():
            identity, published = await repo.publish_cassette(scope, cassette, jobs[value])
            if published != value:
                raise ImportInvalid("cassette_digest_mismatch")
            bound[value] = identity
        for value, cassette in plan.judge_cassettes.items():
            job = uuid5(NAMESPACE_URL, "opencitadel:bundle-judge-cassette:" + value)
            _, published = await repo.publish_cassette(scope, cassette, job)
            if published != value:
                raise ImportInvalid("cassette_digest_mismatch")
        # Bound by digest in this scope, never by the bundle's version ids.
        for value in plan.cassettes:
            try:
                await repo.cassette_by_digest(scope, value)
            except ReplayMismatch as error:
                raise ImportInvalid("cassette_missing") from error
        return bound

    async def _import_recording(self, uow, scope, principal, plan, recording, objects, cassettes):
        repo = uow.evaluation_recording
        rebound = _validated(
            RecordingManifest,
            {
                **recording.model_dump(mode="json"),
                # Bound by digest in this scope; the bundle's cassette id is not trusted.
                "cassette_id": (
                    str(cassettes[recording.cassette_digest])
                    if recording.cassette_digest is not None
                    else None
                ),
                # Trajectories are not carried by a bundle.
                "trajectory_id": None,
                "trajectory_digest": None,
            },
            "recording_invalid",
        )
        try:
            current = await repo.version(scope, recording.id)
        except ReplayMismatch:
            current = None
        if current is not None:
            comparable = {"cassette_id": None, "trajectory_id": None, "trajectory_digest": None}
            if current.model_copy(update=comparable) != rebound.model_copy(update=comparable):
                raise ImportInvalid("identity_conflict")
            return
        if await repo.identities_in_use(scope, recording):
            raise ImportInvalid("identity_conflict")
        stored = []
        for object_id, (value, size) in objects.items():
            key = await self._put(
                plan, self.recordings, "evaluation/recordings/", plan.blobs[value]
            )
            stored.append((object_id, key, value, size))
        await repo.import_version(scope, principal, rebound, stored)

    async def _publish(self, uow, scope, principal, kind, name, definition, version_id, **kw):
        """Fresh draft entity plus a version built by the same validation as publication."""
        reason, policy_pair = kw["reason"], kw.get("policy_pair")
        entity = uuid4()
        await uow.evaluation_configuration.create(
            scope, kind, entity, name, definition.model_dump(mode="json")
        )
        common = {"id": version_id, "entity_id": entity, "revision": 1, "name": name}
        try:
            return await self.suites.build_version(
                uow, scope, principal, kind, common, definition, policy_pair=policy_pair
            )
        except (ImportInvalid, PermissionError):
            raise
        except (ValueError, LookupError, ResourceUnavailable) as error:
            raise ImportInvalid(reason) from error

    async def _import_config(self, uow, scope, principal, plan, version_id, policy_pair):
        entry, selection = plan.configs[version_id]
        repo = uow.evaluation_configuration
        try:
            current = ConfigVersion.model_validate(
                await repo.get_version(scope, "config", version_id)
            )
        except DatasetNotFound:
            current = None
        if current is not None:
            if (
                current.selection != selection
                or public_config_snapshot(current.model_dump(mode="json")["snapshot"])
                != entry.snapshot
            ):
                raise ImportInvalid("identity_conflict")
            return
        # Re-resolved in the caller's scope: credentials, endpoints and policy stay local.
        version = await self._publish(
            uow,
            scope,
            principal,
            "config",
            entry.name,
            selection,
            version_id,
            reason="config_unresolvable",
            policy_pair=policy_pair,
        )
        if public_config_snapshot(version.model_dump(mode="json")["snapshot"]) != entry.snapshot:
            raise ImportInvalid("config_changed")
        await repo.publish(scope, "config", version)
        await uow.resource_pins.acquire(
            scope, "config_version", str(version.id), selection.resources
        )

    async def _import_rubric(self, uow, scope, principal, plan):
        entry, repo = plan.manifest.rubric, uow.evaluation_configuration
        try:
            current = RubricVersion.model_validate(
                await repo.get_version(scope, "rubric", entry.version_id)
            )
        except DatasetNotFound:
            current = None
        if current is not None:
            if current.fingerprint != entry.fingerprint:
                raise ImportInvalid("identity_conflict")
            return
        version = await self._publish(
            uow,
            scope,
            principal,
            "rubric",
            entry.name,
            plan.rubric,
            entry.version_id,
            reason="rubric_invalid",
        )
        if version.fingerprint != entry.fingerprint:
            raise ImportInvalid("rubric_fingerprint_mismatch")
        await repo.publish(scope, "rubric", version)
