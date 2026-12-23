"""Tests for the durable processing ledger and audio invalidation graph."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from backend.app import crud
from backend.app.models import (
    AudiobookChapter,
    AudiobookSettings,
    Book,
    ImportedAudiobook,
    ImportedAudiobookTrack,
    ProcessingJob,
    SourceType,
)
from backend.app.services import processing_queue as processing_queue_module
from backend.app.services.audiobook_alignment import TranscriptionInterrupted
from backend.app.services.audiobook_match_validation import MATCH_REVIEW_PREFIX
from backend.app.services.endpoint_pool import EndpointsCoolingDown, EndpointsUnreachable
from backend.app.services.processing_queue import ProcessingQueue, queue_audio_reconciliation, queue_processing_job


@pytest.mark.asyncio
async def test_processing_jobs_use_explicit_resource_policies(sqlite_sessionmaker):
    expected = {
        "clean_book": "cpu",
        "refresh_book": "maintenance",
        "metadata_sync": "llm",
        "generate_sentence_audio": "tts",
        "align_imported_audiobook": "transcription",
    }
    async with sqlite_sessionmaker() as db:
        for index, (job_type, lane) in enumerate(expected.items(), start=1):
            job = await queue_processing_job(
                db=db,
                job_type=job_type,
                dedupe_key=f"lane-test-{index}",
            )
            assert job.resource_lane == lane
            assert job.max_attempts == 3

    async with sqlite_sessionmaker() as db:
        backup = await queue_processing_job(db=db, job_type="create_backup", dedupe_key="backup-lane-test")
        assert backup.resource_lane == "maintenance"
        assert backup.max_attempts == 1


@pytest.mark.asyncio
async def test_processing_queue_creates_backup_under_write_barrier(sqlite_sessionmaker, monkeypatch, tmp_path):
    async with sqlite_sessionmaker() as db:
        job, _created = await crud.create_processing_job(
            db,
            job_type="create_backup",
            resource_lane="maintenance",
            max_attempts=1,
        )
        job.status = "running"
        await db.commit()
        await db.refresh(job)

    observed = {}

    def create_backup(**kwargs):
        observed.update(kwargs)
        assert processing_queue_module.backup_barrier.backup_active is True
        return {"filename": "test.story-manager.zip"}

    monkeypatch.setattr(processing_queue_module, "SessionLocal", sqlite_sessionmaker)
    monkeypatch.setattr(processing_queue_module, "create_backup_archive", create_backup)
    monkeypatch.setattr(processing_queue_module, "LIBRARY_PATH", tmp_path / "library")
    monkeypatch.setattr(processing_queue_module, "BACKUP_PATH", tmp_path / "backups")
    monkeypatch.setattr(processing_queue_module, "DATABASE_URL", "postgresql+psycopg://localhost/test")

    detail = await ProcessingQueue()._execute(job)

    assert detail == "Backup created and verified: test.story-manager.zip"
    assert observed["library_path"] == tmp_path / "library"
    assert observed["backup_path"] == tmp_path / "backups"
    assert processing_queue_module.backup_barrier.backup_active is False


@pytest.mark.asyncio
async def test_worker_defers_claimed_job_when_backup_barrier_wins_race(sqlite_sessionmaker, monkeypatch):
    async with sqlite_sessionmaker() as db:
        job, _created = await crud.create_processing_job(db, job_type="clean_book", resource_lane="cpu")
        job_id = job.id

    # The first wait permits polling, but a backup is active by the time the
    # worker has claimed the job. Stop at the second wait, after deferral.
    barrier = SimpleNamespace(
        backup_active=True,
        wait_until_writes_allowed=AsyncMock(side_effect=[None, asyncio.CancelledError]),
    )
    monkeypatch.setattr(processing_queue_module, "SessionLocal", sqlite_sessionmaker)
    monkeypatch.setattr(processing_queue_module, "backup_barrier", barrier)
    queue = ProcessingQueue()
    execute = AsyncMock()
    monkeypatch.setattr(queue, "_execute_with_heartbeat", execute)

    with pytest.raises(asyncio.CancelledError):
        await queue._run("cpu", 1)

    execute.assert_not_awaited()
    async with sqlite_sessionmaker() as db:
        deferred = await db.get(ProcessingJob, job_id)
        assert deferred.status == "queued"
        assert deferred.attempt_count == 0
        assert deferred.lease_owner is None
        assert deferred.lease_expires_at is None
        assert deferred.progress_detail == "Waiting for library backup to finish"


@pytest.mark.asyncio
async def test_processing_job_claim_is_exclusive_and_heartbeated(sqlite_sessionmaker):
    async with sqlite_sessionmaker() as db:
        job, _created = await crud.create_processing_job(
            db,
            job_type="clean_book",
            resource_lane="cpu",
        )

    async with sqlite_sessionmaker() as db:
        claimed = await crud.claim_processing_job(
            db,
            resource_lane="cpu",
            lease_owner="worker-one",
            lease_seconds=30,
        )
        assert claimed is not None
        assert claimed.id == job.id
        first_expiry = claimed.lease_expires_at

    async with sqlite_sessionmaker() as db:
        assert (
            await crud.claim_processing_job(
                db,
                resource_lane="cpu",
                lease_owner="worker-two",
                lease_seconds=30,
            )
            is None
        )
        assert await crud.heartbeat_processing_job(
            db,
            job.id,
            lease_owner="worker-one",
            lease_seconds=60,
        )
        renewed = await db.get(ProcessingJob, job.id)
        assert renewed.lease_expires_at > first_expiry


@pytest.mark.asyncio
async def test_expired_processing_job_is_reclaimed_until_attempt_limit(sqlite_sessionmaker):
    expired = datetime.now(timezone.utc) - timedelta(seconds=1)
    async with sqlite_sessionmaker() as db:
        job, _created = await crud.create_processing_job(
            db,
            job_type="refresh_book",
            resource_lane="maintenance",
            max_attempts=2,
        )
        job.status = "running"
        job.attempt_count = 1
        job.lease_owner = "dead-worker"
        job.lease_expires_at = expired
        await db.commit()
        job_id = job.id

    async with sqlite_sessionmaker() as db:
        reclaimed = await crud.claim_processing_job(
            db,
            resource_lane="maintenance",
            lease_owner="replacement-worker",
            lease_seconds=30,
        )
        assert reclaimed is not None
        assert reclaimed.id == job_id
        assert reclaimed.attempt_count == 2
        reclaimed.lease_expires_at = expired
        await db.commit()

    async with sqlite_sessionmaker() as db:
        _canceled, exhausted = await crud.recover_abandoned_processing_jobs(db)
        assert exhausted == 1
        failed = await db.get(ProcessingJob, job_id)
        assert failed.status == "error"
        assert "retry limit" in failed.error


@pytest.mark.asyncio
async def test_processing_failure_backoff_and_manual_retry_reset(sqlite_sessionmaker):
    async with sqlite_sessionmaker() as db:
        job, _created = await crud.create_processing_job(
            db,
            job_type="metadata_sync",
            resource_lane="llm",
        )
        claimed = await crud.claim_processing_job(
            db,
            resource_lane="llm",
            lease_owner="worker",
            lease_seconds=30,
        )
        assert claimed is not None
        status = await crud.fail_processing_job(
            db,
            job.id,
            "provider unavailable",
            lease_owner="worker",
            retry_backoff_seconds=5,
        )
        assert status == "queued"
        await db.refresh(job)
        available_at = job.available_at.replace(tzinfo=timezone.utc)
        assert available_at > datetime.now(timezone.utc)

        job.status = "error"
        await db.commit()
        retried = await crud.retry_processing_job(db, job.id)
        assert retried is not None
        assert retried.attempt_count == 0
        retry_at = retried.available_at.replace(tzinfo=timezone.utc)
        assert retry_at <= datetime.now(timezone.utc)


@pytest.mark.asyncio
async def test_active_processing_job_deduplication_includes_running(sqlite_sessionmaker):
    async with sqlite_sessionmaker() as db:
        first, created = await crud.create_processing_job(
            db,
            job_type="clean_all",
            resource_lane="cpu",
            dedupe_key="clean-all",
        )
        assert created
        first.status = "running"
        await db.commit()

        duplicate, created = await crud.create_processing_job(
            db,
            job_type="clean_all",
            resource_lane="cpu",
            dedupe_key="clean-all",
        )
        assert not created
        assert duplicate.id == first.id


@pytest.mark.asyncio
async def test_processing_jobs_are_listed_in_execution_order(sqlite_sessionmaker):
    now = datetime.now(timezone.utc)
    async with sqlite_sessionmaker() as db:
        running_first = ProcessingJob(
            job_type="clean_book",
            status="running",
            started_at=now - timedelta(minutes=10),
            created_at=now - timedelta(minutes=20),
        )
        queued_delayed = ProcessingJob(
            job_type="refresh_book",
            status="queued",
            available_at=now + timedelta(minutes=5),
            created_at=now - timedelta(minutes=15),
        )
        terminal_older = ProcessingJob(
            job_type="metadata_sync",
            status="completed",
            created_at=now - timedelta(minutes=8),
        )
        queued_next = ProcessingJob(
            job_type="audiobook_pipeline",
            status="queued",
            available_at=now,
            created_at=now - timedelta(minutes=5),
        )
        running_second = ProcessingJob(
            job_type="clean_all",
            status="running",
            started_at=now - timedelta(minutes=2),
            created_at=now - timedelta(minutes=3),
        )
        terminal_newer = ProcessingJob(
            job_type="refresh_all",
            status="error",
            created_at=now - timedelta(minutes=1),
        )
        db.add_all(
            [
                running_first,
                queued_delayed,
                terminal_older,
                queued_next,
                running_second,
                terminal_newer,
            ]
        )
        await db.commit()

        rows = await crud.get_processing_jobs(db)

    assert [job.id for job, _book_title in rows] == [
        running_first.id,
        running_second.id,
        queued_next.id,
        queued_delayed.id,
        terminal_newer.id,
        terminal_older.id,
    ]


@pytest.mark.asyncio
async def test_canceled_abandoned_job_is_not_reclaimed(sqlite_sessionmaker):
    async with sqlite_sessionmaker() as db:
        job, _created = await crud.create_processing_job(
            db,
            job_type="refresh_all",
            resource_lane="maintenance",
        )
        claimed = await crud.claim_processing_job(
            db,
            resource_lane="maintenance",
            lease_owner="stopped-worker",
            lease_seconds=30,
        )
        assert claimed is not None
        await crud.request_processing_job_cancel(db, job.id)
        claimed.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await db.commit()

    async with sqlite_sessionmaker() as db:
        canceled, _exhausted = await crud.recover_abandoned_processing_jobs(db)
        assert canceled == 1
        recovered = await db.get(ProcessingJob, job.id)
        assert recovered.status == "canceled"
        assert recovered.lease_owner is None
        assert (
            await crud.claim_processing_job(
                db,
                resource_lane="maintenance",
                lease_owner="replacement-worker",
                lease_seconds=30,
            )
            is None
        )


@pytest.mark.asyncio
async def test_audiobook_import_automatically_queues_whisper_alignment(
    sqlite_sessionmaker,
    monkeypatch,
):
    async with sqlite_sessionmaker() as db:
        book = Book(
            title="Auto Align",
            author="Narrator",
            source_type=SourceType.epub,
            immutable_path="library/auto-align-immutable.epub",
            current_path="library/auto-align.epub",
            content_version=1,
        )
        db.add(book)
        await db.flush()
        chapter = AudiobookChapter(
            book_id=book.id,
            chapter_number=1,
            title="Chapter 1",
            stable_chapter_key="auto-align-chapter",
            spine_order=0,
        )
        edition = ImportedAudiobook(
            book_id=book.id,
            name="Human narration",
            status="queued",
        )
        db.add_all([chapter, edition])
        await db.flush()
        db.add(
            AudiobookSettings(
                transcription_provider="whisperx",
                transcription_base_url="http://whisper:8002",
            )
        )
        job = ProcessingJob(
            job_type="import_audiobook",
            status="running",
            book_id=book.id,
            target_type="imported_audiobook",
            target_id=edition.id,
            payload={"auto_align": True},
            dedupe_key=f"import_audiobook:imported_audiobook:{edition.id}",
        )
        db.add(job)
        await db.commit()

    async def fake_import(edition_id, db):
        selected = await db.get(ImportedAudiobook, edition_id)
        selected.status = "ready"
        selected.matched_content_version = 1
        db.add(
            ImportedAudiobookTrack(
                imported_audiobook_id=edition_id,
                matched_chapter_id=chapter.id,
                sequence_order=1,
                title="Chapter 1",
                audio_file_path="library/audio.m4b",
                media_type="audio/mp4",
                source_start_ms=0,
                source_end_ms=10_000,
                duration_ms=10_000,
            )
        )
        await db.commit()

    monkeypatch.setattr(processing_queue_module, "SessionLocal", sqlite_sessionmaker)
    monkeypatch.setattr(processing_queue_module, "process_import", fake_import)
    queue = ProcessingQueue()

    detail = await queue._execute(job)

    assert detail.endswith("timestamp alignment queued")
    async with sqlite_sessionmaker() as db:
        alignment_job = (
            await db.execute(
                select(ProcessingJob).where(
                    ProcessingJob.job_type == "align_imported_audiobook",
                    ProcessingJob.target_id == edition.id,
                )
            )
        ).scalar_one()
        assert alignment_job.parent_job_id == job.id


async def _matched_edition(db, *, provider: str | None) -> ImportedAudiobook:
    book = Book(
        title="Whisper After Matching",
        author="Narrator",
        source_type=SourceType.epub,
        immutable_path="library/whisper-after-immutable.epub",
        current_path="library/whisper-after.epub",
        content_version=1,
    )
    db.add(book)
    await db.flush()
    chapter = AudiobookChapter(book_id=book.id, chapter_number=1, title="Chapter 1", spine_order=0)
    edition = ImportedAudiobook(
        book_id=book.id,
        name="Human narration",
        status="ready",
        alignment_method="estimated",
        matched_content_version=1,
    )
    db.add_all([chapter, edition])
    await db.flush()
    db.add(
        ImportedAudiobookTrack(
            imported_audiobook_id=edition.id,
            matched_chapter_id=chapter.id,
            sequence_order=1,
            title="Chapter 1",
            audio_file_path="library/audio.m4b",
            media_type="audio/mp4",
            source_start_ms=0,
            source_end_ms=10_000,
            duration_ms=10_000,
        )
    )
    if provider is not None:
        db.add(AudiobookSettings(transcription_provider=provider, transcription_base_url="http://whisper:8002"))
    await db.commit()
    return edition


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "job_type,provider,previously_aligned,queued",
    [
        # Estimated-only editions now get Whisper timings once a provider exists.
        ("rematch_imported_audiobook", "whisperx", False, True),
        ("rebuild_imported_audiobook", "whisperx", False, True),
        # Without a provider, only editions that had Whisper timings re-align
        # (so the alignment step can report why they were lost).
        ("rematch_imported_audiobook", None, False, False),
        ("rematch_imported_audiobook", None, True, True),
        ("rebuild_imported_audiobook", None, False, False),
    ],
)
async def test_matching_jobs_queue_whisper_alignment_when_configured(
    sqlite_sessionmaker, monkeypatch, job_type, provider, previously_aligned, queued
):
    async with sqlite_sessionmaker() as db:
        edition = await _matched_edition(db, provider=provider)
        job = ProcessingJob(
            job_type=job_type,
            status="running",
            book_id=edition.book_id,
            target_type="imported_audiobook",
            target_id=edition.id,
            target_content_version=1,
            payload={"realign": previously_aligned} if job_type == "rematch_imported_audiobook" else {},
            dedupe_key=f"{job_type}:imported_audiobook:{edition.id}",
        )
        db.add(job)
        await db.commit()

    rebuild_result = processing_queue_module.HumanAudiobookRebuildResult(
        matched_track_count=1, track_count=1, realign=previously_aligned, derived_revision=1
    )
    monkeypatch.setattr(processing_queue_module, "SessionLocal", sqlite_sessionmaker)
    monkeypatch.setattr(processing_queue_module, "rematch_imported_audiobook", AsyncMock(return_value=1))
    monkeypatch.setattr(processing_queue_module, "rebuild_imported_audiobook", AsyncMock(return_value=rebuild_result))
    queue = ProcessingQueue()
    monkeypatch.setattr(queue, "enqueue", AsyncMock())

    detail = await queue._execute(job)

    async with sqlite_sessionmaker() as db:
        alignment_jobs = (
            (
                await db.execute(
                    select(ProcessingJob).where(
                        ProcessingJob.job_type == "align_imported_audiobook",
                        ProcessingJob.target_id == edition.id,
                    )
                )
            )
            .scalars()
            .all()
        )
    assert detail.endswith("timestamp alignment queued") is queued
    assert [(j.parent_job_id, j.target_content_version) for j in alignment_jobs] == ([(job.id, 1)] if queued else [])


_BLOCKED = f"{MATCH_REVIEW_PREFIX} Chapter 2 has no narration."


async def _run_edition_job(sqlite_sessionmaker, monkeypatch, *, job_type: str, payload: dict) -> tuple[int, int, AsyncMock]:
    """Claim and run one human-audiobook job; return (job id, edition id, notifier)."""
    async with sqlite_sessionmaker() as db:
        edition = await _matched_edition(db, provider="whisperx")
        job, _created = await crud.create_processing_job(
            db,
            job_type=job_type,
            book_id=edition.book_id,
            target_type="imported_audiobook",
            target_id=edition.id,
            target_content_version=1,
            payload=payload,
            resource_lane=processing_queue_module.JOB_POLICIES[job_type][0],
        )
        claimed = await crud.claim_processing_job(db, resource_lane=job.resource_lane, lease_owner="owner", lease_seconds=60)
        assert claimed is not None and claimed.id == job.id
        job_id, edition_id = job.id, edition.id

    notify = AsyncMock()
    monkeypatch.setattr(processing_queue_module, "SessionLocal", sqlite_sessionmaker)
    monkeypatch.setattr(processing_queue_module, "emit_notification", notify)
    queue = ProcessingQueue()
    monkeypatch.setattr(queue, "enqueue", AsyncMock())
    await queue._process_claimed_job(claimed, "owner")
    return job_id, edition_id, notify


async def _flag_matches(edition_id, db):
    # The audio plays; the stored reason holds back synchronized text.
    edition = await db.get(ImportedAudiobook, edition_id)
    edition.status = "ready"
    edition.match_review_reason = _BLOCKED
    await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("dropped", [False, True])
async def test_offline_gpu_releases_the_lease_and_probes_before_claiming_more_jobs(
    sqlite_sessionmaker, monkeypatch, dropped, caplog
):
    async with sqlite_sessionmaker() as db:
        edition = await _matched_edition(db, provider="whisperx")
        jobs = []
        for target_id in [edition.id, edition.id + 1]:
            job, _ = await crud.create_processing_job(
                db,
                job_type="align_imported_audiobook",
                target_type="imported_audiobook",
                target_id=target_id,
                resource_lane="transcription",
            )
            jobs.append(job.id)
        first = await crud.claim_processing_job(db, resource_lane="transcription", lease_owner="owner", lease_seconds=60)
        assert first.id == jobs[0]

    offline = EndpointsUnreachable("transcription", httpx.ConnectTimeout(""), 60)
    align = AsyncMock(side_effect=[TranscriptionInterrupted("Disconnected") if dropped else offline, "aligned"])
    notify = AsyncMock()
    probe = AsyncMock(side_effect=[EndpointsCoolingDown("transcription", 23), *[offline] * 5, {"status": "ready"}])
    monkeypatch.setattr(processing_queue_module, "SessionLocal", sqlite_sessionmaker)
    monkeypatch.setattr(processing_queue_module, "process_alignment", align)
    monkeypatch.setattr(processing_queue_module, "emit_notification", notify)
    monkeypatch.setattr(processing_queue_module, "transcription_service_health", probe)
    queue = ProcessingQueue()
    queue._retry_backoff_seconds = 0
    await queue._process_claimed_job(first, "owner")
    assert not [r for r in caplog.records if r.name == processing_queue_module.__name__ and r.levelname == "ERROR"]

    async with sqlite_sessionmaker() as db:
        waiting = await db.get(ProcessingJob, first.id)
        assert waiting.status == "queued" and waiting.attempt_count == int(dropped)
        assert waiting.lease_owner is None and waiting.lease_expires_at is None and waiting.heartbeat_at is None
        if dropped:
            assert waiting.error == "Disconnected" and waiting.progress_detail == "Waiting for a transcription endpoint"
        else:
            assert waiting.error is None and waiting.progress_detail == str(offline)
            assert waiting.available_at == first.available_at
        assert await crud.request_processing_job_cancel(db, jobs[1])

    # Force several offline intervals through the real worker loop. No claim
    # should happen during the outage, even on the fourth missed connection.
    waits = []
    real_sleep = asyncio.sleep

    async def sleep(seconds):
        if seconds in (23, 60):
            waits.append(seconds)
            if len(waits) == 5:
                async with sqlite_sessionmaker() as db:
                    settings = await crud.audiobook.get_audiobook_settings(db)
                    settings.transcription_base_url = "http://replacement:8002"
                    await db.commit()
        else:
            await real_sleep(seconds)

    monkeypatch.setattr(processing_queue_module.asyncio, "sleep", sleep)
    claim = crud.claim_processing_job
    claimed = []

    async def claim_after_outage(db, **kwargs):
        if claimed:
            raise asyncio.CancelledError
        claimed.append(probe.await_count)
        return await claim(db, **kwargs)

    monkeypatch.setattr(crud, "claim_processing_job", claim_after_outage)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(queue._run("transcription", 1), timeout=3)
    assert claimed == [7]
    assert waits == [23, 60, 60, 60, 60, 60]
    assert probe.await_args.args[0].transcription_base_url == "http://replacement:8002"
    assert all(call.kwargs["recovery_probe"] for call in probe.await_args_list)
    assert align.await_count == 2
    notify.assert_not_awaited()
    async with sqlite_sessionmaker() as db:
        finished = await db.get(ProcessingJob, first.id)
        assert finished.status == "completed" and finished.attempt_count == 1 + int(dropped)
        canceled = await db.get(ProcessingJob, jobs[1])
        assert canceled.status == "canceled" and canceled.attempt_count == 0


@pytest.mark.asyncio
async def test_repeated_disconnects_with_healthy_probes_still_exhaust_one_job(sqlite_sessionmaker, monkeypatch, caplog):
    async with sqlite_sessionmaker() as db:
        edition = await _matched_edition(db, provider="whisperx")
        job = await queue_processing_job(
            db=db, job_type="align_imported_audiobook", target_type="imported_audiobook", target_id=edition.id
        )
    align = AsyncMock(side_effect=TranscriptionInterrupted("Connection reset"))
    probe = AsyncMock(return_value={"status": "ready"})
    notify = AsyncMock()
    monkeypatch.setattr(processing_queue_module, "SessionLocal", sqlite_sessionmaker)
    monkeypatch.setattr(processing_queue_module, "process_alignment", align)
    monkeypatch.setattr(processing_queue_module, "emit_notification", notify)
    monkeypatch.setattr(processing_queue_module, "transcription_service_health", probe)
    queue = ProcessingQueue()
    queue._retry_backoff_seconds = 0
    for _ in range(3):
        async with sqlite_sessionmaker() as db:
            claimed = await crud.claim_processing_job(db, resource_lane="transcription", lease_owner="w", lease_seconds=60)
        assert claimed.id == job.id
        await queue._process_claimed_job(claimed, "w")
        await queue._check_transcription_recovery()
    async with sqlite_sessionmaker() as db:
        failed = await db.get(ProcessingJob, job.id)
        assert failed.status == "error" and failed.attempt_count == 3 and failed.error == "Connection reset"
    assert probe.await_count == 2  # No polling once the queue is empty.
    notify.assert_awaited_once()
    errors = [r for r in caplog.records if r.name == processing_queue_module.__name__ and r.levelname == "ERROR"]
    assert len(errors) == 1 and errors[0].exc_info[0] is TranscriptionInterrupted


@pytest.mark.asyncio
async def test_deferral_respects_lost_lease_and_racing_cancel(sqlite_sessionmaker):
    async with sqlite_sessionmaker() as db:
        job, _ = await crud.create_processing_job(db, job_type="align_imported_audiobook", resource_lane="transcription")
        await crud.claim_processing_job(db, resource_lane="transcription", lease_owner="owner", lease_seconds=60)
        assert not await crud.defer_processing_job(db, job.id, lease_owner="stale", detail="Waiting")
        assert job.status == "running" and job.attempt_count == 1
        await crud.request_processing_job_cancel(db, job.id)
        assert not await crud.defer_processing_job(db, job.id, lease_owner="owner", detail="Waiting")
        assert job.status == "canceled" and job.lease_owner is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "job_type,payload,patch",
    [
        # The audio imported but the chapter matches need a person.
        ("import_audiobook", {"auto_align": True}, {"process_import": _flag_matches}),
        ("rematch_imported_audiobook", {"realign": True}, {"rematch_imported_audiobook": _flag_matches}),
        ("rebuild_imported_audiobook", {}, {"rebuild_imported_audiobook": _flag_matches}),
        ("align_imported_audiobook", {}, {"process_alignment": AsyncMock(return_value="needs_review")}),
        # Nothing to retry until the owner sets up transcription.
        ("align_imported_audiobook", {}, {"process_alignment": AsyncMock(return_value="not_configured")}),
    ],
)
async def test_failures_only_a_person_can_fix_complete_without_retry_or_alert(
    sqlite_sessionmaker, monkeypatch, job_type, payload, patch
):
    for name, value in patch.items():
        monkeypatch.setattr(processing_queue_module, name, value)

    job_id, edition_id, notify = await _run_edition_job(sqlite_sessionmaker, monkeypatch, job_type=job_type, payload=payload)

    notify.assert_not_awaited()
    async with sqlite_sessionmaker() as db:
        job = await db.get(ProcessingJob, job_id)
        assert job.status == "completed"
        assert job.attempt_count == 1
        assert job.error is None
        alignment_jobs = (
            (
                await db.execute(
                    select(ProcessingJob).where(
                        ProcessingJob.job_type == "align_imported_audiobook",
                        ProcessingJob.target_id == edition_id,
                        ProcessingJob.id != job_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert alignment_jobs == []


@pytest.mark.asyncio
async def test_match_check_job_refreshes_stored_reviews(sqlite_sessionmaker, monkeypatch):
    async with sqlite_sessionmaker() as db:
        repaired = await _matched_edition(db, provider=None)
        # A reason recorded before the matches were repaired.
        repaired.match_review_reason = _BLOCKED
        await db.commit()
        job, _created = await crud.create_processing_job(
            db,
            job_type="revalidate_audiobook_matches",
            resource_lane=processing_queue_module.JOB_POLICIES["revalidate_audiobook_matches"][0],
        )
        claimed = await crud.claim_processing_job(db, resource_lane=job.resource_lane, lease_owner="owner", lease_seconds=60)
        assert claimed is not None and claimed.id == job.id
        job_id, edition_id = job.id, repaired.id

    monkeypatch.setattr(processing_queue_module, "SessionLocal", sqlite_sessionmaker)
    await ProcessingQueue()._process_claimed_job(claimed, "owner")

    async with sqlite_sessionmaker() as db:
        job = await db.get(ProcessingJob, job_id)
        assert job.status == "completed"
        assert job.progress_detail == "Checked 1 human audiobooks; 0 need chapter match review"
        edition = await db.get(ImportedAudiobook, edition_id)
        assert edition.status == "ready"
        assert edition.match_review_reason is None


async def _fail_import(edition_id, db):
    edition = await db.get(ImportedAudiobook, edition_id)
    edition.status = "error"
    edition.error = "Could not read the audio files."
    await db.commit()


async def _fail_alignment(edition_id, db):
    edition = await db.get(ImportedAudiobook, edition_id)
    edition.alignment_error = "Whisper timed out"
    await db.commit()
    return "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "job_type,patch,error",
    [
        ("import_audiobook", {"process_import": _fail_import}, "Could not read the audio files."),
        ("align_imported_audiobook", {"process_alignment": _fail_alignment}, "Whisper timed out"),
    ],
)
async def test_transient_audiobook_failures_are_retried(sqlite_sessionmaker, monkeypatch, job_type, patch, error):
    for name, value in patch.items():
        monkeypatch.setattr(processing_queue_module, name, value)

    job_id, _edition_id, notify = await _run_edition_job(sqlite_sessionmaker, monkeypatch, job_type=job_type, payload={})

    notify.assert_not_awaited()  # Only the final attempt announces a failure.
    async with sqlite_sessionmaker() as db:
        job = await db.get(ProcessingJob, job_id)
        assert job.status == "queued"
        assert job.attempt_count == 1
        assert job.error == error


@pytest.mark.asyncio
async def test_processing_api_queues_lists_cancels_and_retries(app_client, sqlite_sessionmaker):
    async with sqlite_sessionmaker() as db:
        book = Book(
            title="Queue Me",
            author="Worker",
            source_type=SourceType.epub,
            immutable_path="library/queue-me-immutable.epub",
            current_path="library/queue-me.epub",
        )
        db.add(book)
        await db.commit()
        await db.refresh(book)
        book_id = book.id

    response = app_client.post(
        "/api/processing/jobs",
        json={"job_type": "clean_book", "book_ids": [book_id]},
    )
    assert response.status_code == 202
    job = response.json()["jobs"][0]
    assert job["status"] == "queued"
    assert job["book_id"] == book_id

    response = app_client.get("/api/processing/jobs?statuses=queued")
    assert response.status_code == 200
    assert response.json()[0]["book_title"] == "Queue Me"

    response = app_client.delete(f"/api/processing/jobs/{job['id']}")
    assert response.status_code == 200
    assert response.json()["status"] == "canceled"

    response = app_client.post(f"/api/processing/jobs/{job['id']}/retry")
    assert response.status_code == 200
    assert response.json()["status"] == "queued"

    response = app_client.post(f"/api/books/{book_id}/retry-cover")
    assert response.status_code == 200
    assert response.headers["x-processing-job-id"]
    async with sqlite_sessionmaker() as db:
        cover_job = await db.get(ProcessingJob, int(response.headers["x-processing-job-id"]))
        assert cover_job is not None
        assert cover_job.job_type == "retry_cover"


@pytest.mark.asyncio
async def test_audio_reconciliation_invalidates_generated_and_human_derivatives(db):
    book = Book(
        title="Changed Text",
        author="Cleaner",
        source_type=SourceType.epub,
        immutable_path="library/changed-immutable.epub",
        current_path="library/changed.epub",
        audiobook_enabled=True,
        audiobook_revision=3,
        audiobook_source_content_version=1,
        audiobook_publication_state="complete",
        content_version=2,
    )
    db.add(book)
    await db.flush()
    edition = ImportedAudiobook(
        book_id=book.id,
        name="Human edition",
        status="ready",
        alignment_method="transcribed",
        matched_content_version=1,
    )
    blocked = ImportedAudiobook(
        book_id=book.id,
        name="Blocked edition",
        status="ready",
        alignment_method="estimated",
        matched_content_version=1,
        match_review_reason=_BLOCKED,
    )
    failed_import = ImportedAudiobook(
        book_id=book.id,
        name="Failed import",
        status="error",
        alignment_method="estimated",
        matched_content_version=1,
        error="Could not read the audio files.",
    )
    pending = ImportedAudiobook(book_id=book.id, name="Pending import", status="queued")
    # An import queued again after an earlier attempt left its tracks behind.
    retrying = ImportedAudiobook(
        book_id=book.id,
        name="Retried import",
        status="queued",
        alignment_method="estimated",
        matched_content_version=1,
    )
    db.add_all([edition, blocked, failed_import, pending, retrying])
    await db.flush()
    for imported in (edition, blocked, failed_import, retrying):
        db.add(
            ImportedAudiobookTrack(
                imported_audiobook_id=imported.id,
                sequence_order=1,
                title="Chapter 1",
                audio_file_path="library/audio.m4b",
                media_type="audio/mp4",
                source_start_ms=0,
                source_end_ms=10_000,
                duration_ms=10_000,
            )
        )
    await db.commit()

    jobs = await queue_audio_reconciliation(book, db, parent_job_id=None)
    await db.refresh(book)
    for imported in (edition, blocked, failed_import, pending, retrying):
        await db.refresh(imported)

    assert book.audiobook_publication_state == "stale"
    assert edition.status == "stale"
    # The new text may resolve a match review, so it is rematched too.
    assert blocked.status == "stale"
    # A failed import keeps its error (retrying the import picks up the new
    # text), and a queued import matches the new text when it runs.
    assert failed_import.status == "error"
    assert pending.status == "queued"
    assert retrying.status == "queued"
    assert [(job.job_type, job.target_id) for job in jobs] == [
        ("rematch_imported_audiobook", edition.id),
        ("rematch_imported_audiobook", blocked.id),
        ("audiobook_pipeline", book.id),
    ]
    assert jobs[0].payload["realign"] is True
    assert jobs[1].payload["realign"] is False
    assert all(job.target_content_version == 2 for job in jobs)


@pytest.mark.asyncio
async def test_touching_content_marks_published_audiobook_stale(db):
    book = Book(
        title="Published",
        author="Versioned",
        source_type=SourceType.epub,
        immutable_path="library/published-immutable.epub",
        current_path="library/published.epub",
        audiobook_enabled=True,
        audiobook_revision=1,
        audiobook_source_content_version=1,
        audiobook_publication_state="complete",
        content_version=1,
    )
    db.add(book)
    await db.commit()

    await crud.touch_book_content(db, book)
    await db.commit()
    result = await db.execute(select(ProcessingJob))

    assert book.content_version == 2
    assert book.audiobook_pending_content_version == 2
    assert book.audiobook_publication_state == "stale"
    assert result.scalars().all() == []


@pytest.mark.asyncio
async def test_progress_mirror_updates_the_durable_job(monkeypatch, sqlite_sessionmaker):
    monkeypatch.setattr(processing_queue_module, "SessionLocal", sqlite_sessionmaker)
    async with sqlite_sessionmaker() as db:
        job, _created = await crud.create_processing_job(db, job_type="metadata_sync")
        job_id = job.id

    async def operation():
        await asyncio.sleep(0.55)
        return "done"

    async def snapshot():
        return 2, 5, "Checked 2 of 5 books"

    result = await ProcessingQueue()._run_with_progress_mirror(job_id, operation, snapshot)

    async with sqlite_sessionmaker() as db:
        job = await db.get(ProcessingJob, job_id)
        assert job is not None
        assert result == "done"
        assert job.progress_current == 2
        assert job.progress_total == 5
        assert job.progress_detail == "Checked 2 of 5 books"


@pytest.mark.asyncio
async def test_progress_poll_does_not_report_a_handled_disconnect_to_the_event_loop(monkeypatch):
    # The interrupted upload must outlast a progress poll to reproduce this.
    polled = asyncio.Event()
    queue = ProcessingQueue()
    monkeypatch.setattr(queue, "_update_progress", AsyncMock())
    unhandled = []
    monkeypatch.setattr(asyncio.get_running_loop(), "call_exception_handler", unhandled.append)

    async def operation():
        await polled.wait()
        raise TranscriptionInterrupted("Disconnected")

    async def snapshot():
        polled.set()
        return 12, 60, "Transcribing chapter 13"

    with pytest.raises(TranscriptionInterrupted, match="Disconnected"):
        await asyncio.wait_for(queue._run_with_progress_mirror(1, operation, snapshot), timeout=3)
    assert not unhandled


@pytest.mark.asyncio
async def test_heartbeat_tolerates_transient_database_errors(monkeypatch):
    queue = ProcessingQueue()
    queue._heartbeat_seconds = 0
    queue._lease_seconds = 60
    calls = {"count": 0}

    class FlakySession:
        async def __aenter__(self):
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("database restarting")
            return object()

        async def __aexit__(self, *exc_info):
            return False

    monkeypatch.setattr(processing_queue_module, "SessionLocal", FlakySession)
    monkeypatch.setattr(processing_queue_module.crud, "is_processing_job_cancel_requested", AsyncMock(return_value=False))
    monkeypatch.setattr(processing_queue_module.crud, "heartbeat_processing_job", AsyncMock(side_effect=[True, False]))

    assert await queue._heartbeat(1, "owner") == "lost"
    assert calls["count"] == 3


@pytest.mark.asyncio
async def test_operation_is_cancelled_when_heartbeat_raises(monkeypatch):
    queue = ProcessingQueue()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def execute(_job):
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "done"

    async def heartbeat(_job_id, _owner):
        await started.wait()
        raise RuntimeError("heartbeat exploded")

    monkeypatch.setattr(queue, "_execute", execute)
    monkeypatch.setattr(queue, "_heartbeat", heartbeat)

    with pytest.raises(RuntimeError, match="heartbeat exploded"):
        await queue._execute_with_heartbeat(SimpleNamespace(id=1), "owner")
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_worker_survives_database_error_while_recording_failure(sqlite_sessionmaker, monkeypatch):
    async with sqlite_sessionmaker() as db:
        await crud.create_processing_job(db, job_type="clean_book", resource_lane="cpu")

    barrier = SimpleNamespace(
        backup_active=False,
        # Poll once, then stop the worker on its next iteration.
        wait_until_writes_allowed=AsyncMock(side_effect=[None, asyncio.CancelledError]),
    )
    monkeypatch.setattr(processing_queue_module, "SessionLocal", sqlite_sessionmaker)
    monkeypatch.setattr(processing_queue_module, "backup_barrier", barrier)
    fail = AsyncMock(side_effect=RuntimeError("database unavailable"))
    monkeypatch.setattr(processing_queue_module.crud, "fail_processing_job", fail)
    queue = ProcessingQueue()
    queue._poll_seconds = 0
    monkeypatch.setattr(queue, "_execute_with_heartbeat", AsyncMock(side_effect=ValueError("job failed")))

    # The worker keeps looping (and reaches the next barrier wait) instead of dying.
    with pytest.raises(asyncio.CancelledError):
        await queue._run("cpu", 1)
    assert fail.await_count == processing_queue_module._BOOKKEEPING_ATTEMPTS


@pytest.mark.asyncio
async def test_completed_job_is_not_failed_when_completion_commit_is_retried(sqlite_sessionmaker, monkeypatch):
    async with sqlite_sessionmaker() as db:
        job, _created = await crud.create_processing_job(db, job_type="clean_book", resource_lane="cpu")
        job_id = job.id
        claimed = await crud.claim_processing_job(db, resource_lane="cpu", lease_owner="owner", lease_seconds=60)
        assert claimed is not None and claimed.id == job_id

    monkeypatch.setattr(processing_queue_module, "SessionLocal", sqlite_sessionmaker)
    real_complete = processing_queue_module.crud.complete_processing_job
    complete = AsyncMock(side_effect=[RuntimeError("commit failed"), None])

    async def flaky_complete(*args, **kwargs):
        await complete(*args, **kwargs)
        return await real_complete(*args, **kwargs)

    monkeypatch.setattr(processing_queue_module.crud, "complete_processing_job", flaky_complete)
    fail = AsyncMock()
    monkeypatch.setattr(processing_queue_module.crud, "fail_processing_job", fail)
    queue = ProcessingQueue()
    queue._poll_seconds = 0
    monkeypatch.setattr(queue, "_execute_with_heartbeat", AsyncMock(return_value="Cleaned"))

    await queue._process_claimed_job(claimed, "owner")

    fail.assert_not_awaited()
    async with sqlite_sessionmaker() as db:
        finished = await db.get(ProcessingJob, job_id)
        assert finished.status == "completed"
