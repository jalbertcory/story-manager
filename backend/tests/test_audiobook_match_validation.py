"""Keep incomplete or misordered narration out of synchronized playback."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from backend.app.models import (
    AudiobookChapter,
    AudiobookSentence,
    AudiobookSettings,
    Book,
    ImportedAudiobook,
    ImportedAudiobookTrack,
    ProcessingJob,
)
from backend.app.routers import audiobook_imports, reader
from backend.app.services import audiobook_alignment, audiobook_import, audiobook_views
from backend.app.services.audiobook_match_validation import (
    MATCH_REPAIRED_PROGRESS,
    MATCH_REVIEW_PREFIX,
    MATCH_REVIEW_PROGRESS,
    MatchValidationError,
    imported_matching_error,
    match_coverage_error,
    narrated_chapters,
    record_match_review,
    refresh_match_reviews,
    require_synchronized_text,
)


def _chapters(count=20, *, numbered=True):
    return [
        AudiobookChapter(
            id=i,
            book_id=1,
            chapter_number=i,
            spine_order=i - 1,
            logical_chapter_key=f"chapter-{i}",
            title=f"[ {i} ]" if numbered else f"Scene {i}",
        )
        for i in range(1, count + 1)
    ]


def _tracks(count=20, *, numbered=True):
    return [
        ImportedAudiobookTrack(
            id=i,
            imported_audiobook_id=1,
            sequence_order=i - 1,
            title=f"Chapter {i}" if numbered else f"Scene {i}",
            matched_chapter_id=i,
            duration_ms=1000,
            source_start_ms=0,
            source_end_ms=1000,
            audio_file_path=f"library/track-{i}.m4a",
            media_type="audio/mp4",
        )
        for i in range(1, count + 1)
    ]


def test_rejects_the_sixteen_of_108_reproduction():
    chapters = _chapters(108)
    tracks = _tracks(108)
    for track in tracks[16:]:
        track.matched_chapter_id = None
    error = match_coverage_error(tracks, chapters)
    assert "16 of 108 narration tracks" in error
    assert "16 of 108 logical book chapters" in error
    assert "92 numbered book chapters" in error


def test_all_numbered_chapters_are_required_even_above_count_tolerance():
    tracks = _tracks(100)
    tracks[50].matched_chapter_id = None
    assert "1 numbered book chapters" in match_coverage_error(tracks, _chapters(100))


@pytest.mark.parametrize("marker", ["A Preview of Another Book", "Sample Chapters of Another Book", "Teaser"])
def test_ignore_publisher_samples_only_after_the_ending_and_without_new_numbered_chapters(marker):
    chapters = _chapters(13)
    tracks = _tracks(10)
    ending, preview, sample = chapters[-3:]
    ending.title, preview.title, sample.title = "Epilogue", marker, "Chapter One"
    sizes = {chapter.id: 1000 for chapter in chapters}
    sizes[sample.id] = 50000
    # Database reads are not necessarily in spine order.
    assert narrated_chapters(chapters[::-1]) == chapters[:-2]
    assert match_coverage_error(tracks, chapters, sizes) is None
    sample.title = "Chapter Eleven"
    assert "numbered book chapters" in match_coverage_error(tracks, chapters, sizes)
    sample.title = "Chapter One"
    ending.title = "Part Two"
    assert "numbered book chapters" in match_coverage_error(tracks, chapters, sizes)
    ending.title = "Epilogue"
    preview.title = "Chapter 1: A Preview of Things to Come"
    assert "numbered book chapters" in match_coverage_error(tracks, chapters, sizes)


def test_cannot_synchronize_a_track_to_an_excluded_contents_link():
    chapters = _chapters(3)
    chapters[-1].title = "Contents entry"
    assert match_coverage_error(_tracks(2), chapters) is None
    assert "contents links" in match_coverage_error(_tracks(3), chapters)


@pytest.mark.parametrize("mutation", ["reverse", "duplicate", "wrong_book"])
def test_equal_counts_do_not_hide_bad_matches(mutation):
    tracks = _tracks()
    if mutation == "reverse":
        tracks[4].matched_chapter_id, tracks[5].matched_chapter_id = 6, 5
    elif mutation == "duplicate":
        tracks[5].matched_chapter_id = 5
    else:
        tracks[5].matched_chapter_id = 999
    assert match_coverage_error(tracks, _chapters()) is not None


def test_numbered_audio_cannot_match_front_matter_with_equal_counts():
    chapters = _chapters()
    chapters[5].title = "Copyright"
    assert "different book chapters" in match_coverage_error(_tracks(), chapters)


def test_manual_match_of_an_indexed_track_is_not_flagged_as_a_different_chapter():
    # "06 - Title 5" is file 6 but chapter 5; a person who pairs it with
    # chapter 5 by hand must be able to clear the review.
    chapters = _chapters()
    tracks = _tracks()
    for track in tracks:
        track.title = f"{track.id + 1:02d} - Title {track.id}"
    assert match_coverage_error(tracks, chapters) is None


def test_untitled_tracks_offset_by_a_prologue_fail_closed():
    # Files "01 - Prologue", "2" ... "21": each bare number is one ahead of its
    # chapter, so automatic matching leaves chapter 1 without audio.
    prologue = AudiobookChapter(
        id=21, book_id=1, chapter_number=0, spine_order=-1, logical_chapter_key="prologue", title="Prologue"
    )
    chapters = [prologue, *_chapters()]
    tracks = _tracks(21)
    for track in tracks:
        track.title = "01 - Prologue" if track.id == 1 else str(track.id)
        spec = audiobook_import.TrackSpec(track.id, track.title, Path("a.mp3"), 0, 1000, "audio/mpeg")
        matched = audiobook_import._chapter_match(spec, chapters)
        track.matched_chapter_id = matched.id if matched else None

    assert tracks[0].matched_chapter_id == prologue.id
    assert "numbered book chapters have no audio match" in match_coverage_error(tracks, chapters)


def test_long_missing_track_fails_despite_sufficient_track_counts():
    tracks = _tracks(20, numbered=False)
    tracks[10].matched_chapter_id = None
    tracks[10].duration_ms = 100_000
    error = match_coverage_error(tracks, _chapters(20, numbered=False))
    assert "narration time" in error
    assert "narration tracks match" not in error


def test_long_missing_book_section_fails_despite_sufficient_chapter_counts():
    tracks = _tracks(20, numbered=False)
    tracks[10].matched_chapter_id = None
    sizes = {i: 10 for i in range(1, 21)}
    sizes[11] = 10_000
    assert "book text is covered" in match_coverage_error(tracks, _chapters(20, numbered=False), sizes)


def test_logical_chapters_and_audio_extras_do_not_inflate_counts():
    chapters = _chapters(2)
    chapters.append(
        AudiobookChapter(
            id=3, book_id=1, chapter_number=3, spine_order=1, logical_chapter_key="chapter-1", title="Continuation"
        )
    )
    tracks = _tracks(2)
    for i, title in enumerate(["Opening Credits", "Closing Credits", "Part II: The next part"], start=3):
        tracks.append(ImportedAudiobookTrack(id=i, sequence_order=i, title=title, duration_ms=4000))
    assert match_coverage_error(tracks, chapters) is None


def test_long_part_track_is_not_treated_as_an_announcement():
    tracks = _tracks(2)
    tracks.append(ImportedAudiobookTrack(id=3, sequence_order=3, title="Part II", duration_ms=100_000))
    assert match_coverage_error(tracks, _chapters(2)) is not None


@pytest.mark.parametrize("title", ["Part Two: The Sea", "Section 4 - Return", "Book One", "Day Three", "Interludes"])
def test_brief_dividers_do_not_require_narrated_chapters(title):
    tracks = _tracks(2)
    tracks.append(ImportedAudiobookTrack(id=3, sequence_order=3, title=title, duration_ms=3000))
    assert match_coverage_error(tracks, _chapters(2)) is None
    tracks[-1].duration_ms = 31_000
    assert "narration time" in match_coverage_error(tracks, _chapters(2))


@pytest.mark.parametrize("title", ["Interlude 1: The Woods", "Part Three: Chapter 3", "Section of the City"])
def test_brief_narration_still_needs_a_match(title):
    tracks = _tracks(2)
    tracks.append(ImportedAudiobookTrack(id=3, sequence_order=3, title=title, duration_ms=3000))
    assert "narration time" in match_coverage_error(tracks, _chapters(2))


def test_illustration_descriptions_still_count_towards_duration():
    tracks = _tracks(2)
    for title in ("Illustration: Map", "Image Description: Map"):
        tracks.append(ImportedAudiobookTrack(id=len(tracks) + 1, sequence_order=len(tracks), title=title, duration_ms=40))
    assert match_coverage_error(tracks, _chapters(2)) is None
    tracks[2].duration_ms = 1000
    assert "narration time" in match_coverage_error(tracks, _chapters(2))


@pytest.mark.parametrize("bonus", ["Bonus Chapter", "Bonuc Chapter"])
def test_only_explicit_extras_immediately_after_end_credits_are_exempt(bonus):
    tracks = _tracks(2)
    for title in ["Ending Credits", bonus, "Bloopers"]:
        tracks.append(ImportedAudiobookTrack(id=len(tracks) + 1, sequence_order=len(tracks), title=title, duration_ms=90_000))
    assert match_coverage_error(tracks[::-1], _chapters(2)) is None
    assert "numbered book chapters" in match_coverage_error(tracks, _chapters(3))
    tracks[2].title = "Opening Credits"
    assert "narration time" in match_coverage_error(tracks, _chapters(2))
    tracks[2].title = "End Credits"
    tracks[3].title = "Bonus Chapter 3"
    assert "narration time" in match_coverage_error(tracks, _chapters(2))


def test_coverage_failure_does_not_round_up_to_the_required_percentage():
    tracks = _tracks(2, numbered=False)
    tracks[0].duration_ms = 9499
    tracks[1].duration_ms = 501
    tracks[1].matched_chapter_id = None
    error = match_coverage_error(tracks, _chapters(2, numbered=False), {1: 8999, 2: 1001})
    assert "94.9% of narration time" in error
    assert "89.9% of book text" in error


def test_ten_percent_unnumbered_front_matter_is_allowed():
    assert match_coverage_error(_tracks(18, numbered=False), _chapters(20, numbered=False)) is None


def test_poor_transcript_blocks_playback_but_allows_a_structurally_valid_retry():
    tracks = _tracks()
    tracks[5].alignment_score = 0.49
    error = match_coverage_error(tracks, _chapters())
    assert "less than 50%" in error and "Chapter 6" in error
    for track in tracks[:4]:
        track.alignment_score = 0.30
    assert "Chapter 1, Chapter 2, Chapter 3 and 2 more" in match_coverage_error(tracks[::-1], _chapters())
    assert match_coverage_error(tracks, _chapters(), check_transcripts=False) is None


def test_repeated_logical_chapter_requires_disjoint_ordered_cues():
    tracks = _tracks(2, numbered=False)
    tracks[1].matched_chapter_id = 1
    ranges = {1: ((0, 0), (0, 4)), 2: ((0, 5), (0, 8))}
    assert match_coverage_error(tracks, _chapters(1, numbered=False), cue_ranges=ranges) is None
    ranges[2] = ((0, 4), (0, 8))
    assert "repeat a chapter" in match_coverage_error(tracks, _chapters(1, numbered=False), cue_ranges=ranges)


def test_internal_missing_heading_stays_flagged_even_when_audio_duration_would_pass():
    tracks, chapters = _tracks(30), _chapters(30)
    tracks[10].matched_chapter_id = None
    del chapters[10]
    assert "Chapter 11 has audio but no separate heading" in match_coverage_error(tracks, chapters)


def test_disjoint_cues_alone_cannot_contradict_the_track_number():
    tracks = _tracks(2)
    tracks[1].matched_chapter_id = 1
    ranges = {1: ((0, 0), (0, 4)), 2: ((0, 5), (0, 8))}
    for heading in ["Chapter 3", "Chapter 2 was a long time ago."]:
        error = match_coverage_error(tracks, _chapters(1), cue_ranges=ranges, cue_headings={2: heading})
        assert "point to different book chapters" in error
    assert match_coverage_error(tracks, _chapters(1), cue_ranges=ranges, cue_headings={2: "Chapter Two"}) is None


@pytest.mark.parametrize("tracks,chapters", [([], []), ([], _chapters()), (_tracks(), [])])
def test_empty_or_missing_text_fails_closed(tracks, chapters):
    assert match_coverage_error(tracks, chapters) is not None


def _unnarrated_sections():
    """Title pages, contents and part dividers ahead of the narrated chapters."""
    titles = ["THIS INEVITABLE RUIN", "BOOK VII", "AUTHOR", "PUBLISHER", "Section 6", "Section 7", "CONTENTS"]
    titles += [f"[ PART {i} ] TITLE" for i in range(1, 6)]
    return [
        AudiobookChapter(
            id=1000 + i,
            book_id=1,
            chapter_number=1000 + i,
            spine_order=-len(titles) + i,
            logical_chapter_key=f"front-{i}",
            title=title,
        )
        for i, title in enumerate(titles)
    ]


def test_unnarrated_front_matter_does_not_block_a_fully_matched_book():
    # Book 1194: every narrated chapter matched, yet 12 unnarrated pages made
    # it "100 of 112 logical book chapters".
    front = _unnarrated_sections()
    chapters = [*front, *_chapters(100)]
    tracks = _tracks(100)
    for track in tracks:
        track.duration_ms = 600_000
    tracks += [
        ImportedAudiobookTrack(id=201, sequence_order=-3, title="Opening Credits", duration_ms=26_000),
        ImportedAudiobookTrack(id=202, sequence_order=-2, title="Dedication", duration_ms=34_000),
        ImportedAudiobookTrack(id=203, sequence_order=-1, title="Part I: The Ceasefire", duration_ms=4_000),
    ]
    sizes = {chapter.id: 20 for chapter in front} | {i: 20_000 for i in range(1, 101)}

    assert match_coverage_error(tracks, chapters, sizes) is None
    # Without text sizes, section counts remain the fallback safeguard.
    assert "100 of 112 logical book chapters" in match_coverage_error(tracks, chapters)


def _parted_book():
    chapters = [
        AudiobookChapter(id=101, book_id=1, chapter_number=101, spine_order=0, logical_chapter_key="p1", title="PART 1"),
        *_chapters(9),
        AudiobookChapter(id=102, book_id=1, chapter_number=102, spine_order=5, logical_chapter_key="p2", title="PART 2"),
    ]
    for chapter in chapters[1:10]:
        chapter.spine_order = chapter.chapter_number + (0 if chapter.chapter_number <= 5 else 1)
    tracks = _tracks(9)
    tracks.insert(0, ImportedAudiobookTrack(id=101, sequence_order=-1, title="Part I: Arrival", duration_ms=4_000))
    tracks.insert(6, ImportedAudiobookTrack(id=102, sequence_order=4, title="Part II: Departure", duration_ms=4_000))
    for track in tracks[7:]:
        track.sequence_order += 1
    return tracks, chapters


def test_matched_part_announcement_covers_its_divider_page():
    tracks, chapters = _parted_book()
    assert "9 of 11 logical book chapters" in match_coverage_error(tracks, chapters)
    tracks[0].matched_chapter_id, tracks[6].matched_chapter_id = 101, 102
    assert match_coverage_error(tracks, chapters) is None


def test_matched_part_announcement_must_keep_book_order():
    tracks, chapters = _parted_book()
    tracks[0].matched_chapter_id, tracks[6].matched_chapter_id = 102, 101
    assert "run out of book order" in match_coverage_error(tracks, chapters)


async def _seed(db):
    book = Book(id=1, title="Matching safeguard", current_path="library/test.epub")
    # Built with the current pipeline, so its review is not deferred to a rebuild.
    edition = ImportedAudiobook(
        id=1,
        book_id=1,
        name="Incomplete",
        status="ready",
        alignment_method="estimated",
        pipeline_version=audiobook_import.CURRENT_HUMAN_AUDIOBOOK_PIPELINE_VERSION,
        source_manifest_sha256="a" * 64,
        derived_format_version=audiobook_import.CURRENT_DERIVED_FORMAT_VERSION,
    )
    chapters = _chapters()
    tracks = _tracks()
    tracks[5].matched_chapter_id = None
    db.add_all([book, edition, *chapters, *tracks])
    await db.commit()
    return book, edition, chapters, tracks


_SYNCHRONIZED_TEXT = [
    audiobook_imports.get_imported_track_cues,
    audiobook_imports.get_imported_track_smil,
    reader.get_reader_human_audiobook_smil,
]
_AUDIO = [audiobook_imports.get_imported_track_audio, reader.get_reader_human_audiobook_audio]


@pytest.mark.asyncio
async def test_editions_needing_review_play_audio_without_synchronized_text(db, monkeypatch, tmp_path):
    _book, edition, _chapters_list, tracks = await _seed(db)
    assert await record_match_review(edition, db)
    await db.commit()
    audio_file = tmp_path / "track.m4a"
    audio_file.write_bytes(b"audio")
    monkeypatch.setattr(audiobook_views, "imported_track_audio_path", lambda _track: audio_file)

    responses = await audiobook_views.list_imported_audiobook_responses(1, db)
    assert responses[0].matching_error == edition.match_review_reason
    assert responses[0].state == "needs_review"
    assert not responses[0].is_reader_default
    assert all(track.smil_url is None for track in responses[0].tracks)
    [listed] = await reader.get_reader_human_audiobooks(1, db)
    assert listed.id == edition.id
    assert all(track.smil_url is None for track in listed.tracks)
    for endpoint in _AUDIO:
        assert Path((await endpoint(edition.id, tracks[0].id, db)).path) == audio_file
    for endpoint in _SYNCHRONIZED_TEXT:
        with pytest.raises(HTTPException) as exc:
            await endpoint(edition.id, tracks[0].id, db)
        assert exc.value.status_code == 409
        assert "Chapter matching needs review" in exc.value.detail
    with pytest.raises(HTTPException) as exc:
        await audiobook_imports.align_imported_audiobook(edition.id, db)
    assert exc.value.status_code == 409
    assert list((await db.scalars(select(ProcessingJob))).all()) == []


@pytest.mark.asyncio
async def test_synchronized_text_checks_matches_before_a_reason_is_recorded(db):
    # Covers editions that have not been revalidated yet.
    _book, edition, _chapters_list, tracks = await _seed(db)
    assert edition.match_review_reason is None
    for endpoint in _SYNCHRONIZED_TEXT:
        with pytest.raises(HTTPException) as exc:
            await endpoint(edition.id, tracks[0].id, db)
        assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_a_recorded_reason_blocks_synchronized_text_until_cleared(db):
    _book, edition, chapters, tracks = await _seed(db)
    tracks[5].matched_chapter_id = chapters[5].id
    edition.match_review_reason = f"{MATCH_REVIEW_PREFIX} Whisper heard a different chapter."
    await db.commit()
    assert await imported_matching_error(edition, db) is None
    with pytest.raises(MatchValidationError, match="Whisper heard a different chapter"):
        await require_synchronized_text(edition, db)
    edition.match_review_reason = None
    await require_synchronized_text(edition, db)


@pytest.mark.asyncio
async def test_refresh_records_review_for_ready_editions_only(db):
    _book, edition, chapters, _tracks_list = await _seed(db)
    repaired = ImportedAudiobook(
        id=2,
        book_id=1,
        name="Repaired",
        status="ready",
        match_review_reason=f"{MATCH_REVIEW_PREFIX} Old reason.",
        progress_detail=MATCH_REVIEW_PROGRESS,
    )
    importing = ImportedAudiobook(id=3, book_id=1, name="Importing", status="importing")
    other_book = Book(id=2, title="Other", current_path="library/other.epub")
    elsewhere = ImportedAudiobook(id=4, book_id=2, name="Elsewhere", status="ready", progress_detail="Ready")
    db.add_all([repaired, importing, other_book, elsewhere])
    for track in _tracks():
        db.add(
            ImportedAudiobookTrack(
                imported_audiobook_id=2,
                sequence_order=track.sequence_order,
                title=track.title,
                matched_chapter_id=track.matched_chapter_id,
                duration_ms=1000,
                source_start_ms=0,
                source_end_ms=1000,
                audio_file_path=f"library/repaired-{track.id}.m4a",
                media_type="audio/mp4",
            )
        )
    await db.commit()

    assert await refresh_match_reviews(db, book_id=1) == (2, 1)
    assert "numbered book chapters" in edition.match_review_reason
    assert edition.progress_detail == MATCH_REVIEW_PROGRESS
    assert repaired.match_review_reason is None
    assert repaired.progress_detail == MATCH_REPAIRED_PROGRESS
    assert importing.match_review_reason is None
    assert elsewhere.match_review_reason is None
    assert elsewhere.progress_detail == "Ready"
    # Without a book, every ready edition is checked; one with no tracks fails closed.
    repaired.progress_detail = "Ready: 20 of 20 tracks matched"
    await db.commit()
    assert await refresh_match_reviews(db) == (3, 2)
    assert elsewhere.match_review_reason
    assert elsewhere.progress_detail == MATCH_REVIEW_PROGRESS
    # An unchanged result leaves the progress text alone.
    assert repaired.progress_detail == "Ready: 20 of 20 tracks matched"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["queued", "importing", "stale"])
async def test_running_import_is_not_reported_as_needing_review(db, status):
    # A job rewrites the tracks and records a fresh reason when it finishes,
    # so the reason left from before it started does not describe them.
    db.add_all(
        [
            Book(id=1, title="Import in progress", current_path="library/test.epub"),
            ImportedAudiobook(
                id=1,
                book_id=1,
                name="Importing",
                status=status,
                match_review_reason=f"{MATCH_REVIEW_PREFIX} Old reason.",
            ),
            *_chapters(),
            *_tracks()[:3],
        ]
    )
    await db.commit()
    edition = await db.get(ImportedAudiobook, 1)
    assert edition is not None

    response = await audiobook_views.imported_audiobook_response(edition, db)
    assert response.matching_error is None
    assert response.state == "working"

    edition.status = "ready"
    await db.commit()
    assert (await audiobook_views.imported_audiobook_response(edition, db)).matching_error


@pytest.mark.asyncio
async def test_background_alignment_stops_before_transcribing_bad_matches(db, monkeypatch):
    _book, edition, _chapters_list, _tracks_list = await _seed(db)
    db.add(AudiobookSettings(transcription_provider="whisperx", transcription_base_url="http://whisper:8002"))
    await db.commit()
    extract = AsyncMock()
    monkeypatch.setattr(audiobook_alignment, "_extract_track_clip", extract)
    assert await audiobook_alignment.process_alignment(edition.id, db) == "needs_review"
    assert edition.status == "ready"
    assert "numbered book chapters" in edition.match_review_reason
    # A review is not a Whisper failure, so repairing the matches leaves nothing to retry.
    assert edition.alignment_error is None
    extract.assert_not_called()


@pytest.mark.asyncio
async def test_manual_repairs_clear_the_review(db):
    _book, edition, chapters, tracks = await _seed(db)
    for chapter in chapters:
        db.add(
            AudiobookSentence(
                chapter_id=chapter.id, html_element_id=f"s-{chapter.id}", sequence_order=0, original_text="A sentence."
            )
        )
    await db.commit()
    assert await record_match_review(edition, db)
    await db.commit()
    await audiobook_import.rematch_track(tracks[5], chapters[5].id, db)
    assert edition.status == "ready"
    assert edition.match_review_reason is None
    assert edition.progress_detail == "Chapter matching repaired"
    assert await imported_matching_error(edition, db) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["rematch_imported_audiobook", "rebuild_imported_audiobook"])
async def test_rebuild_and_rematch_record_incomplete_matches_for_review(db, monkeypatch, operation):
    _book, edition, chapters, tracks = await _seed(db)
    tracks[5].title = "Unrecognized track"
    edition.source_manifest_sha256 = "a" * 64
    edition.derived_format_version = audiobook_import.CURRENT_DERIVED_FORMAT_VERSION
    edition.pipeline_version = audiobook_import.CURRENT_HUMAN_AUDIOBOOK_PIPELINE_VERSION
    await db.commit()
    monkeypatch.setattr(audiobook_import, "ensure_span_anchored_text", AsyncMock(return_value=chapters))
    await getattr(audiobook_import, operation)(edition.id, db)
    assert edition.status == "ready"
    assert edition.error is None
    assert edition.match_review_reason.startswith(MATCH_REVIEW_PREFIX)
    assert edition.progress_detail == "Ready to play; chapter matching needs review"


@pytest.mark.asyncio
async def test_rebuild_repairs_contradictory_legacy_links_and_keeps_manual_choices(db, monkeypatch):
    _book, edition, chapters, tracks = await _seed(db)
    edition.source_manifest_sha256 = "a" * 64
    edition.derived_format_version = audiobook_import.CURRENT_DERIVED_FORMAT_VERSION
    edition.pipeline_version = audiobook_import.CURRENT_HUMAN_AUDIOBOOK_PIPELINE_VERSION
    tracks[5].matched_chapter_id = chapters[0].id
    tracks[5].match_method = None
    chapters[0].title = "Section 6"
    tracks[0].title = "Prologue"
    tracks[0].match_method = "manual"
    tracks[6].match_method = "manual"
    tracks[6].matched_chapter_id = None
    assert await record_match_review(edition, db)
    await db.commit()
    ingest = AsyncMock(return_value=chapters)
    monkeypatch.setattr(audiobook_import, "ensure_span_anchored_text", ingest)

    await audiobook_import.rebuild_imported_audiobook(edition.id, db)
    assert ingest.await_args.kwargs["force_ingest"] is True
    assert (tracks[5].matched_chapter_id, tracks[5].match_method) == (chapters[5].id, "automatic")
    assert (tracks[0].matched_chapter_id, tracks[0].match_method) == (chapters[0].id, "manual")
    assert (tracks[6].matched_chapter_id, tracks[6].match_method) == (None, "manual")
    assert "1 numbered book chapters" in edition.match_review_reason


@pytest.mark.asyncio
@pytest.mark.parametrize("same_text", [True, False])
async def test_rematch_keeps_manual_corrections(db, monkeypatch, same_text):
    book, edition, chapters, tracks = await _seed(db)
    book.content_version = 2
    edition.pipeline_version = audiobook_import.CURRENT_HUMAN_AUDIOBOOK_PIPELINE_VERSION
    edition.matched_content_version = 2 if same_text else 1
    tracks[5].title = "Unrecognized track"
    tracks[5].matched_chapter_id = chapters[5].id
    tracks[5].match_method = "manual"
    tracks[6].matched_chapter_id = None
    tracks[6].match_method = "automatic"
    await db.commit()
    ingest = AsyncMock(return_value=chapters)
    monkeypatch.setattr(audiobook_import, "ensure_span_anchored_text", ingest)

    assert await audiobook_import.rematch_imported_audiobook(edition.id, db) == 20
    ingest.assert_awaited_once_with(book, db, force_ingest=same_text)
    assert (tracks[5].matched_chapter_id, tracks[5].match_method) == (chapters[5].id, "manual")
    assert (tracks[6].matched_chapter_id, tracks[6].match_method) == (chapters[6].id, "automatic")
    assert edition.status == "ready"
    assert edition.match_review_reason is None


@pytest.mark.asyncio
async def test_retry_reimports_a_failed_import(db):
    _book, edition, _chapters_list, _tracks_list = await _seed(db)
    edition.status = "error"
    edition.error = "Could not read the uploaded audio."
    await db.commit()

    await audiobook_imports.retry_imported_audiobook(edition.id, db)

    assert (edition.status, edition.error) == ("queued", None)
    assert [job.job_type for job in (await db.scalars(select(ProcessingJob))).all()] == ["import_audiobook"]


@pytest.mark.asyncio
async def test_matches_cannot_be_changed_while_alignment_is_running(db):
    _book, edition, chapters, tracks = await _seed(db)
    edition.status = "aligning"
    await db.commit()
    from backend.app.audiobook_schemas import ImportedTrackMatchUpdate

    with pytest.raises(HTTPException) as exc:
        await audiobook_imports.match_imported_track(
            edition.id, tracks[5].id, ImportedTrackMatchUpdate(chapter_id=chapters[5].id), db
        )
    assert exc.value.status_code == 409
    assert tracks[5].matched_chapter_id is None


@pytest.mark.asyncio
async def test_audio_only_books_are_still_available(db):
    book, edition, _chapters_list, _tracks_list = await _seed(db)
    book.current_path = None
    await db.commit()
    assert await imported_matching_error(edition, db) is None
    assert (await audiobook_views.list_imported_audiobook_responses(1, db))[0].is_reader_default
