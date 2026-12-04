"""发送失败后旋转 180 度重发的回归测试。"""

import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from PIL import Image as PILImage

from astrbot_plugin_get_px.pixiv.constants import MAX_IMAGE_COUNT
from astrbot_plugin_get_px.pixiv.delivery import (
    DeliveryMixin,
    DeliveryStatus,
    rotate_image_180,
)
from astrbot_plugin_get_px.pixiv.search import SearchMixin


def _make_png(path: Path) -> str:
    im = PILImage.new("RGB", (2, 1))
    im.putpixel((0, 0), (255, 0, 0))
    im.putpixel((1, 0), (0, 0, 255))
    im.save(path, format="PNG")
    return str(path)


def test_rotate_image_180_flips_pixels_in_place(tmp_path: Path) -> None:
    target = tmp_path / "img.png"
    _make_png(target)
    result = rotate_image_180(str(target))
    assert result == str(target)
    with PILImage.open(target) as im:
        assert im.getpixel((0, 0)) == (0, 0, 255)
        assert im.getpixel((1, 0)) == (255, 0, 0)


def test_rotate_image_180_missing_file_returns_none(tmp_path: Path) -> None:
    assert rotate_image_180(str(tmp_path / "nope.png")) is None


class _ResendHarness(DeliveryMixin):
    pass


class _SendEvent:
    def __init__(self):
        self.sent = []

    def get_sender_id(self):
        return "10001"

    def get_group_id(self):
        return ""

    def get_platform_name(self):
        return "qq_official"

    def plain_result(self, text):
        return f"plain:{text}"

    def chain_result(self, chain):
        return list(chain)

    async def send(self, chain):
        self.sent.append(chain)


@pytest.mark.asyncio
async def test_resend_with_rotation_success(tmp_path: Path) -> None:
    harness = _ResendHarness()
    event = _SendEvent()
    png = _make_png(tmp_path / "px_rotation_ok.png")
    ok = await harness._resend_with_rotation(
        event, path=png, title="标题", illust_id="42"
    )
    assert ok is True
    assert len(event.sent) == 1


@pytest.mark.asyncio
async def test_resend_with_rotation_send_failure_returns_false(tmp_path: Path) -> None:
    class _FailingEvent(_SendEvent):
        async def send(self, chain):
            raise RuntimeError("blocked")

    harness = _ResendHarness()
    event = _FailingEvent()
    png = _make_png(tmp_path / "px_rotation_fail.png")
    assert (
        await harness._resend_with_rotation(
            event, path=png, title="标题", illust_id="42"
        )
        is False
    )
    assert event.sent == []


class _RotationFlowHarness(SearchMixin, DeliveryMixin):
    """驱动 _handle_search 走到发送阶段，下载桩返回真实 PNG 文件。"""

    def __init__(self, png_paths: list[str], *, forward: bool = False):
        self.config = {"p_coin_cost": 0, "random_tag": ""}
        self.image_index = None
        self.checkin_store = None
        self.png_paths = png_paths
        self.forward = forward

    def _cfg_int(self, key, default, lo, hi):
        try:
            val = int(self.config.get(key, default))
        except (TypeError, ValueError):
            return default
        return val if lo <= val <= hi else default

    def _cfg_float(self, key, default, lo, hi):
        try:
            return float(self.config.get(key, default))
        except (TypeError, ValueError):
            return default

    def _cfg_str(self, key, default=""):
        return str(self.config.get(key, default))

    def _cfg_bool(self, key, default):
        return bool(self.config.get(key, default))

    def _check_rate_limit(self, user_id):
        return 0

    def _forward_threshold(self):
        return 0 if self.forward else MAX_IMAGE_COUNT

    async def _content_safety_policy(self, event):
        from astrbot_plugin_get_px.pixiv.safety import ContentSafetyPolicy

        return ContentSafetyPolicy()

    async def _blocked_query_term(self, query, policy=None):
        return ""

    def _filter_manga(self, illusts):
        return illusts

    async def _filter_blacklisted_illusts(self, illusts, policy=None):
        return illusts

    async def _pick_illusts(
        self,
        event,
        illusts,
        pick_count,
        *,
        source_key,
        dedupe_enabled=True,
        raw_count=0,
        **kwargs,
    ):
        return illusts[:pick_count]

    async def _fetch_source_candidates(
        self,
        event,
        tag,
        *,
        count=20,
        offset=0,
        aspect_ratio="",
        use_page_cursor=True,
        feature="normal",
        policy=None,
        request_state=None,
    ):
        illusts = [
            {"id": str(123 + i), "title": f"测试图{i}"}
            for i in range(len(self.png_paths))
        ]
        return illusts, len(illusts), "pixiv:ranking:month"

    class _Downloader:
        def __init__(self, png_paths: list[str]):
            self.png_paths = list(png_paths)

        async def download_for_send(self, *args, **kwargs):
            path = self.png_paths.pop(0)
            return path, "original", 1024

    @property
    def downloader(self):
        if not hasattr(self, "_dl"):
            self._dl = self._Downloader(self.png_paths)
        return self._dl


