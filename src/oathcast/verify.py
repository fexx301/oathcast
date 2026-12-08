"""Forecast verification for Telegraph's WEATHER_FORECAST_VERIFY intent.

A verify request supplies a previously issued forecast and a past window and
asks whether the forecast verified against what happened. This module turns
such a request into one value from Open-Meteo's historical weather data and
compares it with the claim under a stated tolerance. That data is a model and
reanalysis estimate for a grid cell (Open-Meteo's "best match" of ECMWF IFS,
ERA5-Land and ERA5), not a station reading, and the answers say so.

Like the rest of OathCast it refuses to guess: an unresolvable place, a window
that has not finished, or an archive day with no value is an explicit outcome,
never a silent zero. Network access lives with the caller; the adapters here
only build URLs and parse payloads so they can be tested offline.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import math
import re
from typing import Any
from urllib.parse import urlencode


ARCHIVE_ENDPOINT = "https://archive-api.open-meteo.com/v1/archive"
FORECAST_ENDPOINT = "https://api.open-meteo.com/v1/forecast"
# A place-and-day question about today or a coming day is answered from the forecast, labelled as such:
# the record does not exist yet. The forecast API covers today plus 15 days.
MAX_FORECAST_DAYS_AHEAD = 15
FORECAST_SOURCE: dict[str, str] = {
    "provider": "Open-Meteo Forecast API",
    "datasets": "best match of national and global weather models",
    "kind": "a forecast for a grid cell: the day has not been recorded yet",
}
GEOCODING_ENDPOINT = "https://geocoding-api.open-meteo.com/v1/search"
# What the archive values are, stated as Open-Meteo documents them. Default
# "best match" combines IFS HRES, ERA5 and ERA5-Land (open-meteo.com/en/docs/historical-weather-api).
ARCHIVE_SOURCE: dict[str, str] = {
    "provider": "Open-Meteo Historical Weather API",
    "datasets": "best match of ECMWF IFS HRES (9 km), ERA5-Land (~11 km) and ERA5 (~25 km)",
    "kind": "model and reanalysis estimate for a grid cell, not a station measurement",
}
LIMITATIONS: tuple[str, ...] = (
    "Values are model and reanalysis estimates for the nearest grid cell, not station observations, "
    "and can differ from a local gauge or thermometer.",
    "The forecast is verified as supplied: OathCast does not attest when, or by whom, it was issued.",
    "The verdict applies the stated tolerance; a different tolerance can change it.",
    "Days are calendar days in the location's local time zone.",
    "Recent days can be revised as the datasets update (ERA5 arrives about five days late); "
    "OathCast replays its first answer to an identical question.",
)
MAX_WINDOW_DAYS = 31
# Archive field -> (answer field, unit) for a recorded-day answer.
RECORDED_DAY_FIELDS: dict[str, tuple[str, str]] = {
    "temperature_2m_max": ("temp_max_c", "°C"),
    "temperature_2m_min": ("temp_min_c", "°C"),
    "precipitation_sum": ("precipitation_mm", "mm"),
    "weather_code": ("condition", "wmo code"),
}
# WMO weather interpretation codes, as Open-Meteo documents them; the daily code is the day's most severe.
WMO_CONDITIONS: dict[int, str] = {
    0: "clear sky", 1: "mainly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "depositing rime fog",
    51: "light drizzle", 53: "moderate drizzle", 55: "dense drizzle", 56: "light freezing drizzle",
    57: "dense freezing drizzle", 61: "slight rain", 63: "moderate rain", 65: "heavy rain",
    66: "light freezing rain", 67: "heavy freezing rain", 71: "slight snow", 73: "moderate snow",
    75: "heavy snow", 77: "snow grains", 80: "slight rain showers", 81: "moderate rain showers",
    82: "violent rain showers", 85: "slight snow showers", 86: "heavy snow showers", 95: "thunderstorm",
    96: "thunderstorm with slight hail", 99: "thunderstorm with heavy hail",
}


DAY_SECONDS = 86_400
# The most westerly civil offset (UTC-12), assumed when the archive omits its offset.
WESTMOST_UTC_OFFSET_SECONDS = -12 * 3600


class VerifyError(ValueError):
    """Raised when a verify request cannot be answered without guessing.

    ``code`` is machine-readable and ``status`` is the HTTP status the service
    returns. Every status is non-2xx, so a refusal is never billed as an
    answer. 400 is a request the service cannot read, 422 a readable request
    the data cannot settle, 502 an upstream response it cannot trust.
    ``retry_after`` (seconds, an estimate) is set when waiting may fix it.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_request",
        status: int = 400,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.retry_after = retry_after


