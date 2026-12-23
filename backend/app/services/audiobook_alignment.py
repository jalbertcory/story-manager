"""Transcribe imported narration and align timestamped words to EPUB sentences."""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import math
import re
import shutil
import unicodedata
from collections import Counter
from dataclasses import asdict, dataclass, replace
from difflib import SequenceMatcher
from pathlib import Path
from collections.abc import Iterator, Mapping
from typing import Literal

import httpx
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import crud
from ..config import LIBRARY_PATH
from ..lifecycle import (
    ALIGNMENT_METHOD,
    IMPORTED_AUDIOBOOK,
    AlignmentMethod,
    ImportedAudiobookStatus,
    transition_state,
)
from ..models import (
    AudiobookChapter,
    AudiobookSentence,
    ImportedAudiobook,
    ImportedAudiobookCue,
    ImportedAudiobookTrack,
)
from .subprocesses import communicate_bounded
from .audiobook_chapter_titles import chapter_identity, normalized_title, numbered_title
from .audiobook_import import imported_audiobook_dir, relative_library_path, sentences_for_logical_chapter
from .endpoint_pool import EndpointsCoolingDown, EndpointsUnreachable, ProviderSettings, configured_endpoints
from .audiobook_match_validation import (
    MATCH_REVIEW_PROGRESS,
    MIN_TRANSCRIPT_MATCH,
    MatchValidationError,
    narrated_chapters,
    require_safe_matches,
)
from .transcription_providers import (
    TranscriptResult,
    TranscriptWord,
    transcribe_file,
    transcription_provider_name,
    transcription_unavailable,
)

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:'[a-z0-9]+)?", re.IGNORECASE)
_NUMBER_ALIASES = {
    "zero": "0",
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
    "ten": "10",
    "eleven": "11",
    "twelve": "12",
    "thirteen": "13",
    "fourteen": "14",
    "fifteen": "15",
    "sixteen": "16",
    "seventeen": "17",
    "eighteen": "18",
    "nineteen": "19",
    "twenty": "20",
}
_MAX_FUZZY_GAP_CELLS = 250_000
_MIN_TRANSCRIPT_TOKENS_FOR_COVERAGE = 20
_CLOSING_SECTIONS = {"postscript", "bloopers", "extras"}
_CLOSING_ANNOUNCEMENT = re.compile(
    r"(?:the end )?(?:"
    r"(?:this is (?:[a-z]+ ){1,4})?we hope (?:you(?: have)?|you've) enjoyed (?:the |this |our )(?:free )?"
    r"(?:preview|sample|audiobook|recording|presentation|production)"
    r"|(?:you have|you've) been listening to"
    r"|this has been an? (?:\w+ ){0,3}audio production of"
    r"|(?:\w+ ){1,9}by (?:[a-z]+ ){1,4}copyright (?:19|20)\d{2} by"
    r"|(?:copyright )?(?:19|20)\d{2} by (?:[a-z]+ ){1,6}all rights reserved"
    r"|(?:this book is over but the story continues )?keep listening after the credits"
    r")\b"
)


@dataclass(frozen=True)
class AlignedCue:
    sentence_id: int
    sequence_order: int
    clip_begin_ms: int
    clip_end_ms: int
    confidence: float
    method: str


@dataclass(frozen=True)
class AlignmentResult:
    cues: list[AlignedCue]
    score: float
    matched_token_count: int
    canonical_token_count: int
    matched_transcript_token_count: int
    transcript_token_count: int
    # Inclusive transcript word indices for each sentence before interpolation.
    word_spans: list[tuple[int, int] | None]
    first_matched_ms: int | None
    last_matched_ms: int | None


@dataclass(frozen=True)
class _CanonicalToken:
    normalized: str
    sentence_index: int
    isolated_capital: bool = False


@dataclass(frozen=True)
class _TranscriptToken:
    normalized: str
    word_index: int


def _normalized_tokens(text: str) -> list[str]:
    value = unicodedata.normalize("NFKC", text).casefold()
    value = value.replace("’", "'").replace("‘", "'")
    return [_NUMBER_ALIASES.get(token, token) for token in _TOKEN_RE.findall(value)]


def _token_similarity(left: str, right: str) -> float:
    if left == right:
        return 1.0
    return SequenceMatcher(None, left, right, autojunk=False).ratio()


def _fuzzy_gap_matches(
    canonical: list[_CanonicalToken],
    transcript: list[_TranscriptToken],
    canonical_offset: int,
    transcript_offset: int,
) -> dict[int, tuple[int, float]]:
    """Globally align one unmatched gap and return credible substitutions."""
    m, n = len(canonical), len(transcript)
    if not m or not n or m * n > _MAX_FUZZY_GAP_CELLS:
        return {}

    gap_penalty = -1.15
    prior = [index * gap_penalty for index in range(n + 1)]
    two_back = prior
    trace = [bytearray(n + 1) for _ in range(m + 1)]
    for column in range(1, n + 1):
        trace[0][column] = 2  # left
    for row in range(1, m + 1):
        trace[row][0] = 1  # up
        current = [row * gap_penalty] + [0.0] * n
        # EPUB small caps can put the initial in its own span. Only
        # consume both spans when their exact joined word was spoken here.
        joined = None
        if row > 1 and canonical[row - 2].isolated_capital:
            first, rest = canonical[row - 2], canonical[row - 1]
            if first.sentence_index + 1 == rest.sentence_index:
                joined = first.normalized + rest.normalized
        for column in range(1, n + 1):
            similarity = _token_similarity(
                canonical[row - 1].normalized,
                transcript[column - 1].normalized,
            )
            diagonal_score = 2.5 if similarity == 1 else (2.0 * similarity - 1.25)
            diagonal = prior[column - 1] + diagonal_score
            up = prior[column] + gap_penalty
            left = current[column - 1] + gap_penalty
            best = max(diagonal, up, left)
            current[column] = best
            trace[row][column] = 0 if best == diagonal else (1 if best == up else 2)
            if joined == transcript[column - 1].normalized and two_back[column - 1] + 2.5 > best:
                current[column] = two_back[column - 1] + 2.5
                trace[row][column] = 3
        two_back, prior = prior, current

    matches = {}
    row, column = m, n
    while row or column:
        direction = trace[row][column]
        if direction == 3:
            for index in (row - 2, row - 1):
                matches[canonical_offset + index] = (transcript_offset + column - 1, 1.0)
            row -= 2
            column -= 1
        elif row and column and direction == 0:
            similarity = _token_similarity(
                canonical[row - 1].normalized,
                transcript[column - 1].normalized,
            )
            if similarity >= 0.58:
                matches[canonical_offset + row - 1] = (
                    transcript_offset + column - 1,
                    similarity,
                )
            row -= 1
            column -= 1
        elif row and (not column or direction == 1):
            row -= 1
        else:
            column -= 1
    return matches


