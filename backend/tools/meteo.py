from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from schemas import WeatherWindow
from tools.cache import get_cached, set_cached
from tools.http_utils import parse_json_response


OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
RAIN_ALERT_THRESHOLD = 60.0


def _as_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _rain_surge_enabled(weather_override: dict[str, Any] | None) -> bool:
    if weather_override is None:
        return False
    return (
        weather_override.get("rain_surge") is True
        or weather_override.get("type") == "rain_surge"
    )


async def get_weather_window(
    lat: float,
    lon: float,
    start_iso: str,
    end_iso: str,
    weather_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    start = _as_utc(start_iso)
    end = _as_utc(end_iso)
    if end <= start:
        raise ValueError("end_iso must be later than start_iso.")

    cache_key = (
        "weather",
        round(lat, 3),
        round(lon, 3),
        start.isoformat(),
        end.isoformat(),
        _rain_surge_enabled(weather_override),
    )
    cached = get_cached(cache_key)
    if cached is not None:
        return cached

    params = {
        "latitude": lat,
        "longitude": lon,
        "minutely_15": "precipitation_probability,precipitation",
        "hourly": "precipitation_probability,precipitation",
        "start_date": start.date().isoformat(),
        "end_date": end.date().isoformat(),
        "timezone": "UTC",
    }
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.get(OPEN_METEO_URL, params=params)
        forecast = parse_json_response(response, "Open-Meteo")

    if not isinstance(forecast, dict):
        raise RuntimeError("Open-Meteo returned an invalid forecast payload.")

    records: dict[datetime, dict[str, float]] = {}
    for resolution in ("minutely_15", "hourly"):
        series = forecast.get(resolution, {})
        times = series.get("time", [])
        probabilities = series.get("precipitation_probability", [])
        amounts = series.get("precipitation", [])
        for index, timestamp in enumerate(times):
            point_time = _as_utc(timestamp)
            if not start <= point_time < end:
                continue
            record = records.setdefault(
                point_time,
                {"precipitation_probability": 0.0, "precipitation_mm": 0.0},
            )
            if index < len(probabilities) and probabilities[index] is not None:
                record["precipitation_probability"] = max(
                    record["precipitation_probability"],
                    float(probabilities[index]),
                )
            if index < len(amounts) and amounts[index] is not None:
                record["precipitation_mm"] = max(
                    record["precipitation_mm"],
                    float(amounts[index]),
                )

    if _rain_surge_enabled(weather_override):
        if not records:
            records[start] = {
                "precipitation_probability": 100.0,
                "precipitation_mm": 0.0,
            }
        else:
            for record in records.values():
                record["precipitation_probability"] = 100.0

    if not records:
        raise RuntimeError("No precipitation forecast is available for this window.")

    ordered_times = sorted(records)
    windows: list[WeatherWindow] = []
    for index, point_time in enumerate(ordered_times):
        next_time = (
            ordered_times[index + 1]
            if index + 1 < len(ordered_times)
            else min(point_time + timedelta(minutes=15), end)
        )
        if next_time <= point_time:
            continue
        windows.append(
            WeatherWindow(
                start_iso=point_time,
                end_iso=next_time,
                **records[point_time],
            )
        )

    max_probability = max(
        (window.precipitation_probability for window in windows),
        default=0.0,
    )
    rain_alert = max_probability >= RAIN_ALERT_THRESHOLD
    advisory = (
        "High precipitation is forecast during this window."
        if rain_alert
        else "No significant precipitation is forecast during this window."
    )
    result = {
        "max_precipitation_probability": max_probability,
        "rain_alert": rain_alert,
        "windows": windows,
        "advisory": advisory,
    }
    set_cached(cache_key, result)
    return result
