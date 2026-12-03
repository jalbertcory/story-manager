#!/usr/bin/env python3
"""Run a real Royal Road update against a disposable copy of an existing EPUB.

Uses the application's normal FanFicFare configuration, including
FFF_USER_CONFIG_PATH. Run with the project's .venv/bin/python.
"""

import argparse
import asyncio
import hashlib
from pathlib import Path
import re
import shutil
import sys
import tempfile
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fanficfare import adapters, cli  # noqa: E402
from fanficfare.epubutils import get_update_data  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from backend.app.logging_config import redact_text  # noqa: E402
from backend.app.services.fanficfare_config import get_fff_config_paths  # noqa: E402
from backend.app.services.royalroad_anubis import is_royalroad, royalroad_cli_options  # noqa: E402
from backend.app.services.web_novel import download_web_novel  # noqa: E402


def file_hash(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def chapter_normalizer(source_url, config_paths, urls):
    args = []
    for path in config_paths:
        args.extend(["-c", str(path)])
    options, _ = cli.mkParser(False).parse_args(args + royalroad_cli_options(source_url))
    configuration = cli.get_configuration(source_url, None, None, options)
    adapter = adapters.getAdapter(configuration, source_url)
    # RoyalRoadAdapter normalizes URLs only for IDs in its chapter index. Seed
    # that index from both EPUBs; this needs no live requests or metadata fetch.
    # Its own normalizer still validates each full URL's accepted pattern.
    ids = dict.fromkeys(
        match.group(1)
        for url in urls
        if is_royalroad(url)
        if (match := re.search(r"/chapter/(\d+)(?:/|$)", urlsplit(url).path))
    )
    adapter.chapterInfos = [{"url": f"https://www.royalroad.com/fiction/chapter/{chapter_id}"} for chapter_id in ids]
    adapter.chapterURLIndex = {chapter_id: index for index, chapter_id in enumerate(ids)}
    return adapter.normalize_chapterurl


def indexed_chapters(update_data, normalize_url, label):
    chapters = update_data[7]
    if update_data[1] != len(chapters):
        raise RuntimeError(f"Validation failed: {label} chapter count does not match identifiable URLs.")
    indexed = {}
    for url, chapter in chapters.items():
        chapter_id = (normalize_url(url) or url).strip()
        if chapter_id in indexed:
            raise RuntimeError(f"Validation failed: {label} contains duplicate chapter identity {chapter_id}.")
        indexed[chapter_id] = chapter
    return indexed


def reproduce(source_path: Path, output_path: Path | None = None, source_url: str | None = None) -> None:
    source_path = source_path.resolve(strict=True)
    original_hash = file_hash(source_path)
    old_data = get_update_data(source_path)
    original = old_data[7]
    if not original or old_data[1] != len(original):
        raise ValueError("Input must be an immutable FanFicFare EPUB with identifiable chapter URLs.")
    source_url = source_url or old_data[0]
    if not source_url or not is_royalroad(source_url):
        raise ValueError("Input must have a Royal Road source URL, or supply --source.")

    if output_path is None:
        root = ROOT / ".run" / "royalroad"
        root.mkdir(parents=True, exist_ok=True)
        output_path = Path(tempfile.mkdtemp(prefix="update-", dir=root)) / source_path.name
    else:
        output_path = output_path.resolve()
        if output_path == source_path or output_path.exists():
            raise ValueError("Output must be a new file, separate from the input EPUB.")
        output_path.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation also protects against another process creating the file
    # after the existence check. The application receives only this copy.
    with source_path.open("rb") as source, output_path.open("xb") as target:
        shutil.copyfileobj(source, target)

    config_paths = get_fff_config_paths()
    print("Configuration:", " -> ".join(str(path) for path in config_paths), flush=True)
    print(f"Source: {source_url}\nCopy: {output_path}\nExisting chapters: {len(original)}", flush=True)
    try:
        result = asyncio.run(download_web_novel(source_url, existing_epub_path=output_path))
        updated_data = get_update_data(output_path)
        normalize_url = chapter_normalizer(source_url, config_paths, [*original, *updated_data[7]])
        original_by_id = indexed_chapters(old_data, normalize_url, "input EPUB")
        updated = indexed_chapters(updated_data, normalize_url, "updated EPUB")
        missing = original_by_id.keys() - updated.keys()
        if missing:
            raise RuntimeError(f"Validation failed: {len(missing)} existing chapters are missing.")
        for chapter_id, chapter in original_by_id.items():
            old_text = " ".join(chapter.get_text().split())
            new_text = " ".join(updated[chapter_id].get_text().split())
            if old_text != new_text:
                raise RuntimeError(f"Validation failed: existing chapter text changed at {chapter_id}.")
        old_order_preserved = [chapter_id for chapter_id in updated if chapter_id in original_by_id] == list(original_by_id)
        print(
            f"{'Updated' if result is not None else 'Already current'}: {len(original)} -> {len(updated)} chapters; "
            f"{len(updated) - len(original)} added; all existing chapter identities and text preserved "
            "(ignoring whitespace differences).",
            flush=True,
        )
        print("Existing chapter order: " + ("preserved" if old_order_preserved else "changed to source order"), flush=True)
    finally:
        if file_hash(source_path) != original_hash:
            raise RuntimeError("Validation failed: the input EPUB changed during reproduction.")
        print(f"Input unchanged (SHA-256): {original_hash}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("epub", type=Path, help="Existing immutable FanFicFare EPUB; never modified")
    parser.add_argument("--output", type=Path, help="New output file; defaults to a fresh directory in .run/royalroad")
    parser.add_argument("--source", help="Royal Road source URL, if absent from the EPUB")
    args = parser.parse_args()
    try:
        reproduce(args.epub, args.output, args.source)
    except Exception as exc:
        detail = str(exc.detail) if isinstance(exc, HTTPException) else str(exc)
        print("Update failed: " + redact_text(detail), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
