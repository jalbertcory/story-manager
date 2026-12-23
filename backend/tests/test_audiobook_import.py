"""Human-narrated audiobook import tests."""

from __future__ import annotations

import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from backend.app.models import (
    AudiobookChapter,
    AudiobookSentence,
    AudiobookSettings,
    Book,
    ImportedAudiobook,
    ImportedAudiobookCue,
    ImportedAudiobookTrack,
    ProcessingJob,
)
from backend.app.routers import audiobook_imports
from backend.app.services import audiobook_import, audiobook_views, library_paths
from backend.app.services.audiobook_match_validation import MATCH_REVIEW_PREFIX


async def _seed_book_text(db) -> tuple[Book, AudiobookChapter]:
    book = Book(
        title="Import Test",
        author="Narrator",
        immutable_path="library/import-test-immutable.epub",
        current_path="library/import-test.epub",
        content_version=1,
        audiobook_source_content_version=1,
        audiobook_text_content_version=1,
    )
    db.add(book)
    await db.flush()
    chapter = AudiobookChapter(
        book_id=book.id,
        chapter_number=1,
        title="1",
        content_file_name="text/chapter1.xhtml",
        stable_chapter_key="src-import-test",
        logical_chapter_key="src-import-test",
        logical_part_order=0,
        spine_order=0,
    )
    db.add(chapter)
    await db.flush()
    db.add_all(
        [
            AudiobookSentence(
                chapter_id=chapter.id,
                html_element_id="sentence-1",
                sequence_order=0,
                original_text="The first sentence.",
            ),
            AudiobookSentence(
                chapter_id=chapter.id,
                html_element_id="sentence-2",
                sequence_order=1,
                original_text="This second sentence is quite a bit longer than the first.",
            ),
        ]
    )
    await db.commit()
    return book, chapter


@pytest.mark.asyncio
@pytest.mark.parametrize("force_ingest", [False, True])
async def test_existing_audiobook_text_is_reingested_when_book_content_is_newer(db, monkeypatch, force_ingest):
    book, chapter = await _seed_book_text(db)
    book.content_version = 1 if force_ingest else 2
    await db.commit()
    calls = []

    async def fake_ingest(book_id, selected_db):
        calls.append(book_id)
        selected_book = await selected_db.get(Book, book_id)
        selected_book.audiobook_source_content_version = selected_book.content_version
        selected_book.audiobook_text_content_version = selected_book.content_version
        selected_book.audiobook_pipeline_status = "roster_gen"
        await selected_db.commit()

    monkeypatch.setattr(audiobook_import, "ingest_epub", fake_ingest)

    chapters = await audiobook_import.ensure_span_anchored_text(book, db, force_ingest=force_ingest)

    assert calls == [book.id]
    assert [item.id for item in chapters] == [chapter.id]
    assert book.audiobook_pipeline_status is None
    assert book.audiobook_source_content_version == book.content_version
    assert book.audiobook_text_content_version == book.content_version


@pytest.mark.asyncio
@pytest.mark.parametrize("valid_match", [True, False])
async def test_processes_cue_zip_matches_chapter_and_builds_sentence_cues(db, tmp_path, monkeypatch, valid_match):
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("ffmpeg and ffprobe are required")
    library = tmp_path / "library"
    library.mkdir()
    monkeypatch.setattr(audiobook_import, "LIBRARY_PATH", library)
    monkeypatch.setattr(library_paths, "LIBRARY_PATH", library)
    book, chapter = await _seed_book_text(db)
    if not valid_match:
        chapter.title = "Chapter 2"
        await db.commit()
    edition = ImportedAudiobook(
        book_id=book.id,
        name="Libation edition",
        status="queued",
        original_filenames=["Import Test [B012345678].zip"],
        asin="B012345678",
    )
    db.add(edition)
    await db.commit()
    await db.refresh(edition)

    source_mp3 = tmp_path / "source.mp3"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=24000:cl=mono",
            "-t",
            "2",
            "-q:a",
            "9",
            str(source_mp3),
        ],
        check=True,
    )
    archive_path = audiobook_import.imported_audiobook_dir(book.id, edition.id) / "incoming" / "book.zip"
    archive_path.parent.mkdir(parents=True)
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_STORED) as archive:
        archive.write(source_mp3, "Book/Import Test.mp3")
        archive.writestr(
            "Book/Import Test.cue",
            'FILE "Import Test.mp3" MP3\n'
            "TRACK 1 AUDIO\n"
            '  TITLE "Chapter 1"\n'
            "  INDEX 01 0:00:00\n"
            "TRACK 2 AUDIO\n"
            '  TITLE "End Credits"\n'
            "  INDEX 01 0:01:00\n",
        )

    await audiobook_import.process_import(edition.id, db)
    await db.refresh(edition)
    tracks = list(
        (
            await db.execute(
                select(ImportedAudiobookTrack)
                .where(ImportedAudiobookTrack.imported_audiobook_id == edition.id)
                .order_by(ImportedAudiobookTrack.sequence_order)
            )
        )
        .scalars()
        .all()
    )
    cues = list((await db.execute(select(ImportedAudiobookCue))).scalars().all())

    if not valid_match:
        # The audio imported and plays; only synchronized text waits for review.
        assert edition.status == "ready"
        assert edition.error is None
        assert "Chapter matching needs review" in edition.match_review_reason
        assert edition.progress_detail == "Ready to play; chapter matching needs review"
        assert len(tracks) == 2
        assert cues == []
        assert (audiobook_import.imported_audiobook_dir(book.id, edition.id) / "source").is_dir()
        response = await audiobook_views.imported_audiobook_response(edition, db)
        assert response.matching_error == edition.match_review_reason
        assert response.state == "needs_review"
        assert not response.is_reader_default
        assert all(track.smil_url is None for track in response.tracks)
        audio = await audiobook_imports.get_imported_track_audio(edition.id, tracks[0].id, db)
        assert Path(audio.path).is_file()
        with pytest.raises(HTTPException) as blocked:
            await audiobook_imports.get_imported_track_smil(edition.id, tracks[0].id, db)
        assert blocked.value.status_code == 409
        return

    assert edition.status == "ready"
    assert edition.source_type == "libation"
    assert len(tracks) == 2
    assert tracks[0].matched_chapter_id == chapter.id
    assert tracks[1].matched_chapter_id is None
    assert tracks[0].audio_file_path != tracks[1].audio_file_path
    assert all("/derived/revision-1/" in track.audio_file_path for track in tracks)
    assert all(track.source_audio_file_path.endswith(".mp3") for track in tracks)
    assert tracks[0].source_start_ms == tracks[1].source_start_ms == 0
    assert all((library.parent / track.audio_file_path).is_file() for track in tracks)
    assert len(cues) == 2
    assert cues[0].clip_begin_ms == 0
    assert cues[-1].clip_end_ms == tracks[0].source_end_ms

    response = await audiobook_views.imported_audiobook_response(edition, db)
    assert {track.audio_url for track in response.tracks} == {
        f"/api/imported-audiobooks/{edition.id}/tracks/{track.id}/audio" for track in tracks
    }
    smil = await audiobook_imports.get_imported_track_smil(edition.id, tracks[0].id, db)
    assert f'src="/api/imported-audiobooks/{edition.id}/tracks/{tracks[0].id}/audio"'.encode() in smil.body
    assert b'clipBegin="0.000s"' in smil.body
    assert edition.source_manifest_sha256
    assert edition.source_size_bytes == source_mp3.stat().st_size + len(
        'FILE "Import Test.mp3" MP3\n'
        "TRACK 1 AUDIO\n"
        '  TITLE "Chapter 1"\n'
        "  INDEX 01 0:00:00\n"
        "TRACK 2 AUDIO\n"
        '  TITLE "End Credits"\n'
        "  INDEX 01 0:01:00\n"
    )
    assert edition.derived_revision == 1
    assert edition.derived_format_version == audiobook_import.CURRENT_DERIVED_FORMAT_VERSION