def _token_matches(
    canonical: list[_CanonicalToken],
    transcript: list[_TranscriptToken],
) -> dict[int, tuple[int, float]]:
    canonical_values = [token.normalized for token in canonical]
    transcript_values = [token.normalized for token in transcript]
    blocks = SequenceMatcher(
        None,
        canonical_values,
        transcript_values,
        autojunk=False,
    ).get_matching_blocks()
    matches = {}
    prior_canonical = 0
    prior_transcript = 0
    for block in blocks:
        canonical_gap = canonical[slice(prior_canonical, block.a)]
        transcript_gap = transcript[slice(prior_transcript, block.b)]
        matches.update(
            _fuzzy_gap_matches(
                canonical_gap,
                transcript_gap,
                prior_canonical,
                prior_transcript,
            )
        )
        for offset in range(block.size):
            matches[block.a + offset] = (block.b + offset, 1.0)
        prior_canonical = block.a + block.size
        prior_transcript = block.b + block.size
    return matches


def _sentence_weight(text: str) -> int:
    return max(1, len(re.sub(r"\s+", "", text))) + 10


def _interpolate_boundaries(
    boundaries: list[int | None],
    sentence_texts: list[str],
    duration_ms: int,
) -> list[int]:
    """Fill ungrounded sentence boundaries while preserving timestamp anchors."""
    interval_count = len(boundaries) - 1
    if duration_ms < interval_count:
        raise ValueError("Audio track is too short for ordered sentence timestamps.")
    clean: list[int | None] = [None] * len(boundaries)
    clean[0] = 0
    last = 0
    for index in range(1, len(boundaries) - 1):
        candidate = boundaries[index]
        if candidate is not None:
            candidate = max(1, min(duration_ms - 1, candidate))
            if candidate > last:
                clean[index] = candidate
                last = candidate
    clean[-1] = duration_ms

    anchors = [index for index, value in enumerate(clean) if value is not None]
    for left_index, right_index in zip(anchors, anchors[1:], strict=False):
        left_value = clean[left_index]
        right_value = clean[right_index]
        assert left_value is not None and right_value is not None
        if right_index == left_index + 1:
            continue
        weights = [_sentence_weight(sentence_texts[index]) for index in range(left_index, right_index)]
        total = sum(weights)
        cumulative = 0
        for boundary_index, weight in zip(range(left_index + 1, right_index), weights, strict=False):
            cumulative += weight
            clean[boundary_index] = left_value + round((right_value - left_value) * cumulative / total)

    result: list[int] = []
    for index, value in enumerate(clean):
        assert value is not None
        # Interpolation can round adjacent boundaries to the same millisecond.
        # Reserve space for every remaining cue instead of extending cue ends
        # independently, which would overlap the next cue or exceed the track.
        earliest = result[-1] + 1 if result else 0
        latest = duration_ms - (interval_count - index)
        result.append(max(earliest, min(value, latest)))
    return result


def align_transcript_to_sentences(
    sentences: list[tuple[int, str]],
    transcript_words: list[TranscriptWord],
    duration_ms: int,
    source_start_ms: int = 0,
) -> AlignmentResult:
    """Align ASR words to canonical sentence text in reading order."""
    canonical: list[_CanonicalToken] = []
    sentence_token_indices: list[list[int]] = [[] for _ in sentences]
    for sentence_index, (_sentence_id, text) in enumerate(sentences):
        initial = len(text) == 1 and text.isupper()
        for normalized in _normalized_tokens(text):
            sentence_token_indices[sentence_index].append(len(canonical))
            canonical.append(_CanonicalToken(normalized, sentence_index, initial))

    transcript = []
    for word_index, word in enumerate(transcript_words):
        for normalized in _normalized_tokens(word.text):
            transcript.append(_TranscriptToken(normalized=normalized, word_index=word_index))

    matches = _token_matches(canonical, transcript)
    sentence_word_indices: list[list[int]] = [[] for _ in sentences]
    sentence_similarities: list[list[float]] = [[] for _ in sentences]
    for canonical_index, (transcript_index, similarity) in matches.items():
        sentence_index = canonical[canonical_index].sentence_index
        sentence_word_indices[sentence_index].append(transcript[transcript_index].word_index)
        sentence_similarities[sentence_index].append(similarity)

    word_spans: list[tuple[int, int] | None] = []
    starts: list[int | None] = []
    ends: list[int | None] = []
    confidences = []
    methods = []
    for token_indices, word_indices, similarities in zip(
        sentence_token_indices,
        sentence_word_indices,
        sentence_similarities,
        strict=True,
    ):
        unique_words = sorted(set(word_indices))
        word_spans.append((unique_words[0], unique_words[-1]) if unique_words else None)
        starts.append(transcript_words[unique_words[0]].start_ms if unique_words else None)
        ends.append(transcript_words[unique_words[-1]].end_ms if unique_words else None)
        coverage = len(similarities) / max(1, len(token_indices))
        asr_score = sum(transcript_words[index].score for index in unique_words) / len(unique_words) if unique_words else 0.0
        similarity_score = sum(similarities) / len(similarities) if similarities else 0.0
        confidence = coverage * (0.7 * similarity_score + 0.3 * asr_score)
        confidences.append(max(0.0, min(1.0, confidence)))
        methods.append("transcribed" if coverage >= 0.6 else ("hybrid" if unique_words else "estimated"))

    raw_boundaries: list[int | None] = [0]
    for index in range(len(sentences) - 1):
        left = ends[index]
        right = starts[index + 1]
        if left is not None and right is not None:
            raw_boundaries.append(round((left + right) / 2))
        else:
            raw_boundaries.append(left if left is not None else right)
    raw_boundaries.append(duration_ms)
    boundaries = _interpolate_boundaries(
        raw_boundaries,
        [text for _sentence_id, text in sentences],
        duration_ms,
    )

    cues = [
        AlignedCue(
            sentence_id=sentence_id,
            sequence_order=index,
            clip_begin_ms=source_start_ms + boundaries[index],
            clip_end_ms=source_start_ms + boundaries[index + 1],
            confidence=confidences[index],
            method=methods[index],
        )
        for index, (sentence_id, _text) in enumerate(sentences)
    ]
    score = sum(
        len(indices) * confidence for indices, confidence in zip(sentence_token_indices, confidences, strict=True)
    ) / max(1, len(canonical))
    matched_transcript_indices = sorted({transcript_index for transcript_index, _similarity in matches.values()})
    matched_word_indices = [transcript[index].word_index for index in matched_transcript_indices]
    return AlignmentResult(
        cues=cues,
        score=score,
        matched_token_count=len(matches),
        canonical_token_count=len(canonical),
        matched_transcript_token_count=len(matched_transcript_indices),
        transcript_token_count=len(transcript),
        word_spans=word_spans,
        first_matched_ms=(transcript_words[matched_word_indices[0]].start_ms if matched_word_indices else None),
        last_matched_ms=(transcript_words[matched_word_indices[-1]].end_ms if matched_word_indices else None),
    )


