from __future__ import annotations

import hashlib
import os
import re
import unicodedata
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .china_locations import CITY_IDS
from .china_regions import (
    REGION_NODES,
    RegionError,
    normalize_region,
    parse_region_chain,
    region_area_id,
    region_covers,
    region_node,
    region_tree_payload,
    region_weather_display,
    text_mentions_region,
)

CHINA_TIMEZONE = timezone(timedelta(hours=8), name="Asia/Shanghai")
TAIPEI_TIMEZONE = CHINA_TIMEZONE  # Backward-compatible alias used by old UI code.
DEFAULT_POLL_INTERVAL_SECONDS = 120
DEFAULT_FORECAST_TIMES = ("07:30", "18:30")
MAX_FORECAST_TIMES = 4
MAX_MESSAGE_LENGTH = 1800
STATE_RETENTION_DAYS = 30
STATE_MAX_ENTRIES = 2000
DEFAULT_REQUEST_TIMEOUT_SECONDS = 15
DEFAULT_REQUEST_ATTEMPTS = 3
DEFAULT_FORECAST_GRACE_MINUTES = 30
DEFAULT_FALLBACK_RECENT_HOURS = 6
DEFAULT_ALERT_TITLE_PREFIX = "【中国气象预警】"
DEFAULT_WEATHER_TITLE_PREFIX = "【天气预报】"
DEFAULT_SEND_SOURCE_FOOTER = True
DEFAULT_COMMAND_WEATHER_ENABLED = True
DEFAULT_COMMAND_STATUS_ENABLED = True
DEFAULT_COMMAND_TEST_ENABLED = True
DEFAULT_COMMAND_TEST_WEATHER_ENABLED = True
DEFAULT_COMMAND_TEST_ALERT_ENABLED = True
DEFAULT_COMMAND_REGISTER_ENABLED = True
DEFAULT_COMMAND_UNREGISTER_ENABLED = True
DEFAULT_VERBOSE_LOGGING = False
DEFAULT_TAIWAN_ENABLED = False
DEFAULT_TAIWAN_POLL_INTERVAL_SECONDS = 600

OFFICIAL_CITIES = tuple(CITY_IDS)

ALERT_TYPE_LABELS = {
    "earthquake": "地震",
    "tsunami": "海啸",
    "typhoon": "台风",
    "rainstorm": "暴雨",
    "snowstorm": "暴雪",
    "cold": "寒潮／低温",
    "wind": "大风",
    "dust": "沙尘暴",
    "heat": "高温",
    "drought": "干旱",
    "thunder": "雷电",
    "hail": "冰雹",
    "frost": "霜冻",
    "fog": "大雾",
    "road_ice": "道路结冰",
    "other": "其他气象灾害",
}
ALERT_TYPES = tuple(ALERT_TYPE_LABELS)
NATIONAL_ALERT_TYPES = frozenset({"typhoon"})
SOURCE_MODES = frozenset({"auto", "api", "rss"})
CITIES = OFFICIAL_CITIES
DEFAULT_SETTINGS = {
    "revision": 0,
    "enabled": False,
    "source_mode": "auto",
    "api_key": "",
    "poll_interval_seconds": DEFAULT_POLL_INTERVAL_SECONDS,
    "subscriptions": [],
}

_CATEGORY_ALIASES = {
    **{key: key for key in ALERT_TYPES},
    "地震": "earthquake",
    "earthquake": "earthquake",
    "海啸": "tsunami",
    "tsunami": "tsunami",
    "台风": "typhoon",
    "暴雨": "rainstorm",
    "强降雨": "rainstorm",
    "暴雪": "snowstorm",
    "大雪": "snowstorm",
    "寒潮": "cold",
    "低温": "cold",
    "霜冻": "frost",
    "大风": "wind",
    "强风": "wind",
    "沙尘暴": "dust",
    "沙尘": "dust",
    "高温": "heat",
    "酷热": "heat",
    "干旱": "drought",
    "雷电": "thunder",
    "雷暴": "thunder",
    "冰雹": "hail",
    "大雾": "fog",
    "浓雾": "fog",
    "道路结冰": "road_ice",
    "其他气象灾害": "other",
    "其他": "other",
    "heavy_rain": "rainstorm",
    "rainstorm": "rainstorm",
    "snowstorm": "snowstorm",
    "strong_wind": "wind",
    "high_temperature": "heat",
    "low_temperature": "cold",
    "dust_storm": "dust",
    "thunder": "thunder",
    "hail": "hail",
    "road_ice": "road_ice",
}
_TIME_PATTERN = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_RSS_TITLE_PREFIX_PATTERN = re.compile(
    r"^\s*\d{1,2}\s*/\s*\d{1,2}\s+"
    r"\d{1,2}\s*:\s*\d{2}(?:\s*:\s*\d{2})?\s*"
    r"(?:发布|发布)\s*[:：\-－—|｜]?\s*",
)


class ValidationError(ValueError):
    """Represent invalid persisted or dashboard configuration."""


@dataclass(frozen=True, slots=True)
class SourceDecision:
    """Describe the data source selected for the next polling cycle."""

    requested_mode: str
    active_source: str
    is_fallback: bool
    reason: str
    api_key_configured: bool

    @property
    def status_label(self) -> str:
        """Return a Simplified Chinese label for the dashboard."""

        if self.active_source == "api":
            return "综合灾害接口"
        if self.active_source == "rss" and self.is_fallback:
            return "备用接口降级中"
        if self.active_source == "rss":
            return "备用接口"
        return "数据源不可用"


@dataclass(frozen=True, slots=True)
class ForecastSlot:
    """Represent one due daily forecast delivery slot."""

    date: str
    time: str
    key: str


def default_settings() -> dict[str, Any]:
    """Return a new default settings dictionary.

    Returns:
        Independent settings dictionary suitable for plugin KV storage.
    """
    return {
        "revision": 0,
        "enabled": False,
        "source_mode": "auto",
        "api_key": "",
        "poll_interval_seconds": DEFAULT_POLL_INTERVAL_SECONDS,
        "request_timeout_seconds": DEFAULT_REQUEST_TIMEOUT_SECONDS,
        "request_attempts": DEFAULT_REQUEST_ATTEMPTS,
        "max_message_length": MAX_MESSAGE_LENGTH,
        "forecast_grace_minutes": DEFAULT_FORECAST_GRACE_MINUTES,
        "fallback_recent_hours": DEFAULT_FALLBACK_RECENT_HOURS,
        "state_retention_days": STATE_RETENTION_DAYS,
        "state_max_entries": STATE_MAX_ENTRIES,
        "alert_title_prefix": DEFAULT_ALERT_TITLE_PREFIX,
        "weather_title_prefix": DEFAULT_WEATHER_TITLE_PREFIX,
        "send_source_footer": DEFAULT_SEND_SOURCE_FOOTER,
        "command_register_enabled": DEFAULT_COMMAND_REGISTER_ENABLED,
        "command_unregister_enabled": DEFAULT_COMMAND_UNREGISTER_ENABLED,
        "command_weather_enabled": DEFAULT_COMMAND_WEATHER_ENABLED,
        "command_status_enabled": DEFAULT_COMMAND_STATUS_ENABLED,
        "command_test_enabled": DEFAULT_COMMAND_TEST_ENABLED,
        "command_test_weather_enabled": DEFAULT_COMMAND_TEST_WEATHER_ENABLED,
        "command_test_alert_enabled": DEFAULT_COMMAND_TEST_ALERT_ENABLED,
        "default_forecast_times": list(DEFAULT_FORECAST_TIMES),
        "default_alert_types": list(ALERT_TYPES),
        "default_cities": ["北京"],
        "verbose_logging": DEFAULT_VERBOSE_LOGGING,
        "taiwan_enabled": DEFAULT_TAIWAN_ENABLED,
        "taiwan_poll_interval_seconds": DEFAULT_TAIWAN_POLL_INTERVAL_SECONDS,
        "manual_targets": [],
        "target_whitelist": [],
        "target_blacklist": [],
        "city_whitelist": [],
        "city_blacklist": [],
        "alert_type_whitelist": [],
        "alert_type_blacklist": [],
        "weather_target_whitelist": [],
        "weather_target_blacklist": [],
        "weather_city_whitelist": [],
        "weather_city_blacklist": [],
        "alert_target_whitelist": [],
        "alert_target_blacklist": [],
        "alert_city_whitelist": [],
        "alert_city_blacklist": [],
        "subscriptions": [],
    }


PLUGIN_CONFIG_KEYS = (
    "enabled",
    "source_mode",
    "poll_interval_seconds",
    "request_timeout_seconds",
    "request_attempts",
    "max_message_length",
    "forecast_grace_minutes",
    "fallback_recent_hours",
    "state_retention_days",
    "state_max_entries",
    "alert_title_prefix",
    "weather_title_prefix",
    "send_source_footer",
    "command_register_enabled",
    "command_unregister_enabled",
    "command_weather_enabled",
    "command_status_enabled",
    "command_test_enabled",
    "command_test_weather_enabled",
    "command_test_alert_enabled",
    "default_forecast_times",
    "default_alert_types",
    "default_cities",
    "verbose_logging",
    "taiwan_enabled",
    "taiwan_poll_interval_seconds",
    "manual_targets",
    "target_whitelist",
    "target_blacklist",
    "city_whitelist",
    "city_blacklist",
    "alert_type_whitelist",
    "alert_type_blacklist",
    "weather_target_whitelist",
    "weather_target_blacklist",
    "weather_city_whitelist",
    "weather_city_blacklist",
    "alert_target_whitelist",
    "alert_target_blacklist",
    "alert_city_whitelist",
    "alert_city_blacklist",
)