@pytest.mark.asyncio
async def test_upgrades_legacy_tracks_from_immutable_source_and_cleans_old_revisions(db, tmp_path, monkeypatch):
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is required")
    library = tmp_path / "library"
    library.mkdir()
    monkeypatch.setattr(audiobook_import, "LIBRARY_PATH", library)
    monkeypatch.setattr(library_paths, "LIBRARY_PATH", library)
    book, chapter = await _seed_book_text(db)
    edition = ImportedAudiobook(book_id=book.id, name="Legacy edition", status="ready")
    db.add(edition)
    await db.flush()
    edition_dir = audiobook_import.imported_audiobook_dir(book.id, edition.id)
    source = edition_dir / "source" / "legacy.m4b"
    source.parent.mkdir(parents=True)
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=24000:cl=mono",
            "-t",
            "2",
            "-c:a",
            "aac",
            str(source),
        ],
        check=True,
    )
    (edition_dir / "source" / "legacy.cue").write_text("TRACK 01 AUDIO\n", encoding="utf-8")
    relative_source = audiobook_import.relative_library_path(source)
    tracks = [
        ImportedAudiobookTrack(
            imported_audiobook_id=edition.id,
            matched_chapter_id=chapter.id,
            sequence_order=index,
            title=f"Chapter {index}",
            audio_file_path=relative_source,
            media_type="audio/mp4",
            source_start_ms=(index - 1) * 1_000,
            source_end_ms=index * 1_000,
            duration_ms=1_000,
        )
        for index in (1, 2)
    ]
    db.add_all(tracks)
    await db.flush()
    sentence_ids = list(
        (
            await db.execute(
                select(AudiobookSentence.id)
                .where(AudiobookSentence.chapter_id == chapter.id)
                .order_by(AudiobookSentence.sequence_order)
            )
        ).scalars()
    )
    db.add_all(
        [
            ImportedAudiobookCue(
                track_id=track.id,
                sentence_id=sentence_ids[index - 1],
                sequence_order=0,
                clip_begin_ms=(index - 1) * 1_000 + 100,
                clip_end_ms=(index - 1) * 1_000 + 900,
                method="transcribed",
            )
            for index, track in enumerate(tracks, start=1)
        ]
    )
    obsolete = edition_dir / "derived" / "revision-0"
    obsolete.mkdir(parents=True)
    (obsolete / "old.m4a").write_bytes(b"old")
    await db.commit()
    track_ids = [track.id for track in tracks]

    revision = await audiobook_import.upgrade_imported_audiobook(edition.id, db)
    await db.refresh(edition)
    upgraded = list(
        (
            await db.execute(
                select(ImportedAudiobookTrack)
                .where(ImportedAudiobookTrack.imported_audiobook_id == edition.id)
                .order_by(ImportedAudiobookTrack.sequence_order)
            )
        ).scalars()
    )
    cues = list((await db.execute(select(ImportedAudiobookCue).order_by(ImportedAudiobookCue.track_id))).scalars())

    assert revision == edition.derived_revision == 1
    assert [track.id for track in upgraded] == track_ids
    assert {track.source_audio_file_path for track in upgraded} == {relative_source}
    assert [(track.source_start_ms, track.source_end_ms) for track in upgraded] == [(0, 1_000), (0, 1_000)]
    assert all("/derived/revision-1/" in track.audio_file_path for track in upgraded)
    assert [(cue.clip_begin_ms, cue.clip_end_ms) for cue in cues] == [(100, 900), (100, 900)]
    assert not obsolete.exists()
    assert (edition_dir / "source" / "manifest.json").is_file()
    assert source.is_file()

    second_revision = await audiobook_import.upgrade_imported_audiobook(edition.id, db)
    cues = list((await db.execute(select(ImportedAudiobookCue).order_by(ImportedAudiobookCue.track_id))).scalars())
    assert second_revision == 2
    assert not (edition_dir / "derived" / "revision-1").exists()
    assert (edition_dir / "derived" / "revision-2").is_dir()
    assert [(cue.clip_begin_ms, cue.clip_end_ms) for cue in cues] == [(100, 900), (100, 900)]


