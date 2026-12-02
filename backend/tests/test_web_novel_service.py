import asyncio
import threading
import zipfile
from pathlib import Path

import pytest
from ebooklib import epub
from lxml import etree
from httpx import ASGITransport, AsyncClient

from backend.app.main import app
from fastapi import HTTPException

from backend.app.services import fanficfare_config, library_paths, web_novel


def create_dummy_epub(filepath: Path, title: str, author: str):
    filepath.parent.mkdir(parents=True, exist_ok=True)
    book = epub.EpubBook()
    book.set_identifier("test-id")
    book.set_title(title)
    book.set_language("en")
    book.add_author(author)

    chapter = epub.EpubHtml(title="Chapter 1", file_name="chap_1.xhtml", lang="en")
    chapter.content = "<h1>Chapter 1</h1><p>Hello world</p>"
    book.add_item(chapter)
    book.spine = ["nav", chapter]
    book.toc = (chapter,)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())

    epub.write_epub(str(filepath), book, {})


def set_dc_source(filepath: Path, source_url: str):
    with zipfile.ZipFile(filepath) as archive:
        container = etree.fromstring(archive.read("META-INF/container.xml"))
        rootfile_path = container.xpath(
            "/u:container/u:rootfiles/u:rootfile",
            namespaces={"u": "urn:oasis:names:tc:opendocument:xmlns:container"},
        )[0].get("full-path")
        package = etree.fromstring(archive.read(rootfile_path))
        package_bytes_by_name = {info.filename: archive.read(info.filename) for info in archive.infolist()}
        infos = archive.infolist()

    metadata = package.xpath(
        "/opf:package/opf:metadata",
        namespaces={"opf": "http://www.idpf.org/2007/opf"},
    )[0]
    source_nodes = package.xpath(
        "/opf:package/opf:metadata/dc:source",
        namespaces={
            "opf": "http://www.idpf.org/2007/opf",
            "dc": "http://purl.org/dc/elements/1.1/",
        },
    )
    if source_nodes:
        source_node = source_nodes[0]
    else:
        source_node = etree.SubElement(metadata, "{http://purl.org/dc/elements/1.1/}source")
    source_node.text = source_url
    package_bytes_by_name[rootfile_path] = etree.tostring(package, encoding="utf-8", xml_declaration=True)

    temp_path = filepath.with_suffix(".tmp.epub")
    with zipfile.ZipFile(temp_path, "w") as archive:
        for info in infos:
            archive.writestr(info, package_bytes_by_name[info.filename])
    temp_path.replace(filepath)


def test_build_lossless_chapter_merge_preserves_stubbed_chapters_and_appends_new_ones():
    existing_urls = [f"https://example.com/chapter/{chapter}" for chapter in range(1, 7)]
    existing_data = {url: {"origchapter": f"Archived chapter {index}"} for index, url in enumerate(existing_urls, start=1)}
    remote_chapters = [
        {"title": f"Chapter {chapter}", "url": f"https://example.com/chapter/{chapter}"} for chapter in (1, 2, 5, 6, 7)
    ]

    merge = web_novel._build_lossless_chapter_merge(
        existing_urls=existing_urls,
        existing_data=existing_data,
        remote_chapters=remote_chapters,
        normalize_url=lambda url: url,
    )

    assert [chapter["url"] for chapter in merge.chapters] == [
        f"https://example.com/chapter/{chapter}" for chapter in range(1, 8)
    ]
    assert [chapter["title"] for chapter in merge.chapters[2:4]] == ["Archived chapter 3", "Archived chapter 4"]
    assert len(merge.historical_ids) == 2
    assert len(merge.new_ids) == 1


def test_build_lossless_chapter_merge_refuses_unrelated_source():
    with pytest.raises(web_novel.LosslessChapterUpdateError, match="no chapters in common"):
        web_novel._build_lossless_chapter_merge(
            existing_urls=["https://example.com/chapter/1"],
            existing_data={},
            remote_chapters=[{"title": "Other", "url": "https://other.example/chapter/2"}],
            normalize_url=lambda url: url,
        )


def test_realign_adapter_chapter_index_after_historical_insert():
    class IndexedAdapter:
        def __init__(self):
            self.chapterInfos = [
                {"url": "https://example.com/chapter/1"},
                {"url": "https://example.com/chapter/3"},
            ]
            self.chapterURLIndex = {"1": 0, "3": 1}

        def normalize_chapterurl(self, url):
            chapter_id = url.rsplit("/", 1)[-1]
            index = self.chapterURLIndex.get(chapter_id)
            return self.chapterInfos[index]["url"] if index is not None else url

    adapter = IndexedAdapter()
    remote = list(adapter.chapterInfos)
    merged = [
        remote[0],
        {"url": "https://example.com/chapter/2"},
        remote[1],
    ]

    web_novel._realign_adapter_chapter_index(adapter, remote, merged)

    assert adapter.chapterURLIndex == {"1": 0, "3": 2}


