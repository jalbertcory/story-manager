"""The local reproduction command must only update disposable EPUB copies."""

import importlib.util
from pathlib import Path

from bs4 import BeautifulSoup
import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "reproduce-royalroad-update.py"
spec = importlib.util.spec_from_file_location("royalroad_reproduction", SCRIPT)
reproduction = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reproduction)


@pytest.fixture
def source(tmp_path, monkeypatch):
    path = tmp_path / "original.epub"
    path.write_bytes(b"original archive")
    chapters = {"https://www.royalroad.com/fiction/123/test/chapter/1/one": BeautifulSoup("<p>Saved text.</p>", "html.parser")}

    def update_data(file):
        result = [None] * 9
        result[0] = "https://www.royalroad.com/fiction/123"
        result[1] = len(chapters)
        result[7] = dict(chapters)
        return result

    monkeypatch.setattr(reproduction, "get_update_data", update_data)
    monkeypatch.setattr(reproduction, "get_fff_config_paths", lambda: [tmp_path / "personal.ini"])
    return path, chapters


def test_real_update_entrypoint_receives_copy_and_preserves_input(source, tmp_path, monkeypatch, capsys):
    path, chapters = source
    output = tmp_path / "output.epub"

    async def update(url, *, existing_epub_path):
        assert url == "https://www.royalroad.com/fiction/123"
        assert existing_epub_path == output
        assert output.read_bytes() == path.read_bytes()
        output.write_bytes(b"updated archive")
        chapters["https://www.royalroad.com/fiction/123/test/chapter/2/two"] = BeautifulSoup("<p>New text.</p>", "html.parser")
        return output, {}

    monkeypatch.setattr(reproduction, "download_web_novel", update)
    reproduction.reproduce(path, output)
    assert path.read_bytes() == b"original archive"
    assert "1 -> 2 chapters" in capsys.readouterr().out


@pytest.mark.parametrize("output_is_input", [False, True])
def test_refuses_existing_output(source, tmp_path, monkeypatch, output_is_input):
    path, _ = source
    output = path if output_is_input else tmp_path / "existing.epub"
    output.write_bytes(b"existing archive")
    monkeypatch.setattr(reproduction, "download_web_novel", lambda *args, **kwargs: pytest.fail("Attempted update"))
    with pytest.raises(ValueError, match="new file"):
        reproduction.reproduce(path, output)
    assert output.read_bytes() == b"existing archive"


def test_update_failure_keeps_original(source, tmp_path, monkeypatch, capsys):
    path, _ = source
    output = tmp_path / "output.epub"

    async def update(url, *, existing_epub_path):
        raise RuntimeError("Cloudflare blocked the request")

    monkeypatch.setattr(reproduction, "download_web_novel", update)
    with pytest.raises(RuntimeError, match="Cloudflare"):
        reproduction.reproduce(path, output)
    assert path.read_bytes() == b"original archive"
    assert output.read_bytes() == path.read_bytes()
    assert "Input unchanged" in capsys.readouterr().out


def test_detects_lost_chapter_text(source, tmp_path, monkeypatch):
    path, chapters = source

    async def update(url, *, existing_epub_path):
        chapters[next(iter(chapters))] = BeautifulSoup("<p>Replaced text.</p>", "html.parser")
        return existing_epub_path, {}

    monkeypatch.setattr(reproduction, "download_web_novel", update)
    with pytest.raises(RuntimeError, match="chapter text changed"):
        reproduction.reproduce(path, tmp_path / "output.epub")
    assert path.read_bytes() == b"original archive"


def test_accepts_new_chapter_inserted_between_existing_chapters(source, tmp_path, monkeypatch, capsys):
    path, chapters = source
    last = "https://www.royalroad.com/fiction/123/test/chapter/3/three"
    chapters[last] = BeautifulSoup("<p>Third chapter.</p>", "html.parser")

    async def update(url, *, existing_epub_path):
        third = chapters.pop(last)
        chapters["https://www.royalroad.com/fiction/123/test/chapter/2/two"] = BeautifulSoup("<p>New text.</p>", "html.parser")
        chapters[last] = third
        return existing_epub_path, {}

    monkeypatch.setattr(reproduction, "download_web_novel", update)
    reproduction.reproduce(path, tmp_path / "output.epub")
    report = capsys.readouterr().out
    assert "2 -> 3 chapters" in report
    assert "Existing chapter order: preserved" in report


def test_accepts_canonical_chapter_urls_after_slug_change(source, tmp_path, monkeypatch, capsys):
    path, chapters = source

    async def update(url, *, existing_epub_path):
        text = chapters.pop(next(iter(chapters)))
        chapters["https://www.royalroad.com/fiction/123/new-story-slug/chapter/1/new-chapter-slug"] = text
        return existing_epub_path, {}

    monkeypatch.setattr(reproduction, "download_web_novel", update)
    reproduction.reproduce(path, tmp_path / "output.epub")
    assert "1 -> 1 chapters; 0 added" in capsys.readouterr().out


def test_reports_source_reorder_without_rejecting_preserved_text(source, tmp_path, monkeypatch, capsys):
    path, chapters = source
    chapters["https://www.royalroad.com/fiction/123/test/chapter/2/two"] = BeautifulSoup("<p>Second text.</p>", "html.parser")

    async def update(url, *, existing_epub_path):
        reordered = list(chapters.items())[::-1]
        chapters.clear()
        chapters.update(reordered)
        return existing_epub_path, {}

    monkeypatch.setattr(reproduction, "download_web_novel", update)
    reproduction.reproduce(path, tmp_path / "output.epub")
    assert "Existing chapter order: changed to source order" in capsys.readouterr().out


@pytest.mark.parametrize("failure", ["missing", "duplicate", "count"])
def test_rejects_missing_duplicate_or_unidentified_chapters(source, tmp_path, monkeypatch, failure):
    path, chapters = source
    original_reader = reproduction.get_update_data

    async def update(url, *, existing_epub_path):
        if failure == "missing":
            chapters.clear()
        elif failure == "duplicate":
            chapters["https://www.royalroad.com/fiction/chapter/1"] = next(iter(chapters.values()))
        else:

            def wrong_count(file):
                data = original_reader(file)
                data[1] += 1
                return data

            monkeypatch.setattr(reproduction, "get_update_data", wrong_count)
        return existing_epub_path, {}

    monkeypatch.setattr(reproduction, "download_web_novel", update)
    with pytest.raises(
        RuntimeError, match={"missing": "missing", "duplicate": "duplicate chapter", "count": "count"}[failure]
    ):
        reproduction.reproduce(path, tmp_path / "output.epub")
    assert path.read_bytes() == b"original archive"