@pytest.mark.asyncio
async def test_manual_track_rematch_rebuilds_cues(db):
    book, chapter = await _seed_book_text(db)
    edition = ImportedAudiobook(book_id=book.id, name="Manual", status="ready")
    db.add(edition)
    await db.flush()
    track = ImportedAudiobookTrack(
        imported_audiobook_id=edition.id,
        sequence_order=1,
        title="Track One",
        audio_file_path="library/audio.mp3",
        media_type="audio/mpeg",
        source_start_ms=1_000,
        source_end_ms=11_000,
        duration_ms=10_000,
    )
    db.add(track)
    await db.commit()
    await db.refresh(track)

    cue_count = await audiobook_import.rematch_track(track, chapter.id, db)
    cues = list(
        (
            await db.execute(
                select(ImportedAudiobookCue)
                .where(ImportedAudiobookCue.track_id == track.id)
                .order_by(ImportedAudiobookCue.sequence_order)
            )
        )
        .scalars()
        .all()
    )
    assert cue_count == 2
    assert track.match_method == "manual"
    assert cues[0].clip_begin_ms == 1_000
    assert cues[-1].clip_end_ms == 11_000


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["exact", "different_subtitle", "other_number", "prose", "manual", "ambiguous", "named"])
async def test_track_index_needs_matching_printed_chapter_and_section_headings(db, case):
    book, chapter = await _seed_book_text(db)
    chapter.title = "Chapter 1"
    first, second = await db.scalars(select(AudiobookSentence).order_by(AudiobookSentence.sequence_order))
    first.original_text = "Chapter Two" if case == "other_number" else "Chapter One"
    second.original_text = "A brief interlude." if case == "prose" else "INTERLUDE"
    db.add(AudiobookSentence(chapter_id=chapter.id, sequence_order=2, html_element_id="last", original_text="Story."))
    edition = ImportedAudiobook(book_id=book.id, name="Reading", status="ready")
    db.add(edition)
    await db.flush()
    track = ImportedAudiobookTrack(
        imported_audiobook_id=edition.id,
        sequence_order=1,
        title="1. Epilogue" if case == "different_subtitle" else "1. Interlude",
        match_method="manual" if case == "manual" else "automatic",
        audio_file_path="source.m4b",
        media_type="audio/mp4",
        source_start_ms=0,
        source_end_ms=150000,
        duration_ms=150000,
    )
    db.add(track)
    await db.commit()
    chapters = [chapter]
    if case in ("ambiguous", "named"):
        chapters.append(AudiobookChapter(id=999, title="Interlude" if case == "named" else "Chapter One"))
    count = await audiobook_import._finish_track_matches([track], chapters, db)
    assert count == int(case == "exact")
    assert track.matched_chapter_id == (chapter.id if case == "exact" else None)
    assert len(list(await db.scalars(select(ImportedAudiobookCue)))) == count * 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "exact",
        "opening",
        "manual",
        "marker_only",
        "scene",
        "no_quote",
        "wrong_number",
        "wrong_subtitle",
        "chapter_label",
        "another_track",
        "another_page",
        "occupied",
        "wrong_order",
        "missing_next",
        "shared_page",
    ],
)
async def test_part_quotation_needs_both_printed_headings_and_the_next_chapter(db, case):
    book, prior = await _seed_book_text(db)
    prior.title = "Prologue"
    part = AudiobookChapter(book_id=book.id, chapter_number=2, title="Part I: The Sea")
    chapter = AudiobookChapter(book_id=book.id, chapter_number=3, title="1: The Ferry")
    if case == "shared_page":
        part.logical_chapter_key = chapter.logical_chapter_key = "one-page"
    edition = ImportedAudiobook(book_id=book.id, name="Reading", status="ready")
    db.add_all([part, chapter, edition])
    await db.flush()
    lines = ["PART II" if case == "wrong_number" else "PART I", "THE SKY" if case == "wrong_subtitle" else "THE SEA"]
    if case == "chapter_label":
        part.title = "Part I: Chapter 9"
        lines[1] = "CHAPTER 9"
    if case != "no_quote":
        lines.append("All the rivers run into the sea, yet the sea is not full." * (100 if case == "scene" else 1))
    for index, line in enumerate(lines):
        db.add(AudiobookSentence(chapter_id=part.id, sequence_order=index, html_element_id=str(index), original_text=line))

    def track(order, title, target, duration=180_000):
        return ImportedAudiobookTrack(
            imported_audiobook_id=edition.id,
            sequence_order=order,
            title=title,
            matched_chapter_id=target,
            match_method="automatic",
            audio_file_path="source.m4b",
            media_type="audio/mp4",
            source_start_ms=0,
            source_end_ms=duration,
            duration_ms=duration,
        )

    divider = track(2, "Part I", None, 3_000 if case == "marker_only" else 15_000)
    if case == "manual":
        divider.match_method = "manual"
    previous = track(1, "Opening Credits", None) if case == "opening" else track(1, "Prologue", prior.id)
    if case == "occupied":
        previous.matched_chapter_id = part.id
    tracks = [previous, divider, track(3, "1", None if case == "missing_next" else chapter.id)]
    if case == "another_track":
        tracks.append(track(4, "Part One", None))
    db.add_all(tracks)
    await db.commit()
    chapters = [prior, part, chapter]
    if case == "another_page":
        chapters.append(AudiobookChapter(id=999, title="Part 1: Other"))
    if case == "wrong_order":
        chapters.insert(2, AudiobookChapter(id=999, title="Preface"))
    await audiobook_import._finish_track_matches(tracks, chapters, db)
    valid = case in {"exact", "opening"}
    assert divider.matched_chapter_id == (part.id if valid else None)
    cues = list(await db.scalars(select(ImportedAudiobookCue).where(ImportedAudiobookCue.track_id == divider.id)))
    assert len(cues) == (len(lines) if valid else 0)
    assert divider.match_method == ("manual" if case == "manual" else "automatic")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["subtitle", "other", "duplicate", "manual", "short", "reversed", "subsecond", "prose"])
async def test_brief_heading_does_not_take_a_whole_scene_or_displace_a_prologue(db, case):
    book, prior = await _seed_book_text(db)
    marker = AudiobookChapter(book_id=book.id, title="Extra Scenes", chapter_number=2)
    edition = ImportedAudiobook(book_id=book.id, name="Reading", status="ready")
    db.add_all([marker, edition])
    await db.flush()
    texts = ["E", "XTRA", "S", "CENES"]
    if case not in ("reversed", "subsecond"):
        texts.extend(["The Lighthouse", "A boat sailed into the bay. " * 50])
    if case == "duplicate":
        texts.append("The Lighthouse")
    for index, text in enumerate(texts):
        db.add(AudiobookSentence(chapter_id=marker.id, sequence_order=index, html_element_id=f"t-{index}", original_text=text))
    tracks = []
    for index, (title, duration) in enumerate(
        [
            ("Extra Scenes", 150 if case in ("subsecond", "prose") else 4000),
            ("Other" if case == "other" else "The Lighthouse", 1000 if case == "short" else 130000),
        ]
    ):
        track = ImportedAudiobookTrack(
            imported_audiobook_id=edition.id,
            sequence_order=index,
            title=title,
            matched_chapter_id=marker.id if not index else (prior.id if case in ("reversed", "prose") else None),
            match_method="manual" if case == "manual" and index else "automatic",
            audio_file_path="source.m4b",
            media_type="audio/mp4",
            source_start_ms=0,
            source_end_ms=duration,
            duration_ms=duration,
        )
        tracks.append(track)
        db.add(track)
    await db.commit()
    for track in tracks:
        await audiobook_import.rebuild_estimated_cues(track, db)
    count = await audiobook_import._finish_track_matches(tracks, [prior, marker], db)
    cue_tracks = list(await db.scalars(select(ImportedAudiobookCue.track_id)))
    assert count == sum(t.matched_chapter_id is not None for t in tracks)
    if case == "subtitle":
        assert [track.matched_chapter_id for track in tracks] == [None, marker.id]
        assert cue_tracks == [tracks[1].id] * len(texts)
    elif case in ("reversed", "subsecond"):
        assert tracks[0].matched_chapter_id is None
        assert tracks[0].id not in cue_tracks
        assert tracks[1].matched_chapter_id == (prior.id if case == "reversed" else None)
    else:
        assert tracks[0].matched_chapter_id == marker.id
        assert cue_tracks.count(tracks[0].id) == len(texts)
        assert tracks[1].matched_chapter_id != marker.id


@pytest.mark.asyncio
async def test_human_audiobook_rebuild_preserves_valid_match_and_marks_pipeline_current(db, monkeypatch):
    book, chapter = await _seed_book_text(db)
    reingested = []

    async def fake_ingest(book_id, selected_db):
        reingested.append(book_id)

    monkeypatch.setattr(audiobook_import, "ingest_epub", fake_ingest)
    edition = ImportedAudiobook(
        book_id=book.id,
        name="Existing human edition",
        status="ready",
        alignment_method="transcribed",
        source_manifest_sha256="a" * 64,
        derived_revision=3,
        derived_format_version=audiobook_import.CURRENT_DERIVED_FORMAT_VERSION,
        pipeline_version=0,
    )
    db.add(edition)
    await db.flush()
    track = ImportedAudiobookTrack(
        imported_audiobook_id=edition.id,
        matched_chapter_id=chapter.id,
        sequence_order=1,
        title="A manually corrected title",
        audio_file_path="library/audio.mp3",
        media_type="audio/mpeg",
        source_start_ms=0,
        source_end_ms=10_000,
        duration_ms=10_000,
        alignment_score=0.9,
    )
    db.add(track)
    await db.commit()

    result = await audiobook_import.rebuild_imported_audiobook(edition.id, db)
    cues = list(
        (
            await db.execute(
                select(ImportedAudiobookCue)
                .where(ImportedAudiobookCue.track_id == track.id)
                .order_by(ImportedAudiobookCue.sequence_order)
            )
        )
        .scalars()
        .all()
    )

    assert result.matched_track_count == 1
    assert result.track_count == 1
    assert result.realign is True
    assert result.derived_revision == 3
    assert track.matched_chapter_id == chapter.id
    assert track.match_method is None
    assert track.alignment_score is None
    assert len(cues) == 2
    assert edition.pipeline_version == audiobook_import.CURRENT_HUMAN_AUDIOBOOK_PIPELINE_VERSION
    assert reingested == [book.id]
    assert edition.alignment_method == "estimated"