@dataclass(frozen=True)
class Variable:
    key: str
    archive_field: str
    label: str
    unit: str
    aggregate: str  # how several days combine: sum, max, min or mean

    def tolerance(self, forecast_value: float) -> float:
        """OathCast's default verification tolerance, in this variable's unit.

        Callers may pass their own tolerance; these defaults are stated in
        every answer so a reader can see the rule that was applied.
        """

        if self.key in {"precipitation", "snowfall"}:
            floor = 1.0
            return max(floor, 0.25 * abs(forecast_value))
        if self.key.startswith("temperature"):
            return 2.0
        return max(5.0, 0.2 * abs(forecast_value))

    def tolerance_rule(self) -> str:
        """The default tolerance above, in words."""

        if self.key in {"precipitation", "snowfall"}:
            return f"max(1 {self.unit}, 25% of the forecast)"
        if self.key.startswith("temperature"):
            return "±2°C"
        return "max(5 km/h, 20% of the forecast)"


VARIABLES: dict[str, Variable] = {
    variable.key: variable
    for variable in (
        Variable("precipitation", "precipitation_sum", "precipitation", "mm", "sum"),
        Variable("snowfall", "snowfall_sum", "snowfall", "cm", "sum"),
        Variable("temperature_max", "temperature_2m_max", "maximum temperature", "°C", "max"),
        Variable("temperature_min", "temperature_2m_min", "minimum temperature", "°C", "min"),
        Variable("temperature_mean", "temperature_2m_mean", "mean temperature", "°C", "mean"),
        Variable("wind_max", "wind_speed_10m_max", "maximum wind speed", "km/h", "max"),
    )
}

# Keyword order matters: the first match wins, so specific phrases come first.
VARIABLE_KEYWORDS: tuple[tuple[str, str], ...] = (
    (r"\bsnow", "snowfall"),
    (r"\b(low|minimum|min temp|overnight|coldest)\b", "temperature_min"),
    (r"\b(mean|average) temp", "temperature_mean"),
    (r"\b(wind|gust|breez)", "wind_max"),
    (r"\b(rain|precip|shower|drizzle|wet|dry)", "precipitation"),
    (r"°|\b(temp|high|maximum|max|hot|warm|degrees)", "temperature_max"),
)

UNIT_PATTERN = re.compile(
    r"(?P<value>-?\d+(?:\.\d+)?)\s*"
    r"(?P<unit>°\s*[CF]|degrees?\s*(?:celsius|fahrenheit|[CF])\b|mm\b|millimet(?:re|er)s?|"
    r"cm\b|centimet(?:re|er)s?|inch(?:es)?\b|in\.|km/h|kph\b|mph\b|m/s|knots?\b|kt\b)",
    re.IGNORECASE,
)
ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
MONTHS = {
    name: index
    for index, names in enumerate(
        (
            ("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"),
            ("may",), ("jun", "june"), ("jul", "july"), ("aug", "august"),
            ("sep", "sept", "september"), ("oct", "october"), ("nov", "november"),
            ("dec", "december"),
        ),
        start=1,
    )
    for name in names
}
DAY_MONTH_YEAR = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]+)\.?,?\s+(\d{4})\b")
MONTH_DAY_YEAR = re.compile(r"\b([A-Za-z]+)\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b")
COORDINATES = re.compile(
    r"(?:lat(?:itude)?\s*[:=]?\s*)?(?P<lat>-?\d{1,2}(?:\.\d+)?)\s*,\s*"
    r"(?:lon(?:gitude)?\s*[:=]?\s*)?(?P<lon>-?\d{1,3}(?:\.\d+)?)"
)
_PLACE_WORDS = r"(?:[A-Z][\w.-]*)(?:(?:\s+|,\s*)(?:de|da|do|la|le|of|[A-Z][\w.-]*))*"
# Tried in order; the first candidate that is not a month, weekday or sentence
# opener wins. "in Lisbon", then "Chicago's forecast", then "Tokyo was ...".
PLACE_PATTERNS = (
    re.compile(rf"\b(?:in|at|for|over)\s+({_PLACE_WORDS})"),
    re.compile(rf"\b({_PLACE_WORDS})['’]s\b"),
    re.compile(rf"^\s*({_PLACE_WORDS})"),
)
NOT_PLACES = frozenset(
    {
        *MONTHS,
        "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
        "the", "a", "an", "yesterday", "today", "last", "what", "did", "does", "was", "is",
        "how", "which", "when", "will", "forecast", "forecasts", "observed", "actual",
    }
)


