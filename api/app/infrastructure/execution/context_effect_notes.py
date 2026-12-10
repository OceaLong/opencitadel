"""The current Run's external operation ledger as append-only, versioned notes.

A note is identified by ``effects-note:{run}:{version}:{since}``: the ledger
change between two formal versions of the same Run, recomputed from the event
log when it is new. Earlier notes are taken, by content digest, from the
last ready manifest of the same retry generation, so every request repeats
exactly the notes a model already saw and only appends a new one.
"""

from sqlalchemy import select

from app.application.execution import activity_types
from app.application.execution.context_obligations import EFFECT_NOTE_PREFIX, effect_note
from app.domain.execution.context_models import ContextCompilation, ContextSource, context_digest
from app.infrastructure.execution.models import ExecutionEventORM
from app.infrastructure.execution.verified_run_loader import PostgresVerifiedRunLoader

PREFIX = EFFECT_NOTE_PREFIX


def note_versions(source_id):
    """(run id, version, since) of a note handle; raises a stable handle error."""
    try:
        prefix, identity, version, since = source_id.split(":")
        if (
            f"{prefix}:" != PREFIX
            or str(int(version)) != version
            or str(int(since)) != since
            or not 0 <= int(since) < int(version)
        ):
            raise ValueError
        return identity, int(version), int(since)
    except (ValueError, AttributeError) as error:
        raise ValueError("CONTEXT_SOURCE_HANDLE_INVALID") from error


class _States:
    """Verified Run states by formal version, loaded at most once per call.

    Adjacent notes share a version (one note's ``version`` is the next one's
    ``since``), so a chain of N notes needs at most N + 1 loads.
    """

    def __init__(self, work, scope, run_id):
        self.work, self.scope, self.run_id = work, scope, run_id
        self.loaded = {}

    async def at(self, version):
        if version not in self.loaded:
            self.loaded[version] = await load_state_at(self.work, self.scope, self.run_id, version)
        return self.loaded[version]


async def load_state_at(work, scope, run_id, version):
    return (
        await PostgresVerifiedRunLoader(work.db_session).load(
            run_id,
            owner_scope=(None if scope.team_id else scope.user_id, scope.team_id),
            at_version=version,
        )
    ).replay.state


async def _recompute(work, boundary, ref, states, *, epoch):
    """Recompute the note a handle names, bounded by the accepted cut for other Runs."""
    identity, version, since = note_versions(ref.source_id)
    if identity != str(ref.run_id):
        raise ValueError("CONTEXT_SOURCE_HANDLE_INVALID")
    if ref.run_id != boundary.current_run_id:
        position = await work.db_session.scalar(
            select(ExecutionEventORM.position).where(
                ExecutionEventORM.owner_scope_key == boundary.scope_key,
                ExecutionEventORM.stream_type == "run",
                ExecutionEventORM.stream_id == str(ref.run_id),
                ExecutionEventORM.stream_version == version,
            )
        )
        if position is None or position > boundary.through_position:
            raise ValueError("CONTEXT_SOURCE_BOUNDARY_MISMATCH")
    state = await states.at(version)
    previous = await states.at(since) if since else None
    note = effect_note(state, previous, scope_key=boundary.scope_key, epoch=epoch)
    if note is None or note.ref != ref:
        raise ValueError("CONTEXT_SOURCE_IDENTITY_CONFLICT")
    return note


async def ready_manifests(objects, state, generation):
    """Settled, model-bound manifests of one retry generation, newest first."""
    kinds = {(identity, gen): kind for identity, kind, gen in state.requested_activities}
    for identity, gen, ref, _, _ in reversed(state.activity_results):
        if (
            gen != generation
            or kinds.get((identity, gen)) != activity_types.CONTEXT_PREPARE
            or (identity, "succeeded", gen) not in state.settled_activities
            or ref is None
        ):
            continue
        manifest = ContextCompilation.model_validate(
            (await objects.load_context_document(ref)).get("compilation")
        ).manifest
        if manifest is not None:  # A compaction plan never reached a model.
            yield manifest


async def _none():
    return
    yield


def _carried(manifest, run_id):
    """The notes a settled manifest carried, with their content, by handle."""
    by_digest = {
        context_digest([message.model_dump(mode="json")]): message
        for message in manifest.messages
        if message.role == "user"
    }
    notes = {}
    for ref in manifest.sources:
        if ref.source_id.startswith(f"{PREFIX}{run_id}:") and ref.digest in by_digest:
            notes[ref.source_id] = ContextSource(
                ref=ref, messages=(by_digest[ref.digest],), protected=True
            )
    return notes


def _same(left, right, epoch):
    return left.model_copy(update={"authorization_epoch": epoch}) == right.model_copy(
        update={"authorization_epoch": epoch}
    )


async def resolve_notes(work, objects, scope, boundary, owner, refs, *, epoch):
    """A verified source for each note handle of one Run.

    A note of the consuming Run that an earlier settled manifest of the same
    generation already carried (that manifest was validated when it was
    prepared) is accepted when its content-addressed ref is identical; only
    notes new since then are recomputed from the event log. The newest
    manifest is not trusted when it carries every requested note (it may be the
    manifest being validated). Another Run's notes are always recomputed, so
    each is checked against the accepted cut exactly as ``_recompute`` does.
    """
    refs = tuple(refs)
    if not refs:
        return {}
    run_id = refs[0].run_id
    if any(ref.run_id != run_id for ref in refs):
        raise ValueError("CONTEXT_SOURCE_IDENTITY_CONFLICT")
    trusted, first = {}, True
    manifests = (
        ready_manifests(objects, owner, owner.retry_generation)
        if run_id == boundary.current_run_id
        else _none()
    )
    async for manifest in manifests:
        carried = _carried(manifest, run_id)
        if first and all(ref.source_id in carried for ref in refs):
            first = False
            continue
        trusted = carried
        break
    states = _States(work, scope, run_id)
    resolved = {}
    for ref in sorted(refs, key=lambda value: note_versions(value.source_id)[1]):
        known = trusted.get(ref.source_id)
        if known is not None and _same(known.ref, ref, epoch):
            resolved[ref.source_id] = known.model_copy(
                update={"ref": ref.model_copy(update={"authorization_epoch": epoch})}
            )
        else:
            resolved[ref.source_id] = await _recompute(
                work,
                boundary,
                ref.model_copy(update={"authorization_epoch": epoch}),
                states,
                epoch=epoch,
            )
    return resolved


async def current_effect_notes(work, objects, scope, boundary, state, *, generation, epoch):
    """Every note already sent in this generation, then one for any newer change."""
    sent = ()
    async for manifest in ready_manifests(objects, state, generation):
        sent = tuple(_carried(manifest, state.run_id).values())
        break
    notes, latest = [], 0
    for item in sorted(sent, key=lambda value: note_versions(value.ref.source_id)[1]):
        _identity, version, since = note_versions(item.ref.source_id)
        if since != latest:
            raise ValueError("CONTEXT_SOURCE_IDENTITY_CONFLICT")  # Notes form one chain.
        notes.append(
            item.model_copy(
                update={"ref": item.ref.model_copy(update={"authorization_epoch": epoch})}
            )
        )
        latest = version
    if state.stream_version != latest:
        previous = await load_state_at(work, scope, state.run_id, latest) if latest else None
        note = effect_note(state, previous, scope_key=boundary.scope_key, epoch=epoch)
        if note is not None:
            notes.append(note)
    return tuple(notes)
