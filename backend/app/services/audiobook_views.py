"""Read models for audiobook editions, tracks and chapters."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree as ET

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import crud
from ..audiobook_schemas import (
    ChapterResponse,
    ImportedAudiobookResponse,
    ImportedTrackResponse,
)
from ..models import (
    AudiobookChapter,
    AudiobookSentence,
    Book,
    ImportedAudiobook,
    ImportedAudiobookCue,
    ImportedAudiobookTrack,
)
from .audiobook_import import (
    CURRENT_DERIVED_FORMAT_VERSION,
    CURRENT_HUMAN_AUDIOBOOK_PIPELINE_VERSION,
)
from ..lifecycle import ImportedAudiobookStatus
from .library_paths import resolve_library_file
from .audiobook_match_validation import require_synchronized_text
from .audiobook_status import human_edition_jobs, human_edition_status, transcription_configured

# Import and rematch jobs write tracks and matches one at a time while the UI
# polls. A review reason left from before the job started does not describe
# that partial state; each job records a fresh one when it finishes.
_MATCHES_IN_PROGRESS = frozenset(
    {
        ImportedAudiobookStatus.QUEUED.value,
        ImportedAudiobookStatus.IMPORTING.value,
        ImportedAudiobookStatus.STALE.value,
    }
)


class AudiobookViewNotFoundError(LookupError):
    """A requested book, edition, track or derived document does not exist."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


async def require_book(book_id: int, db: AsyncSession) -> Book:
    book = await db.get(Book, book_id)
    if book is None:
        raise AudiobookViewNotFoundError("Book not found")
    return book


async def find_imported_track(
    edition_id: int,
    track_id: int,
    db: AsyncSession,
) -> tuple[ImportedAudiobook, ImportedAudiobookTrack]:
    edition = await db.get(ImportedAudiobook, edition_id)
    track = await db.get(ImportedAudiobookTrack, track_id)
    if edition is None or track is None or track.imported_audiobook_id != edition.id:
        raise AudiobookViewNotFoundError("Imported audiobook track not found")
    await require_book(edition.book_id, db)
    return edition, track


def canonical_track_ids_by_audio_path(tracks: list[ImportedAudiobookTrack]) -> dict[str, int]:
    canonical_ids: dict[str, int] = {}
    for track in tracks:
        canonical_ids.setdefault(track.audio_file_path, track.id)
    return canonical_ids


async def find_canonical_audio_track_id(track: ImportedAudiobookTrack, db: AsyncSession) -> int:
    result = await db.execute(
        select(ImportedAudiobookTrack.id)
        .where(
            ImportedAudiobookTrack.imported_audiobook_id == track.imported_audiobook_id,
            ImportedAudiobookTrack.audio_file_path == track.audio_file_path,
        )
        .order_by(ImportedAudiobookTrack.sequence_order)
        .limit(1)
    )
    return result.scalar_one()


