"""Phase 1: EPUB ingestion, sentence tokenization, and span ID injection."""

from __future__ import annotations

import hashlib
import logging
import re
import shutil
import tempfile
from collections import Counter
from pathlib import Path
from collections.abc import Sequence
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from spacy.language import Language

import ebooklib
from ebooklib import epub
from bs4 import BeautifulSoup, NavigableString, Tag
from sqlalchemy.ext.asyncio import AsyncSession

from .. import crud
from ..config import LIBRARY_PATH
from .library_paths import book_audiobook_dir
from ..models import AudiobookChapter, AudiobookSentence, Book
from ..lifecycle import (
    AUDIOBOOK_PIPELINE,
    AUDIOBOOK_PUBLICATION,
    CHAPTER_GENERATION,
    AudiobookPipelineStatus,
    AudiobookPublicationStatus,
    ChapterGenerationStatus,
    transition_state,
)
from .audiobook_publication import (
    normalize_resource_href,
    stable_chapter_key,
    stage_reader_text_rendition,
)
from .audiobook_text import SpeechSegment, split_speech_segments
from .audiobook_chapter_titles import (
    CONTENTS_ENTRY_TITLE,
    is_divider_title,
    is_preview_title,
    is_standalone_heading,
    normalized_title,
    numbered_title,
)
from .audiobook_match_validation import refresh_match_reviews

logger = logging.getLogger(__name__)

_NLP: Language | None = None  # lazy-load spaCy model to avoid startup cost
_SKIP_TEXT_ANCESTORS = {"script", "style", "head", "title", "svg", "math", "audio", "video"}
_INDEPENDENT_CHAPTER_TITLE_RE = re.compile(
    r"^(?:chapter(?:\s+|$)|prologue\b|epilogue\b|foreword\b|afterword\b|introduction\b|appendix\b|\d+\s*$)",
    re.IGNORECASE,
)
# Titles of pages that follow the story: author and publisher pages, catalogs,
# sign-up and social pages, and previews of other books. Most are anchored to
# the start because story subheadings can contain the same words mid-title.
_BACK_MATTER_TITLE_RE = re.compile(
    r"^(?:"
    r"about\s+the\s+(?:authors?|publisher|illustrators?|translators?|narrators?)"
    r"|(?:also|more|other\s+(?:books|titles|works|novels))\s+(?:by|from)"
    r"|(?:books|titles|novels)\s+by"
    r"|acknowledge?ments?"
    r"|ars\s+arcanum"
    r"|revisions?\s+(?:done\s+)?in\s+versions?\s+\d"
    r"|copyright"
    r"|credits"
    r"|(?:\w+\s+)?(?:advance\s+)?praise\s+for"
    r"|how\s+to\s+contact"
    r"|connect\s+with"
    r"|thanks?\s+(?:you\s+)?for\s+reading"
    r"|thank\s+you(?:\s+all)?[!.]?\s+please\s+read(?=[.!]?$)"
    r"|what.s\s+next\s+on\s+your\s+reading\s+list"
    r"|join\s+(?:my|our|the)"
    r"|sign\s+up"
    r"|to\s+be\s+notified"
    r"|mailing\s+list"
    r"|newsletter"
    r"|the\s+story\s+continues"
    r")\b"
    r"|\b(?:preview|sneak\s+peek)\b"
    r"|\bread\s+an?\s+excerpt\b"
    r"|^(?:an?\s+)?excerpt\s+(?:of|from)\b",
    re.IGNORECASE,
)
# EPUB structural semantics (epub:type) for back matter. DPUB-ARIA roles use
# the same names with a "doc-" prefix, which ``_semantic_tokens`` removes.
_BACK_MATTER_SEMANTICS = frozenset(
    {
        "acknowledgments",
        "afterword",
        "appendix",
        "backmatter",
        "bibliography",
        "colophon",
        "contributors",
        "copyright-page",
        "credits",
        "endnotes",
        "errata",
        "glossary",
        "imprint",
        "index",
        "other-credits",
        "rearnotes",
        "z3998:biographical-note",
        "z3998:biography",
        "z3998:promotional-copy",
        "z3998:published-works",
        "z3998:publisher-information",
    }
)
# Story semantics outrank back-matter semantics: some publishers mark a whole
# closing chapter as both "backmatter" and "epilogue".
_NARRATIVE_SEMANTICS = frozenset(
    {
        "bodymatter",
        "chapter",
        "conclusion",
        "division",
        "epilogue",
        "introduction",
        "part",
        "preamble",
        "prologue",
        "subchapter",
        "volume",
    }
)
# Short pages that mostly point readers elsewhere (newsletters, stores, social
# media) are promotional back matter rather than the rest of a chapter.
_PROMOTIONAL_PAGE_MAX_CHARS = 3000
_PROMOTIONAL_PAGE_MIN_LINKS = 2
_SEQUEL_PROMOTION = re.compile(
    r"^if you enjoyed\b.{1,150}\b(?:not to miss|don['’]t miss|read on for)\b"
    r".{0,80}\b(?:sequel|next (?:book|volume)|preview|excerpt)\b",
    re.IGNORECASE,
)
_REVIEW_REQUEST = re.compile(r"^thank you(?: all)?[!.]? please read[!.](?: |$)", re.IGNORECASE)
_SAMPLE_INVITATION = re.compile(r"\bread an? (?:exclusive )?(?:excerpt|preview)\b.{0,80}\bvisit\b", re.IGNORECASE)


