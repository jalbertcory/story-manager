"""Opt-in live smoke test; only three public chapter bodies are downloaded.

RUN_ROYALROAD_LIVE_TEST=1 .venv/bin/python -m pytest -m integration \
    backend/tests/test_royalroad_anubis_live.py

The chapter list is deliberately limited to simulate a new chapter and a stub.
HTTP, challenge handling, metadata parsing, chapter bodies, and EPUB writing are
real. Files stay in pytest's temporary directory; the user's library is untouched.
Transport settings come from the application's real FanFicFare configuration.
"""

import os

import pytest
from fanficfare.adapters.adapter_royalroadcom import RoyalRoadAdapter
from fanficfare.epubutils import get_update_data

from backend.app.services import royalroad_anubis as anubis, web_novel
from backend.app.services.fanficfare_config import get_fff_config_paths


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_ROYALROAD_LIVE_TEST") != "1", reason="Live Royal Road test is opt-in")
async def test_live_challenged_download_and_lossless_update(tmp_path, monkeypatch):
    source = "https://www.royalroad.com/fiction/74983"
    config_paths = get_fff_config_paths()
    safety_ini = tmp_path / "live-safety.ini"
    safety_ini.write_text(
        "[overrides]\ninclude_images:false\nusername:\npassword:\n" "slow_down_sleep_time:1\nconnect_timeout:30\n"
    )
    # Keep production config discovery and transport settings. Only constrain
    # this test's output, login, images, and request rate for safe live access.
    monkeypatch.setattr(web_novel, "get_fff_config_paths", lambda: [*config_paths, safety_ini])
    monkeypatch.setattr(web_novel, "LIBRARY_PATH", tmp_path / "library")
    selected = [0, 1]
    extract = RoyalRoadAdapter.extractChapterUrlsAndMetadata

    def limited_metadata(adapter):
        extract(adapter)
        remote = adapter.chapterInfos
        assert len(remote) >= 3
        kept = [remote[index] for index in selected]
        old_index = adapter.chapterURLIndex
        adapter.chapterURLIndex = {key: selected.index(index) for key, index in old_index.items() if index in selected}
        adapter.chapterInfos = kept
        adapter.story.setMetadata("numChapters", len(kept))

    monkeypatch.setattr(RoyalRoadAdapter, "extractChapterUrlsAndMetadata", limited_metadata)
    anubis._auth_cookies.clear()
    try:
        downloaded = await web_novel.download_web_novel(source)
        assert downloaded is not None
        path, _ = downloaded
        assert path.is_relative_to(tmp_path)
        original = get_update_data(path)[7]
        assert len(original) == 2
        assert all(chapter.get_text().strip() for chapter in original.values())
        selected[:] = [0, 2]  # Simulate chapter 2 removed and chapter 3 newly published.
        result = await web_novel.download_web_novel(source, existing_epub_path=path)
        assert result is not None and result[0] == path
        updated = get_update_data(path)[7]
        assert len(updated) == 3
        assert list(updated)[:2] == list(original)
        for url, chapter in original.items():
            assert updated[url].get_text() == chapter.get_text()
        assert list(updated.values())[-1].get_text().strip()
    finally:
        anubis._auth_cookies.clear()
