from __future__ import annotations

import json
import math
import os
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen


WATER_DATA_ROOT = "https://api.waterdata.usgs.gov/ogcapi/v1/collections"
WBD_ITEMS_URL = (
    "https://api.water.usgs.gov/fabric/pygeoapi/"
    "collections/wbd04_20250107/items"
)
HUC_PREFIX = "1601"
RECENT_WINDOW = timedelta(hours=168)
PAGE_LIMIT = 10000
DISCHARGE_PARAMETER_CODE = "00060"
DAILY_MEAN_STATISTIC_ID = "00003"


class USGSServiceError(RuntimeError):
    """A request to a USGS data service failed."""


class USGSRateLimitError(USGSServiceError):
    """A USGS rate limit could not be satisfied within the retry budget."""


@dataclass(frozen=True)
class GageReading:
    site_number: str
    name: str
    latitude: float
    longitude: float
    drainage_area: float | None
    time_zone: str | None
    value: float
    unit: str
    observed_at: datetime
    approval_status: str
    qualifier: str | None
    river_name: str | None = None

    @property
    def quality_label(self) -> str:
        labels = []
        if self.approval_status:
            labels.append(self.approval_status)
        if self.qualifier:
            labels.append(self.qualifier)
        return "; ".join(labels) if labels else "Quality not specified"


@dataclass(frozen=True)
class DailyMean:
    observed_on: date
    value: float
    unit: str
    approval_status: str
    qualifier: str | None


@dataclass(frozen=True)
class BasinData:
    boundary_geometry: Mapping[str, Any]
    gages: tuple[GageReading, ...]
    inventory_count: int
    retrieved_at: datetime
    historical_gages: tuple[GageReading, ...] = ()


def build_request_urls() -> tuple[str, str, str]:
    common = {"f": "json", "limit": str(PAGE_LIMIT)}
    inventory_params = {
        **common,
        "hydrologic_unit_code": HUC_PREFIX,
        "agency_code": "USGS",
        "site_type_code": "ST",
    }
    reading_params = {
        **common,
        "hydrologic_unit_code": HUC_PREFIX,
        "agency_code": "USGS",
        "parameter_code": "00060",
    }
    boundary_params = {"f": "json", "huc4": HUC_PREFIX, "limit": "1"}
    return (
        f"{WATER_DATA_ROOT}/monitoring-locations/items?"
        f"{urlencode(inventory_params)}",
        f"{WATER_DATA_ROOT}/latest-continuous/items?"
        f"{urlencode(reading_params)}",
        f"{WBD_ITEMS_URL}?{urlencode(boundary_params)}",
    )


def build_daily_mean_url(site_number: str, period: str = "P5Y") -> str:
    site_id = (
        site_number
        if site_number.startswith("USGS-")
        else f"USGS-{site_number}"
    )
    params = {
        "f": "json",
        "limit": str(PAGE_LIMIT),
        "monitoring_location_id": site_id,
        "parameter_code": DISCHARGE_PARAMETER_CODE,
        "statistic_id": DAILY_MEAN_STATISTIC_ID,
        "time": period,
    }
    return f"{WATER_DATA_ROOT}/daily/items?{urlencode(params)}"