def _get_nlp() -> Language:
    global _NLP
    if _NLP is None:
        import spacy

        try:
            _NLP = spacy.load("en_core_web_sm", disable=["ner", "parser"])
        except OSError:
            logger.warning("spaCy model en_core_web_sm is unavailable; using the built-in English tokenizer.")
            _NLP = spacy.blank("en")
        if "sentencizer" not in _NLP.pipe_names:
            _NLP.add_pipe("sentencizer")
    return _NLP


def _tokenize_text(text: str) -> list[str]:
    nlp = _get_nlp()
    doc = nlp(text)
    return [sent.text.strip() for sent in doc.sents if sent.text.strip()]


def _tokenize_speech_units(
    text: str,
    quote_state: str | None = None,
) -> tuple[list[SpeechSegment], str | None]:
    """Tokenize within quote-aware speaker spans instead of across them."""

    segments, ending_quote_state = split_speech_segments(text, quote_state)
    units: list[SpeechSegment] = []
    for segment in segments:
        tokenized = _tokenize_text(segment.text) if segment.has_speech else []
        if not tokenized:
            if units:
                previous = units[-1]
                units[-1] = SpeechSegment(
                    text=f"{previous.text} {segment.text}".strip(),
                    is_dialogue=previous.is_dialogue,
                    starts_quote=previous.starts_quote,
                    ends_quote=segment.ends_quote or previous.ends_quote,
                )
            continue
        for index, value in enumerate(tokenized):
            units.append(
                SpeechSegment(
                    text=value,
                    is_dialogue=segment.is_dialogue,
                    starts_quote=segment.starts_quote and index == 0,
                    ends_quote=segment.ends_quote and index == len(tokenized) - 1,
                )
            )
    return units, ending_quote_state


def _span_for_sentence(span_id: str, text: str) -> Tag:
    span = BeautifulSoup(f'<span id="{span_id}"></span>', "html.parser").find("span")
    assert isinstance(span, Tag)
    span.string = text
    return span


def _replace_text_node(text_node: NavigableString, replacement_nodes: list[Tag | NavigableString]) -> None:
    first, *rest = replacement_nodes
    text_node.replace_with(first)
    previous = first
    for node in rest:
        previous.insert_after(node)
        previous = node


def _should_skip_text_node(text_node: NavigableString) -> bool:
    for parent in text_node.parents:
        if parent.name in _SKIP_TEXT_ANCESTORS:
            return True
        if parent.name == "span" and parent.get("id"):
            return True
    return False


