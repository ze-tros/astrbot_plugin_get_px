from __future__ import annotations


from datetime import datetime, timedelta

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from .constants import (
    AIOCQHTTP_PLATFORM,
    DEFAULT_RANDOM_TAG,
    DEFAULT_SEARCH_RECENT_DAYS,
    PIXIV_RANDOM_RANKING_MODE,
    PIXIV_RANDOM_RANKING_R18_MODE,
    SHANGHAI_TZ,
)
from .delivery import log_delivery_error
from .safety import ContentSafetyPolicy, STRICT_CONTENT_SAFETY_POLICY
from .search_result import SearchResult
from .execution import SearchExecution
from .selection import ImageSelection
from .catalog import CandidateStream
from .query import ArtworkQuery, QueryError
from .client import PixivPage, SourceRequest


LOG_PREFIX = "[GetPx]"


class SearchMixin:
    """Search and source-fallback flows."""

    @staticmethod
    def _should_use_forward(
        *, downloaded_count: int, threshold: int, platform_name: str
    ) -> bool:
        return platform_name == AIOCQHTTP_PLATFORM and downloaded_count > threshold

    def _p_unit_cost(self) -> int:
        return self._cfg_int("p_coin_cost", 20, 0, 200)

    def _p_charging_active(self) -> bool:
        return (
            self._p_unit_cost() > 0
            and self._cfg_bool("checkin_enabled", True)
            and getattr(self, "checkin_store", None) is not None
        )

    async def _p_balance_error(
        self, user_id: str, count: int, *, unit_cost: int | None = None
    ) -> str:
        """返回余额不足提示；余额充足或钱包不可用时返回空串。"""
        cost = self._p_unit_cost() if unit_cost is None else unit_cost
        if not user_id or cost <= 0 or count <= 0:
            return ""
        try:
            profile = await self.checkin_store.get_profile(user_id)
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} /p 金币预检失败，本次免检放行: "
                f"error_type={type(exc).__name__}"
            )
            return ""
        total = cost * count
        if profile.coins < total:
            return f"金币不足，需要 {total}，当前只有 {profile.coins}。"
        return ""

    def _ensure_client_or_error(self, event: AstrMessageEvent) -> bool:
        lolicon_client = getattr(self, "lolicon_client", None)
        if lolicon_client and lolicon_client.available:
            return True
        if getattr(self, "client", None) and self.client.api:
            return True
        self._init_client()
        return bool(
            (getattr(self, "lolicon_client", None) and self.lolicon_client.available)
            or getattr(self, "client", None)
        )

    @staticmethod
    def _event_scope(event: AstrMessageEvent) -> str:
        group_id = event.get_group_id()
        if group_id:
            return f"group:{group_id}"
        return f"private:{event.get_sender_id() or ''}"

    @staticmethod
    def _source_key(tag: str, source: str) -> str:
        prefix = "search" if tag.strip() else "random"
        return (
            f"{source}:{prefix}:{tag.strip().casefold()}"
            if tag.strip()
            else f"{source}:random"
        )

    async def _fetch_source_candidates(
        self,
        event: AstrMessageEvent,
        tag: str,
        *,
        count: int = 20,
        offset: int = 0,
        aspect_ratio: str = "",
        use_page_cursor: bool = True,
        feature: str = "normal",
        policy: ContentSafetyPolicy = STRICT_CONTENT_SAFETY_POLICY,
        request_state: SourceRequest | None = None,
    ) -> tuple[list[dict], int, str]:
        """按首选图片源顺序取图，请求失败或无结果时尝试另一源。"""
        state = request_state if request_state is not None else SourceRequest()
        preferred = self._cfg_str("preferred_image_source", "Lolicon").lower()
        if preferred not in ("lolicon", "pixiv"):
            logger.warning(f"{LOG_PREFIX} 首选图片源配置无效，使用默认顺序: preferred_source=lolicon")
            preferred = "lolicon"
        sources = ("pixiv", "lolicon") if preferred == "pixiv" else ("lolicon", "pixiv")
        if state.source:
            sources = (state.source,)
        if getattr(self, "lolicon_client", None) is None and getattr(self, "client", None) is None:
            self._init_client()
        for source_index, source in enumerate(sources):
            fallback_allowed = source_index + 1 < len(sources)
            source_key = self._source_key(tag, source)
            if source == "pixiv":
                pixiv_tag = tag.strip()
                if not pixiv_tag and feature == "normal":
                    pixiv_tag = self._cfg_str(
                        "random_tag", DEFAULT_RANDOM_TAG
                    ).strip()
                use_random_ranking = pixiv_tag == DEFAULT_RANDOM_TAG
                if use_random_ranking:
                    ranking_mode = (
                        PIXIV_RANDOM_RANKING_MODE
                        if policy.general_only_enabled
                        else PIXIV_RANDOM_RANKING_R18_MODE
                    )
                    source_key = f"pixiv:ranking:{ranking_mode}"
                else:
                    source_key = (
                        self._source_key(pixiv_tag, "pixiv")
                        if pixiv_tag
                        else "pixiv:recommended"
                    )
            client = getattr(self, "lolicon_client" if source == "lolicon" else "client", None)
            if client is None or (source == "lolicon" and not client.available):
                logger.debug(f"{LOG_PREFIX} 图片源不可用，跳过请求: source={source}")
                continue
            try:
                if source == "lolicon":
                    method = client.search if tag else client.random
                    illusts = await method(
                        *((tag,) if tag else ()), count=count, aspect_ratio=aspect_ratio,
                        r18=0 if policy.general_only_enabled else 1,
                    )
                    state.next_params, state.exhausted = None, False
                else:
                    continuation = state.next_params if state.source else {"offset": offset}
                    if use_page_cursor and not state.source and offset == 0 and self.image_index is not None:
                        try:
                            continuation = await self.image_index.get_page_cursor(
                                self._event_scope(event), source_key, feature=feature
                            ) or {"offset": 0}
                        except Exception as exc:
                            logger.warning(f"{LOG_PREFIX} 读取 Pixiv 分页游标失败: error_type={type(exc).__name__}")

                    async def _fetch_pixiv_page(cont: dict | None) -> tuple[PixivPage, str]:
                        if use_random_ranking:
                            if hasattr(client, "query_page"):
                                page_res = await client.query_page(
                                    ArtworkQuery(mode="ranking", ranking_mode=ranking_mode),
                                    cont,
                                )
                            else:
                                page_offset = int((cont or {}).get("offset", 0) or 0)
                                page_res = PixivPage(
                                    await client.ranking(ranking_mode, offset=page_offset)
                                )
                            return page_res, "ranking"
                        if pixiv_tag:
                            return await self._query_pixiv_tag_page(client, pixiv_tag, cont), "search"
                        if hasattr(client, "query_page"):
                            page_res = await client.query_page(
                                ArtworkQuery(mode="recommended"), cont
                            )
                        else:
                            page_offset = int((cont or {}).get("offset", 0) or 0)
                            page_res = PixivPage(
                                await client.recommended(offset=page_offset)
                            )
                        return page_res, "recommended"

                    page, query_mode = await _fetch_pixiv_page(continuation)
                    illusts = page.items
                    state.next_params, state.exhausted = page.next_params, page.next_params is None
                    logger.info(
                        f"{LOG_PREFIX} Pixiv 分页候选获取完成: feature={feature} "
                        f"query_mode={query_mode} offset={(continuation or {}).get('offset', 'none')} "
                        f"cursor_keys={','.join((continuation or {}).keys()) or 'none'} "
                        f"candidate_count={len(illusts)} has_next={'yes' if page.next_params is not None else 'no'}"
                    )
                    if use_page_cursor and not illusts and any((continuation or {}).values()) and state.exhausted:
                        if self.image_index is not None:
                            await self.image_index.reset_page_cursor(self._event_scope(event), source_key, feature=feature)
                        if not state.source:
                            logger.info(f"{LOG_PREFIX} Pixiv 起始空页已回到首页: feature={feature}")
                            state.retried_first_page = True
                            page, _ = await _fetch_pixiv_page({"offset": 0})
                            illusts = page.items
                            state.next_params, state.exhausted = page.next_params, page.next_params is None
                            logger.info(f"{LOG_PREFIX} Pixiv 首页重查完成: feature={feature} offset=0 candidate_count={len(illusts)}")
                if illusts or (source == "pixiv" and state.next_params is not None):
                    state.source = source
                    return illusts, len(illusts), source_key
                logger.info(
                    f"{LOG_PREFIX} 图片源未返回候选: source={source} feature={feature} "
                    f"tag_configured={'yes' if tag else 'no'} fallback_allowed={'yes' if fallback_allowed else 'no'}"
                )
            except Exception as exc:
                logger.warning(
                    f"{LOG_PREFIX} 图片源请求失败: source={source} feature={feature} "
                    f"tag_configured={'yes' if tag else 'no'} fallback_allowed={'yes' if fallback_allowed else 'no'} "
                    f"error_type={type(exc).__name__}"
                )
        state.exhausted = True
        return [], 0, source_key

    async def _query_pixiv_tag_page(
        self, client, tag: str, continuation: dict | None
    ) -> PixivPage:
        """标签搜索：限定最近 N 天（默认三年）并按收藏数倒序返回。

        全年代热门排序会返回陈旧经典，限定窗口后优先新图；窗口内一页都
        凑不出时逐级放宽（3 倍窗口直至不限），超冷门标签仍能兜底。
        API 的 popular_desc 与严格收藏排序略有出入，本地按收藏数再排一次。"""
        days = self._cfg_int(
            "search_recent_days", DEFAULT_SEARCH_RECENT_DAYS, 0, 3650
        )
        windows = [None] if days <= 0 else [days, days * 3, None]
        today = datetime.now(SHANGHAI_TZ).date()
        page = PixivPage([])
        for window_days in windows:
            start_date = (
                str(today - timedelta(days=window_days)) if window_days else None
            )
            if hasattr(client, "query_page"):
                query = ArtworkQuery(
                    mode="search",
                    tag=tag,
                    search_target="exact_match_for_tags",
                    sort="popular_desc",
                    start_date=start_date,
                    end_date=str(today),
                )
                page = await client.query_page(query, continuation)
            else:
                offset = int((continuation or {}).get("offset", 0) or 0)
                items = await client.search(
                    tag, offset=offset, start_date=start_date, end_date=str(today)
                )
                page = PixivPage(list(items))
            if page.items or page.next_params is not None:
                break
        sorted_items = sorted(
            page.items,
            key=lambda item: int(item.get("total_bookmarks") or 0),
            reverse=True,
        )
        return PixivPage(sorted_items, page.next_params)

    async def _search_tag_with_window(self, tag: str, offset: int) -> list[dict]:
        page = await self._query_pixiv_tag_page(self.client, tag, {"offset": offset})
        return page.items

    async def _record_image_usage(
        self,
        event: AstrMessageEvent,
        source_key: str,
        illust: dict,
        *,
        feature: str,
        user_id: str = "",
        keep_pending: bool = False,
        owner: str = "",
    ) -> None:
        if self.image_index is None or not source_key:
            return
        illust_id = str(illust.get("id") or "")
        if not illust_id:
            return
        try:
            await self.image_index.record_usage(
                scope=self._event_scope(event),
                source_key=source_key,
                illust_id=illust_id,
                feature=feature,
                user_id=user_id,
                keep_pending=keep_pending,
                owner=owner,
            )
        except Exception as exc:
            log_delivery_error(
                exc,
                context=f"illust_id={illust_id}",
                phase="record_usage",
                delivery_status="confirmed",
            )

    async def _handle_search(
        self,
        event: AstrMessageEvent,
        tag: str,
        count_str: str,
    ):
        """命令展示层；图片发送、清理和结算由共享执行完成。"""
        result = await self._execute_search(event, tag, count_str)
        if result.message:
            yield event.plain_result(result.message)

    async def _execute_search(
        self,
        event: AstrMessageEvent,
        tag: str,
        count_str: str,
        *,
        tool: bool = False,
        result: SearchResult | None = None,
        selection_deadline: float | None = None,
        send_mode: str = "auto",
        selection: ImageSelection | None = None,
        query: ArtworkQuery | None = None,
        rate_limit_checked: bool = False,
    ) -> SearchResult:
        candidate_stream = (
            CandidateStream(
                self, event, query, None, selection or ImageSelection(), delivery=True
            )
            if query is not None and query.mode != "auto"
            else None
        )
        execution = SearchExecution(
            self,
            event,
            tag,
            count_str,
            tool=tool,
            result=result,
            selection_deadline=selection_deadline,
            send_mode=send_mode,
            selection=selection,
            candidate_stream=candidate_stream,
            rate_limit_checked=rate_limit_checked,
        )
        if not self._p_charging_active():
            return await execution.run()
        users = getattr(self, "_paid_image_users", None)
        if users is None:
            users = self._paid_image_users = set()
        user_id = str(event.get_sender_id() or "")
        if user_id in users:
            raise QueryError("busy", "当前已有一笔收费取图正在执行，请稍后另发消息再试。")
        # 检查和登记之间没有 await；标记覆盖余额预检到结算清理完成。
        users.add(user_id)
        try:
            return await execution.run()
        finally:
            users.discard(user_id)