class USGSRequestQueue:
    def __init__(
        self,
        api_key: str | None = None,
        max_workers: int = 2,
        minimum_interval: float = 0.35,
        max_retries: int = 4,
        retry_wait_budget: float = 60.0,
        timeout: float = 30.0,
        opener: Callable[..., Any] = urlopen,
        sleeper: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        configured_api_key = (
            api_key if api_key is not None else os.environ.get("USGS_API_KEY")
        )
        self._api_key = configured_api_key.strip() if configured_api_key else None
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="usgs-request"
        )
        self._minimum_interval = minimum_interval
        self._max_retries = max_retries
        self._retry_wait_budget = retry_wait_budget
        self._timeout = timeout
        self._opener = opener
        self._sleep = sleeper
        self._monotonic = monotonic
        self._start_lock = threading.Lock()
        self._next_start = 0.0
        self._closed = False

    def submit_features(self, url: str) -> Future[list[dict[str, Any]]]:
        if self._closed:
            raise RuntimeError("The USGS request queue is closed.")
        return self._executor.submit(self.fetch_features, url)

    def fetch_features(self, url: str) -> list[dict[str, Any]]:
        features: list[dict[str, Any]] = []
        visited: set[str] = set()
        current_url: str | None = url

        while current_url is not None:
            if current_url in visited:
                raise USGSServiceError("USGS pagination returned a repeated URL.")
            if len(visited) >= 1000:
                raise USGSServiceError("USGS pagination exceeded 1,000 pages.")
            visited.add(current_url)

            payload = self.fetch_json(current_url)
            page_features = payload.get("features")
            if not isinstance(page_features, list):
                raise USGSServiceError(
                    "USGS returned an unexpected feature collection."
                )
            features.extend(
                feature for feature in page_features if isinstance(feature, dict)
            )
            next_href = next(
                (
                    link.get("href")
                    for link in payload.get("links", [])
                    if isinstance(link, dict) and link.get("rel") == "next"
                ),
                None,
            )
            current_url = self._next_page_url(current_url, next_href)

        return features

    def fetch_json(self, url: str) -> dict[str, Any]:
        retry_waited = 0.0

        for attempt in range(self._max_retries + 1):
            self._wait_for_request_start()
            request = Request(url, headers=self._headers_for(url))
            try:
                with self._opener(request, timeout=self._timeout) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                if not isinstance(payload, dict):
                    raise USGSServiceError("USGS returned a non-object JSON response.")
                return payload
            except HTTPError as error:
                error.close()
                if error.code not in (429, 503):
                    raise USGSServiceError(
                        f"USGS request failed with HTTP {error.code}."
                    ) from error

                if attempt >= self._max_retries:
                    raise USGSRateLimitError(
                        f"USGS rate limit persisted after "
                        f"{self._max_retries} retries (HTTP {error.code})."
                    ) from error

                retry_after = self._retry_after_seconds(
                    error.headers.get("Retry-After") if error.headers else None
                )
                delay = retry_after if retry_after is not None else 2**attempt
                if retry_waited + delay > self._retry_wait_budget:
                    raise USGSRateLimitError(
                        "USGS requested a retry delay beyond the "
                        f"{self._retry_wait_budget:g}-second automatic wait budget."
                    ) from error
                retry_waited += delay
                self._sleep(delay)
            except (URLError, TimeoutError, OSError) as error:
                raise USGSServiceError(f"USGS request failed: {error}") from error
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise USGSServiceError(
                    "USGS returned a response that was not valid UTF-8 JSON."
                ) from error

        raise USGSRateLimitError("USGS request retries were exhausted.")

    def shutdown(self) -> None:
        if not self._closed:
            self._closed = True
            self._executor.shutdown(wait=False, cancel_futures=True)

    def _headers_for(self, url: str) -> dict[str, str]:
        headers = {
            "Accept": "application/geo+json, application/json",
            "User-Agent": "BearRiverGageExplorer/1.0",
        }
        host = urlsplit(url).hostname
        if self._api_key and host == "api.waterdata.usgs.gov":
            headers["X-Api-Key"] = self._api_key
        return headers

    def _wait_for_request_start(self) -> None:
        with self._start_lock:
            delay = self._next_start - self._monotonic()
            if delay > 0:
                self._sleep(delay)
            self._next_start = self._monotonic() + self._minimum_interval

    @staticmethod
    def _retry_after_seconds(value: str | None) -> float | None:
        if not value:
            return None
        try:
            return max(0.0, float(value))
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(value)
            except (TypeError, ValueError, OverflowError):
                return None
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())

    @staticmethod
    def _next_page_url(current_url: str, next_href: str | None) -> str | None:
        if not next_href:
            return None
        next_url = urljoin(current_url, next_href)
        current = urlsplit(current_url)
        candidate = urlsplit(next_url)
        if (
            candidate.scheme != "https"
            or candidate.hostname != current.hostname
            or candidate.port not in (None, 443)
        ):
            raise USGSServiceError(
                "USGS pagination linked to an unexpected service host."
            )
        return urlunsplit(candidate)