@pytest.mark.asyncio
async def test_logical_chapter_cues_span_multiple_epub_files(db):
    book = Book(title="Split Book", author="Author", content_version=1)
    db.add(book)
    await db.flush()
    heading = AudiobookChapter(
        book_id=book.id,
        chapter_number=1,
        title="Chapter 1",
        content_file_name="text/chapter-1-heading.xhtml",
        stable_chapter_key="heading",
        logical_chapter_key="logical-chapter-1",
        logical_part_order=0,
        spine_order=0,
    )
    continuation = AudiobookChapter(
        book_id=book.id,
        chapter_number=2,
        title="Phase One",
        content_file_name="text/chapter-1-body.xhtml",
        stable_chapter_key="body",
        logical_chapter_key="logical-chapter-1",
        logical_part_order=1,
        spine_order=1,
    )
    db.add_all([heading, continuation])
    await db.flush()
    sentences = [
        AudiobookSentence(
            chapter_id=heading.id,
            html_element_id="heading-1",
            sequence_order=0,
            original_text="1",
        ),
        AudiobookSentence(
            chapter_id=continuation.id,
            html_element_id="body-1",
            sequence_order=0,
            original_text="The body starts here.",
        ),
        AudiobookSentence(
            chapter_id=continuation.id,
            html_element_id="body-2",
            sequence_order=1,
            original_text="It continues in the same audio track.",
        ),
    ]
    edition = ImportedAudiobook(book_id=book.id, name="Human", status="ready")
    db.add_all([*sentences, edition])
    await db.flush()
    track = ImportedAudiobookTrack(
        imported_audiobook_id=edition.id,
        matched_chapter_id=heading.id,
        sequence_order=1,
        title="Chapter 1",
        audio_file_path="library/audio.m4a",
        media_type="audio/mp4",
        source_start_ms=0,
        source_end_ms=60_000,
        duration_ms=60_000,
    )
    db.add(track)
    await db.commit()

    cue_count = await audiobook_import.rebuild_estimated_cues(track, db)
    cues = await audiobook_imports.get_imported_track_cues(edition.id, track.id, db)
    smil = await audiobook_imports.get_imported_track_smil(edition.id, track.id, db)

    assert cue_count == 3
    assert [cue.text for cue in cues] == ["1", "The body starts here.", "It continues in the same audio track."]
    assert b'src="chapter-1-heading.xhtml#heading-1"' in smil.body
    assert b'src="chapter-1-body.xhtml#body-1"' in smil.body
    assert b'src="chapter-1-body.xhtml#body-2"' in smil.body


def test_prepare_sources_reuses_extracted_files_on_retry(tmp_path, monkeypatch):
    edition_dir = tmp_path / "edition"
    incoming_dir = edition_dir / "incoming"
    source_dir = edition_dir / "source"
    incoming_dir.mkdir(parents=True)
    source_dir.mkdir()
    extracted_audio = source_dir / "existing.m4b"
    extracted_cue = source_dir / "existing.cue"
    extracted_audio.write_bytes(b"audio")
    extracted_cue.write_text('TITLE "Existing"\n', encoding="utf-8")
    (incoming_dir / "original.zip").write_bytes(b"the retained upload")

    def fail_if_reextracted(*_args):
        raise AssertionError("retry should reuse already extracted source files")

    monkeypatch.setattr(audiobook_import, "_extract_archive_sources", fail_if_reextracted)

    audio_paths, cue_paths = audiobook_import._prepare_sources(edition_dir)

    assert audio_paths == [extracted_audio]
    assert cue_paths == [extracted_cue]


def test_prepare_sources_prefers_m4b_from_unzipped_libation_folder(tmp_path):
    edition_dir = tmp_path / "edition"
    incoming_dir = edition_dir / "incoming"
    incoming_dir.mkdir(parents=True)
    (incoming_dir / "Book [B012345678].m4b").write_bytes(b"m4b")
    (incoming_dir / "Book [B012345678].mp3").write_bytes(b"mp3")
    (incoming_dir / "Book [B012345678].cue").write_text(
        'TITLE "Book"\n',
        encoding="utf-8",
    )

    audio_paths, cue_paths = audiobook_import._prepare_sources(edition_dir)

    assert [path.suffix for path in audio_paths] == [".m4b"]
    assert [path.suffix for path in cue_paths] == [".cue"]


def test_libation_backup_groups_supports_audible_and_isbn_folders():
    groups, ignored = audiobook_import.libation_backup_groups(
        [
            "Libation/A Court of Mist and Fury [B01DYO4QRQ]/book.m4b",
            "Libation/A Court of Mist and Fury [B01DYO4QRQ]/book.cue",
            "Libation/A Court of Silver Flames [1980085722]/book.mp3",
            "Libation/A Court of Silver Flames [1980085722]/cover.jpg",
        ]
    )

    assert ignored == 1
    assert [(group.title, group.product_id, len(group.source_paths)) for group in groups] == [
        ("A Court of Mist and Fury", "B01DYO4QRQ", 2),
        ("A Court of Silver Flames", "1980085722", 1),
    ]


@pytest.mark.asyncio
async def test_libation_filename_distinguishes_volumes_and_prevents_wrong_series_matches(db):
    from backend.app.services.libation_matching import preview_libation_backup

    serial = Book(title="The Orchard", series="The Orchard", series_index=6)
    volume = Book(title="The Orchard: A Novel", series="The Orchard", series_index=1)
    same_title = Book(title="The Lighthouse (Harbor, Book 5)", series="Harbor", series_index=5)
    different_order = Book(title="The River", series="Vale", series_index=3)
    identified = Book(title="The Gate", series="Gate", metadata_remote_ids={"asin": "B055555555"})
    db.add_all([serial, volume, same_title, different_order, identified])
    await db.commit()

    preview = await preview_libation_backup(
        [
            "The Orchard [B011111111]/The Orchard_ A Novel_ The Orchard, Book 1 [B011111111].m4b",
            "The Lighthouse [B022222222]/The Lighthouse_ Mountains, Book 8 [B022222222].m4b",
            "The River [B033333333]/The River_ The Vale Trilogy, Book 2 [B033333333].m4b",
            "The Gate [B055555555]/The Gate_ Another Series, Book 1 [B055555555].m4b",
        ],
        db,
    )
    by_asin = {group.product_id: group for group in preview.groups}
    assert by_asin["B011111111"].book_id == volume.id
    assert by_asin["B022222222"].status == "ambiguous"
    assert by_asin["B022222222"].book_id is None
    assert [item.book_id for item in by_asin["B022222222"].candidates] == [same_title.id]
    assert "different series" in by_asin["B022222222"].detail
    assert by_asin["B033333333"].book_id == different_order.id
    assert by_asin["B055555555"].book_id == identified.id
    assert by_asin["B055555555"].match_method == "identifier"