def extract_plugin_config(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """Extract supported AstrBotConfig fields from a plugin config mapping.

    Args:
        config: AstrBotConfig or plain mapping produced by ``_conf_schema.json``.

    Returns:
        Flat mapping of plugin config fields that are present.
    """

    if not isinstance(config, Mapping):
        return {}
    result = {key: config[key] for key in PLUGIN_CONFIG_KEYS if key in config}
    if "subscriptions" in config:
        result["subscriptions"] = config["subscriptions"]
    return result


def merge_plugin_config(
    kv_settings: Mapping[str, Any] | None, config: Any
) -> dict[str, Any]:
    """Merge stored KV settings with the AstrBot plugin config mapping.

    Values from the plugin config page take precedence so the schema driven
    form is authoritative, while an empty ``subscriptions`` list never wipes
    the rules the plugin page wrote (AstrBot keeps that field invisible).
    """

    merged = dict(kv_settings) if isinstance(kv_settings, Mapping) else {}
    plugin_config = extract_plugin_config(config)
    config_subscriptions = plugin_config.pop("subscriptions", None)
    if plugin_config:
        merged.update(plugin_config)
    if config_subscriptions:
        merged["subscriptions"] = config_subscriptions
    return merged


def resolve_settings(
    kv_settings: Mapping[str, Any] | None, config: Any
) -> tuple[dict[str, Any], str, str | None]:
    """Resolve the effective settings for ``kv_settings`` plus plugin config.

    Returns:
        ``(settings, source, error)`` where ``source`` is ``"merged"`` when
        the plugin config page was applied, ``"saved"`` when that config was
        invalid and the stored settings were kept, or ``"defaults"`` when both
        were invalid and the plugin falls back to a disabled preset.
    """

    raw = dict(kv_settings) if isinstance(kv_settings, Mapping) else {}
    config_error: str | None = None
    try:
        return normalize_settings(merge_plugin_config(raw, config)), "merged", None
    except ValidationError as exc:
        config_error = str(exc)
    try:
        return normalize_settings(raw), "saved", config_error
    except ValidationError as exc:
        return (
            default_settings(),
            "defaults",
            f"{config_error}；已保存设置也无效：{exc}",
        )


def update_plugin_config(config: Any, settings: Mapping[str, Any]) -> None:
    """Write normalized settings back into an AstrBotConfig instance.

    Args:
        config: AstrBotConfig or mutable mapping.  AstrBotConfig supports
            ``save_config``; plain mappings are updated in memory.
        settings: Normalized runtime settings.
    """

    if not isinstance(config, Mapping) and not hasattr(config, "__setitem__"):
        return
    for key in PLUGIN_CONFIG_KEYS:
        if key in settings:
            config[key] = settings[key]
    if "subscriptions" in settings:
        config["subscriptions"] = settings["subscriptions"]
    save = getattr(config, "save_config", None)
    if callable(save):
        save()


def default_source_state() -> dict[str, Any]:
    """Return a new source-health state dictionary.

    Returns:
        Serializable source state with neutral health values.
    """
    return {
        "active_source": "rss",
        "requested_mode": "auto",
        "is_fallback": False,
        "api_available": None,
        "rss_available": None,
        "api_consecutive_failures": 0,
        "last_api_success_at": None,
        "last_api_error": None,
        "last_rss_success_at": None,
        "last_rss_error": None,
        "last_switch_at": None,
        "taiwan_available": None,
        "taiwan_consecutive_failures": 0,
        "last_taiwan_success_at": None,
        "last_taiwan_error": None,
        "taiwan_alerts_baselined": False,
    }


def update_taiwan_state(
    state: Mapping[str, Any] | None,
    *,
    succeeded: bool,
    error: str | None = None,
) -> dict[str, Any]:
    """Update the Taiwan source health fields without touching mainland ones."""

    updated = dict(state) if isinstance(state, Mapping) else default_source_state()
    now = datetime.now(TAIPEI_TIMEZONE).isoformat(timespec="seconds")
    updated["taiwan_available"] = bool(succeeded)
    if succeeded:
        updated["taiwan_consecutive_failures"] = 0
        updated["last_taiwan_success_at"] = now
        updated["last_taiwan_error"] = None
    else:
        try:
            failures = int(updated.get("taiwan_consecutive_failures") or 0) + 1
        except (TypeError, ValueError):
            failures = 1
        updated["taiwan_consecutive_failures"] = failures
        updated["last_taiwan_error"] = str(error or "未知错误")[:500]
    return updated


def normalize_city(value: Any) -> str:
    """Normalize a mainland province, city or district name.

    The canonical value is a region key from :mod:`china_regions`: provinces
    keep their short name (``云南``), cities keep their short name (``普洱``)
    and districts are qualified with their city (``深圳南山``).  Common
    suffixes, fully qualified names and unique district short names are all
    accepted.
    """

    text = str(value or "").strip()
    if not text:
        raise ValidationError("不支持的城市或地区：空白")
    try:
        return normalize_region(text)
    except RegionError as exc:
        raise ValidationError(str(exc)) from exc


def normalize_alert_type(value: Any) -> str:
    """Normalize one alert category to its internal identifier.

    Args:
        value: Internal or Traditional Chinese category value.

    Returns:
        Canonical alert category identifier.

    Raises:
        ValidationError: The category is not supported.
    """
    candidate = str(value or "").strip()
    normalized = _CATEGORY_ALIASES.get(candidate)
    if normalized is None:
        normalized = _CATEGORY_ALIASES.get(candidate.lower())
    if normalized is None:
        raise ValidationError(f"不支持的灾害类型：{candidate or '空白'}")
    return normalized


def _normalize_int_setting(
    raw: Mapping[str, Any],
    key: str,
    default: int,
    minimum: int,
    maximum: int,
    label: str,
) -> int:
    """Validate one bounded integer plugin setting."""

    try:
        value = int(raw.get(key, default))
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{label}必须是 {minimum} 至 {maximum} 的整数。") from exc
    if not minimum <= value <= maximum:
        raise ValidationError(f"{label}必须介于 {minimum} 至 {maximum}。")
    return value


def _normalize_text_setting(
    raw: Mapping[str, Any],
    key: str,
    default: str,
    label: str,
    *,
    max_length: int = 80,
) -> str:
    """Validate one short text plugin setting."""

    value = str(raw.get(key, default) or "").strip()
    if len(value) > max_length:
        raise ValidationError(f"{label}不可超过 {max_length} 个字符。")
    return value or default


def _normalize_default_forecast_times(raw: Mapping[str, Any]) -> list[str]:
    """Validate the default daily forecast time list."""

    values = raw.get("default_forecast_times", list(DEFAULT_FORECAST_TIMES))
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValidationError("默认天气播报时间必须是数组。")
    result: list[str] = []
    for value in values:
        candidate = str(value or "").strip()
        if not _TIME_PATTERN.fullmatch(candidate):
            raise ValidationError(f"无效的默认天气播报时间：{candidate or '空白'}")
        if candidate not in result:
            result.append(candidate)
    result.sort()
    if not result:
        raise ValidationError("默认天气播报时间至少需要一个。")
    if len(result) > MAX_FORECAST_TIMES:
        raise ValidationError(f"默认天气播报时间最多 {MAX_FORECAST_TIMES} 个。")
    return result


def _normalize_default_alert_types(raw: Mapping[str, Any]) -> list[str]:
    """Validate the default alert category list."""

    values = raw.get("default_alert_types", list(ALERT_TYPES))
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValidationError("默认灾害类型必须是数组。")
    result: list[str] = []
    for value in values:
        category = normalize_alert_type(value)
        if category not in result:
            result.append(category)
    if not result:
        raise ValidationError("默认灾害类型至少需要选择一个。")
    return result


def _normalize_default_cities(raw: Mapping[str, Any]) -> list[str]:
    """Validate the default city list."""

    values = raw.get("default_cities", ["北京"])
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValidationError("默认城市必须是数组。")
    result: list[str] = []
    for value in values:
        city = normalize_city(value)
        if city not in result:
            result.append(city)
    if not result:
        raise ValidationError("默认城市至少需要选择一个。")
    return result


_TARGET_UMO_PATTERN = re.compile(
    r"^[^:]+:(?:group|groupmessage|private|friend|friendmessage):.+$",
    re.I,
)


def _normalize_manual_targets(raw: Mapping[str, Any]) -> list[str]:
    """Validate manually configured target UMOs.

    The full AstrBot UMO is ``platform:message_type:session_id``.  Both group
    and private chats are accepted so the plugin no longer requires an
    in-group register command.
    """

    values = raw.get("manual_targets", [])
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValidationError("手动推送目标必须是数组。")
    result: list[str] = []
    for value in values:
        target = str(value or "").strip()
        if not target:
            continue
        if not _TARGET_UMO_PATTERN.fullmatch(target):
            raise ValidationError(
                f"推送目标 UMO 格式无效：{target}。"
                "正确格式例如 aiocqhttp:GroupMessage:123456 或 telegram:FriendMessage:123456。"
            )
        if target not in result:
            result.append(target)
    return result


def _normalize_umo_list(
    raw: Mapping[str, Any], key: str, label: str
) -> list[str]:
    """Validate a list of full AstrBot UMO strings."""

    values = raw.get(key, [])
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValidationError(f"{label}必须是数组。")
    result: list[str] = []
    for value in values:
        target = str(value or "").strip()
        if not target:
            continue
        if not _TARGET_UMO_PATTERN.fullmatch(target):
            raise ValidationError(
                f"{label} UMO 格式无效：{target}。"
                "正确格式例如 aiocqhttp:GroupMessage:123456 或 telegram:FriendMessage:123456。"
            )
        if target not in result:
            result.append(target)
    return result


def _normalize_city_list(
    raw: Mapping[str, Any], key: str, label: str
) -> list[str]:
    """Validate a list of canonical city/province names."""

    values = raw.get(key, [])
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValidationError(f"{label}必须是数组。")
    result: list[str] = []
    for value in values:
        city = normalize_city(value)
        if city not in result:
            result.append(city)
    return result


def _normalize_alert_type_list(
    raw: Mapping[str, Any], key: str, label: str
) -> list[str]:
    """Validate a list of canonical alert category identifiers."""

    values = raw.get(key, [])
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValidationError(f"{label}必须是数组。")
    result: list[str] = []
    for value in values:
        category = normalize_alert_type(value)
        if category not in result:
            result.append(category)
    return result


def normalize_subscription(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize one subscription rule.

    Daily weather and weather alerts are configured independently so one chat
    can receive only daily forecasts, only alerts, or both.
    """

    if not isinstance(raw, Mapping):
        raise ValidationError("订阅规则必须是对象。")

    target_umo = str(raw.get("target_umo") or "").strip()
    if not target_umo:
        raise ValidationError("订阅规则缺少推送目标。")
    if len(target_umo) > 1024:
        raise ValidationError("推送目标格式过长。")

    subscription_id = str(raw.get("id") or "").strip()
    if not subscription_id:
        digest = hashlib.sha256(target_umo.encode("utf-8")).hexdigest()[:16]
        subscription_id = f"subscription-{digest}"
    if len(subscription_id) > 128:
        raise ValidationError("订阅识别码格式过长。")

    enabled = _normalize_bool(raw.get("enabled", True), "订阅启用状态")
    legacy_cities = raw.get("cities", [])
    if isinstance(legacy_cities, (str, bytes)) or not isinstance(
        legacy_cities, Sequence
    ):
        raise ValidationError("订阅城市必须是数组。")

    def normalize_cities(value: Any, label: str) -> list[str]:
        if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
            raise ValidationError(f"{label}必须是数组。")
        result: list[str] = []
        for item in value:
            city = normalize_city(item)
            if city not in result:
                result.append(city)
        return result

    forecast_enabled = _normalize_bool(
        raw.get("forecast_enabled", True), "日常天气推送启用状态"
    )
    if "alert_enabled" in raw:
        alert_enabled = _normalize_bool(
            raw.get("alert_enabled"), "天气预警推送启用状态"
        )
    else:
        legacy_alert_types = raw.get("alert_types")
        alert_enabled = (
            bool(legacy_alert_types)
            if legacy_alert_types is not None
            else True
        )

    forecast_cities = normalize_cities(
        raw.get("forecast_cities", legacy_cities), "日常天气城市"
    )
    alert_cities = normalize_cities(
        raw.get("alert_cities", legacy_cities), "预警城市"
    )

    times_value = raw.get("forecast_times", list(DEFAULT_FORECAST_TIMES))
    if isinstance(times_value, (str, bytes)) or not isinstance(times_value, Sequence):
        raise ValidationError("日常天气播报时间必须是数组。")
    forecast_times: list[str] = []
    for value in times_value:
        candidate = str(value or "").strip()
        if not _TIME_PATTERN.fullmatch(candidate):
            raise ValidationError(f"无效的日常天气播报时间：{candidate or '空白'}")
        if candidate not in forecast_times:
            forecast_times.append(candidate)
    forecast_times.sort()
    if len(forecast_times) > MAX_FORECAST_TIMES:
        raise ValidationError(f"每个目标最多设置 {MAX_FORECAST_TIMES} 个播报时间。")

    alerts_value = raw.get("alert_types", list(ALERT_TYPES))
    if isinstance(alerts_value, (str, bytes)) or not isinstance(alerts_value, Sequence):
        raise ValidationError("灾害类型必须是数组。")
    alert_types: list[str] = []
    for value in alerts_value:
        alert_type = normalize_alert_type(value)
        if alert_type not in alert_types:
            alert_types.append(alert_type)

    if forecast_enabled and not forecast_cities:
        raise ValidationError("启用日常天气推送时至少需要选择一个城市。")
    if forecast_enabled and not forecast_times:
        raise ValidationError("启用日常天气推送时至少需要一个播报时间。")
    if alert_enabled and not alert_types:
        raise ValidationError("启用天气预警推送时至少需要选择一个灾害类型。")
    if not forecast_enabled and not alert_enabled:
        raise ValidationError("日常天气推送和天气预警推送不能同时关闭。")

    return {
        "id": subscription_id,
        "target_umo": target_umo,
        "enabled": enabled,
        "forecast_enabled": forecast_enabled,
        "forecast_cities": forecast_cities,
        "forecast_times": forecast_times,
        "alert_enabled": alert_enabled,
        "alert_cities": alert_cities,
        "alert_types": alert_types,
    }


def normalize_settings(
    raw: Mapping[str, Any] | None,
    known_targets: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    previous: Mapping[str, Any] | None = None,
    *,
    existing_api_key: str | None = None,
) -> dict[str, Any]:
    """Validate and normalize all plugin settings.

    Args:
        raw: Settings mapping. Missing fields use documented defaults.
        known_targets: Optional registered targets used to reject enabled orphan rules.
        previous: Optional previous settings used to preserve an omitted secret.
        existing_api_key: Explicit secret to preserve when ``api_key`` is omitted.

    Returns:
        Serializable normalized settings.

    Raises:
        ValidationError: A field is malformed or subscriptions conflict.
    """
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise ValidationError("外掛设定必須是物件。")

    try:
        revision = int(raw.get("revision", 0))
    except (TypeError, ValueError) as exc:
        raise ValidationError("设定版本必須是非負整数。") from exc
    if revision < 0:
        raise ValidationError("设定版本必須是非負整数。")

    source_mode = str(raw.get("source_mode", "auto") or "").strip().lower()
    if source_mode not in SOURCE_MODES:
        raise ValidationError("资料来源模式必须是 auto、api 或 rss。")

    poll_interval = _normalize_int_setting(
        raw,
        "poll_interval_seconds",
        DEFAULT_POLL_INTERVAL_SECONDS,
        60,
        600,
        "轮询间隔（秒）",
    )
    request_timeout = _normalize_int_setting(
        raw,
        "request_timeout_seconds",
        DEFAULT_REQUEST_TIMEOUT_SECONDS,
        5,
        120,
        "请求超时（秒）",
    )
    request_attempts = _normalize_int_setting(
        raw,
        "request_attempts",
        DEFAULT_REQUEST_ATTEMPTS,
        1,
        5,
        "请求重试次数",
    )
    max_message_length = _normalize_int_setting(
        raw,
        "max_message_length",
        MAX_MESSAGE_LENGTH,
        200,
        5000,
        "单条消息最大长度",
    )
    forecast_grace_minutes = _normalize_int_setting(
        raw,
        "forecast_grace_minutes",
        DEFAULT_FORECAST_GRACE_MINUTES,
        0,
        180,
        "天气补发时间窗（分钟）",
    )
    fallback_recent_hours = _normalize_int_setting(
        raw,
        "fallback_recent_hours",
        DEFAULT_FALLBACK_RECENT_HOURS,
        1,
        72,
        "备用接口只播报最近 N 小时",
    )
    state_retention_days = _normalize_int_setting(
        raw,
        "state_retention_days",
        STATE_RETENTION_DAYS,
        1,
        365,
        "运行状态保留天数",
    )
    state_max_entries = _normalize_int_setting(
        raw,
        "state_max_entries",
        STATE_MAX_ENTRIES,
        100,
        20000,
        "运行状态最大条数",
    )
    alert_title_prefix = _normalize_text_setting(
        raw,
        "alert_title_prefix",
        DEFAULT_ALERT_TITLE_PREFIX,
        "预警标题前缀",
        max_length=40,
    )
    weather_title_prefix = _normalize_text_setting(
        raw,
        "weather_title_prefix",
        DEFAULT_WEATHER_TITLE_PREFIX,
        "天气标题前缀",
        max_length=40,
    )
    send_source_footer = _normalize_bool(
        raw.get("send_source_footer", DEFAULT_SEND_SOURCE_FOOTER),
        "发送数据来源行",
    )
    command_register_enabled = _normalize_bool(
        raw.get("command_register_enabled", DEFAULT_COMMAND_REGISTER_ENABLED),
        "启用 /cwa_register",
    )
    command_unregister_enabled = _normalize_bool(
        raw.get("command_unregister_enabled", DEFAULT_COMMAND_UNREGISTER_ENABLED),
        "启用 /cwa_unregister",
    )
    command_weather_enabled = _normalize_bool(
        raw.get("command_weather_enabled", DEFAULT_COMMAND_WEATHER_ENABLED),
        "启用 /cwa_weather",
    )
    command_status_enabled = _normalize_bool(
        raw.get("command_status_enabled", DEFAULT_COMMAND_STATUS_ENABLED),
        "启用 /cwa_status",
    )
    command_test_enabled = _normalize_bool(
        raw.get("command_test_enabled", DEFAULT_COMMAND_TEST_ENABLED),
        "启用 /cwa_test",
    )
    command_test_weather_enabled = _normalize_bool(
        raw.get(
            "command_test_weather_enabled",
            DEFAULT_COMMAND_TEST_WEATHER_ENABLED,
        ),
        "启用 /cwa_test_weather",
    )
    command_test_alert_enabled = _normalize_bool(
        raw.get(
            "command_test_alert_enabled",
            DEFAULT_COMMAND_TEST_ALERT_ENABLED,
        ),
        "启用 /cwa_test_alert",
    )
    verbose_logging = _normalize_bool(
        raw.get("verbose_logging", DEFAULT_VERBOSE_LOGGING),
        "详细日志",
    )
    taiwan_enabled = _normalize_bool(
        raw.get("taiwan_enabled", DEFAULT_TAIWAN_ENABLED),
        "台湾预警接入",
    )
    taiwan_poll_interval_seconds = _normalize_int_setting(
        raw,
        "taiwan_poll_interval_seconds",
        DEFAULT_TAIWAN_POLL_INTERVAL_SECONDS,
        120,
        3600,
        "台湾预警轮询间隔",
    )
    default_forecast_times = _normalize_default_forecast_times(raw)
    default_alert_types = _normalize_default_alert_types(raw)
    default_cities = _normalize_default_cities(raw)
    manual_targets = _normalize_manual_targets(raw)
    list_source = dict(raw)
    for new_key, legacy_key in (
        ("weather_target_whitelist", "target_whitelist"),
        ("weather_target_blacklist", "target_blacklist"),
        ("weather_city_whitelist", "city_whitelist"),
        ("weather_city_blacklist", "city_blacklist"),
        ("alert_target_whitelist", "target_whitelist"),
        ("alert_target_blacklist", "target_blacklist"),
        ("alert_city_whitelist", "city_whitelist"),
        ("alert_city_blacklist", "city_blacklist"),
    ):
        if new_key not in list_source and legacy_key in list_source:
            list_source[new_key] = list_source[legacy_key]

    target_whitelist = _normalize_umo_list(
        list_source, "target_whitelist", "目标白名单"
    )
    target_blacklist = _normalize_umo_list(
        list_source, "target_blacklist", "目标黑名单"
    )
    city_whitelist = _normalize_city_list(
        list_source, "city_whitelist", "城市白名单"
    )
    city_blacklist = _normalize_city_list(
        list_source, "city_blacklist", "城市黑名单"
    )
    alert_type_whitelist = _normalize_alert_type_list(
        list_source, "alert_type_whitelist", "预警类型白名单"
    )
    alert_type_blacklist = _normalize_alert_type_list(
        list_source, "alert_type_blacklist", "预警类型黑名单"
    )
    weather_target_whitelist = _normalize_umo_list(
        list_source, "weather_target_whitelist", "天气目标白名单"
    )
    weather_target_blacklist = _normalize_umo_list(
        list_source, "weather_target_blacklist", "天气目标黑名单"
    )
    weather_city_whitelist = _normalize_city_list(
        list_source, "weather_city_whitelist", "天气城市白名单"
    )
    weather_city_blacklist = _normalize_city_list(
        list_source, "weather_city_blacklist", "天气城市黑名单"
    )
    alert_target_whitelist = _normalize_umo_list(
        list_source, "alert_target_whitelist", "预警目标白名单"
    )
    alert_target_blacklist = _normalize_umo_list(
        list_source, "alert_target_blacklist", "预警目标黑名单"
    )
    alert_city_whitelist = _normalize_city_list(
        list_source, "alert_city_whitelist", "预警城市白名单"
    )
    alert_city_blacklist = _normalize_city_list(
        list_source, "alert_city_blacklist", "预警城市黑名单"
    )

    preserved_api_key = existing_api_key
    if preserved_api_key is None and isinstance(previous, Mapping):
        preserved_api_key = str(previous.get("api_key") or "")
    if "api_key" in raw:
        api_key = str(raw.get("api_key") or "").strip()
    else:
        api_key = str(preserved_api_key or "").strip()
    if len(api_key) > 512:
        raise ValidationError("授权碼格式過長。")

    subscriptions_value = raw.get("subscriptions", [])
    if isinstance(subscriptions_value, (str, bytes)) or not isinstance(
        subscriptions_value, Sequence
    ):
        raise ValidationError("訂閱规则必須是陣列。")
    subscriptions: list[dict[str, Any]] = []
    subscription_ids: set[str] = set()
    target_umos: set[str] = set()
    for item in subscriptions_value:
        subscription = normalize_subscription(item)
        if subscription["id"] in subscription_ids:
            raise ValidationError("訂閱識別碼不可重複。")
        if subscription["target_umo"] in target_umos:
            raise ValidationError("每个群组最多只能建立一條訂閱规则。")
        subscription_ids.add(subscription["id"])
        target_umos.add(subscription["target_umo"])
        subscriptions.append(subscription)

    if known_targets is not None:
        target_values: Any = (
            list(known_targets.values())
            if isinstance(known_targets, Mapping)
            else known_targets
        )
        registered_umos = {
            str(target.get("target_umo") or "").strip()
            for target in target_values
            if isinstance(target, Mapping)
        }
        registered_umos.update(manual_targets)
        orphaned = [
            subscription["target_umo"]
            for subscription in subscriptions
            if subscription["enabled"]
            and subscription["target_umo"] not in registered_umos
        ]
        if orphaned:
            raise ValidationError("訂閱规则包含尚未登記的群组目标。")

    return {
        "revision": revision,
        "enabled": _normalize_bool(raw.get("enabled", False), "插件启用状态"),
        "source_mode": source_mode,
        "api_key": api_key,
        "poll_interval_seconds": poll_interval,
        "request_timeout_seconds": request_timeout,
        "request_attempts": request_attempts,
        "max_message_length": max_message_length,
        "forecast_grace_minutes": forecast_grace_minutes,
        "fallback_recent_hours": fallback_recent_hours,
        "state_retention_days": state_retention_days,
        "state_max_entries": state_max_entries,
        "alert_title_prefix": alert_title_prefix,
        "weather_title_prefix": weather_title_prefix,
        "send_source_footer": send_source_footer,
        "command_register_enabled": command_register_enabled,
        "command_unregister_enabled": command_unregister_enabled,
        "command_weather_enabled": command_weather_enabled,
        "command_status_enabled": command_status_enabled,
        "command_test_enabled": command_test_enabled,
        "command_test_weather_enabled": command_test_weather_enabled,
        "command_test_alert_enabled": command_test_alert_enabled,
        "verbose_logging": verbose_logging,
        "taiwan_enabled": taiwan_enabled,
        "taiwan_poll_interval_seconds": taiwan_poll_interval_seconds,
        "default_forecast_times": default_forecast_times,
        "default_alert_types": default_alert_types,
        "default_cities": default_cities,
        "manual_targets": manual_targets,
        "target_whitelist": target_whitelist,
        "target_blacklist": target_blacklist,
        "city_whitelist": city_whitelist,
        "city_blacklist": city_blacklist,
        "alert_type_whitelist": alert_type_whitelist,
        "alert_type_blacklist": alert_type_blacklist,
        "weather_target_whitelist": weather_target_whitelist,
        "weather_target_blacklist": weather_target_blacklist,
        "weather_city_whitelist": weather_city_whitelist,
        "weather_city_blacklist": weather_city_blacklist,
        "alert_target_whitelist": alert_target_whitelist,
        "alert_target_blacklist": alert_target_blacklist,
        "alert_city_whitelist": alert_city_whitelist,
        "alert_city_blacklist": alert_city_blacklist,
        "subscriptions": subscriptions,
    }


def normalize_group_target(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize one explicitly registered group target.

    Args:
        raw: Group registry mapping assembled by the AstrBot integration.

    Returns:
        Serializable normalized group target.

    Raises:
        ValidationError: Required target metadata is missing or too long.
    """
    if not isinstance(raw, Mapping):
        raise ValidationError("群组目标必須是物件。")
    target_umo = str(raw.get("target_umo") or "").strip()
    if not target_umo:
        raise ValidationError("群组目标缺少完整 UMO。")
    if len(target_umo) > 1024:
        raise ValidationError("群组目标 UMO 格式過長。")

    target_id = str(raw.get("id") or "").strip()
    if not target_id:
        digest = hashlib.sha256(target_umo.encode("utf-8")).hexdigest()[:16]
        target_id = f"target-{digest}"

    normalized: dict[str, Any] = {
        "id": _bounded_text(target_id, "群组目标識別碼", 128, required=True),
        "target_umo": target_umo,
        "platform_id": _bounded_text(
            raw.get("platform_id"), "平台实例識別碼", 256, required=True
        ),
        "platform_type": _bounded_text(
            raw.get("platform_type"), "平台類型", 128, required=True
        ),
        "group_id": _bounded_text(
            raw.get("group_id"), "群组識別碼", 256, required=True
        ),
        "display_name": _bounded_text(
            raw.get("display_name") or raw.get("group_id"),
            "群组显示名稱",
            80,
            required=True,
        ),
        "registered_at": _normalize_timestamp(
            raw.get("registered_at") or datetime.now(TAIPEI_TIMEZONE)
        ),
        "enabled": _normalize_bool(raw.get("enabled", True), "群组目标启用状态"),
    }
    tested_at = raw.get("tested_at")
    normalized["tested_at"] = (
        _normalize_timestamp(tested_at) if tested_at not in (None, "") else None
    )
    return normalized


def normalize_group_registry(raw: Any) -> list[dict[str, Any]]:
    """Validate and normalize the explicitly registered group collection.

    Args:
        raw: Sequence of targets, or a mapping whose values are targets.

    Returns:
        Deduplicated normalized group target list.

    Raises:
        ValidationError: Registry structure or a target is invalid.
    """
    if raw is None:
        return []
    values: Any = list(raw.values()) if isinstance(raw, Mapping) else raw
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValidationError("群组登記资料必須是陣列或物件。")

    targets: list[dict[str, Any]] = []
    ids: set[str] = set()
    umos: set[str] = set()
    for item in values:
        target = normalize_group_target(item)
        if target["id"] in ids or target["target_umo"] in umos:
            raise ValidationError("群组登記资料含有重複目标。")
        ids.add(target["id"])
        umos.add(target["target_umo"])
        targets.append(target)
    return targets


def _resolve_effective_api_key(
    settings: Mapping[str, Any],
    environ: Mapping[str, str] | None = None,
) -> tuple[str, bool]:
    """Resolve the authorization code that is actually used and its origin.

    A missing, empty or whitespace-only environment variable counts as unset,
    so it never shadows a usable stored key.  Both :func:`effective_api_key`
    and :func:`public_settings` reuse this function, which keeps the dashboard
    metadata in sync with the key the clients really receive.

    Args:
        settings: Normalized or partially normalized plugin settings.
        environ: Optional environment mapping, primarily for deterministic tests.

    Returns:
        ``(key, from_environment)`` with the trimmed effective key.
    """

    environment = os.environ if environ is None else environ
    environment_value = environment.get("CWA_API_KEY")
    environment_key = str(
        environment_value if environment_value is not None else ""
    ).strip()
    stored_value = settings.get("api_key")
    stored_key = str(stored_value if stored_value is not None else "").strip()
    if environment_key:
        return environment_key, True
    return stored_key, False


def effective_api_key(
    settings: Mapping[str, Any],
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve the Taiwan CWA authorization code.

    The environment variable takes precedence so operators can keep the secret
    out of the plugin configuration.  Mainland sources ignore this value.

    Args:
        settings: Normalized or partially normalized plugin settings.
        environ: Optional environment mapping, primarily for deterministic tests.

    Returns:
        Effective authorization code, or an empty string when none is set.
    """

    key, _ = _resolve_effective_api_key(settings, environ)
    return key


def public_settings(
    settings: Mapping[str, Any],
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Create a dashboard-safe settings view without the API secret.

    The stored authorization code belongs to the Taiwan CWA source; the page
    only reports whether a key is available, never the secret itself.  The
    reported metadata always describes the key that :func:`effective_api_key`
    returns.

    Args:
        settings: Plugin settings containing an optional API key.
        environ: Optional environment mapping used to resolve key precedence.

    Returns:
        Settings copy with key presence and suffix metadata.
    """
    result = dict(settings)
    result.pop("api_key", None)
    resolved_key, from_environment = _resolve_effective_api_key(settings, environ)
    result["api_key_configured"] = bool(resolved_key)
    result["api_key_suffix"] = resolved_key[-4:] if resolved_key else ""
    result["api_key_from_environment"] = from_environment
    return result


def select_data_source(
    settings: Mapping[str, Any],
    source_state: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> SourceDecision:
    """Select the primary NMC API or the China Weather fallback.

    No authorization code is required.  ``auto`` prefers the NMC JSON API and
    falls back to China Weather after three consecutive failures.
    """

    del environ
    mode = str(settings.get("source_mode") or "auto").strip().lower()
    if mode not in SOURCE_MODES:
        mode = "auto"
    state = source_state or {}
    try:
        failures = max(0, int(state.get("api_consecutive_failures", 0)))
    except (TypeError, ValueError):
        failures = 0

    if mode == "rss":
        return SourceDecision(mode, "rss", False, "已设置为仅使用备用接口。", False)
    if mode == "api":
        return SourceDecision(mode, "api", False, "已设置为仅使用综合灾害接口。", False)
    if failures >= 3:
        return SourceDecision(
            mode,
            "rss",
            True,
            "综合灾害接口连续失败三次，暂时改用备用接口。",
            False,
        )
    return SourceDecision(mode, "api", False, "优先使用综合灾害接口。", False)


def update_source_state(
    settings: Mapping[str, Any],
    source_state: Mapping[str, Any] | None,
    *,
    source: str,
    succeeded: bool,
    error: str | None = None,
    now: datetime | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Record one source attempt and recompute the active source.

    Args:
        settings: Current plugin settings.
        source_state: Existing serializable health state.
        source: Attempted source, either ``api`` or ``rss``.
        succeeded: Whether the attempt completed successfully.
        error: Optional sanitized error summary.
        now: Attempt time. Defaults to current China time.
        environ: Optional environment mapping for source selection.

    Returns:
        Updated serializable health state.

    Raises:
        ValidationError: The source identifier is unsupported.
    """
    if source not in {"api", "rss"}:
        raise ValidationError("来源健康状态只支援 api 或 rss。")
    state = default_source_state()
    if source_state:
        state.update(dict(source_state))
    timestamp = _normalize_timestamp(now or datetime.now(CHINA_TIMEZONE))

    if source == "api":
        state["api_available"] = bool(succeeded)
        if succeeded:
            state["api_consecutive_failures"] = 0
            state["last_api_success_at"] = timestamp
            state["last_api_error"] = None
        else:
            try:
                failures = int(state.get("api_consecutive_failures", 0))
            except (TypeError, ValueError):
                failures = 0
            state["api_consecutive_failures"] = max(0, failures) + 1
            state["last_api_error"] = str(error or "未知错误")[:500]
    else:
        state["rss_available"] = bool(succeeded)
        if succeeded:
            state["last_rss_success_at"] = timestamp
            state["last_rss_error"] = None
        else:
            state["last_rss_error"] = str(error or "未知错误")[:500]

    previous_source = str(state.get("active_source") or "")
    decision = select_data_source(settings, state, environ)
    state["active_source"] = decision.active_source
    state["requested_mode"] = decision.requested_mode
    state["is_fallback"] = decision.is_fallback
    if previous_source != decision.active_source:
        state["last_switch_at"] = timestamp
    return state


_MAINLAND_ALERT_ID_PATTERN = re.compile(r"\b(\d{12,14}_\d{14})\b")


def event_fingerprint(event: Any) -> str:
    """Build a source-independent SHA-256 identity for one alert event.

    API-only identifiers, RSS GUIDs, source names, and tracking query strings are
    deliberately excluded so a source switch does not replay the same warning.

    Args:
        event: Mapping, dataclass, or object representing an alert event.

    Returns:
        Lowercase hexadecimal SHA-256 digest.
    """
    category = _event_category(event)
    official_id = str(_value(event, "official_id", "id", default="") or "").strip()
    if match := _MAINLAND_ALERT_ID_PATTERN.search(official_id):
        alert_id = match.group(1)
        cancelled = "1" if bool(
            _value(event, "is_cancellation", "is_cancelled", "cancelled", default=False)
        ) else "0"
        return hashlib.sha256(
            f"{category}\x1f{alert_id}\x1f{cancelled}".encode("utf-8")
        ).hexdigest()
    raw_title = unicodedata.normalize(
        "NFKC", str(_value(event, "title", "headline", default="") or "")
    )
    title = _canonical_fingerprint_text(
        _RSS_TITLE_PREFIX_PATTERN.sub("", raw_title, count=1)
    )
    bulletin = _normalize_bulletin(
        _value(event, "bulletin_no", "report_no", "serial_no", default="")
    )
    areas = sorted(
        {
            canonical
            for area in _event_areas(event)
            if (canonical := _canonical_fingerprint_text(area))
        }
    )
    description = _canonical_fingerprint_text(
        _value(event, "description", "summary", "content", default="")
    )
    parts = [category, title, bulletin, "|".join(areas), description]
    canonical = "\x1f".join(parts)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _list_allows(value: str, whitelist: Sequence[str], blacklist: Sequence[str]) -> bool:
    """Apply blacklist-first list filtering to one value."""

    if value in blacklist:
        return False
    if whitelist and value not in whitelist:
        return False
    return True


def _target_allowed_with_keys(
    target_umo: str,
    settings: Mapping[str, Any] | None,
    whitelist_key: str,
    blacklist_key: str,
) -> bool:
    if not settings:
        return True
    whitelist = [str(item) for item in settings.get(whitelist_key, [])]
    blacklist = [str(item) for item in settings.get(blacklist_key, [])]
    return _list_allows(str(target_umo), whitelist, blacklist)


def target_allowed(target_umo: str, settings: Mapping[str, Any] | None) -> bool:
    """Check legacy shared target blacklist/whitelist for one UMO."""

    return _target_allowed_with_keys(
        target_umo, settings, "target_whitelist", "target_blacklist"
    )


def weather_target_allowed(
    target_umo: str, settings: Mapping[str, Any] | None
) -> bool:
    """Check daily-weather target blacklist/whitelist."""

    return _target_allowed_with_keys(
        target_umo,
        settings,
        "weather_target_whitelist",
        "weather_target_blacklist",
    )


def alert_target_allowed(
    target_umo: str, settings: Mapping[str, Any] | None
) -> bool:
    """Check alert target blacklist/whitelist."""

    return _target_allowed_with_keys(
        target_umo,
        settings,
        "alert_target_whitelist",
        "alert_target_blacklist",
    )


def _region_list_allows(
    region_key: str, whitelist: Sequence[str], blacklist: Sequence[str]
) -> bool:
    """Apply a region blacklist/whitelist to one selected region.

    A blacklist entry blocks every region inside it (blacklisting ``深圳``
    also blocks ``深圳南山``); a whitelist entry allows both the regions it
    contains and the parent region that contains it.
    """

    def _contains(outer_key: str, inner_key: str) -> bool:
        try:
            outer = region_node(outer_key)
            inner = region_node(inner_key)
        except RegionError:
            return outer_key == inner_key
        if outer.province != inner.province:
            return False
        if outer.city is None:
            return True
        if outer.city != inner.city:
            return False
        if outer.district is None:
            return True
        return outer.district == inner.district

    for entry in blacklist:
        if _contains(entry, region_key):
            return False
    if whitelist:
        return any(
            _contains(entry, region_key) or _contains(region_key, entry)
            for entry in whitelist
        )
    return True


_PROVINCE_NAMES = frozenset(
    key for key, node in REGION_NODES.items() if node.level == "province"
)

_EPICENTER_PREFIXES = (
    "中国地震台网正式测定：",
    "中国地震台网正式测定:",
    "震中位于",
    "震中在",
    "震中",
    "发生于",
    "发生在",
    "位于",
)

# Characters that mark an explicit city / district reference.  A city whose
# name is also a province name (吉林市, 海南州) needs one of these before the
# bare spelling counts as a hit.
_CITY_REFERENCE_MARKERS = frozenset("市州盟地区县旗区")


def _is_ceic_event(event: Any) -> bool:
    """Return whether ``event`` comes from the China Earthquake Networks Center."""

    link = str(_value(event, "link", "url", default="") or "").lower()
    if "ceic.ac.cn" in link:
        return True
    text = " ".join(
        str(_value(event, name, default="") or "")
        for name in ("title", "description", "summary", "content")
    )
    return "中国地震台网" in text or "震中" in text


def _strip_epicenter_noise(text: str) -> str:
    """Drop ``震中`` style modifiers so the area prefix can be parsed."""

    value = unicodedata.normalize("NFKC", str(text or "")).strip()
    changed = True
    while changed:
        changed = False
        for prefix in _EPICENTER_PREFIXES:
            if value.startswith(prefix):
                value = value[len(prefix) :].strip(" ：:，,、-—")
                changed = True
    return value


def _chain_depth(chain: tuple[str | None, str | None, str | None] | None) -> int:
    """Return how many levels a parsed region chain carries."""

    if not chain or not chain[0]:
        return -1
    return sum(1 for part in chain if part)


def _ceic_region_chain(
    event: Any,
) -> tuple[str | None, str | None, str | None] | None:
    """Parse the most specific area chain out of a CEIC earthquake event."""

    best: tuple[str | None, str | None, str | None] | None = None
    best_depth = -1
    for area in _event_areas(event):
        chain = parse_region_chain(_strip_epicenter_noise(area))
        depth = _chain_depth(chain)
        if depth > best_depth:
            best = chain
            best_depth = depth
    return best


def _mentions_city_name(name: str, text: str) -> bool:
    """Return whether ``name`` is mentioned with an explicit city marker."""

    start = 0
    while True:
        index = text.find(name, start)
        if index < 0:
            return False
        tail = text[index + len(name) :]
        if tail and tail[0] in _CITY_REFERENCE_MARKERS:
            return True
        start = index + 1


def _text_fallback_matches(node: Any, key: str, text: str) -> bool:
    """Match one selected region node against free-form warning text.

    Province names are only a hit for province level nodes.  A city node whose
    own name is also a province name (吉林市, 海南州) requires an explicit city
    reference, so a sibling city's warning that merely names the province is
    not delivered.  District nodes still need both the district name and its
    parent city.
    """

    if node.level == "district":
        if key in text:
            return True
        if not node.district or node.district not in text:
            return False
        return not node.city or node.city in text
    if node.level == "city":
        if key in text:
            return True
        if not node.city:
            return False
        if node.city in _PROVINCE_NAMES and not _mentions_city_name(
            node.city, text
        ):
            # A bare province spelling stays ambiguous, but an area string that
            # is exactly the city name names the city itself and must not be
            # dropped just because it carries no explicit 市 marker.
            return text.strip() == node.city
        return node.city in text
    return bool(node.province and node.province in text)


def _event_region_chain(event: Any) -> tuple[str | None, str | None, str | None]:
    """Return the province/city/district chain a warning was issued for."""

    values = tuple(
        str(_value(event, name, default="") or "").strip()
        for name in ("province", "city", "district")
    )
    if any(values):
        return (
            values[0] or None,
            values[1] or None,
            values[2] or None,
        )
    if _is_ceic_event(event):
        chain = _ceic_region_chain(event)
        if chain:
            return chain
    for area in _event_areas(event):
        chain = parse_region_chain(area)
        if chain:
            return chain
    return (None, None, None)


def event_region_match(event: Any, selected: Collection[str]) -> bool | None:
    """Check whether an event is covered by any selected region.

    Args:
        event: Alert event mapping or object.
        selected: Canonical region keys chosen by the user.

    Returns:
        ``True`` when the event is covered, ``False`` when it is known to be
        outside every selection, and ``None`` when the event carries no usable
        location information at all.
    """

    if not selected:
        return None
    chain = _event_region_chain(event)
    if any(chain):
        for key in selected:
            try:
                covered = region_covers(key, *chain)
            except RegionError:
                continue
            if covered:
                return True
        return False
    areas = _event_areas(event)
    if not areas:
        return None
    text = " ".join(areas)
    for key in selected:
        node = REGION_NODES.get(key)
        if node is None:
            if key and key in text:
                return True
            continue
        if _text_fallback_matches(node, key, text):
            return True
    if not text_mentions_region(text):
        # The warning names no modelled region at all (for example a foreign
        # earthquake or a national typhoon bulletin), so keep the legacy
        # "deliver rather than miss" behaviour.
        return None
    return False


def weather_city_allowed(
    city: str, settings: Mapping[str, Any] | None
) -> bool:
    """Apply daily-weather region blacklist/whitelist to one region."""

    if not settings:
        return True
    try:
        canonical = normalize_city(city)
    except ValidationError:
        canonical = str(city)
    whitelist = [str(item) for item in settings.get("weather_city_whitelist", [])]
    blacklist = [str(item) for item in settings.get("weather_city_blacklist", [])]
    return _region_list_allows(canonical, whitelist, blacklist)


def region_has_weather(key: str) -> bool:
    """Return whether a region has a China Weather forecast page.

    Taiwan counties without a China Weather page are still selectable for
    warnings; callers skip them for daily forecasts instead of retrying
    forever.
    """

    try:
        region_area_id(normalize_region(key))
    except (RegionError, ValidationError):
        return False
    return True


def subscription_accepts_event(
    subscription: Mapping[str, Any],
    event: Any,
    settings: Mapping[str, Any] | None = None,
) -> bool:
    """Check enabled state, alert mode, lists, category and city filters."""

    if not bool(subscription.get("enabled", False)):
        return False
    if not bool(subscription.get("alert_enabled", True)):
        return False

    target_umo = str(subscription.get("target_umo") or "")
    if not alert_target_allowed(target_umo, settings):
        return False

    category = _event_category(event)
    selected_types = {
        _CATEGORY_ALIASES.get(str(value), str(value))
        for value in subscription.get("alert_types", [])
    }
    if category not in selected_types:
        return False

    if settings:
        global_whitelist = [
            _CATEGORY_ALIASES.get(str(item), str(item))
            for item in settings.get("alert_type_whitelist", [])
        ]
        global_blacklist = [
            _CATEGORY_ALIASES.get(str(item), str(item))
            for item in settings.get("alert_type_blacklist", [])
        ]
        if not _list_allows(category, global_whitelist, global_blacklist):
            return False

    if category in NATIONAL_ALERT_TYPES and not subscription.get("alert_cities"):
        return True

    selected_regions: set[str] = set()
    for value in subscription.get("alert_cities", []):
        try:
            selected_regions.add(normalize_city(value))
        except ValidationError:
            continue

    if settings:
        city_whitelist = [
            str(item) for item in settings.get("alert_city_whitelist", [])
        ]
        city_blacklist = [
            str(item) for item in settings.get("alert_city_blacklist", [])
        ]
        if city_blacklist and event_region_match(event, city_blacklist) is True:
            return False
        if city_whitelist and event_region_match(event, city_whitelist) is not True:
            return False

    if selected_regions:
        matched = event_region_match(event, selected_regions)
        if matched is None:
            return True
        return matched
    return True


def filter_subscriptions(
    subscriptions: Sequence[Mapping[str, Any]],
    event: Any,
    settings: Mapping[str, Any] | None = None,
) -> list[Mapping[str, Any]]:
    """Return enabled subscriptions matching one alert event."""

    return [
        subscription
        for subscription in subscriptions
        if subscription_accepts_event(subscription, event, settings)
    ]


def format_weather_forecast(
    forecast: Any,
    *,
    max_periods: int = 3,
    title_prefix: str | None = None,
    source_label: str | None = None,
    send_source_footer: bool = True,
) -> str:
    """Format a mainland city forecast as plain Simplified Chinese text."""

    if max_periods <= 0:
        raise ValueError("max_periods 必须大于零。")
    city = str(
        _value(forecast, "city", "location_name", "location", default="未指定城市")
        or "未指定城市"
    ).strip()
    try:
        city = region_weather_display(normalize_city(city))
    except ValidationError:
        pass

    prefix = str(title_prefix or DEFAULT_WEATHER_TITLE_PREFIX).strip()
    lines = [f"{prefix}{city}"]
    issued_at = _value(
        forecast,
        "issued_at",
        "published_at",
        "update_time",
        default=None,
    )
    if issued_at:
        lines.append(f"更新时间：{_display_time(issued_at)}")

    periods = _value(forecast, "periods", "time_periods", default=[])
    if not isinstance(periods, Sequence) or isinstance(periods, (str, bytes)):
        periods = []
    for index, period in enumerate(periods[:max_periods], start=1):
        start = _value(period, "start_time", "start", default=None)
        end = _value(period, "end_time", "end", default=None)
        if start and end:
            time_range = f"{_display_time(start)}－{_display_time(end)}"
        elif start:
            time_range = _display_time(start)
        elif end:
            time_range = _display_time(end)
        else:
            time_range = "预报时段未提供"
        lines.append(f"\n{index}. {time_range}")

        weather = _value(period, "weather", "description", "wx", default=None)
        if weather not in (None, ""):
            lines.append(f"天气：{str(weather).strip()}")
        probability = _value(
            period,
            "rain_probability",
            "precipitation_probability",
            "pop",
            default=None,
        )
        if probability not in (None, ""):
            probability_text = str(probability).strip()
            if not probability_text.endswith("%"):
                probability_text += "%"
            lines.append(f"降水概率：{probability_text}")
        minimum = _value(
            period, "min_temperature", "min_temp", "minimum_temperature", default=None
        )
        maximum = _value(
            period, "max_temperature", "max_temp", "maximum_temperature", default=None
        )
        if minimum not in (None, "") or maximum not in (None, ""):
            minimum_text = str(minimum).strip() if minimum not in (None, "") else "—"
            maximum_text = str(maximum).strip() if maximum not in (None, "") else "—"
            lines.append(f"温度：{minimum_text}～{maximum_text} °C")
        comfort = _value(period, "comfort", "comfort_index", "ci", default=None)
        if comfort not in (None, ""):
            lines.append(f"风力：{str(comfort).strip()}")

    if not periods:
        lines.append("目前没有可显示的预报时段。")
    link = _value(forecast, "link", "url", default=None)
    if link:
        lines.append(f"\n官方链接：{_clean_url(str(link))}")
    if send_source_footer:
        lines.append(f"数据来源：{source_label or '中国天气网（中央气象台）'}")
    return "\n".join(lines)


def format_alert_event(
    event: Any,
    *,
    title_prefix: str | None = None,
    source_label: str | None = None,
    send_source_footer: bool = True,
) -> str:
    """Format one mainland weather warning as plain Simplified Chinese text."""

    category = _event_category(event)
    label = ALERT_TYPE_LABELS[category]
    cancelled = bool(
        _value(event, "is_cancellation", "is_cancelled", "cancelled", default=False)
    )
    prefix = str(title_prefix or DEFAULT_ALERT_TITLE_PREFIX).strip()
    heading = f"{prefix}｜{label}{'解除／取消信息' if cancelled else ''}"
    lines = [heading]
    title = _value(event, "title", "headline", default=None)
    if title:
        lines.append(str(title).strip())

    bulletin = _value(event, "bulletin_no", "report_no", "serial_no", default=None)
    if bulletin:
        lines.append(f"报次：{str(bulletin).strip()}")
    published = _value(
        event,
        "published_at",
        "published_time",
        "sent_at",
        default=None,
    )
    if published:
        lines.append(f"发布时间：{_display_time(published)}")
    effective = _value(event, "effective_at", "effective_time", default=None)
    if effective:
        lines.append(f"生效时间：{_display_time(effective)}")
    expires = _value(event, "expires_at", "expire_time", default=None)
    if expires:
        lines.append(f"到期时间：{_display_time(expires)}")

    areas = _event_areas(event)
    if areas:
        lines.append(f"影响区域：{'、'.join(areas)}")
    magnitude = _value(event, "magnitude", default=None)
    if magnitude not in (None, ""):
        lines.append(f"地震规模：{str(magnitude).strip()}")
    location = _value(event, "location", "epicenter", default=None)
    if location:
        lines.append(f"位置：{str(location).strip()}")

    description = _value(event, "description", "summary", "content", default=None)
    if description:
        lines.append(f"\n{str(description).strip()}")
    link = _value(event, "link", "url", default=None)
    if link:
        lines.append(f"\n官方链接：{_clean_url(str(link))}")
    if send_source_footer:
        if source_label:
            footer_source = source_label
        elif str(_value(event, "source", default="") or "").strip().lower() == "taiwan":
            footer_source = "中央气象署开放数据（CWA Open Data）"
        else:
            footer_source = "国家预警信息发布中心 / 中央气象台"
        lines.append(f"数据来源：{footer_source}")
    return "\n".join(lines)


def split_message(
    text: str,
    max_chars: int = MAX_MESSAGE_LENGTH,
    *,
    limit: int | None = None,
) -> list[str]:
    """Split plain text into platform-safe chunks without losing content.

    Paragraph and line boundaries are preferred. Hard splitting is only used
    when an individual unbroken segment itself exceeds the configured limit.

    Args:
        text: Plain text to split.
        max_chars: Maximum number of Python characters in each chunk.
        limit: Backward-compatible keyword override for ``max_chars``.

    Returns:
        Non-empty chunks, each no longer than ``limit``.

    Raises:
        ValueError: The selected character limit is not positive.
    """
    selected_limit = max_chars if limit is None else limit
    if selected_limit <= 0:
        raise ValueError("讯息長度上限必須大於零。")
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return []

    pieces: list[str] = []
    for paragraph in normalized.split("\n\n"):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        pieces.extend(_split_long_segment(paragraph, selected_limit))

    chunks: list[str] = []
    current = ""
    for piece in pieces:
        separator = "\n\n" if current else ""
        if len(current) + len(separator) + len(piece) <= selected_limit:
            current += separator + piece
            continue
        if current:
            chunks.append(current)
        current = piece
    if current:
        chunks.append(current)
    return chunks


def event_is_recent(
    event: Any,
    *,
    now: datetime | None = None,
    window_minutes: int = 5,
) -> bool:
    """Check whether an event falls inside a symmetric freshness window.

    The small future allowance handles clock skew between the bot host and the
    official feed. This is intended for first-start earthquake baselining.

    Args:
        event: Alert event mapping, dataclass, or object.
        now: Comparison time. Defaults to current Taipei time.
        window_minutes: Maximum absolute age in minutes.

    Returns:
        True when the published time is parseable and inside the window.

    Raises:
        ValueError: ``window_minutes`` is negative.
    """
    if window_minutes < 0:
        raise ValueError("事件新鮮度时间窗不可为負数。")
    published = _parse_datetime(
        _value(
            event,
            "published_at",
            "published_time",
            "sent_at",
            default=None,
        )
    )
    if published is None:
        return False
    current = now or datetime.now(TAIPEI_TIMEZONE)
    if current.tzinfo is None:
        current = current.replace(tzinfo=TAIPEI_TIMEZONE)
    age = abs(current.astimezone(timezone.utc) - published.astimezone(timezone.utc))
    return age <= timedelta(minutes=window_minutes)


def should_download_typhoon_bulletin(event: Any) -> bool:
    """Mainland warning source does not publish the old CWA bulletin image."""

    del event
    return False


def forecast_slot_key(target_umo: str, date: str, send_time: str) -> str:
    """Build a compact stable key for one target's daily forecast slot.

    Args:
        target_umo: Full unified message origin.
        date: Local calendar date in ISO format.
        send_time: Scheduled local time in HH:MM format.

    Returns:
        Stable non-secret slot key.

    Raises:
        ValidationError: Date or time format is invalid.
    """
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except (TypeError, ValueError) as exc:
        raise ValidationError("天气播报日期格式必須是 YYYY-MM-DD。") from exc
    if not _TIME_PATTERN.fullmatch(str(send_time or "")):
        raise ValidationError("天气播报时间格式必須是 HH:MM。")
    digest = hashlib.sha256(str(target_umo).encode("utf-8")).hexdigest()[:16]
    return f"forecast:{digest}:{date}:{send_time}"


def due_forecast_slots(
    subscription: Mapping[str, Any],
    sent_slot_keys: Collection[str] | Mapping[str, Any],
    *,
    now: datetime | None = None,
    grace_minutes: int = 30,
) -> list[ForecastSlot]:
    """Return unsent forecast slots inside the allowed late-send window.

    Yesterday is also checked so a 23:xx schedule can be delivered shortly
    after midnight without widening the normal 30-minute recovery window.

    Args:
        subscription: Normalized subscription rule.
        sent_slot_keys: Collection or mapping of already completed slot keys.
        now: Current time. Naive values are interpreted as Taipei local time.
        grace_minutes: Inclusive late-send allowance in minutes.

    Returns:
        Due slots ordered by their scheduled instant.

    Raises:
        ValueError: ``grace_minutes`` is negative.
    """
    if grace_minutes < 0:
        raise ValueError("補送时间窗不可为負数。")
    if not bool(subscription.get("enabled", False)) or not bool(
        subscription.get("forecast_enabled", False)
    ):
        return []
    current = _as_taipei(now or datetime.now(TAIPEI_TIMEZONE))
    sent = (
        set(sent_slot_keys.keys())
        if isinstance(sent_slot_keys, Mapping)
        else set(sent_slot_keys)
    )
    candidates: list[tuple[datetime, ForecastSlot]] = []
    for day_offset in (1, 0):
        local_date = (current - timedelta(days=day_offset)).date()
        for send_time in subscription.get("forecast_times", []):
            send_time = str(send_time)
            if not _TIME_PATTERN.fullmatch(send_time):
                continue
            hour, minute = (int(part) for part in send_time.split(":"))
            scheduled = datetime(
                local_date.year,
                local_date.month,
                local_date.day,
                hour,
                minute,
                tzinfo=TAIPEI_TIMEZONE,
            )
            if not scheduled <= current <= scheduled + timedelta(minutes=grace_minutes):
                continue
            date_text = local_date.isoformat()
            key = forecast_slot_key(
                str(subscription.get("target_umo") or ""), date_text, send_time
            )
            if key not in sent:
                candidates.append((scheduled, ForecastSlot(date_text, send_time, key)))
    candidates.sort(key=lambda item: item[0])
    return [slot for _, slot in candidates]


def mark_event_seen(
    seen_events: Mapping[str, Any] | None,
    event: Any,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record an event fingerprint and prune the resulting state.

    Args:
        seen_events: Existing fingerprint-to-record mapping.
        event: Alert event to mark.
        now: Observation time.

    Returns:
        New pruned seen-event mapping.
    """
    result = dict(seen_events or {})
    fingerprint = event_fingerprint(event)
    timestamp = _normalize_timestamp(now or datetime.now(CHINA_TIMEZONE))
    existing = result.get(fingerprint)
    record = dict(existing) if isinstance(existing, Mapping) else {}
    first_seen = (
        existing.get("first_seen_at")
        if isinstance(existing, Mapping) and existing.get("first_seen_at")
        else timestamp
    )
    record.update(
        {
            "fingerprint": fingerprint,
            "category": _event_category(event),
            "first_seen_at": first_seen,
            "last_seen_at": timestamp,
        }
    )
    result[fingerprint] = record
    return prune_seen_events(result, now=now)


def event_was_seen(seen_events: Mapping[str, Any] | None, event: Any) -> bool:
    """Check whether an event fingerprint is already stored.

    Args:
        seen_events: Existing fingerprint-to-record mapping.
        event: Alert event to check.

    Returns:
        True when the event is present in state.
    """
    return event_fingerprint(event) in (seen_events or {})


def prune_seen_events(
    seen_events: Mapping[str, Any] | None,
    *,
    now: datetime | None = None,
    retention_days: int = STATE_RETENTION_DAYS,
    max_entries: int = STATE_MAX_ENTRIES,
) -> dict[str, Any]:
    """Remove expired, malformed, and excess seen-event records.

    Args:
        seen_events: Fingerprint-to-record mapping.
        now: Current time used for retention comparison.
        retention_days: Maximum record age in days.
        max_entries: Maximum retained records after age pruning.

    Returns:
        New mapping ordered from newest to oldest.

    Raises:
        ValueError: Retention or entry limits are invalid.
    """
    return _prune_records(
        seen_events,
        timestamp_fields=("last_seen_at", "first_seen_at"),
        now=now,
        retention_days=retention_days,
        max_entries=max_entries,
    )


def delivery_key(event_fingerprint_value: str, target_umo: str, part: str) -> str:
    """Build a stable key for one event/target/message-part delivery.

    Args:
        event_fingerprint_value: Event SHA-256 identity.
        target_umo: Full unified message origin.
        part: ``text`` or ``image``.

    Returns:
        Stable delivery-state key.

    Raises:
        ValidationError: The part is unsupported.
    """
    if part not in {"text", "image"}:
        raise ValidationError("传送部分只支援 text 或 image。")
    target_digest = hashlib.sha256(str(target_umo).encode("utf-8")).hexdigest()[:16]
    return f"{event_fingerprint_value}:{target_digest}:{part}"


def mark_delivery_status(
    delivery_status: Mapping[str, Any] | None,
    *,
    event_fingerprint_value: str,
    target_umo: str,
    part: str,
    succeeded: bool,
    error: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record one text or image delivery attempt and prune state.

    Args:
        delivery_status: Existing delivery state mapping.
        event_fingerprint_value: Event SHA-256 identity.
        target_umo: Full unified message origin.
        part: ``text`` or ``image``.
        succeeded: Whether AstrBot accepted the delivery.
        error: Optional sanitized failure summary.
        now: Attempt time.

    Returns:
        New pruned delivery-state mapping.
    """
    result = dict(delivery_status or {})
    key = delivery_key(event_fingerprint_value, target_umo, part)
    previous = result.get(key)
    try:
        attempts = (
            int(previous.get("attempts", 0)) if isinstance(previous, Mapping) else 0
        )
    except (TypeError, ValueError):
        attempts = 0
    timestamp = _normalize_timestamp(now or datetime.now(CHINA_TIMEZONE))
    delivered_at = (
        timestamp
        if succeeded
        else previous.get("delivered_at")
        if isinstance(previous, Mapping)
        else None
    )
    result[key] = {
        "event_fingerprint": str(event_fingerprint_value),
        "target_umo": str(target_umo),
        "part": part,
        "status": "success" if succeeded else "failed",
        "attempts": max(0, attempts) + 1,
        "last_attempt_at": timestamp,
        "delivered_at": delivered_at,
        "error": None if succeeded else str(error or "未知错误")[:500],
    }
    return prune_delivery_status(result, now=now)


def delivery_succeeded(
    delivery_status: Mapping[str, Any] | None,
    event_fingerprint_value: str,
    target_umo: str,
    part: str,
) -> bool:
    """Check whether one event part was delivered successfully.

    Args:
        delivery_status: Existing delivery state mapping.
        event_fingerprint_value: Event SHA-256 identity.
        target_umo: Full unified message origin.
        part: ``text`` or ``image``.

    Returns:
        True only for a stored successful delivery.
    """
    key = delivery_key(event_fingerprint_value, target_umo, part)
    record = (delivery_status or {}).get(key)
    return isinstance(record, Mapping) and record.get("status") == "success"


def prune_delivery_status(
    delivery_status: Mapping[str, Any] | None,
    *,
    now: datetime | None = None,
    retention_days: int = STATE_RETENTION_DAYS,
    max_entries: int = STATE_MAX_ENTRIES,
) -> dict[str, Any]:
    """Remove expired, malformed, and excess delivery records.

    Args:
        delivery_status: Delivery-key-to-record mapping.
        now: Current time used for retention comparison.
        retention_days: Maximum record age in days.
        max_entries: Maximum retained records after age pruning.

    Returns:
        New mapping ordered from newest to oldest.

    Raises:
        ValueError: Retention or entry limits are invalid.
    """
    return _prune_records(
        delivery_status,
        timestamp_fields=("last_attempt_at", "delivered_at"),
        now=now,
        retention_days=retention_days,
        max_entries=max_entries,
    )


def normalize_registry(raw: Any) -> list[dict[str, Any]]:
    """Compatibility wrapper for group registry normalization.

    Args:
        raw: Sequence or mapping of explicitly registered group targets.

    Returns:
        Normalized group target list.
    """
    return normalize_group_registry(raw)


def alert_matches_subscription(event: Any, subscription: Mapping[str, Any]) -> bool:
    """Compatibility wrapper using event-first argument order.

    Args:
        event: Alert event mapping, dataclass, or object.
        subscription: Normalized subscription rule.

    Returns:
        True when the subscription should receive the event.
    """
    return subscription_accepts_event(subscription, event)


def format_alert(event: Any) -> str:
    """Compatibility wrapper for Traditional Chinese alert formatting.

    Args:
        event: Alert event mapping, dataclass, or object.

    Returns:
        Formatted alert text.
    """
    return format_alert_event(event)


def format_forecast(forecast: Any, *, max_periods: int = 3) -> str:
    """Compatibility wrapper for Traditional Chinese forecast formatting.

    Args:
        forecast: Forecast mapping, dataclass, or object.
        max_periods: Maximum number of periods to display.

    Returns:
        Formatted forecast text.
    """
    return format_weather_forecast(forecast, max_periods=max_periods)


def _normalize_bool(value: Any, field_name: str) -> bool:
    """Normalize a common JSON-compatible boolean representation.

    Args:
        value: Candidate boolean value.
        field_name: Traditional Chinese field label for errors.

    Returns:
        Normalized boolean.

    Raises:
        ValidationError: The value cannot be interpreted as a boolean.
    """
    if isinstance(value, bool):
        return value
    if value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        candidate = value.strip().lower()
        if candidate in {"true", "1", "yes", "on"}:
            return True
        if candidate in {"false", "0", "no", "off"}:
            return False
    raise ValidationError(f"{field_name}必須是布林值。")


def _bounded_text(
    value: Any, field_name: str, max_length: int, *, required: bool
) -> str:
    """Validate one trimmed bounded string field.

    Args:
        value: Candidate text.
        field_name: Traditional Chinese field label for errors.
        max_length: Maximum character count.
        required: Whether blank text is rejected.

    Returns:
        Trimmed text.

    Raises:
        ValidationError: Required text is blank or too long.
    """
    text = str(value or "").strip()
    if required and not text:
        raise ValidationError(f"{field_name}不可空白。")
    if len(text) > max_length:
        raise ValidationError(f"{field_name}不可超過 {max_length} 个字元。")
    return text


def _value(obj: Any, *names: str, default: Any = None) -> Any:
    """Read the first available name from a mapping, dataclass, or object.

    Args:
        obj: Source mapping or object.
        *names: Candidate field names in priority order.
        default: Value returned when no field exists.

    Returns:
        First matching field value or ``default``.
    """
    if is_dataclass(obj) and not isinstance(obj, type):
        obj = asdict(obj)
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _event_category(event: Any) -> str:
    """Read an event category with a safe ``other`` fallback.

    Args:
        event: Alert event mapping or object.

    Returns:
        Canonical internal alert category.
    """
    value = str(
        _value(event, "category", "alert_type", "type", default="other") or "other"
    )
    return _CATEGORY_ALIASES.get(value, _CATEGORY_ALIASES.get(value.lower(), "other"))


def _event_areas(event: Any) -> list[str]:
    """Extract non-empty affected-area strings from an event.

    Args:
        event: Alert event mapping or object.

    Returns:
        Deduplicated area strings in provider order.
    """
    value = _value(
        event,
        "areas",
        "affected_areas",
        "locations",
        "area",
        default=[],
    )
    if isinstance(value, str):
        values: Sequence[Any] = [value]
    elif isinstance(value, Sequence):
        values = value
    else:
        values = []
    areas: list[str] = []
    for item in values:
        if isinstance(item, Mapping):
            item = item.get("name") or item.get("location_name") or item.get("area")
        text = str(item or "").strip()
        if text and text not in areas:
            areas.append(text)
    return areas


def _normalized_text(value: Any) -> str:
    """Normalize Unicode and whitespace for stable event identities.

    Args:
        value: Text-like value.

    Returns:
        NFKC-normalized single-line text.
    """
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).split())


def _canonical_fingerprint_text(value: Any) -> str:
    """Normalize semantically equivalent event text for stable identities.

    Whitespace and prose punctuation are ignored, while punctuation embedded
    between digits is retained so dates, times, ranges, and decimal values do
    not collapse into different numbers.

    Args:
        value: Provider text from an event title, body, or affected area.

    Returns:
        Case-folded canonical text suitable for event fingerprinting.
    """
    text = unicodedata.normalize("NFKC", str(value or ""))
    result: list[str] = []
    for index, character in enumerate(text):
        if character.isspace():
            continue
        if unicodedata.category(character).startswith("P"):
            previous = text[index - 1] if index else ""
            following = text[index + 1] if index + 1 < len(text) else ""
            if character in {".", ":", "/", "-"} and (
                previous.isdigit() and following.isdigit()
            ):
                result.append(character)
            elif (
                character in {"+", "-"}
                and following.isdigit()
                and (not previous or not previous.isalnum())
            ):
                result.append(character)
            continue
        result.append(character.casefold())
    return "".join(result)


def _normalize_bulletin(value: Any) -> str:
    """Normalize numeric warning issue labels across API and RSS sources.

    Args:
        value: Bulletin value such as ``3`` or ``第 3 报``.

    Returns:
        Numeric issue string when recognized, otherwise normalized text.
    """
    text = _normalized_text(value)
    match = re.fullmatch(r"(?:第\s*)?(\d+)(?:\s*报)?", text)
    return str(int(match.group(1))) if match else text


def _parse_datetime(value: Any) -> datetime | None:
    """Parse datetime, ISO-8601, or RFC-2822 values.

    Args:
        value: Candidate datetime value.

    Returns:
        Timezone-aware datetime when parseable, otherwise ``None``.
    """
    if isinstance(value, datetime):
        parsed = value
    else:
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
        parsed = parsed.replace(tzinfo=CHINA_TIMEZONE)
    return parsed


def _as_taipei(value: datetime) -> datetime:
    """Convert a datetime to the fixed Taiwan civil timezone.

    Args:
        value: Aware or naive datetime.

    Returns:
        Aware datetime with the Taipei UTC+8 timezone.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=CHINA_TIMEZONE)
    return value.astimezone(CHINA_TIMEZONE)


def _normalize_timestamp(value: Any) -> str:
    """Normalize a timestamp to an ISO-8601 string.

    Args:
        value: Datetime or parseable timestamp text.

    Returns:
        ISO-8601 timestamp with second precision.

    Raises:
        ValidationError: The timestamp cannot be parsed.
    """
    parsed = _parse_datetime(value)
    if parsed is None:
        raise ValidationError(f"无效的日期时间：{value}")
    return parsed.isoformat(timespec="seconds")


def _canonical_event_time(value: Any) -> str:
    """Normalize event time to a UTC second for cross-source matching.

    Args:
        value: Event timestamp.

    Returns:
        UTC second string, or normalized original text when unparseable.
    """
    parsed = _parse_datetime(value)
    if parsed is None:
        return _normalized_text(value)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _display_time(value: Any) -> str:
    """Format one timestamp for Traditional Chinese user messages.

    Args:
        value: Datetime or timestamp text.

    Returns:
        Taipei-local display time or the untouched source text.
    """
    parsed = _parse_datetime(value)
    if parsed is None:
        return str(value or "未提供").strip()
    return parsed.astimezone(CHINA_TIMEZONE).strftime("%Y/%m/%d %H:%M")


def _clean_url(value: str) -> str:
    """Remove tracking/cache query strings from an official display URL.

    Args:
        value: URL to display.

    Returns:
        URL without query string or fragment.
    """
    parts = urlsplit(value.strip())
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _split_long_segment(segment: str, limit: int) -> list[str]:
    """Split one oversized paragraph at natural punctuation where possible.

    Args:
        segment: Non-empty paragraph text.
        limit: Maximum output length.

    Returns:
        Non-empty pieces no longer than the limit.
    """
    pieces: list[str] = []
    remaining = segment.strip()
    while len(remaining) > limit:
        window = remaining[: limit + 1]
        split_at = -1
        include_boundary = False
        for boundary in ("\n", "。", "！", "？", "；", "，", " "):
            candidate = window.rfind(boundary, 0, limit + 1)
            if candidate > split_at:
                split_at = candidate
                include_boundary = boundary not in {"\n", " "}
        if split_at < max(1, limit // 3):
            split_at = limit
            include_boundary = False
        elif include_boundary:
            split_at += 1
        piece = remaining[:split_at].strip()
        if not piece:
            piece = remaining[:limit]
            split_at = limit
        pieces.append(piece)
        remaining = remaining[split_at:].strip()
    if remaining:
        pieces.append(remaining)
    return pieces


def _prune_records(
    records: Mapping[str, Any] | None,
    *,
    timestamp_fields: Sequence[str],
    now: datetime | None,
    retention_days: int,
    max_entries: int,
) -> dict[str, Any]:
    """Prune a timestamped state mapping by age and count.

    Args:
        records: Key-to-record mapping.
        timestamp_fields: Timestamp fields in priority order.
        now: Current time for age comparison.
        retention_days: Maximum age in days.
        max_entries: Maximum number of records.

    Returns:
        New mapping ordered from newest to oldest.

    Raises:
        ValueError: Retention or count values are invalid.
    """
    if retention_days < 0:
        raise ValueError("保留天数不可为負数。")
    if max_entries < 0:
        raise ValueError("纪录数量上限不可为負数。")
    current = _as_taipei(now or datetime.now(TAIPEI_TIMEZONE))
    cutoff = current - timedelta(days=retention_days)
    valid: list[tuple[datetime, str, dict[str, Any]]] = []
    for key, value in (records or {}).items():
        if not isinstance(value, Mapping):
            continue
        timestamp = None
        for field in timestamp_fields:
            timestamp = _parse_datetime(value.get(field))
            if timestamp is not None:
                break
        if timestamp is None or timestamp.astimezone(TAIPEI_TIMEZONE) < cutoff:
            continue
        valid.append((timestamp, str(key), dict(value)))
    valid.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return {key: value for _, key, value in valid[:max_entries]}


__all__ = [
    "ALERT_TYPES",
    "ALERT_TYPE_LABELS",
    "CITIES",
    "DEFAULT_FORECAST_TIMES",
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "DEFAULT_SETTINGS",
    "ForecastSlot",
    "MAX_MESSAGE_LENGTH",
    "NATIONAL_ALERT_TYPES",
    "OFFICIAL_CITIES",
    "PLUGIN_CONFIG_KEYS",
    "SOURCE_MODES",
    "SourceDecision",
    "TAIPEI_TIMEZONE",
    "ValidationError",
    "alert_matches_subscription",
    "default_settings",
    "default_source_state",
    "delivery_key",
    "delivery_succeeded",
    "due_forecast_slots",
    "effective_api_key",
    "event_fingerprint",
    "event_is_recent",
    "event_was_seen",
    "extract_plugin_config",
    "filter_subscriptions",
    "format_alert",
    "forecast_slot_key",
    "format_alert_event",
    "format_forecast",
    "format_weather_forecast",
    "mark_delivery_status",
    "mark_event_seen",
    "merge_plugin_config",
    "normalize_alert_type",
    "normalize_city",
    "normalize_group_registry",
    "normalize_group_target",
    "normalize_registry",
    "normalize_settings",
    "normalize_subscription",
    "prune_delivery_status",
    "prune_seen_events",
    "public_settings",
    "region_tree_payload",
    "resolve_settings",
    "select_data_source",
    "should_download_typhoon_bulletin",
    "split_message",
    "subscription_accepts_event",
    "event_region_match",
    "target_allowed",
    "weather_city_allowed",
    "alert_target_allowed",
    "weather_target_allowed",
    "update_plugin_config",
    "update_source_state",
]