async def imported_audiobook_response(
    edition: ImportedAudiobook,
    db: AsyncSession,
    *,
    is_reader_default: bool = False,
    transcription_ready: bool | None = None,
) -> ImportedAudiobookResponse:
    result = await db.execute(
        select(ImportedAudiobookTrack)
        .where(ImportedAudiobookTrack.imported_audiobook_id == edition.id)
        .order_by(ImportedAudiobookTrack.sequence_order)
    )
    tracks = list(result.scalars().all())
    job = (await human_edition_jobs([edition], db)).get(edition.id)
    job_active = job is not None and job.status in ("queued", "running")
    matching_error = edition.match_review_reason if edition.status not in _MATCHES_IN_PROGRESS else None
    canonical_audio_track_ids = canonical_track_ids_by_audio_path(tracks)
    audio_paths = {
        path for track in tracks if (path := resolve_library_file(track.audio_file_path)) is not None and path.is_file()
    }
    chapter_ids = {track.matched_chapter_id for track in tracks if track.matched_chapter_id is not None}
    chapters = {}
    if chapter_ids:
        chapter_result = await db.execute(select(AudiobookChapter).where(AudiobookChapter.id.in_(chapter_ids)))
        chapters = {chapter.id: chapter for chapter in chapter_result.scalars().all()}
    cue_counts = {}
    if tracks:
        cue_result = await db.execute(
            select(ImportedAudiobookCue.track_id, func.count(ImportedAudiobookCue.id))
            .where(ImportedAudiobookCue.track_id.in_([track.id for track in tracks]))
            .group_by(ImportedAudiobookCue.track_id)
        )
        cue_counts = {track_id: count for track_id, count in cue_result.all()}
    needs_asset_upgrade = (
        not edition.source_manifest_sha256 or (edition.derived_format_version or 0) < CURRENT_DERIVED_FORMAT_VERSION
    )
    # A Whisper failure is retried by realigning; rebuilding would not help.
    needs_rebuild = needs_asset_upgrade or (edition.pipeline_version or 0) < CURRENT_HUMAN_AUDIOBOOK_PIPELINE_VERSION
    book = await db.get(Book, edition.book_id)
    if transcription_ready is None:
        transcription_ready = await transcription_configured(db)
    state = human_edition_status(
        edition,
        has_epub=book is not None and bool(book.current_path),
        content_version=(book.content_version if book is not None else None) or 1,
        transcription_configured=transcription_ready,
        job=job,
    )
    return ImportedAudiobookResponse(
        id=edition.id,
        book_id=edition.book_id,
        name=edition.name,
        source_type=edition.source_type,
        asin=edition.asin,
        status=edition.status,
        alignment_method=edition.alignment_method,
        original_filenames=edition.original_filenames or [],
        duration_ms=edition.duration_ms,
        audio_size_bytes=sum(path.stat().st_size for path in audio_paths),
        source_size_bytes=edition.source_size_bytes,
        source_manifest_sha256=edition.source_manifest_sha256,
        derived_revision=edition.derived_revision or 0,
        derived_format_version=edition.derived_format_version or 0,
        pipeline_version=edition.pipeline_version or 0,
        needs_upgrade=needs_asset_upgrade,
        needs_rebuild=needs_rebuild,
        progress_current=job.progress_current if job is not None and job_active else edition.progress_current or 0,
        progress_total=(
            (job.progress_total or edition.progress_total or 0)
            if job is not None and job_active
            else edition.progress_total or 0
        ),
        progress_detail=edition.progress_detail,
        error=edition.error,
        alignment_error=edition.alignment_error,
        matching_error=matching_error,
        created_at=edition.created_at,
        is_reader_default=is_reader_default and matching_error is None,
        state=state.state,
        state_label=state.label,
        state_detail=state.detail,
        next_action=state.next_action,
        next_action_label=state.action_label,
        processing_job_id=job.id if job is not None else None,
        tracks=[
            ImportedTrackResponse(
                id=track.id,
                sequence_order=track.sequence_order,
                title=track.title,
                matched_chapter_id=track.matched_chapter_id,
                matched_chapter_title=(
                    chapters[track.matched_chapter_id].title
                    if track.matched_chapter_id is not None and track.matched_chapter_id in chapters
                    else None
                ),
                match_method=track.match_method,
                source_start_ms=track.source_start_ms,
                source_end_ms=track.source_end_ms,
                duration_ms=track.duration_ms,
                media_type=track.media_type,
                cue_count=cue_counts.get(track.id, 0),
                alignment_score=track.alignment_score,
                audio_url=(
                    f"/api/imported-audiobooks/{edition.id}/tracks/"
                    f"{canonical_audio_track_ids[track.audio_file_path]}/audio"
                ),
                cues_url=f"/api/imported-audiobooks/{edition.id}/tracks/{track.id}/cues",
                smil_url=(
                    f"/api/imported-audiobooks/{edition.id}/tracks/{track.id}/smil"
                    if track.matched_chapter_id is not None and matching_error is None
                    else None
                ),
            )
            for track in tracks
        ],
    )