class _FlowSendEvent(_SendEvent):
    def __init__(self, fail_count: int, *, platform: str = "qq_official"):
        super().__init__()
        self.fail_count = fail_count
        self.platform = platform
        self.calls = 0

    def get_group_id(self):
        return "group:1"

    def get_platform_name(self):
        return self.platform

    def get_self_id(self):
        return "self-bot"

    async def send(self, chain):
        self.calls += 1
        if self.calls <= self.fail_count:
            raise RuntimeError("risk-control blocked")
        self.sent.append(chain)


@pytest.mark.asyncio
async def test_unknown_send_triggers_rotation_resend_and_succeeds(
    tmp_path: Path,
) -> None:
    png = _make_png(tmp_path / "illust.png")
    event = _FlowSendEvent(fail_count=1)
    harness = _RotationFlowHarness([png])
    results = [
        result async for result in harness._handle_search(event, tag="", count_str="1")
    ]
    assert event.calls == 2  # 首次 UNKNOWN + 旋转 180° 重发
    assert len(event.sent) == 1
    assert results == []
    assert not Path(png).exists()  # 确认送达后临时文件已被清理


@pytest.mark.asyncio
async def test_rotation_resend_also_failing_keeps_unknown_status(
    tmp_path: Path,
) -> None:
    png = _make_png(tmp_path / "illust_fail.png")
    event = _FlowSendEvent(fail_count=99)
    harness = _RotationFlowHarness([png])
    harness.checkin_store = AsyncMock()
    harness.config["p_coin_cost"] = 20
    harness.config["checkin_enabled"] = True
    profile = AsyncMock()
    profile.coins = 100
    harness.checkin_store.get_profile = AsyncMock(return_value=profile)

    await harness._execute_search(event, tag="", count_str="1")
    assert event.calls == 2
    assert event.sent == []
    harness.checkin_store.spend_coins.assert_not_awaited()


@pytest.mark.asyncio
async def test_timed_out_send_never_triggers_rotation_resend(
    tmp_path: Path,
) -> None:
    png = _make_png(tmp_path / "illust_timeout.png")
    event = _FlowSendEvent(fail_count=0)
    harness = _RotationFlowHarness([png])
    with patch(
        "astrbot_plugin_get_px.pixiv.execution.send_once",
        AsyncMock(return_value=DeliveryStatus.TIMED_OUT),
    ) as sender:
        result = await harness._execute_search(event, tag="", count_str="1")
    assert sender.await_count == 1
    assert result.delivery == {"timed_out": 1}


@pytest.mark.asyncio
async def test_forward_unknown_send_rotates_all_images_and_resends(
    tmp_path: Path,
) -> None:
    png1 = _make_png(tmp_path / "fwd1.png")
    png2 = _make_png(tmp_path / "fwd2.png")
    event = _FlowSendEvent(fail_count=1, platform="aiocqhttp")
    harness = _RotationFlowHarness([png1, png2], forward=True)
    result = await harness._execute_search(event, tag="", count_str="2")
    assert event.calls == 2
    assert len(event.sent) == 1
    assert result.delivery == {"confirmed": 2}
    assert not Path(png1).exists() and not Path(png2).exists()