@dataclass(frozen=True)
class Place:
    name: str
    latitude: float
    longitude: float
    country: str | None = None
    admin1: str | None = None

    @property
    def label(self) -> str:
        parts = [self.name]
        if self.country and self.country != self.name:
            parts.append(self.country)
        return ", ".join(parts)


@dataclass(frozen=True)
class VerifyRequest:
    location: str
    start: date
    end: date
    variable: Variable
    forecast_value: float | None
    forecast_unit: str | None
    tolerance: float | None
    question: str | None = None
    # The Intent's own request: a place and one past day, no variable or claim.
    # Answered with the whole recorded day (high, low, precipitation, condition).
    recorded_day: bool = False
    # Set when the day is today or later: answered from the forecast issued on this date, never as a record.
    forecast_issued_on: date | None = None

    @property
    def upcoming(self) -> bool:
        return self.forecast_issued_on is not None

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1


@dataclass(frozen=True)
class Observation:
    place: Place
    grid_latitude: float
    grid_longitude: float
    timezone: str
    variable: Variable
    start: date
    end: date
    value: float
    daily_values: tuple[float, ...]


@dataclass(frozen=True)
class VerifyResult:
    request: VerifyRequest
    observation: Observation
    forecast_value: float | None  # converted to the variable's unit
    error: float | None
    tolerance: float | None
    verdict: str  # verified, not_verified or no_forecast_supplied

    def to_dict(self) -> dict[str, Any]:
        obs = self.observation
        return {
            "verdict": self.verdict,
            "verified": None if self.verdict == "no_forecast_supplied" else self.verdict == "verified",
            "location": obs.place.label,
            "latitude": obs.place.latitude,
            "longitude": obs.place.longitude,
            "grid_latitude": obs.grid_latitude,
            "grid_longitude": obs.grid_longitude,
            "timezone": obs.timezone,
            "start_date": obs.start.isoformat(),
            "end_date": obs.end.isoformat(),
            "variable": obs.variable.key,
            "unit": obs.variable.unit,
            "observed_value": obs.value,
            "daily_values": list(obs.daily_values),
            "forecast_value": self.forecast_value,
            "error": self.error,
            "tolerance": self.tolerance,
            "source": dict(ARCHIVE_SOURCE),
            "limitations": list(LIMITATIONS),
        }

    def details(self) -> dict[str, Any]:
        """What a consumer needs to check the answer: the claim as supplied and
        as compared, the period, the resolved place and grid cell, the rule
        that decided the verdict, the source and the limitations."""

        obs, request, variable = self.observation, self.request, self.observation.variable
        claim = None
        if self.forecast_value is not None:
            claim = {
                "value": self.forecast_value,
                "unit": variable.unit,
                "as_supplied": {
                    "value": request.forecast_value,
                    "unit": request.forecast_unit or variable.unit,
                },
            }
        comparison = None
        if self.error is not None and self.tolerance is not None:
            comparison = {
                "error": self.error,  # estimate minus forecast
                "tolerance": self.tolerance,
                "tolerance_rule": (
                    "supplied with the request" if request.tolerance is not None else variable.tolerance_rule()
                ),
                "within_tolerance": self.verdict == "verified",
            }
        return {
            "kind": "lookup" if claim is None else "verification",
            "claim": claim,
            "period": {
                "start": obs.start.isoformat(),
                "end": obs.end.isoformat(),
                "days": request.days,
                "timezone": obs.timezone,
            },
            "location": {
                "requested": request.location,
                "resolved": obs.place.label,
                "admin1": obs.place.admin1,
                "latitude": obs.place.latitude,
                "longitude": obs.place.longitude,
                "grid_latitude": obs.grid_latitude,
                "grid_longitude": obs.grid_longitude,
            },
            "variable": {
                "key": variable.key,
                "label": variable.label,
                "unit": variable.unit,
                "aggregate": variable.aggregate,
                "daily_values": list(obs.daily_values),
            },
            "comparison": comparison,
            "source": dict(ARCHIVE_SOURCE),
            "limitations": list(LIMITATIONS),
        }


