"""Taiwan warning source for the plugin (中央氣象署開放資料 / CWA Open Data).

Mainland sources (中央气象台 / 中国天气网) publish no Taiwan warnings, so Taiwan
uses the CWA Open Data API.  The transport and dataset normalisation live in the
original ``cwa_client`` module; this adapter:

* keeps the authorization code handling and error scrubbing of that module,
* converts its events into the plugin's :class:`china_client.AlertEvent` shape
  so the existing subscription, fingerprint, delivery and formatting pipeline is
  reused unchanged,
* expands one multi-county warning into one event per county so the plugin's
  "only the selected district/county" matching rule holds,
* reports Taiwan failures separately so mainland broadcasting never breaks.

The Open Data API requires a free authorization code and ``opendata.cwa.gov.tw``
must be reachable from the AstrBot host.
"""

from __future__ import annotations

from typing import Any

from . import cwa_client as _cwa
from .china_client import AlertEvent
from .taiwan_regions import canonical_county, county_official_name

__all__ = [
    "TaiwanAuthError",
    "TaiwanClient",
    "TaiwanClientError",
    "convert_cwa_event",
    "CWA_CATEGORY_MAP",
]


class TaiwanClientError(RuntimeError):
    """Raised when the Taiwan source cannot be used for this poll."""


class TaiwanAuthError(TaiwanClientError):
    """Raised when the Taiwan authorization code is missing or rejected."""


# CWA categories -> the mainland category vocabulary used by subscriptions.
CWA_CATEGORY_MAP: dict[str, str] = {
    "significant_earthquake": "earthquake",
    "local_earthquake": "earthquake",
    "tsunami": "tsunami",
    "typhoon": "typhoon",
    "rain": "rainstorm",
    "wind": "wind",
    "fog": "fog",
    "heat": "heat",
    "cold": "cold",
    "other": "other",
}

TAIWAN_SOURCE_NAME = "taiwan"


def convert_cwa_event(event: Any) -> tuple[AlertEvent, ...]:
    """Convert one CWA event into one or more plugin alert events.

    Warnings that name specific counties are split per county so a subscriber
    only receives the counties they selected.  Island-wide reports (earthquake,
    tsunami, typhoon) keep their original areas and have no county, which makes
    them match every Taiwan selection through the province-level rule.
    """

    category = CWA_CATEGORY_MAP.get(
        str(_field(event, "category") or "other"), "other"
    )
    official_id = str(_field(event, "official_id") or "").strip()
    common: dict[str, Any] = {
        "source": TAIWAN_SOURCE_NAME,
        "category": category,
        "title": str(_field(event, "title") or ""),
        "description": str(_field(event, "description") or ""),
        "published_at": str(_field(event, "published_at") or ""),
        "effective_at": str(_field(event, "effective_at") or ""),
        "expires_at": str(_field(event, "expires_at") or ""),
        "link": str(_field(event, "link") or ""),
        "bulletin_no": str(_field(event, "bulletin_no") or ""),
        "is_cancellation": bool(_field(event, "is_cancellation") or False),
    }

    counties: list[str] = []
    for area in _areas(event):
        key = canonical_county(area)
        if key and key not in counties:
            counties.append(key)

    if not counties:
        return (
            AlertEvent(
                areas=tuple(_areas(event)),
                official_id=f"cwa:{official_id}" if official_id else "cwa",
                province="台湾",
                city="",
                district="",
                **common,
            ),
        )

    converted: list[AlertEvent] = []
    for key in counties:
        converted.append(
            AlertEvent(
                areas=(county_official_name(key),),
                official_id=(
                    f"cwa:{official_id}#{key}" if official_id else f"cwa:#{key}"
                ),
                province="台湾",
                city=key,
                district="",
                **common,
            )
        )
    return tuple(converted)


def _field(event: Any, name: str) -> Any:
    if isinstance(event, dict):
        return event.get(name)
    return getattr(event, name, None)


def _areas(event: Any) -> list[str]:
    value = _field(event, "areas")
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if str(item).strip()]
    return []


class TaiwanClient:
    """Fetch Taiwan warnings and expose them as plugin alert events."""

    def __init__(
        self,
        api_key: str,
        *,
        timeout_seconds: float = 15.0,
        request_attempts: int = 3,
    ) -> None:
        key = str(api_key or "").strip()
        if not key:
            raise TaiwanAuthError("尚未设置中央气象署开放数据授权码。")
        self._client = _cwa.CWAClient(
            api_key=key,
            timeout_seconds=float(timeout_seconds),
            request_attempts=int(request_attempts),
        )
        self.last_failure: str | None = None

    async def close(self) -> None:
        """Close the underlying HTTP session."""

        await self._client.close()

    async def fetch_alerts(self) -> tuple[AlertEvent, ...]:
        """Fetch every configured Taiwan warning dataset.

        Raises:
            TaiwanAuthError: The authorization code is missing or rejected.
            TaiwanClientError: The source is unreachable or unusable.
        """

        self.last_failure = None
        try:
            events = await self._client.fetch_api_alerts()
        except _cwa.CWAAlertBatchError as exc:
            events = tuple(exc.partial_events)
            if not events:
                # Every dataset failed: that is a source failure, not a quiet
                # day.  Report it so the page and status show the real cause.
                message = str(exc)[:500]
                if any(
                    isinstance(error, _cwa.CWAAuthenticationError)
                    for error in exc.dataset_errors.values()
                ):
                    raise TaiwanAuthError(message) from exc
                raise TaiwanClientError(message) from exc
            # Partial success: keep the healthy datasets, report the rest.
            self.last_failure = str(exc)[:500]
        except _cwa.CWAAuthenticationError as exc:
            raise TaiwanAuthError(str(exc)) from exc
        except _cwa.CWAClientError as exc:
            raise TaiwanClientError(str(exc)) from exc
        except Exception as exc:  # pragma: no cover - defensive
            raise TaiwanClientError(str(exc)) from exc

        converted: list[AlertEvent] = []
        for event in events:
            converted.extend(convert_cwa_event(event))
        return tuple(converted)

    async def test(self) -> dict[str, Any]:
        """Probe the Taiwan source without exposing the authorization code."""

        try:
            result = await self._client.test_api()
        except _cwa.CWAAuthenticationError as exc:
            return {"ok": False, "message": f"授权码无效：{exc}"}
        except Exception as exc:
            return {"ok": False, "message": str(exc)[:300] or "台湾源连接失败。"}
        payload = dict(result)
        payload.setdefault("ok", True)
        return payload
