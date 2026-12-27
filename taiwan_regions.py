"""Taiwan county-level regions for the CWA warning integration.

The mainland region tree is generated from China Weather, whose Taiwan entries
are grouped as ``台北/高雄/台中`` plus twelve weather areas.  That grouping does
not match how the Central Weather Administration issues warnings (one record
per county/city), so Taiwan uses this hand-maintained, official 22 county model
instead.

Each county carries:

* ``key``: canonical plugin region key (Simplified Chinese, short name),
* ``names``: official CWA spellings plus common variants (Traditional and
  Simplified), used both to resolve user input and to match
  ``locationName`` values returned by the CWA Open Data API,
* ``weather_area_id``: the China Weather area id, empty when China Weather
  publishes no forecast page for that county.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "TaiwanCounty",
    "TAIWAN_COUNTIES",
    "TAIWAN_COUNTY_KEYS",
    "TAIWAN_WEATHER_AREA_IDS",
    "TAIWAN_RETIRED_ALIASES",
    "canonical_county",
    "county_alias_keys",
    "county_official_name",
    "county_weather_area_id",
    "resolve_county",
]


@dataclass(frozen=True, slots=True)
class TaiwanCounty:
    """One of Taiwan's 22 county-level administrative areas."""

    key: str
    names: tuple[str, ...]
    weather_area_id: str = ""


TAIWAN_COUNTIES: tuple[TaiwanCounty, ...] = (
    TaiwanCounty("基隆", ("基隆市",)),
    TaiwanCounty("台北", ("臺北市", "台北市"), "101340101"),
    TaiwanCounty("新北", ("新北市",)),
    TaiwanCounty("桃园", ("桃園市", "桃园市"), "101340102"),
    TaiwanCounty("新竹市", ("新竹市",), "101340103"),
    TaiwanCounty("新竹县", ("新竹縣", "新竹县"), "101340103"),
    TaiwanCounty("苗栗", ("苗栗縣", "苗栗县"), "101340402"),
    TaiwanCounty("台中", ("臺中市", "台中市"), "101340401"),
    TaiwanCounty("彰化", ("彰化縣", "彰化县"), "101340403"),
    TaiwanCounty("南投", ("南投縣", "南投县"), "101340404"),
    TaiwanCounty("云林", ("雲林縣", "云林县"), "101340406"),
    TaiwanCounty("嘉义市", ("嘉義市", "嘉义市"), "101340202"),
    TaiwanCounty("嘉义县", ("嘉義縣", "嘉义县"), "101340202"),
    TaiwanCounty("台南", ("臺南市", "台南市"), "101340203"),
    TaiwanCounty("高雄", ("高雄市",), "101340201"),
    TaiwanCounty("屏东", ("屏東縣", "屏东县"), "101340205"),
    TaiwanCounty("宜兰", ("宜蘭縣", "宜兰县"), "101340104"),
    TaiwanCounty("花莲", ("花蓮縣", "花莲县"), "101340405"),
    TaiwanCounty("台东", ("臺東縣", "台东县"), "101340204"),
    TaiwanCounty("澎湖", ("澎湖縣", "澎湖县")),
    TaiwanCounty("金门", ("金門縣", "金门县")),
    TaiwanCounty("连江", ("連江縣", "连江县", "馬祖", "马祖")),
)

TAIWAN_COUNTY_KEYS: tuple[str, ...] = tuple(county.key for county in TAIWAN_COUNTIES)

TAIWAN_WEATHER_AREA_IDS: dict[str, str] = {
    county.key: county.weather_area_id
    for county in TAIWAN_COUNTIES
    if county.weather_area_id
}

# Legacy China Weather keys from versions before the official county model.
# Existing settings that still contain them keep working.
TAIWAN_RETIRED_ALIASES: dict[str, str] = {
    "台北桃园": "桃园",
    "台北新竹": "新竹市",
    "台北宜兰": "宜兰",
    "高雄嘉义": "嘉义市",
    "高雄台南": "台南",
    "高雄台东": "台东",
    "高雄屏东": "屏东",
    "台中苗栗": "苗栗",
    "台中彰化": "彰化",
    "台中南投": "南投",
    "台中花莲": "花莲",
    "台中云林": "云林",
}

_COUNTY_BY_ALIAS: dict[str, list[str]] = {}


def _register(name: str, key: str) -> None:
    if not name:
        return
    bucket = _COUNTY_BY_ALIAS.setdefault(name, [])
    if key not in bucket:
        bucket.append(key)


for _county in TAIWAN_COUNTIES:
    for _name in _county.names:
        _register(_name, _county.key)
    _register(_county.key, _county.key)
    _short = _county.key
    for _suffix in ("市", "县"):
        if _short.endswith(_suffix):
            _short = _short[: -len(_suffix)]
            break
    _register(_short, _county.key)
del _county, _name, _short, _suffix


def canonical_county(value: object) -> str | None:
    """Resolve an official CWA location name to its canonical county key.

    Args:
        value: A ``locationName`` style value such as ``臺北市``.

    Returns:
        The canonical key, or ``None`` when the name is unknown or ambiguous.
    """

    text = str(value or "").strip()
    if not text:
        return None
    keys = _COUNTY_BY_ALIAS.get(text, [])
    return keys[0] if len(keys) == 1 else None


def county_alias_keys(value: object) -> tuple[str, ...]:
    """Return every canonical county key matching a user supplied name."""

    text = str(value or "").strip()
    if not text:
        return ()
    retired = TAIWAN_RETIRED_ALIASES.get(text)
    if retired:
        return (retired,)
    return tuple(_COUNTY_BY_ALIAS.get(text, ()))


def resolve_county(value: object) -> str | None:
    """Return the unique canonical county key for a name, if unambiguous."""

    keys = county_alias_keys(value)
    return keys[0] if len(keys) == 1 else None


def county_weather_area_id(key: str) -> str | None:
    """Return the China Weather area id for a county, if one exists."""

    return TAIWAN_WEATHER_AREA_IDS.get(str(key or "").strip())


def county_official_name(key: str) -> str:
    """Return the official CWA name for a canonical county key."""

    text = str(key or "").strip()
    for county in TAIWAN_COUNTIES:
        if county.key == text:
            return county.names[0]
    return text
