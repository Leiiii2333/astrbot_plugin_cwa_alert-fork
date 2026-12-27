"""Mainland-China weather alert and forecast client.

The client deliberately uses only mainland-accessible, public endpoints:

* ``www.nmc.cn/rest/findAlarm`` for the National Meteorological Center's
  active-warning JSON feed.
* ``product.weather.com.cn`` as a fallback warning feed.
* ``www.weather.com.cn/weather/<area-id>.shtml`` for city forecasts.

No authorization code is required for any of these sources.  The module keeps
the same small public surface as the original CWA client so the rest of the
plugin can use it without caring which source is active.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import ssl
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import aiohttp

try:  # Pillow is only needed for the legacy image-download API.
    from PIL import Image, UnidentifiedImageError
except Exception:  # pragma: no cover - Pillow is an optional import here.
    Image = None  # type: ignore[assignment]
    UnidentifiedImageError = Exception  # type: ignore[assignment,misc]

from .china_locations import (
    CITY_IDS,
    PROVINCE_DISPLAY,
)
from .china_regions import (
    RegionError,
    normalize_region,
    parse_region_chain,
    parse_region_chain_detailed,
    region_area_id,
)

CHINA_TIMEZONE = timezone(timedelta(hours=8), name="Asia/Shanghai")
TAIPEI_TIMEZONE = CHINA_TIMEZONE  # Backward-compatible name used by the old UI.

NMC_ALARM_URL = "https://www.nmc.cn/rest/findAlarm"
CEIC_EARTHQUAKE_URL = "https://www.ceic.ac.cn/data/data.json"
NMEFC_ALERT_URL = "https://www.nmefc.cn/api/data/warning"
CHINA_WEATHER_ALARM_LIST_URL = (
    "https://product.weather.com.cn/alarm/grepalarm_cn.php"
)
CHINA_WEATHER_ALARM_DETAIL_URL = (
    "https://product.weather.com.cn/alarm/webdata/{filename}"
)
CHINA_WEATHER_FORECAST_URL = "https://www.weather.com.cn/weather/{area_id}.shtml"
CHINA_WEATHER_FORECAST_LINK = "https://www.weather.com.cn/weather/{area_id}.shtml"
NMC_ALARM_LINK = "https://www.nmc.cn{path}"

MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_HTML_BYTES = 4 * 1024 * 1024
MAX_PNG_BYTES = 8 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# The NMC alarm feed is paged; page 1 alone caps out at 500 warnings and
# silently drops the rest of the country during active weather.
NMC_ALARM_PAGE_SIZE = 500
NMC_ALARM_MAX_PAGES = 20
NMC_ALARM_MAX_RECORDS = NMC_ALARM_PAGE_SIZE * NMC_ALARM_MAX_PAGES

_LOGGER = logging.getLogger(__name__)

CATEGORY_EARTHQUAKE = "earthquake"
CATEGORY_TSUNAMI = "tsunami"
CATEGORY_TYPHOON = "typhoon"
CATEGORY_RAINSTORM = "rainstorm"
CATEGORY_SNOWSTORM = "snowstorm"
CATEGORY_COLD = "cold"
CATEGORY_WIND = "wind"
CATEGORY_DUST = "dust"
CATEGORY_HEAT = "heat"
CATEGORY_DROUGHT = "drought"
CATEGORY_THUNDER = "thunder"
CATEGORY_HAIL = "hail"
CATEGORY_FROST = "frost"
CATEGORY_FOG = "fog"
CATEGORY_ROAD_ICE = "road_ice"
CATEGORY_OTHER = "other"

CATEGORY_LABELS = {
    CATEGORY_EARTHQUAKE: "地震",
    CATEGORY_TSUNAMI: "海啸",
    CATEGORY_TYPHOON: "台风",
    CATEGORY_RAINSTORM: "暴雨",
    CATEGORY_SNOWSTORM: "暴雪",
    CATEGORY_COLD: "寒潮／低温",
    CATEGORY_WIND: "大风",
    CATEGORY_DUST: "沙尘暴",
    CATEGORY_HEAT: "高温",
    CATEGORY_DROUGHT: "干旱",
    CATEGORY_THUNDER: "雷电",
    CATEGORY_HAIL: "冰雹",
    CATEGORY_FROST: "霜冻",
    CATEGORY_FOG: "大雾",
    CATEGORY_ROAD_ICE: "道路结冰",
    CATEGORY_OTHER: "其他气象灾害",
}

ALERT_DATASET_IDS = tuple(CATEGORY_LABELS)
ALERT_DATASET_LABELS = dict(CATEGORY_LABELS)

_CANCELLATION_PATTERN = re.compile(
    r"(?:解除|取消|撤销|终止|结束).{0,8}(?:预警|警报|信号)|(?:预警|警报|信号).{0,8}(?:解除|取消|结束)"
)
_CANCELLATION_LEAD_PATTERN = re.compile(
    r"^(?:解除|取消|撤销|终止|结束)\s*(?P<rest>.*)$"
)
_CANCELLATION_VERBS = ("解除", "取消", "撤销", "终止", "结束")
_ISSUER_SUFFIX_PATTERN = re.compile(
    r"(?:应急预警中心|预警中心|气象台|气象局|气象站)$"
)
_ALERT_TYPE_ANCHORS = (
    "雷暴大风",
    "雷雨大风",
    "道路结冰",
    "强降雨",
    "强对流",
    "暴雨",
    "暴雪",
    "大雪",
    "寒潮",
    "低温",
    "霜冻",
    "大风",
    "强风",
    "沙尘暴",
    "沙尘",
    "高温",
    "酷热",
    "干旱",
    "雷电",
    "雷暴",
    "冰雹",
    "大雾",
    "浓雾",
    "台风",
    "海啸",
    "地震",
    "红色",
    "橙色",
    "黄色",
    "蓝色",
    "白色",
    "预警信号",
    "预警",
    "警报",
    "信号",
)
_NMC_TITLE_AREA_PATTERN = re.compile(
    r"^\s*(?P<area>.+?)(?:气象台|气象局|预警中心|应急预警中心)发布"
)
_ALARM_JS_PATTERN = re.compile(
    r"var\s+alarminfo\s*=\s*(\{.*?\})\s*;?\s*$", re.S | re.I
)
_HTML_TAG_PATTERN = re.compile(r"<[^>]+>")
_SPACE_PATTERN = re.compile(r"\s+")


class CWAClientError(RuntimeError):
    """Base exception with a safe Simplified Chinese public message."""


class CWAAlertBatchError(CWAClientError):
    """Report partial alert results from a batch request."""

    def __init__(
        self,
        partial_events: Iterable["AlertEvent"],
        dataset_errors: Sequence[tuple[str, BaseException]],
        *,
        secrets: Iterable[str] = (),
    ) -> None:
        self.partial_events = tuple(partial_events)
        ordered_errors = tuple(dataset_errors)
        self.failed_dataset_ids = tuple(dataset_id for dataset_id, _ in ordered_errors)
        self.dataset_errors = dict(ordered_errors)
        self.failure_summaries = {
            key: (str(error).strip() or error.__class__.__name__)[:300]
            for key, error in ordered_errors
        }
        details = "；".join(
            f"{key}：{self.failure_summaries[key]}" for key in self.failed_dataset_ids
        )
        super().__init__(f"气象预警数据源部分失败：{details}")


class CWAHTTPError(CWAClientError):
    """Raised when an upstream endpoint returns an unexpected status."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class CWAAuthenticationError(CWAHTTPError):
    """Kept for API compatibility; mainland sources need no authorization."""