def _ensure_toc_link_ids(toc_items: Sequence[object], prefix: str = "toc") -> None:
    for index, item in enumerate(toc_items or []):
        uid = f"{prefix}_{index}"
        if isinstance(item, epub.Link) and not item.uid:
            item.uid = uid
        elif isinstance(item, (tuple, list)) and item:
            section = item[0]
            if isinstance(section, epub.Link) and not section.uid:
                section.uid = uid
            if len(item) > 1:
                _ensure_toc_link_ids(item[1], uid)


def _stable_sentence_id(chapter_key: str, text: str, occurrence: int) -> str:
    normalized = " ".join(text.split()).casefold()
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]
    return f"{chapter_key}-{digest}-{occurrence}"


class SentenceData(TypedDict):
    html_element_id: str
    sequence_order: int
    original_text: str
    tagged_text: str
    status: str


def _inject_spans_into_text_node(
    text_node: NavigableString,
    chapter_key: str,
    start_seq: int,
    occurrences: Counter[str],
    existing_ids: list[str] | None = None,
    quote_state: str | None = None,
) -> tuple[int, list[SentenceData], str | None]:
    """Wrap one text node's sentences without disturbing surrounding markup.

    Returns (next_sequence_number, list_of_sentence_dicts).
    """
    sentences_data: list[SentenceData] = []
    seq = start_seq

    raw_text = str(text_node)
    stripped = raw_text.strip()
    if not stripped or _should_skip_text_node(text_node):
        return seq, sentences_data, quote_state

    speech_units, quote_state = _tokenize_speech_units(stripped, quote_state)
    if not speech_units:
        return seq, sentences_data, quote_state

    leading_whitespace = raw_text[: len(raw_text) - len(raw_text.lstrip())]
    trailing_start = len(raw_text.rstrip())
    trailing_whitespace = raw_text[trailing_start:]
    replacement_nodes: list[Tag | NavigableString] = []
    if leading_whitespace:
        replacement_nodes.append(NavigableString(leading_whitespace))

    for index, speech_unit in enumerate(speech_units):
        sent_text = speech_unit.text
        if index > 0:
            replacement_nodes.append(NavigableString(" "))
        normalized = " ".join(sent_text.split()).casefold()
        occurrence = occurrences[normalized]
        occurrences[normalized] += 1
        span_id = (
            existing_ids[seq]
            if existing_ids is not None and seq < len(existing_ids)
            else _stable_sentence_id(chapter_key, sent_text, occurrence)
        )
        replacement_nodes.append(_span_for_sentence(span_id, sent_text))

        sentences_data.append(
            {
                "html_element_id": span_id,
                "sequence_order": seq,
                "original_text": sent_text,
                "tagged_text": sent_text,
                "status": "pending_diarization",
            }
        )
        seq += 1

    if trailing_whitespace:
        replacement_nodes.append(NavigableString(trailing_whitespace))

    _replace_text_node(text_node, replacement_nodes)
    return seq, sentences_data, quote_state


def _source_content_hash(soup: BeautifulSoup) -> str:
    return hashlib.sha256(str(soup).encode("utf-8")).hexdigest()


def _toc_title_map(toc_items: Sequence[object]) -> dict[str, str]:
    titles: dict[str, str] = {}

    def visit(items: Sequence[object]) -> None:
        for item in items or []:
            if isinstance(item, (tuple, list)):
                if item:
                    visit([item[0]])
                if len(item) > 1:
                    visit(item[1])
                continue
            href = (getattr(item, "href", None) or "").partition("#")[0]
            title = (getattr(item, "title", None) or "").strip()
            if href and title:
                key = normalize_resource_href(href).casefold()
                titles.setdefault(key, title[:500])

    visit(toc_items)
    return titles


def _contents_entry(body: Tag, heading: Tag) -> bool:
    # Some conversions put each TOC link in a separate spine item. Many
    # actual chapter headings also link back to the TOC, so require the TOC
    # class and a page made up entirely of links.
    return (
        any(str(value).casefold().startswith("toc") for value in heading.get("class", []))
        and heading.find("a", href=True) is not None
        and all(node.find_parent("a", href=True) for node in body.find_all(string=True) if node.strip())
    )