@pytest.mark.asyncio
async def test_auth_status_remains_responsive_during_epub_source_repair(tmp_path, monkeypatch, mocker):
    """A slow EPUB repair must not block the request needed to reload the UI."""
    monkeypatch.setattr(web_novel, "LIBRARY_PATH", tmp_path)
    existing_epub = tmp_path / "existing.epub"
    create_dummy_epub(existing_epub, "Before", "Author")
    source_url = "https://example.com/story/1"
    loop = asyncio.get_running_loop()
    repair_started = asyncio.Event()
    release_repair = threading.Event()
    repair_finished = threading.Event()
    original_sync = web_novel._sync_epub_source_url

    def slow_source_repair(epub_path, url):
        loop.call_soon_threadsafe(repair_started.set)
        try:
            # Bound the wait so the regression fails instead of hanging pytest.
            release_repair.wait(timeout=3)
            original_sync(epub_path, url)
        finally:
            repair_finished.set()

    monkeypatch.setattr(web_novel, "_sync_epub_source_url", slow_source_repair)
    mocker.patch(
        "backend.app.services.web_novel._run_fff_lossless_update",
        return_value=web_novel._LosslessUpdateResult(
            changed=False,
            preserved_chapter_count=0,
            new_chapter_count=0,
        ),
    )
    refresh = asyncio.create_task(web_novel.download_web_novel(source_url, existing_epub_path=existing_epub))
    try:
        await asyncio.wait_for(repair_started.wait(), timeout=5)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await asyncio.wait_for(client.get("/api/auth/status"), timeout=2)
        assert response.status_code == 200
        assert not repair_finished.is_set(), "UI reload waited for the EPUB repair to finish"
    finally:
        release_repair.set()
        await asyncio.wait_for(refresh, timeout=5)

    assert web_novel._get_epub_source_url(existing_epub) == source_url


@pytest.mark.asyncio
async def test_download_web_novel_existing_epub_uses_lossless_updater_and_user_config(tmp_path, monkeypatch, mocker):
    library_path = tmp_path / "library"
    library_path.mkdir()
    monkeypatch.setattr(web_novel, "LIBRARY_PATH", library_path)

    user_ini = tmp_path / "user-personal.ini"
    user_ini.write_text("[defaults]\nslow_down_sleep_time: 1\n", encoding="utf-8")
    monkeypatch.setenv("FFF_USER_CONFIG_PATH", str(user_ini))

    existing_epub = library_path / "existing.epub"
    create_dummy_epub(existing_epub, "Before", "Author")
    set_dc_source(existing_epub, "https://www.royalroadcdn.com/public/covers-large/33600-stray-cat-strut.jpg?time=1666088451")

    captured_update = {}
    repaired_source = {}

    def fake_lossless_update(source_url, epub_path, config_paths, overwrite):
        captured_update["source_url"] = source_url
        captured_update["epub_path"] = epub_path
        captured_update["config_paths"] = list(config_paths)
        captured_update["overwrite"] = overwrite
        repaired_source["value"] = web_novel._get_epub_source_url(existing_epub)
        create_dummy_epub(existing_epub, "After", "Updated Author")
        return web_novel._LosslessUpdateResult(
            changed=True,
            preserved_chapter_count=0,
            new_chapter_count=1,
        )

    mocker.patch("backend.app.services.web_novel._run_fff_lossless_update", side_effect=fake_lossless_update)
    normalize_mock = mocker.patch("backend.app.services.web_novel.normalize_epub_prose_blocks")

    result = await web_novel.download_web_novel(
        "https://example.com/story/1",
        existing_epub_path=existing_epub,
    )

    assert result is not None
    epub_path, metadata = result
    assert epub_path == existing_epub
    assert metadata == {"title": "After", "author": "Updated Author", "series": None}

    assert captured_update == {
        "source_url": "https://example.com/story/1",
        "epub_path": existing_epub.resolve(),
        "config_paths": [fanficfare_config.APP_DIR / "personal.ini", user_ini],
        "overwrite": False,
    }
    assert repaired_source["value"] == "https://example.com/story/1"
    normalize_mock.assert_called_once_with(existing_epub)