def _transcript_coverage(result: AlignmentResult) -> float:
    return result.matched_transcript_token_count / max(1, result.transcript_token_count)


def _track_score(result: AlignmentResult) -> float:
    """Check both directions after trying any intervening text pages.

    Every printed word may be present while most of the recording has no
    corresponding text. A high text score alone would stretch the last cue
    across that extra scene. Short announcements have too few words for a
    reliable transcript coverage estimate.
    """
    if result.transcript_token_count < _MIN_TRANSCRIPT_TOKENS_FOR_COVERAGE:
        return result.score
    return min(result.score, _transcript_coverage(result))


def _spoken_ending_matches(sentences: list[tuple[int, str]], words: list[TranscriptWord], index: int) -> bool:
    """Check the word before a closing announcement, sometimes a book title."""
    last = _normalized_tokens(sentences[-1][1])
    if not last:
        return False
    if _normalized_tokens(words[index - 1].text)[-1:] == last[-1:]:
        return True
    # A compound title can be split or slightly misspelled by ASR.
    # In that case also require the preceding three words in order.
    start = max(0, index - 6)
    heard = [token for word in words[start:index] for token in _normalized_tokens(word.text)]
    printed = _normalized_tokens(" ".join(text for _, text in sentences[-4:]))
    if len(printed) < 4 or len(heard) < 4 or len(last[-1]) < 6:
        return False
    context = printed[-4:-1]
    return (heard[-5:-2] == context and "".join(heard[-2:]) == last[-1]) or (
        heard[-4:-1] == context and _token_similarity(heard[-1], last[-1]) >= 0.85
    )


def _align_before_closing_announcement(
    sentences: list[tuple[int, str]], words: list[TranscriptWord], duration_ms: int, source_start_ms: int
) -> AlignmentResult | None:
    """Keep closing credits and publisher previews outside the last text cue."""
    if not sentences:
        return None
    for index in range(_MIN_TRANSCRIPT_TOKENS_FOR_COVERAGE, len(words)):
        end = words[index - 1].end_ms
        if words[index].start_ms - end < 1_000 or not len(sentences) <= end < duration_ms:
            continue
        stop = index + 18
        phrase = " ".join(token for word in words[index:stop] for token in _normalized_tokens(word.text))
        if not _CLOSING_ANNOUNCEMENT.match(phrase) or not _spoken_ending_matches(sentences, words, index):
            continue
        # An announcement within the story must never truncate a chapter.
        # Require the full printed ending to line up right before the pause.
        candidate = align_transcript_to_sentences(sentences, words[:index], end, source_start_ms)
        if _track_score(candidate) >= 0.8 and candidate.cues[-1].method == "transcribed" and candidate.last_matched_ms == end:
            return candidate
        break
    return None


def _continuation_improves_alignment(
    current: AlignmentResult,
    candidate: AlignmentResult,
    duration_ms: int,
) -> bool:
    """Accept more canonical text only when it explains a material transcript tail."""
    if current.transcript_token_count < _MIN_TRANSCRIPT_TOKENS_FOR_COVERAGE or _transcript_coverage(current) >= 0.75:
        return False
    coverage_gain = _transcript_coverage(candidate) - _transcript_coverage(current)
    current_tail = current.last_matched_ms or 0
    candidate_tail = candidate.last_matched_ms or 0
    tail_gain = (candidate_tail - current_tail) / max(1, duration_ms)
    return candidate.score >= 0.35 and (coverage_gain >= 0.08 or tail_gain >= 0.10)


def _printed_start_matches(sentences: list[AudiobookSentence], words: list[TranscriptWord]) -> bool:
    """Confirm the opening eight words, allowing ASR to split one compound."""
    printed = _normalized_tokens(" ".join(s.original_text for s in sentences))[:8]
    spoken = _normalized_tokens(" ".join(w.text for w in words))[:9]
    if len(printed) != 8:
        return False
    if spoken[:8] == printed:
        return True
    if len(spoken) == 9:
        for i in range(8):
            after = i + 2
            if spoken[:i] + ["".join(spoken[i:after])] + spoken[after:] == printed:
                return True
    return False


def _verified_before_bonus(result: AlignmentResult, words: list[TranscriptWord]) -> bool:
    """Check the narrated book up to its final word without rescoring the whole recording."""
    span = result.word_spans[-1]
    if span is None or result.score < 0.9 or _transcript_coverage(result) < MIN_TRANSCRIPT_MATCH:
        return False
    stop = span[1] + 1
    if stop >= len(words) or words[stop].start_ms - words[stop - 1].end_ms < 3_000:
        return False
    spoken = sum(len(_normalized_tokens(w.text)) for w in words[:stop])
    return result.matched_transcript_token_count >= max(50, 0.9 * spoken)


def _cues_for_printed_text(
    result: AlignmentResult,
    sentences: list[AudiobookSentence],
    words: list[TranscriptWord],
    source_start_ms: int,
    *,
    final_track: bool = False,
) -> list[AlignedCue]:
    """Leave long spoken inserts unhighlighted without changing the coverage score.

    Narrators sometimes describe an illustration or read a chart. Require
    a pause and a verified text match at each printed edge of the insert.
    Never cut across an uncertain sentence or through the middle of one.
    """
    if not words or not result.cues:
        return result.cues
    # A long audio-only scene after the printed ending can lower transcript
    # coverage even when the preceding story matches almost word for word.
    # In that case only the very last highlight can change.
    ending_only = _track_score(result) < 0.8
    if ending_only and not (final_track and _verified_before_bonus(result, words)):
        return result.cues
    cues = result.cues.copy()
    first_boundary = len(cues) if ending_only else 0
    for i in range(first_boundary, len(cues) + 1):
        left = result.word_spans[i - 1] if i else None
        right = result.word_spans[i] if i < len(cues) else None
        if (i > 0 and left is None) or (i < len(cues) and right is None):
            continue
        # The candidate insert occupies words[begin:stop]. At the start
        # or end of the recording there is only one adjacent highlight.
        begin = left[1] + 1 if left else 0
        stop = right[0] if right else len(words)
        if stop - begin < 30:
            continue
        left_end_ms = words[begin - 1].end_ms if left else words[0].start_ms
        right_start_ms = words[stop].start_ms if right else words[-1].end_ms
        # Maps and illustrations at the edges can take less than half a
        # minute. Keep the longer pauses and duration for internal inserts.
        internal = left is not None and right is not None
        pause_ms = 1_500 if internal else 1_000
        if right_start_ms - left_end_ms < (30_000 if internal else 25_000):
            continue
        if left:
            previous = cues[i - 1]
            if (
                previous.method != "transcribed"
                or previous.confidence < 0.8
                or words[begin].start_ms - left_end_ms < pause_ms
                or not previous.clip_begin_ms < source_start_ms + left_end_ms < previous.clip_end_ms
            ):
                continue
            sentence_start = max(0, i - 8)
            word_start = max(0, begin - 16)
            printed = _normalized_tokens(" ".join(s.original_text for s in sentences[sentence_start:i]))[-8:]
            spoken = _normalized_tokens(" ".join(w.text for w in words[word_start:begin]))[-8:]
            if len(printed) != 8 or spoken != printed:
                continue
        if right:
            following = cues[i]
            sentence_stop = i + 8
            word_stop = stop + 16
            if (
                following.method != "transcribed"
                or following.confidence < 0.8
                or right_start_ms - words[stop - 1].end_ms < pause_ms
                or not following.clip_begin_ms < source_start_ms + right_start_ms < following.clip_end_ms
                or not _printed_start_matches(sentences[i:sentence_stop], words[stop:word_stop])
            ):
                continue
        if left:
            cues[i - 1] = replace(cues[i - 1], clip_end_ms=source_start_ms + left_end_ms)
        if right:
            cues[i] = replace(cues[i], clip_begin_ms=source_start_ms + right_start_ms)
    return cues