@pytest.mark.asyncio
async def test_libation_backup_preview_matches_identifiers_titles_and_skips_existing(
    app_client,
    sqlite_sessionmaker,
):
    async with sqlite_sessionmaker() as db:
        identifier_book = Book(
            title="Different Store Title",
            author="Author One",
            immutable_path="library/identifier-immutable.epub",
            current_path="library/identifier.epub",
            metadata_remote_ids={"isbn_13": "9781980085720"},
        )
        title_book = Book(
            title="Title Match",
            author="Author Two",
            immutable_path="library/title-immutable.epub",
            current_path="library/title.epub",
        )
        title_variant_book = Book(
            title="Rhythm of War (The Stormlight Archive)",
            author="Brandon Sanderson",
            immutable_path="library/rhythm-immutable.epub",
            current_path="library/rhythm.epub",
        )
        existing_book = Book(
            title="Already Here",
            author="Author Three",
            immutable_path="library/existing-immutable.epub",
            current_path="library/existing.epub",
        )
        db.add_all([identifier_book, title_book, title_variant_book, existing_book])
        await db.flush()
        existing = ImportedAudiobook(
            book_id=existing_book.id,
            name="Prior Libation import",
            asin="B111111111",
            status="ready",
        )
        other_edition = ImportedAudiobook(
            book_id=title_book.id,
            name="Uploaded narration",
            asin="B999999999",
            status="ready",
        )
        db.add_all([existing, other_edition])
        await db.commit()

    response = app_client.post(
        "/api/audiobook/libation-backup/preview",
        json={
            "source_paths": [
                "Backup/Store Name [1980085722]/book.m4b",
                "Backup/Title Match [B012345678]/book.m4b",
                "Backup/Rhythm of War [1250759781]/book.m4b",
                "Backup/Already Here [B111111111]/book.m4b",
                "Backup/Not In Library [B222222222]/book.m4b",
                "Backup/Not In Library [B222222222]/cover.jpg",
            ]
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["matched_count"] == 3
    assert payload["unmatched_count"] == 1
    assert payload["already_imported_count"] == 1
    assert payload["existing_audio_match_count"] == 2
    assert payload["ignored_file_count"] == 1
    matches = {group["product_id"]: group for group in payload["groups"]}
    assert matches["1980085722"]["match_method"] == "identifier"
    assert matches["1980085722"]["book_title"] == "Different Store Title"
    assert matches["B012345678"]["match_method"] == "title"
    assert matches["B012345678"]["status"] == "matched"
    assert matches["B012345678"]["existing_audiobooks"] == [
        {
            "edition_id": other_edition.id,
            "name": "Uploaded narration",
            "status": "ready",
            "source_type": "upload",
            "product_id": "B999999999",
        }
    ]
    assert matches["1250759781"]["match_method"] == "title_variant"
    assert matches["1250759781"]["book_title"] == "Rhythm of War (The Stormlight Archive)"
    assert matches["B111111111"]["status"] == "already_imported"
    assert matches["B111111111"]["existing_edition_id"] is not None
    assert matches["B111111111"]["existing_audiobooks"][0]["name"] == "Prior Libation import"
    assert matches["B222222222"]["status"] == "unmatched"
    assert {book["book_title"] for book in payload["library_books"]} >= {
        "Different Store Title",
        "Rhythm of War (The Stormlight Archive)",
    }
    title_option = next(book for book in payload["library_books"] if book["book_title"] == "Title Match")
    assert title_option["existing_audiobooks"][0]["name"] == "Uploaded narration"


@pytest.mark.asyncio
async def test_libation_backup_preview_requires_review_for_ambiguous_title_variants(
    app_client,
    sqlite_sessionmaker,
):
    async with sqlite_sessionmaker() as db:
        db.add_all(
            [
                Book(
                    title="Shared Title (Series One)",
                    author="Author One",
                    immutable_path="library/shared-one-immutable.epub",
                    current_path="library/shared-one.epub",
                ),
                Book(
                    title="Shared Title: Anniversary Edition",
                    author="Author Two",
                    immutable_path="library/shared-two-immutable.epub",
                    current_path="library/shared-two.epub",
                ),
            ]
        )
        await db.commit()

    response = app_client.post(
        "/api/audiobook/libation-backup/preview",
        json={"source_paths": ["Backup/Shared Title [B012345678]/book.m4b"]},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["ambiguous_count"] == 1
    assert payload["matched_count"] == 0
    assert {candidate["book_author"] for candidate in payload["groups"][0]["candidates"]} == {
        "Author One",
        "Author Two",
    }


@pytest.mark.asyncio
async def test_upload_endpoint_streams_large_format_to_staging(
    app_client,
    sqlite_sessionmaker,
    tmp_path,
    monkeypatch,
):
    async with sqlite_sessionmaker() as db:
        book, _chapter = await _seed_book_text(db)
        book_id = book.id
    monkeypatch.setattr(
        audiobook_import,
        "imported_audiobook_dir",
        lambda selected_book_id, edition_id: tmp_path / str(selected_book_id) / str(edition_id),
    )

    response = app_client.post(
        f"/api/books/{book_id}/audiobook/imports",
        files={"files": ("Import Test [B012345678].m4b", b"not-buffered-by-the-handler", "audio/mp4")},
        data={
            "source_paths": "Import Test [B012345678]/Import Test.m4b",
            "auto_align": "true",
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "queued"
    assert payload["asin"] == "B012345678"
    assert payload["name"] == "Import Test"
    assert (
        tmp_path / str(book_id) / str(payload["id"]) / "incoming" / "Import Test [B012345678].m4b"
    ).read_bytes() == b"not-buffered-by-the-handler"
    async with sqlite_sessionmaker() as db:
        job = (
            await db.execute(
                select(ProcessingJob).where(
                    ProcessingJob.job_type == "import_audiobook",
                    ProcessingJob.target_id == payload["id"],
                )
            )
        ).scalar_one()
        assert job.payload == {"auto_align": True}


@pytest.mark.asyncio
async def test_alignment_endpoint_durably_queues_ready_edition(
    app_client,
    sqlite_sessionmaker,
    monkeypatch,
):
    async with sqlite_sessionmaker() as db:
        book, chapter = await _seed_book_text(db)
        db.add(
            ImportedAudiobook(
                book_id=book.id,
                name="Ready edition",
                status="ready",
                alignment_method="estimated",
            )
        )
        await db.flush()
        edition = (await db.execute(select(ImportedAudiobook).where(ImportedAudiobook.book_id == book.id))).scalar_one()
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
        db.add(
            AudiobookSettings(
                transcription_provider="whisperx",
                transcription_base_url="http://whisper:8002",
            )
        )
        await db.commit()
        edition_id = edition.id

    response = app_client.post(f"/api/imported-audiobooks/{edition_id}/align")

    assert response.status_code == 200
    assert response.json()["status"] == "aligning"
    assert response.json()["progress_total"] == 1
    async with sqlite_sessionmaker() as db:
        jobs = (
            (
                await db.execute(
                    select(ProcessingJob).where(
                        ProcessingJob.job_type == "align_imported_audiobook",
                        ProcessingJob.target_id == edition_id,
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(jobs) == 1


@pytest.mark.asyncio
async def test_upgrade_endpoints_queue_legacy_editions_and_skip_current_or_active(
    app_client,
    sqlite_sessionmaker,
):
    async with sqlite_sessionmaker() as db:
        book, chapter = await _seed_book_text(db)
        legacy = ImportedAudiobook(book_id=book.id, name="Legacy", status="ready")
        current = ImportedAudiobook(
            book_id=book.id,
            name="Current",
            status="ready",
            source_manifest_sha256="a" * 64,
            derived_revision=2,
            derived_format_version=audiobook_import.CURRENT_DERIVED_FORMAT_VERSION,
        )
        active = ImportedAudiobook(book_id=book.id, name="Active", status="aligning")
        db.add_all([legacy, current, active])
        await db.flush()
        for edition in (legacy, current, active):
            db.add(
                ImportedAudiobookTrack(
                    imported_audiobook_id=edition.id,
                    matched_chapter_id=chapter.id,
                    sequence_order=1,
                    title="Chapter 1",
                    audio_file_path=f"library/{edition.id}.m4b",
                    media_type="audio/mp4",
                    source_start_ms=0,
                    source_end_ms=10_000,
                    duration_ms=10_000,
                )
            )
        await db.commit()
        legacy_id = legacy.id
        active_id = active.id

    response = app_client.post(f"/api/imported-audiobooks/{legacy_id}/upgrade")
    assert response.status_code == 200
    assert response.json()["needs_upgrade"] is True
    assert response.json()["progress_detail"] == "Chapter-audio upgrade queued"

    active_response = app_client.post(f"/api/imported-audiobooks/{active_id}/upgrade")
    assert active_response.status_code == 409

    bulk = app_client.post("/api/audiobook/imports/upgrade-all")
    assert bulk.status_code == 200
    assert bulk.json() == {"queued_count": 1, "skipped_count": 2}
    async with sqlite_sessionmaker() as db:
        jobs = list(
            (await db.execute(select(ProcessingJob).where(ProcessingJob.job_type == "upgrade_imported_audiobook"))).scalars()
        )
        assert len(jobs) == 1
        assert jobs[0].target_id == legacy_id
        assert jobs[0].payload == {"format_version": audiobook_import.CURRENT_DERIVED_FORMAT_VERSION}


@pytest.mark.asyncio
async def test_rebuild_preview_and_bulk_queue_only_outdated_ready_editions(
    app_client,
    sqlite_sessionmaker,
):
    async with sqlite_sessionmaker() as db:
        book, chapter = await _seed_book_text(db)
        shared = {
            "book_id": book.id,
            "status": "ready",
            "source_manifest_sha256": "a" * 64,
            "derived_format_version": audiobook_import.CURRENT_DERIVED_FORMAT_VERSION,
        }
        outdated = ImportedAudiobook(
            **shared,
            name="Outdated",
            alignment_method="transcribed",
            pipeline_version=0,
        )
        current = ImportedAudiobook(
            **shared,
            name="Current",
            alignment_method="estimated",
            pipeline_version=audiobook_import.CURRENT_HUMAN_AUDIOBOOK_PIPELINE_VERSION,
        )
        active = ImportedAudiobook(
            book_id=book.id,
            name="Active",
            status="aligning",
            pipeline_version=0,
        )
        # A Whisper failure is fixed by realigning, so it is not a rebuild.
        whisper_failed = ImportedAudiobook(
            **shared,
            name="Whisper failed",
            alignment_method="estimated",
            alignment_error="Whisper timed out",
            pipeline_version=audiobook_import.CURRENT_HUMAN_AUDIOBOOK_PIPELINE_VERSION,
        )
        # Built with the current pipeline, so a rebuild would match it the
        # same way; a person must review it.
        blocked = ImportedAudiobook(
            **shared,
            name="Blocked",
            alignment_method="estimated",
            match_review_reason=f"{MATCH_REVIEW_PREFIX} Chapter 2 has no narration.",
            pipeline_version=audiobook_import.CURRENT_HUMAN_AUDIOBOOK_PIPELINE_VERSION,
        )
        # Matched by an older pipeline: the rebuild matches it again, so its
        # review waits until after the rebuild.
        outdated_review = ImportedAudiobook(
            **shared,
            name="Outdated review",
            alignment_method="estimated",
            match_review_reason=f"{MATCH_REVIEW_PREFIX} Chapter 2 has no narration.",
            pipeline_version=0,
        )
        # Matched to an older text: its status says rebuild, so the settings
        # panel must count it as a rebuild too, not as a review.
        text_changed = ImportedAudiobook(
            **shared,
            name="Text changed",
            alignment_method="estimated",
            match_review_reason=f"{MATCH_REVIEW_PREFIX} Chapter 2 has no narration.",
            matched_content_version=(book.content_version or 1) + 1,
            pipeline_version=audiobook_import.CURRENT_HUMAN_AUDIOBOOK_PIPELINE_VERSION,
        )
        editions = (outdated, current, active, whisper_failed, blocked, outdated_review, text_changed)
        db.add_all(editions)
        await db.flush()
        for edition in editions:
            db.add(
                ImportedAudiobookTrack(
                    imported_audiobook_id=edition.id,
                    matched_chapter_id=chapter.id,
                    sequence_order=1,
                    title="Chapter 1",
                    audio_file_path=f"library/{edition.id}.m4b",
                    media_type="audio/mp4",
                    source_start_ms=0,
                    source_end_ms=10_000,
                    duration_ms=10_000,
                )
            )
        await db.commit()
        rebuilt_ids = {outdated.id, outdated_review.id, text_changed.id}

    preview = app_client.get("/api/audiobook/imports/rebuild-preview")
    assert preview.status_code == 200
    assert preview.json() == {
        "current_pipeline_version": audiobook_import.CURRENT_HUMAN_AUDIOBOOK_PIPELINE_VERSION,
        "total_count": 7,
        "rebuild_count": 3,
        "realign_count": 1,
        "up_to_date_count": 2,
        "needs_review_count": 1,
        "unavailable_count": 1,
    }

    response = app_client.post("/api/audiobook/imports/rebuild-all")
    assert response.status_code == 200
    assert response.json() == {
        "queued_count": 3,
        "skipped_count": 4,
        "pipeline_version": audiobook_import.CURRENT_HUMAN_AUDIOBOOK_PIPELINE_VERSION,
    }
    async with sqlite_sessionmaker() as db:
        jobs = (
            (await db.execute(select(ProcessingJob).where(ProcessingJob.job_type == "rebuild_imported_audiobook")))
            .scalars()
            .all()
        )
        assert {job.target_id for job in jobs} == rebuilt_ids
        assert all(
            job.payload
            == {
                "pipeline_version": audiobook_import.CURRENT_HUMAN_AUDIOBOOK_PIPELINE_VERSION,
                "force": False,
            }
            for job in jobs
        )


async def _seed_bulk_editions(db, **editions_by_name) -> dict[str, int]:
    """Seed ready editions (each with one matched track) on a book with transcription set up."""
    book, chapter = await _seed_book_text(db)
    db.add(AudiobookSettings(transcription_provider="whisperx", transcription_base_url="http://whisper:8002"))
    created = {
        name: ImportedAudiobook(
            **{
                "book_id": book.id,
                "name": name,
                "status": "ready",
                "source_manifest_sha256": "a" * 64,
                "derived_format_version": audiobook_import.CURRENT_DERIVED_FORMAT_VERSION,
                "pipeline_version": audiobook_import.CURRENT_HUMAN_AUDIOBOOK_PIPELINE_VERSION,
                "matched_content_version": 1,
                "alignment_method": "estimated",
                **fields,
            }
        )
        for name, fields in editions_by_name.items()
    }
    db.add_all(created.values())
    await db.flush()
    for edition in created.values():
        db.add(
            ImportedAudiobookTrack(
                imported_audiobook_id=edition.id,
                matched_chapter_id=chapter.id,
                sequence_order=1,
                title="Chapter 1",
                audio_file_path=f"library/{edition.id}.m4b",
                media_type="audio/mp4",
                source_start_ms=0,
                source_end_ms=10_000,
                duration_ms=10_000,
            )
        )
    await db.commit()
    return {name: edition.id for name, edition in created.items()}


@pytest.mark.asyncio
async def test_bulk_action_queues_only_editions_whose_next_action_matches(app_client, sqlite_sessionmaker):
    async with sqlite_sessionmaker() as db:
        ids = await _seed_bulk_editions(
            db,
            outdated={"pipeline_version": 0},
            current={},
            whisper_failed={"alignment_method": "hybrid", "alignment_error": "Whisper timed out"},
        )

    # A Whisper failure is fixed by realigning, so it no longer asks for a rebuild.
    listed = app_client.get(f"/api/books/{(await _book_id(sqlite_sessionmaker, ids['whisper_failed']))}/audiobook/imports")
    assert {edition["id"]: edition["needs_rebuild"] for edition in listed.json()} == {
        ids["outdated"]: True,
        ids["current"]: False,
        ids["whisper_failed"]: False,
    }

    response = app_client.post(
        "/api/imported-audiobooks/bulk-action",
        json={"action": "rebuild", "edition_ids": [ids["outdated"], ids["current"], ids["outdated"], 9999]},
    )
    assert response.status_code == 200
    assert response.json() == {
        "queued": [ids["outdated"]],
        "skipped": [
            {"edition_id": ids["current"], "reason": "Human audio"},
            {"edition_id": 9999, "reason": "Audiobook not found"},
        ],
    }

    response = app_client.post(
        "/api/imported-audiobooks/bulk-action",
        json={"action": "retry_whisper", "edition_ids": [ids["whisper_failed"], ids["outdated"]]},
    )
    assert response.json() == {
        "queued": [ids["whisper_failed"]],
        # The rebuild queued above is now the outdated edition's state.
        "skipped": [{"edition_id": ids["outdated"], "reason": "Queued"}],
    }

    async with sqlite_sessionmaker() as db:
        jobs = (await db.execute(select(ProcessingJob).order_by(ProcessingJob.id))).scalars().all()
        assert [(job.job_type, job.target_id) for job in jobs] == [
            ("rebuild_imported_audiobook", ids["outdated"]),
            ("align_imported_audiobook", ids["whisper_failed"]),
        ]
        aligning = await db.get(ImportedAudiobook, ids["whisper_failed"])
        assert aligning.status == "aligning"
        assert aligning.alignment_error is None

    assert (
        app_client.post("/api/imported-audiobooks/bulk-action", json={"action": "rebuild", "edition_ids": []}).status_code
        == 422
    )
    assert (
        app_client.post(
            "/api/imported-audiobooks/bulk-action", json={"action": "review_matches", "edition_ids": [1]}
        ).status_code
        == 422
    )


async def _book_id(sessionmaker, edition_id: int) -> int:
    async with sessionmaker() as db:
        edition = await db.get(ImportedAudiobook, edition_id)
        assert edition is not None
        return edition.book_id


@pytest.mark.asyncio
async def test_bulk_rematch_rechecks_review_status_and_skips_healthy_and_queued_editions(app_client, sqlite_sessionmaker):
    async with sqlite_sessionmaker() as db:
        ids = await _seed_bulk_editions(
            db,
            review={"match_review_reason": MATCH_REVIEW_PREFIX, "alignment_method": "transcribed"},
            current={},
            outdated={"pipeline_version": 0, "match_review_reason": MATCH_REVIEW_PREFIX},
        )
    request = {"action": "rematch", "edition_ids": [*ids.values(), ids["review"]]}
    response = app_client.post("/api/imported-audiobooks/bulk-action", json=request)
    assert response.status_code == 200
    assert response.json() == {
        "queued": [ids["review"]],
        "skipped": [
            {"edition_id": ids["current"], "reason": "Human audio"},
            {"edition_id": ids["outdated"], "reason": "Needs rebuild"},
        ],
    }
    assert app_client.post("/api/imported-audiobooks/bulk-action", json=request).json()["queued"] == []
    async with sqlite_sessionmaker() as db:
        (job,) = (await db.scalars(select(ProcessingJob))).all()
        assert job.job_type == "rematch_imported_audiobook"
        assert job.target_id == ids["review"]
        assert job.payload == {"realign": True}


@pytest.mark.asyncio
async def test_bulk_retry_processing_requeues_each_failed_job(app_client, sqlite_sessionmaker):
    async with sqlite_sessionmaker() as db:
        ids = await _seed_bulk_editions(db, failed={}, healthy={})
        failed_job = ProcessingJob(
            job_type="rematch_imported_audiobook",
            status="error",
            target_type="imported_audiobook",
            target_id=ids["failed"],
            payload={"realign": False},
            error="EPUB missing",
            attempt_count=3,
            max_attempts=3,
        )
        db.add(failed_job)
        await db.commit()
        job_id = failed_job.id

    response = app_client.post(
        "/api/imported-audiobooks/bulk-action",
        json={"action": "retry_processing", "edition_ids": [ids["failed"], ids["healthy"]]},
    )

    assert response.status_code == 200
    assert response.json() == {
        "queued": [ids["failed"]],
        "skipped": [{"edition_id": ids["healthy"], "reason": "Human audio"}],
    }
    async with sqlite_sessionmaker() as db:
        job = await db.get(ProcessingJob, job_id)
        assert job.status == "queued"
        assert job.error is None


@pytest.mark.asyncio
async def test_delete_imported_edition_removes_source_and_derived_files(
    app_client,
    sqlite_sessionmaker,
    tmp_path,
    monkeypatch,
):
    async with sqlite_sessionmaker() as db:
        book, _chapter = await _seed_book_text(db)
        edition = ImportedAudiobook(book_id=book.id, name="Disposable edition", status="ready")
        db.add(edition)
        await db.commit()
        await db.refresh(edition)
        edition_id = edition.id
        book_id = book.id

    monkeypatch.setattr(
        audiobook_import,
        "imported_audiobook_dir",
        lambda selected_book_id, selected_edition_id: tmp_path / str(selected_book_id) / str(selected_edition_id),
    )
    edition_dir = tmp_path / str(book_id) / str(edition_id)
    (edition_dir / "source").mkdir(parents=True)
    (edition_dir / "source" / "original.m4b").write_bytes(b"source")
    (edition_dir / "derived" / "revision-1").mkdir(parents=True)
    (edition_dir / "derived" / "revision-1" / "track.m4a").write_bytes(b"derived")

    response = app_client.delete(f"/api/imported-audiobooks/{edition_id}")

    assert response.status_code == 204
    assert not edition_dir.exists()
    async with sqlite_sessionmaker() as db:
        assert await db.get(ImportedAudiobook, edition_id) is None


@pytest.mark.asyncio
async def test_rematch_endpoint_queues_cue_recovery_without_reimporting_audio(
    app_client,
    sqlite_sessionmaker,
):
    async with sqlite_sessionmaker() as db:
        book, _chapter = await _seed_book_text(db)
        edition = ImportedAudiobook(
            book_id=book.id,
            name="Damaged alignment",
            status="ready",
            alignment_method="transcribed",
        )
        db.add(edition)
        await db.flush()
        db.add(
            ImportedAudiobookTrack(
                imported_audiobook_id=edition.id,
                sequence_order=0,
                title="Chapter 1",
                audio_file_path="library/audio.m4b",
                media_type="audio/mp4",
                source_start_ms=0,
                source_end_ms=10_000,
                duration_ms=10_000,
            )
        )
        await db.commit()
        edition_id = edition.id

    response = app_client.post(f"/api/imported-audiobooks/{edition_id}/rematch")

    assert response.status_code == 200
    assert response.json()["status"] == "stale"
    async with sqlite_sessionmaker() as db:
        edition = await db.get(ImportedAudiobook, edition_id)
        job = (
            await db.execute(
                select(ProcessingJob).where(
                    ProcessingJob.job_type == "rematch_imported_audiobook",
                    ProcessingJob.target_id == edition_id,
                )
            )
        ).scalar_one()
        assert edition.status == "stale"
        assert job.payload == {"realign": True}


class _ChunkedUpload:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)

    async def read(self, _size: int) -> bytes:
        return self._chunks.pop(0) if self._chunks else b""


@pytest.mark.asyncio
async def test_oversized_upload_leaves_no_partial_source_file(tmp_path, monkeypatch):
    monkeypatch.setattr(audiobook_import, "UPLOAD_CHUNK_BYTES", 4)
    destination = tmp_path / "incoming" / "book.m4b"

    with pytest.raises(ValueError, match="exceeds"):
        await audiobook_import.stream_upload_to_path(_ChunkedUpload([b"abcd", b"efgh"]), destination, 6)

    assert list(destination.parent.iterdir()) == []


@pytest.mark.asyncio
async def test_completed_upload_is_published_under_its_final_name(tmp_path):
    destination = tmp_path / "incoming" / "book.m4b"

    written = await audiobook_import.stream_upload_to_path(_ChunkedUpload([b"abcd", b"ef"]), destination, 100)

    assert written == 6
    assert destination.read_bytes() == b"abcdef"
    assert list(destination.parent.iterdir()) == [destination]


def test_interrupted_zip_extraction_is_not_reused_on_retry(tmp_path, monkeypatch):
    edition_dir = tmp_path / "edition"
    incoming_dir = edition_dir / "incoming"
    incoming_dir.mkdir(parents=True)
    with zipfile.ZipFile(incoming_dir / "book.zip", "w") as archive:
        archive.writestr("Book/part-1.mp3", b"one")
        archive.writestr("Book/part-2.mp3", b"two")

    real_copy = audiobook_import._copy_zip_entry
    calls = {"count": 0}

    def crash_on_second_entry(archive, entry, destination):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("disk full")
        real_copy(archive, entry, destination)

    monkeypatch.setattr(audiobook_import, "_copy_zip_entry", crash_on_second_entry)
    with pytest.raises(OSError, match="disk full"):
        audiobook_import._prepare_sources(edition_dir)

    monkeypatch.setattr(audiobook_import, "_copy_zip_entry", real_copy)
    audio_paths, _cue_paths = audiobook_import._prepare_sources(edition_dir)

    assert sorted(path.read_bytes() for path in audio_paths) == [b"one", b"two"]
    assert not (edition_dir / "source" / ".extracting").exists()


@pytest.mark.asyncio
async def test_failed_multi_file_upload_discards_already_received_tracks(
    app_client,
    sqlite_sessionmaker,
    tmp_path,
    monkeypatch,
):
    async with sqlite_sessionmaker() as db:
        book, _chapter = await _seed_book_text(db)
        book_id = book.id
    monkeypatch.setattr(
        audiobook_import,
        "imported_audiobook_dir",
        lambda selected_book_id, edition_id: tmp_path / str(selected_book_id) / str(edition_id),
    )
    monkeypatch.setattr(audiobook_import, "MAX_AUDIOBOOK_UPLOAD_BYTES", 8)

    response = app_client.post(
        f"/api/books/{book_id}/audiobook/imports",
        files=[
            ("files", ("part-1.mp3", b"12345", "audio/mpeg")),
            ("files", ("part-2.mp3", b"67890", "audio/mpeg")),
        ],
    )

    assert response.status_code == 413
    async with sqlite_sessionmaker() as db:
        edition = (await db.execute(select(ImportedAudiobook))).scalar_one()
        assert edition.status == "error"
        incoming_dir = tmp_path / str(book_id) / str(edition.id) / "incoming"
    assert incoming_dir.is_dir()
    assert list(incoming_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_bulk_action_keeps_going_after_a_rollback_or_unexpected_error(app_client, sqlite_sessionmaker, monkeypatch):
    async with sqlite_sessionmaker() as db:
        ids = await _seed_bulk_editions(
            db,
            raced={"pipeline_version": 0},
            broken={"pipeline_version": 0},
            fine={"pipeline_version": 0},
        )
    queue_rebuild = audiobook_imports.queue_edition_rebuild

    async def flaky_rebuild(edition, db):
        if edition.id == ids["raced"]:
            # A job deduplicated against a concurrent insert rolls the session
            # back, expiring every edition and book loaded for this request.
            await db.rollback()
            return
        if edition.id == ids["broken"]:
            raise RuntimeError("disk full")
        await queue_rebuild(edition, db)

    monkeypatch.setattr(audiobook_imports, "queue_edition_rebuild", flaky_rebuild)

    response = app_client.post(
        "/api/imported-audiobooks/bulk-action",
        json={"action": "rebuild", "edition_ids": [ids["raced"], ids["broken"], ids["fine"]]},
    )

    assert response.status_code == 200
    assert response.json() == {
        "queued": [ids["raced"], ids["fine"]],
        "skipped": [{"edition_id": ids["broken"], "reason": "Could not be queued; see the server log"}],
    }
    async with sqlite_sessionmaker() as db:
        jobs = (await db.execute(select(ProcessingJob))).scalars().all()
        assert [(job.job_type, job.target_id) for job in jobs] == [("rebuild_imported_audiobook", ids["fine"])]