class USGSDataService:
    def __init__(
        self,
        request_queue: USGSRequestQueue,
        recent_window: timedelta = RECENT_WINDOW,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._request_queue = request_queue
        self._recent_window = recent_window
        self._now = now or (lambda: datetime.now(timezone.utc))

    def load(self) -> BasinData:
        inventory_url, readings_url, boundary_url = build_request_urls()
        futures = [
            self._request_queue.submit_features(inventory_url),
            self._request_queue.submit_features(readings_url),
            self._request_queue.submit_features(boundary_url),
        ]
        try:
            inventory_features, reading_features, boundary_features = (
                future.result() for future in futures
            )
        except Exception:
            for future in futures:
                future.cancel()
            raise

        boundaries = [
            feature
            for feature in boundary_features
            if (feature.get("properties") or {}).get("huc4") == HUC_PREFIX
        ]
        if not boundaries:
            raise USGSServiceError(
                "The USGS Watershed Boundary Dataset did not return HUC 1601."
            )
        boundary_geometry = boundaries[0].get("geometry")
        if not isinstance(boundary_geometry, dict):
            raise USGSServiceError("The HUC 1601 boundary has no geometry.")

        now = self._now()
        historical_gages = build_recent_gages(
            inventory_features,
            reading_features,
            now=now,
            recent_window=timedelta(days=36500),
        )
        now_utc = _as_utc(now)
        recent_gages = [
            gage for gage in historical_gages
            if timedelta(0) <= now_utc - gage.observed_at <= self._recent_window
        ]
        return BasinData(
            boundary_geometry=boundary_geometry,
            gages=tuple(recent_gages),
            inventory_count=len(inventory_features),
            retrieved_at=now,
            historical_gages=tuple(historical_gages),
        )

    def load_daily_means(self, site_number: str, period: str = "P5Y") -> tuple[DailyMean, ...]:
        features = self._request_queue.submit_features(
            build_daily_mean_url(site_number, period)
        ).result()
        return parse_daily_means(features)


def build_recent_gages(
    inventory_features: list[dict[str, Any]],
    reading_features: list[dict[str, Any]],
    now: datetime,
    recent_window: timedelta = RECENT_WINDOW,
) -> list[GageReading]:
    sites: dict[str, dict[str, Any]] = {}
    for feature in inventory_features:
        properties = feature.get("properties") or {}
        site_id = properties.get("id") or feature.get("id")
        if (
            properties.get("agency_code") != "USGS"
            or properties.get("site_type_code") != "ST"
            or not str(properties.get("hydrologic_unit_code", "")).startswith(
                HUC_PREFIX
            )
            or not isinstance(site_id, str)
        ):
            continue
        sites[site_id] = feature

    latest_by_site: dict[str, tuple[datetime, dict[str, Any]]] = {}
    now_utc = _as_utc(now)
    for feature in reading_features:
        properties = feature.get("properties") or {}
        if properties.get("parameter_code") != "00060":
            continue
        site_id = properties.get("monitoring_location_id")
        if not isinstance(site_id, str) or site_id not in sites:
            continue

        observed_at = _parse_timestamp(properties.get("time"))
        value = _parse_measurement(properties.get("value"))
        if observed_at is None or value is None:
            continue
        age = now_utc - observed_at
        if age < timedelta(0) or age > recent_window:
            continue
        existing = latest_by_site.get(site_id)
        if existing is None or observed_at > existing[0]:
            latest_by_site[site_id] = (observed_at, feature)

    gages: list[GageReading] = []
    for site_id, (observed_at, feature) in latest_by_site.items():
        site_feature = sites[site_id]
        site_properties = site_feature.get("properties") or {}
        reading_properties = feature.get("properties") or {}
        coordinates = _coordinates(site_feature) or _coordinates(feature)
        if coordinates is None:
            continue
        value = _parse_measurement(reading_properties.get("value"))
        if value is None:
            continue

        site_number = site_properties.get("monitoring_location_number")
        if not isinstance(site_number, str):
            site_number = site_id.removeprefix("USGS-")
        qualifier = _format_qualifier(reading_properties.get("qualifier"))
        approval_status = reading_properties.get("approval_status") or "Unknown"
        gages.append(
            GageReading(
                site_number=site_number,
                name=site_properties.get("monitoring_location_name")
                or f"USGS streamgage {site_number}",
                latitude=coordinates[0],
                longitude=coordinates[1],
                drainage_area=_parse_measurement(
                    site_properties.get("drainage_area")
                ),
                time_zone=site_properties.get("time_zone_abbreviation"),
                value=value,
                unit=reading_properties.get("unit_of_measure") or "unit unavailable",
                observed_at=observed_at,
                approval_status=str(approval_status),
                qualifier=qualifier,
                river_name=(
                    str(site_properties.get("waterbody_name") or site_properties.get("river_name") or site_properties.get("waterbody") or "").strip()
                    or _infer_river_name(str(site_properties.get("monitoring_location_name") or ""))
                ),
            )
        )
    return sorted(gages, key=lambda gage: gage.name.casefold())


def _infer_river_name(site_name: str) -> str | None:
    """Infer a stream label from common USGS gage-name suffixes when metadata omits it."""
    tokens = site_name.upper().replace(".", "").replace(",", "").split()
    for index, token in enumerate(tokens):
        if token in {"RIVER", "R"} and index:
            name_tokens = [tokens[index - 1]]
            if index > 1 and tokens[index - 2] == "LITTLE":
                name_tokens.insert(0, "LITTLE")
            return " ".join(name_tokens).title() + " River"
    for index, token in enumerate(tokens):
        if token in {"FORK", "F"} and index:
            return tokens[index - 1].title() + " Fork"
        if token in {"CREEK", "CR"} and index:
            return tokens[index - 1].title() + " Creek"
    return None


def parse_daily_means(features: list[dict[str, Any]]) -> tuple[DailyMean, ...]:
    daily_means: dict[date, DailyMean] = {}
    for feature in features:
        properties = feature.get("properties") or {}
        if (
            properties.get("parameter_code") != DISCHARGE_PARAMETER_CODE
            or properties.get("statistic_id") != DAILY_MEAN_STATISTIC_ID
        ):
            continue
        timestamp = properties.get("time")
        if not isinstance(timestamp, str):
            continue
        try:
            observed_on = date.fromisoformat(timestamp[:10])
        except ValueError:
            continue
        value = _parse_measurement(properties.get("value"))
        if value is None:
            continue
        daily_means[observed_on] = DailyMean(
            observed_on=observed_on,
            value=value,
            unit=properties.get("unit_of_measure") or "unit unavailable",
            approval_status=str(properties.get("approval_status") or "Unknown"),
            qualifier=_format_qualifier(properties.get("qualifier")),
        )
    return tuple(daily_means[day] for day in sorted(daily_means))


def _parse_measurement(value: Any) -> float | None:
    if value is None:
        return None
    try:
        measurement = float(value)
    except (TypeError, ValueError):
        return None
    return measurement if math.isfinite(measurement) else None


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if timestamp.tzinfo is None:
        return None
    return timestamp.astimezone(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("The current time must include a timezone.")
    return value.astimezone(timezone.utc)


def _coordinates(feature: Mapping[str, Any]) -> tuple[float, float] | None:
    geometry = feature.get("geometry")
    if not isinstance(geometry, Mapping):
        return None
    coordinates = geometry.get("coordinates")
    if not isinstance(coordinates, list) or len(coordinates) < 2:
        return None
    longitude = _parse_measurement(coordinates[0])
    latitude = _parse_measurement(coordinates[1])
    if longitude is None or latitude is None:
        return None
    if not -180 <= longitude <= 180 or not -90 <= latitude <= 90:
        return None
    return latitude, longitude


def _format_qualifier(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, list):
        labels = [str(item).strip() for item in value if str(item).strip()]
        return ", ".join(labels) or None
    return str(value)