@dataclass(frozen=True)
class _SpeechGap:
    first: int  # First sentence with missing speech
    stop: int  # First sentence after the gap in word timestamps
    left_word: int
    right_word: int
    needs_wider_context: bool = False


def _speech_gaps(
    result: AlignmentResult, sentences: list[AudiobookSentence], words: list[TranscriptWord]
) -> Iterator[_SpeechGap]:
    """Find a burst of implausibly short estimates followed by a long gap in ASR timestamps.

    WhisperX can drop a passage, timestamp the following line in its place,
    then jump forward. A pause alone or skipped print alone is insufficient.
    """
    if _track_score(result) < 0.8:
        return
    spans = result.word_spans
    previous_stop = 0
    for first in range(1, len(spans)):
        left = spans[first - 1]
        if first <= previous_stop or left is None or spans[first] is not None or result.cues[first - 1].confidence < 0.8:
            continue
        following = first
        while following < len(spans) and spans[following] is None:
            following += 1
        if following == len(spans):
            break
        tokens = sum(len(_normalized_tokens(s.original_text)) for s in sentences[first:following])
        elapsed = result.cues[following].clip_begin_ms - result.cues[first].clip_begin_ms
        if tokens < 20 or elapsed >= tokens * 100:
            continue
        start = words[left[1]].end_ms
        for stop in range(following + 1, len(spans)):
            right = spans[stop]
            if right is None or right[0] <= left[1]:
                continue
            end = words[right[0]].start_ms
            if end - start > 45_000:
                break
            if end - words[right[0] - 1].end_ms < 10_000:
                continue
            if result.cues[stop].confidence >= 0.8:
                # A short passage may need an additional sentence to verify
                # 50 words. Skip the narrow clip when it cannot suffice.
                nearby = sentences[slice(first - 1, stop + 1)]
                count = sum(len(_normalized_tokens(s.original_text)) for s in nearby)
                yield _SpeechGap(first, stop, left[1], right[0], needs_wider_context=count < 50)
                previous_stop = stop
            break


def _same_speech_context(original: list[TranscriptWord], retry: list[TranscriptWord]) -> bool:
    """Require four distinct words at the same positions, allowing minor ASR timing changes."""
    matched = set()
    for word in original:
        tokens = tuple(_normalized_tokens(word.text))
        if tokens and any(
            abs(other.start_ms - word.start_ms) <= 250 and tuple(_normalized_tokens(other.text)) == tokens for other in retry
        ):
            matched.add(tokens)
    return len(matched) >= 4