class CWARateLimitError(CWAHTTPError):
    """Raised when an upstream source rate-limits the client."""


class CWAResponseTooLargeError(CWAClientError):
    """Raised before parsing a response that exceeds its byte limit."""


class CWAParseError(CWAClientError):
    """Raised for malformed or unsupported responses."""


class CWASecurityError(CWAClientError):
    """Raised when a response or redirect violates a security policy."""


@dataclass(frozen=True, slots=True)
class ForecastPeriod:
    """One normalized forecast period."""

    start_time: str
    end_time: str
    weather: str
    rain_probability: str
    min_temperature: str
    max_temperature: str
    comfort: str


@dataclass(frozen=True, slots=True)
class WeatherForecast:
    """A normalized city forecast."""

    source: str
    city: str
    published_at: str
    periods: tuple[ForecastPeriod, ...]
    link: str = ""
    official_id: str = ""


@dataclass(frozen=True, slots=True)
class AlertEvent:
    """A normalized weather warning."""

    source: str
    category: str
    title: str
    description: str
    published_at: str
    effective_at: str
    expires_at: str
    areas: tuple[str, ...]
    link: str
    official_id: str
    bulletin_no: str
    is_cancellation: bool
    province: str = ""
    city: str = ""
    district: str = ""
    # Deepest administrative level actually resolved for the area, and
    # whether an unmodelled lower level was dropped (see
    # ``china_regions.parse_region_chain_detailed``).
    region_level: str = ""
    region_degraded: bool = False


@dataclass(frozen=True, slots=True)
class RSSItem:
    """Kept for backward compatibility with the old generic RSS helpers."""

    title: str
    description: str
    link: str
    guid: str
    published_at: str


@dataclass(frozen=True, slots=True)
class DownloadedImage:
    """Metadata for a downloaded image."""

    path: Path
    sha256: str
    size: int
    content_type: str
    final_url: str


def _normalize_spaces(value: Any) -> str:
    return _SPACE_PATTERN.sub(" ", str(value or "")).strip()


def _strip_tags(value: Any) -> str:
    return _normalize_spaces(html.unescape(_HTML_TAG_PATTERN.sub(" ", str(value or ""))))


def _parse_china_datetime(value: Any) -> datetime | None:
    """Parse common China Weather/NMC timestamp formats."""

    if isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    replacements = {
        "年": "-",
        "月": "-",
        "日": " ",
        "时": ":",
        "分": "",
        "秒": "",
    }
    normalized = text
    for source, target in replacements.items():
        normalized = normalized.replace(source, target)
    normalized = _SPACE_PATTERN.sub(" ", normalized).strip()
    formats = (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y%m%d%H%M%S",
        "%Y%m%d%H%M",
        "%Y%m%d%H",
        "%Y-%m-%d",
        "%Y/%m/%d",
    )
    for fmt in formats:
        try:
            parsed = datetime.strptime(normalized, fmt)
        except ValueError:
            continue
        return parsed.replace(tzinfo=CHINA_TIMEZONE)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=CHINA_TIMEZONE)
    return parsed


def _display_time(value: Any) -> str:
    parsed = _parse_china_datetime(value)
    if parsed is None:
        return str(value or "未提供").strip()
    return parsed.astimezone(CHINA_TIMEZONE).strftime("%Y/%m/%d %H:%M")


def _now_iso() -> str:
    return datetime.now(CHINA_TIMEZONE).isoformat(timespec="seconds")


def normalize_city(value: Any) -> str:
    """Return a canonical province, city or district key.

    Users may type short names (``普洱``), common suffixes (``普洱市``),
    province names (``云南省``) or county-level names (``海淀`` /
    ``广东省深圳市南山区``).  Every accepted value is resolved by
    :func:`china_regions.normalize_region`, which keeps districts distinct
    from their parent city instead of folding them together.
    """

    try:
        return normalize_region(value)
    except RegionError as exc:
        raise ValueError(str(exc)) from exc


def extract_cities(text: str) -> tuple[str, ...]:
    """Return canonical cities/provinces mentioned in provider text."""

    source = str(text or "")
    found: list[str] = []
    for city in CITY_IDS:
        if city and city in source and city not in found:
            found.append(city)
    for province in PROVINCE_DISPLAY:
        if province in source and province not in found:
            found.append(province)
    return tuple(found)