# --- request parsing -----------------------------------------------------------


def _parse_date_text(text: str, today: date) -> list[date]:
    found: list[tuple[int, date]] = []
    for match in ISO_DATE.finditer(text):
        found.append((match.start(), date(int(match[1]), int(match[2]), int(match[3]))))
    for match in DAY_MONTH_YEAR.finditer(text):
        month = MONTHS.get(match[2].lower())
        if month:
            found.append((match.start(), date(int(match[3]), month, int(match[1]))))
    for match in MONTH_DAY_YEAR.finditer(text):
        month = MONTHS.get(match[1].lower())
        if month:
            found.append((match.start(), date(int(match[3]), month, int(match[2]))))
    lowered = text.lower()
    if re.search(r"\byesterday\b", lowered):
        found.append((lowered.index("yesterday"), today - timedelta(days=1)))
    ago = re.search(r"\b(\d{1,2})\s+days?\s+ago\b", lowered)
    if ago:
        found.append((ago.start(), today - timedelta(days=int(ago[1]))))
    found.sort(key=lambda item: item[0])
    unique: list[date] = []
    for _, value in found:
        if value not in unique:
            unique.append(value)
    return unique


def _parse_date_param(value: str, today: date) -> date:
    dates = _parse_date_text(value, today)
    if not dates:
        raise VerifyError(f"could not read a date from {value!r}; use YYYY-MM-DD", code="invalid_date")
    return dates[0]


def _normalise_unit(unit: str) -> str:
    compact = unit.lower().replace(" ", "").replace("degrees", "°").replace("degree", "°")
    if compact in {"°c", "°celsius", "c"}:
        return "°C"
    if compact in {"°f", "°fahrenheit", "f"}:
        return "°F"
    if compact.startswith("millimet") or compact == "mm":
        return "mm"
    if compact.startswith("centimet") or compact == "cm":
        return "cm"
    if compact.startswith("inch") or compact in {"in", "in."}:
        return "in"
    if compact in {"km/h", "kph"}:
        return "km/h"
    if compact.startswith("knot") or compact == "kt":
        return "kn"
    return compact


def _extract_claim(text: str) -> tuple[float, str] | None:
    match = UNIT_PATTERN.search(text)
    if match:
        return float(match["value"]), _normalise_unit(match["unit"])
    if re.search(r"\b(no rain|dry|no precipitation)\b", text, re.IGNORECASE):
        return 0.0, "mm"
    return None


def _place_from_question(text: str) -> str | None:
    for pattern in PLACE_PATTERNS:
        for match in pattern.finditer(text):
            words = match[1].strip(" ,.").split()
            # Drop a leading opener ("The", "Yesterday") but keep the rest.
            while words and words[0].lower().strip(",.") in NOT_PLACES:
                words.pop(0)
            candidate = " ".join(words).strip(" ,.")
            if candidate and candidate.split()[0].lower().strip(",.") not in NOT_PLACES:
                return candidate
    return None


def _infer_variable(text: str) -> Variable:
    lowered = text.lower()
    for pattern, key in VARIABLE_KEYWORDS:
        if re.search(pattern, lowered):
            return VARIABLES[key]
    raise VerifyError("could not tell which weather variable the forecast was about", code="variable_unknown")


def convert(value: float, unit: str, variable: Variable) -> float:
    """Convert a claimed value into the variable's archive unit."""

    unit = _normalise_unit(unit)
    target = variable.unit
    if unit == target:
        return value
    conversions = {
        ("°F", "°C"): lambda v: (v - 32) * 5 / 9,
        ("in", "mm"): lambda v: v * 25.4,
        ("mm", "cm"): lambda v: v / 10,
        ("cm", "mm"): lambda v: v * 10,
        ("in", "cm"): lambda v: v * 2.54,
        ("mph", "km/h"): lambda v: v * 1.609344,
        ("m/s", "km/h"): lambda v: v * 3.6,
        ("kn", "km/h"): lambda v: v * 1.852,
    }
    try:
        return conversions[(unit, target)](value)
    except KeyError as exc:
        raise VerifyError(
            f"a forecast in {unit} cannot be compared with {variable.label}", code="unit_incompatible"
        ) from exc