def _gap_windows(gap: _SpeechGap, words: list[TranscriptWord], duration_ms: int) -> Iterator[tuple[int, int]]:
    """Fit a short passage into one 30-second Whisper window when possible."""
    left = words[gap.left_word].end_ms
    right = words[gap.right_word].start_ms
    padding = min(3_000, (30_000 - (right - left)) // 2)
    if padding >= 1_500 and duration_ms > 30_000 and not gap.needs_wider_context:
        yield max(0, left - padding), min(duration_ms, right + padding)
    # Longer gaps and clipped or unrecognizable neighboring words need more context.
    if left > 15_000 or right + 15_000 < duration_ms:
        yield max(0, left - 15_000), min(duration_ms, right + 15_000)


def _matching_gap_edges(gap: _SpeechGap, words: list[TranscriptWord], retry: list[TranscriptWord]) -> bool:
    before = words[slice(max(0, gap.left_word - 5), gap.left_word + 1)]
    after = words[slice(gap.right_word, gap.right_word + 6)]
    return _same_speech_context(before, retry) and _same_speech_context(after, retry)


def _exact_passage_with_neighbors(
    gap: _SpeechGap, sentences: list[AudiobookSentence], retry: list[TranscriptWord], left: int, right: int
) -> bool:
    """Require 50 consecutive printed words including both adjacent sentences."""
    before = _normalized_tokens(" ".join(w.text for w in retry if w.start_ms + w.end_ms <= 2 * left))
    middle = _normalized_tokens(" ".join(w.text for w in retry if 2 * left < w.start_ms + w.end_ms < 2 * right))
    after = _normalized_tokens(" ".join(w.text for w in retry if w.start_ms + w.end_ms >= 2 * right))
    text = " ".join(s.original_text for s in sentences[slice(gap.first, gap.stop)])
    printed = _normalized_tokens(text)
    if middle != printed:
        # A progress count like 0/1 can be read as "zero of one".
        # The spoken "of" must not count toward the printed word minimum.
        spoken = re.sub(r"(?<![\w/])(\d+)/(\d+)(?![\w/])", r"\1 of \2", text)
        if middle != _normalized_tokens(spoken):
            return False
    preceding = _normalized_tokens(sentences[gap.first - 1].original_text)
    following = _normalized_tokens(sentences[gap.stop].original_text)
    first = len(before) - len(preceding)
    if not preceding or not following or before[first:] != preceding or after[: len(following)] != following:
        return False
    count = len(preceding) + len(printed) + len(following)
    if count >= 50:
        return True
    # Count one additional sentence only if it also matches in full.
    if gap.first >= 2:
        prior = _normalized_tokens(sentences[gap.first - 2].original_text)
        if count + len(prior) >= 50 and before[slice(first - len(prior), first)] == prior:
            return True
    if gap.stop + 1 < len(sentences):
        later = _normalized_tokens(sentences[gap.stop + 1].original_text)
        if count + len(later) >= 50 and after[slice(len(following), len(following) + len(later))] == later:
            return True
    return False


def _refine_gap(
    gap: _SpeechGap,
    cues: list[AlignedCue],
    sentences: list[AudiobookSentence],
    words: list[TranscriptWord],
    retry: list[TranscriptWord],
    offset_ms: int,
) -> None:
    """Update only the affected highlights. Keep the full transcript and its coverage score."""
    left = words[gap.left_word].end_ms
    right = words[gap.right_word].start_ms
    if cues[gap.first].clip_begin_ms != offset_ms + left or cues[gap.stop].clip_end_ms <= offset_ms + right:
        return
    if any(cues[i].clip_end_ms != cues[i + 1].clip_begin_ms for i in range(gap.first, gap.stop)):
        # A verified insert already left part of this passage unhighlighted.
        return
    # Keep words whose midpoint falls inside the two confirmed boundaries.
    middle = [
        replace(w, start_ms=max(0, w.start_ms - left), end_ms=min(right, w.end_ms) - left)
        for w in retry
        if 2 * left < w.start_ms + w.end_ms < 2 * right
    ]
    if len(middle) < 20 or middle[-1].end_ms - middle[0].start_ms < (right - left) / 2:
        return
    if any(b.start_ms - a.end_ms >= 8_000 for a, b in zip(middle, middle[1:], strict=False)):
        return
    passage = slice(gap.first, gap.stop)
    text = [(s.id, s.original_text) for s in sentences[passage]]
    check = align_transcript_to_sentences(text, middle, right - left, offset_ms + left)
    if _track_score(check) < 0.8:
        return
    if check.matched_transcript_token_count < 50 and not _exact_passage_with_neighbors(gap, sentences, retry, left, right):
        return
    recovered = 0
    replacement = []
    for old, new, (_, line) in zip(cues[passage], check.cues, text, strict=True):
        if old.method == "transcribed" and new.method != "transcribed":
            return
        if old.method == "hybrid" and new.method == "estimated":
            return
        if old.method == "estimated" and new.method == "transcribed":
            recovered += len(_normalized_tokens(line))
        replacement.append(replace(new, sequence_order=old.sequence_order))
    if recovered < 20:
        return
    cues[passage] = replacement
    cues[gap.stop] = replace(cues[gap.stop], clip_begin_ms=offset_ms + right)


def _closing_section_matches(previous: AlignmentResult, result: AlignmentResult, sentences: list[AudiobookSentence]) -> bool:
    """The extra section itself must be spoken, even when most of the track already fits."""
    if (
        _track_score(result) < 0.8
        or _transcript_coverage(result) - _transcript_coverage(previous) < 0.08
        or result.cues[-1].method != "transcribed"
    ):
        return False
    start = len(result.cues) - len(sentences)
    tail = result.cues[start:]
    counts = [len(_normalized_tokens(sentence.original_text)) for sentence in sentences]
    total = sum(counts)
    return total >= 20 and sum(cue.confidence * n for cue, n in zip(tail, counts, strict=True)) >= 0.8 * total


def _resolve_library_path(relative_path: str | None) -> Path | None:
    if not relative_path:
        return None
    path = (LIBRARY_PATH.parent / relative_path).resolve()
    return path if path.is_relative_to(LIBRARY_PATH.resolve()) else None


async def _extract_track_clip(
    track: ImportedAudiobookTrack, destination: Path, *, window: tuple[int, int] | None = None
) -> None:
    source = _resolve_library_path(track.audio_file_path)
    if source is None or not source.is_file():
        raise ValueError(f"Audio source for track {track.title!r} is missing.")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required to prepare audiobook transcription clips.")
    start, stop = window or (0, track.duration_ms)
    if not 0 <= start < stop <= track.duration_ms:
        raise ValueError("Transcription interval is outside the audio track.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    process = await asyncio.create_subprocess_exec(
        ffmpeg,
        "-v",
        "error",
        "-ss",
        f"{(track.source_start_ms + start) / 1000:.3f}",
        "-i",
        str(source),
        "-t",
        f"{(stop - start) / 1000:.3f}",
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-compression_level",
        "8",
        "-y",
        str(destination),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _stdout, stderr = await communicate_bounded(process, description=f"ffmpeg transcription clip for {track.title!r}")
    if process.returncode:
        message = stderr.decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"Could not prepare {track.title!r} for transcription: {message}")


def _normalized_cache_language(language: str | None) -> str | None:
    value = (language or "").strip().casefold()
    return None if not value or value == "auto" else value


def _normalized_service_root(base_url: str | None) -> str | None:
    value = (base_url or "").strip().rstrip("/")
    if value.endswith("/transcribe"):
        value = value[: -len("/transcribe")]
    return value or None


def _transcript_cache_matches(
    payload: Mapping[str, object],
    provider: str,
    model: str | None,
    language: str | None,
    service_root: str | None,
) -> bool:
    return (
        payload.get("provider") == provider
        and payload.get("model") == model
        and payload.get("request_language") == _normalized_cache_language(language)
        and payload.get("service_root") == _normalized_service_root(service_root)
        and isinstance(payload.get("words"), list)
    )


def _read_transcript_cache(
    path: Path,
    provider: str,
    model: str | None,
    language: str | None,
    service_root: str | None,
) -> TranscriptResult | None:
    if not path.is_file():
        return None
    try:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not _transcript_cache_matches(payload, provider, model, language, service_root):
            return None
        return TranscriptResult(
            language=payload.get("language"),
            duration_ms=int(payload["duration_ms"]),
            words=[TranscriptWord(**word) for word in payload["words"]],
        )
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        logger.warning("Ignoring invalid audiobook transcript cache at %s.", path)
        return None


def _write_transcript_cache(
    path: Path,
    result: TranscriptResult,
    provider: str,
    model: str | None,
    language: str | None,
    service_root: str | None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "provider": provider,
        "model": model,
        "request_language": _normalized_cache_language(language),
        "service_root": _normalized_service_root(service_root),
        "language": result.language,
        "duration_ms": result.duration_ms,
        "words": [asdict(word) for word in result.words],
    }
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)


def _transcription_cache_config(settings: ProviderSettings) -> tuple[str, str | None, str | None, str | None]:
    """Fingerprint the whole ordered pool because any endpoint may do the work."""
    if settings.transcription_endpoints is None:
        return (
            transcription_provider_name(settings),
            settings.transcription_model,
            settings.transcription_language,
            settings.transcription_base_url,
        )
    signature = json.dumps(
        [
            {
                "provider": endpoint.provider,
                "base_url": endpoint.base_url,
                "model": endpoint.model,
                "language": endpoint.language,
            }
            for endpoint in configured_endpoints(settings, "transcription")
        ],
        sort_keys=True,
        separators=(",", ":"),
    )
    return "endpoint-pool", signature, None, None