async def list_imported_audiobook_responses(book_id: int, db: AsyncSession) -> list[ImportedAudiobookResponse]:
    """All editions of a book, newest first.

    The reader default is the newest ready edition with tracks whose chapter
    matches are safe for synchronized text.
    """
    await require_book(book_id, db)
    result = await db.execute(
        select(ImportedAudiobook)
        .where(ImportedAudiobook.book_id == book_id)
        .order_by(ImportedAudiobook.created_at.desc(), ImportedAudiobook.id.desc())
    )
    editions = list(result.scalars().all())
    transcription_ready = await transcription_configured(db)
    responses = [
        await imported_audiobook_response(edition, db, transcription_ready=transcription_ready) for edition in editions
    ]
    for response in responses:
        if response.status == "ready" and response.matching_error is None and response.tracks:
            response.is_reader_default = True
            break
    return responses


_NO_SENTENCES: crud.audiobook.ChapterSentenceCounts = {
    "sentence_count": 0,
    "processed_sentence_count": 0,
    "audio_generated_count": 0,
    "low_confidence_count": 0,
}


async def chapter_responses(book_id: int, db: AsyncSession) -> list[ChapterResponse]:
    await require_book(book_id, db)
    chapters = await crud.audiobook.get_chapters_for_book(db, book_id)
    counts = await crud.audiobook.get_sentence_counts_for_book(db, book_id)
    response = []
    for chapter in chapters:
        chapter_counts = counts.get(chapter.id, _NO_SENTENCES)
        response.append(
            ChapterResponse(
                id=chapter.id,
                book_id=chapter.book_id,
                chapter_number=chapter.chapter_number,
                title=chapter.title,
                content_file_name=chapter.content_file_name,
                smil_file_path=chapter.smil_file_path,
                audio_file_path=chapter.audio_file_path,
                needs_reassembly=chapter.needs_reassembly,
                summary=chapter.summary,
                summary_updated_at=chapter.summary_updated_at,
                preview_status=chapter.preview_status,
                preview_error=chapter.preview_error,
                sentence_count=chapter_counts["sentence_count"],
                processed_sentence_count=chapter_counts["processed_sentence_count"],
                audio_generated_count=chapter_counts["audio_generated_count"],
                low_confidence_count=chapter_counts["low_confidence_count"],
            )
        )
    return response


def imported_track_audio_path(track: ImportedAudiobookTrack) -> Path:
    full_path = resolve_library_file(track.audio_file_path)
    if full_path is None or not full_path.exists():
        raise AudiobookViewNotFoundError("Imported audiobook audio not found on disk")
    return full_path


@dataclass(frozen=True)
class _TimedSentence:
    """One highlight: the element to mark and the span of the audio file it covers."""

    chapter_id: int
    html_element_id: str
    clip_begin_ms: int
    clip_end_ms: int


async def _timed_sentences(track_ids: list[int], db: AsyncSession) -> dict[int, list[_TimedSentence]]:
    result = await db.execute(
        select(
            ImportedAudiobookCue.track_id,
            AudiobookSentence.chapter_id,
            AudiobookSentence.html_element_id,
            ImportedAudiobookCue.clip_begin_ms,
            ImportedAudiobookCue.clip_end_ms,
        )
        .join(AudiobookSentence, AudiobookSentence.id == ImportedAudiobookCue.sentence_id)
        .where(ImportedAudiobookCue.track_id.in_(track_ids))
        .order_by(ImportedAudiobookCue.track_id, ImportedAudiobookCue.sequence_order, ImportedAudiobookCue.id)
    )
    sentences: dict[int, list[_TimedSentence]] = {}
    for track_id, chapter_id, html_element_id, clip_begin_ms, clip_end_ms in result.all():
        sentences.setdefault(track_id, []).append(_TimedSentence(chapter_id, html_element_id, clip_begin_ms, clip_end_ms))
    return sentences