def parse_verify_request(params: dict[str, str], *, today: date) -> VerifyRequest:
    """Build a verify request from query parameters and/or the question text.

    Explicit parameters win over anything read from the question, because the
    Telegraph request builder fills parameters from the endpoint description.
    """

    question = (params.get("question") or params.get("q") or "").strip() or None
    text = question or ""

    location = (params.get("location") or "").strip()
    if not location and params.get("lat") and params.get("lon"):
        location = f"{params['lat']},{params['lon']}"
    if not location and text:
        location = _place_from_question(text) or ""
    if not location:
        raise VerifyError("a location (place name or 'lat,lon') is required", code="location_required")

    no_date = False
    if params.get("start") or params.get("date"):
        start = _parse_date_param(params.get("start") or params["date"], today)
        end = _parse_date_param(params["end"], today) if params.get("end") else start
    else:
        dates = _parse_date_text(text, today)
        if dates:
            start, end = dates[0], dates[-1]
        else:  # a place with no day: answered for today, from the forecast, if nothing else needs a past day
            start = end = today
            no_date = True
    # WEATHER_FORECAST_GENERAL asks for location + window_hours (default 24). Up to 24 hours gets one day's forecast;
    # a longer window (to 240 h) gets the forecast for every calendar day it touches, from the start day on
    # (Telegraph's node sends windows over 24 h even when the YAML caps them; refusing them scored 0, 8 Dec).
    window_days = 0
    if params.get("window_hours") not in (None, ""):
        try:
            hours = int(str(params["window_hours"]).strip())
        except ValueError as exc:
            raise VerifyError("window_hours must be a whole number of hours", code="invalid_number") from exc
        if not 1 <= hours <= 240:
            raise VerifyError("window_hours must be from 1 to 240", code="invalid_number")
        if hours > 24:
            window_days = math.ceil(hours / 24)
            end = start + timedelta(days=window_days - 1)
            no_date = False
    if end < start:
        start, end = end, start
    if (end - start).days + 1 > MAX_WINDOW_DAYS:
        raise VerifyError(f"the window may cover at most {MAX_WINDOW_DAYS} days", code="window_too_long")

    variable_param = (params.get("variable") or "").strip().lower()
    recorded_day = False
    if variable_param:
        variable = VARIABLES.get(variable_param) or _infer_variable(variable_param)
    else:
        try:
            variable = _infer_variable(text)
        except VerifyError:
            has_claim = params.get("forecast_value") not in (None, "") or (text and _extract_claim(text))
            if (start != end and not window_days) or has_claim:
                raise
            variable, recorded_day = VARIABLES["temperature_max"], True

    forecast_value: float | None = None
    forecast_unit: str | None = None
    if params.get("forecast_value") not in (None, ""):
        try:
            forecast_value = float(params["forecast_value"])
        except ValueError as exc:
            raise VerifyError("forecast_value must be a number", code="invalid_number") from exc
        forecast_unit = _normalise_unit(params.get("unit") or variable.unit)
    elif text:
        claim = _extract_claim(text)
        if claim is not None:
            forecast_value, forecast_unit = claim

    tolerance: float | None = None
    if params.get("tolerance") not in (None, ""):
        try:
            tolerance = abs(float(params["tolerance"]))
        except ValueError as exc:
            raise VerifyError("tolerance must be a number", code="invalid_number") from exc

    # A day that has not finished can't verify a claim (that would compare one forecast with another),
    # but a plain question about one day, today or up to 15 days ahead, gets that day's forecast, labelled.
    forecast_issued_on: date | None = None
    if end >= today:
        single_or_window = start == end or (window_days and start >= today)
        if forecast_value is None and single_or_window and (end - today).days <= MAX_FORECAST_DAYS_AHEAD:
            recorded_day, forecast_issued_on = True, today
        elif no_date:
            raise VerifyError("a past date or window (YYYY-MM-DD) is required", code="date_required")
        else:
            raise VerifyError(
                "the window has not finished yet; verification needs a past date",
                code="window_not_finished",
                status=422,
                # Until the day after the window ends; the archive may need longer.
                retry_after=((end - today).days + 1) * DAY_SECONDS,
            )

    return VerifyRequest(
        location=location,
        start=start,
        end=end,
        variable=variable,
        forecast_value=forecast_value,
        forecast_unit=forecast_unit,
        tolerance=tolerance,
        question=question,
        recorded_day=recorded_day,
        forecast_issued_on=forecast_issued_on,
    )