async def _sentences_for_track(
    track: ImportedAudiobookTrack, db: AsyncSession, *, split: bool = False
) -> list[AudiobookSentence]:
    if track.matched_chapter_id is None:
        return []
    if split:
        # Validation established that these tracks have separate ordered
        # sentence ranges. Aligning both against the whole chapter loses them.
        rows = await db.scalars(
            select(AudiobookSentence)
            .join(ImportedAudiobookCue, ImportedAudiobookCue.sentence_id == AudiobookSentence.id)
            .where(ImportedAudiobookCue.track_id == track.id)
            .order_by(ImportedAudiobookCue.sequence_order)
        )
        return list(rows)
    return await sentences_for_logical_chapter(track.matched_chapter_id, db)


async def _continuation_sentence_batches(
    track: ImportedAudiobookTrack,
    next_chapter_id: int | None,
    db: AsyncSession,
    *,
    check_closing_section: bool = False,
) -> list[list[AudiobookSentence]]:
    """Return intervening text, or a labeled closing section for the final recording."""
    if track.matched_chapter_id is None or (next_chapter_id is None and not check_closing_section):
        return []
    primary = await db.get(AudiobookChapter, track.matched_chapter_id)
    if primary is None or primary.spine_order is None:
        return []

    current_group_filter = [AudiobookChapter.id == primary.id]
    if primary.logical_chapter_key:
        current_group_filter = [
            AudiobookChapter.book_id == primary.book_id,
            AudiobookChapter.logical_chapter_key == primary.logical_chapter_key,
        ]
    current_end = await db.scalar(
        select(AudiobookChapter.spine_order)
        .where(*current_group_filter)
        .order_by(AudiobookChapter.spine_order.desc())
        .limit(1)
    )
    if current_end is None:
        return []
    pages = (
        select(AudiobookChapter)
        .where(AudiobookChapter.book_id == primary.book_id, AudiobookChapter.spine_order > current_end)
        .order_by(AudiobookChapter.spine_order)
    )
    if next_chapter_id is None:
        # Some publishers insert a link to the sequel before the extras.
        # Never skip intervening story pages or include the link in the cues.
        closing = list(await db.scalars(pages.limit(2)))
        if not closing:
            return []
        page = closing[0]
        if (
            normalized_title(page.title) == "sequel page"
            and len(closing) == 2
            and normalized_title(closing[1].title) in {"bloopers", "extras"}
        ):
            page = closing[1]
        if normalized_title(page.title) not in _CLOSING_SECTIONS:
            return []
        text = await sentences_for_logical_chapter(page.id, db)
        return [text] if text and text[0].chapter_id == page.id else []

    boundary = await db.get(AudiobookChapter, next_chapter_id)
    if boundary is None or primary.book_id != boundary.book_id or boundary.spine_order is None:
        return []
    result = await db.execute(pages.where(AudiobookChapter.spine_order < boundary.spine_order))
    batches = []
    seen_groups: set[str] = set()
    for chapter in result.scalars().all():
        group_key = chapter.logical_chapter_key or f"chapter-{chapter.id}"
        if group_key in seen_groups:
            continue
        seen_groups.add(group_key)
        sentences = await sentences_for_logical_chapter(chapter.id, db)
        if sentences:
            batches.append(sentences)
    return batches


class TranscriptionInterrupted(RuntimeError):
    """An upload may have reached the server. Count it and probe before retrying."""


AlignmentOutcome = Literal["aligned", "not_configured", "needs_review", "failed", "missing"]


async def _scored_track_counts(edition_id: int, db: AsyncSession) -> tuple[int, int]:
    """Matched tracks with Whisper timing, and all matched tracks."""
    scored, total = (
        await db.execute(
            select(
                func.count(ImportedAudiobookTrack.alignment_score),
                func.count(ImportedAudiobookTrack.id),
            ).where(
                ImportedAudiobookTrack.imported_audiobook_id == edition_id,
                ImportedAudiobookTrack.matched_chapter_id.is_not(None),
            )
        )
    ).one()
    return int(scored), int(total)


async def _transcribe_when_available(
    settings: ProviderSettings, clip: Path, edition: ImportedAudiobook, db: AsyncSession
) -> TranscriptResult:
    """Keep the clip and the worker heartbeat while the shared pool cools down.

    No request was attempted during a cooldown. Spending a job attempt here
    can exhaust the entire queue before even one endpoint is available.
    A failed connection across the pool returns the job to the queue.
    Failures after connecting still use the durable queue's retry limit.
    """
    progress = edition.progress_detail
    while True:
        try:
            return await transcribe_file(settings, clip)
        except EndpointsCoolingDown as exc:
            edition.progress_detail = f"Waiting {math.ceil(exc.retry_after)} seconds for a transcription endpoint"
            await db.commit()
            await asyncio.sleep(exc.retry_after)
            edition.progress_detail = progress
            await db.commit()


def _transcript_candidate(
    track: ImportedAudiobookTrack,
    tracks: list[ImportedAudiobookTrack],
    chapters: list[AudiobookChapter],
    before: int,
    after: int,
) -> AudiobookChapter | None:
    """Suggest an unpaired chapter for a speech check. Never match it on position alone."""
    identity = chapter_identity(track.title)
    prologue = ("named", "prologue")
    if track is tracks[0] and (track.title or "").strip().casefold() == "opening credits":
        if track.duration_ms < 120_000 or any(chapter_identity(t.title) == prologue for t in tracks):
            return None
        choices = [c for c in chapters if chapter_identity(c.title) == prologue]
    elif before < 0 and identity in (prologue, ("named", "epigraph")):
        # An image-only heading can leave the prologue under a generated section label.
        if any(chapter_identity(c.title) == identity for c in chapters):
            return None
        choices = (
            [c for c in chapters[:after] if c.title == f"Section {c.chapter_number}"]
            if identity == prologue and track.duration_ms >= 60_000
            else []
        )
        # A short opening passage can also inherit the book's title. Only
        # test an unlabeled or repeated page immediately before chapter one.
        if not choices and 0 < after < len(chapters) and chapter_identity(chapters[after].title) == ("chapter", 1):
            page = chapters[after - 1]
            repeated = page.title and any(c.title == page.title for c in chapters[: after - 1])
            if page.title == f"Section {page.chapter_number}" or (repeated and not numbered_title(page.title)):
                choices = [page]
    else:
        number = numbered_title(track.title)
        if before < 0 or not number or number.indexed or not number.subtitle or identity != ("chapter", number.number):
            return None
        # A printed index and a spoken chapter number can agree by accident.
        # Only investigate a unique gap bracketed by existing matches.
        choices = [c for c in chapters if chapter_identity(c.title) == identity]
        if (
            len(choices) != 1
            or not (printed := numbered_title(choices[0].title))
            or not printed.indexed
            or not printed.subtitle
        ):
            return None
    if identity is not None and sum(chapter_identity(t.title) == identity for t in tracks) != 1:
        return None
    return choices[0] if len(choices) == 1 else None