async def _chapter_file_names(chapter_ids: set[int], db: AsyncSession) -> dict[int, str | None]:
    result = await db.execute(
        select(AudiobookChapter.id, AudiobookChapter.content_file_name).where(AudiobookChapter.id.in_(chapter_ids))
    )
    return {chapter_id: file_name for chapter_id, file_name in result.all()}


def _track_smil(audio_url: str, sentences: list[_TimedSentence], chapter_file_names: dict[int, str | None]) -> str:
    """Build the overlay document. The SMIL route and its digest must share this."""
    root = ET.Element("smil", {"xmlns": "http://www.w3.org/ns/SMIL", "version": "3.0"})
    body = ET.SubElement(root, "body")
    seq = ET.SubElement(body, "seq")
    for sentence in sentences:
        file_name = chapter_file_names.get(sentence.chapter_id)
        if not file_name:
            raise AudiobookViewNotFoundError("Matched chapter has no EPUB content file")
        chapter_text_href = file_name.replace("\\", "/").rsplit("/", 1)[-1]
        par = ET.SubElement(seq, "par")
        ET.SubElement(par, "text", {"src": f"{chapter_text_href}#{sentence.html_element_id}"})
        ET.SubElement(
            par,
            "audio",
            {
                "src": audio_url,
                "clipBegin": f"{sentence.clip_begin_ms / 1000:.3f}s",
                "clipEnd": f"{sentence.clip_end_ms / 1000:.3f}s",
            },
        )
    ET.indent(root, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")


async def imported_track_smil(
    edition: ImportedAudiobook,
    track: ImportedAudiobookTrack,
    db: AsyncSession,
    *,
    audio_url_prefix: str = "/api/imported-audiobooks",
) -> str:
    """Build the SMIL media overlay for one imported track.

    ``audio_url_prefix`` selects the admin or reader-key audio route the
    overlay points at.
    """
    await require_synchronized_text(edition, db)
    if track.matched_chapter_id is None:
        raise AudiobookViewNotFoundError("Track is not matched to book text")
    if await db.get(AudiobookChapter, track.matched_chapter_id) is None:
        raise AudiobookViewNotFoundError("Matched chapter no longer exists")
    canonical_audio_track_id = await find_canonical_audio_track_id(track, db)
    sentences = (await _timed_sentences([track.id], db)).get(track.id, [])
    file_names = await _chapter_file_names({sentence.chapter_id for sentence in sentences}, db)
    return _track_smil(f"{audio_url_prefix}/{edition.id}/tracks/{canonical_audio_track_id}/audio", sentences, file_names)


async def imported_track_smil_digests(audio_urls: dict[int, str], db: AsyncSession) -> dict[int, str]:
    """SHA-256 of the overlay each track's SMIL route serves, keyed by track id.

    A rematch can move sentence boundaries without changing the track id, its
    URLs or the edition revision, so clients compare this to know when to
    refresh a saved overlay. ``audio_urls`` maps each track to the audio URL
    its overlay points at. Tracks whose overlay cannot be built are left out.
    """
    if not audio_urls:
        return {}
    sentences = await _timed_sentences(list(audio_urls), db)
    file_names = await _chapter_file_names(
        {sentence.chapter_id for track_sentences in sentences.values() for sentence in track_sentences}, db
    )

    def build() -> dict[int, str]:
        digests = {}
        for track_id, audio_url in audio_urls.items():
            try:
                smil = _track_smil(audio_url, sentences.get(track_id, []), file_names)
            except AudiobookViewNotFoundError:
                continue
            digests[track_id] = hashlib.sha256(smil.encode()).hexdigest()
        return digests

    # A long book has tens of thousands of sentences.
    return await asyncio.to_thread(build)
