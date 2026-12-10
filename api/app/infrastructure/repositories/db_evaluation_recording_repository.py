"""Recording facts in the caller transaction; no private Activity result reads."""

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import text

from app.domain.evaluation.errors import DatasetConflict, DatasetNotFound, ReplayMismatch
from app.domain.evaluation.recording import RecordingManifest, canonical
from app.domain.execution.context_models import context_digest
from app.infrastructure.repositories.db_evaluation_dataset_repository import params

logger = logging.getLogger(__name__)

# Mirrors the table CHECK; an oversized body is skipped, never truncated.
MAX_RESPONSE_CAPTURE_BYTES = 1024 * 1024


async def recording_version_owner(session, scope, owner_id):
    return bool(
        await session.scalar(
            text(
                "SELECT 1 FROM evaluation_recording_versions WHERE scope_key=:scope AND id=CAST(:id AS uuid)"
            ),
            params(scope, id=owner_id),
        )
    )


class DBEvaluationRecordingRepository:
    def __init__(self, db_session):
        self.db = db_session

    async def list_jobs(self, scope, *, after=None, limit=51):
        result = await self.db.execute(
            text(
                "SELECT id,source_run_id,status,revision,result_version,error,created_at FROM evaluation_recording_jobs WHERE scope_key=:scope AND NOT EXISTS(SELECT 1 FROM evaluation_resource_archives a WHERE a.scope_key=evaluation_recording_jobs.scope_key AND a.kind='recording' AND a.resource_id=evaluation_recording_jobs.id) AND (CAST(:after AS uuid) IS NULL OR id > :after) ORDER BY id LIMIT :limit"
            ),
            params(scope, after=after, limit=limit),
        )
        return [dict(row) for row in result.mappings().all()]

    async def job(self, scope, job_id, *, lock=False):
        row = (
            (
                await self.db.execute(
                    text(
                        "SELECT * FROM evaluation_recording_jobs WHERE scope_key=:scope AND id=:id"
                        + (" FOR UPDATE" if lock else "")
                    ),
                    params(scope, id=job_id),
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise DatasetNotFound("recording_unavailable")
        return dict(row)

    async def create(self, scope, job, selection, principal):
        from app.infrastructure.execution.execution_object_lifecycle import guard_object_reference

        try:
            await guard_object_reference(self.db, params(scope)["scope"], job.source_run_id)
        except ValueError as exc:
            raise DatasetNotFound("recording_unavailable") from exc
        await self.db.execute(
            text(
                "INSERT INTO evaluation_recording_jobs(id,source_run_id,status,selection,principal,owner_user_id,team_id,created_by) VALUES(:id,:run,'queued',CAST(:selection AS jsonb),CAST(:principal AS jsonb),:owner,:team,:actor)"
            ),
            params(
                scope,
                id=job.id,
                run=job.source_run_id,
                selection=json.dumps(selection),
                principal=principal.model_dump_json(),
            ),
        )

    async def claim(self, scope, job_id, *, now=None):
        now = now or datetime.now(UTC)
        row = await self.job(scope, job_id, lock=True)
        if row["status"] in {"ready", "failed"} or (
            row["lease_until"] and row["lease_until"] > now
        ):
            return None
        token = uuid4()
        await self.db.execute(
            text(
                "UPDATE evaluation_recording_jobs SET status='running',claim_token=:token,lease_until=:lease WHERE scope_key=:scope AND id=:id"
            ),
            params(scope, id=job_id, token=token, lease=now + timedelta(minutes=10)),
        )
        return token

    async def fail(self, scope, job_id, token, reason):
        await self.db.execute(
            text(
                "UPDATE evaluation_recording_jobs SET status='failed',error=:reason,lease_until=NULL WHERE scope_key=:scope AND id=:id AND claim_token=:token AND status='running'"
            ),
            params(scope, id=job_id, token=token, reason=reason),
        )

    async def defer(self, scope, job_id, token, *, seconds):
        """Hand a claimed job back to the queue until ``seconds`` from now (source pending)."""
        await self.db.execute(
            text(
                "UPDATE evaluation_recording_jobs SET status='queued',lease_until=CURRENT_TIMESTAMP+make_interval(secs=>:seconds) WHERE scope_key=:scope AND id=:id AND claim_token=:token AND status='running'"
            ),
            params(scope, id=job_id, token=token, seconds=seconds),
        )

    async def fail_revoked_inventory(self, scope, selected):
        """Kernel-only lifecycle fence after current authorization denied this selected job."""
        if not await self.db.scalar(
            text("SELECT has_table_privilege(current_user,'evaluation_contract_captures','INSERT')")
        ):
            raise PermissionError("recording_lifecycle_kernel_only")
        result = await self.db.execute(
            text("""UPDATE evaluation_recording_jobs SET status='failed',error='recording_authority_revoked',lease_until=NULL
            WHERE scope_key=:scope AND id=:id AND revision=:revision AND status=:status
              AND claim_token IS NOT DISTINCT FROM CAST(:token AS uuid)
              AND lease_until IS NOT DISTINCT FROM CAST(:lease AS timestamptz)
              AND status IN ('queued','running') AND (lease_until IS NULL OR lease_until<CURRENT_TIMESTAMP)"""),
            params(
                scope,
                id=selected["id"],
                revision=selected["revision"],
                status=selected["status"],
                token=selected["claim_token"],
                lease=selected["lease_until"],
            ),
        )
        return result.rowcount == 1

    async def version(self, scope, version_id):
        row = (
            (
                await self.db.execute(
                    text(
                        "SELECT body,digest FROM evaluation_recording_versions WHERE scope_key=:scope AND id=:id"
                    ),
                    params(scope, id=version_id),
                )
            )
            .mappings()
            .first()
        )
        if row is None or hashlib.sha256(canonical(row["body"])).hexdigest() != row["digest"]:
            raise ReplayMismatch("recording_unavailable")
        return RecordingManifest.model_validate(row["body"])

    async def publish(self, scope, manifest, token):
        row = await self.job(scope, manifest.job_id, lock=True)
        if (
            row["status"] != "running"
            or row["claim_token"] != token
            or row["lease_until"] <= datetime.now(UTC)
        ):
            raise DatasetConflict("recording_claim_lost")
        await self._insert_version(scope, manifest)
        await self.db.execute(
            text(
                "UPDATE evaluation_recording_jobs SET status='ready',result_version=:version,lease_until=NULL WHERE scope_key=:scope AND id=:id"
            ),
            params(scope, id=manifest.job_id, version=manifest.id),
        )

    async def identities_in_use(self, scope, manifest):
        """Whether this manifest's version, job, slot or object identities exist in scope."""
        return bool(
            await self.db.scalar(
                text(
                    "SELECT EXISTS(SELECT 1 FROM evaluation_recording_versions WHERE scope_key=:scope AND (id=:version OR job_id=:job)) OR EXISTS(SELECT 1 FROM evaluation_recording_jobs WHERE scope_key=:scope AND id=:job) OR EXISTS(SELECT 1 FROM evaluation_recording_slots WHERE scope_key=:scope AND id=ANY(CAST(:slots AS uuid[]))) OR EXISTS(SELECT 1 FROM evaluation_recording_objects WHERE scope_key=:scope AND id=ANY(CAST(:objects AS uuid[])))"
                ),
                params(
                    scope,
                    version=manifest.id,
                    job=manifest.job_id,
                    slots=[str(slot.id) for slot in manifest.slots],
                    objects=[str(slot.object_id) for slot in manifest.slots],
                ),
            )
        )

    async def import_version(self, scope, principal, manifest, objects):
        """Bundle import: a ready job, its stored objects and the version, in the caller txn.

        ``objects`` are ``(object_id, storage_key, digest, size_bytes)`` whose bytes the
        caller already wrote; the source Run is not required to exist in this deployment.
        """
        await self.db.execute(
            text(
                "INSERT INTO evaluation_recording_jobs(id,source_run_id,status,selection,principal,result_version,owner_user_id,team_id,created_by) VALUES(:id,:run,'ready',CAST('[]' AS jsonb),CAST(:principal AS jsonb),:version,:owner,:team,:actor)"
            ),
            params(
                scope,
                id=manifest.job_id,
                run=manifest.source_run_id,
                principal=principal.model_dump_json(),
                version=manifest.id,
            ),
        )
        for object_id, key, digest, size in objects:
            await self.db.execute(
                text(
                    "INSERT INTO evaluation_recording_objects(id,job_id,storage_key,digest,size_bytes,owner_user_id,team_id,created_by) VALUES(:id,:job,:key,:digest,:size,:owner,:team,:actor)"
                ),
                params(scope, id=object_id, job=manifest.job_id, key=key, digest=digest, size=size),
            )
        await self._insert_version(scope, manifest)

    async def _insert_version(self, scope, manifest):
        body = manifest.model_dump(mode="json")
        await self.db.execute(
            text(
                "INSERT INTO evaluation_recording_versions(id,job_id,body,digest,owner_user_id,team_id,created_by) VALUES(:id,:job,CAST(:body AS jsonb),:digest,:owner,:team,:actor)"
            ),
            params(
                scope,
                id=manifest.id,
                job=manifest.job_id,
                body=json.dumps(body),
                digest=hashlib.sha256(canonical(body)).hexdigest(),
            ),
        )
        for slot in manifest.slots:
            await self.db.execute(
                text(
                    "INSERT INTO evaluation_recording_slots(id,version_id,match_key,object_id,body,owner_user_id,team_id,created_by) VALUES(:id,:version,:key,:object,CAST(:body AS jsonb),:owner,:team,:actor)"
                ),
                params(
                    scope,
                    id=slot.id,
                    version=manifest.id,
                    key=slot.match_key,
                    object=slot.object_id,
                    body=slot.model_dump_json(),
                ),
            )

    async def capture(self, scope, run_id, activity_id, body):
        digest = hashlib.sha256(canonical(body)).hexdigest()
        await self.db.execute(
            text(
                "INSERT INTO evaluation_contract_captures(run_id,activity_id,body,digest,owner_user_id,team_id,created_by) VALUES(:run,:activity,CAST(:body AS jsonb),:digest,:owner,:team,:actor) ON CONFLICT DO NOTHING"
            ),
            params(scope, run=run_id, activity=activity_id, body=json.dumps(body), digest=digest),
        )

    async def capture_response(self, scope, call_identity, body):
        """Persist one evaluation send's redacted response; the run comes from its receipt."""
        if len(canonical(body)) > MAX_RESPONSE_CAPTURE_BYTES:
            return False
        result = await self.db.execute(
            text(
                "INSERT INTO evaluation_model_response_captures(call_identity,run_id,body,digest,owner_user_id,team_id,created_by) SELECT d.call_identity,d.run_id,CAST(:body AS jsonb),:digest,:owner,:team,:actor FROM execution_model_dispatches d WHERE d.scope_key=:scope AND d.call_identity=:id ON CONFLICT DO NOTHING"
            ),
            params(scope, id=call_identity, body=json.dumps(body), digest=context_digest(body)),
        )
        return result.rowcount == 1

    async def responses_for_run(self, scope, run_id):
        result = await self.db.execute(
            text(
                "SELECT call_identity,run_id,body,digest,created_at FROM evaluation_model_response_captures WHERE scope_key=:scope AND run_id=:run ORDER BY created_at,call_identity"
            ),
            params(scope, run=run_id),
        )
        return [dict(row) for row in result.mappings().all()]

    async def formal_events(self, scope, run_id, event_types):
        """Kernel-read formal Run events (public payloads only), in stream order."""
        result = await self.db.execute(
            text(
                "SELECT stream_version,event_type,public_payload FROM execution_events WHERE stream_type='run' AND stream_id=:run AND owner_scope_key=:scope AND event_type = ANY(:types) ORDER BY stream_version"
            ),
            params(scope, run=str(run_id), types=sorted(event_types)),
        )
        return [
            {
                "stream_version": row["stream_version"],
                "event_type": row["event_type"],
                "payload": row["public_payload"],
            }
            for row in result.mappings().all()
        ]

    async def dispatches_for_run(self, scope, run_id):
        """Kernel-read physical sends of one Run with their settlement; ordering is the caller's."""
        result = await self.db.execute(
            text(
                """SELECT d.call_identity,d.activity_id,d.generation,d.claim_generation,d.attempt_id,
                d.logical_group,d.ordinal,d.request_snapshot->>'native_payload_digest' AS native_payload_digest,
                d.request_snapshot->'request' AS request,c.body->>'provider' AS provider,
                c.body->>'configured_model' AS configured_model,s.fact AS settlement
                FROM execution_model_dispatches d
                JOIN execution_configurations c ON c.scope_key=d.scope_key AND c.id=d.configuration_id
                LEFT JOIN execution_model_settlements s ON s.scope_key=d.scope_key AND s.call_identity=d.call_identity
                WHERE d.scope_key=:scope AND d.run_id=:run"""
            ),
            params(scope, run=run_id),
        )
        return [dict(row) for row in result.mappings().all()]

    async def _publish_object(self, table, scope, body, object_digest, job_id, run_id, **extra):
        columns = "".join("," + name for name in extra)
        values = "".join(",:" + name for name in extra)
        await self.db.execute(
            text(
                f"INSERT INTO {table}(id,run_id,job_id,body,digest{columns},owner_user_id,team_id,created_by) VALUES(:id,:run,:job,CAST(:body AS jsonb),:digest{values},:owner,:team,:actor) ON CONFLICT (scope_key,digest) DO NOTHING"
            ),
            params(
                scope,
                id=uuid4(),
                run=run_id,
                job=job_id,
                body=json.dumps(body),
                digest=object_digest,
                **extra,
            ),
        )
        # Content-addressed: an identical object recorded earlier is reused, not duplicated.
        return await self.db.scalar(
            text(f"SELECT id FROM {table} WHERE scope_key=:scope AND digest=:digest"),
            params(scope, digest=object_digest),
        )

    async def publish_trajectory(self, scope, trajectory, job_id):
        from app.domain.evaluation.trajectory import trajectory_digest

        value = trajectory_digest(trajectory)
        body = trajectory.model_dump(mode="json")
        return (
            await self._publish_object(
                "evaluation_trajectories", scope, body, value, job_id, trajectory.run_id
            ),
            value,
        )

    async def publish_cassette(self, scope, cassette, job_id):
        from app.domain.evaluation.cassette import cassette_digest

        value = cassette_digest(cassette)
        body = cassette.model_dump(mode="json")
        return (
            await self._publish_object(
                "evaluation_model_cassettes",
                scope,
                body,
                value,
                job_id,
                cassette.run_id,
                entry_count=len(cassette.entries),
            ),
            value,
        )

    async def _object(self, table, scope, column, value):
        return (
            (
                await self.db.execute(
                    text(
                        f"SELECT body,digest FROM {table} WHERE scope_key=:scope AND {column}=:value"
                    ),
                    params(scope, value=value),
                )
            )
            .mappings()
            .first()
        )

    async def trajectory(self, scope, trajectory_id):
        from app.domain.evaluation.trajectory import Trajectory, trajectory_digest

        row = await self._object("evaluation_trajectories", scope, "id", trajectory_id)
        if row is None:
            raise ReplayMismatch("trajectory_unavailable")
        value = Trajectory.model_validate(row["body"])
        if trajectory_digest(value) != row["digest"]:
            raise ReplayMismatch("trajectory_unavailable")
        return value

    async def trajectory_for_run(self, scope, run_id):
        """Stored trajectory of this Run's recording, else one derived now (not persisted).

        Scope-bound at every read. Any failure yields None: a missing trajectory is
        a rule outcome (trajectory_unavailable), never a scoring failure.
        """
        try:
            stored = await self._stored_trajectory(scope, run_id)
            if stored is not None:
                return stored
            return await self._derived_trajectory(scope, run_id)
        except Exception:  # noqa: BLE001 - evidence is optional for scoring
            logger.warning("trajectory_derivation_failed")
            return None

    async def _stored_trajectory(self, scope, run_id):
        from app.domain.evaluation.trajectory import Trajectory, trajectory_digest

        row = (
            (
                await self.db.execute(
                    text(
                        "SELECT body,digest FROM evaluation_trajectories WHERE scope_key=:scope AND run_id=:run ORDER BY created_at DESC,id LIMIT 1"
                    ),
                    params(scope, run=run_id),
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        try:
            value = Trajectory.model_validate(row["body"])
        except ValueError:
            return None
        # A tampered or corrupt row falls through to live derivation.
        if value.run_id != run_id or trajectory_digest(value) != row["digest"]:
            return None
        return value

    async def _derived_trajectory(self, scope, run_id):
        from app.application.evaluation.trajectory_builder import (
            APPROVAL_EVENT_TYPES,
            FORMAL_EVENT_TYPES,
            build_trajectory,
        )
        from app.application.execution.activity_types import MODEL_CALL
        from app.domain.evaluation.rule_engine import MAX_TRAJECTORY_STEPS

        requested = await self.db.scalar(
            text(
                "SELECT count(*) FROM execution_events WHERE stream_type='run' AND stream_id=:run AND owner_scope_key=:scope AND event_type='ActivityRequested'"
            ),
            params(scope, run=str(run_id)),
        )
        # Every step starts as an ActivityRequested: bound the work before reading more.
        if not requested or requested > MAX_TRAJECTORY_STEPS:
            return None
        events = await self.formal_events(scope, run_id, FORMAL_EVENT_TYPES)
        model_activities = [
            e["payload"]["activity_id"]
            for e in events
            if e["event_type"] == "ActivityRequested"
            and e["payload"].get("activity_type") == MODEL_CALL
        ]
        contracts = await self.captured_contracts(scope, run_id, model_activities, strict=False)
        return build_trajectory(
            run_id,
            [e for e in events if e["event_type"] not in APPROVAL_EVENT_TYPES],
            approvals=[e for e in events if e["event_type"] in APPROVAL_EVENT_TYPES],
            dispatches=await self._dispatch_facts(scope, run_id),
            contracts=contracts,
            responses=await self._rejection_flags(scope, run_id),
        )

    async def captured_contracts(self, scope, run_id, activity_ids, *, strict):
        """Recorded contracts of the given model activities, in one query.

        ``strict`` raises ReplayMismatch(contract_unavailable) for a missing or invalid
        capture and ReplayMismatch(source_contract_changed) for a name bound to two
        different contracts; otherwise such activities are skipped (first contract wins).
        """
        from app.domain.evaluation.recording import RecordedContract

        ids = [str(a) for a in dict.fromkeys(activity_ids)]
        rows = (
            (
                await self.db.execute(
                    text(
                        "SELECT activity_id,body,digest FROM evaluation_contract_captures WHERE scope_key=:scope AND run_id=:run AND activity_id = ANY(CAST(:ids AS uuid[]))"
                    ),
                    params(scope, run=run_id, ids=ids),
                )
            )
            .mappings()
            .all()
        )
        by_activity: dict[str, list] = {}
        for row in rows:
            by_activity.setdefault(str(row["activity_id"]), []).append(row)
        contracts: dict = {}
        for activity in ids:
            found = by_activity.get(activity, [])
            valid = (
                len(found) == 1
                and not found[0]["body"].get("unavailable")
                and hashlib.sha256(canonical(found[0]["body"])).hexdigest() == found[0]["digest"]
            )
            if not valid:
                if strict:
                    raise ReplayMismatch("contract_unavailable")
                continue  # no catalog for this round: its tools keep effect "unknown"
            for raw in found[0]["body"].get("contracts", ()):
                contract = RecordedContract.model_validate(raw)
                if strict and contract.name in contracts and contracts[contract.name] != contract:
                    raise ReplayMismatch("source_contract_changed")
                contracts.setdefault(contract.name, contract)
        return contracts

    async def _dispatch_facts(self, scope, run_id):
        """Only what a trajectory reads of a physical send: identity, activity, settlement."""
        result = await self.db.execute(
            text(
                """SELECT d.call_identity,d.activity_id,s.fact AS settlement
                FROM execution_model_dispatches d
                LEFT JOIN execution_model_settlements s ON s.scope_key=d.scope_key AND s.call_identity=d.call_identity
                WHERE d.scope_key=:scope AND d.run_id=:run"""
            ),
            params(scope, run=run_id),
        )
        return [dict(row) for row in result.mappings().all()]

    async def _rejection_flags(self, scope, run_id):
        """Responses reduced to the rejection marker; bodies are never loaded."""
        result = await self.db.execute(
            text(
                "SELECT call_identity FROM evaluation_model_response_captures WHERE scope_key=:scope AND run_id=:run AND jsonb_typeof(body)='object' AND jsonb_exists(body,'rejection')"
            ),
            params(scope, run=run_id),
        )
        return [
            {"call_identity": r["call_identity"], "body": {"rejection": True}}
            for r in result.mappings()
        ]

    async def _cassette(self, scope, column, value):
        from app.domain.evaluation.cassette import ModelCassette, cassette_digest

        row = await self._object("evaluation_model_cassettes", scope, column, value)
        if row is None:
            raise ReplayMismatch("cassette_unavailable")
        cassette = ModelCassette.model_validate(row["body"])
        if cassette_digest(cassette) != row["digest"]:
            raise ReplayMismatch("cassette_unavailable")
        return cassette

    async def cassette(self, scope, cassette_id):
        return await self._cassette(scope, "id", cassette_id)

    async def cassette_by_digest(self, scope, value):
        return await self._cassette(scope, "digest", value)

    async def judge_cassettes_for_suite(self, scope, suite_version_id, *, limit):
        """Judge cassettes of this scope's batches of one suite version, digest-checked.

        Judge Run ids come from scored judgements (the narrow score-set judge reader)
        and pairwise results; the kernel-only judge intents are never read here.
        """
        from app.domain.evaluation.cassette import JudgeCassette, cassette_digest

        rows = (
            (
                await self.db.execute(
                    text(
                        """SELECT DISTINCT c.body,c.digest FROM evaluation_model_cassettes c
                        WHERE c.scope_key=:scope AND jsonb_exists(c.body,'subject_output_digest')
                          AND c.run_id IN (
                            SELECT public.opencitadel_evaluation_score_judge(v.scope_key,v.id)
                            FROM evaluation_score_sets v JOIN evaluation_batches b ON b.scope_key=v.scope_key AND b.id=v.batch_id
                            WHERE v.scope_key=:scope AND v.source='model' AND b.suite_version=:suite
                            UNION SELECT p.judge_run_id
                            FROM evaluation_pairwise_results p JOIN evaluation_batches b ON b.scope_key=p.scope_key AND b.id=p.batch_id
                            WHERE p.scope_key=:scope AND b.suite_version=:suite)
                        ORDER BY c.digest LIMIT :limit"""
                    ),
                    params(scope, suite=suite_version_id, limit=limit + 1),
                )
            )
            .mappings()
            .all()
        )
        if len(rows) > limit:
            raise ReplayMismatch("judge_cassette_limit_exceeded")
        cassettes = []
        for row in rows:
            try:
                cassette = JudgeCassette.model_validate(row["body"])
            except ValueError as exc:
                raise ReplayMismatch("cassette_unavailable") from exc
            if cassette_digest(cassette) != row["digest"]:
                raise ReplayMismatch("cassette_unavailable")
            cassettes.append(cassette)
        return cassettes

    async def judge_cassette(self, scope, run_id, *, subject_output_digest):
        """A Judge Run's cassette, only for the byte-identical subject output it scored."""
        from app.domain.evaluation.cassette import JudgeCassette, cassette_digest

        row = await self._object("evaluation_model_cassettes", scope, "run_id", run_id)
        if row is None:
            raise ReplayMismatch("cassette_missing")
        try:
            cassette = JudgeCassette.model_validate(row["body"])
        except ValueError as exc:
            raise ReplayMismatch("cassette_unavailable") from exc
        if cassette_digest(cassette) != row["digest"]:
            raise ReplayMismatch("cassette_unavailable")
        if cassette.subject_output_digest != subject_output_digest:
            raise ReplayMismatch("judge_input_changed")
        return cassette

    async def captured(self, scope, run_id, activity_id):
        rows = (
            (
                await self.db.execute(
                    text(
                        "SELECT body,digest FROM evaluation_contract_captures WHERE scope_key=:scope AND run_id=:run AND activity_id=:activity"
                    ),
                    params(scope, run=run_id, activity=activity_id),
                )
            )
            .mappings()
            .all()
        )
        if len(rows) != 1:
            raise ReplayMismatch("contract_unavailable")
        row = rows[0]
        if (
            row["body"].get("unavailable")
            or hashlib.sha256(canonical(row["body"])).hexdigest() != row["digest"]
        ):
            raise ReplayMismatch("contract_unavailable")
        return row["body"]

    async def replay_case(self, scope, result_id):
        """(case key, repetition) of one batch result: selects a multi-case cassette chain."""
        row = (
            (
                await self.db.execute(
                    text(
                        "SELECT c.case_key,r.repetition FROM evaluation_batch_results r JOIN evaluation_case_revisions c ON c.scope_key=r.scope_key AND c.id=r.case_revision_id WHERE r.scope_key=:scope AND r.id=:result"
                    ),
                    params(scope, result=result_id),
                )
            )
            .mappings()
            .first()
        )
        return (row["case_key"], row["repetition"]) if row else None

    async def binding(self, scope, run_id):
        row = (
            (
                await self.db.execute(
                    text(
                        "SELECT version_id,principal,admission FROM evaluation_replay_bindings WHERE scope_key=:scope AND run_id=:run"
                    ),
                    params(scope, run=run_id),
                )
            )
            .mappings()
            .first()
        )
        return dict(row) if row else None

    async def bind(self, scope, run_id, version_id, principal, *, admission=None):
        await self.db.execute(
            text(
                "INSERT INTO evaluation_replay_bindings(run_id,version_id,principal,admission,owner_user_id,team_id,created_by) VALUES(:run,:version,CAST(:principal AS jsonb),CAST(:admission AS jsonb),:owner,:team,:actor) ON CONFLICT DO NOTHING"
            ),
            params(
                scope,
                run=run_id,
                version=version_id,
                principal=principal.model_dump_json(),
                admission=json.dumps(admission or {}),
            ),
        )
        row = await self.binding(scope, run_id)
        if row != {
            "version_id": version_id,
            "principal": principal.model_dump(mode="json"),
            "admission": admission or {},
        }:
            raise ReplayMismatch("replay_binding_changed")

    async def lock_call(self, scope, run_id):
        # Serialize exact slot claims within one run; different repetitions remain independent.
        await self.db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
            {"key": f"replay:{params(scope)['scope']}:{run_id}"},
        )

    async def consumed(self, scope, run_id, activity_id):
        row = (
            (
                await self.db.execute(
                    text(
                        "SELECT slot_id,match_key,version_id FROM evaluation_replay_ledger WHERE scope_key=:scope AND run_id=:run AND activity_id=:activity"
                    ),
                    params(scope, run=run_id, activity=activity_id),
                )
            )
            .mappings()
            .first()
        )
        return dict(row) if row else None

    async def consume(self, scope, run_id, activity_id, version_id, slot):
        taken = await self.db.scalar(
            text(
                "SELECT activity_id FROM evaluation_replay_ledger WHERE scope_key=:scope AND run_id=:run AND version_id=:version AND slot_id=:slot"
            ),
            params(scope, run=run_id, version=version_id, slot=slot.id),
        )
        if taken is not None and taken != activity_id:
            raise ReplayMismatch("slot_already_consumed")
        await self.db.execute(
            text(
                "INSERT INTO evaluation_replay_ledger(run_id,activity_id,version_id,slot_id,match_key,owner_user_id,team_id,created_by) VALUES(:run,:activity,:version,:slot,:key,:owner,:team,:actor) ON CONFLICT DO NOTHING"
            ),
            params(
                scope,
                run=run_id,
                activity=activity_id,
                version=version_id,
                slot=slot.id,
                key=slot.match_key,
            ),
        )

    async def object(self, scope, object_id):
        row = (
            (
                await self.db.execute(
                    text(
                        "SELECT storage_key,digest,size_bytes FROM evaluation_recording_objects WHERE scope_key=:scope AND id=:id AND cleaned_at IS NULL"
                    ),
                    params(scope, id=object_id),
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise ReplayMismatch("recorded_object_unavailable")
        return dict(row)

    async def coverage(self, scope, run_id):
        return (
            (
                await self.db.execute(
                    text(
                        "SELECT (SELECT count(*) FROM evaluation_recording_slots s WHERE s.scope_key=b.scope_key AND s.version_id=b.version_id) AS total,(SELECT count(*) FROM evaluation_replay_ledger l WHERE l.scope_key=b.scope_key AND l.run_id=b.run_id) AS consumed,(SELECT count(*) FROM execution_activity_projection m WHERE m.run_id=b.run_id AND m.failure_code='REPLAY_MISMATCH' AND m.owner_user_id IS NOT DISTINCT FROM b.owner_user_id AND m.team_id IS NOT DISTINCT FROM b.team_id) AS mismatches FROM evaluation_replay_bindings b WHERE scope_key=:scope AND run_id=:run"
                    ),
                    params(scope, run=run_id),
                )
            )
            .mappings()
            .one()
        )

    async def approved(self, scope, run_id, activity_id, *, subject_digest=None):
        # Execution permission derives from committed Run facts. UI projections
        # may lag or be rebuilding and cannot authorize (or deny) a physical send.
        return bool(
            await self.db.scalar(
                text(
                    """SELECT 1 FROM execution_events requested
                    JOIN execution_events decided
                      ON decided.stream_type=requested.stream_type
                     AND decided.stream_id=requested.stream_id
                     AND decided.owner_scope_key=requested.owner_scope_key
                     AND decided.public_payload->>'approval_id'=requested.public_payload->>'approval_id'
                    WHERE requested.stream_type='run' AND requested.stream_id=:run
                      AND requested.owner_scope_key=:scope
                      AND requested.event_type='ApprovalRequested'
                      AND requested.public_payload->>'subject_activity_id'=:activity
                      AND (requested.public_payload->>'subject_digest') IS NOT DISTINCT FROM CAST(:subject AS text)
                      AND decided.event_type='ApprovalDecided'
                      AND decided.public_payload->>'decision'='approved'
                      AND (decided.public_payload->>'expected_subject_digest') IS NOT DISTINCT FROM CAST(:subject AS text)
                      AND decided.stream_version>requested.stream_version
                    LIMIT 1"""
                ),
                params(
                    scope,
                    run=str(run_id),
                    activity=str(activity_id),
                    subject=subject_digest,
                ),
            )
        )

    async def connector_binding(
        self, scope, pack, connector_id, *, lock=False, execution=False, tool_name=None
    ):
        if pack not in {"mcp", "a2a"}:
            raise ValueError("invalid_connector_kind")
        row = await self.db.scalar(
            text(
                f"SELECT to_jsonb(c) FROM {pack}_servers c WHERE id=:id AND enabled AND (visibility='global' OR (CAST(:team AS text) IS NOT NULL AND team_id=:team) OR (CAST(:team AS text) IS NULL AND owner_user_id=:owner AND team_id IS NULL))"
                + (" FOR SHARE" if lock else "")
            ),
            params(scope, id=connector_id),
        )
        if row is None:
            raise ReplayMismatch("connector_unavailable")
        if execution:
            # Selected schemas/policies are bound separately by RecordedContract.
            # Unrelated tool policy edits and presentation timestamps do not
            # change this connector's transport/authorization identity.
            policy = (row.get("tool_policies") or {}).get(tool_name) if tool_name else None
            row = {
                key: value
                for key, value in row.items()
                if key not in {"tool_policies", "created_at", "updated_at", "description"}
            }
            row["selected_tool_policy"] = policy
        # Ciphertext/configuration bytes never leave this metadata boundary.
        return hashlib.sha256(canonical(row)).hexdigest()

    async def content_identity(self, scope, run_id, content_id):
        digest = await self.db.scalar(
            text(
                "SELECT c.content_digest FROM execution_public_content c JOIN execution_content_bindings b USING(content_id) WHERE c.scope_key=:scope AND b.scope_key=:scope AND c.content_id=:id AND b.run_id=:run"
            ),
            params(scope, id=content_id, run=run_id),
        )
        if digest is None:
            raise ReplayMismatch("source_content_unavailable")
        return digest

    async def require_unadmitted(self, scope, run_id):
        if await self.db.scalar(
            text(
                "SELECT EXISTS(SELECT 1 FROM execution_stream_owners WHERE stream_type='run' AND stream_id=:run) OR EXISTS(SELECT 1 FROM execution_command_inbox WHERE stream_type='run' AND stream_id=:run)"
            ),
            {"run": str(run_id)},
        ):
            raise ReplayMismatch("replay_binding_after_admission")