def classify_alert(title: str, description: str = "") -> str:
    """Classify a mainland warning from its official title."""

    text = f"{title or ''}\n{description or ''}"
    if "海啸" in text:
        return CATEGORY_TSUNAMI
    if "地震" in text:
        return CATEGORY_EARTHQUAKE
    if "台风" in text or "热带气旋" in text:
        return CATEGORY_TYPHOON
    if "暴雨" in text or "强降雨" in text:
        return CATEGORY_RAINSTORM
    if "暴雪" in text or "大雪" in text:
        return CATEGORY_SNOWSTORM
    # Ice warnings must win over the temperature branches below: a title such
    # as 「寒潮道路结冰预警」 is an ice warning, not a cold-wave warning.
    if "道路结冰" in text or "结冰" in text:
        return CATEGORY_ROAD_ICE
    if "霜冻" in text:
        return CATEGORY_FROST
    if "寒潮" in text or "低温" in text:
        return CATEGORY_COLD
    # 「雷暴大风」 and 「雷雨大风」 are convective gale warnings; the wind
    # category is the closest existing label, so they are matched before the
    # generic thunder branch.
    if (
        "雷暴大风" in text
        or "雷雨大风" in text
        or "大风" in text
        or "强风" in text
    ):
        return CATEGORY_WIND
    if "沙尘暴" in text or "沙尘" in text:
        return CATEGORY_DUST
    if "高温" in text or "酷热" in text:
        return CATEGORY_HEAT
    if "干旱" in text:
        return CATEGORY_DROUGHT
    if "雷电" in text or "雷暴" in text:
        return CATEGORY_THUNDER
    if "冰雹" in text:
        return CATEGORY_HAIL
    if "大雾" in text or "浓雾" in text or "雾" in text or "能见度" in text:
        return CATEGORY_FOG
    return CATEGORY_OTHER


def _trim_alert_type_tail(text: str) -> str:
    """Return the region prefix before the warning type/level keywords."""

    best: int | None = None
    for anchor in _ALERT_TYPE_ANCHORS:
        index = text.find(anchor)
        if index < 0:
            continue
        if best is None or index < best:
            best = index
    if best is None:
        return text.strip()
    return text[:best].strip()


def _area_from_cancellation_title(title: str) -> str:
    """Extract the region from a cancellation-style warning title.

    Handles both official shapes: ``XX市气象台解除YY预警`` (region before the
    issuing office) and ``解除XX预警信号`` (region after the cancellation
    verb).  The warning type, colour level and signal wording are treated as
    anchors only, never as part of the region.
    """

    text = str(title or "").strip()
    lead = _CANCELLATION_LEAD_PATTERN.match(text)
    if lead:
        return _trim_alert_type_tail(lead.group("rest"))
    positions = [text.find(verb) for verb in _CANCELLATION_VERBS]
    positions = [position for position in positions if position > 0]
    if not positions:
        return ""
    verb_at = min(positions)
    prefix = _ISSUER_SUFFIX_PATTERN.sub("", text[:verb_at]).strip()
    if prefix:
        return prefix
    for verb in _CANCELLATION_VERBS:
        if text.startswith(verb, verb_at):
            return _trim_alert_type_tail(text[verb_at + len(verb) :])
    return ""


def _area_from_title(title: str) -> str:
    text = str(title or "").strip()
    if not text:
        return ""
    match = _NMC_TITLE_AREA_PATTERN.search(text)
    if match:
        return match.group("area").strip()
    if any(verb in text for verb in _CANCELLATION_VERBS) and (
        text.startswith(_CANCELLATION_VERBS)
        or any(word in text for word in ("预警", "警报", "信号"))
    ):
        return _area_from_cancellation_title(text)
    for marker in ("发布", "气象台", "预警信号"):
        if marker in text:
            return text.split(marker, 1)[0].strip()
    return text


def region_fields_from_area(area: str) -> dict[str, str]:
    """Split an official area string into province/city/district fields.

    District level warnings are matched against the level they were issued
    for, so the fields are kept empty when the area cannot be parsed; callers
    then fall back to plain name matching.
    """

    chain = parse_region_chain(area)
    if not chain:
        return {}
    province, city, district = chain
    return {
        "province": province or "",
        "city": city or "",
        "district": district or "",
    }


def _region_metadata_from_area(area: str) -> dict[str, Any]:
    """Return region fields plus the matched level and degradation flag."""

    match = parse_region_chain_detailed(area)
    if match is None:
        return {}
    return {
        "province": match.province or "",
        "city": match.city or "",
        "district": match.district or "",
        "region_level": match.level,
        "region_degraded": match.degraded,
    }


def _parse_nmc_alert(raw: Mapping[str, Any]) -> AlertEvent | None:
    title = _normalize_spaces(raw.get("title"))
    if not title:
        return None
    area = _area_from_title(title)
    published = _parse_china_datetime(raw.get("issuetime"))
    alert_id = _normalize_spaces(raw.get("alertid"))
    path = _normalize_spaces(raw.get("url"))
    link = NMC_ALARM_LINK.format(path=path) if path else "https://www.nmc.cn/publish/alarm.html"
    category = classify_alert(title)
    return AlertEvent(
        source="api",
        category=category,
        title=title,
        description="",
        published_at=published.isoformat(timespec="seconds") if published else "",
        effective_at=published.isoformat(timespec="seconds") if published else "",
        expires_at="",
        areas=(area,) if area else (),
        link=link,
        official_id=alert_id or link,
        bulletin_no="",
        is_cancellation=bool(_CANCELLATION_PATTERN.search(title)),
        **_region_metadata_from_area(area),
    )


def _parse_fallback_alert(raw: Sequence[Any]) -> AlertEvent | None:
    if not isinstance(raw, Sequence) or len(raw) < 7:
        return None
    area = _normalize_spaces(raw[0])
    filename = _normalize_spaces(raw[1])
    alert_id = _normalize_spaces(raw[4]) or filename
    title = _normalize_spaces(raw[6])
    if not title:
        return None
    published = _parse_china_datetime(
        filename.split("-", 1)[1].split("-", 1)[0] if "-" in filename else ""
    )
    link = f"https://www.weather.com.cn/alarm/newalarmcontent.shtml?file={filename}"
    category = classify_alert(title)
    return AlertEvent(
        source="rss",
        category=category,
        title=title,
        description="",
        published_at=published.isoformat(timespec="seconds") if published else "",
        effective_at=published.isoformat(timespec="seconds") if published else "",
        expires_at="",
        areas=(area,) if area else (),
        link=link,
        official_id=alert_id,
        bulletin_no="",
        is_cancellation=bool(_CANCELLATION_PATTERN.search(title)),
        **_region_metadata_from_area(area),
    )


