"""无标签请求仅 Pixiv 侧套用 random_tag 默认搜索标签（Lolicon 保持无标签纯随机）。"""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_get_px.pixiv.client import PixivPage
from astrbot_plugin_get_px.pixiv.delivery import DeliveryStatus
from astrbot_plugin_get_px.pixiv.safety import ContentSafetyPolicy
from astrbot_plugin_get_px.pixiv.search import SearchMixin


class _DualSourceHarness(SearchMixin):
    def __init__(self, *, lolicon=None, pixiv=None, config=None):
        self.lolicon_client = lolicon
        self.client = pixiv
        self.image_index = None
        self.checkin_store = None
        self.downloader = None
        self.config = dict(config or {})

    def _cfg_int(self, key, default, lo, hi):
        try:
            val = int(self.config.get(key, default))
        except (TypeError, ValueError):
            return default
        return val if lo <= val <= hi else default

    def _cfg_float(self, key, default, lo, hi):
        try:
            val = float(self.config.get(key, default))
        except (TypeError, ValueError):
            return default
        return val if lo <= val <= hi else default

    def _cfg_str(self, key, default=""):
        return str(self.config.get(key, default))

    def _cfg_bool(self, key, default):
        return bool(self.config.get(key, default))

    def _check_rate_limit(self, user_id):
        return 0

    def _forward_threshold(self):
        return 0

    async def _content_safety_policy(self, event):
        return ContentSafetyPolicy()

    async def _blocked_query_term(self, query, policy=None):
        return ""

    def _filter_manga(self, illusts):
        return illusts

    async def _filter_blacklisted_illusts(self, illusts, policy=None):
        return illusts

    async def _pick_illusts(
        self, event, illusts, pick_count, *, source_key, dedupe_enabled=True, raw_count=0, **kwargs
    ):
        return illusts[:pick_count]

    def _init_client(self):
        pass


class _Event:
    def get_sender_id(self):
        return "10001"

    def get_group_id(self):
        return ""

    def get_platform_name(self):
        return "qq_official"

    def plain_result(self, text):
        return f"plain:{text}"


@pytest.mark.asyncio
async def test_untagged_lolicon_uses_pure_random_while_pixiv_uses_random_tag() -> None:
    lolicon = SimpleNamespace(
        available=True,
        random=AsyncMock(return_value=[]),
        search=AsyncMock(return_value=[]),
    )
    pixiv = SimpleNamespace(
        query_page=AsyncMock(return_value=PixivPage([{"id": "1"}]))
    )
    harness = _DualSourceHarness(
        lolicon=lolicon, pixiv=pixiv, config={"preferred_image_source": "Lolicon"}
    )
    illusts, _, source_key = await harness._fetch_source_candidates(_Event(), "")
    lolicon.random.assert_awaited_once()
    lolicon.search.assert_not_awaited()
    assert illusts == [{"id": "1"}]
    assert source_key == "pixiv:ranking:month"
    query = pixiv.query_page.await_args.args[0]
    assert query.mode == "ranking" and query.ranking_mode == "month"


@pytest.mark.asyncio
async def test_blank_tag_treats_as_untagged_for_both_sources() -> None:
    lolicon = SimpleNamespace(
        available=True,
        random=AsyncMock(return_value=[]),
        search=AsyncMock(return_value=[]),
    )
    pixiv = SimpleNamespace(
        query_page=AsyncMock(return_value=PixivPage([{"id": "2"}]))
    )
    harness = _DualSourceHarness(
        lolicon=lolicon, pixiv=pixiv, config={"preferred_image_source": "Lolicon"}
    )
    results = [
        item async for item in harness._handle_search(_Event(), tag="   ", count_str="1")
    ]
    assert len(results) == 1  # downloader is None -> no images downloaded, but fetch ran
    lolicon.random.assert_awaited_once()
    lolicon.search.assert_not_awaited()
    assert pixiv.query_page.await_args.args[0].mode == "ranking"


@pytest.mark.asyncio
async def test_user_tag_is_passed_to_both_sources() -> None:
    lolicon = SimpleNamespace(
        available=True,
        random=AsyncMock(return_value=[]),
        search=AsyncMock(return_value=[{"id": "10"}]),
    )
    harness = _DualSourceHarness(
        lolicon=lolicon, config={"preferred_image_source": "Lolicon"}
    )
    illusts, _, source_key = await harness._fetch_source_candidates(_Event(), "  原神  ".strip())
    lolicon.search.assert_awaited_once()
    assert lolicon.search.await_args.args[0] == "原神"
    assert illusts == [{"id": "10"}]
    assert source_key == "lolicon:search:原神"


@pytest.mark.asyncio
async def test_custom_random_tag_applies_only_to_pixiv() -> None:
    lolicon = SimpleNamespace(
        available=True,
        random=AsyncMock(return_value=[]),
        search=AsyncMock(return_value=[]),
    )
    pixiv = SimpleNamespace(
        query_page=AsyncMock(return_value=PixivPage([{"id": "3"}]))
    )
    harness = _DualSourceHarness(
        lolicon=lolicon,
        pixiv=pixiv,
        config={"preferred_image_source": "Lolicon", "random_tag": "百合"},
    )
    _, _, source_key = await harness._fetch_source_candidates(_Event(), "")
    lolicon.random.assert_awaited_once()
    lolicon.search.assert_not_awaited()
    assert source_key == "pixiv:search:百合"
    assert pixiv.query_page.await_args.args[0].tag == "百合"


@pytest.mark.asyncio
async def test_blank_random_tag_restores_pixiv_recommended() -> None:
    pixiv = SimpleNamespace(
        query_page=AsyncMock(return_value=PixivPage([{"id": "4"}]))
    )
    harness = _DualSourceHarness(
        pixiv=pixiv,
        config={"preferred_image_source": "Pixiv", "random_tag": ""},
    )
    _, _, source_key = await harness._fetch_source_candidates(_Event(), "")
    assert source_key == "pixiv:recommended"
    assert pixiv.query_page.await_args.args[0].mode == "recommended"


@pytest.mark.asyncio
async def test_image_tool_auto_mode_keeps_lolicon_random_and_pixiv_ranking(tmp_path) -> None:
    from test_image_tools import setup_flow
    from astrbot_plugin_get_px.tools.service import ImageToolService

    plugin, context, _ = await setup_flow(tmp_path, items=1)
    plugin.config["preferred_image_source"] = "Lolicon"
    plugin._fetch_source_candidates = SearchMixin._fetch_source_candidates.__get__(plugin)
    plugin.lolicon_client = SimpleNamespace(
        available=True,
        random=AsyncMock(return_value=[]),
        search=AsyncMock(return_value=[]),
    )
    plugin.client = SimpleNamespace(
        query_page=AsyncMock(return_value=PixivPage([{"id": "5"}]))
    )
    with patch(
        "astrbot_plugin_get_px.pixiv.execution.send_once",
        AsyncMock(return_value=DeliveryStatus.CONFIRMED),
    ):
        summary = await ImageToolService(plugin).image(context, {})
    assert summary["delivery"] == {"confirmed": 1}
    plugin.lolicon_client.random.assert_awaited_once()
    plugin.lolicon_client.search.assert_not_awaited()
    assert plugin.client.query_page.await_args.args[0].mode == "ranking"
