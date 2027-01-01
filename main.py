from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import re
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.platform import MessageType
from astrbot.api.star import Context, Star
from astrbot.api.web import error_response, json_response, request
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.star.star_tools import StarTools
from astrbot.core.utils.astrbot_path import get_astrbot_data_path, get_astrbot_temp_path

from . import china_service as service
from .china_client import (
    AlertEvent,
    CWAAlertBatchError,
    CWAClient,
    CWAClientError,
    WeatherForecast,
)
from .circuit_breaker import TargetCircuitBreaker
from .science_fiction_cities import SCI_FI_CITIES, SciFiCity
from .seen_store import SeenEventsStore
from .taiwan_client import TaiwanAuthError, TaiwanClient, TaiwanClientError

logger = logging.getLogger("astrbot")

PLUGIN_NAME = "astrbot_plugin_cwa_alert"
SETTINGS_KEY = "settings_v1"
GROUPS_KEY = "known_groups_v1"
SOURCE_STATE_KEY = "source_state_v1"
SEEN_EVENTS_KEY = "seen_events_v1"
DELIVERY_STATUS_KEY = "delivery_status_v1"

#: A region whose forecast could not be fetched is retried only after this delay.
WEATHER_REGION_BACKOFF_SECONDS = 600

#: ``key=value`` / ``key: value`` pairs that carry credentials.
_SENSITIVE_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)\b(authorization|api[_-]?key|apikey|access[_-]?token|auth[_-]?token|token)"
    r"\s*[=:]\s*"
    r"(?:bearer\s+)?"
    r"([^\s&'\"]+)"
)

#: A bare ``Bearer <token>`` header value without a recognizable key.
_SENSITIVE_BEARER_PATTERN = re.compile(r"(?i)\bbearer\s+([^\s&'\",;]+)")



