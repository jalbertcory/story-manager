"""Timestamped transcription and canonical-text alignment tests."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from backend.app import models
from backend.app.services import audiobook_alignment, audiobook_import, endpoint_pool, transcription_providers
from backend.app.services.audiobook_match_validation import MATCH_REVIEW_PROGRESS, MATCH_REVIEW_PREFIX
from backend.app.services.transcription_providers import TranscriptWord


def _words(texts, first_start=1000, word_ms=300, gap_ms=80):
    words = []
    cursor = first_start
    for text in texts:
        words.append(
            TranscriptWord(
                text=text,
                start_ms=cursor,
                end_ms=cursor + word_ms,
                score=0.95,
            )
        )
        cursor += word_ms + gap_ms
    return words


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "recover",
        "pause",
        "skipped-print",
        "wrong-left",
        "wrong-right",
        "different-text",
        "still-missing",
        "rejected",
        "offline",
    ],
)
async def test_short_retranscription_requires_skipped_speech_and_verified_context(db, tmp_path, monkeypatch, case):
    book = models.Book(title="Journey", current_path="library/journey.epub")
    db.add_all([book, models.AudiobookSettings(transcription_provider="whisperx", transcription_base_url="http://whisper")])
    await db.flush()
    chapter = models.AudiobookChapter(book_id=book.id, title="Chapter 1", chapter_number=1, spine_order=0)
    edition = models.ImportedAudiobook(book_id=book.id, name="Reading", status="aligning")
    db.add_all([chapter, edition])
    await db.flush()
    spoken = [f"word{i}" for i in range(360)]
    lines = [
        models.AudiobookSentence(
            chapter_id=chapter.id,
            html_element_id=f"s{i}",
            sequence_order=i,
            original_text=" ".join(spoken[slice(i * 12, (i + 1) * 12)]),
        )
        for i in range(30)
    ]
    track = models.ImportedAudiobookTrack(
        imported_audiobook_id=edition.id,
        matched_chapter_id=chapter.id,
        sequence_order=1,
        title="Chapter 1",
        audio_file_path="library/reading.m4b",
        media_type="audio/mp4",
        source_start_ms=20_000,
        source_end_ms=164_000,
        duration_ms=144_000,
    )
    db.add_all([track, *lines])
    await db.commit()
    words = _words(spoken, first_start=0, word_ms=320, gap_ms=80)
    # Drop four sentences and timestamp the next sentence 19.2s early.
    early = [replace(w, start_ms=w.start_ms - 19_200, end_ms=w.end_ms - 19_200) for w in words[168:]]
    original = words[:120] + early[:12] + words[180:]
    if case == "pause":
        original = words[:120] + [replace(w, start_ms=w.start_ms + 19_200, end_ms=w.end_ms + 19_200) for w in words[120:]]
        track.duration_ms += 19_200
        track.source_end_ms += 19_200
    if case == "skipped-print":
        original = words[:120] + early
    baseline = audiobook_alignment.align_transcript_to_sentences(
        [(s.id, s.original_text) for s in lines], original, track.duration_ms, track.source_start_ms
    )
    monkeypatch.setattr(audiobook_alignment, "imported_audiobook_dir", lambda *_args: tmp_path)
    monkeypatch.setattr(audiobook_alignment, "relative_library_path", lambda path: str(path))
    windows = []

    async def extract(_track, destination, *, window):
        windows.append(window)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"flac")

    async def transcribe(_settings, _path):
        if windows[-1] is None:
            return transcription_providers.TranscriptResult("en", track.duration_ms, original)
        if case == "offline" and len(windows) == 2:
            raise endpoint_pool.EndpointsUnreachable("transcription", httpx.ConnectError("offline"), 60)
        if case == "rejected":
            raise RuntimeError("No speech")
        start, stop = windows[-1]
        assert (start, stop) in [(44_960, 74_960), (32_920, 87_000)]
        retry = []
        repeat = original if case == "still-missing" else words
        for i, word in enumerate(repeat):
            if start <= word.start_ms and word.end_ms <= stop:
                if (case == "wrong-left" and i < 120) or (case == "wrong-right" and i >= 180):
                    word = replace(word, start_ms=word.start_ms + 300, end_ms=word.end_ms + 300)
                if case == "different-text" and 120 <= i < 168:
                    word = replace(word, text="unrelated")
                retry.append(replace(word, start_ms=word.start_ms - start, end_ms=word.end_ms - start))
        return transcription_providers.TranscriptResult("en", stop - start, retry)

    monkeypatch.setattr(audiobook_alignment, "_extract_track_clip", extract)
    monkeypatch.setattr(audiobook_alignment, "transcribe_file", transcribe)
    edition_id = edition.id
    if case == "offline":
        with pytest.raises(endpoint_pool.EndpointsUnreachable):
            await audiobook_alignment.process_alignment(edition_id, db)
        await db.refresh(track)
        await db.refresh(edition)
        assert edition.alignment_error is None
    assert await audiobook_alignment.process_alignment(edition_id, db) == "aligned"
    assert track.transcript_file_path.endswith(f"track-{track.id}.json.gz")
    assert track.alignment_score == pytest.approx(audiobook_alignment._track_score(baseline))
    if case in {"pause", "skipped-print"}:
        assert windows == [None]
    elif case in {"wrong-left", "wrong-right"}:
        assert windows == [None, (44_960, 74_960), (32_920, 87_000)]
    else:
        assert windows == [None] + [(44_960, 74_960)] * (2 if case == "offline" else 1)
    if case in {"recover", "offline"}:
        previous = windows.copy()
        edition.status = "aligning"
        await db.commit()
        assert await audiobook_alignment.process_alignment(edition_id, db) == "aligned"
        assert windows == previous
    cues = list(await db.scalars(select(models.ImportedAudiobookCue).order_by(models.ImportedAudiobookCue.sequence_order)))
    assert [c.sequence_order for c in cues] == list(range(30))
    assert [c.sentence_id for c in cues] == [c.sentence_id for c in baseline.cues]
    assert all(a.clip_end_ms == b.clip_begin_ms for a, b in zip(cues, cues[1:], strict=False))
    for i, (old, new) in enumerate(zip(baseline.cues, cues, strict=True)):
        if 10 <= i <= 15 and case in {"recover", "offline"}:
            assert new.method == "transcribed"
            assert new.clip_begin_ms == pytest.approx(20_000 + i * 4800, abs=80)
        else:
            assert (new.clip_begin_ms, new.clip_end_ms, new.method) == (old.clip_begin_ms, old.clip_end_ms, old.method)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["verified", "expand", "no-match", "whole-track"])
async def test_retry_only_expands_a_short_whisper_window_for_missing_context(monkeypatch, case):
    words = _words([f"marker{i}" for i in range(12)], first_start=18_000, word_ms=300, gap_ms=50)
    words[6:] = [replace(w, start_ms=w.start_ms + 20_000, end_ms=w.end_ms + 20_000) for w in words[6:]]
    gap = audiobook_alignment._SpeechGap(first=1, stop=3, left_word=5, right_word=6)
    windows = []

    async def transcript(*args, window):
        windows.append(window)
        start, stop = window
        keep_left = case == "verified" or (case == "expand" and len(windows) == 2)
        included = words if keep_left else words[6:]
        shifted = [replace(w, start_ms=w.start_ms - start, end_ms=w.end_ms - start) for w in included]
        return transcription_providers.TranscriptResult("en", stop - start, shifted)

    monkeypatch.setattr(audiobook_alignment, "_track_transcript", transcript)
    track = models.ImportedAudiobookTrack(duration_ms=60_000)
    if case == "whole-track":
        words = [replace(w, start_ms=w.start_ms - 18_000, end_ms=w.end_ms - 18_000) for w in words]
        track.duration_ms = 25_000
    found = await audiobook_alignment._recheck_speech_gap(gap, words, track, None, None, None)
    if case == "whole-track":
        assert not windows
    elif case == "verified":
        assert windows == [(17_050, 43_100)]
    else:
        assert windows == [(17_050, 43_100), (5_050, 55_100)]
    assert found == (words if case in {"verified", "expand"} else None)


@pytest.mark.parametrize("width_ms", [24_000, 26_697, 27_000, 27_001])
def test_gap_window_keeps_the_passage_and_both_edges_in_one_whisper_window_when_possible(width_ms):
    words = _words(["left", "right"], first_start=19_700, word_ms=300, gap_ms=width_ms)
    gap = audiobook_alignment._SpeechGap(first=1, stop=3, left_word=0, right_word=1)
    windows = list(audiobook_alignment._gap_windows(gap, words, 80_000))
    assert windows.pop() == (5_000, 35_000 + width_ms)
    if width_ms > 27_000:
        assert not windows
        return
    ((start, stop),) = windows
    assert 29_999 <= stop - start <= 30_000
    assert 1_500 <= 20_000 - start == stop - (20_000 + width_ms) <= 3_000


@pytest.mark.parametrize("case", ["exact", "49-words", "wrong-neighbor", "wrong-word", "extra-word"])
def test_shorter_passage_requires_a_complete_exact_match_across_both_anchors(case):
    tokens = [f"word{i}" for i in range(50)]
    sentences = [
        models.AudiobookSentence(id=i, original_text=" ".join(group))
        for i, group in enumerate([tokens[:5], tokens[5:38], tokens[38:45], tokens[45:]])
    ]
    if case == "49-words":
        sentences[0].original_text = " ".join(tokens[1:5])
    full = _words(tokens, first_start=0, word_ms=320, gap_ms=80)
    original = full[:5] + [replace(w, text=t) for w, t in zip(full[5:12], tokens[38:45], strict=True)] + full[45:]
    baseline = audiobook_alignment.align_transcript_to_sentences(
        [(s.id, s.original_text) for s in sentences], original, 20_000
    )
    gap = audiobook_alignment._SpeechGap(first=1, stop=3, left_word=4, right_word=12)
    if case == "wrong-neighbor":
        full[-1] = replace(full[-1], text="different")
    if case == "wrong-word":
        full[15] = replace(full[15], text="different")
    if case == "extra-word":
        full[15] = replace(full[15], text="extra word15")
    cues = baseline.cues.copy()
    audiobook_alignment._refine_gap(gap, cues, sentences, original, full, 0)
    if case == "exact":
        assert cues[1].method == "transcribed"
        assert cues[1].clip_end_ms - cues[1].clip_begin_ms > 13_000
        assert cues[0] == baseline.cues[0]
        assert cues[3].clip_begin_ms == full[45].start_ms
    else:
        assert cues == baseline.cues


@pytest.mark.parametrize("extra_side", ["before", "after"])
@pytest.mark.parametrize("case", ["exact", "wrong-number", "wrong-context", "partial", "49-words", "extra-of"])
def test_short_progress_count_needs_complete_neighbors_and_fifty_printed_words(case, extra_side):
    groups = [["near", "the", "gate"], [f"word{i}" for i in range(37)] + ["0/1"], ["She", "looked", "around"]]
    extra = ["The", "path", "led", "back", "home"]
    first = 1
    if extra_side == "before":
        groups.insert(0, extra)
        first += 1
    else:
        groups.append(extra)
    if case == "49-words":
        extra.pop()
    if case == "extra-of":
        groups[first][-1] = "0 1"
    rows = [models.AudiobookSentence(id=i, original_text=" ".join(group)) for i, group in enumerate(groups)]
    spoken = [word for group in groups for word in group]
    spoken[spoken.index(groups[first][-1])] = "one of one" if case == "wrong-number" else "zero of one"
    if case == "wrong-context":
        spoken[spoken.index("path")] = "road"
    words = _words(" ".join(spoken).split(), first_start=0)
    left = words[spoken.index("word0") - 1].end_ms
    right = next(w.start_ms for w in words if w.text == "She")
    if case == "partial":
        words = words[1:] if extra_side == "before" else words[:-1]
    gap = audiobook_alignment._SpeechGap(first=first, stop=first + 1, left_word=0, right_word=1)
    assert audiobook_alignment._exact_passage_with_neighbors(gap, rows, words, left, right) == (case == "exact")


@pytest.mark.parametrize(("gap_ms", "neighbor_words"), [(9_999, 12), (10_000, 12), (10_000, 5)])
def test_repeated_lines_require_a_gap_and_the_full_repetition_count(gap_ms, neighbor_words):
    # The narrator says the same six words six times. Whisper kept only
    # the first two readings and assigned them to the last two lines.
    before = [f"before{i}" for i in range(60)]
    after = [f"after{i}" for i in range(80)]
    line = "The clock struck the hour again".split()
    groups = (
        [before[:-neighbor_words], before[-neighbor_words:]] + [line] * 6 + [after[:neighbor_words], after[neighbor_words:]]
    )
    rows = [models.AudiobookSentence(id=i, original_text=" ".join(group)) for i, group in enumerate(groups)]
    full = _words(before + line * 6 + after, first_start=0, word_ms=350, gap_ms=70)
    kept = len(before) + 2 * len(line)
    stop = len(full) - len(after)
    shift = full[stop].start_ms - full[kept - 1].end_ms - gap_ms
    full[stop:] = [replace(w, start_ms=w.start_ms - shift, end_ms=w.end_ms - shift) for w in full[stop:]]
    original = full[:kept] + full[stop:]
    aligned = audiobook_alignment.align_transcript_to_sentences(
        [(row.id, row.original_text) for row in rows], original, full[-1].end_ms
    )
    gaps = list(audiobook_alignment._speech_gaps(aligned, rows, original))
    if gap_ms < 10_000:
        assert not gaps
        return

    (gap,) = gaps
    windows = list(audiobook_alignment._gap_windows(gap, original, full[-1].end_ms))
    if neighbor_words == 5:
        # The passage and its immediate neighbors supply only 46 words.
        assert windows == [(full[len(before) - 1].end_ms - 15_000, full[stop].start_ms + 15_000)]
    else:
        assert len(windows) == 2
    cues = aligned.cues.copy()
    five_readings = full[: stop - len(line)] + full[stop:]
    audiobook_alignment._refine_gap(gap, cues, rows, original, five_readings, 0)
    assert cues == aligned.cues
    audiobook_alignment._refine_gap(gap, cues, rows, original, full, 0)
    assert all(c.method == "transcribed" and c.clip_end_ms - c.clip_begin_ms > 2_000 for c in cues[2:8])
    assert cues[:2] == aligned.cues[:2] and cues[-1] == aligned.cues[-1]


def test_sequence_alignment_uses_real_word_boundaries_despite_asr_differences():
    sentences = [
        (11, "The quick brown fox jumped over the lazy dog."),
        (12, "She whispered, I cannot believe this is happening."),
        (13, "Chapter twenty ended here."),
    ]
    words = _words(
        [
            "Chapter",
            "One",
            "The",
            "quick",
            "brown",
            "fox",
            "leaped",  # Narration/ASR substitution.
            "over",
            "the",
            "lazy",
            "dog",
            "She",
            "whispered",
            "I",
            "can't",  # Canonical text says "cannot".
            "believe",
            "this",
            "is",
            "happening",
            "Chapter",
            "20",  # Number normalization maps "twenty" to "20".
            "ended",
            "here",
        ]
    )

    result = audiobook_alignment.align_transcript_to_sentences(
        sentences,
        words,
        duration_ms=12_000,
        source_start_ms=50_000,
    )

    assert result.score > 0.65
    assert [cue.method for cue in result.cues] == ["transcribed"] * 3
    assert result.cues[0].clip_begin_ms == 50_000
    assert result.cues[-1].clip_end_ms == 62_000
    assert result.cues[0].clip_end_ms == result.cues[1].clip_begin_ms
    assert result.cues[1].clip_end_ms == result.cues[2].clip_begin_ms
    # Boundary follows actual "dog" / "She" timestamps, not chapter-length proportion.
    expected_boundary = 50_000 + round((words[10].end_ms + words[11].start_ms) / 2)
    assert result.cues[0].clip_end_ms == expected_boundary


def test_spoken_words_split_by_small_caps_keep_both_anchors_and_count_once_in_the_transcript():
    sentences = [(1, "T"), (2, "HE WIND ROSE."), (3, "I"), (4, "STOOD STILL."), (5, "W"), (6, "E WAITED.")]
    words = _words("The wind rose I stood still we waited".split())
    result = audiobook_alignment.align_transcript_to_sentences(sentences, words, duration_ms=6000, source_start_ms=0)
    assert [cue.sentence_id for cue in result.cues] == [1, 2, 3, 4, 5, 6]
    assert all(cue.method == "transcribed" and cue.clip_end_ms > cue.clip_begin_ms for cue in result.cues)
    assert result.matched_transcript_token_count == len(words)
    assert result.matched_token_count == result.canonical_token_count
    assert words[0].start_ms < result.cues[0].clip_end_ms < words[0].end_ms
    assert words[3].end_ms < result.cues[2].clip_end_ms < words[4].start_ms


def test_unmatched_sentence_is_interpolated_between_transcribed_anchors():
    sentences = [
        (1, "First grounded sentence."),
        (2, "An entirely omitted sentence in this edition."),
        (3, "Final grounded sentence."),
    ]
    words = _words(["First", "grounded", "sentence", "Final", "grounded", "sentence"])

    result = audiobook_alignment.align_transcript_to_sentences(sentences, words, duration_ms=6_000)

    assert result.cues[0].method == "transcribed"
    assert result.cues[1].method == "estimated"
    assert result.cues[2].method == "transcribed"
    assert all(cue.clip_end_ms > cue.clip_begin_ms for cue in result.cues)
    assert result.cues[0].clip_end_ms == result.cues[1].clip_begin_ms
    assert result.cues[1].clip_end_ms == result.cues[2].clip_begin_ms


def test_alignment_detects_and_explains_a_large_unused_transcript_tail():
    transcript_text = ["1", "The", "body", "continues", "through", "the", "next", "physical", "spine", "file"]
    transcript_text += ["with", "many", "more", "spoken", "words", "that", "belong", "to", "this", "chapter"]
    words = _words(transcript_text, first_start=0)
    duration_ms = words[-1].end_ms

    heading_only = audiobook_alignment.align_transcript_to_sentences(
        [(1, "1")],
        words,
        duration_ms=duration_ms,
    )
    expanded = audiobook_alignment.align_transcript_to_sentences(
        [(1, "1"), (2, " ".join(transcript_text[1:]))],
        words,
        duration_ms=duration_ms,
    )

    assert heading_only.matched_transcript_token_count == 1
    assert heading_only.transcript_token_count == len(transcript_text)
    assert expanded.matched_transcript_token_count == len(transcript_text)
    assert audiobook_alignment._continuation_improves_alignment(heading_only, expanded, duration_ms)
    assert audiobook_alignment._track_score(heading_only) < 0.5
    assert audiobook_alignment._track_score(expanded) > 0.9


def test_matching_all_printed_words_does_not_hide_an_extra_narrated_scene():
    printed = "The forest grew quiet as the moon rose above the ridge."
    extra = "Meanwhile the other travellers began their journey back to town with two horses and a cart."
    words = _words((printed + " " + extra).split())
    result = audiobook_alignment.align_transcript_to_sentences([(1, printed)], words, words[-1].end_ms)
    assert result.score > 0.9
    assert audiobook_alignment._track_score(result) < 0.5


def test_brief_announcement_does_not_depend_on_transcript_length():
    words = _words(["now", "entering", "part", "one", "of", "three"])
    result = audiobook_alignment.align_transcript_to_sentences([(1, "Part one")], words, words[-1].end_ms)
    assert audiobook_alignment._track_score(result) == result.score > 0.9


@pytest.mark.parametrize("spoken", ["Sun rise", "Sunrize"])
def test_closing_title_variants_need_the_preceding_words_and_a_confirmed_announcement(spoken):
    text = "We returned to the docks and waited there as our ship sailed silently out into the cold night."
    sentences = [(1, text), (2, "The End"), (3, "Voyages Volume Three"), (4, "Sunrise")]
    body = _words(f"{text} The end Voyages volume 3 {spoken}".split())
    end = body[-1].end_ms
    ad = _words("Keep listening after the credits for a free preview.".split(), first_start=end + 2500)
    align = audiobook_alignment._align_before_closing_announcement
    result = align(sentences, body + ad, ad[-1].end_ms, 0)
    assert result is not None
    assert result.cues[-1].clip_end_ms == end
    assert align([*sentences[:2], (3, "Voyages Volume Four"), sentences[-1]], body + ad, ad[-1].end_ms, 0) is None
    assert align([*sentences[:3], (4, "Midnight")], body + ad, ad[-1].end_ms, 0) is None


@pytest.mark.parametrize(
    "promo",
    [
        "We hope you enjoyed this free preview. Up next is a sample of the new book.",
        "We hope you have enjoyed our presentation of the story.",
        "The end. This is Jean Smith. We hope you have enjoyed this production of the story.",
        "The Winter Shore by Jessie Lake. Copyright 2018 by Jessie Lake.",
        "2018 by Blue Shore Publishing. All rights reserved.",
        "This book is over but the story continues. Keep listening after the credits for a special preview.",
        "You've been listening to a novel.",
        "You have been listening to the final part.",
        "The end. This has been a North Star Audio production of the story.",
    ],
)
def test_keep_a_closing_announcement_outside_the_final_cue_only_after_a_verified_ending(promo):
    text = "The boat drifted out of sight and the tide came in again. We headed home together under the stars."
    body = _words(text.split() + ["The", "end."])
    sentences = [(1, text), (2, "The end.")]
    end = body[-1].end_ms
    words = body + _words(promo.split(), first_start=end + 3000)
    duration = words[-1].end_ms
    align = audiobook_alignment._align_before_closing_announcement
    result = align(sentences, words, duration, 1000)
    assert result is not None
    assert audiobook_alignment._track_score(result) > 0.9
    assert result.cues[-1].clip_end_ms == end + 1000
    # A similar line mid-scene, with no pause or with more printed text,
    # cannot serve as the end of the narration.
    assert align(sentences, body + _words(promo.split(), first_start=end + 50), duration, 0) is None
    assert align([*sentences, (3, "There was more.")], words, duration, 0) is None
    assert align([(1, text + " The end was near.")], words, duration, 0) is None
    other = _words("The next morning everyone gathered outside the hall.".split(), first_start=end + 3000)
    assert align(sentences, body + other, duration, 0) is None


def _insert_parameters(case):
    count = {"few_words": 20, "weak": 300, "map": 56}.get(case, 90)
    word_ms = {"short": 80, "few_words": 2_000}.get(case, 400)
    pause_ms = {"no_pause": 100, "map": 1_200}.get(case, 3_000)
    return count, word_ms, pause_ms


@pytest.mark.parametrize("case", ["insert", "short", "no_pause", "few_words", "near_miss", "partial", "weak", "map"])
def test_only_stop_the_last_highlight_at_a_verified_printed_ending(case):
    opening = [f"word{i}" for i in range(400)]
    ending = "At sunset we followed the path down to the shore".split()
    printed = ending.copy()
    if case == "near_miss":
        printed[-6] = "crossed"
    sentences = [models.AudiobookSentence(original_text=" ".join(text)) for text in [opening, printed]]
    if case == "partial":
        sentences.append(models.AudiobookSentence(original_text="Still far from home."))
    story = _words([*opening, *ending])
    end = story[-1].end_ms
    count, word_ms, pause_ms = _insert_parameters(case)
    speech = story + _words([f"insert{i}" for i in range(count)], first_start=end + pause_ms, word_ms=word_ms)
    duration = speech[-1].end_ms
    source_start = 50_000
    result = audiobook_alignment.align_transcript_to_sentences(
        [(i, s.original_text) for i, s in enumerate(sentences)], speech, duration, source_start
    )
    cues = audiobook_alignment._cues_for_printed_text(result, sentences, speech, source_start)
    assert cues[:-1] == result.cues[:-1]
    assert cues[-1].clip_begin_ms == result.cues[-1].clip_begin_ms
    assert cues[-1].clip_end_ms == source_start + (end if case in {"insert", "map"} else duration)
    assert result.cues[-1].clip_end_ms == source_start + duration
    assert result.transcript_token_count == len(speech)
    assert audiobook_alignment._track_score(result) == pytest.approx(len(story) / len(speech), abs=0.01)


@pytest.mark.parametrize(
    "case",
    ["bonus", "mid-book", "short-pause", "weak-text", "weak-prefix", "wrong-ending", "low-coverage", "49-words", "50-words"],
)
def test_unprinted_bonus_can_end_the_final_highlight_but_never_increase_the_track_score(case):
    ending = "The light above the cabin finally went out".split()
    body_length = {"49-words": 49 - len(ending), "50-words": 50 - len(ending)}.get(case, 400)
    body = [f"line{n}" for n in range(body_length)]
    printed = body + (["missing"] * 100 if case == "weak-text" else [])
    spoken = (["unrelated"] * 100 if case == "weak-prefix" else []) + body
    rows = [models.AudiobookSentence(original_text=" ".join(tokens)) for tokens in (printed, ending)]
    if case == "wrong-ending":
        ending[3] = "another"
    words = _words(spoken + ending)
    end = words[-1].end_ms
    pause = 2_000 if case == "short-pause" else 6_000
    extras = {"49-words": 40, "50-words": 40, "low-coverage": 450}.get(case, 170)
    words += _words([f"extra{i}" for i in range(extras)], first_start=end + pause, word_ms=700)
    duration = words[-1].end_ms
    result = audiobook_alignment.align_transcript_to_sentences(
        [(i, s.original_text) for i, s in enumerate(rows)], words, duration, 1234
    )
    score = audiobook_alignment._track_score(result)
    assert score < 0.8
    assert (score < 0.5) == (case == "low-coverage")
    cues = audiobook_alignment._cues_for_printed_text(result, rows, words, 1234, final_track=case != "mid-book")
    assert cues[-1].clip_end_ms == 1234 + (end if case in {"bonus", "50-words"} else duration)
    assert cues[-1].clip_begin_ms == result.cues[-1].clip_begin_ms
    assert cues[:-1] == result.cues[:-1]
    assert result.cues[-1].clip_end_ms == 1234 + duration
    assert audiobook_alignment._track_score(result) == score


@pytest.mark.parametrize(
    "case", ["insert", "compound", "short", "no_pause", "few_words", "near_miss", "partial", "weak", "map"]
)
def test_highlight_starts_after_a_spoken_illustration_only_when_the_opening_matches(case):
    count, word_ms, pause_ms = _insert_parameters(case)
    intro = _words([f"sketch{i}" for i in range(count)], word_ms=word_ms)
    opening = "We saw the sunrise from the top of the hill".split()
    story = [f"sentence{i}" for i in range(400)]
    sentences = [models.AudiobookSentence(original_text=" ".join(text)) for text in (opening, story)]
    if case == "compound":
        opening[3:4] = ["sun", "rise"]
    elif case == "near_miss":
        opening[3] = "sunset"
    elif case == "partial":
        sentences.insert(0, models.AudiobookSentence(original_text="An earlier passage."))
    start = intro[-1].end_ms + pause_ms
    speech = intro + _words(opening + story, first_start=start)
    source_start = 120_000
    result = audiobook_alignment.align_transcript_to_sentences(
        [(i, s.original_text) for i, s in enumerate(sentences)], speech, speech[-1].end_ms, source_start
    )
    cues = audiobook_alignment._cues_for_printed_text(result, sentences, speech, source_start)
    assert cues[0].clip_begin_ms == source_start + (start if case in {"insert", "compound", "map"} else 0)
    assert cues[0].clip_end_ms == result.cues[0].clip_end_ms
    assert cues[1:] == result.cues[1:]
    assert result.cues[0].clip_begin_ms == source_start
    assert result.transcript_token_count == len(speech)


@pytest.mark.parametrize(
    "case",
    ["chart", "left_mismatch", "right_mismatch", "no_pause", "short_pause", "short_chart", "unspoken_sentence", "silence"],
)
def test_insert_between_sentences_requires_both_edges_to_match(case):
    left = [f"left{i}" for i in range(220)]
    right = [f"right{i}" for i in range(220)]
    sentences = [models.AudiobookSentence(original_text=" ".join(text)) for text in [left, right]]
    if case == "unspoken_sentence":
        sentences.insert(1, models.AudiobookSentence(original_text="A passage was omitted here."))
    if case == "left_mismatch":
        left[-3] = "other"
    if case == "right_mismatch":
        right[3] = "other"
    before = _words(left)
    end = before[-1].end_ms
    count = 60 if case == "short_chart" else 90
    extra = _words([f"chart{i}" for i in range(count)], first_start=end + 2500)
    start = extra[-1].end_ms + {"no_pause": 100, "short_pause": 1_200}.get(case, 2_500)
    speech = before + ([] if case == "silence" else extra) + _words(right, first_start=start)
    source = 20_000
    result = audiobook_alignment.align_transcript_to_sentences(
        [(i, s.original_text) for i, s in enumerate(sentences)], speech, speech[-1].end_ms, source
    )
    cues = audiobook_alignment._cues_for_printed_text(result, sentences, speech, source)
    assert result.cues[0].clip_end_ms == result.cues[1].clip_begin_ms
    if case == "chart":
        assert cues[0].clip_end_ms == source + end
        assert cues[1].clip_begin_ms == source + start
        assert cues[0].clip_begin_ms == source and cues[1].clip_end_ms == source + speech[-1].end_ms
    else:
        assert cues == result.cues


@pytest.mark.parametrize("duration_ms", [1002, 2000])
def test_tightly_spaced_transcript_anchors_cannot_create_overlapping_cues(duration_ms):
    sentences = [(1, "alpha"), (2, "zzz"), (3, "xxx"), (4, "qqq"), (5, "omega")]
    words = [
        TranscriptWord(text="alpha", start_ms=900, end_ms=1000, score=1.0),
        TranscriptWord(text="omega", start_ms=1001, end_ms=1002, score=1.0),
    ]
    result = audiobook_alignment.align_transcript_to_sentences(sentences, words, duration_ms, source_start_ms=5000)
    assert result.cues[0].clip_begin_ms == 5000
    assert result.cues[-1].clip_end_ms == 5000 + duration_ms
    assert all(cue.clip_begin_ms < cue.clip_end_ms for cue in result.cues)
    assert all(left.clip_end_ms == right.clip_begin_ms for left, right in zip(result.cues, result.cues[1:]))


def test_track_too_short_for_distinct_cues_is_rejected():
    with pytest.raises(ValueError, match="too short"):
        audiobook_alignment.align_transcript_to_sentences([(1, "a"), (2, "b")], [], duration_ms=1)


class _Response:
    def raise_for_status(self):
        return None

    def json(self):
        return {
            "language": "en",
            "duration": 2.0,
            "words": [
                {"word": "Hello", "start": 0.1, "end": 0.5, "score": 0.97},
                {"word": "world", "start": 0.6, "end": 1.0, "score": 0.93},
            ],
        }


class _Client:
    calls = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return _Response()


@pytest.mark.asyncio
async def test_whisperx_provider_sends_chapter_clip_and_parses_word_timestamps(tmp_path, monkeypatch):
    _Client.calls = []
    monkeypatch.setattr(transcription_providers.httpx, "AsyncClient", _Client)
    clip = tmp_path / "chapter.flac"
    clip.write_bytes(b"flac-data")
    settings = models.AudiobookSettings(
        transcription_provider="whisperx",
        transcription_api_key="local-key",
        transcription_base_url="http://whisper:8002/transcribe",
        transcription_model="large-v3",
        transcription_language="en",
    )

    result = await transcription_providers.transcribe_file(settings, clip)

    assert result.language == "en"
    assert result.duration_ms == 2_000
    assert result.words[0].start_ms == 100
    assert result.words[-1].end_ms == 1_000
    url, request = _Client.calls[0]
    assert url == "http://whisper:8002/transcribe"
    assert request["data"] == {"model": "large-v3", "language": "en"}
    assert request["headers"]["Authorization"] == "Bearer local-key"
    assert request["files"]["file"][0] == "chapter.flac"


@pytest.mark.asyncio
async def test_whisperx_provider_surfaces_service_error_detail(tmp_path, monkeypatch):
    endpoint_pool.reset_cooldowns("transcription")

    class ConflictClient(_Client):
        async def post(self, url, **kwargs):
            request = httpx.Request("POST", url)
            response = httpx.Response(
                409,
                request=request,
                json={"detail": "Service has 'large-v3' loaded, not requested model 'tiny.en'."},
            )
            return response

    monkeypatch.setattr(transcription_providers.httpx, "AsyncClient", ConflictClient)
    clip = tmp_path / "chapter.flac"
    clip.write_bytes(b"flac-data")
    settings = models.AudiobookSettings(
        transcription_provider="whisperx",
        transcription_base_url="http://whisper:8002",
        transcription_model="tiny.en",
    )

    with pytest.raises(
        RuntimeError,
        match="Service has 'large-v3' loaded, not requested model 'tiny.en'",
    ):
        await transcription_providers.transcribe_file(settings, clip)
    (endpoint,) = endpoint_pool.configured_endpoints(settings, "transcription")
    assert endpoint_pool.cooldown_remaining("transcription", endpoint) == 0


@pytest.mark.asyncio
async def test_shared_cooldowns_wait_on_the_same_clip_without_spending_an_attempt(tmp_path, monkeypatch):
    clip = tmp_path / "chapter.flac"
    clip.write_bytes(b"audio")
    edition = models.ImportedAudiobook(progress_detail="Transcribing Chapter 2", progress_current=1)
    settings = models.AudiobookSettings(transcription_provider="whisperx")
    transcript = transcription_providers.TranscriptResult("en", 1000, _words(["Chapter", "two"]))
    transcribe = AsyncMock(
        side_effect=[
            endpoint_pool.EndpointsCoolingDown("transcription", 12.5),
            endpoint_pool.EndpointsCoolingDown("transcription", 60),
            transcript,
        ]
    )
    waits = []

    async def wait(delay):
        waits.append((delay, edition.progress_detail))

    monkeypatch.setattr(audiobook_alignment, "transcribe_file", transcribe)
    monkeypatch.setattr(audiobook_alignment.asyncio, "sleep", wait)
    assert await audiobook_alignment._transcribe_when_available(settings, clip, edition, AsyncMock()) is transcript
    assert waits == [
        (12.5, "Waiting 13 seconds for a transcription endpoint"),
        (60, "Waiting 60 seconds for a transcription endpoint"),
    ]
    assert edition.progress_detail == "Transcribing Chapter 2"
    assert edition.progress_current == 1
    assert transcribe.await_count == 3
    assert all(call.args == (settings, clip) for call in transcribe.await_args_list)


@pytest.mark.asyncio
async def test_cooldown_wait_can_be_canceled(tmp_path, monkeypatch):
    transcribe = AsyncMock(side_effect=endpoint_pool.EndpointsCoolingDown("transcription", 20))
    monkeypatch.setattr(audiobook_alignment, "transcribe_file", transcribe)
    monkeypatch.setattr(audiobook_alignment.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await audiobook_alignment._transcribe_when_available(
            models.AudiobookSettings(), tmp_path / "clip.flac", models.ImportedAudiobook(), AsyncMock()
        )
    assert transcribe.await_count == 1


@pytest.mark.asyncio
async def test_whisperx_health_rejects_configured_model_mismatch(monkeypatch):
    endpoint_pool.reset_cooldowns("transcription")

    class HealthResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"status": "ready", "model": "large-v3"}

    class HealthClient(_Client):
        async def get(self, _url, **_kwargs):
            return HealthResponse()

    monkeypatch.setattr(transcription_providers.httpx, "AsyncClient", HealthClient)
    settings = models.AudiobookSettings(
        transcription_provider="whisperx",
        transcription_base_url="http://whisper:8002",
        transcription_model="tiny.en",
    )

    with pytest.raises(
        RuntimeError,
        match="service has 'large-v3' loaded.*Audio Settings request 'tiny.en'",
    ):
        await transcription_providers.transcription_service_health(settings)


@pytest.mark.asyncio
async def test_alignment_selects_sentences_from_logical_chapter_continuations(db):
    book = models.Book(title="Split Book")
    db.add(book)
    await db.flush()
    heading = models.AudiobookChapter(
        book_id=book.id,
        chapter_number=1,
        title="Chapter 1",
        logical_chapter_key="logical-1",
        logical_part_order=0,
        spine_order=0,
    )
    body = models.AudiobookChapter(
        book_id=book.id,
        chapter_number=2,
        title="Phase One",
        logical_chapter_key="logical-1",
        logical_part_order=1,
        spine_order=1,
    )
    db.add_all([heading, body])
    await db.flush()
    db.add_all(
        [
            models.AudiobookSentence(
                chapter_id=heading.id,
                html_element_id="heading",
                sequence_order=0,
                original_text="1",
            ),
            models.AudiobookSentence(
                chapter_id=body.id,
                html_element_id="body",
                sequence_order=0,
                original_text="The body follows the split heading.",
            ),
        ]
    )
    edition = models.ImportedAudiobook(book_id=book.id, name="Human", status="ready")
    db.add(edition)
    await db.flush()
    track = models.ImportedAudiobookTrack(
        imported_audiobook_id=edition.id,
        matched_chapter_id=heading.id,
        sequence_order=1,
        title="Chapter 1",
        audio_file_path="library/chapter.m4a",
        media_type="audio/mp4",
        source_start_ms=0,
        source_end_ms=10_000,
        duration_ms=10_000,
    )
    db.add(track)
    await db.commit()

    sentences = await audiobook_alignment._sentences_for_track(track, db)

    assert [sentence.original_text for sentence in sentences] == ["1", "The body follows the split heading."]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "spoken",
        "not-spoken",
        "partial",
        "preview",
        "manual",
        "separate",
        "bloopers",
        "intervening",
        "separate-bloopers",
        "extras",
        "unspoken-extras",
        "separate-extras",
    ],
)
async def test_final_narration_includes_only_verified_closing_sections(db, tmp_path, monkeypatch, case):
    book = models.Book(title="Return", current_path="library/return.epub")
    db.add_all([book, models.AudiobookSettings(transcription_provider="whisperx", transcription_base_url="http://whisper")])
    await db.flush()
    edition = models.ImportedAudiobook(book_id=book.id, name="Reading", status="ready")
    db.add(edition)
    await db.flush()
    body = [f"voyage{n}" for n in range(500)]
    has_sequel_page = case in {"bloopers", "intervening", "separate-bloopers"} or case.endswith("extras")
    endnote = [f"harbor{n}" for n in range(150 if has_sequel_page else 70)]
    postscript = [f"tide{n}" for n in range(40)]
    title = "Preview" if case == "preview" else "POSTSCRIPT"
    if has_sequel_page:
        title = "[Extras]" if case.endswith("extras") else "[Bloopers]"
    tracks = []
    for index, (heading, words) in enumerate([("Chapter 1", body), ("Endnote", endnote), (title, postscript)]):
        position = index
        if has_sequel_page and index == 2:
            middle = models.AudiobookChapter(
                book_id=book.id,
                chapter_number=3,
                spine_order=2,
                title="An untold story" if case == "intervening" else "[Sequel Page]",
            )
            db.add(middle)
            await db.flush()
            db.add(
                models.AudiobookSentence(chapter_id=middle.id, sequence_order=0, html_element_id="skip", original_text="More.")
            )
            position += 1
        page = models.AudiobookChapter(book_id=book.id, title=heading, chapter_number=position + 1, spine_order=position)
        db.add(page)
        await db.flush()
        db.add(
            models.AudiobookSentence(
                chapter_id=page.id, sequence_order=0, html_element_id=f"sentence-{index}", original_text=" ".join(words)
            )
        )
        if index == 2 and case not in {"manual", "separate", "separate-bloopers", "separate-extras"}:
            continue
        duration = [240_000, 90_000, 5_000][index]
        credits = "End Credits" if case == "manual" else f"End Credits and {title}"
        track = models.ImportedAudiobookTrack(
            sequence_order=index + 1,
            imported_audiobook_id=edition.id,
            matched_chapter_id=page.id if index < 2 else None,
            match_method="manual" if index == 2 and case == "manual" else "automatic",
            title=heading if index < 2 else credits,
            audio_file_path="story.m4b",
            source_end_ms=duration,
            duration_ms=duration,
            media_type="audio/mp4",
        )
        tracks.append(track)
        db.add(track)
    await db.commit()

    async def transcript(track, *_args):
        extra = postscript
        if case in {"not-spoken", "unspoken-extras"}:
            extra = ["unrelated"] * 40
        if case == "partial":
            extra = postscript[:26] + ["unrelated"] * 14
        words = body if track is tracks[0] else endnote + extra
        return transcription_providers.TranscriptResult(language="en", duration_ms=track.duration_ms, words=_words(words))

    monkeypatch.setattr(audiobook_alignment, "imported_audiobook_dir", lambda *_args: tmp_path)
    monkeypatch.setattr(audiobook_alignment, "_track_transcript", transcript)
    assert await audiobook_alignment.process_alignment(edition.id, db) == "aligned"
    if len(tracks) == 3:
        assert tracks[2].matched_chapter_id is None
    cues = await db.scalars(select(models.ImportedAudiobookCue).where(models.ImportedAudiobookCue.track_id == tracks[1].id))
    assert len(list(cues)) == (2 if case in {"spoken", "bloopers", "extras"} else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("heading", ["Chapter 2", "Epilogue"])
async def test_embedded_heading_keeps_disjoint_sentences_through_rematch_and_alignment(db, tmp_path, monkeypatch, heading):
    book = models.Book(title="Two in one", current_path="library/merged.epub")
    db.add_all([book, models.AudiobookSettings(transcription_provider="whisperx", transcription_base_url="http://whisper")])
    await db.flush()
    chapter = models.AudiobookChapter(book_id=book.id, chapter_number=1, title="Chapter 1", spine_order=0)
    edition = models.ImportedAudiobook(book_id=book.id, name="Reading", status="ready", alignment_method="estimated")
    db.add_all([chapter, edition])
    await db.flush()
    passages = [
        [
            "Chapter 1",
            "The old lighthouse rose from a shelf of black rock above the sea.",
            "Waves broke over the rocks below.",
        ],
        [
            heading,
            "By morning the harbor was alive with the sounds of fishing boats.",
            "A bell rang at the other end of the pier.",
        ],
    ]
    tracks = []
    for index, passage in enumerate(passages):
        track = models.ImportedAudiobookTrack(
            imported_audiobook_id=edition.id,
            title=passage[0],
            sequence_order=index,
            duration_ms=12000,
            source_start_ms=0,
            source_end_ms=12000,
            audio_file_path="reading.m4b",
            media_type="audio/mp4",
        )
        db.add(track)
        tracks.append(track)
        for offset, text in enumerate(passage):
            db.add(
                models.AudiobookSentence(
                    chapter_id=chapter.id,
                    sequence_order=3 * index + offset,
                    html_element_id=f"s{index}-{offset}",
                    original_text=text,
                )
            )
    await db.commit()
    monkeypatch.setattr(audiobook_import, "ensure_span_anchored_text", AsyncMock(return_value=[chapter]))
    # An explicit exclusion or implausibly short announcement must never
    # claim the second half of the text.
    tracks[1].match_method = "manual"
    assert await audiobook_import.rematch_imported_audiobook(edition.id, db) == 1
    assert tracks[1].matched_chapter_id is None
    tracks[1].match_method = "automatic"
    tracks[1].duration_ms = tracks[1].source_end_ms = 900
    assert await audiobook_import.rematch_imported_audiobook(edition.id, db) == 1
    assert tracks[1].matched_chapter_id is None
    tracks[1].duration_ms = tracks[1].source_end_ms = 12_000
    assert await audiobook_import.rematch_imported_audiobook(edition.id, db) == 2
    assert edition.match_review_reason is None
    assert [track.matched_chapter_id for track in tracks] == [chapter.id, chapter.id]

    def cached(path, *_args):
        passage = passages[0 if path.name == f"track-{tracks[0].id}.json.gz" else 1]
        return transcription_providers.TranscriptResult(
            language="en", duration_ms=12000, words=_words(" ".join(passage).split())
        )

    monkeypatch.setattr(audiobook_alignment, "imported_audiobook_dir", lambda *_args: tmp_path)
    monkeypatch.setattr(audiobook_alignment, "relative_library_path", str)
    monkeypatch.setattr(audiobook_alignment, "_read_transcript_cache", cached)
    assert await audiobook_alignment.process_alignment(edition.id, db) == "aligned"
    for track, passage in zip(tracks, passages, strict=True):
        assert track.alignment_score > 0.9
        sentences = await audiobook_alignment._sentences_for_track(track, db, split=True)
        assert [sentence.original_text for sentence in sentences] == passage


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label,heading,duration,case,expected",
    [
        ("Opening Credits", "Prologue", 150_000, "same", "match"),
        ("Opening Credits", "Prologue", 150_000, "other", "reject"),
        ("Opening Credits", "Prologue", 150_000, "unavailable", "reject"),
        ("Opening Credits", "Prologue", 150_000, "manual", "skip"),
        ("Opening Credits", "Prologue", 5_000, "same", "skip"),
        ("Epigraph", "Section 2", 56_000, "same", "match"),
        ("Prologue", "Long opening", 58_000, "same", "match"),
        ("Epigraph", "Section 2", 17_000, "same", "skip"),
        ("Prologue", "Long opening", 58_000, "manual", "skip"),
        ("Epigraph", "Section 2", 56_000, "few words", "reject"),
        ("Epigraph", "Section 2", 56_000, "other", "reject"),
        ("Prologue", "Long opening", 58_000, "extra speech", "reject"),
        ("Prologue", "Preface", 58_000, "same", "skip"),
        ("Prologue", "Long opening", 58_000, "later chapter", "skip"),
        ("Dedication", "Section 2", 56_000, "same", "skip"),
    ],
)
async def test_only_verified_opening_passages_gain_a_match(
    db, tmp_path, monkeypatch, label, heading, duration, case, expected
):
    book = models.Book(title="Long opening", current_path="library/story.epub")
    db.add_all([book, models.AudiobookSettings(transcription_provider="whisperx", transcription_base_url="http://whisper")])
    await db.flush()
    edition = models.ImportedAudiobook(book_id=book.id, name="Reading", status="ready")
    title = models.AudiobookChapter(book_id=book.id, title=book.title, chapter_number=1, spine_order=0)
    prologue = models.AudiobookChapter(book_id=book.id, title=heading, chapter_number=2, spine_order=1)
    # Keep enough narration for the ordinary coverage checks to pass before
    # Whisper tries the unpaired opening track.
    first = 2 if case == "later chapter" else 1
    chapters = [
        models.AudiobookChapter(book_id=book.id, title=f"Chapter {first + i}", chapter_number=3 + i, spine_order=2 + i)
        for i in range(10)
    ]
    db.add_all([title, prologue, *chapters, edition])
    await db.flush()
    opening = [f"harbor{n}" for n in range(40 if case == "few words" else 120)]
    story = [f"voyage{n}" for n in range(200)]
    tracks = []
    for index, page in enumerate([prologue, *chapters]):
        words = story if index else opening
        length = 120_000 if index else duration
        track = models.ImportedAudiobookTrack(
            imported_audiobook_id=edition.id,
            matched_chapter_id=page.id if index else None,
            match_method="manual" if not index and case == "manual" else "automatic",
            sequence_order=index + 1,
            title=page.title if index else label,
            duration_ms=length,
            source_end_ms=length,
            audio_file_path="narration.m4b",
            media_type="audio/mp4",
        )
        db.add(track)
        tracks.append(track)
        db.add(
            models.AudiobookSentence(
                chapter_id=page.id, sequence_order=0, html_element_id=f"s{index}", original_text=" ".join(words)
            )
        )
    await db.commit()
    calls = []

    async def transcript(track, *_args):
        calls.append(track.id)
        words = story
        if track is tracks[0]:
            if case == "unavailable":
                raise RuntimeError("No speech")
            words = ["Our", "recording"] + (["unrelated"] * len(opening) if case == "other" else opening)
            if case == "extra speech":
                words += ["unrelated"] * len(opening)
        return transcription_providers.TranscriptResult(language="en", duration_ms=track.duration_ms, words=_words(words))

    monkeypatch.setattr(audiobook_alignment, "imported_audiobook_dir", lambda *_args: tmp_path)
    monkeypatch.setattr(audiobook_alignment, "_track_transcript", transcript)
    assert await audiobook_alignment.process_alignment(edition.id, db) == "aligned"
    assert (tracks[0].id in calls) == (expected != "skip")
    assert tracks[1].alignment_score > 0.9
    matched = expected == "match"
    assert tracks[0].matched_chapter_id == (prologue.id if matched else None)
    cues = list(
        await db.scalars(select(models.ImportedAudiobookCue).where(models.ImportedAudiobookCue.track_id == tracks[0].id))
    )
    assert len(cues) == int(matched)
    if matched:
        assert tracks[0].match_method == "automatic"
        assert tracks[0].alignment_score > 0.9


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["section", "subtitle", "mismatch", "manual", "duplicate", "last", "index", "invalid", "disconnect"]
)
async def test_verify_unpaired_narration_before_filling_a_gap(db, tmp_path, monkeypatch, case):
    book = models.Book(title="The Crossing", current_path="library/crossing.epub")
    db.add_all([book, models.AudiobookSettings(transcription_provider="whisperx", transcription_base_url="http://whisper")])
    await db.flush()
    edition = models.ImportedAudiobook(book_id=book.id, name="Reading", status="ready")
    db.add(edition)
    await db.flush()
    # Enough complete chapters for the normal coverage checks to pass
    # without the shorter, uncertain track.
    gap = 1 if case == "section" else 11 if case == "last" else 5
    tracks = []
    pages = []
    spoken = {}
    for n in range(1, 12):
        heading = title = f"Chapter {n}"
        if n == gap:
            heading = "Section 1" if case == "section" else f"{n}. Homeward"
            title = "Prologue" if case == "section" else f"Chapter {n}: Under Sail"
            if case == "index":
                title = f"{n} - Under Sail"
        if n == 7 and case == "duplicate":
            heading = "5. A second heading"
            title = heading
        page = models.AudiobookChapter(book_id=book.id, title=heading, chapter_number=n, spine_order=n)
        db.add(page)
        pages.append(page)
        await db.flush()
        duration = 90_000 if n == gap else 400_000
        track = models.ImportedAudiobookTrack(
            imported_audiobook_id=edition.id,
            matched_chapter_id=None if n == gap else page.id,
            match_method="manual" if n == gap and case == "manual" else "automatic",
            sequence_order=n,
            title=title,
            duration_ms=duration,
            source_end_ms=duration,
            audio_file_path="crossing.m4b",
            media_type="audio/mp4",
        )
        db.add(track)
        tracks.append(track)
        words = [f"voyage{n}p{i}" for i in range(150 if n == gap else 450)]
        db.add(
            models.AudiobookSentence(
                chapter_id=page.id, sequence_order=0, html_element_id=f"s{n}", original_text=" ".join(words)
            )
        )
        spoken[n] = words + ["unrelated"] * 250 if n == gap and case == "mismatch" else words
    await db.commit()
    calls = []

    async def transcript(track, *_args):
        calls.append(track.sequence_order)
        if track.sequence_order == gap and case == "disconnect":
            raise httpx.RemoteProtocolError("Disconnected")
        if track.sequence_order == gap and case == "invalid":
            raise ValueError("No timestamped words")
        return transcription_providers.TranscriptResult(
            language="en", duration_ms=track.duration_ms, words=_words(spoken[track.sequence_order])
        )

    monkeypatch.setattr(audiobook_alignment, "imported_audiobook_dir", lambda *_args: tmp_path)
    monkeypatch.setattr(audiobook_alignment, "_track_transcript", transcript)
    if case == "disconnect":
        with pytest.raises(audiobook_alignment.TranscriptionInterrupted):
            await audiobook_alignment.process_alignment(edition.id, db)
        assert calls[-1] == gap
        return
    assert await audiobook_alignment.process_alignment(edition.id, db) == "aligned"
    verified = case in {"section", "subtitle"}
    assert (gap in calls) == (verified or case in {"mismatch", "invalid"})
    target = tracks[gap - 1]
    assert target.matched_chapter_id == (pages[gap - 1].id if verified else None)
    assert target.match_method == ("manual" if case == "manual" else "automatic")
    cues = list(await db.scalars(select(models.ImportedAudiobookCue).where(models.ImportedAudiobookCue.track_id == target.id)))
    assert len(cues) == int(verified)


@pytest.mark.asyncio
async def test_process_alignment_replaces_estimates_and_caches_transcript(db, tmp_path, monkeypatch):
    book = models.Book(
        title="Aligned Book",
        immutable_path="library/aligned-immutable.epub",
        current_path="library/aligned.epub",
    )
    settings = models.AudiobookSettings(
        transcription_provider="whisperx",
        transcription_base_url="http://whisper:8002",
        transcription_model="small",
        transcription_language="en",
    )
    db.add_all([book, settings])
    await db.flush()
    chapter = models.AudiobookChapter(
        book_id=book.id,
        chapter_number=1,
        stable_chapter_key="aligned-chapter",
        title="Chapter 1",
        content_file_name="text/chapter.xhtml",
        spine_order=0,
    )
    db.add(chapter)
    await db.flush()
    sentences = [
        models.AudiobookSentence(
            chapter_id=chapter.id,
            html_element_id=f"sentence-{index}",
            sequence_order=index,
            original_text=text,
        )
        for index, text in enumerate(("Hello brave new world.", "This timing is real."))
    ]
    db.add_all(sentences)
    edition = models.ImportedAudiobook(
        book_id=book.id,
        name="Human narration",
        status="aligning",
        alignment_method="estimated",
    )
    db.add(edition)
    await db.flush()
    track = models.ImportedAudiobookTrack(
        imported_audiobook_id=edition.id,
        matched_chapter_id=chapter.id,
        sequence_order=1,
        title="Chapter 1",
        audio_file_path="library/source.m4b",
        media_type="audio/mp4",
        source_start_ms=20_000,
        source_end_ms=25_000,
        duration_ms=5_000,
    )
    db.add(track)
    await db.flush()
    for index, sentence in enumerate(sentences):
        db.add(
            models.ImportedAudiobookCue(
                track_id=track.id,
                sentence_id=sentence.id,
                sequence_order=index,
                clip_begin_ms=20_000 + index * 2_500,
                clip_end_ms=22_500 + index * 2_500,
                confidence=0.25,
                method="estimated",
            )
        )
    await db.commit()

    edition_dir = tmp_path / "edition"
    monkeypatch.setattr(audiobook_alignment, "imported_audiobook_dir", lambda *_args: edition_dir)
    monkeypatch.setattr(audiobook_alignment, "relative_library_path", lambda path: str(path))

    async def fake_extract(_track, destination, *, window=None):
        assert window is None
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"flac")

    transcription_calls = []

    async def fake_transcribe(_settings, _path):
        transcription_calls.append(
            (
                _settings.transcription_language,
                _settings.transcription_base_url,
            )
        )
        return transcription_providers.TranscriptResult(
            language="en",
            duration_ms=5_000,
            words=_words(
                ["Hello", "brave", "new", "world", "This", "timing", "is", "real"],
                first_start=500,
            ),
        )

    monkeypatch.setattr(audiobook_alignment, "_extract_track_clip", fake_extract)
    monkeypatch.setattr(audiobook_alignment, "transcribe_file", fake_transcribe)

    await audiobook_alignment.process_alignment(edition.id, db)
    await db.refresh(edition)
    await db.refresh(track)
    cues = list(
        (
            await db.execute(
                select(models.ImportedAudiobookCue)
                .where(models.ImportedAudiobookCue.track_id == track.id)
                .order_by(models.ImportedAudiobookCue.sequence_order)
            )
        )
        .scalars()
        .all()
    )

    assert edition.status == "ready"
    assert edition.alignment_method == "transcribed"
    assert edition.alignment_error is None
    assert track.alignment_score > 0.8
    assert track.transcript_file_path.endswith("track-1.json.gz")
    assert cues[0].method == "transcribed"
    assert cues[0].clip_begin_ms == 20_000
    assert cues[-1].clip_end_ms == 25_000
    assert (edition_dir / "alignment" / "transcripts" / f"track-{track.id}.json.gz").is_file()
    assert transcription_calls == [("en", "http://whisper:8002")]

    edition.status = "aligning"
    await db.commit()

    await audiobook_alignment.process_alignment(edition.id, db)

    assert transcription_calls == [("en", "http://whisper:8002")]

    settings.transcription_language = "fr"
    edition.status = "aligning"
    await db.commit()

    await audiobook_alignment.process_alignment(edition.id, db)

    assert transcription_calls == [
        ("en", "http://whisper:8002"),
        ("fr", "http://whisper:8002"),
    ]

    settings.transcription_base_url = "http://replacement-whisper:8002/transcribe"
    edition.status = "aligning"
    await db.commit()

    await audiobook_alignment.process_alignment(edition.id, db)

    assert transcription_calls == [
        ("en", "http://whisper:8002"),
        ("fr", "http://whisper:8002"),
        ("fr", "http://replacement-whisper:8002/transcribe"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error, detail",
    [
        (RuntimeError("Whisper timed out"), "Whisper timed out"),
        (httpx.ConnectTimeout(""), "Transcription failed (ConnectTimeout)."),
        (httpx.RemoteProtocolError("Server disconnected"), "Server disconnected"),
        (httpx.ReadTimeout(""), "Transcription failed (ReadTimeout)."),
        (endpoint_pool.EndpointsUnreachable("transcription", httpx.ConnectTimeout(""), 60), None),
    ],
)
async def test_partial_whisper_failure_keeps_finished_tracks_as_hybrid(db, tmp_path, monkeypatch, error, detail, caplog):
    book = models.Book(
        title="Half Aligned",
        immutable_path="library/half-immutable.epub",
        current_path="library/half.epub",
    )
    db.add_all([book, models.AudiobookSettings(transcription_provider="whisperx", transcription_base_url="http://w:8002")])
    await db.flush()
    edition = models.ImportedAudiobook(
        book_id=book.id, name="Human narration", status="aligning", alignment_method="estimated"
    )
    db.add(edition)
    await db.flush()
    tracks = []
    for number, text in ((1, "Hello brave new world."), (2, "This timing is real.")):
        chapter = models.AudiobookChapter(
            book_id=book.id,
            chapter_number=number,
            stable_chapter_key=f"half-{number}",
            title=f"Chapter {number}",
            content_file_name=f"text/chapter-{number}.xhtml",
            spine_order=number,
        )
        db.add(chapter)
        await db.flush()
        db.add(
            models.AudiobookSentence(
                chapter_id=chapter.id, html_element_id=f"s-{number}", sequence_order=0, original_text=text
            )
        )
        track = models.ImportedAudiobookTrack(
            imported_audiobook_id=edition.id,
            matched_chapter_id=chapter.id,
            sequence_order=number,
            title=f"Chapter {number}",
            audio_file_path="library/source.m4b",
            media_type="audio/mp4",
            source_start_ms=(number - 1) * 5_000,
            source_end_ms=number * 5_000,
            duration_ms=5_000,
        )
        db.add(track)
        tracks.append(track)
    await db.commit()

    monkeypatch.setattr(audiobook_alignment, "imported_audiobook_dir", lambda *_args: tmp_path / "edition")
    monkeypatch.setattr(audiobook_alignment, "relative_library_path", lambda path: str(path))

    async def fake_extract(_track, destination, *, window=None):
        assert window is None
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"flac")

    calls = []

    async def fake_transcribe(_settings, _path):
        calls.append(_path)
        if len(calls) > 1:
            raise error
        return transcription_providers.TranscriptResult(
            language="en", duration_ms=5_000, words=_words(["Hello", "brave", "new", "world"], first_start=500)
        )

    monkeypatch.setattr(audiobook_alignment, "_extract_track_clip", fake_extract)
    monkeypatch.setattr(audiobook_alignment, "transcribe_file", fake_transcribe)

    if detail is None:
        with pytest.raises(endpoint_pool.EndpointsUnreachable):
            await audiobook_alignment.process_alignment(edition.id, db)
    elif isinstance(error, httpx.TransportError):
        with pytest.raises(audiobook_alignment.TranscriptionInterrupted) as interrupted:
            await audiobook_alignment.process_alignment(edition.id, db)
        assert str(interrupted.value) == detail
        assert interrupted.value.__cause__ is error
        assert not [r for r in caplog.records if r.name == audiobook_alignment.__name__ and r.levelname == "ERROR"]
    else:
        assert await audiobook_alignment.process_alignment(edition.id, db) == "failed"

    await db.refresh(edition)
    for track in tracks:
        await db.refresh(track)
    assert edition.status == "ready"
    assert edition.alignment_method == "hybrid"
    assert edition.alignment_error == detail
    if detail is None:
        assert edition.progress_detail == "Waiting for a transcription endpoint (ConnectTimeout)"
        assert not list(tmp_path.rglob("*.flac"))
        assert len(list(tmp_path.rglob("*.json.gz"))) == 1
    else:
        assert edition.progress_detail == "Whisper aligned 1 of 2 tracks; the rest keep estimated timing"
    assert tracks[0].alignment_score is not None
    assert tracks[1].alignment_score is None


@pytest.mark.asyncio
async def test_alignment_without_a_provider_leaves_a_blocked_edition_blocked(db):
    """An align job queued before a rematch hit match review must not mark the edition ready."""
    book = models.Book(title="Blocked", immutable_path="library/b-immutable.epub", current_path="library/b.epub")
    db.add(book)
    await db.flush()
    review = "Chapter matching needs review: Chapter 2 has no narration."
    edition = models.ImportedAudiobook(
        book_id=book.id,
        name="Human narration",
        status="error",
        alignment_method="estimated",
        error=review,
        progress_detail="Chapter matching blocked; review required",
    )
    db.add(edition)
    await db.commit()

    assert await audiobook_alignment.process_alignment(edition.id, db) == "not_configured"

    await db.refresh(edition)
    assert edition.status == "error"
    assert edition.error == review
    assert edition.alignment_error is None
    assert edition.progress_detail == "Chapter matching blocked; review required"


@pytest.mark.asyncio
async def test_alignment_without_a_provider_returns_a_review_edition_to_ready(db):
    """An edition that needs match review must not stay aligning or report a Whisper problem."""
    book = models.Book(title="Review", immutable_path="library/r-immutable.epub", current_path="library/r.epub")
    db.add(book)
    await db.flush()
    review = f"{MATCH_REVIEW_PREFIX} Chapter 2 has no narration."
    edition = models.ImportedAudiobook(
        book_id=book.id,
        name="Human narration",
        status="aligning",
        alignment_method="estimated",
        match_review_reason=review,
        progress_detail="Queued for Whisper",
    )
    db.add(edition)
    await db.commit()

    assert await audiobook_alignment.process_alignment(edition.id, db) == "not_configured"

    await db.refresh(edition)
    assert edition.status == "ready"
    assert edition.match_review_reason == review
    assert edition.alignment_error is None
    assert edition.progress_detail == MATCH_REVIEW_PROGRESS