async def _transcript_candidates(
    book_id: int, tracks: list[ImportedAudiobookTrack], db: AsyncSession
) -> dict[int, list[AudiobookSentence]]:
    """Limit optional transcription to unused, ordered text with a plausible reading time."""

    def eligible(track: ImportedAudiobookTrack) -> bool:
        if track.matched_chapter_id is not None or track.match_method != "automatic":
            return False
        return track.duration_ms >= 60_000 or (
            track.duration_ms >= 30_000 and normalized_title(track.title) in {"epigraph", "prologue"}
        )

    if not any(eligible(t) for t in tracks):
        return {}
    chapters = narrated_chapters(await crud.audiobook.get_chapters_for_book(db, book_id))
    positions: dict[int, int] = {}
    groups: dict[str, int] = {}
    for index, page in enumerate(chapters):
        key = page.logical_chapter_key
        positions[page.id] = groups.setdefault(key, index) if key else index

    matched = (positions[t.matched_chapter_id] for t in tracks if t.matched_chapter_id is not None)
    after = next(matched, None)
    candidates = {}
    before = last_proposal = -1
    for track in tracks:
        if after is None:
            break
        if track.matched_chapter_id is not None:
            before, after = after, next(matched, None)
            continue
        if not eligible(track):
            continue
        chapter = _transcript_candidate(track, tracks, chapters, before, after)
        if chapter is None or not max(before, last_proposal) < positions[chapter.id] < after:
            continue
        sentences = await sentences_for_logical_chapter(chapter.id, db)
        chars_per_second = sum(len(sentence.original_text) for sentence in sentences) * 1000 / track.duration_ms
        if 5 <= chars_per_second <= 25:
            candidates[track.id] = sentences
            last_proposal = positions[chapter.id]
    return candidates


async def _track_transcript(
    track: ImportedAudiobookTrack,
    edition: ImportedAudiobook,
    settings: ProviderSettings,
    db: AsyncSession,
    *,
    window: tuple[int, int] | None = None,
) -> TranscriptResult:
    directory = imported_audiobook_dir(edition.book_id, edition.id) / "alignment"
    stem = f"track-{track.id}"
    if window:
        stem += f"-{window[0]}-{window[1]}"
    cache_path = directory / "transcripts" / f"{stem}.json.gz"
    config = _transcription_cache_config(settings)
    transcript = _read_transcript_cache(cache_path, *config)
    if transcript is None:
        clip_path = directory / "clips" / f"{stem}.flac"
        try:
            await _extract_track_clip(track, clip_path, window=window)
            transcript = await _transcribe_when_available(settings, clip_path, edition, db)
        finally:
            clip_path.unlink(missing_ok=True)
        _write_transcript_cache(cache_path, transcript, *config)
    if window is None:
        track.transcript_file_path = relative_library_path(cache_path)
    return transcript


async def _recheck_speech_gap(
    gap: _SpeechGap,
    words: list[TranscriptWord],
    track: ImportedAudiobookTrack,
    edition: ImportedAudiobook,
    settings: ProviderSettings,
    db: AsyncSession,
) -> list[TranscriptWord] | None:
    for start, stop in _gap_windows(gap, words, track.duration_ms):
        try:
            retry = await _track_transcript(track, edition, settings, db, window=(start, stop))
        except (ValueError, RuntimeError, OSError, httpx.HTTPError) as exc:
            if transcription_unavailable(exc):
                raise
            logger.warning("Could not recheck missing speech on track %s. Keeping original timing.", track.id)
            return None
        shifted = [replace(w, start_ms=w.start_ms + start, end_ms=w.end_ms + start) for w in retry.words]
        if _matching_gap_edges(gap, words, shifted):
            return shifted
    return None