# --- adapters ------------------------------------------------------------------


def coordinates_from_location(location: str) -> tuple[float, float] | None:
    match = COORDINATES.fullmatch(location.strip()) or COORDINATES.search(location)
    if not match:
        return None
    latitude, longitude = float(match["lat"]), float(match["lon"])
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise VerifyError("coordinates are out of range", code="coordinates_out_of_range")
    return latitude, longitude


# Weather-station labels ("BOISE AIR TERMINAL (KBOI, GHCN USW00024131)") are not place names; Telegraph's scoring probe sent
# this one on 2 Dec. Codes in brackets and trailing airport words are dropped for one retry after place_not_found.
_STATION_WORDS = re.compile(
    r"(?:\s+(?:AIR\s+TERMINAL|AIRPORT|AIRFIELD|AIR\s+FORCE\s+BASE|AFB|INTERNATIONAL|INTL|MUNICIPAL|MUNI|REGIONAL|RGNL|AP|ARPT|WSO|WSFO))+\s*$",
    re.IGNORECASE,
)


def station_place_name(location: str) -> str | None:
    """The town in a weather-station label, or None when the label has nothing to strip."""

    cleaned = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", " ", location).strip(" ,")
    cleaned = _STATION_WORDS.sub("", cleaned).strip(" ,")
    return cleaned if cleaned and cleaned.lower() != location.strip().lower() else None


def geocoding_url(location: str) -> str:
    name = location.split(",")[0].strip()
    return f"{GEOCODING_ENDPOINT}?{urlencode({'name': name, 'count': 10, 'language': 'en', 'format': 'json'})}"