def _plain_chapter_heading(body: Tag, *, start_page: bool) -> str | None:
    """Recognize a section role or standalone paragraph where no heading exists."""
    section = body.find("section")
    for element in (body, section):
        if isinstance(element, Tag):
            roles = _semantic_tokens(element) & {"prologue", "epilogue"}
            if len(roles) == 1 and (element is body or 2 * _page_text_length(element) >= _page_text_length(body)):
                return next(iter(roles)).title()
    # Skip empty images. On a generic "Start" page a short title block
    # and dedication may precede the prologue.
    for paragraph in body.find_all("p", limit=10):
        value = " ".join(paragraph.get_text(" ", strip=True).split())
        if not value:
            continue
        if paragraph.find("a", href=True) and all(
            node.find_parent("a", href=True) for node in body.find_all(string=True) if node.strip()
        ):
            return None
        if is_standalone_heading(value):
            return value
        if not start_page:
            break
    return None


def _chapter_title(
    item: epub.EpubHtml,
    soup: BeautifulSoup,
    chapter_number: int,
    toc_titles: dict[str, str] | None = None,
) -> str:
    href = normalize_resource_href(getattr(item, "file_name", None) or item.get_name()).casefold()
    toc_title = (toc_titles or {}).get(href, "").strip()
    start_page = toc_title.casefold() == "start"
    if toc_title and not start_page:
        return toc_title
    title = (getattr(item, "title", None) or "").strip()
    if title:
        return title
    heading = soup.find(["h1", "h2", "h3"])
    body = soup.body or soup
    if isinstance(heading, Tag):
        if _contents_entry(body, heading):
            return CONTENTS_ENTRY_TITLE
        value = heading.get_text(" ", strip=True)
        if value:
            return value[:500]
    # EpubHtml.get_content() rebuilds <head> and can drop the source <title>.
    document_title = soup.title or BeautifulSoup(item.content, "html.parser").title
    if document_title:
        value = document_title.get_text(" ", strip=True)
        if value:
            return value[:500]
    if label := _plain_chapter_heading(body, start_page=start_page):
        return label
    if toc_title:
        return toc_title
    # A spine position is not a chapter number: front matter and split files
    # would otherwise impersonate numbered chapters during audio matching.
    return f"Section {chapter_number}"


def _looks_like_independent_chapter(title: str) -> bool:
    """Recognize a non-TOC spine item that should start its own logical chapter."""
    return bool(_INDEPENDENT_CHAPTER_TITLE_RE.search(" ".join(title.split())))


def _repeats_toc_heading(title: str, toc_title: str | None) -> bool:
    heading = normalized_title(title)
    label = normalized_title(toc_title)
    if heading == label:
        return True
    # The TOC calls the group "1. Prologue", but its first page can
    # contain only "1" and its next page starts with "PROLOGUE".
    return heading in {"prologue", "epilogue"} and re.fullmatch(r"\d{1,3} " + heading, label) is not None


def _semantic_tokens(element: Tag) -> set[str]:
    tokens: set[str] = set()
    for attribute in ("epub:type", "role"):
        value = element.get(attribute)
        for part in [value] if isinstance(value, str) else value or []:
            tokens.update(token.casefold().removeprefix("doc-") for token in part.split())
    return tokens


def _page_text_length(element: Tag) -> int:
    return len(" ".join(element.get_text(" ").split()))


def _linked_promotion(title: str, opening: str, link: Tag) -> bool:
    """A lone link can be a citation. Require an invitation on an untitled page."""
    if not re.fullmatch(r"Section \d+", title) or not str(link["href"]).strip().casefold().startswith(("http:", "https:")):
        return False
    if any(_semantic_tokens(parent) & _NARRATIVE_SEMANTICS for parent in link.parents if isinstance(parent, Tag)):
        return False
    label = " ".join(link.get_text(" ", strip=True).split())
    if _REVIEW_REQUEST.match(opening):
        return bool(re.search(r"\b(?:review(?:ing)?|rat(?:e|ing))\b", label, re.IGNORECASE))
    invitation = _SAMPLE_INVITATION.search(opening)
    if not invitation or not label:
        return False
    start = invitation.end()
    return opening[start:].lstrip(" :").startswith(label)