def _parse_nmc_alarm_page(data: bytes) -> tuple[tuple[AlertEvent, ...], int]:
    """Parse one NMC alarm page and return its events and reported total.

    The returned total is the ``data.page.count`` value when the feed reports
    one; paging itself never depends on it, because some deployments use the
    field for the current page length instead of the dataset size.
    """

    if len(data) > MAX_JSON_BYTES:
        raise CWAResponseTooLargeError("中央气象台预警响应超过 4 MiB 安全上限。")
    try:
        payload = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CWAParseError("中央气象台预警 JSON 无法解析。") from exc
    if not isinstance(payload, Mapping) or int(payload.get("code", -1)) != 0:
        raise CWAParseError("中央气象台预警接口返回失败。")
    page = payload.get("data")
    if isinstance(page, Mapping):
        page = page.get("page")
    records = page.get("list") if isinstance(page, Mapping) else []
    total = 0
    if isinstance(page, Mapping):
        try:
            total = max(int(page.get("count") or 0), 0)
        except (TypeError, ValueError):
            total = 0
    if not isinstance(records, Sequence):
        records = []
    events = tuple(
        event
        for raw in records
        if isinstance(raw, Mapping)
        and (event := _parse_nmc_alert(raw)) is not None
    )
    return events, total


def parse_nmc_alarm_payload(data: bytes) -> tuple[AlertEvent, ...]:
    events, _ = _parse_nmc_alarm_page(data)
    return events


def parse_weather_fallback_payload(data: bytes) -> tuple[AlertEvent, ...]:
    if len(data) > MAX_HTML_BYTES:
        raise CWAResponseTooLargeError("中国天气网预警响应超过 4 MiB 安全上限。")
    text = data.decode("utf-8", errors="ignore")
    match = _ALARM_JS_PATTERN.search(text)
    if not match:
        raise CWAParseError("中国天气网预警 JS 数据无法解析。")
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise CWAParseError("中国天气网预警 JS 数据无法解析。") from exc
    records = payload.get("data")
    if not isinstance(records, Sequence):
        records = []
    events = tuple(
        event
        for raw in records
        if isinstance(raw, Sequence)
        and (event := _parse_fallback_alert(raw)) is not None
    )
    return events


def _parse_ceic_earthquake(raw: Mapping[str, Any]) -> AlertEvent | None:
    """Normalize one CEIC rapid earthquake report."""

    location = _normalize_spaces(raw.get("location"))
    magnitude = _normalize_spaces(raw.get("magnitude"))
    if not location:
        return None
    published = _parse_china_datetime(raw.get("time"))
    title = f"{location}发生{magnitude}级地震" if magnitude else f"{location}发生地震"
    description_parts = []
    if raw.get("time"):
        description_parts.append(f"发震时间：{_normalize_spaces(raw.get('time'))}")
    if magnitude:
        description_parts.append(f"震级：{magnitude}")
    if raw.get("depth") not in (None, ""):
        description_parts.append(f"震源深度：{_normalize_spaces(raw.get('depth'))} 千米")
    latitude = _normalize_spaces(raw.get("latitude"))
    longitude = _normalize_spaces(raw.get("longitude"))
    if latitude and longitude:
        description_parts.append(f"震中坐标：{latitude}, {longitude}")
    return AlertEvent(
        source="api",
        category=CATEGORY_EARTHQUAKE,
        title=title,
        description="；".join(description_parts),
        published_at=published.isoformat(timespec="seconds") if published else "",
        effective_at=published.isoformat(timespec="seconds") if published else "",
        expires_at="",
        areas=(location,),
        link="https://www.ceic.ac.cn/",
        official_id=_normalize_spaces(raw.get("id")) or title,
        bulletin_no="",
        is_cancellation=False,
    )


def parse_earthquake_payload(data: bytes) -> tuple[AlertEvent, ...]:
    """Parse the CEIC earthquake list JSON."""

    if len(data) > MAX_JSON_BYTES:
        raise CWAResponseTooLargeError("地震目录响应超过安全大小上限。")
    try:
        payload = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CWAParseError("地震目录 JSON 无法解析。") from exc
    records = payload if isinstance(payload, Sequence) else payload.get("data", [])
    if not isinstance(records, Sequence):
        raise CWAParseError("地震目录响应格式无法识别。")
    events = tuple(
        event
        for raw in records
        if isinstance(raw, Mapping)
        and (event := _parse_ceic_earthquake(raw)) is not None
    )
    return events


def _parse_tsunami_alert(raw: Mapping[str, Any]) -> AlertEvent | None:
    """Normalize one NMEFC tsunami/marine warning."""

    title = _normalize_spaces(raw.get("title")) or "海啸警报"
    subtitle = _normalize_spaces(raw.get("subtitle"))
    level = _normalize_spaces(raw.get("level"))
    org = _normalize_spaces(raw.get("orgUnit") or raw.get("org_unit"))
    if subtitle:
        title = f"{title}（{subtitle}）"
    if level and level not in title:
        title = f"{title} {level}"
    published = _parse_china_datetime(
        raw.get("release_time") or raw.get("releaseTime") or raw.get("time")
    )
    description = "；".join(
        item
        for item in (
            f"发布单位：{org}" if org else "",
            f"警报级别：{level}" if level else "",
            _normalize_spaces(raw.get("content") or raw.get("description")),
        )
        if item
    )
    official_id = _normalize_spaces(
        raw.get("id") or raw.get("warningId") or raw.get("identifier")
    )
    return AlertEvent(
        source="api",
        category=CATEGORY_TSUNAMI,
        title=title,
        description=description,
        published_at=published.isoformat(timespec="seconds") if published else "",
        effective_at=published.isoformat(timespec="seconds") if published else "",
        expires_at="",
        areas=(subtitle or title,),
        link="https://www.nmefc.cn/TsunamiWarning",
        official_id=official_id or title,
        bulletin_no="",
        is_cancellation=bool(_CANCELLATION_PATTERN.search(title)),
    )