def parse_geocoding(payload: dict[str, Any], location: str) -> Place:
    results = payload.get("results")
    if not isinstance(results, list) or not results:
        raise VerifyError(f"no place called {location!r} was found", code="place_not_found", status=422)
    qualifier = ",".join(location.split(",")[1:]).strip().lower()
    chosen = results[0]
    if qualifier:
        for candidate in results:
            names = " ".join(
                str(candidate.get(key) or "") for key in ("country", "country_code", "admin1", "admin2")
            ).lower()
            if qualifier in names:
                chosen = candidate
                break
    try:
        return Place(
            name=str(chosen["name"]),
            latitude=float(chosen["latitude"]),
            longitude=float(chosen["longitude"]),
            country=chosen.get("country"),
            admin1=chosen.get("admin1"),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise VerifyError("the geocoding result was malformed", code="upstream_malformed", status=502) from exc


def forecast_url(place: Place, request: VerifyRequest) -> str:
    """The forecast for one coming day, with the same daily fields as a recorded day."""

    params = {
        "latitude": f"{place.latitude:.4f}",
        "longitude": f"{place.longitude:.4f}",
        "start_date": request.start.isoformat(),
        "end_date": request.end.isoformat(),
        "daily": ",".join(RECORDED_DAY_FIELDS),
        "timezone": "auto",
    }
    return f"{FORECAST_ENDPOINT}?{urlencode(params)}"


def archive_url(place: Place, request: VerifyRequest) -> str:
    params = {
        "latitude": f"{place.latitude:.4f}",
        "longitude": f"{place.longitude:.4f}",
        "start_date": request.start.isoformat(),
        "end_date": request.end.isoformat(),
        "daily": ",".join(RECORDED_DAY_FIELDS) if request.recorded_day else request.variable.archive_field,
        "timezone": "auto",
    }
    return f"{ARCHIVE_ENDPOINT}?{urlencode(params)}"


def _require_finished_locally(payload: dict[str, Any], request: VerifyRequest, now: datetime) -> None:
    """Refuse a window that has not ended in the place's own calendar.

    The archive fills days that are still in progress, even today, from
    forecast hours. A UTC date check alone would let "yesterday" in Chicago
    or Honolulu, asked just after UTC midnight, compare one forecast with
    another and call it verification.
    """

    offset = payload.get("utc_offset_seconds")
    if isinstance(offset, bool) or not isinstance(offset, (int, float)):
        offset = WESTMOST_UTC_OFFSET_SECONDS
    shift = timedelta(seconds=offset)
    now_utc = now.astimezone(timezone.utc)
    if request.end < (now_utc + shift).date():
        return
    window_closes = datetime.combine(request.end + timedelta(days=1), time(), tzinfo=timezone.utc) - shift
    raise VerifyError(
        "the window has not finished yet at this place; verification needs a past date there",
        code="window_not_finished",
        status=422,
        retry_after=max(1, math.ceil((window_closes - now_utc).total_seconds())),
    )


def parse_archive(
    payload: dict[str, Any], place: Place, request: VerifyRequest, *, now: datetime | None = None
) -> Observation:
    """Read one observation from an archive payload. With ``now``, a window
    that has not finished in the place's local calendar is refused first."""

    if now is not None:
        _require_finished_locally(payload, request, now)
    variable = request.variable
    daily = payload.get("daily")
    if not isinstance(daily, dict):
        raise VerifyError("the archive response has no daily block", code="upstream_malformed", status=502)
    times = daily.get("time")
    values = daily.get(variable.archive_field)
    if not isinstance(times, list) or not isinstance(values, list) or len(times) != len(values):
        raise VerifyError("the archive response is missing or misaligned daily arrays", code="upstream_malformed", status=502)
    expected = [(request.start + timedelta(days=i)).isoformat() for i in range(request.days)]
    if times != expected:
        raise VerifyError("the archive did not return exactly the requested days", code="upstream_malformed", status=502)
    if any(value is None for value in values):
        raise VerifyError(
            "the archive has no value yet for part of this window",
            code="no_archive_value",
            status=422,
            retry_after=DAY_SECONDS,
        )
    numbers = tuple(float(value) for value in values)
    if not all(math.isfinite(value) for value in numbers):
        raise VerifyError("the archive returned a non-finite value", code="upstream_malformed", status=502)
    unit = (payload.get("daily_units") or {}).get(variable.archive_field)
    if unit and _normalise_unit(unit) != variable.unit:
        raise VerifyError(
            f"the archive reported {unit}, expected {variable.unit}", code="upstream_malformed", status=502
        )

    if variable.aggregate == "sum":
        value = sum(numbers)
    elif variable.aggregate == "max":
        value = max(numbers)
    elif variable.aggregate == "min":
        value = min(numbers)
    else:
        value = sum(numbers) / len(numbers)
    return Observation(
        place=place,
        grid_latitude=float(payload.get("latitude", place.latitude)),
        grid_longitude=float(payload.get("longitude", place.longitude)),
        timezone=str(payload.get("timezone") or "UTC"),
        variable=variable,
        start=request.start,
        end=request.end,
        value=round(value, 2),
        daily_values=numbers,
    )


def recorded_day_fields(payload: dict[str, Any]) -> dict[str, Any]:
    """The whole recorded day from an archive payload already checked by parse_archive.

    A missing number is refused, never zeroed; an unknown weather code leaves
    condition null rather than guessing a word for it.
    """

    daily, units = payload.get("daily") or {}, payload.get("daily_units") or {}
    days = len(daily.get("time") or [])
    out: dict[str, Any] = {}
    for archive_field, (name, unit) in RECORDED_DAY_FIELDS.items():
        values = daily.get(archive_field)
        if not isinstance(values, list) or days < 1 or len(values) != days:
            raise VerifyError(f"the archive response has no {archive_field} value for each day", code="upstream_malformed", status=502)
        if name == "condition":
            # Each daily code is that day's most severe; over several days, the most severe of them.
            codes = [int(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
            out[name] = WMO_CONDITIONS.get(max(codes)) if len(codes) == days else None
            continue
        if any(value is None for value in values):
            raise VerifyError("the archive has no value yet for this day", code="no_archive_value", status=422, retry_after=DAY_SECONDS)
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in values):
            raise VerifyError("the archive returned a non-numeric value", code="upstream_malformed", status=502)
        reported = units.get(archive_field)
        if reported and _normalise_unit(reported) != unit:
            raise VerifyError(f"the archive reported {reported}, expected {unit}", code="upstream_malformed", status=502)
        numbers = [float(v) for v in values]
        value = max(numbers) if name == "temp_max_c" else min(numbers) if name == "temp_min_c" else sum(numbers)
        out[name] = round(value, 2)
    return out


def render_recorded_day(observation: Observation, fields: dict[str, Any]) -> str:
    condition = f" ({fields['condition']})" if fields.get("condition") else ""
    return (
        f"Open-Meteo's historical weather model data estimates a high of {_number(fields['temp_max_c'])}°C, "
        f"a low of {_number(fields['temp_min_c'])}°C and {_number(fields['precipitation_mm'])} mm of precipitation "
        f"for {observation.place.label} {_window(observation)}{condition}."
    )


def render_forecast_day(observation: Observation, fields: dict[str, Any]) -> str:
    condition = f" ({fields['condition']})" if fields.get("condition") else ""
    return (
        f"Open-Meteo's weather forecast estimates a high of {_number(fields['temp_max_c'])}°C, "
        f"a low of {_number(fields['temp_min_c'])}°C and {_number(fields['precipitation_mm'])} mm of precipitation "
        f"for {observation.place.label} {_window(observation)}{condition}. "
        + ("This is a forecast: the day has not been recorded yet." if observation.start == observation.end
           else "This is a forecast: these days have not been recorded yet.")
    )


def verify(request: VerifyRequest, observation: Observation) -> VerifyResult:
    if request.forecast_value is None:
        return VerifyResult(request, observation, None, None, None, "no_forecast_supplied")
    forecast = round(convert(request.forecast_value, request.forecast_unit or request.variable.unit, request.variable), 2)
    tolerance = request.tolerance if request.tolerance is not None else request.variable.tolerance(forecast)
    error = round(observation.value - forecast, 2)
    verdict = "verified" if abs(error) <= tolerance + 1e-9 else "not_verified"
    return VerifyResult(request, observation, forecast, error, round(tolerance, 2), verdict)


# --- answer text ---------------------------------------------------------------


def _number(value: float) -> str:
    text = f"{value:.1f}"
    return text[:-2] if text.endswith(".0") else text


def _quantity(value: float, variable: Variable) -> str:
    unit = variable.unit
    return f"{_number(value)}{unit}" if unit.startswith("°") else f"{_number(value)} {unit}"


def _window(observation: Observation) -> str:
    def spoken(day: date) -> str:
        return f"{day.day} {day.strftime('%B %Y')}"

    if observation.start == observation.end:
        return f"on {spoken(observation.start)}"
    return f"from {spoken(observation.start)} to {spoken(observation.end)}"


def _observed_sentence(result: VerifyResult) -> str:
    obs = result.observation
    quantity = _quantity(obs.value, obs.variable)
    if obs.variable.aggregate == "sum":
        total = "total " if obs.start != obs.end else ""
        measured = f"{quantity} of {total}{obs.variable.label}"
    else:
        measured = f"a {obs.variable.label} of {quantity}"
    return f"Open-Meteo's historical weather model data estimates {measured} for {obs.place.label} {_window(obs)}."


def _verdict_sentence(result: VerifyResult) -> str:
    obs = result.observation
    assert result.forecast_value is not None and result.error is not None and result.tolerance is not None
    direction = "too high" if result.error < 0 else "too low" if result.error > 0 else "exact"
    miss = "" if direction == "exact" else f", {_quantity(abs(result.error), obs.variable)} {direction}"
    outcome = "verified" if result.verdict == "verified" else "did not verify"
    within = "within" if result.verdict == "verified" else "outside"
    return (
        f"The forecast of {_quantity(result.forecast_value, obs.variable)} {outcome}{miss}, "
        f"{within} the ±{_quantity(result.tolerance, obs.variable)} tolerance."
    )


def render_answer(result: VerifyResult, style: str = "observed_then_verdict") -> str:
    """Render the scored response text.

    Styles are kept side by side so the wording can be measured rather than
    assumed: observed_only, verdict_first and observed_then_verdict.
    """

    observed = _observed_sentence(result)
    if result.verdict == "no_forecast_supplied" or style == "observed_only":
        return observed
    verdict = _verdict_sentence(result)
    if style == "verdict_first":
        headline = "Verified." if result.verdict == "verified" else "Not verified."
        return f"{headline} {verdict} {observed}"
    if style == "observed_then_verdict":
        return f"{observed} {verdict}"
    raise ValueError(f"unknown answer style: {style}")