async def process_alignment(edition_id: int, db: AsyncSession) -> AlignmentOutcome:
    """Transcribe and align every matched track in one imported edition."""
    edition = await db.get(ImportedAudiobook, edition_id)
    if edition is None:
        return "missing"
    settings = await crud.audiobook.get_audiobook_settings(db)
    provider = transcription_provider_name(settings)
    if settings is None or provider == "none":
        if edition.status == ImportedAudiobookStatus.ERROR.value:
            # The edition failed after this job was queued; that failure is
            # what a person needs to see.
            return "not_configured"
        transition_state(
            edition,
            "status",
            IMPORTED_AUDIOBOOK,
            ImportedAudiobookStatus.READY,
            context=f"imported audiobook {edition.id}",
        )
        if edition.match_review_reason:
            # Whisper waits for the match review, so the missing provider is
            # not this edition's problem yet.
            edition.progress_detail = MATCH_REVIEW_PROGRESS
        else:
            edition.alignment_error = "Configure a transcription provider in Audio Settings first."
            edition.progress_detail = "Timestamp alignment not configured"
        await db.commit()
        return "not_configured"

    result = await db.execute(
        select(ImportedAudiobookTrack)
        .where(ImportedAudiobookTrack.imported_audiobook_id == edition.id)
        .order_by(ImportedAudiobookTrack.sequence_order)
    )
    ordered = list(result.scalars().all())
    tracks = [track for track in ordered if track.matched_chapter_id is not None]
    transition_state(
        edition,
        "status",
        IMPORTED_AUDIOBOOK,
        ImportedAudiobookStatus.ALIGNING,
        context=f"imported audiobook {edition.id}",
    )
    edition.alignment_error = None
    edition.progress_current = 0
    edition.progress_total = len(tracks)
    edition.progress_detail = "Preparing timestamp alignment"
    await db.commit()

    try:
        await require_safe_matches(edition, db, check_transcripts=False)
        scores = []
        candidates = await _transcript_candidates(edition.book_id, ordered, db)
        if candidates:
            tracks = [t for t in ordered if t.matched_chapter_id is not None or t.id in candidates]
            edition.progress_total = len(tracks)
        chapter_counts = Counter(track.matched_chapter_id for track in tracks)
        edition_dir = imported_audiobook_dir(edition.book_id, edition.id)
        for index, track in enumerate(tracks, start=1):
            edition.progress_detail = f"Transcribing {track.title} ({index} of {len(tracks)})"
            await db.commit()

            candidate_text = candidates.get(track.id)
            try:
                transcript = await _track_transcript(track, edition, settings, db)
            except (ValueError, RuntimeError, OSError, httpx.HTTPError) as exc:
                if not candidate_text or transcription_unavailable(exc):
                    raise
                logger.warning(
                    "Could not verify the possible match for track %s. Leaving it unpaired.", track.id, exc_info=True
                )
                continue
            sentences = candidate_text or await _sentences_for_track(
                track, db, split=chapter_counts[track.matched_chapter_id] > 1
            )
            if not sentences:
                raise ValueError(f"Matched chapter for {track.title!r} contains no synchronized text.")
            canonical = [(sentence.id, sentence.original_text) for sentence in sentences]
            next_track = tracks[index] if index < len(tracks) else None
            ending = None
            if next_track is None:
                ending = _align_before_closing_announcement(
                    canonical, transcript.words, track.duration_ms, track.source_start_ms
                )
            alignment = ending or align_transcript_to_sentences(
                canonical,
                transcript.words,
                duration_ms=track.duration_ms,
                source_start_ms=track.source_start_ms,
            )
            if candidate_text:
                # Both the recording and the printed passage must agree.
                if _track_score(alignment) < 0.8 or alignment.matched_transcript_token_count < 50:
                    continue
                track.matched_chapter_id = sentences[0].chapter_id
                track.match_method = "automatic"
            # Do not extend the preceding chapter into a pending speech check.
            next_id = next_track.matched_chapter_id if next_track else None
            if next_track and next_track.id in candidates:
                next_id = candidates[next_track.id][0].chapter_id
            check_closing_section = (
                next_track is None
                and track.match_method == "automatic"
                and not ending
                and alignment.last_matched_ms is not None
                and transcript.words[-1].end_ms - alignment.last_matched_ms >= 10_000
                and not any(
                    _CLOSING_SECTIONS.intersection(normalized_title(t.title).split())
                    or (t.sequence_order > track.sequence_order and t.match_method == "manual")
                    for t in ordered
                )
            )
            for continuation in await _continuation_sentence_batches(
                track, next_id, db, check_closing_section=check_closing_section
            ):
                candidate_sentences = [*sentences, *continuation]
                candidate = align_transcript_to_sentences(
                    [(sentence.id, sentence.original_text) for sentence in candidate_sentences],
                    transcript.words,
                    duration_ms=track.duration_ms,
                    source_start_ms=track.source_start_ms,
                )
                if check_closing_section:
                    if not _closing_section_matches(alignment, candidate, continuation):
                        break
                elif not _continuation_improves_alignment(alignment, candidate, track.duration_ms):
                    break
                sentences = candidate_sentences
                alignment = candidate
            cues = _cues_for_printed_text(
                alignment, sentences, transcript.words, track.source_start_ms, final_track=next_track is None
            )
            for gap in _speech_gaps(alignment, sentences, transcript.words):
                retry_words = await _recheck_speech_gap(gap, transcript.words, track, edition, settings, db)
                if retry_words:
                    _refine_gap(gap, cues, sentences, transcript.words, retry_words, track.source_start_ms)
            await db.execute(delete(ImportedAudiobookCue).where(ImportedAudiobookCue.track_id == track.id))
            db.add_all(
                [
                    ImportedAudiobookCue(
                        track_id=track.id,
                        sentence_id=cue.sentence_id,
                        sequence_order=cue.sequence_order,
                        clip_begin_ms=cue.clip_begin_ms,
                        clip_end_ms=cue.clip_end_ms,
                        confidence=cue.confidence,
                        method=cue.method,
                    )
                    for cue in cues
                ]
            )
            track.alignment_score = _track_score(alignment)
            scores.append(track.alignment_score)
            edition.progress_current = index
            await db.commit()

        await require_safe_matches(edition, db)
        average_score = sum(scores) / max(1, len(scores))
        transition_state(
            edition,
            "status",
            IMPORTED_AUDIOBOOK,
            ImportedAudiobookStatus.READY,
            context=f"imported audiobook {edition.id}",
        )
        transition_state(
            edition,
            "alignment_method",
            ALIGNMENT_METHOD,
            AlignmentMethod.TRANSCRIBED if average_score >= 0.65 else AlignmentMethod.HYBRID,
            context=f"imported audiobook {edition.id}",
        )
        edition.progress_current = len(tracks)
        edition.progress_total = len(tracks)
        edition.progress_detail = f"Timestamp alignment ready ({average_score:.0%} confidence)"
        edition.alignment_error = None
        edition.match_review_reason = None
        edition.error = None
        await db.commit()
        shutil.rmtree(edition_dir / "alignment" / "clips", ignore_errors=True)
        return "aligned"
    except Exception as exc:
        needs_review = isinstance(exc, MatchValidationError)
        interrupted = transcription_unavailable(exc)
        if isinstance(exc, EndpointsUnreachable):
            logger.info("Audiobook timestamp alignment %s paused: %s", edition_id, exc)
        elif interrupted:
            logger.info("Audiobook timestamp alignment %s interrupted (%s).", edition_id, type(exc).__name__)
        elif needs_review:
            logger.warning("Audiobook timestamp alignment %s stopped: %s", edition_id, exc)
        else:
            logger.exception("Audiobook timestamp alignment %s failed.", edition_id)
        await db.rollback()
        edition = await db.get(ImportedAudiobook, edition_id)
        if edition is None:
            return "missing"
        transition_state(
            edition,
            "status",
            IMPORTED_AUDIOBOOK,
            ImportedAudiobookStatus.READY,
            context=f"imported audiobook {edition.id}",
        )
        if needs_review:
            # The audio still plays; only synchronized text waits for review.
            edition.match_review_reason = str(exc)
            edition.alignment_error = None
            edition.progress_detail = MATCH_REVIEW_PROGRESS
            await db.commit()
            return "needs_review"
        # Each finished track committed its Whisper cues, so a failure part way
        # through leaves a mix of Whisper and estimated timing.
        scored, total = await _scored_track_counts(edition.id, db)
        if 0 < scored < total:
            transition_state(
                edition,
                "alignment_method",
                ALIGNMENT_METHOD,
                AlignmentMethod.HYBRID,
                context=f"imported audiobook {edition.id}",
            )
            edition.progress_detail = f"Whisper aligned {scored} of {total} tracks; the rest keep estimated timing"
        else:
            edition.progress_detail = "Timestamp alignment failed; estimated cues retained where available"
        if isinstance(exc, EndpointsUnreachable):
            edition.alignment_error = None
            edition.progress_detail = str(exc)
            await db.commit()
            raise
        error = str(exc).strip() or f"Transcription failed ({type(exc).__name__})."
        edition.alignment_error = error
        await db.commit()
        if interrupted:
            raise TranscriptionInterrupted(error) from exc
        return "failed"
