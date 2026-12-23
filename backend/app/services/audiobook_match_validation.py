"""Fail closed when imported audio cannot safely follow the book's order."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..lifecycle import ImportedAudiobookStatus
from ..models import AudiobookChapter, AudiobookSentence, Book, ImportedAudiobook, ImportedAudiobookCue, ImportedAudiobookTrack
from .audiobook_chapter_titles import (
    CONTENTS_ENTRY_TITLE,
    chapter_identity,
    is_divider_title,
    is_preview_title,
    is_standalone_heading,
    numbered_title,
)

MIN_MATCH_COVERAGE = 0.90
MIN_AUDIO_COVERAGE = 0.95
MIN_TRANSCRIPT_MATCH = 0.50
MATCH_REVIEW_PREFIX = "Chapter matching needs review."
_REFRESH_BATCH = 25
_CREDITS = re.compile(r"^(opening|closing|end(?:ing)?)\s+credits?\b", re.IGNORECASE)
# "Bonuc Chapter" is a published track label. Keep this exception exact
# and only after the closing credits.
_POST_CREDITS_EXTRA = re.compile(r"(?:bonu[sc] chapter|bloopers)", re.IGNORECASE)
_ILLUSTRATION = re.compile(r"^(?:image description|illustration)\s*:", re.IGNORECASE)
_STORY_END = re.compile(r"^(?:epilogue|acknowledge?ments|(?:meet|about) the author)\b", re.IGNORECASE)


class MatchValidationError(ValueError):
    """Chapter matching needs review before synchronized text or alignment is safe."""


def is_match_review_error(message: str | None) -> bool:
    """Whether an error message is a match-safety block that only a person can clear."""
    return bool(message and message.startswith(MATCH_REVIEW_PREFIX))


def _group(chapter: AudiobookChapter) -> str:
    return chapter.logical_chapter_key or f"chapter-{chapter.id}"


def _position(chapter: AudiobookChapter) -> int:
    return chapter.spine_order if chapter.spine_order is not None else chapter.chapter_number


def _narration_tracks(tracks: Sequence[ImportedAudiobookTrack]) -> list[ImportedAudiobookTrack]:
    narration = []
    after_credits = False
    for track in sorted(tracks, key=lambda item: item.sequence_order):
        title = (track.title or "").strip()
        if credits := _CREDITS.match(title):
            after_credits = credits[1].casefold() != "opening"
            if track.matched_chapter_id is not None:
                # Credits can include an entire prologue. Once paired,
                # the recording must pass the usual transcript checks.
                narration.append(track)
            continue
        if after_credits and _POST_CREDITS_EXTRA.fullmatch(title) and track.matched_chapter_id is None:
            continue
        after_credits = False
        if track.duration_ms <= 30_000 and is_divider_title(title):
            continue
        narration.append(track)
    return narration


def _coverage_percent(covered: int, total: int) -> str:
    # Never round a failed 94.99% check up to "95% (95% required)".
    return f"{(covered * 1000 // total) / 10:g}%"


def narrated_chapters(chapters: Sequence[AudiobookChapter]) -> list[AudiobookChapter]:
    """Use the same story pages for automatic matching and coverage.

    A publisher's sample can restart the numbering of the main book. Only
    omit a clearly marked preview in the final third, after an ending, and
    never if doing so would hide a new numbered chapter.
    """
    pages = sorted((chapter for chapter in chapters if chapter.title != CONTENTS_ENTRY_TITLE), key=_position)
    numbers: set[int] = set()
    ended = False
    for index, chapter in enumerate(pages):
        title = (chapter.title or "").strip()
        if ended and numbers and index * 3 >= len(pages) * 2 and (is_preview_title(title) or title.casefold() == "teaser"):
            if all((number := numbered_title(page.title)) is None or number.number in numbers for page in pages[index:]):
                return pages[:index]
            break
        if _STORY_END.match(title):
            ended = True
        if number := numbered_title(title):
            numbers.add(number.number)
    return pages


def match_coverage_error(
    tracks: Sequence[ImportedAudiobookTrack],
    chapters: Sequence[AudiobookChapter],
    chapter_sizes: dict[int, int] | None = None,
    *,
    check_transcripts: bool = True,
    cue_ranges: dict[int, tuple[tuple[int, int], tuple[int, int]]] | None = None,
    cue_headings: dict[int, str] | None = None,
) -> str | None:
    """Compare logical chapters, narration tracks, duration, and reading order.

    Credits and short part announcements are audio extras: they need no match,
    but a match they do have covers its text and must keep book order. Physical
    EPUB files belonging to the same logical chapter count once. All numbered
    chapters must match, even when a missing chapter would fit within the
    coverage tolerance.

    Book coverage is weighed by text when ``chapter_sizes`` is known. Counting
    sections would let unnarrated title pages, contents and part dividers block
    an audiobook whose every chapter matches; counting is the fallback when
    sizes are unavailable.
    """
    all_ids = {chapter.id for chapter in chapters}
    chapters = narrated_chapters(chapters)
    by_id = {chapter.id: chapter for chapter in chapters}
    groups = {_group(chapter) for chapter in chapters}
    positions: dict[str, int] = {}
    for chapter in chapters:
        position = _position(chapter)
        key = _group(chapter)
        positions[key] = min(positions.get(key, position), position)
    narration = _narration_tracks(tracks)
    matched = [track for track in narration if track.matched_chapter_id in by_id]
    # Descriptions of artwork do not necessarily have corresponding prose.
    # They still count against the 95% duration guard and transcript checks.
    counted = [track for track in narration if not _ILLUSTRATION.match(track.title or "")]
    matched_count = sum(track.matched_chapter_id in by_id for track in counted)
    placed = [track for track in tracks if track.matched_chapter_id in by_id]
    covered = {_group(by_id[track.matched_chapter_id]) for track in placed if track.matched_chapter_id is not None}
    duration = sum(max(0, track.duration_ms) for track in narration)
    matched_duration = sum(max(0, track.duration_ms) for track in matched)
    total_text = sum((chapter_sizes or {}).get(chapter.id, 0) for chapter in chapters)
    reasons = []
    if not counted or not groups or not matched_count:
        reasons.append("No complete audio-to-text match is available.")
    else:
        if matched_count / len(counted) < MIN_MATCH_COVERAGE:
            reasons.append(f"Only {matched_count} of {len(counted)} narration tracks match (90% required).")
        if not total_text and len(covered) / len(groups) < MIN_MATCH_COVERAGE:
            reasons.append(f"Only {len(covered)} of {len(groups)} logical book chapters match (90% required).")
        if duration and matched_duration / duration < MIN_AUDIO_COVERAGE:
            reasons.append(f"Only {_coverage_percent(matched_duration, duration)} of narration time matches (95% required).")
    if chapter_sizes and total_text:
        matched_text = sum(chapter_sizes.get(chapter.id, 0) for chapter in chapters if _group(chapter) in covered)
        if matched_text / total_text < MIN_MATCH_COVERAGE:
            reasons.append(f"Only {_coverage_percent(matched_text, total_text)} of book text is covered (90% required).")
    # A leading number before a subtitle ("02 - The Door") may be a track or
    # file index, so only stated chapter numbers are held to these two checks.
    numbered = {
        _group(chapter) for chapter in chapters if (number := numbered_title(chapter.title)) is not None and not number.indexed
    }
    missing_numbered = len(numbered - covered)
    if missing_numbered:
        reasons.append(f"{missing_numbered} numbered book chapters have no audio match.")
    # A missing number between two printed chapters often means the EPUB
    # merged two chapters. Don't stretch one track's timing across both.
    identities = {chapter_identity(chapter.title) for chapter in chapters}
    for track in narration:
        if track.matched_chapter_id is not None:
            continue
        number = numbered_title(track.title)
        if (
            number
            and not number.indexed
            and chapter_identity(track.title) == ("chapter", number.number)
            and ("chapter", number.number) not in identities
            and ("chapter", number.number - 1) in identities
            and ("chapter", number.number + 1) in identities
        ):
            reasons.append(f"Chapter {number.number} has audio but no separate heading in the book.")
            break
    seen = set()
    embedded: set[int] = set()
    previous_position = -1
    previous_track: ImportedAudiobookTrack | None = None
    for track in sorted(placed, key=lambda item: item.sequence_order):
        assert track.matched_chapter_id is not None
        chapter = by_id[track.matched_chapter_id]
        key = _group(chapter)
        position = positions[key]
        previous_range = (cue_ranges or {}).get(previous_track.id) if previous_track is not None else None
        current_range = (cue_ranges or {}).get(track.id)
        is_contiguous_split = (
            position == previous_position
            and previous_range is not None
            and current_range is not None
            and previous_range[1] < current_range[0]
        )
        if (key in seen and not is_contiguous_split) or position < previous_position:
            reasons.append("Audio matches repeat a chapter or run out of book order.")
            break
        heading = (cue_headings or {}).get(track.id, "")
        if (
            is_contiguous_split
            and is_standalone_heading(heading)
            and chapter_identity(heading) == chapter_identity(track.title)
        ):
            embedded.add(track.id)
        seen.add(key)
        previous_position = position
        previous_track = track
    if any(
        (number := numbered_title(track.title)) is not None
        and not number.indexed
        and track.matched_chapter_id is not None
        and track.id not in embedded
        and chapter_identity(track.title) != chapter_identity(by_id[track.matched_chapter_id].title)
        for track in matched
    ):
        reasons.append("Numbered audio tracks point to different book chapters.")
    if any(track.matched_chapter_id is not None and track.matched_chapter_id not in all_ids for track in tracks):
        reasons.append("Some matches point to missing chapters or a different book.")
    if any(track.matched_chapter_id in all_ids and track.matched_chapter_id not in by_id for track in tracks):
        reasons.append("Some matches point to contents links or preview pages.")
    if check_transcripts:
        low = [
            track for track in matched if track.alignment_score is not None and track.alignment_score < MIN_TRANSCRIPT_MATCH
        ]
        if low:
            labels = ", ".join((track.title or f"Track {track.sequence_order}")[:90] for track in low[:3])
            extra = f" and {len(low) - 3} more" if len(low) > 3 else ""
            reasons.append(f"Whisper found less than 50% agreement between narration and text for {labels}{extra}.")
    if not reasons:
        return None
    return (
        f"{MATCH_REVIEW_PREFIX} " + " ".join(reasons) + " Alignment and synchronized playback are blocked. "
        "Review track matching or rematch the book text; the original audio is preserved."
    )


async def imported_matching_errors(
    editions: Sequence[ImportedAudiobook],
    db: AsyncSession,
    *,
    tracks_by_edition: Mapping[int, Sequence[ImportedAudiobookTrack]] | None = None,
    check_transcripts: bool = True,
) -> dict[int, str | None]:
    """Check many editions' chapter matches with a fixed number of queries."""
    results: dict[int, str | None] = {edition.id: None for edition in editions}
    if not editions:
        return results
    books = {
        book.id: book
        for book in (await db.scalars(select(Book).where(Book.id.in_({edition.book_id for edition in editions})))).all()
    }
    # Audio-only books have no text to synchronize.
    checked = [edition for edition in editions if (book := books.get(edition.book_id)) is None or book.current_path]
    if not checked:
        return results
    book_ids = {edition.book_id for edition in checked}
    if tracks_by_edition is None:
        loaded: dict[int, list[ImportedAudiobookTrack]] = {edition.id: [] for edition in checked}
        for track in (
            await db.scalars(
                select(ImportedAudiobookTrack).where(
                    ImportedAudiobookTrack.imported_audiobook_id.in_([edition.id for edition in checked])
                )
            )
        ).all():
            loaded[track.imported_audiobook_id].append(track)
        tracks_by_edition = loaded
    chapters_by_book: dict[int, list[AudiobookChapter]] = {book_id: [] for book_id in book_ids}
    for chapter in (await db.scalars(select(AudiobookChapter).where(AudiobookChapter.book_id.in_(book_ids)))).all():
        chapters_by_book[chapter.book_id].append(chapter)
    sizes_by_book: dict[int, dict[int, int]] = {book_id: {} for book_id in book_ids}
    for book_id, chapter_id, size in (
        await db.execute(
            select(
                AudiobookChapter.book_id,
                AudiobookSentence.chapter_id,
                func.sum(func.length(AudiobookSentence.original_text)),
            )
            .join(AudiobookChapter)
            .where(AudiobookChapter.book_id.in_(book_ids))
            .group_by(AudiobookChapter.book_id, AudiobookSentence.chapter_id)
        )
    ).all():
        sizes_by_book[book_id][chapter_id] = int(size or 0)
    # Existing editions can legitimately split one text chapter over multiple
    # audio tracks. Permit that only with non-overlapping, ordered sentence cues.
    chapter_by_id = {chapter.id: chapter for chapters in chapters_by_book.values() for chapter in chapters}
    duplicate_ids: list[int] = []
    for edition in checked:
        group_tracks: dict[str, list[int]] = {}
        for track in tracks_by_edition.get(edition.id, ()):
            matched = chapter_by_id.get(track.matched_chapter_id) if track.matched_chapter_id is not None else None
            if matched is not None and matched.book_id == edition.book_id:
                group_tracks.setdefault(_group(matched), []).append(track.id)
        duplicate_ids.extend(track_id for ids in group_tracks.values() if len(ids) > 1 for track_id in ids)
    cue_ranges: dict[int, tuple[tuple[int, int], tuple[int, int]]] = {}
    cue_headings: dict[int, str] = {}
    if duplicate_ids:
        rows = await db.execute(
            select(
                ImportedAudiobookCue.track_id,
                AudiobookSentence.chapter_id,
                AudiobookSentence.sequence_order,
                case((ImportedAudiobookCue.sequence_order == 0, AudiobookSentence.original_text)),
            )
            .join(AudiobookSentence, ImportedAudiobookCue.sentence_id == AudiobookSentence.id)
            .where(ImportedAudiobookCue.track_id.in_(duplicate_ids))
        )
        for track_id, chapter_id, sequence, heading in rows:
            cue_chapter = chapter_by_id.get(chapter_id)
            if cue_chapter is None:
                continue
            if heading:
                cue_headings[track_id] = heading
            point = (
                cue_chapter.spine_order if cue_chapter.spine_order is not None else cue_chapter.chapter_number,
                sequence,
            )
            start, end = cue_ranges.get(track_id, (point, point))
            cue_ranges[track_id] = min(start, point), max(end, point)
    for edition in checked:
        # A retry may improve poor transcripts. Structural coverage still has to pass.
        results[edition.id] = match_coverage_error(
            tracks_by_edition.get(edition.id, ()),
            chapters_by_book[edition.book_id],
            sizes_by_book[edition.book_id],
            check_transcripts=check_transcripts,
            cue_ranges=cue_ranges,
            cue_headings=cue_headings,
        )
    return results