def _back_matter_semantics(body: Tag) -> frozenset[str]:
    """Return the back-matter roles of a page's outermost semantic blocks.

    Nested footnotes and page breaks do not describe the page, and a block
    must hold at least half the page's text to speak for it. Any story role
    means the page is narrative, whatever else it is marked as.
    """
    page_length = _page_text_length(body)
    roles: set[str] = set()
    pending = [body]
    while pending:
        element = pending.pop()
        tokens = _semantic_tokens(element)
        if tokens & _NARRATIVE_SEMANTICS:
            return frozenset()
        if tokens & _BACK_MATTER_SEMANTICS and (element is body or 2 * _page_text_length(element) >= page_length):
            roles.update(tokens & _BACK_MATTER_SEMANTICS)
        if element is body or not tokens:
            pending.extend(element.find_all(True, recursive=False))
    return frozenset(roles)


def _looks_like_back_matter(title: str, body: Tag, group_semantics: frozenset[str]) -> bool:
    """Recognize a non-TOC spine item that follows the story instead of continuing a chapter.

    Without this, an untitled afterword, author biography or newsletter page
    that the table of contents omits joins the last narrated chapter, and audio
    cues for that chapter are spread over text the narrator never reads.

    Semantic roles count only when the page adds one its group's first page
    lacks: publishers mark narrated postludes and appendices as back matter on
    every file, so a continuation that shares its heading's roles still
    belongs to it.
    """
    if title == CONTENTS_ENTRY_TITLE or _BACK_MATTER_TITLE_RE.search(" ".join(title.split())):
        return True
    # A publisher's sequel sample can start with an invitation in ordinary
    # prose, without a heading or TOC entry. Only check the page opening.
    opening = " ".join(body.get_text(" ", strip=True)[:300].split())
    if _SEQUEL_PROMOTION.match(opening):
        return True
    anchors = body.find_all("a", href=True)
    # A generated contents page can use the book's title and sit outside
    # its own TOC. Keep it separate only when the links leave no story text.
    if len(anchors) >= 2:
        outside = " ".join(node for node in body.find_all(string=True) if not node.find_parent("a", href=True))
        if normalized_title(outside) in {"contents", "table of contents"}:
            return True
    links = [a for a in anchors if str(a["href"]).strip().casefold().startswith(("http:", "https:", "mailto:"))]
    if links and _page_text_length(body) <= _PROMOTIONAL_PAGE_MAX_CHARS:
        if len(links) >= _PROMOTIONAL_PAGE_MIN_LINKS or _linked_promotion(title, opening, links[0]):
            return True
    return bool(_back_matter_semantics(body) - group_semantics)


def _sentence_texts(soup: BeautifulSoup) -> list[str]:
    texts: list[str] = []
    quote_state: str | None = None
    container = soup.body or soup
    for text_node in list(container.find_all(string=True)):
        stripped = str(text_node).strip()
        if stripped and not _should_skip_text_node(text_node):
            units, quote_state = _tokenize_speech_units(stripped, quote_state)
            texts.extend(unit.text for unit in units)
    return texts


def _chapter_artifact_paths(chapter: AudiobookChapter, sentences: list[AudiobookSentence]) -> set[Path]:
    paths: set[Path] = set()
    for relative_path in (
        chapter.audio_file_path,
        chapter.smil_file_path,
        chapter.reader_audio_file_path,
        chapter.reader_smil_file_path,
        *(sentence.audio_file_path for sentence in sentences),
    ):
        if relative_path:
            path = (LIBRARY_PATH.parent / relative_path).resolve()
            if path.is_relative_to(LIBRARY_PATH.parent.resolve()):
                paths.add(path)
    return paths