@pytest.mark.asyncio
async def test_download_web_novel_unchanged_lossless_update_returns_none(tmp_path, monkeypatch, mocker):
    library_path = tmp_path / "library"
    library_path.mkdir()
    monkeypatch.setattr(web_novel, "LIBRARY_PATH", library_path)
    monkeypatch.delenv("FFF_USER_CONFIG_PATH", raising=False)

    existing_epub = library_path / "existing.epub"
    create_dummy_epub(existing_epub, "Before", "Author")
    set_dc_source(existing_epub, "https://example.com/story/1")

    mocker.patch(
        "backend.app.services.web_novel._run_fff_lossless_update",
        return_value=web_novel._LosslessUpdateResult(
            changed=False,
            preserved_chapter_count=3,
            new_chapter_count=0,
        ),
    )
    normalize_mock = mocker.patch("backend.app.services.web_novel.normalize_epub_prose_blocks")

    result = await web_novel.download_web_novel(
        "https://example.com/story/1",
        existing_epub_path=existing_epub,
    )

    assert result is None
    normalize_mock.assert_not_called()


def _output_path_from_args(args: list[str]) -> Path:
    template = next(arg for arg in args if arg.startswith("output_filename="))
    return Path(template.removeprefix("output_filename=").replace("${title}-${siteabbrev}_${storyId}${formatext}", ""))


@pytest.fixture
def web_library(tmp_path, monkeypatch):
    library_path = tmp_path / "library"
    library_path.mkdir()
    monkeypatch.setattr(web_novel, "LIBRARY_PATH", library_path)
    monkeypatch.setattr(library_paths, "LIBRARY_PATH", library_path)
    monkeypatch.delenv("FFF_USER_CONFIG_PATH", raising=False)
    return library_path


@pytest.mark.asyncio
async def test_download_web_novel_new_download_uses_private_staging_dir(web_library, mocker):
    captured_args = {}

    def fake_fff_main(args):
        captured_args["args"] = list(args)
        create_dummy_epub(_output_path_from_args(args) / "Fresh Title-rr_123.epub", "Fresh Title", "Fresh Author")
        return 0

    mocker.patch("backend.app.services.web_novel._run_fff_main", side_effect=fake_fff_main)
    normalize_mock = mocker.patch("backend.app.services.web_novel.normalize_epub_prose_blocks")

    result = await web_novel.download_web_novel("https://www.royalroad.com/fiction/123")

    assert result is not None
    epub_path, metadata = result
    output_dir = _output_path_from_args(captured_args["args"])
    assert output_dir.parent == (web_library / ".staging").resolve()
    assert epub_path == output_dir / "Fresh Title-rr_123.epub"
    assert metadata == {"title": "Fresh Title", "author": "Fresh Author", "series": None}
    assert "https://www.royalroad.com/fiction/123" == captured_args["args"][-1]
    normalize_mock.assert_called_once_with(epub_path)


@pytest.mark.asyncio
async def test_download_web_novel_ignores_epubs_written_elsewhere_in_library(web_library, mocker):
    def fake_fff_main(args):
        # Simulates a concurrent upload landing in the library while FanFicFare runs.
        create_dummy_epub(web_library / "Someone Else.epub", "Other", "Other Author")
        return 0

    mocker.patch("backend.app.services.web_novel._run_fff_main", side_effect=fake_fff_main)

    with pytest.raises(HTTPException) as exc_info:
        await web_novel.download_web_novel("https://www.royalroad.com/fiction/123", overwrite=True)

    assert exc_info.value.status_code == 500
    assert (web_library / "Someone Else.epub").exists()
    assert list((web_library / ".staging").iterdir()) == []


@pytest.mark.asyncio
async def test_download_web_novel_failure_removes_staging_dir(web_library, mocker):
    def fake_fff_main(args):
        create_dummy_epub(_output_path_from_args(args) / "Partial.epub", "Partial", "Author")
        return 1

    mocker.patch("backend.app.services.web_novel._run_fff_main", side_effect=fake_fff_main)

    with pytest.raises(HTTPException):
        await web_novel.download_web_novel("https://www.royalroad.com/fiction/123")

    assert list((web_library / ".staging").iterdir()) == []


@pytest.mark.asyncio
async def test_cancelled_download_holds_lock_until_fanficfare_finishes(web_library, mocker):
    started = threading.Event()
    release = threading.Event()

    def fake_fff_main(args):
        started.set()
        release.wait(timeout=5)
        return 1

    mocker.patch("backend.app.services.web_novel._run_fff_main", side_effect=fake_fff_main)

    task = asyncio.create_task(web_novel.download_web_novel("https://www.royalroad.com/fiction/123"))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    await asyncio.sleep(0.05)

    assert not task.done()
    assert web_novel._fff_lock.locked()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not web_novel._fff_lock.locked()