async def imported_matching_error(
    edition: ImportedAudiobook,
    db: AsyncSession,
    *,
    tracks: Sequence[ImportedAudiobookTrack] | None = None,
    check_transcripts: bool = True,
) -> str | None:
    errors = await imported_matching_errors(
        [edition],
        db,
        tracks_by_edition=None if tracks is None else {edition.id: tracks},
        check_transcripts=check_transcripts,
    )
    return errors[edition.id]


async def require_safe_matches(edition: ImportedAudiobook, db: AsyncSession, *, check_transcripts: bool = True) -> None:
    error = await imported_matching_error(edition, db, check_transcripts=check_transcripts)
    if error:
        raise MatchValidationError(error)


MATCH_REVIEW_PROGRESS = "Ready to play; chapter matching needs review"
MATCH_REPAIRED_PROGRESS = "Chapter matching repaired"


async def record_match_review(edition: ImportedAudiobook, db: AsyncSession) -> str | None:
    """Check an edition's chapter matches and store why they need review, if they do.

    The audio stays playable either way; the stored reason blocks only
    synchronized text and alignment. The caller commits.
    """
    reason = await imported_matching_error(edition, db)
    edition.match_review_reason = reason
    return reason


async def require_synchronized_text(edition: ImportedAudiobook, db: AsyncSession) -> None:
    """Refuse cues and SMIL while chapter matches need review.

    The stored reason keeps every view in agreement; the live check still
    guards against chapter changes that no writer has recorded yet.
    """
    if edition.match_review_reason:
        raise MatchValidationError(edition.match_review_reason)
    await require_safe_matches(edition, db)