def parse_tsunami_payload(data: bytes) -> tuple[AlertEvent, ...]:
    """Parse NMEFC warning JSON, keeping only tsunami entries."""

    if len(data) > MAX_JSON_BYTES:
        raise CWAResponseTooLargeError("海洋预警响应超过安全大小上限。")
    try:
        payload = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CWAParseError("海洋预警 JSON 无法解析。") from exc
    if not isinstance(payload, Mapping):
        raise CWAParseError("海洋预警响应不是 JSON 对象。")
    records = payload.get("obj") or payload.get("data") or []
    if not isinstance(records, Sequence):
        records = []
    events: list[AlertEvent] = []
    for raw in records:
        if not isinstance(raw, Mapping):
            continue
        text = " ".join(
            str(raw.get(key) or "")
            for key in ("type", "title", "subtitle", "description", "warnType")
        )
        if "海啸" not in text and str(raw.get("type") or "") != "bore":
            continue
        event = _parse_tsunami_alert(raw)
        if event is not None:
            events.append(event)
    return tuple(events)


class _Weather7dParser(HTMLParser):
    """Extract the ``#7d`` list from a China Weather forecast page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_7d = False
        self._div_depth = 0
        self._in_li = False
        self._in_h1 = False
        self._in_wea = False
        self._in_tem = False
        self._in_win = False
        self._current: dict[str, list[str]] | None = None
        self.periods: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr = {key.lower(): value for key, value in attrs}
        if tag == "div" and attr.get("id") == "7d":
            self._in_7d = True
            self._div_depth = 1
            return
        if self._in_7d and tag == "div":
            self._div_depth += 1
            return
        if not self._in_7d:
            return
        if tag == "li":
            self._in_li = True
            self._current = {"h1": [], "wea": [], "tem": [], "win": []}
            return
        if not self._in_li or self._current is None:
            return
        if tag == "h1":
            self._in_h1 = True
        elif tag == "p":
            classes = str(attr.get("class") or "").split()
            if "wea" in classes or "tem" in classes or "win" in classes:
                if "wea" in classes:
                    self._in_wea = True
                if "tem" in classes:
                    self._in_tem = True
                if "win" in classes:
                    self._in_win = True
                title = attr.get("title")
                if title and "win" in classes:
                    self._current["win"].append(str(title))

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "div" and self._in_7d:
            self._div_depth -= 1
            if self._div_depth <= 0:
                self._in_7d = False
            return
        if not self._in_7d:
            return
        if tag == "li" and self._in_li:
            if self._current is not None:
                self.periods.append(
                    {key: " ".join(values) for key, values in self._current.items()}
                )
            self._current = None
            self._in_li = False
        elif tag == "h1":
            self._in_h1 = False
        elif tag == "p":
            self._in_wea = False
            self._in_tem = False
            self._in_win = False

    def handle_data(self, data: str) -> None:
        if not self._in_7d or not self._in_li or self._current is None:
            return
        text = _normalize_spaces(data)
        if not text:
            return
        if self._in_h1:
            self._current["h1"].append(text)
        elif self._in_wea:
            self._current["wea"].append(text)
        elif self._in_tem:
            self._current["tem"].append(text)
        elif self._in_win:
            self._current["win"].append(text)


def _extract_hidden_value(text: str, element_id: str) -> str:
    match = re.search(
        rf'<input[^>]+id=["\']{re.escape(element_id)}["\'][^>]*value=["\']([^"\']*)["\']',
        text,
        re.I,
    )
    return html.unescape(match.group(1)).strip() if match else ""


def parse_weather_html(
    data: bytes,
    *,
    city: str,
    area_id: str,
    source: str,
) -> WeatherForecast:
    if len(data) > MAX_HTML_BYTES:
        raise CWAResponseTooLargeError("中国天气网预报响应超过 4 MiB 安全上限。")
    text = data.decode("utf-8", errors="ignore")
    parser = _Weather7dParser()
    parser.feed(text)
    parser.close()
    periods: list[ForecastPeriod] = []
    for raw in parser.periods:
        weather = _normalize_spaces(raw.get("wea"))
        if not weather:
            continue
        temperature_match = re.search(r"(-?\d+)\s*/\s*(-?\d+)", raw.get("tem", ""))
        minimum = temperature_match.group(2) if temperature_match else ""
        maximum = temperature_match.group(1) if temperature_match else ""
        comfort = _normalize_spaces(raw.get("win"))
        wind_parts = comfort.split()
        if len(wind_parts) >= 2 and wind_parts[0] == wind_parts[1]:
            comfort = " ".join([wind_parts[0], *wind_parts[2:]]).strip()
        periods.append(
            ForecastPeriod(
                start_time=_normalize_spaces(raw.get("h1")),
                end_time="",
                weather=weather,
                rain_probability="",
                min_temperature=minimum,
                max_temperature=maximum,
                comfort=comfort,
            )
        )
    if not periods:
        raise CWAParseError(f"{city} 的天气预报页面没有可解析的 7 日预报。")
    update_raw = _extract_hidden_value(text, "fc_24h_internal_update_time")
    if not update_raw:
        update_raw = _extract_hidden_value(text, "hidden_title")
    published = _parse_china_datetime(update_raw)
    return WeatherForecast(
        source=source,
        city=city,
        published_at=published.isoformat(timespec="seconds") if published else _now_iso(),
        periods=tuple(periods),
        link=CHINA_WEATHER_FORECAST_LINK.format(area_id=area_id),
        official_id=area_id,
    )


def build_cwa_ssl_context() -> ssl.SSLContext:
    """Return a normal verified TLS context for mainland public endpoints."""

    return ssl.create_default_context()


def _validate_source_url(url: str, source_kind: str) -> str:
    """Validate one NMC/China Weather URL before every request/redirect."""

    try:
        parsed = urlsplit(str(url))
        port = parsed.port
    except (TypeError, ValueError) as exc:
        raise CWASecurityError("数据源网址格式不正确。") from exc
    if parsed.scheme.lower() != "https" or parsed.username or parsed.password:
        raise CWASecurityError("数据源只允许使用 HTTPS 网址。")
    if port not in (None, 443):
        raise CWASecurityError("数据源使用了未允许的端口。")
    hostname = (parsed.hostname or "").lower()
    path = parsed.path
    if source_kind == "nmc":
        if hostname != "www.nmc.cn" or path != "/rest/findAlarm":
            raise CWASecurityError("中央气象台预警接口重新导向到未允许的地址。")
    elif source_kind == "ceic":
        if hostname != "www.ceic.ac.cn" or path != "/data/data.json":
            raise CWASecurityError("中国地震台网接口重新导向到未允许的地址。")
    elif source_kind == "nmefc":
        if hostname != "www.nmefc.cn" or path != "/api/data/warning":
            raise CWASecurityError("海洋预警接口重新导向到未允许的地址。")
    elif source_kind == "cwa":
        if hostname != "product.weather.com.cn" or not (
            path == "/alarm/grepalarm_cn.php"
            or path.startswith("/alarm/webdata/")
        ):
            raise CWASecurityError("中国天气网预警接口重新导向到未允许的地址。")
    elif source_kind == "weather":
        if hostname != "www.weather.com.cn" or not re.fullmatch(
            r"/weather/\d{6,12}\.shtml", path
        ):
            raise CWASecurityError("中国天气网城市预报重新导向到未允许的地址。")
    else:
        raise ValueError(f"不支持的数据源类型：{source_kind}")
    return urlunsplit(("https", hostname, path, parsed.query, ""))


class CWAClient:
    """Async client for mainland China public weather data sources."""

    def __init__(
        self,
        session: aiohttp.ClientSession | None = None,
        api_key: str | None = None,
        *,
        timeout_seconds: float = 15.0,
        request_attempts: int = 3,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("HTTP 超时秒数必须大于零。")
        if not 1 <= request_attempts <= 5:
            raise ValueError("HTTP 重试次数必须介于 1 至 5 次。")
        self._session = session
        self._owns_session = session is None
        self.api_key = str(api_key or "").strip()  # Kept for compatibility.
        self.timeout_seconds = float(timeout_seconds)
        self.request_attempts = request_attempts
        self._ssl_context = ssl_context or build_cwa_ssl_context()
        #: Per-city failures from the last :meth:`fetch_api_weather` batch.
        self.last_weather_city_errors: dict[str, str] = {}

    @property
    def session(self) -> aiohttp.ClientSession | None:
        return self._session

    async def __aenter__(self) -> "CWAClient":
        await self._ensure_session()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        del exc_type, exc, traceback
        await self.close()

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout_seconds),
                trust_env=True,
                headers={
                    "Accept": "text/html,application/json,application/javascript,*/*;q=0.8",
                    "Accept-Encoding": "gzip, deflate",
                    "Accept-Language": "zh-CN,zh;q=0.9",
                    "Referer": "https://www.weather.com.cn/",
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/124.0 Safari/537.36 "
                        "astrbot-plugin-cn-weather-alert/0.2.0"
                    ),
                },
            )
        if self._session.closed:
            raise CWAClientError("HTTP 工作阶段已关闭。")
        return self._session

    async def close(self) -> None:
        if (
            self._owns_session
            and self._session is not None
            and not self._session.closed
        ):
            await self._session.close()

    @staticmethod
    def _content_type(response: aiohttp.ClientResponse) -> str:
        return (
            str(response.headers.get("Content-Type", ""))
            .split(";", 1)[0]
            .strip()
            .lower()
        )

    async def _read_limited(
        self, response: aiohttp.ClientResponse, limit: int
    ) -> bytes:
        content_length = response.content_length
        if content_length is not None and content_length > limit:
            raise CWAResponseTooLargeError("数据源响应超过安全大小上限。")
        chunks: list[bytes] = []
        size = 0
        async for chunk in response.content.iter_chunked(64 * 1024):
            size += len(chunk)
            if size > limit:
                raise CWAResponseTooLargeError("数据源响应超过安全大小上限。")
            chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _raise_status(status: int, source_label: str) -> None:
        if status == 429:
            raise CWARateLimitError(status, f"{source_label}暂时限制请求频率，请稍后重试。")
        raise CWAHTTPError(status, f"{source_label}返回 HTTP {status}。")

    async def _request_bytes(
        self,
        url: str,
        *,
        source_kind: str,
        source_label: str,
        limit: int,
        accepted_types: tuple[str, ...],
        params: Mapping[str, Any] | None = None,
    ) -> bytes:
        session = await self._ensure_session()
        last_error: BaseException | None = None
        initial_url = _validate_source_url(url, source_kind)
        for attempt in range(self.request_attempts):
            try:
                current_url = initial_url
                should_retry = False
                loop = asyncio.get_running_loop()
                deadline = loop.time() + self.timeout_seconds
                for redirect_count in range(4):
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        raise asyncio.TimeoutError
                    async with session.get(
                        current_url,
                        params=params,
                        allow_redirects=False,
                        ssl=self._ssl_context,
                        timeout=aiohttp.ClientTimeout(total=remaining),
                    ) as response:
                        status = response.status
                        if status in (301, 302, 303, 307, 308):
                            if redirect_count >= 3:
                                raise CWASecurityError(
                                    f"{source_label}重新导向次数超过 3 次。"
                                )
                            location = str(response.headers.get("Location", "")).strip()
                            if not location:
                                raise CWASecurityError(
                                    f"{source_label}重新导向缺少目标网址。"
                                )
                            current_url = _validate_source_url(
                                urljoin(current_url, location), source_kind
                            )
                            continue
                        if status >= 400:
                            if (status == 429 or status >= 500) and (
                                attempt + 1 < self.request_attempts
                            ):
                                should_retry = True
                                break
                            self._raise_status(status, source_label)
                        content_type = self._content_type(response)
                        if accepted_types and content_type not in accepted_types:
                            # Some public endpoints omit or mislabel Content-Type;
                            # allow an empty type, but reject clearly wrong ones.
                            if content_type:
                                raise CWAParseError(
                                    f"{source_label}返回非预期的 Content-Type：{content_type}。"
                                )
                        return await self._read_limited(response, limit)
                if should_retry:
                    await asyncio.sleep(0.5 * (2**attempt))
                    continue
                raise CWASecurityError(f"{source_label}重新导向流程异常。")
            except (CWAClientError, asyncio.CancelledError):
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                last_error = exc
                if attempt + 1 < self.request_attempts:
                    await asyncio.sleep(0.5 * (2**attempt))
                    continue
        raise CWAClientError(f"{source_label}连接失败或超时。") from last_error

    async def fetch_earthquake_alerts(self) -> tuple[AlertEvent, ...]:
        """Fetch recent CEIC earthquake reports."""

        raw = await self._request_bytes(
            CEIC_EARTHQUAKE_URL,
            source_kind="ceic",
            source_label="中国地震台网地震目录",
            limit=MAX_JSON_BYTES,
            accepted_types=("application/json", "text/json", "text/plain"),
        )
        events = parse_earthquake_payload(raw)
        cutoff = datetime.now(CHINA_TIMEZONE) - timedelta(days=7)
        return tuple(
            event
            for event in events
            if (
                (parsed := _parse_china_datetime(event.published_at))
                and parsed >= cutoff
            )
        )

    async def fetch_tsunami_alerts(self) -> tuple[AlertEvent, ...]:
        """Fetch active NMEFC tsunami/marine warnings."""

        raw = await self._request_bytes(
            NMEFC_ALERT_URL,
            source_kind="nmefc",
            source_label="国家海洋环境预报中心预警接口",
            limit=MAX_JSON_BYTES,
            accepted_types=("application/json", "text/json", "text/plain"),
        )
        return parse_tsunami_payload(raw)

    async def _fetch_nmc_alerts(self) -> tuple[AlertEvent, ...]:
        """Fetch every NMC alarm page instead of only the first 500 warnings.

        Paging stops at ``NMC_ALARM_MAX_PAGES`` / ``NMC_ALARM_MAX_RECORDS`` as
        a safety cap.  Each page request keeps the existing per-request
        timeout from ``CWAClient.timeout_seconds`` (enforced inside
        :meth:`_request_bytes`).  A failure after the first page keeps the
        warnings already collected and only logs the problem, so a flaky
        later page cannot drop the whole feed.
        """

        events: list[AlertEvent] = []
        seen: set[str] = set()
        total_count = 0
        for page_no in range(1, NMC_ALARM_MAX_PAGES + 1):
            try:
                raw = await self._request_bytes(
                    NMC_ALARM_URL,
                    source_kind="nmc",
                    source_label="中央气象台预警接口",
                    limit=MAX_JSON_BYTES,
                    accepted_types=("application/json", "text/json", "text/plain"),
                    params={
                        "pageNo": page_no,
                        "pageSize": NMC_ALARM_PAGE_SIZE,
                    },
                )
            except (CWAClientError, asyncio.TimeoutError):
                if page_no == 1:
                    raise
                _LOGGER.warning(
                    "中央气象台预警接口第 %s 页请求失败，保留已获取的 %s 条预警。",
                    page_no,
                    len(events),
                )
                break
            try:
                page_events, page_total = _parse_nmc_alarm_page(raw)
            except CWAClientError:
                if page_no == 1:
                    raise
                _LOGGER.warning(
                    "中央气象台预警接口第 %s 页解析失败，保留已获取的 %s 条预警。",
                    page_no,
                    len(events),
                )
                break
            if page_total > len(page_events):
                total_count = page_total
            added = 0
            for event in page_events:
                key = event.official_id or f"{event.title}|{event.published_at}"
                if key in seen:
                    continue
                seen.add(key)
                events.append(event)
                added += 1
            if len(events) >= NMC_ALARM_MAX_RECORDS:
                break
            if not page_events:
                break
            if total_count and len(events) >= total_count:
                break
            if not total_count and len(page_events) < NMC_ALARM_PAGE_SIZE:
                break
            if added == 0:
                break
        return tuple(events)

    async def fetch_api_alerts(self) -> tuple[AlertEvent, ...]:
        """Fetch weather, earthquake, and tsunami alerts together."""

        named_tasks = (
            ("气象预警", self._fetch_nmc_alerts()),
            ("地震", self.fetch_earthquake_alerts()),
            ("海啸", self.fetch_tsunami_alerts()),
        )
        results = await asyncio.gather(
            *(task for _, task in named_tasks), return_exceptions=True
        )
        events: list[AlertEvent] = []
        failures: list[tuple[str, BaseException]] = []
        for (label, _), result in zip(named_tasks, results, strict=True):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, BaseException):
                if not isinstance(result, Exception):
                    raise result
                failures.append((label, result))
                continue
            events.extend(result)
        if failures:
            raise CWAAlertBatchError(events, failures)
        return tuple(events)

    async def fetch_rss_alerts(self) -> tuple[AlertEvent, ...]:
        """Fetch the fallback warning list plus disaster sources with bounded timeout."""

        overall_timeout = max(5.0, float(self.timeout_seconds) * 1.5)

        async def _fetch_all() -> tuple[AlertEvent, ...]:
            raw = await self._request_bytes(
                CHINA_WEATHER_ALARM_LIST_URL,
                source_kind="cwa",
                source_label="中国天气网预警备用接口",
                limit=MAX_HTML_BYTES,
                accepted_types=("text/html", "application/javascript", "text/javascript"),
            )
            events: list[AlertEvent] = list(parse_weather_fallback_payload(raw))
            extra_results = await asyncio.gather(
                self.fetch_earthquake_alerts(),
                self.fetch_tsunami_alerts(),
                return_exceptions=True,
            )
            for result in extra_results:
                if isinstance(result, asyncio.CancelledError):
                    raise result
                if isinstance(result, BaseException):
                    continue
                events.extend(result)
            return tuple(events)

        try:
            return await asyncio.wait_for(_fetch_all(), timeout=overall_timeout)
        except asyncio.TimeoutError as exc:
            raise CWAClientError("中国天气网预警备用接口连接超时。") from exc
        except (aiohttp.ClientError, OSError) as exc:
            raise CWAClientError(f"中国天气网预警备用接口连接失败：{exc}") from exc

    async def fetch_api_weather(
        self, cities: Iterable[str] | None = None
    ) -> tuple[WeatherForecast, ...]:
        """Fetch normalized city forecasts concurrently from China Weather.

        Every city is awaited on its own and bounded by ``timeout_seconds``, so
        one slow or unreachable region only fails its own request instead of
        stalling the whole batch.  Failures are collected in
        :attr:`last_weather_city_errors` and the forecasts that did arrive are
        still returned; callers decide whether a partial batch is usable.
        """

        if cities is None:
            selected = ["北京"]
        else:
            selected = list(dict.fromkeys(str(city) for city in cities))
        errors: dict[str, str] = {}
        forecasts: list[WeatherForecast] = []

        async def fetch_one(city_value: str) -> WeatherForecast:
            canonical = normalize_city(city_value)
            return await asyncio.wait_for(
                self._fetch_weather(canonical, source="api"),
                timeout=self.timeout_seconds,
            )

        responses = await asyncio.gather(
            *(fetch_one(city_value) for city_value in selected),
            return_exceptions=True,
        )
        for city_value, result in zip(selected, responses, strict=True):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, BaseException):
                errors[city_value] = str(result).strip() or result.__class__.__name__
                continue
            forecasts.append(result)
        self.last_weather_city_errors = errors
        return tuple(forecasts)

    async def fetch_rss_weather(self, city: str) -> WeatherForecast:
        """Fallback weather fetch with bounded timeout. The same public page is used, marked rss."""

        canonical = normalize_city(city)
        overall_timeout = max(5.0, float(self.timeout_seconds))
        try:
            return await asyncio.wait_for(
                self._fetch_weather(canonical, source="rss"),
                timeout=overall_timeout,
            )
        except asyncio.TimeoutError as exc:
            raise CWAClientError(f"备用天气接口超时（{canonical}）。") from exc
        except (aiohttp.ClientError, OSError) as exc:
            raise CWAClientError(f"备用天气接口连接失败（{canonical}）：{exc}") from exc

    async def _fetch_weather(self, city: str, *, source: str) -> WeatherForecast:
        area_id = region_area_id(city)
        url = CHINA_WEATHER_FORECAST_URL.format(area_id=area_id)
        raw = await self._request_bytes(
            url,
            source_kind="weather",
            source_label="中国天气网城市预报",
            limit=MAX_HTML_BYTES,
            accepted_types=("text/html",),
        )
        return parse_weather_html(
            raw, city=city, area_id=area_id, source=source
        )

    async def fetch_api_dataset(self, dataset_id: str) -> Mapping[str, Any]:
        """Compatibility shim.  Mainland sources are not dataset based."""

        if dataset_id not in ALERT_DATASET_IDS:
            raise ValueError(f"不支持的气象预警类型：{dataset_id}")
        payload = {
            "success": True,
            "records": {
                "location": [],
                "datasetDescription": ALERT_DATASET_LABELS[dataset_id],
            },
        }
        return payload

    async def fetch_api_alert_dataset(self, dataset_id: str) -> tuple[AlertEvent, ...]:
        if dataset_id not in ALERT_DATASET_IDS:
            raise ValueError(f"不支持的气象预警类型：{dataset_id}")
        events = await self.fetch_api_alerts()
        return tuple(event for event in events if event.category == dataset_id)

    async def test_api(self) -> Mapping[str, Any]:
        events = await self.fetch_api_alerts()
        return {
            "ok": True,
            "source": "api",
            "message": f"预警接口连接成功，当前生效预警/地震/海啸共 {len(events)} 条。",
            "count": len(events),
        }

    async def test_rss(self) -> Mapping[str, Any]:
        events = await self.fetch_rss_alerts()
        return {
            "ok": True,
            "source": "rss",
            "message": f"中国天气网备用接口连接成功，当前预警 {len(events)} 条。",
            "count": len(events),
        }

    async def download_typhoon_bulletin(
        self,
        destination: Path | str,
        *,
        cache_token: str | None = None,
    ) -> DownloadedImage:
        """Mainland data source does not provide the old CWA typhoon bulletin."""

        del destination, cache_token
        raise CWAClientError("当前中国大陆数据源不提供台风警报单图片。")


# ---------------------------------------------------------------------------
# Backward-compatible parser aliases used by older tests or integrations.
# ---------------------------------------------------------------------------

def html_to_text(value: str) -> str:
    return _strip_tags(value)


def parse_json_document(
    data: bytes, *, max_bytes: int = MAX_JSON_BYTES
) -> Mapping[str, Any]:
    if len(data) > max_bytes:
        raise CWAResponseTooLargeError("JSON 响应超过安全大小上限。")
    try:
        value = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CWAParseError("JSON 格式无法解析。") from exc
    if not isinstance(value, Mapping):
        raise CWAParseError("JSON 响应不是对象。")
    return value


def validate_typhoon_png(data: bytes) -> str:
    del data
    raise CWAClientError("当前数据源不支持台风警报单图片。")


def validate_typhoon_url(url: str) -> str:
    del url
    raise CWAClientError("当前数据源不支持台风警报单图片。")


__all__ = [
    "ALERT_DATASET_IDS",
    "ALERT_DATASET_LABELS",
    "CATEGORY_EARTHQUAKE",
    "CATEGORY_TSUNAMI",
    "CATEGORY_COLD",
    "CATEGORY_DROUGHT",
    "CATEGORY_DUST",
    "CATEGORY_FOG",
    "CATEGORY_FROST",
    "CATEGORY_HAIL",
    "CATEGORY_HEAT",
    "CATEGORY_LABELS",
    "CATEGORY_OTHER",
    "CATEGORY_RAINSTORM",
    "CATEGORY_ROAD_ICE",
    "CATEGORY_SNOWSTORM",
    "CATEGORY_THUNDER",
    "CATEGORY_TYPHOON",
    "CATEGORY_WIND",
    "CHINA_TIMEZONE",
    "CITY_IDS",
    "CWAAuthenticationError",
    "CWAAlertBatchError",
    "CWAClient",
    "CWAClientError",
    "CWAHTTPError",
    "CWAParseError",
    "CWARateLimitError",
    "CWAResponseTooLargeError",
    "CWASecurityError",
    "DownloadedImage",
    "ForecastPeriod",
    "MAX_HTML_BYTES",
    "MAX_JSON_BYTES",
    "MAX_PNG_BYTES",
    "NMC_ALARM_MAX_PAGES",
    "NMC_ALARM_MAX_RECORDS",
    "NMC_ALARM_PAGE_SIZE",
    "NMC_ALARM_URL",
    "RSSItem",
    "WeatherForecast",
    "AlertEvent",
    "build_cwa_ssl_context",
    "classify_alert",
    "extract_cities",
    "html_to_text",
    "normalize_city",
    "parse_json_document",
    "parse_earthquake_payload",
    "parse_tsunami_payload",
    "parse_nmc_alarm_payload",
    "parse_weather_fallback_payload",
    "parse_weather_html",
    "validate_typhoon_png",
    "validate_typhoon_url",
]