class CWAAlertPlugin(Star):
    """Broadcast mainland China weather forecasts and alerts to AstrBot groups."""

    def __init__(self, context: Context, config: Any = None) -> None:
        """Initialize the plugin and register dashboard APIs.

        Args:
            context: AstrBot plugin context.
            config: AstrBotConfig parsed from ``_conf_schema.json``.
        """
        super().__init__(context)
        self.config = config
        self._settings: dict[str, Any] = service.default_settings()
        self._groups: list[dict[str, Any]] = []
        self._source_state: dict[str, Any] = service.default_source_state()
        self._seen_store = SeenEventsStore(self._seen_db_path())
        self._circuit_breaker = TargetCircuitBreaker()
        self._delivery_status: dict[str, Any] = {}
        self._client: CWAClient | None = None
        self._taiwan_client: TaiwanClient | None = None
        self._next_taiwan_poll_at = 0.0
        self._poll_task: asyncio.Task[None] | None = None
        self._state_lock = asyncio.Lock()
        # Dedicated lock for every ``_source_state`` write.  The background
        # poller and the dashboard save both read-modify-write this mapping, so
        # changes are merged into the latest copy inside this critical section
        # instead of replacing the whole block.  It is never held across a
        # network request.
        self._source_state_lock = asyncio.Lock()
        self._next_alert_poll_at = 0.0
        self._next_weather_attempt_at = 0.0
        # In-process retry backoff for failed (target, region) forecasts so a
        # region without weather data is not retried on every poll tick.
        self._weather_region_backoff: dict[tuple[str, str], float] = {}
        self._started_at = datetime.now(service.TAIPEI_TIMEZONE)
        self._last_loop_error: str | None = None
        self._last_alert_poll_at: str | None = None
        self._register_web_apis()

    def _register_web_apis(self) -> None:
        """Register authenticated Plugin Page endpoints."""
        routes = (
            ("state", self.page_state, ["GET"], "读取气象播报状态"),
            ("settings", self.page_save_settings, ["POST", "PUT"], "保存气象播报设置"),
            ("source/test", self.page_test_source, ["POST"], "测试中央气象台数据来源"),
            ("taiwan/test", self.page_test_taiwan, ["POST"], "测试台湾中央气象署数据来源"),
            ("preview", self.page_preview, ["POST"], "预览气象播报内容"),
            ("test-send", self.page_test_send, ["POST"], "发送群组测试消息"),
            ("targets/delete", self.page_delete_target, ["POST"], "移除已登记群组"),
            (
                "targets/<target_id>",
                self.page_delete_target,
                ["DELETE"],
                "移除已登记群组",
            ),
        )
        for suffix, handler, methods, description in routes:
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/{suffix}", handler, methods, description
            )

    async def initialize(self) -> None:
        """Load persisted state and start the single scheduler task."""
        if self._poll_task and not self._poll_task.done():
            logger.warning("中央气象台播报排程已在执行，略過重複启动。")
            return
        self._settings = self._load_settings(
            await self.get_kv_data(SETTINGS_KEY, service.default_settings())
        )
        self._groups = self._load_groups(await self.get_kv_data(GROUPS_KEY, []))
        self._sync_manual_targets(self._settings)
        source_state = await self.get_kv_data(
            SOURCE_STATE_KEY, service.default_source_state()
        )
        self._source_state = service.default_source_state()
        if isinstance(source_state, Mapping):
            self._source_state.update(dict(source_state))
        self._last_alert_poll_at = self._source_state.get("last_alert_poll_at")
        retention_days = int(self._settings.get("state_retention_days") or 30)
        max_entries = int(self._settings.get("state_max_entries") or 2000)
        await self._seen_store.initialize()
        legacy_seen = await self.get_kv_data(SEEN_EVENTS_KEY, {})
        if isinstance(legacy_seen, Mapping) and legacy_seen:
            migrated = await self._seen_store.import_legacy_mapping(
                legacy_seen,
                retention_days=retention_days,
                max_entries=max_entries,
            )
            logger.info("中央气象台播报：已将 %s 条历史去重记录迁移至 seen_events.db。", migrated)
        else:
            await self._seen_store.prune(
                retention_days=retention_days,
                max_entries=max_entries,
            )
        # Clear legacy KV key so data_v4.db stops bloating.
        delete_kv = getattr(self, "delete_kv_data", None)
        if callable(delete_kv):
            with suppress(Exception):
                await delete_kv(SEEN_EVENTS_KEY)
        elif isinstance(legacy_seen, Mapping) and legacy_seen:
            with suppress(Exception):
                await self.put_kv_data(SEEN_EVENTS_KEY, {})
        delivery_status = await self.get_kv_data(DELIVERY_STATUS_KEY, {})
        self._delivery_status = service.prune_delivery_status(
            delivery_status if isinstance(delivery_status, Mapping) else {},
            retention_days=retention_days,
            max_entries=max_entries,
        )
        self._client = self._new_client()
        self._poll_task = asyncio.create_task(
            self._poll_loop(), name=f"{PLUGIN_NAME}:poller"
        )

    async def terminate(self) -> None:
        """Stop background work, persist state, and close network resources."""
        task = self._poll_task
        self._poll_task = None
        if task and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        try:
            await self._persist_runtime_state()
        except Exception as exc:
            logger.error("保存中央气象台播报执行状态失敗：%s", self._safe_error(exc))
        with suppress(Exception):
            await self._seen_store.close()
        client = self._client
        self._client = None
        if client is not None:
            try:
                await client.close()
            except Exception as exc:
                logger.error(
                    "关閉中央气象台网路工作阶段失敗：%s", self._safe_error(exc)
                )
        with suppress(Exception):
            await self._drop_taiwan_client()
        temp_dir = self._temp_directory()
        if temp_dir.exists():
            for pattern in ("*.png", "*.part"):
                for path in temp_dir.glob(pattern):
                    with suppress(OSError):
                        path.unlink()

    def _load_settings(self, value: Any) -> dict[str, Any]:
        settings, source, error = service.resolve_settings(value, self.config)
        if source == "saved":
            logger.error(
                "插件配置页设置无效，已忽略该配置并沿用已保存设置：%s", error
            )
        elif source == "defaults":
            logger.error("气象播报设置无效，已改用停用的预设值：%s", error)
        return settings

    def _load_groups(self, value: Any) -> list[dict[str, Any]]:
        try:
            return service.normalize_group_registry(value)
        except service.ValidationError as exc:
            logger.error("已登记群组数据无效，已使用空清单：%s", exc)
            return []

    def _new_client(self) -> CWAClient:
        settings = self._settings or service.default_settings()
        return CWAClient(
            api_key=service.effective_api_key(settings),
            timeout_seconds=int(settings.get("request_timeout_seconds") or 15),
            request_attempts=int(settings.get("request_attempts") or 3),
        )

    def _client_instance(self) -> CWAClient:
        if self._client is None:
            self._client = self._new_client()
        self._client.api_key = service.effective_api_key(self._settings)
        return self._client

    def _new_taiwan_client(self) -> TaiwanClient:
        settings = self._settings or service.default_settings()
        return TaiwanClient(
            service.effective_api_key(settings),
            timeout_seconds=int(settings.get("request_timeout_seconds") or 15),
            request_attempts=int(settings.get("request_attempts") or 3),
        )

    async def _drop_taiwan_client(self) -> None:
        client = self._taiwan_client
        self._taiwan_client = None
        if client is not None:
            with suppress(Exception):
                await client.close()

    async def _taiwan_client_instance(self) -> TaiwanClient:
        key = service.effective_api_key(self._settings)
        client = self._taiwan_client
        if client is None or getattr(client, "_api_key_fingerprint", None) != key:
            await self._drop_taiwan_client()
            client = self._new_taiwan_client()
            client._api_key_fingerprint = key  # type: ignore[attr-defined]
            self._taiwan_client = client
        return client

    async def _poll_taiwan_alerts(self, monotonic_now: float | None = None) -> None:
        """Poll the Taiwan CWA source without ever affecting mainland polling."""

        if not bool(self._settings.get("taiwan_enabled")):
            return
        now = time.monotonic() if monotonic_now is None else monotonic_now
        if now < self._next_taiwan_poll_at:
            return
        interval = int(
            self._settings.get(
                "taiwan_poll_interval_seconds",
                service.DEFAULT_TAIWAN_POLL_INTERVAL_SECONDS,
            )
        )
        self._next_taiwan_poll_at = now + max(60, interval)
        if not service.effective_api_key(self._settings):
            await self._commit_source_state(
                transform=lambda state: service.update_taiwan_state(
                    state,
                    succeeded=False,
                    error="尚未设置中央气象署开放数据授权码。",
                )
            )
            return
        try:
            client = await self._taiwan_client_instance()
            events = await client.fetch_alerts()
        except (TaiwanAuthError, TaiwanClientError) as exc:
            error_text = self._safe_error(exc)
            if isinstance(exc, TaiwanAuthError):
                await self._drop_taiwan_client()
            await self._commit_source_state(
                transform=lambda state: service.update_taiwan_state(
                    state,
                    succeeded=False,
                    error=error_text,
                )
            )
            logger.warning("台湾气象预警轮询失败（不影响大陆播报）：%s", error_text)
            return
        except Exception as exc:  # pragma: no cover - defensive
            error_text = self._safe_error(exc)
            await self._commit_source_state(
                transform=lambda state: service.update_taiwan_state(
                    state,
                    succeeded=False,
                    error=error_text,
                )
            )
            logger.warning("台湾气象预警轮询异常：%s", error_text)
            return

        await self._commit_source_state(
            transform=lambda state: service.update_taiwan_state(
                state, succeeded=True
            )
        )
        partial_failure = getattr(client, "last_failure", None)
        baseline_only = not bool(self._source_state.get("taiwan_alerts_baselined"))
        await self._dispatch_alert_events(events, baseline_only=baseline_only)
        updates: dict[str, Any] = {"taiwan_alerts_baselined": True}
        if partial_failure:
            updates["last_taiwan_error"] = str(partial_failure)[:500]
        await self._commit_source_state(updates)
        if bool(self._settings.get("verbose_logging")):
            logger.info(
                "台湾气象预警轮询完成：有效预警=%s，时间=%s",
                len(events),
                self._source_state.get("last_taiwan_success_at"),
            )

    def _seen_db_path(self) -> Path:
        try:
            data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
        except Exception:
            data_dir = Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME
        return data_dir / "seen_events.db"

    def _temp_directory(self) -> Path:
        return Path(get_astrbot_temp_path()) / PLUGIN_NAME

    async def _persist_runtime_state(self) -> None:
        self._prune_pending_typhoon_images()
        await self._commit_source_state()
        with suppress(Exception):
            await self._seen_store.prune(
                retention_days=int(self._settings.get("state_retention_days") or 30),
                max_entries=int(self._settings.get("state_max_entries") or 2000),
            )
        await self.put_kv_data(DELIVERY_STATUS_KEY, self._delivery_status)

    def _stage_source_state(
        self,
        updates: Mapping[str, Any] | None = None,
        *,
        remove: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Apply one synchronous source-state change.

        The change is merged into the live mapping, so keys written by another
        task are never dropped.  This method contains no ``await`` and is
        therefore atomic with respect to the event loop.
        """

        state = self._source_state
        if updates:
            state.update(dict(updates))
        for key in remove:
            state.pop(key, None)
        return state

    async def _commit_source_state(
        self,
        updates: Mapping[str, Any] | None = None,
        *,
        remove: Sequence[str] = (),
        transform: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Merge and persist one source-state change inside a critical section.

        Args:
            updates: Keys to merge into the latest source state.
            remove: Keys to drop from the latest source state.
            transform: Optional callable deriving a new state from the latest
                copy (for example :func:`service.update_source_state`).
            persist: Whether to write the merged state to plugin KV storage.

        Returns:
            The merged source-state copy.

        The lock is deliberately not held across any network request, and
        ``put_kv_data`` only touches local KV storage.
        """

        async with self._source_state_lock:
            state = dict(self._source_state)
            if transform is not None:
                state = dict(transform(state))
            if updates:
                state.update(dict(updates))
            for key in remove:
                state.pop(key, None)
            self._source_state = state
            snapshot = dict(state)
            if persist:
                await self.put_kv_data(SOURCE_STATE_KEY, snapshot)
        return snapshot

    @staticmethod
    def _event_field(event: Any, name: str) -> Any:
        """Read one warning field from an ``AlertEvent`` or a mapping."""

        if isinstance(event, Mapping):
            return event.get(name)
        return getattr(event, name, None)

    def _format_alert_message(
        self,
        event: Any,
        *,
        title_prefix: str | None = None,
        source_label: str | None = None,
    ) -> str:
        """Format one warning message exactly like the configured broadcast."""

        return service.format_alert_event(
            event,
            title_prefix=(
                self._settings.get("alert_title_prefix")
                if title_prefix is None
                else title_prefix
            ),
            source_label=source_label,
            send_source_footer=bool(
                self._settings.get("send_source_footer", True)
            ),
        )

    async def _poll_loop(self) -> None:
        while True:
            try:
                if self._settings.get("enabled"):
                    await self._retry_pending_typhoon_images()
                    monotonic_now = time.monotonic()
                    if monotonic_now >= self._next_alert_poll_at:
                        interval = int(
                            self._settings.get(
                                "poll_interval_seconds",
                                service.DEFAULT_POLL_INTERVAL_SECONDS,
                            )
                        )
                        self._next_alert_poll_at = monotonic_now + interval
                        await self._poll_alerts()
                    await self._poll_taiwan_alerts(monotonic_now)
                    await self._send_due_forecasts()
                self._last_loop_error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_loop_error = self._safe_error(exc)
                logger.error("中央气象台播报排程失敗：%s", self._last_loop_error)
            await asyncio.sleep(15)

    async def _poll_alerts(self) -> None:
        had_force_baseline = bool(self._source_state.get("force_alert_baseline"))
        decision = service.select_data_source(self._settings, self._source_state)
        source = decision.active_source
        if source == "unavailable":
            await self._commit_source_state({"last_api_error": decision.reason})
            return

        events: Sequence[AlertEvent] = ()
        partial_events: Sequence[AlertEvent] = ()
        api_error: BaseException | None = None
        should_try_api = source == "api" or decision.is_fallback
        if should_try_api:
            try:
                events = await self._client_instance().fetch_api_alerts()
            except CWAAlertBatchError as exc:
                partial_events = exc.partial_events
                api_error = exc
                await self._commit_source_state(
                    transform=lambda state: service.update_source_state(
                        self._settings,
                        state,
                        source="api",
                        succeeded=False,
                        error=self._safe_error(exc),
                    )
                )
            except Exception as exc:
                api_error = exc
                await self._commit_source_state(
                    transform=lambda state: service.update_source_state(
                        self._settings,
                        state,
                        source="api",
                        succeeded=False,
                        error=self._safe_error(exc),
                    )
                )
            else:
                await self._commit_source_state(
                    transform=lambda state: service.update_source_state(
                        self._settings,
                        state,
                        source="api",
                        succeeded=True,
                    )
                )
                source = "api"

        if api_error is not None:
            next_decision = service.select_data_source(
                self._settings, self._source_state
            )
            use_rss = decision.is_fallback or next_decision.active_source == "rss"
            if use_rss:
                try:
                    events = await self._fetch_alert_source("rss")
                except Exception as rss_exc:
                    await self._commit_source_state(
                        transform=lambda state: service.update_source_state(
                            self._settings,
                            state,
                            source="rss",
                            succeeded=False,
                            error=self._safe_error(rss_exc),
                        )
                    )
                    if partial_events:
                        await self._dispatch_alert_events(
                            partial_events,
                            baseline_only=bool(
                                self._source_state.get("force_alert_baseline")
                            ),
                        )
                        self._record_alert_poll_metadata("api", len(partial_events))
                        await self._commit_source_state({"last_alert_source": "api"})
                    await self._persist_runtime_state()
                    logger.warning(
                        "气象预警轮询备用接口失败（已记录状态）：%s",
                        self._safe_error(rss_exc),
                    )
                    return
                source = "rss"
                await self._commit_source_state(
                    transform=lambda state: service.update_source_state(
                        self._settings,
                        state,
                        source="rss",
                        succeeded=True,
                    )
                )
            elif partial_events:
                events = partial_events
                partial_events = ()
                source = "api"
            else:
                await self._commit_source_state()
                logger.warning(
                    "气象预警轮询主接口失败：%s",
                    self._safe_error(api_error),
                )
                return
        elif not should_try_api:
            try:
                events = await self._fetch_alert_source(source)
            except Exception as exc:
                await self._commit_source_state(
                    transform=lambda state: service.update_source_state(
                        self._settings,
                        state,
                        source=source,
                        succeeded=False,
                        error=self._safe_error(exc),
                    )
                )
                logger.warning(
                    "气象预警轮询失败（来源=%s）：%s",
                    source,
                    self._safe_error(exc),
                )
                return
            await self._commit_source_state(
                transform=lambda state: service.update_source_state(
                    self._settings,
                    state,
                    source=source,
                    succeeded=True,
                )
            )

        force_baseline = bool(self._source_state.get("force_alert_baseline"))
        if partial_events:
            await self._dispatch_alert_events(
                partial_events, baseline_only=force_baseline
            )
        self._record_alert_poll_metadata(source, len(events) + len(partial_events))
        previous_source = str(self._source_state.get("last_alert_source") or "")
        baseline_key = f"{source}_alerts_baselined"
        baseline_only = force_baseline or not bool(
            self._source_state.get(baseline_key)
        ) or (
            source == "rss" and previous_source not in {"", source}
        )
        await self._dispatch_alert_events(events, baseline_only=baseline_only)
        await self._commit_source_state(
            {baseline_key: True, "last_alert_source": source},
            remove=("force_alert_baseline",) if had_force_baseline else (),
        )
        await self._persist_runtime_state()

    def _record_alert_poll_metadata(self, source: str, event_count: int) -> None:
        self._last_alert_poll_at = datetime.now(service.TAIPEI_TIMEZONE).isoformat(
            timespec="seconds"
        )
        self._stage_source_state(
            {
                "last_alert_count": max(0, int(event_count)),
                "last_alert_poll_at": self._last_alert_poll_at,
            }
        )
        if bool(self._settings.get("verbose_logging")):
            logger.info(
                "气象预警轮询完成：来源=%s，活跃预警=%s，时间=%s",
                source,
                event_count,
                self._last_alert_poll_at,
            )

    async def _fetch_alert_source(self, source: str) -> Sequence[AlertEvent]:
        client = self._client_instance()
        if source == "api":
            return await client.fetch_api_alerts()
        if source == "rss":
            return await client.fetch_rss_alerts()
        raise CWAClientError("当前没有可用的预警数据来源。")

    async def _dispatch_alert_events(
        self, events: Sequence[AlertEvent], *, baseline_only: bool
    ) -> None:
        subscriptions = self._settings.get("subscriptions", [])
        retention_days = int(self._settings.get("state_retention_days") or 30)
        max_entries = int(self._settings.get("state_max_entries") or 2000)
        for event in events:
            fingerprint = service.event_fingerprint(event)
            currently_eligible = True
            if event.source == "rss":
                currently_eligible = self._event_is_recent(
                    event,
                    hours=int(self._settings.get("fallback_recent_hours") or 6),
                )
            dispatchable = (not baseline_only) and currently_eligible
            record, _ = await self._seen_store.mark_seen(
                event,
                dispatchable=dispatchable,
                retention_days=retention_days,
                max_entries=max_entries,
            )
            if not bool(record.get("dispatchable", False)) or not currently_eligible:
                continue
            if self._event_is_expired(event) and not event.is_cancellation:
                continue

            matching = service.filter_subscriptions(
                subscriptions, event, self._settings
            )
            delivered_targets: list[str] = []
            message = self._format_alert_message(event)
            for subscription in matching:
                target_umo = str(subscription.get("target_umo") or "")
                if service.delivery_succeeded(
                    self._delivery_status, fingerprint, target_umo, "text"
                ):
                    delivered_targets.append(target_umo)
                    continue
                allowed, _ = self._circuit_breaker.allow_send(target_umo)
                if not allowed:
                    continue
                succeeded, error = await self._send_text(target_umo, message)
                self._delivery_status = service.mark_delivery_status(
                    self._delivery_status,
                    event_fingerprint_value=fingerprint,
                    target_umo=target_umo,
                    part="text",
                    succeeded=succeeded,
                    error=error,
                )
                if succeeded:
                    delivered_targets.append(target_umo)

            if service.should_download_typhoon_bulletin(event) and delivered_targets:
                await self._dispatch_typhoon_image(fingerprint, delivered_targets)

    async def _dispatch_typhoon_image(
        self,
        fingerprint: str,
        target_umos: Sequence[str],
    ) -> None:
        pending_state = self._source_state.get("pending_typhoon_images")
        if not isinstance(pending_state, dict):
            pending_state = {}
            self._stage_source_state({"pending_typhoon_images": pending_state})
        stored_pending_record = pending_state.get(fingerprint)
        pending_record = (
            dict(stored_pending_record)
            if isinstance(stored_pending_record, Mapping)
            else {}
        )
        stored_targets = pending_record.get("target_umos")
        known_targets = list(
            dict.fromkeys(
                [
                    str(target)
                    for target in (
                        list(stored_targets)
                        if isinstance(stored_targets, Sequence)
                        and not isinstance(stored_targets, (str, bytes))
                        else []
                    )
                    if str(target)
                ]
                + [str(target) for target in target_umos if str(target)]
            )
        )
        pending_record["target_umos"] = known_targets
        pending = [
            target
            for target in known_targets
            if not service.delivery_succeeded(
                self._delivery_status, fingerprint, target, "image"
            )
            and self._circuit_breaker.allow_send(target)[0]
        ]
        if not pending:
            pending_state.pop(fingerprint, None)
            return
        if pending_record.get("expired_at"):
            return
        now = datetime.now(service.TAIPEI_TIMEZONE)
        first_attempt = self._parse_datetime(pending_record.get("first_attempt_at"))
        if first_attempt and now - first_attempt > timedelta(minutes=10):
            pending_record["expired_at"] = now.isoformat(timespec="seconds")
            pending_record["last_error"] = "预警单图片在十分钟内仍未更新或完成发送。"
            pending_state[fingerprint] = pending_record
            with suppress(OSError):
                (self._temp_directory() / f"typhoon_{fingerprint[:16]}.png").unlink(
                    missing_ok=True
                )
            return
        if not first_attempt:
            pending_record["first_attempt_at"] = now.isoformat(timespec="seconds")

        temp_dir = self._temp_directory()
        temp_path = temp_dir / f"typhoon_{fingerprint[:16]}.png"
        remove_temp = False
        try:
            image = await self._client_instance().download_typhoon_bulletin(
                temp_path,
                cache_token=str(int(time.time())),
            )
            previous_hash = str(self._source_state.get("last_typhoon_image_hash") or "")
            event_hash = str(pending_record.get("image_hash") or "")
            if (
                previous_hash
                and image.sha256 == previous_hash
                and event_hash != image.sha256
            ):
                pending_record["last_error"] = "中央气象台预警单图片尚未更新。"
                pending_record["last_attempt_at"] = now.isoformat(timespec="seconds")
                pending_state[fingerprint] = pending_record
                remove_temp = True
                return

            pending_record["image_hash"] = image.sha256
            pending_record["last_attempt_at"] = now.isoformat(timespec="seconds")
            all_succeeded = True
            any_succeeded = False
            for target_umo in pending:
                succeeded, error = await self._send_image(target_umo, image.path)
                self._delivery_status = service.mark_delivery_status(
                    self._delivery_status,
                    event_fingerprint_value=fingerprint,
                    target_umo=target_umo,
                    part="image",
                    succeeded=succeeded,
                    error=error,
                )
                all_succeeded = all_succeeded and succeeded
                any_succeeded = any_succeeded or succeeded
            if any_succeeded:
                self._stage_source_state(
                    {"last_typhoon_image_hash": image.sha256}
                )
            if all_succeeded:
                pending_state.pop(fingerprint, None)
                remove_temp = True
            else:
                pending_record["last_error"] = (
                    "部分群组的预警单图片发送失敗，等待重试。"
                )
                pending_state[fingerprint] = pending_record
        except Exception as exc:
            error = self._safe_error(exc)
            pending_record["last_error"] = error
            pending_record["last_attempt_at"] = now.isoformat(timespec="seconds")
            pending_state[fingerprint] = pending_record
            for target_umo in pending:
                self._delivery_status = service.mark_delivery_status(
                    self._delivery_status,
                    event_fingerprint_value=fingerprint,
                    target_umo=target_umo,
                    part="image",
                    succeeded=False,
                    error=error,
                )
        finally:
            if remove_temp:
                with suppress(OSError):
                    temp_path.unlink(missing_ok=True)

    async def _retry_pending_typhoon_images(self) -> None:
        pending_state = self._source_state.get("pending_typhoon_images")
        if not isinstance(pending_state, Mapping):
            self._stage_source_state({"pending_typhoon_images": {}})
            return
        now = datetime.now(service.TAIPEI_TIMEZONE)
        for fingerprint, stored_record in list(pending_state.items()):
            if not isinstance(stored_record, Mapping) or stored_record.get(
                "expired_at"
            ):
                continue
            last_attempt = self._parse_datetime(stored_record.get("last_attempt_at"))
            if last_attempt and now - last_attempt < timedelta(seconds=60):
                continue
            target_umos = stored_record.get("target_umos")
            if not isinstance(target_umos, Sequence) or isinstance(
                target_umos, (str, bytes)
            ):
                continue
            await self._dispatch_typhoon_image(
                str(fingerprint), [str(target) for target in target_umos]
            )
        self._prune_pending_typhoon_images(now=now)

    def _prune_pending_typhoon_images(self, *, now: datetime | None = None) -> None:
        pending_state = self._source_state.get("pending_typhoon_images")
        if not isinstance(pending_state, Mapping):
            self._stage_source_state({"pending_typhoon_images": {}})
            return
        current = now or datetime.now(service.TAIPEI_TIMEZONE)
        cutoff = current - timedelta(days=service.STATE_RETENTION_DAYS)
        retained: list[tuple[datetime, str, dict[str, Any]]] = []
        removed: set[str] = set()
        for fingerprint, stored_record in pending_state.items():
            if not isinstance(stored_record, Mapping):
                removed.add(str(fingerprint))
                continue
            record = dict(stored_record)
            timestamp = (
                self._parse_datetime(record.get("expired_at"))
                or self._parse_datetime(record.get("last_attempt_at"))
                or self._parse_datetime(record.get("first_attempt_at"))
                or current
            )
            if timestamp.astimezone(service.TAIPEI_TIMEZONE) < cutoff:
                removed.add(str(fingerprint))
                continue
            retained.append((timestamp, str(fingerprint), record))
        retained.sort(key=lambda item: item[0], reverse=True)
        for _, fingerprint, _ in retained[service.STATE_MAX_ENTRIES :]:
            removed.add(fingerprint)
        self._stage_source_state(
            {
                "pending_typhoon_images": {
                    fingerprint: record
                    for _, fingerprint, record in retained[
                        : service.STATE_MAX_ENTRIES
                    ]
                }
            }
        )
        for fingerprint in removed:
            with suppress(OSError):
                (self._temp_directory() / f"typhoon_{fingerprint[:16]}.png").unlink(
                    missing_ok=True
                )

    def _forecast_subscription_cities(
        self, subscription: Mapping[str, Any]
    ) -> list[str]:
        """Return the regions of one rule that may be fetched right now.

        The filters mirror the ones applied before a scheduled send, and
        regions still inside their retry backoff window are skipped so a
        missing region is not requested on every poll tick.
        """

        target_umo = str(subscription.get("target_umo") or "")
        now = time.monotonic()
        cities: list[str] = []
        for city in subscription.get("forecast_cities", []):
            if not service.region_has_weather(city):
                continue
            if not service.weather_city_allowed(city, self._settings):
                continue
            retry_at = self._weather_region_backoff.get((target_umo, str(city)))
            if retry_at is not None and retry_at > now:
                continue
            cities.append(city)
        return cities

    def _mark_weather_region_failure(
        self, target_umo: str, cities: Sequence[str]
    ) -> None:
        """Start the retry backoff for regions whose forecast is unavailable."""

        retry_at = time.monotonic() + WEATHER_REGION_BACKOFF_SECONDS
        for city in cities:
            self._weather_region_backoff[(target_umo, str(city))] = retry_at

    def _clear_weather_region_failure(
        self, target_umo: str, cities: Sequence[str]
    ) -> None:
        """Forget one region's retry backoff after a successful delivery."""

        for city in cities:
            self._weather_region_backoff.pop((target_umo, str(city)), None)

    async def _send_due_forecasts(self) -> None:
        subscriptions = [
            item
            for item in self._settings.get("subscriptions", [])
            if item.get("enabled")
            and item.get("forecast_enabled")
            and service.weather_target_allowed(
                str(item.get("target_umo") or ""), self._settings
            )
        ]
        sent_slots = self._source_state.get("forecast_slots")
        if not isinstance(sent_slots, dict):
            sent_slots = {}
            self._stage_source_state({"forecast_slots": sent_slots})
        due: list[tuple[Mapping[str, Any], service.ForecastSlot]] = []
        for subscription in subscriptions:
            for slot in service.due_forecast_slots(
                subscription,
                sent_slots,
                grace_minutes=int(
                    self._settings.get("forecast_grace_minutes") or 30
                ),
            ):
                due.append((subscription, slot))
        if not due:
            self._prune_forecast_slots()
            return
        monotonic_now = time.monotonic()
        if monotonic_now < self._next_weather_attempt_at:
            return
        self._next_weather_attempt_at = monotonic_now + 60

        ready_due: list[
            tuple[Mapping[str, Any], service.ForecastSlot, list[str]]
        ] = []
        for subscription, slot in due:
            configured_cities = [
                city
                for city in subscription.get("forecast_cities", [])
                if service.region_has_weather(city)
                and service.weather_city_allowed(city, self._settings)
            ]
            if not configured_cities:
                sent_slots[slot.key] = {
                    "date": slot.date,
                    "time": slot.time,
                    "source": "skipped",
                    "sent_at": datetime.now(service.TAIPEI_TIMEZONE).isoformat(
                        timespec="seconds"
                    ),
                }
                continue
            requested_cities = self._forecast_subscription_cities(subscription)
            if not requested_cities:
                # Every configured region is inside its retry backoff window;
                # keep the slot pending instead of sending an empty message.
                continue
            ready_due.append((subscription, slot, requested_cities))

        cities = sorted(
            {city for _, _, requested in ready_due for city in requested}
        )
        if not cities:
            self._prune_forecast_slots()
            await self._commit_source_state()
            return
        try:
            source, forecasts = await self._fetch_weather_with_fallback(cities)
        except Exception as exc:
            error = self._safe_error(exc)
            for subscription, _, requested_cities in ready_due:
                self._mark_weather_region_failure(
                    str(subscription.get("target_umo") or ""), requested_cities
                )
            logger.warning(
                "定时天气播报暂时无法取得天气数据，已退避重试：%s", error
            )
            self._prune_forecast_slots()
            await self._commit_source_state()
            return
        forecast_map = {forecast.city: forecast for forecast in forecasts}
        for subscription, slot, requested_cities in ready_due:
            target_umo = str(subscription.get("target_umo") or "")
            allowed, _ = self._circuit_breaker.allow_send(target_umo)
            if not allowed:
                continue
            missing_cities = [
                city for city in requested_cities if city not in forecast_map
            ]
            if missing_cities:
                self._mark_weather_region_failure(target_umo, missing_cities)
                logger.warning(
                    "定时天气播报仍缺少地区数据，保留时段等待重试：%s",
                    "、".join(missing_cities),
                )
                continue
            selected = [
                forecast_map[city] for city in requested_cities if city in forecast_map
            ]
            if not selected:
                continue
            text = "\n\n".join(
                service.format_weather_forecast(
                    forecast,
                    title_prefix=self._settings.get("weather_title_prefix"),
                    send_source_footer=bool(
                        self._settings.get("send_source_footer", True)
                    ),
                )
                for forecast in selected
            )
            succeeded, error = await self._send_text(target_umo, text)
            self._delivery_status = service.mark_delivery_status(
                self._delivery_status,
                event_fingerprint_value=slot.key,
                target_umo=target_umo,
                part="text",
                succeeded=succeeded,
                error=error,
            )
            if succeeded:
                self._clear_weather_region_failure(target_umo, requested_cities)
                sent_slots[slot.key] = {
                    "date": slot.date,
                    "time": slot.time,
                    "source": source,
                    "sent_at": datetime.now(service.TAIPEI_TIMEZONE).isoformat(
                        timespec="seconds"
                    ),
                }
            elif error:
                logger.warning("定时天气播报失败：%s", error)
        self._prune_forecast_slots()
        await self._commit_source_state()

    def _prune_forecast_slots(self) -> None:
        slots = self._source_state.get("forecast_slots")
        if not isinstance(slots, Mapping):
            self._stage_source_state({"forecast_slots": {}})
            return
        cutoff = datetime.now(service.TAIPEI_TIMEZONE) - timedelta(days=2)
        retained: dict[str, Any] = {}
        for key, value in slots.items():
            if not isinstance(value, Mapping):
                continue
            sent_at = self._parse_datetime(value.get("sent_at"))
            if sent_at and sent_at.astimezone(service.TAIPEI_TIMEZONE) >= cutoff:
                retained[str(key)] = dict(value)
        self._stage_source_state({"forecast_slots": retained})

    async def _fetch_weather_with_fallback(
        self, cities: Sequence[str]
    ) -> tuple[str, Sequence[WeatherForecast]]:
        decision = service.select_data_source(self._settings, self._source_state)
        source = decision.active_source
        if source == "unavailable":
            raise CWAClientError(decision.reason)
        try:
            forecasts = await self._fetch_weather_source(source, cities)
        except Exception as exc:
            self._record_weather_source_attempt(
                source, succeeded=False, error=self._safe_error(exc)
            )
            if source == "api" and decision.requested_mode == "auto":
                return await self._fallback_weather(cities)
            raise
        returned_cities = {forecast.city for forecast in forecasts}
        missing_cities = [city for city in cities if city not in returned_cities]
        if not missing_cities:
            self._record_weather_source_attempt(source, succeeded=True)
            return source, forecasts
        if source == "api":
            error_text = "中央气象台接口未提供地区天气：" + "、".join(
                missing_cities
            )
        else:
            error_text = "备用接口未提供地区天气：" + "、".join(missing_cities)
        self._record_weather_source_attempt(source, succeeded=False, error=error_text)
        if source == "api" and decision.requested_mode == "auto":
            return await self._fallback_weather(cities, source_forecasts=forecasts)
        raise CWAClientError(error_text)

    async def _fallback_weather(
        self,
        cities: Sequence[str],
        *,
        source_forecasts: Sequence[WeatherForecast] = (),
    ) -> tuple[str, Sequence[WeatherForecast]]:
        """Fetch the fallback source and keep usable primary results on failure."""

        try:
            forecasts = await self._fetch_weather_source("rss", cities)
        except Exception as rss_exc:
            self._record_weather_source_attempt(
                "rss", succeeded=False, error=self._safe_error(rss_exc)
            )
            if source_forecasts:
                logger.warning(
                    "备用接口天气不可用，仅发送已取得地区：%s",
                    self._safe_error(rss_exc),
                )
                return "api", source_forecasts
            raise
        self._record_weather_source_attempt("rss", succeeded=True)
        return "rss", forecasts

    def _record_weather_source_attempt(
        self, source: str, *, succeeded: bool, error: str | None = None
    ) -> None:
        timestamp = datetime.now(service.TAIPEI_TIMEZONE).isoformat(timespec="seconds")
        updates: dict[str, Any] = {
            "last_weather_source": source,
            f"last_weather_{source}_available": bool(succeeded),
        }
        if succeeded:
            updates[f"last_weather_{source}_success_at"] = timestamp
            updates[f"last_weather_{source}_error"] = None
        else:
            updates[f"last_weather_{source}_error"] = str(error or "未知错误")[:500]
        self._stage_source_state(updates)

    async def _fetch_weather_source(
        self, source: str, cities: Sequence[str]
    ) -> Sequence[WeatherForecast]:
        client = self._client_instance()
        if source == "api":
            selected_cities = list(dict.fromkeys(str(city) for city in cities))
            forecasts = tuple(await client.fetch_api_weather(selected_cities))
            city_errors = {
                str(city): self._safe_error(ValueError(str(message)))
                for city, message in dict(
                    getattr(client, "last_weather_city_errors", None) or {}
                ).items()
            }
            returned_cities = {str(forecast.city) for forecast in forecasts}
            for city in selected_cities:
                if city not in returned_cities:
                    city_errors.setdefault(city, "接口未返回该地区天气。")
            self._stage_source_state(
                {"last_weather_api_city_errors": city_errors}
            )
            if not forecasts and city_errors:
                raise CWAClientError(
                    "中央气象台接口地区天气均无法取得："
                    + "、".join(city_errors)
                )
            return forecasts
        if source == "rss":
            selected_cities = list(dict.fromkeys(cities))
            responses = await asyncio.gather(
                *(client.fetch_rss_weather(city) for city in selected_cities),
                return_exceptions=True,
            )
            forecasts: list[WeatherForecast] = []
            city_errors: dict[str, str] = {}
            for city, result in zip(selected_cities, responses, strict=True):
                if isinstance(result, asyncio.CancelledError):
                    raise result
                if isinstance(result, BaseException):
                    city_errors[city] = self._safe_error(result)
                else:
                    forecasts.append(result)
            self._stage_source_state(
                {"last_weather_rss_city_errors": city_errors}
            )
            if not forecasts and city_errors:
                raise CWAClientError(
                    "备用接口地区天气均无法取得：" + "、".join(city_errors)
                )
            return tuple(forecasts)
        raise CWAClientError("当前没有可用的天气数据来源。")

    async def _notify_target_circuit_opened(
        self, target_umo: str, error: str
    ) -> None:
        """Log once and optionally alert a private admin target when breaker opens."""
        logger.warning(
            "中央气象台播报目标熔断已开启（目标=%s，连续失败>=%s次，可用 /cwa_reset 重置）：%s",
            target_umo,
            self._circuit_breaker.failure_threshold,
            error,
        )
        # Only attempt to message private admin targets on currently loaded platforms.
        admin_umo = str(self._settings.get("admin_alert_umo") or "").strip()
        if not admin_umo or admin_umo == target_umo:
            return
        if self._validate_target_umo(admin_umo) is not None:
            return
        with suppress(Exception):
            await self.context.send_message(
                admin_umo,
                MessageChain()
                .message(
                    f"【气象播报熔断告警】\n目标 {target_umo} 连续发送失败已达 "
                    f"{self._circuit_breaker.failure_threshold} 次，已暂停投递（原因：{error}）。"
                    "\n请检查通道状态后使用 /cwa_reset 重置。"
                )
                .use_t2i(False),
            )

    async def _send_text(self, target_umo: str, text: str) -> tuple[bool, str | None]:
        validation_error = self._validate_target_umo(target_umo)
        if validation_error:
            should_alert = self._circuit_breaker.record_failure(
                target_umo, validation_error
            )
            if should_alert:
                await self._notify_target_circuit_opened(target_umo, validation_error)
            elif bool(self._settings.get("verbose_logging")):
                logger.debug(
                    "中央气象台主动文本播报跳过（目标=%s）：%s",
                    target_umo,
                    validation_error,
                )
            return False, validation_error
        try:
            chunks = service.split_message(
                text,
                max_chars=int(
                    self._settings.get("max_message_length") or 1800
                ),
            )
            for index, chunk in enumerate(chunks):
                sent = await self.context.send_message(
                    target_umo, MessageChain().message(chunk).use_t2i(False)
                )
                if not sent:
                    error = "找不到目标所屬的平台实例。"
                    should_alert = self._circuit_breaker.record_failure(target_umo, error)
                    if should_alert:
                        await self._notify_target_circuit_opened(target_umo, error)
                    else:
                        logger.warning(
                            "中央气象台主动文本播报未送出（目标=%s）：%s",
                            target_umo,
                            error,
                        )
                    return False, error
                if index < len(chunks) - 1:
                    await asyncio.sleep(0.2)
            self._circuit_breaker.record_success(target_umo)
            return True, None
        except Exception as exc:
            error = self._safe_error(exc)
            should_alert = self._circuit_breaker.record_failure(target_umo, error)
            if should_alert:
                await self._notify_target_circuit_opened(target_umo, error)
            else:
                logger.warning(
                    "中央气象台主动文本播报失敗（目标=%s）：%s",
                    target_umo,
                    error,
                )
            return False, error

    async def _send_image(self, target_umo: str, path: Path) -> tuple[bool, str | None]:
        validation_error = self._validate_target_umo(target_umo)
        if validation_error:
            should_alert = self._circuit_breaker.record_failure(
                target_umo, validation_error
            )
            if should_alert:
                await self._notify_target_circuit_opened(target_umo, validation_error)
            elif bool(self._settings.get("verbose_logging")):
                logger.debug(
                    "中央气象台主动图片播报跳过（目标=%s）：%s",
                    target_umo,
                    validation_error,
                )
            return False, validation_error
        try:
            sent = await self.context.send_message(
                target_umo, MessageChain().file_image(str(path)).use_t2i(False)
            )
            if not sent:
                error = "找不到目标所屬的平台实例。"
                should_alert = self._circuit_breaker.record_failure(target_umo, error)
                if should_alert:
                    await self._notify_target_circuit_opened(target_umo, error)
                else:
                    logger.warning(
                        "中央气象台主动图片播报未送出（目标=%s，文件=%s）：%s",
                        target_umo,
                        path.name,
                        error,
                    )
                return False, error
            self._circuit_breaker.record_success(target_umo)
            return True, None
        except Exception as exc:
            error = self._safe_error(exc)
            should_alert = self._circuit_breaker.record_failure(target_umo, error)
            if should_alert:
                await self._notify_target_circuit_opened(target_umo, error)
            else:
                logger.warning(
                    "中央气象台主动图片播报失敗（目标=%s，文件=%s）：%s",
                    target_umo,
                    path.name,
                    error,
                )
            return False, error

    def _validate_target_umo(
        self, target_umo: str, *, require_available: bool = True
    ) -> str | None:
        try:
            session = MessageSession.from_str(target_umo)
        except Exception:
            return "推送目标 UMO 格式无效。"
        if not session.platform_id.strip() or not session.session_id.strip():
            return "推送目标 UMO 格式无效。"
        raw_message_type = str(
            getattr(session.message_type, "value", session.message_type)
        ).lower()
        if raw_message_type in {"group", "groupmessage"}:
            message_type = "group"
        elif raw_message_type in {"private", "friend", "friendmessage"}:
            message_type = "private"
        else:
            return "主动播报只支持群组或私聊目标。"
        if not require_available:
            return None
        platform = self.context.get_platform_inst(session.platform_id)
        if platform is None:
            return "推送目标所属平台目前未加载。"
        # Some third-party adapters do not declare support_proactive_message
        # even though their send_message implementation works.  Do not block
        # those adapters here; the actual send result remains the source of truth.
        return None

    def _target_id_for_umo(self, target_umo: str) -> str:
        """Build a stable short target id from a UMO string."""

        digest = hashlib.sha256(target_umo.encode("utf-8")).hexdigest()[:16]
        return f"target-{digest}"

    def _sync_manual_targets(
        self,
        settings: Mapping[str, Any] | None = None,
        *,
        clear_on_empty: bool = False,
    ) -> None:
        """Rebuild the in-memory target list from manual UMO settings.

        Manual targets come from ``_conf_schema.json`` or the plugin page, so
        users no longer need to run ``/cwa_register`` in each chat.
        """

        source_settings = settings if isinstance(settings, Mapping) else self._settings
        manual_targets = [
            str(item).strip()
            for item in (source_settings.get("manual_targets") or [])
            if str(item).strip()
        ]
        if not manual_targets:
            self._groups = [item for item in self._groups if not item.get("manual")]
            return
        existing = {
            str(item.get("target_umo") or ""): item
            for item in self._groups
            if item.get("target_umo")
        }
        groups: list[dict[str, Any]] = [
            item for item in self._groups if not item.get("manual")
        ]
        for target_umo in manual_targets:
            try:
                session = MessageSession.from_str(target_umo)
            except Exception:
                continue
            raw_message_type = str(
                getattr(session.message_type, "value", session.message_type)
            ).lower()
            if raw_message_type in {"group", "groupmessage"}:
                message_type = "group"
            elif raw_message_type in {"private", "friend", "friendmessage"}:
                message_type = "private"
            else:
                continue
            platform = self.context.get_platform_inst(session.platform_id)
            platform_type = ""
            if platform is not None:
                platform_type = str(getattr(platform.meta(), "name", "") or "")
            old = existing.get(target_umo, {})
            groups.append(
                {
                    "id": self._target_id_for_umo(target_umo),
                    "target_umo": target_umo,
                    "platform_id": str(session.platform_id),
                    "platform_type": platform_type or str(session.platform_id),
                    "group_id": str(session.session_id),
                    "display_name": old.get("display_name") or target_umo,
                    "registered_at": old.get("registered_at")
                    or datetime.now(service.TAIPEI_TIMEZONE).isoformat(
                        timespec="seconds"
                    ),
                    "tested_at": old.get("tested_at"),
                    "enabled": bool(old.get("enabled", True)),
                    "message_type": message_type,
                    "manual": True,
                }
            )
        self._groups = groups

    def _command_disabled(self, setting_key: str) -> bool:
        """Return True when a command has been disabled by config."""

        return not bool(self._settings.get(setting_key, True))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("cwa_register")
    async def cwa_register(
        self, event: AstrMessageEvent, display_name: str = ""
    ) -> None:
        """Register the current group as a broadcast target."""
        if self._command_disabled("command_register_enabled"):
            await event.send(MessageChain().message("该命令已在插件配置中关闭。"))
            return
        if event.get_message_type() != MessageType.GROUP_MESSAGE:
            await event.send(MessageChain().message("此命令只能在群组中使用。"))
            return
        target_umo = event.unified_msg_origin
        validation_error = self._validate_target_umo(target_umo)
        if validation_error:
            await event.send(MessageChain().message(validation_error))
            return
        session = MessageSession.from_str(target_umo)
        platform = self.context.get_platform_inst(session.platform_id)
        assert platform is not None
        platform_type = platform.meta().name
        group = getattr(event.message_obj, "group", None)
        fallback_name = getattr(group, "group_name", None) or event.get_group_id()
        raw_target = {
            "target_umo": target_umo,
            "platform_id": session.platform_id,
            "platform_type": platform_type,
            "group_id": event.get_group_id() or session.session_id,
            "display_name": display_name.strip() or fallback_name or session.session_id,
            "registered_at": datetime.now(service.TAIPEI_TIMEZONE),
            "enabled": True,
        }
        try:
            target = service.normalize_group_target(raw_target)
        except service.ValidationError as exc:
            await event.send(MessageChain().message(str(exc)))
            return
        conflict = False
        async with self._state_lock:
            conflict = platform_type == "wecom_ai_bot" and any(
                item["platform_id"] == session.platform_id
                and item["target_umo"] != target_umo
                for item in self._groups
            )
            if not conflict:
                self._groups = [
                    item for item in self._groups if item["target_umo"] != target_umo
                ]
                self._groups.append(target)
                await self.put_kv_data(GROUPS_KEY, self._groups)
        if conflict:
            await event.send(
                MessageChain().message(
                    "此企业微信智慧机器人使用固定推送 Webhook，同一平台实例只能登记一个目标。"
                )
            )
            return
        suffix = (
            "\n提醒：QQ 官方平台重启后，請在群内产生新消息並再次测试主动发送。"
            if platform_type in {"qq_official", "qqofficial"}
            else ""
        )
        await event.send(
            MessageChain().message(
                f"已登记群组「{target['display_name']}」。請前往插件管理页建立播报规则。{suffix}"
            )
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("cwa_unregister")
    async def cwa_unregister(self, event: AstrMessageEvent) -> None:
        """Unregister the current group and disable its subscription."""
        if self._command_disabled("command_unregister_enabled"):
            await event.send(MessageChain().message("该命令已在插件配置中关闭。"))
            return
        if event.get_message_type() != MessageType.GROUP_MESSAGE:
            await event.send(MessageChain().message("此命令只能在群组中使用。"))
            return
        target_umo = event.unified_msg_origin
        removed = False
        async with self._state_lock:
            original_count = len(self._groups)
            self._groups = [
                item for item in self._groups if item["target_umo"] != target_umo
            ]
            removed = len(self._groups) != original_count
            if removed:
                for subscription in self._settings.get("subscriptions", []):
                    if subscription.get("target_umo") == target_umo:
                        subscription["enabled"] = False
                # A manual target would be re-added by _sync_manual_targets on
                # the next page save or start-up, so drop it here as well.
                self._settings["manual_targets"] = [
                    item
                    for item in self._settings.get("manual_targets", [])
                    if str(item) != target_umo
                ]
                self._settings["revision"] = int(self._settings.get("revision", 0)) + 1
                service.update_plugin_config(self.config, self._settings)
                await self.put_kv_data(GROUPS_KEY, self._groups)
                await self.put_kv_data(SETTINGS_KEY, self._settings)
        if not removed:
            await event.send(MessageChain().message("当前群组尚未登记。"))
            return
        await event.send(
            MessageChain().message("已取消当前群组登记，相关播报规则已停用。")
        )

    @filter.command("cwa_weather")
    async def cwa_weather(self, event: AstrMessageEvent, city: str = "") -> None:
        """Query current weather for a city or configured group."""
        if self._command_disabled("command_weather_enabled"):
            await event.send(MessageChain().message("该命令已在插件配置中关闭。"))
            return
        cities: list[str] = []
        if city.strip():
            try:
                cities = [service.normalize_city(city)]
            except service.ValidationError as exc:
                await event.send(MessageChain().message(str(exc)))
                return
        else:
            subscription = next(
                (
                    item
                    for item in self._settings.get("subscriptions", [])
                    if item.get("target_umo") == event.unified_msg_origin
                ),
                None,
            )
            if subscription:
                cities = list(
                    subscription.get("forecast_cities")
                    or subscription.get("cities", [])
                )
        if not cities:
            await event.send(
                MessageChain().message(
                    "請指定地区，例如 /cwa_weather 深圳南山，或先在管理页设置当前群组的地区。"
                )
            )
            return
        try:
            _, forecasts = await self._fetch_weather_with_fallback(cities)
            text = "\n\n".join(
                service.format_weather_forecast(
                    forecast,
                    title_prefix=self._settings.get("weather_title_prefix"),
                    send_source_footer=bool(
                        self._settings.get("send_source_footer", True)
                    ),
                )
                for forecast in forecasts
            )
            returned_cities = {forecast.city for forecast in forecasts}
            missing_cities = [city for city in cities if city not in returned_cities]
            if missing_cities:
                text = (
                    (f"{text}\n\n" if text else "")
                    + "暫时无法取得以下地区数据："
                    + "、".join(missing_cities)
                )
            for chunk in service.split_message(
                text,
                max_chars=int(
                    self._settings.get("max_message_length") or 1800
                ),
            ):
                await event.send(MessageChain().message(chunk).use_t2i(False))
        except Exception as exc:
            await event.send(
                MessageChain().message(f"天气查询失败：{self._safe_error(exc)}")
            )

    @filter.command("cwa_status")
    async def cwa_status(self, event: AstrMessageEvent) -> None:
        """Show source, scheduler, and current-group registration status."""
        if self._command_disabled("command_status_enabled"):
            await event.send(MessageChain().message("该命令已在插件配置中关闭。"))
            return
        decision = service.select_data_source(self._settings, self._source_state)
        mode_label = {
            "auto": "自动",
            "api": "仅中央气象台接口",
            "rss": "仅备用接口",
        }.get(decision.requested_mode, "未知")

        def health_label(value: Any) -> str:
            if value is True:
                return "正常"
            if value is False:
                return "异常"
            return "尚未测试"

        try:
            api_failures = max(
                0, int(self._source_state.get("api_consecutive_failures") or 0)
            )
        except (TypeError, ValueError):
            api_failures = 0

        target = next(
            (
                item
                for item in self._groups
                if item.get("target_umo") == event.unified_msg_origin
            ),
            None,
        )
        lines = [
            "中国气象预警播报状态",
            f"总开关：{'启用' if self._settings.get('enabled') else '停用'}",
            f"数据模式：{mode_label}",
            f"当前来源：{decision.status_label}",
            "主接口健康："
            f"{health_label(self._source_state.get('api_available'))}"
            f"（连续失败 {api_failures} 次）",
            f"备用接口健康：{health_label(self._source_state.get('rss_available'))}",
            "台湾预警："
            f"{'启用' if self._settings.get('taiwan_enabled') else '停用'}"
            f"（{health_label(self._source_state.get('taiwan_available'))}）",
            f"推送目标：{len(self._groups)} 个",
            f"当前目标：{target['display_name'] if target else '未配置'}",
            f"最近预警轮询：{self._last_alert_poll_at or '尚未执行'}",
        ]
        breaker_items = self._circuit_breaker.snapshot()
        open_breakers = [item for item in breaker_items if item["state"] == "open"]
        if open_breakers:
            lines.append(
                f"熔断目标：{len(open_breakers)} 个（可用 /cwa_reset 重置）"
            )
        last_error = (
            self._last_loop_error
            or self._source_state.get("last_api_error")
            or self._source_state.get("last_rss_error")
            or self._source_state.get("last_weather_api_error")
            or self._source_state.get("last_weather_rss_error")
        )
        if last_error:
            lines.append(f"最近错误：{last_error}")
        await event.send(MessageChain().message("\n".join(lines)).use_t2i(False))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("cwa_reset")
    async def cwa_reset(self, event: AstrMessageEvent, target: str = "") -> None:
        """Reset delivery circuit breaker for one target UMO or all targets."""
        target_arg = str(target or "").strip()
        if not target_arg or target_arg.lower() == "all":
            cleared = self._circuit_breaker.reset()
            await event.send(
                MessageChain().message(f"已重置全部 {cleared} 个推送目标的熔断状态。")
            )
            return
        cleared = self._circuit_breaker.reset(target_arg)
        if cleared:
            await event.send(
                MessageChain().message(f"已重置目标 {target_arg} 的熔断状态。")
            )
        else:
            await event.send(
                MessageChain().message(f"目标 {target_arg} 当前无退避或熔断记录。")
            )

    def _random_sci_fi_city(self) -> SciFiCity:
        """Return one random science-fiction city entry."""

        return random.choice(SCI_FI_CITIES)

    def _current_test_target(self, event: AstrMessageEvent) -> str:
        return str(event.unified_msg_origin or "").strip()

    async def _send_test_push(
        self,
        event: AstrMessageEvent,
        text: str,
        *,
        label: str,
    ) -> None:
        """Send an admin-triggered manual test push.

        Admin test pushes intentionally bypass ``allow_send`` so operators can
        manually probe a circuit-broken target; a successful delivery still
        invokes ``_circuit_breaker.record_success`` inside ``_send_text`` to
        clear any open breaker state.
        """
        target_umo = self._current_test_target(event)
        validation_error = self._validate_target_umo(target_umo)
        if validation_error:
            await event.send(MessageChain().message(validation_error))
            return
        succeeded, error = await self._send_text(target_umo, text)
        if succeeded:
            await event.send(
                MessageChain().message(f"{label}测试推送已发送。")
            )
        else:
            await event.send(
                MessageChain().message(f"{label}测试推送失败：{error or '未知错误'}")
            )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("cwa_test_weather")
    async def cwa_test_weather(self, event: AstrMessageEvent) -> None:
        """Send one random science-fiction city weather forecast."""

        if self._command_disabled("command_test_weather_enabled"):
            await event.send(MessageChain().message("该命令已在插件配置中关闭。"))
            return
        real_city = random.choice(service.OFFICIAL_CITIES)
        city = self._random_sci_fi_city()
        try:
            _, forecasts = await self._fetch_weather_with_fallback([real_city])
            if not forecasts:
                raise CWAClientError("没有获取到天气数据。")
            forecast = replace(forecasts[0], city=city.display_name, link="")
            text = service.format_weather_forecast(
                forecast,
                title_prefix="【测试推送】【天气预报】",
                source_label=city.weather_org,
                send_source_footer=bool(
                    self._settings.get("send_source_footer", True)
                ),
            )
            text = text.replace("\n更新时间：", " 更新时间：", 1)
        except Exception as exc:
            await event.send(
                MessageChain().message(f"天气测试推送生成失败：{self._safe_error(exc)}")
            )
            return
        await self._send_test_push(event, text, label="天气")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("cwa_test_alert")
    async def cwa_test_alert(self, event: AstrMessageEvent) -> None:
        """Send one recent alert with a random science-fiction city."""

        if self._command_disabled("command_test_alert_enabled"):
            await event.send(MessageChain().message("该命令已在插件配置中关闭。"))
            return
        city = self._random_sci_fi_city()
        try:
            decision = service.select_data_source(
                self._settings, self._source_state
            )
            events = await self._fetch_alert_source(decision.active_source)
            recent = [
                item
                for item in events
                if self._event_is_recent(item, hours=72)
            ]
            if not recent:
                recent = list(events)
            if not recent:
                raise CWAClientError("当前没有可用的近期预警。")
            source_event = random.choice(recent)
            label = service.ALERT_TYPE_LABELS.get(
                source_event.category, "气象灾害"
            )
            title = f"{city.display_name}发布{label}预警信息"
            fake_event = replace(
                source_event,
                title=title,
                description="",
                areas=(city.display_name,),
                link="",
                official_id=f"test-{source_event.official_id or title}",
            )
            text = self._format_alert_message(
                fake_event,
                title_prefix="【测试推送】【预警】",
                source_label=city.weather_org,
            )
        except Exception as exc:
            await event.send(
                MessageChain().message(f"预警测试推送生成失败：{self._safe_error(exc)}")
            )
            return
        await self._send_test_push(event, text, label="预警")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("cwa_test")
    async def cwa_test(self, event: AstrMessageEvent) -> None:
        """Send one proactive test message to the registered current group."""
        if self._command_disabled("command_test_enabled"):
            await event.send(MessageChain().message("该命令已在插件配置中关闭。"))
            return
        if event.get_message_type() != MessageType.GROUP_MESSAGE:
            await event.send(MessageChain().message("此命令只能在群组中使用。"))
            return
        target = next(
            (
                item
                for item in self._groups
                if item.get("target_umo") == event.unified_msg_origin
            ),
            None,
        )
        if not target:
            await event.send(
                MessageChain().message("当前群组尚未登记，請先使用 /cwa_register。")
            )
            return
        succeeded, error = await self._send_text(
            target["target_umo"],
            "【中国气象预警播报测试】\n主动消息发送已交由 AstrBot 平台接口处理。",
        )
        if not succeeded:
            await event.send(MessageChain().message(f"测试失败：{error}"))
            return
        target["tested_at"] = datetime.now(service.TAIPEI_TIMEZONE).isoformat(
            timespec="seconds"
        )
        await self.put_kv_data(GROUPS_KEY, self._groups)

    async def page_state(self):
        targets = [self._target_public_state(target) for target in self._groups]
        deliveries = sorted(
            (
                dict(record)
                for record in self._delivery_status.values()
                if isinstance(record, Mapping)
            ),
            key=lambda item: str(
                item.get("last_attempt_at") or item.get("delivered_at") or ""
            ),
            reverse=True,
        )[:100]
        source_state = dict(self._source_state)
        decision = service.select_data_source(self._settings, self._source_state)
        source_state.update(asdict(decision))
        source_state["status_label"] = decision.status_label
        source_state["last_loop_error"] = self._last_loop_error
        return json_response(
            {
                "revision": int(self._settings.get("revision", 0)),
                "settings": service.public_settings(self._settings),
                "targets": targets,
                "source_state": source_state,
                "delivery_status": deliveries,
                "circuit_breakers": self._circuit_breaker.snapshot(),
                "cities": list(service.OFFICIAL_CITIES),
                "region_tree": service.region_tree_payload(),
                "alert_types": dict(service.ALERT_TYPE_LABELS),
                "started_at": self._started_at.isoformat(timespec="seconds"),
            }
        )

    async def page_save_settings(self):
        payload = await request.json(default={})
        if not isinstance(payload, Mapping):
            return error_response("设置内容必須是 JSON 物件。")
        try:
            supplied_revision = int(payload.get("revision", -1))
        except (TypeError, ValueError):
            return error_response("设置版本格式无效。")
        async with self._state_lock:
            current_revision = int(self._settings.get("revision", 0))
            if supplied_revision != current_revision:
                return error_response(
                    "设置已由其他操作更新，請重新整理后再保存。",
                    status_code=409,
                )
            try:
                normalized = service.normalize_settings(
                    payload,
                    existing_api_key=str(self._settings.get("api_key") or ""),
                )
                for target in normalized.get("manual_targets", []):
                    target_error = self._validate_target_umo(
                        target, require_available=False
                    )
                    if target_error:
                        raise service.ValidationError(target_error)
                for subscription in normalized["subscriptions"]:
                    target_error = self._validate_target_umo(
                        subscription["target_umo"],
                        require_available=bool(subscription["enabled"]),
                    )
                    if target_error:
                        raise service.ValidationError(target_error)
            except service.ValidationError as exc:
                return error_response(str(exc))
            normalized["revision"] = current_revision + 1
            if normalized["source_mode"] != self._settings.get("source_mode"):
                self._stage_source_state({"force_alert_baseline": True})
            previous_key = service.effective_api_key(self._settings)
            previous_taiwan_enabled = bool(self._settings.get("taiwan_enabled"))
            self._settings = normalized
            if (
                previous_key != service.effective_api_key(normalized)
                or previous_taiwan_enabled != bool(normalized.get("taiwan_enabled"))
            ):
                await self._drop_taiwan_client()
                self._next_taiwan_poll_at = 0.0
                if bool(normalized.get("taiwan_enabled")):
                    self._stage_source_state({"taiwan_alerts_baselined": False})
            self._sync_manual_targets(normalized, clear_on_empty=True)
            client = self._client_instance()
            client.api_key = service.effective_api_key(normalized)
            client.timeout_seconds = float(
                normalized.get("request_timeout_seconds") or 15
            )
            client.request_attempts = int(normalized.get("request_attempts") or 3)
            service.update_plugin_config(self.config, normalized)
            retention_days = int(normalized.get("state_retention_days") or 30)
            max_entries = int(normalized.get("state_max_entries") or 2000)
            with suppress(Exception):
                await self._seen_store.prune(
                    retention_days=retention_days,
                    max_entries=max_entries,
                )
            self._delivery_status = service.prune_delivery_status(
                self._delivery_status,
                retention_days=retention_days,
                max_entries=max_entries,
            )
            await self.put_kv_data(SETTINGS_KEY, normalized)
            await self.put_kv_data(GROUPS_KEY, self._groups)
            await self._commit_source_state()
            await self.put_kv_data(DELIVERY_STATUS_KEY, self._delivery_status)
        return json_response(
            {
                "ok": True,
                "revision": normalized["revision"],
                "message": "设置已保存。",
            }
        )

    async def page_test_source(self):
        payload = await request.json(default={})
        payload = payload if isinstance(payload, Mapping) else {}
        source = str(payload.get("source") or "current").lower()
        if source == "current":
            source = service.select_data_source(
                self._settings, self._source_state
            ).active_source
        if source not in {"api", "rss"}:
            return json_response(
                {"ok": False, "source": source, "message": "当前没有可测试的数据来源。"}
            )
        started = time.perf_counter()
        try:
            if source == "api":
                result = await self._client_instance().test_api()
            else:
                result = await self._client_instance().test_rss()
            result = dict(result)
            result["latency_ms"] = round((time.perf_counter() - started) * 1000)
            result["item_count"] = result.get("count", 0)
            return json_response(result)
        except Exception as exc:
            return json_response(
                {
                    "ok": False,
                    "source": source,
                    "latency_ms": round((time.perf_counter() - started) * 1000),
                    "message": self._safe_error(exc),
                }
            )

    async def _preview_weather_messages(
        self, source: str, raw_city: Any
    ) -> tuple[list[str], list[dict[str, Any]]]:
        """Build dashboard previews for one region using the send-time filters."""

        if source == "taiwan":
            raise service.ValidationError("台湾中央气象署来源只提供预警预览。")
        city = service.normalize_city(raw_city)
        if not service.region_has_weather(city):
            raise service.ValidationError(f"地区「{city}」没有可用的天气页面。")
        if not service.weather_city_allowed(city, self._settings):
            raise service.ValidationError(f"地区「{city}」已被天气地区黑名单过滤。")
        forecasts = await self._fetch_weather_source(source, [city])
        messages: list[str] = []
        items: list[dict[str, Any]] = []
        for forecast in forecasts:
            message = service.format_weather_forecast(
                forecast,
                title_prefix=self._settings.get("weather_title_prefix"),
                send_source_footer=bool(
                    self._settings.get("send_source_footer", True)
                ),
            )
            messages.append(message)
            items.append(
                {
                    "kind": "weather",
                    "source": str(getattr(forecast, "source", source) or source),
                    "city": str(getattr(forecast, "city", city) or city),
                    "message": message,
                }
            )
        if not messages:
            raise CWAClientError("当前来源未返回该地区的天气数据。")
        return messages, items

    def _preview_selected_regions(self, raw_city: Any) -> set[str]:
        """Normalize the preview region exactly like a subscription would."""

        text = str(raw_city or "").strip()
        if not text:
            return set()
        try:
            return {service.normalize_city(text)}
        except service.ValidationError as exc:
            raise service.ValidationError(f"预览地区无效：{exc}") from exc

    def _preview_alert_allowed(
        self, event: Any, selected: Collection[str]
    ) -> bool:
        """Apply the same city filters the scheduled dispatch uses."""

        city_blacklist = [
            str(item) for item in self._settings.get("alert_city_blacklist", [])
        ]
        city_whitelist = [
            str(item) for item in self._settings.get("alert_city_whitelist", [])
        ]
        if city_blacklist and service.event_region_match(event, city_blacklist) is True:
            return False
        if city_whitelist and service.event_region_match(event, city_whitelist) is not True:
            return False
        if selected:
            return service.event_region_match(event, selected) is not False
        return True

    async def _preview_alert_messages(
        self, source: str, raw_city: Any
    ) -> tuple[list[str], list[dict[str, Any]]]:
        """Build warning previews for the selected region and data sources."""

        selected_regions = self._preview_selected_regions(raw_city)
        events: list[Any] = []
        failures: list[str] = []
        try:
            events.extend(await self._fetch_alert_source(source))
        except Exception as exc:
            failures.append(self._safe_error(exc))
        if failures and not events:
            raise CWAClientError("；".join(failures))
        messages: list[str] = []
        items: list[dict[str, Any]] = []
        for event in events:
            if not self._preview_alert_allowed(event, selected_regions):
                continue
            message = self._format_alert_message(event)
            messages.append(message)
            items.append(
                {
                    "kind": "alerts",
                    "source": str(self._event_field(event, "source") or ""),
                    "message": message,
                }
            )
            if len(messages) >= 5:
                break
        return messages, items

    async def page_preview(self):
        payload = await request.json(default={})
        payload = payload if isinstance(payload, Mapping) else {}
        kind = str(payload.get("kind") or "alerts").lower()
        requested_source = str(payload.get("source") or "current").lower()
        active_source = service.select_data_source(
            self._settings, self._source_state
        ).active_source
        source = active_source if requested_source == "current" else requested_source
        generated_at = datetime.now(service.TAIPEI_TIMEZONE).isoformat(
            timespec="seconds"
        )
        try:
            if kind == "weather":
                messages, items = await self._preview_weather_messages(
                    source, payload.get("city")
                )
            elif kind == "alerts":
                messages, items = await self._preview_alert_messages(
                    source, payload.get("city")
                )
            else:
                raise service.ValidationError("预览类型只支持天气或预警。")
            return json_response(
                {
                    "ok": True,
                    "source": source,
                    "sources": sorted({str(item["source"]) for item in items}),
                    "generated_at": generated_at,
                    "messages": messages,
                    "items": items,
                }
            )
        except Exception as exc:
            return json_response(
                {
                    "ok": False,
                    "source": source,
                    "generated_at": generated_at,
                    "message": self._safe_error(exc),
                    "messages": [],
                }
            )

    async def page_test_send(self):
        payload = await request.json(default={})
        payload = payload if isinstance(payload, Mapping) else {}
        target_id = str(payload.get("target_id") or "")
        if len(target_id) > 128:
            return error_response("群组目标識別碼格式過長。")
        target = next((item for item in self._groups if item["id"] == target_id), None)
        if not target:
            return error_response("找不到指定的已登记群组。", status_code=404)
        succeeded, error = await self._send_text(
            target["target_umo"],
            "【中国气象预警播报测试】\n此消息由插件管理页主动发送。",
        )
        if not succeeded:
            return json_response({"ok": False, "message": error or "发送失敗。"})
        sent_at = datetime.now(service.TAIPEI_TIMEZONE).isoformat(timespec="seconds")
        target["tested_at"] = sent_at
        await self.put_kv_data(GROUPS_KEY, self._groups)
        return json_response(
            {"ok": True, "message": "测试消息已交由平台介面发送。", "sent_at": sent_at}
        )

    async def page_test_taiwan(self):
        """Probe the Taiwan CWA source without exposing the authorization code."""

        payload = await request.json(default={})
        payload = payload if isinstance(payload, Mapping) else {}
        del payload
        started = time.perf_counter()
        if not service.effective_api_key(self._settings):
            return json_response(
                {
                    "ok": False,
                    "message": "尚未设置中央气象署开放数据授权码。",
                    "latency_ms": 0,
                }
            )
        try:
            client = await self._taiwan_client_instance()
            result = await client.test()
        except Exception as exc:
            return json_response(
                {
                    "ok": False,
                    "latency_ms": round((time.perf_counter() - started) * 1000),
                    "message": self._safe_error(exc),
                }
            )
        response = dict(result)
        response["latency_ms"] = round((time.perf_counter() - started) * 1000)
        response.setdefault("ok", True)
        return json_response(response)

    async def page_delete_target(self, target_id: str | None = None):
        payload = await request.json(default={})
        payload = payload if isinstance(payload, Mapping) else {}
        target_id = str(target_id or payload.get("target_id") or "")
        if len(target_id) > 128:
            return error_response("群组目标識別碼格式過長。")
        try:
            revision = int(payload.get("revision", -1))
        except (TypeError, ValueError):
            return error_response("设置版本格式无效。")
        async with self._state_lock:
            if revision != int(self._settings.get("revision", 0)):
                return error_response(
                    "设置已由其他操作更新，請重新整理后再操作。",
                    status_code=409,
                )
            target = next(
                (item for item in self._groups if item["id"] == target_id), None
            )
            if not target:
                return error_response("找不到指定的已登记群组。", status_code=404)
            self._groups = [item for item in self._groups if item["id"] != target_id]
            target_umo = str(target.get("target_umo") or "")
            self._settings["manual_targets"] = [
                item
                for item in self._settings.get("manual_targets", [])
                if str(item) != target_umo
            ]
            self._settings["subscriptions"] = [
                item
                for item in self._settings.get("subscriptions", [])
                if item.get("target_umo") != target_umo
            ]
            self._settings["revision"] = revision + 1
            service.update_plugin_config(self.config, self._settings)
            await self.put_kv_data(GROUPS_KEY, self._groups)
            await self.put_kv_data(SETTINGS_KEY, self._settings)
        return json_response(
            {
                "ok": True,
                "revision": self._settings["revision"],
                "message": "已移除群组及其播报规则。",
            }
        )

    def _target_public_state(self, target: Mapping[str, Any]) -> dict[str, Any]:
        result = dict(target)
        error = self._validate_target_umo(str(target.get("target_umo") or ""))
        result["available"] = error is None
        result["availability_message"] = error or "平台已載入並支援主动消息。"
        return result

    def _event_is_recent(
        self,
        event: AlertEvent,
        *,
        minutes: int | None = None,
        hours: int | None = None,
    ) -> bool:
        timestamp = self._parse_datetime(event.published_at or event.effective_at)
        if timestamp is None:
            return False
        maximum_age = (
            timedelta(minutes=minutes)
            if minutes is not None
            else timedelta(hours=hours or 0)
        )
        age = datetime.now(timezone.utc) - timestamp.astimezone(timezone.utc)
        earliest_age = -maximum_age if minutes is not None else timedelta(minutes=-5)
        return earliest_age <= age <= maximum_age

    def _event_is_expired(self, event: AlertEvent) -> bool:
        expires = self._parse_datetime(event.expires_at)
        return bool(
            expires and expires.astimezone(timezone.utc) < datetime.now(timezone.utc)
        )

    @staticmethod
    def _parse_datetime(value: Any) -> datetime | None:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            try:
                parsed = parsedate_to_datetime(text)
            except (TypeError, ValueError, OverflowError):
                return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=service.TAIPEI_TIMEZONE)
        return parsed

    def _safe_error(self, exc: BaseException) -> str:
        message = str(exc).strip() or exc.__class__.__name__
        api_key = service.effective_api_key(self._settings)
        if api_key:
            # Raw key plus the forms the same key takes after URL encoding.
            variants = {
                api_key,
                quote(api_key, safe=""),
                quote(api_key),
                quote_plus(api_key, safe=""),
                quote_plus(api_key),
            }
            for variant in sorted(variants, key=len, reverse=True):
                if variant:
                    message = message.replace(variant, "***")
        # ``Bearer <token>`` header values, standalone or after authorization=.
        message = _SENSITIVE_BEARER_PATTERN.sub("Bearer ***", message)
        # ``authorization=…`` / ``api_key=…`` / ``token=…`` values, any case.
        message = _SENSITIVE_ASSIGNMENT_PATTERN.sub(
            lambda match: f"{match.group(1)}=***",
            message,
        )
        return message[:500]


__all__ = ["CWAAlertPlugin"]