async def ingest_epub(book_id: int, db: AsyncSession) -> None:
    """Diff the current EPUB into stable chapters and publish its text rendition."""
    book = await db.get(Book, book_id)
    if book is None:
        raise ValueError(f"Book {book_id} not found")

    if not book.current_path:
        raise ValueError(f"Book {book_id} has no EPUB path")
    epub_path = (LIBRARY_PATH.parent / book.current_path).resolve()
    ingested_content_version = book.content_version or 1
    logger.info("Ingesting EPUB for book %s from %s", book_id, epub_path)

    output_dir = book_audiobook_dir(book_id)
    output_dir.mkdir(parents=True, exist_ok=True)
    snippets_dir = output_dir / "snippets"
    snippets_dir.mkdir(exist_ok=True)

    with tempfile.NamedTemporaryFile(dir=output_dir, suffix=".source.epub", delete=False) as handle:
        source_snapshot = Path(handle.name)
    try:
        shutil.copyfile(epub_path, source_snapshot)
        ebook = epub.read_epub(str(source_snapshot))
    finally:
        source_snapshot.unlink(missing_ok=True)
    toc_titles = _toc_title_map(ebook.toc)
    existing_chapters = await crud.audiobook.get_chapters_for_book(db, book_id)
    existing_chapter_ids = {chapter.id for chapter in existing_chapters}
    existing_sentences = {
        chapter.id: await crud.audiobook.get_sentences_for_chapter(db, chapter.id) for chapter in existing_chapters
    }
    by_href = {
        normalize_resource_href(chapter.source_href or chapter.content_file_name, chapter.chapter_number): chapter
        for chapter in existing_chapters
    }
    by_hash: dict[str, list[AudiobookChapter]] = {}
    for existing_chapter in existing_chapters:
        if existing_chapter.source_content_hash:
            by_hash.setdefault(existing_chapter.source_content_hash, []).append(existing_chapter)

    # Collect spine items in order
    spine_items = []
    for item_id, _linear in ebook.spine:
        item = ebook.get_item_with_id(item_id)
        if item and item.get_type() == ebooklib.ITEM_DOCUMENT and not isinstance(item, epub.EpubNav):
            spine_items.append(item)

    all_chapter_records = []
    matched_ids: set[int] = set()
    used_keys = {chapter.stable_chapter_key for chapter in existing_chapters if chapter.stable_chapter_key}
    changed_chapter_ids: set[int] = set()
    new_chapter_count = 0
    obsolete_paths: set[Path] = set()
    logical_chapter_key: str | None = None
    logical_part_order = 0
    logical_group_started_from_toc = False
    logical_group_title: str | None = None
    logical_group_semantics: frozenset[str] = frozenset()
    preview_heading: str | None = None
    image_heading: str | None = None

    for chapter_num, item in enumerate(spine_items, start=1):
        content = item.get_content()
        soup = BeautifulSoup(content, "html.parser")
        href = normalize_resource_href(item.get_name(), chapter_num)
        chapter_title = _chapter_title(item, soup, chapter_num, toc_titles)
        starts_toc_chapter = href.casefold() in toc_titles
        # A file outside the TOC usually continues the preceding TOC chapter
        # (publishers split long chapters). Back matter breaks that chain, and
        # every later non-TOC file then forms its own group.
        continues_toc_chapter = (
            logical_chapter_key is not None
            and logical_group_started_from_toc
            and not starts_toc_chapter
            # A split file may repeat the same chapter's document title,
            # including on an intervening illustration.
            and (
                not _looks_like_independent_chapter(chapter_title) or _repeats_toc_heading(chapter_title, logical_group_title)
            )
            and not _looks_like_back_matter(chapter_title, soup.body or soup, logical_group_semantics)
        )
        if continues_toc_chapter:
            logical_part_order += 1
        else:
            logical_chapter_key = stable_chapter_key(href)
            logical_part_order = 0
            logical_group_started_from_toc = starts_toc_chapter
            logical_group_title = chapter_title
            logical_group_semantics = _back_matter_semantics(soup.body or soup)
            image_heading = None
        content_hash = _source_content_hash(soup)
        sentence_texts = _sentence_texts(soup)

        chapter = by_href.get(href)
        if chapter is not None and chapter.id in matched_ids:
            chapter = None
        if chapter is None:
            chapter = next(
                (candidate for candidate in by_hash.get(content_hash, []) if candidate.id not in matched_ids),
                None,
            )

        if chapter is None:
            base_key = stable_chapter_key(href)
            key = base_key
            suffix = 2
            while key in used_keys:
                key = f"{base_key}-{suffix}"
                suffix += 1
            used_keys.add(key)
            chapter = AudiobookChapter(
                book_id=book_id,
                chapter_number=chapter_num,
                content_file_name=href,
                stable_chapter_key=key,
                logical_chapter_key=logical_chapter_key,
                logical_part_order=logical_part_order,
                source_href=href,
                source_content_hash=content_hash,
                title=chapter_title,
                spine_order=chapter_num - 1,
                generation_state="pending",
                needs_reassembly=True,
            )
            db.add(chapter)
            await db.flush()
            previous_sentences: list[AudiobookSentence] = []
            unchanged = False
            new_chapter_count += 1
        else:
            matched_ids.add(chapter.id)
            previous_sentences = existing_sentences[chapter.id]
            unchanged = chapter.source_content_hash == content_hash or (
                chapter.source_content_hash is None
                and [sentence.original_text for sentence in previous_sentences] == sentence_texts
            )
            if not unchanged:
                changed_chapter_ids.add(chapter.id)

        key = chapter.stable_chapter_key or stable_chapter_key(href)
        existing_ids = [sentence.html_element_id for sentence in previous_sentences] if unchanged else None

        chapter_sentences: list[SentenceData] = []
        seq = 0
        occurrences: Counter[str] = Counter()
        quote_state: str | None = None

        # Process text nodes in document order. This preserves existing block and
        # inline structure while adding stable sentence-level anchors.
        container = soup.body or soup
        for text_node in list(container.find_all(string=True)):
            seq, new_sentences, quote_state = _inject_spans_into_text_node(
                text_node,
                key,
                seq,
                occurrences,
                existing_ids,
                quote_state,
            )
            chapter_sentences.extend(new_sentences)

        # Save modified XHTML back into the ebook item
        item.set_content(str(soup).encode("utf-8"))
        if not chapter_sentences:
            # Image-only preview covers have a TOC title but no sentence
            # record. Carry their label to the first page of sample text.
            if is_preview_title(chapter_title):
                preview_heading = chapter_title
            # A named chapter can have an illustrated title page followed by
            # several scenes. Retain the TOC label within this group only
            # when the illustration independently gives the same title.
            elif (
                starts_toc_chapter
                and not is_divider_title(chapter_title)
                and normalized_title(chapter_title) not in {"", "cover"}
                and any(
                    normalized_title(str(img.get("alt", ""))) == normalized_title(chapter_title)
                    for img in soup.find_all("img", alt=True)
                )
            ):
                image_heading = chapter_title
            if chapter.id not in existing_chapter_ids:
                await db.delete(chapter)
            continue
        if preview_heading:
            chapter_title = f"{preview_heading} — {chapter_title}"[:500]
            preview_heading = None
        elif image_heading and numbered_title(chapter_title) is None:
            chapter_title = image_heading
        image_heading = None

        chapter.chapter_number = chapter_num
        chapter.content_file_name = href
        chapter.stable_chapter_key = key
        chapter.logical_chapter_key = logical_chapter_key
        chapter.logical_part_order = logical_part_order
        chapter.source_href = href
        chapter.source_content_hash = content_hash
        chapter.title = chapter_title
        chapter.spine_order = chapter_num - 1

        if not unchanged:
            obsolete_paths.update(_chapter_artifact_paths(chapter, previous_sentences))
            for sentence in previous_sentences:
                await db.delete(sentence)
            chapter.audio_file_path = None
            chapter.smil_file_path = None
            chapter.reader_audio_file_path = None
            chapter.reader_smil_file_path = None
            chapter.audio_size_bytes = None
            chapter.audio_sha256 = None
            chapter.smil_size_bytes = None
            chapter.smil_sha256 = None
            chapter.duration_ms = None
            chapter.needs_reassembly = True
            transition_state(
                chapter,
                "generation_state",
                CHAPTER_GENERATION,
                ChapterGenerationStatus.PENDING,
                context=f"audiobook chapter {chapter.id}",
            )
            chapter.summary = None
            chapter.summary_updated_at = None
            db.add_all([AudiobookSentence(chapter_id=chapter.id, **sentence) for sentence in chapter_sentences])
        all_chapter_records.append((chapter, unchanged))

    # Write modified EPUB to working copy
    working_epub_path = output_dir / "working.epub"
    _ensure_toc_link_ids(ebook.toc)
    with tempfile.NamedTemporaryFile(dir=output_dir, suffix=".epub", delete=False) as handle:
        temporary_epub = Path(handle.name)
    try:
        epub.write_epub(str(temporary_epub), ebook)
        temporary_epub.replace(working_epub_path)
    finally:
        temporary_epub.unlink(missing_ok=True)
    logger.info("Wrote span-injected EPUB to %s", working_epub_path)

    retained_existing_ids = {chapter.id for chapter, _unchanged in all_chapter_records if chapter.id in existing_chapter_ids}
    removed_chapters = [chapter for chapter in existing_chapters if chapter.id not in retained_existing_ids]
    for chapter in removed_chapters:
        obsolete_paths.update(_chapter_artifact_paths(chapter, existing_sentences[chapter.id]))
        await db.delete(chapter)

    persisted_chapters = len(all_chapter_records)
    if persisted_chapters == 0:
        await db.rollback()
        raise RuntimeError(f"EPUB for book {book_id} contains no narratable text.")

    text_path, text_size, text_sha = stage_reader_text_rendition(
        book_id,
        ingested_content_version,
        working_epub_path,
    )
    await db.refresh(
        book,
        attribute_names=["content_version", "audiobook_pending_content_version"],
    )
    latest_content_version = book.content_version or ingested_content_version
    characters = await crud.audiobook.get_characters_for_book(db, book_id)
    ready_count = sum(1 for chapter, _ in all_chapter_records if chapter.generation_state == "ready")
    book.audiobook_revision = (book.audiobook_revision or 0) + 1
    book.audiobook_source_content_version = ingested_content_version
    book.audiobook_text_content_version = ingested_content_version
    book.audiobook_pending_content_version = (
        latest_content_version if latest_content_version > ingested_content_version else None
    )
    book.audiobook_text_file_path = text_path
    book.audiobook_text_size_bytes = text_size
    book.audiobook_text_sha256 = text_sha
    transition_state(
        book,
        "audiobook_publication_state",
        AUDIOBOOK_PUBLICATION,
        AudiobookPublicationStatus.PARTIAL if ready_count else AudiobookPublicationStatus.PROCESSING,
        context=f"book {book.id}",
    )
    transition_state(
        book,
        "audiobook_pipeline_status",
        AUDIOBOOK_PIPELINE,
        AudiobookPipelineStatus.DIARIZING if characters else AudiobookPipelineStatus.ROSTER_GENERATION,
        context=f"book {book.id}",
    )
    book.audiobook_progress_current = persisted_chapters
    book.audiobook_progress_total = persisted_chapters
    book.audiobook_progress_detail = (
        f"Ingested {persisted_chapters} sections: {new_chapter_count} new, "
        f"{len(changed_chapter_ids)} changed, {len(removed_chapters)} removed"
    )
    await db.commit()
    # Human audiobook tracks point at these chapters; a changed chapter can
    # leave their matches unsafe for synchronized text.
    await refresh_match_reviews(db, book_id=book_id)
    for path in obsolete_paths:
        path.unlink(missing_ok=True)
    (output_dir / "audiobook.epub").unlink(missing_ok=True)
    logger.info(
        "Ingestion complete for book %s: %d sections (%d new, %d changed, %d removed)",
        book_id,
        persisted_chapters,
        new_chapter_count,
        len(changed_chapter_ids),
        len(removed_chapters),
    )
