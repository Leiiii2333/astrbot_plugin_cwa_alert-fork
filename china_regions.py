"""Unified province / city / district region model for mainland China.

The plugin historically treated every location as a prefecture-level city and
silently folded district names (``海淀``, ``南山``) into their parent city.
This module makes county-level areas (区/县) first-class selections:

* ``normalize_region`` accepts a canonical region key, a fully qualified name
  (``广东省深圳市南山区``), a display form (``深圳·南山``) or a bare district
  name when it is unique nationwide.
* ``region_area_id`` resolves the China Weather area id used for forecasts,
  including district level pages such as ``101280604`` (深圳南山).
* ``parse_region_chain`` splits an official alert title prefix such as
  ``安徽省安庆市怀宁县`` into ``(安徽, 安庆, 怀宁)`` so warnings can be matched
  at the level they were issued for.

Canonical keys
--------------
* province: ``广东``
* city: the short city name, or a disambiguated key when the city name equals
  a province name (``吉林市`` for 吉林吉林市, ``海南州`` for 青海海南州)
* district: ``<city key><district short name>`` such as ``深圳南山``

All keys are unique, so a selection list can mix provinces, cities and
districts without ambiguity.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable

from .china_districts import DISTRICTS
from .china_locations import (
    CITY_ALIASES,
    CITY_IDS,
    CITY_PROVINCE,
    PROVINCE_ALIASES,
    PROVINCE_DISPLAY,
)
from .taiwan_regions import (
    TAIWAN_COUNTIES,
    TAIWAN_COUNTY_KEYS,
    TAIWAN_RETIRED_ALIASES,
    TAIWAN_WEATHER_AREA_IDS,
    county_alias_keys,
)

__all__ = [
    "RegionError",
    "RegionChainMatch",
    "RegionNode",
    "PROVINCES",
    "REGION_NODES",
    "region_area_id",
    "region_covers",
    "region_chain",
    "region_display",
    "region_matches_event",
    "region_node",
    "region_tree_payload",
    "region_weather_display",
    "normalize_region",
    "parse_region_chain",
    "parse_region_chain_detailed",
    "search_regions",
    "text_mentions_region",
]


class RegionError(ValueError):
    """Raised when a region name cannot be resolved to a known area."""


@dataclass(frozen=True, slots=True)
class RegionNode:
    """One selectable province, city or district."""

    key: str
    level: str
    province: str
    city: str | None
    district: str | None

    @property
    def display(self) -> str:
        """Human readable short label used in messages."""

        if self.level == "district" and self.city:
            return f"{self.key[: -len(self.district or '')]}·{self.district}"
        return self.key


@dataclass(frozen=True, slots=True)
class RegionChainMatch:
    """Parsed administrative chain with explicit match information.

    ``level`` is the deepest administrative level that was actually resolved
    (``province`` / ``city`` / ``district``).  ``degraded`` is true when the
    input carried a further administrative name that is not modelled, so
    callers can tell a genuine city-level area such as ``广东省深圳市`` apart
    from ``广东省深圳市某某县`` where only the city part is known.
    """

    province: str
    city: str | None
    district: str | None
    level: str
    degraded: bool = False
    unmatched: str = ""

    def as_tuple(self) -> tuple[str, str | None, str | None]:
        """Return the plain ``(province, city, district)`` tuple."""

        return (self.province, self.city, self.district)


# -- name tables -----------------------------------------------------------

_SPECIAL_PROVINCE_NAMES: dict[str, str] = {
    "内蒙古": "内蒙古自治区",
    "广西": "广西壮族自治区",
    "新疆": "新疆维吾尔自治区",
    "宁夏": "宁夏回族自治区",
    "西藏": "西藏自治区",
    "香港": "香港特别行政区",
    "澳门": "澳门特别行政区",
    "北京": "北京市",
    "上海": "上海市",
    "天津": "天津市",
    "重庆": "重庆市",
}

# Cities whose short name collides with a province name.
_CITY_KEY_OVERRIDES: dict[tuple[str, str], str] = {
    ("吉林", "吉林"): "吉林市",
    ("青海", "海南"): "海南州",
}

# China Weather area ids for cities that cannot reuse ``CITY_IDS`` because
# their short name is shared with a province (see ``_CITY_KEY_OVERRIDES``).
_CITY_AREA_OVERRIDES: dict[str, str] = {
    "吉林市": "101060201",
    "海南州": "101150402",
    **TAIWAN_WEATHER_AREA_IDS,
}

# Taiwan alias -> canonical county key, used for user input normalization.
_TAIWAN_ALIAS_TO_KEY: dict[str, str] = {}
_TAIWAN_ALIASES_BY_KEY: dict[str, tuple[str, ...]] = {}
for _county in TAIWAN_COUNTIES:
    _aliases = {*_county.names, _county.key}
    _TAIWAN_ALIASES_BY_KEY[_county.key] = tuple(sorted(_aliases))
    for _alias in _aliases:
        _TAIWAN_ALIAS_TO_KEY.setdefault(_alias, _county.key)
del _county, _alias, _aliases
_TAIWAN_ALIAS_TO_KEY.update(TAIWAN_RETIRED_ALIASES)

_CITY_STRIP_LEAD = ("自治州", "地区", "盟", "市")
_DISTRICT_STRIP_TRAIL = (
    "自治县",
    "自治旗",
    "林区",
    "新区",
    "矿区",
    "特区",
    "区",
    "县",
    "市",
    "旗",
)
_LEGACY_SUFFIXES = ("市", "省", "自治区", "特别行政区", "自治州", "地区", "盟")
_SEPARATORS = "·・•∙‧/\\|,，;；、 \t\u3000"

PROVINCES: tuple[str, ...] = tuple(PROVINCE_DISPLAY)


def _normalize_text(value: Any) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).split())


def _compact(value: str) -> str:
    return "".join(character for character in value if character not in _SEPARATORS)


def _strip_trail(text: str, suffixes: Iterable[str]) -> str:
    for suffix in suffixes:
        if text.endswith(suffix):
            return text[: -len(suffix)]
    return text


# -- node construction -----------------------------------------------------

REGION_NODES: dict[str, RegionNode] = {}
_DISTRICT_AREA_IDS: dict[str, str] = {}
_PROVINCE_CITIES: dict[str, tuple[str, ...]] = {}
_CITY_KEYS: dict[tuple[str, str], str] = {}
_DISTRICTS_BY_CITY: dict[str, tuple[str, ...]] = {}
_DISTRICT_KEYS_BY_NAME: dict[str, list[str]] = {}
_CITY_KEYS_BY_NAME: dict[str, list[str]] = {}
_CITY_KEY_BY_AREA_ID: dict[str, str] = {}
_PROVINCE_PREFIXES: list[tuple[str, str]] = []
_CITY_PREFIXES: dict[str, list[tuple[str, str]]] = {}
_DISTRICT_PREFIXES: dict[tuple[str, str], list[str]] = {}


def _city_key(province: str, city: str) -> str:
    override = _CITY_KEY_OVERRIDES.get((province, city))
    return override or city


def _build_nodes() -> None:
    province_cities: dict[str, list[str]] = {province: [] for province in PROVINCES}

    for city, province in CITY_PROVINCE.items():
        if city in PROVINCE_DISPLAY:
            # Province self entry; municipalities and SARs are re-added below.
            continue
        if province == "台湾":
            # Taiwan uses the official county model, not China Weather groups.
            continue
        if province not in province_cities:
            continue
        if city not in province_cities[province]:
            province_cities[province].append(city)

    for province, cities in DISTRICTS.items():
        if province == "台湾":
            continue
        bucket = province_cities.setdefault(province, [])
        for city in cities:
            if city not in bucket:
                bucket.append(city)

    # Taiwan: 22 official county-level areas, see ``taiwan_regions``.
    province_cities["台湾"] = list(TAIWAN_COUNTY_KEYS)

    for province, cities in province_cities.items():
        if not cities:
            province_cities[province] = [province]

    for province, cities in province_cities.items():
        keys: list[str] = []
        for city in cities:
            key = _city_key(province, city)
            keys.append(key)
            _CITY_KEYS[(province, city)] = key
            _CITY_KEYS_BY_NAME.setdefault(city, []).append(key)
            _CITY_PREFIXES.setdefault(province, []).append((city, city))
            if province == "台湾":
                for alias in _TAIWAN_ALIASES_BY_KEY.get(key, ()):
                    bucket = _CITY_KEYS_BY_NAME.setdefault(alias, [])
                    if key not in bucket:
                        bucket.append(key)
            REGION_NODES[key] = RegionNode(
                key=key,
                level="city",
                province=province,
                city=city,
                district=None,
            )
            districts = (
                ()
                if province == "台湾"
                else DISTRICTS.get(province, {}).get(city, ())
            )
            district_keys: list[str] = []
            areas: list[str] = []
            for name, area_id in districts:
                district_key = f"{key}{name}"
                if district_key in REGION_NODES:
                    district_key = f"{province}{district_key}"
                REGION_NODES[district_key] = RegionNode(
                    key=district_key,
                    level="district",
                    province=province,
                    city=city,
                    district=name,
                )
                _DISTRICT_AREA_IDS[district_key] = area_id
                _DISTRICT_KEYS_BY_NAME.setdefault(name, []).append(district_key)
                district_keys.append(district_key)
                areas.append(name)
            _DISTRICTS_BY_CITY[key] = tuple(district_keys)
            _DISTRICT_PREFIXES[(province, city)] = sorted(
                areas, key=len, reverse=True
            )
        province_cities[province] = tuple(keys)

    _PROVINCE_CITIES.update(province_cities)

    for province in PROVINCES:
        variants = [province]
        full = _SPECIAL_PROVINCE_NAMES.get(province)
        if full:
            variants.insert(0, full)
        elif province != "台湾":
            variants.insert(0, f"{province}省")
        elif province == "台湾":
            variants.insert(0, "台湾省")
        for variant in variants:
            _PROVINCE_PREFIXES.append((variant, province))
    _PROVINCE_PREFIXES.sort(key=lambda item: len(item[0]), reverse=True)

    for province, entries in _CITY_PREFIXES.items():
        entries.sort(key=lambda item: len(item[0]), reverse=True)


_build_nodes()

# A province node is only needed when no city node already uses the same key
# (municipalities such as 北京 collapse province and city into one node).
for _province in PROVINCES:
    if _province not in REGION_NODES:
        REGION_NODES[_province] = RegionNode(
            key=_province,
            level="province",
            province=_province,
            city=None,
            district=None,
        )


def region_node(key: str) -> RegionNode:
    """Return the node for a canonical key.

    Raises:
        RegionError: The key is not a known region.
    """

    node = REGION_NODES.get(str(key or "").strip())
    if node is None:
        raise RegionError(f"不支持的地区：{key}")
    return node


# -- chain parsing ---------------------------------------------------------


def _is_area_tail(tail: str) -> bool:
    """Check whether ``tail`` only holds an administrative suffix.

    Supports long ethnic-autonomous names such as ``傣族彝族自治县`` or
    ``土家族苗族自治县`` that trail a county short name in official titles.
    """

    if not tail:
        return True
    if len(tail) > 8:
        return False
    return any(tail.endswith(marker) for marker in _DISTRICT_STRIP_TRAIL)


def _strip_city_blob(rest: str) -> str:
    """Drop a leading prefecture-level suffix blob such as ``市`` or
    ``藏族自治州`` from ``rest`` (``市赛罕区`` -> ``赛罕区``)."""

    for marker in _CITY_STRIP_LEAD:
        index = rest.find(marker)
        if 0 <= index <= 7 and index + len(marker) <= 10:
            return rest[index + len(marker) :]
    return rest


def _is_city_tail(tail: str) -> bool:
    """Check whether ``tail`` only holds a prefecture-level suffix blob."""

    if not tail:
        return True
    if len(tail) > 10:
        return False
    return any(tail.endswith(marker) for marker in _CITY_STRIP_LEAD)


def _match_district(
    province: str, city_name: str, remainder: str
) -> str | None:
    """Return the district short name matched at the start of ``remainder``.

    The direct interpretation is tried first so that districts whose name
    starts with ``市`` (for example 枣庄市中区) are not mistaken for a city
    suffix; a city-suffix blob is then stripped and retried.
    """

    candidates = [remainder]
    stripped = _strip_city_blob(remainder)
    if stripped != remainder:
        candidates.append(stripped)
    for candidate in candidates:
        if not candidate:
            continue
        for district_name in _DISTRICT_PREFIXES.get((province, city_name), ()):
            if not candidate.startswith(district_name):
                continue
            if _is_area_tail(candidate[len(district_name) :]):
                return district_name
    return None


_PURE_AREA_SUFFIXES = frozenset(
    {
        "市",
        "区",
        "县",
        "旗",
        "省",
        "盟",
        "辖区",
        "地区",
        "自治州",
        "自治区",
        "特别行政区",
        "林区",
        "新区",
        "矿区",
        "特区",
        "市辖区",
    }
)


def _is_pure_area_suffix(text: str) -> bool:
    """Return whether ``text`` carries only an administrative suffix."""

    return not text or text in _PURE_AREA_SUFFIXES


def _is_self_area_suffix(province: str, city_name: str, text: str) -> bool:
    """Return whether ``text`` is only the matched unit's own suffix.

    ``市``/``县``/``地区`` are plain suffixes.  A county-level unit that is
    modelled without children (海南 direct-admin counties) may also be written
    with its ethnic autonomous suffix, as in ``白沙黎族自治县``; that suffix
    belongs to the matched name instead of naming an unresolved lower level.
    Under a real prefecture the same shape names an unmodelled county, so it
    remains a degradation.
    """

    if _is_pure_area_suffix(text):
        return True
    if len(text) > 8 or not any(
        text.endswith(marker) for marker in ("自治县", "自治旗")
    ):
        return False
    return not _DISTRICTS_BY_CITY.get(_city_key(province, city_name))


def _chain_match(
    province: str,
    city: str | None = None,
    district: str | None = None,
    unmatched: str = "",
) -> RegionChainMatch:
    if district:
        level = "district"
    elif city:
        level = "city"
    else:
        level = "province"
    return RegionChainMatch(
        province=province,
        city=city,
        district=district,
        level=level,
        degraded=bool(unmatched),
        unmatched=unmatched,
    )


def parse_region_chain_detailed(text: Any) -> RegionChainMatch | None:
    """Split an official area string and report whether matching degraded.

    Behaves like :func:`parse_region_chain` but keeps the extra information
    needed to tell a genuine city-level area (``广东省深圳市``) apart from an
    area whose county-level unit is not modelled (``广东省深圳市某某县``).
    ``degraded`` is true when the input still carries an unresolved
    administrative name below the deepest matched level; ``level`` names that
    deepest matched level and ``unmatched`` keeps the dropped text.
    """

    raw = _normalize_text(text)
    if not raw:
        return None
    for variant, province in _PROVINCE_PREFIXES:
        if not raw.startswith(variant):
            continue
        rest = raw[len(variant) :]
        if not rest:
            return _chain_match(province)
        for city_name, _ in _CITY_PREFIXES.get(province, ()):
            if not rest.startswith(city_name):
                continue
            remainder = rest[len(city_name) :]
            if not remainder:
                return _chain_match(province, city_name)
            district_name = _match_district(province, city_name, remainder)
            if district_name:
                return _chain_match(province, city_name, district_name)
            # ``市``/``地区``/``自治州`` may merely be the city's own suffix;
            # anything else is an unmodelled lower administrative level.
            leftover = _strip_city_blob(remainder)
            if _is_self_area_suffix(province, city_name, leftover):
                return _chain_match(province, city_name)
            return _chain_match(
                province, city_name, unmatched=leftover or remainder
            )
        # Province-direct county-level areas (海南直管市县, 直辖市市辖区).
        for city_name, _ in _CITY_PREFIXES.get(province, ()):
            for district_name in _DISTRICT_PREFIXES.get((province, city_name), ()):
                if not rest.startswith(district_name):
                    continue
                if _is_area_tail(rest[len(district_name) :]):
                    return _chain_match(province, city_name, district_name)
        if _is_pure_area_suffix(rest):
            return _chain_match(province)
        return _chain_match(province, unmatched=rest)
    return None


def parse_region_chain(text: Any) -> tuple[str, str | None, str | None] | None:
    """Split an official area string into ``(province, city, district)``.

    The input is the part of a warning title before ``气象台`` such as
    ``安徽省安庆市怀宁县``.  ``None`` is returned when no province matches, in
    which case callers should fall back to plain name matching.  Callers that
    must know whether an unmodelled lower administrative level was dropped
    should use :func:`parse_region_chain_detailed`.
    """

    match = parse_region_chain_detailed(text)
    return match.as_tuple() if match is not None else None


# -- public helpers --------------------------------------------------------


def _district_key(province: str, city: str, district: str) -> str | None:
    key = f"{_city_key(province, city)}{district}"
    if key in REGION_NODES and REGION_NODES[key].level == "district":
        return key
    for candidate in _DISTRICT_KEYS_BY_NAME.get(district, []):
        node = REGION_NODES[candidate]
        if node.province == province and node.city == city:
            return candidate
    return None


def normalize_region(value: Any) -> str:
    """Resolve any user supplied region name to a canonical key.

    Args:
        value: Canonical key, fully qualified name, display name or a unique
            district short name.

    Returns:
        Canonical region key.

    Raises:
        RegionError: The name is empty, ambiguous or unknown.
    """

    text = _normalize_text(value)
    if not text:
        raise RegionError("地区名称不能为空。")
    compact = _compact(text)

    exact = REGION_NODES.get(compact)
    if exact is not None:
        return exact.key

    for candidate in (text, compact):
        chain = parse_region_chain(candidate)
        if not chain:
            continue
        province, city, district = chain
        if district:
            key = _district_key(province, city, district)
            if key:
                return key
        if city:
            key = _CITY_KEYS.get((province, city))
            if key and key in REGION_NODES:
                return key
        node = REGION_NODES.get(province)
        if node is not None:
            return node.key

    district_keys: list[str] = []
    for bare in (compact, _strip_trail(compact, _DISTRICT_STRIP_TRAIL)):
        if not bare:
            continue
        candidate_keys = _DISTRICT_KEYS_BY_NAME.get(bare, [])
        if len(candidate_keys) == 1:
            return candidate_keys[0]
        if candidate_keys and not district_keys:
            district_keys = candidate_keys

    # Full official names without a province prefix, for example
    # ``景谷傣族彝族自治县`` -> 普洱景谷.
    for name, keys in _DISTRICT_KEYS_BY_NAME.items():
        if not compact.startswith(name):
            continue
        if not _is_area_tail(compact[len(name) :]):
            continue
        if len(keys) == 1:
            return keys[0]
        if not district_keys:
            district_keys = keys

    # Full official prefecture names without a province prefix, for example
    # ``恩施土家族苗族自治州`` -> 恩施.
    for name, keys in _CITY_KEYS_BY_NAME.items():
        if not compact.startswith(name):
            continue
        if not _is_city_tail(compact[len(name) :]):
            continue
        if keys:
            return keys[0]

    # Taiwan counties before the generic alias table: ``CITY_ALIASES`` still
    # maps several Taiwan names onto the retired China Weather grouping.
    taiwan_keys = county_alias_keys(compact) or county_alias_keys(text)
    if len(taiwan_keys) == 1:
        return taiwan_keys[0]
    if len(taiwan_keys) > 1:
        examples = "、".join(region_display(key) for key in taiwan_keys)
        raise RegionError(
            f"地区「{text}」对应台湾多个县市（{examples}），请写明「市」或「县」。"
        )

    canonical = CITY_ALIASES.get(text) or PROVINCE_ALIASES.get(text)
    if canonical is None:
        for suffix in _LEGACY_SUFFIXES:
            if text.endswith(suffix):
                stripped_text = text[: -len(suffix)]
                canonical = CITY_ALIASES.get(stripped_text) or PROVINCE_ALIASES.get(
                    stripped_text
                )
                if canonical:
                    break
    if canonical is None and text in CITY_IDS:
        canonical = text
    if canonical:
        node = REGION_NODES.get(canonical)
        if node is not None:
            return node.key

    if district_keys:
        examples = "、".join(
            REGION_NODES[key].display for key in district_keys[:6]
        )
        raise RegionError(
            f"地区「{text}」对应多个区县（{examples}），请使用「城市+区县」形式。"
        )
    raise RegionError(f"不支持的地区：{text}")


def region_display(key: str) -> str:
    """Return the short display label for a canonical key."""

    return region_node(key).display


def region_chain(key: str) -> tuple[str, str | None, str | None]:
    """Return the raw ``(province, city, district)`` chain for a key."""

    node = region_node(key)
    return (node.province, node.city, node.district)


def region_area_id(key: str) -> str:
    """Return the China Weather area id for a canonical region key.

    Raises:
        RegionError: The region has no forecast page.
    """

    node = region_node(key)
    if node.level == "district":
        return _DISTRICT_AREA_IDS[node.key]
    if node.level == "city":
        override = _CITY_AREA_OVERRIDES.get(node.key)
        if override:
            return override
        area_id = CITY_IDS.get(node.city or node.key)
        if area_id:
            return area_id
    area_id = CITY_IDS.get(node.key)
    if area_id:
        return area_id
    raise RegionError(f"地区「{key}」没有可用的天气预报页面。")


def region_weather_display(key: str) -> str:
    """Return the forecast label for a region.

    Province selections have no forecast page of their own; China Weather
    publishes the provincial capital instead.  Such labels name the
    representative city so the message is not misleading.
    """

    node = region_node(key)
    if node.level != "province":
        return node.display
    area_id = region_area_id(node.key)
    if not _CITY_KEY_BY_AREA_ID:
        for other in REGION_NODES.values():
            if other.level != "city":
                continue
            try:
                _CITY_KEY_BY_AREA_ID.setdefault(region_area_id(other.key), other.key)
            except RegionError:
                continue
    representative = _CITY_KEY_BY_AREA_ID.get(area_id)
    if representative and representative != node.key:
        return f"{node.key}（{region_display(representative)}）"
    return node.display


def region_covers(
    selection_key: str,
    province: str | None,
    city: str | None,
    district: str | None,
) -> bool | None:
    """Check whether an event chain falls inside a selected region.

    Matching follows the plugin rule "selected district first, then the
    issuing level above it": a province-level warning covers every selection
    inside that province, a city-level warning covers every district of that
    city, and a district warning covers only that district (a district in the
    same city never matches).

    Args:
        selection_key: Canonical selected region key.
        province: Event province name.
        city: Event city name, ``None`` when the warning was province level.
        district: Event district name, ``None`` for province/city warnings.

    Returns:
        ``True``/``False`` when the event location is known, ``None`` when the
        event carries no parsable location and callers should use the legacy
        name based fallback.
    """

    if not province:
        return None
    node = region_node(selection_key)
    if province != node.province:
        return False
    if node.district is not None:
        if district is not None:
            return city == node.city and district == node.district
        if city is not None:
            return city == node.city
        return True
    if node.city is not None:
        if city is not None:
            return city == node.city
        return True
    return True


def region_matches_event(
    selection_key: str,
    event_chain: tuple[str | None, str | None, str | None],
) -> bool | None:
    """Convenience wrapper around :func:`region_covers`."""

    return region_covers(selection_key, *event_chain)


def region_tree_payload() -> list[dict[str, Any]]:
    """Return a compact province -> city -> district tree for the plugin page."""

    payload: list[dict[str, Any]] = []
    for province in PROVINCES:
        node = REGION_NODES[province]
        cities: list[dict[str, Any]] = []
        for city_key in _PROVINCE_CITIES.get(province, ()):
            city_node = REGION_NODES[city_key]
            districts = [
                REGION_NODES[district_key].district
                for district_key in _DISTRICTS_BY_CITY.get(city_key, ())
            ]
            cities.append(
                {
                    "key": city_node.key,
                    "name": city_node.key,
                    "districts": [name for name in districts if name],
                }
            )
        payload.append(
            {
                "key": node.key,
                "name": node.key,
                "cities": cities,
            }
        )
    return payload


_MENTION_CACHE: dict[str, bool] = {}


def text_mentions_region(text: Any) -> bool:
    """Return whether ``text`` names any known province, city or district.

    Used to tell "this warning is about somewhere we do not model" apart from
    "this warning is about a modelled place outside the user selection".
    """

    value = _normalize_text(text)
    if not value:
        return False
    cached = _MENTION_CACHE.get(value)
    if cached is not None:
        return cached
    found = False
    for province in PROVINCES:
        if province in value:
            found = True
            break
    if not found:
        for node in REGION_NODES.values():
            if node.province and node.province in value:
                found = True
                break
            if node.city and node.city in value:
                found = True
                break
            if node.district and node.district in value:
                found = True
                break
    if len(_MENTION_CACHE) >= 4096:
        _MENTION_CACHE.clear()
    _MENTION_CACHE[value] = found
    return found


def search_regions(query: Any, limit: int = 50) -> list[dict[str, str]]:
    """Search regions by key, display name or district short name."""

    text = _compact(_normalize_text(query))
    if not text:
        return []
    matches: list[dict[str, str]] = []
    for key, node in REGION_NODES.items():
        if text not in key:
            continue
        matches.append({"key": key, "name": node.display, "level": node.level})
        if len(matches) >= limit:
            break
    return matches
