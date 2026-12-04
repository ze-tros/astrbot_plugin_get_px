"""「男性向」按会话分级回退 Pixiv 月榜 / R18 周榜的回归测试。"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_get_px.pixiv.client import PixivPage
from astrbot_plugin_get_px.pixiv.safety import ContentSafetyPolicy
from astrbot_plugin_get_px.pixiv.search import SearchMixin


class _RankingClient:
    def __init__(self, pages=None):
        self.calls = []
        self.pages = list(pages or [])

    async def query_page(self, query, continuation=None):
        self.calls.append((query, continuation))
        if self.pages:
            return self.pages.pop(0)
        if query.mode == "ranking":
            offset = (continuation or {}).get("offset", 0)
            return PixivPage([{"id": f"r-{query.ranking_mode}-{offset}"}])
        if query.mode == "search":
            return PixivPage([{"id": f"s-{query.tag}"}])
        return PixivPage([{"id": "rec"}])


class _CursorIndex:
    def __init__(self, cursor=None):
        self.cursor = cursor
        self.resets = []

    async def get_page_cursor(self, scope, source_key, *, feature="normal"):
        return self.cursor

    async def reset_page_cursor(self, scope, source_key, *, feature="normal"):
        self.resets.append((scope, source_key, feature))


class _FetchHarness(SearchMixin):
    def __init__(self, client, image_index=None, config=None):
        self.client = client
        self.image_index = image_index
        self.lolicon_client = None
        self.config = {"preferred_image_source": "Pixiv", **dict(config or {})}

    def _cfg_str(self, key, default=""):
        return str(self.config.get(key, default))

    def _cfg_int(self, key, default, lo, hi):
        try:
            val = int(self.config.get(key, default))
        except (TypeError, ValueError):
            return default
        return val if lo <= val <= hi else default

    def _init_client(self):
        pass


class _Event:
    def get_group_id(self):
        return "group:1"

    def get_sender_id(self):
        return "10001"


async def _fetch(harness, tag, offset=0, use_page_cursor=True, policy=None):
    return await harness._fetch_source_candidates(
        _Event(),
        tag,
        count=20,
        offset=offset,
        use_page_cursor=use_page_cursor,
        policy=policy or ContentSafetyPolicy(),
    )


@pytest.mark.asyncio
async def test_male_tag_uses_month_ranking() -> None:
    client = _RankingClient()
    harness = _FetchHarness(client)
    illusts, raw_count, source_key = await _fetch(harness, "男性向")
    assert len(client.calls) == 1
    query, cont = client.calls[0]
    assert query.mode == "ranking"
    assert query.ranking_mode == "month"
    assert cont == {"offset": 0}
    assert source_key == "pixiv:ranking:month"
    assert illusts == [{"id": "r-month-0"}]
    assert raw_count == 1


@pytest.mark.asyncio
async def test_male_tag_uses_week_r18_ranking_when_general_only_disabled() -> None:
    client = _RankingClient()
    harness = _FetchHarness(client)
    policy = ContentSafetyPolicy(general_only_enabled=False)
    illusts, _, source_key = await _fetch(harness, "男性向", policy=policy)
    query, _ = client.calls[0]
    assert query.mode == "ranking"
    assert query.ranking_mode == "week_r18"
    assert source_key == "pixiv:ranking:week_r18"
    assert illusts == [{"id": "r-week_r18-0"}]


@pytest.mark.asyncio
async def test_male_tag_ranking_uses_page_cursor_offset() -> None:
    client = _RankingClient()
    index = _CursorIndex(cursor={"offset": 60})
    harness = _FetchHarness(client, image_index=index)
    _, _, source_key = await _fetch(harness, "男性向")
    query, cont = client.calls[0]
    assert query.mode == "ranking"
    assert query.ranking_mode == "month"
    assert cont == {"offset": 60}
    assert source_key == "pixiv:ranking:month"


@pytest.mark.asyncio
async def test_ranking_exhausted_page_wraps_cursor_and_refetches() -> None:
    client = _RankingClient(
        pages=[PixivPage([]), PixivPage([{"id": "first-page"}])]
    )
    index = _CursorIndex(cursor={"offset": 300})
    harness = _FetchHarness(client, image_index=index)
    illusts, _, source_key = await _fetch(harness, "男性向")
    assert [(q.mode, q.ranking_mode, c) for q, c in client.calls] == [
        ("ranking", "month", {"offset": 300}),
        ("ranking", "month", {"offset": 0}),
    ]
    assert index.resets == [("group:group:1", "pixiv:ranking:month", "normal")]
    assert illusts == [{"id": "first-page"}]
    assert source_key == "pixiv:ranking:month"


@pytest.mark.asyncio
async def test_other_tag_still_uses_popular_search() -> None:
    client = _RankingClient()
    harness = _FetchHarness(client)
    _, _, source_key = await _fetch(harness, "原神")
    query, cont = client.calls[0]
    assert query.mode == "search"
    assert query.tag == "原神"
    assert query.sort == "popular_desc"
    assert cont == {"offset": 0}
    assert source_key == "pixiv:search:原神"


@pytest.mark.asyncio
async def test_empty_tag_with_blank_random_tag_uses_recommended() -> None:
    client = _RankingClient()
    harness = _FetchHarness(client, config={"random_tag": ""})
    _, _, source_key = await _fetch(harness, "")
    query, _ = client.calls[0]
    assert query.mode == "recommended"
    assert source_key == "pixiv:recommended"