def test_place_downloaded_epub_keeps_existing_library_files(web_library):
    immutable, current = library_paths.build_book_paths("Story-rr_1.epub", "Author")
    current.write_bytes(b"existing book")
    staging = Path(web_novel.tempfile.mkdtemp(prefix="fff-", dir=library_paths.library_staging_dir()))
    downloaded = staging / "Story-rr_1.epub"
    downloaded.write_bytes(b"new download")

    new_immutable, new_current = web_novel._place_downloaded_epub(downloaded, "Author")

    assert current.read_bytes() == b"existing book"
    assert new_current.name == "Story-rr_1 - 2.epub"
    assert new_immutable.read_bytes() == b"new download"
    assert new_current.read_bytes() == b"new download"
    assert not staging.exists()


def test_get_fff_config_paths_prefers_local_repo_override(tmp_path, monkeypatch):
    app_dir = tmp_path / "backend" / "app"
    app_dir.mkdir(parents=True)
    (app_dir / "personal.ini").write_text("[defaults]\nwrite_raw_metadata: true\n", encoding="utf-8")

    local_user_ini = tmp_path / "config" / "fanficfare" / "personal.ini"
    local_user_ini.parent.mkdir(parents=True)
    local_user_ini.write_text("[defaults]\nslow_down_sleep_time: 1\n", encoding="utf-8")

    monkeypatch.setattr(fanficfare_config, "APP_DIR", app_dir)
    monkeypatch.setattr(
        fanficfare_config,
        "_DEFAULT_USER_PERSONAL_INI_CANDIDATES",
        (
            local_user_ini,
            tmp_path / "missing-docker-path.ini",
        ),
    )
    monkeypatch.delenv("FFF_USER_CONFIG_PATH", raising=False)

    config_paths = fanficfare_config.get_fff_config_paths()

    assert config_paths == [app_dir / "personal.ini", local_user_ini]


@pytest.mark.parametrize("opaque_id", [None, 0, ("edition", 3)])
def test_realign_preserves_opaque_adapter_keys(opaque_id):
    from types import SimpleNamespace

    adapter = SimpleNamespace(chapterURLIndex={opaque_id: 0}, normalize_chapterurl=lambda url: url)
    remote = [{"url": "https://example.com/current"}]
    web_novel._realign_adapter_chapter_index(adapter, remote, [{"url": "https://example.com/history"}, *remote])
    assert adapter.chapterURLIndex == {opaque_id: 1}


def test_merge_keeps_unknown_adapter_metadata_and_detaches_mutable_values():
    url = "https://example.com/chapter"
    remote = [{"url": url, "title": "Current", "adapter_metadata": {"edition": [1, 2]}}]
    merge = web_novel._build_lossless_chapter_merge([url], {}, remote, lambda value: value)
    assert merge.chapters == remote
    merge.chapters[0]["adapter_metadata"]["edition"].append(3)
    assert remote[0]["adapter_metadata"] == {"edition": [1, 2]}


@pytest.mark.parametrize("chapter", [{"url": 12}, {"url": "https://example.com", "title": []}])
def test_merge_rejects_malformed_chapter_identity_without_mutating_source(chapter):
    import copy

    before = copy.deepcopy(chapter)
    with pytest.raises(web_novel.LosslessChapterUpdateError):
        web_novel._build_lossless_chapter_merge([], {}, [chapter], lambda value: value)
    assert chapter == before


@pytest.mark.parametrize("field,value", [("title", []), ("creator", 12), ("series", {})])
def test_epub_metadata_rejects_nontext_fields(mocker, field, value):
    values = {"title": "Title", "creator": "Author", "series": "Series", field: value}
    book = mocker.Mock()
    book.get_metadata.side_effect = lambda namespace, name: [(values[name], {})]
    mocker.patch.object(web_novel.epub, "read_epub", return_value=book)
    with pytest.raises(ValueError, match="must be text"):
        web_novel._read_epub_metadata(Path("unused.epub"))


def test_epub_metadata_preserves_text_and_optional_tags(tmp_path, mocker):
    path = tmp_path / "metadata.epub"
    create_dummy_epub(path, "A title", "An author")
    mocker.patch.object(web_novel, "get_epub_tag_metadata", return_value={"genre_tags": ["Fantasy"], "source_tags": []})
    assert web_novel._read_epub_metadata(path) == {
        "title": "A title",
        "author": "An author",
        "series": None,
        "genre_tags": ["Fantasy"],
    }