async def refresh_match_reviews(db: AsyncSession, *, book_id: int | None = None) -> tuple[int, int]:
    """Recheck ready editions' chapter matches and store the result.

    Covers editions whose book text changed without a rematch and editions
    from before the reason was stored. Returns how many were checked and how
    many need review.
    """
    query = select(ImportedAudiobook.id).where(ImportedAudiobook.status == ImportedAudiobookStatus.READY.value)
    if book_id is not None:
        query = query.where(ImportedAudiobook.book_id == book_id)
    edition_ids = list((await db.scalars(query.order_by(ImportedAudiobook.id))).all())
    flagged = 0
    for start in range(0, len(edition_ids), _REFRESH_BATCH):
        batch = edition_ids[start:][:_REFRESH_BATCH]
        editions = list(
            (
                await db.scalars(
                    select(ImportedAudiobook)
                    .where(
                        ImportedAudiobook.id.in_(batch),
                        # Skip editions a job picked up since the ids were read.
                        ImportedAudiobook.status == ImportedAudiobookStatus.READY.value,
                    )
                    .order_by(ImportedAudiobook.id)
                    # A manual rematch or rebuild that commits while this batch
                    # is being checked would otherwise be overwritten with a
                    # reason computed from the matches it replaced.
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        reasons = await imported_matching_errors(editions, db)
        for edition in editions:
            reason = reasons[edition.id]
            if reason != edition.match_review_reason:
                edition.progress_detail = MATCH_REVIEW_PROGRESS if reason else MATCH_REPAIRED_PROGRESS
            edition.match_review_reason = reason
            flagged += int(reason is not None)
        await db.commit()
    return len(edition_ids), flagged
