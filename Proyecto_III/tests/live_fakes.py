"""Datos y bordes falsos para los tests del Proyecto III (sin red)."""
from __future__ import annotations

import numpy as np
import pandas as pd

from bikedemand.integrations.open_data_client import APIResult

STATIONS = [(f"31{100 + i}", f"Station {i}", 38.88 + 0.004 * i, -77.04 + 0.003 * (i % 4)) for i in range(12)]


def make_trips(days: int = 14, start: str = "2025-10-01", seed: int = 0) -> pd.DataFrame:
    """Viajes con el esquema real (202510-capitalbikeshare-tripdata.csv) y un patrón aprendible:
    las estaciones pares son "residenciales" (salen por la mañana) y las impares "de oficinas"."""
    rng = np.random.default_rng(seed)
    rows, rid = [], 0
    for d in pd.date_range(start, periods=days, freq="D"):
        workday = d.dayofweek < 5
        for hr in range(24):
            for i, (sid, name, lat, lon) in enumerate(STATIONS):
                morning = 8 <= hr <= 9 and workday
                evening = 17 <= hr <= 18 and workday
                base = 0.3 + (4 if (morning and i % 2 == 0) or (evening and i % 2 == 1) else 0) + (0.8 if 10 <= hr <= 20 else 0)
                for _ in range(rng.poisson(base)):
                    j = int(rng.integers(len(STATIONS)))
                    s2, n2, lat2, lon2 = STATIONS[j]
                    t0 = d + pd.Timedelta(hours=hr, minutes=int(rng.integers(60)))
                    rid += 1
                    rows.append({"ride_id": f"R{rid}", "rideable_type": "classic_bike",
                                 "started_at": t0.strftime("%Y-%m-%d %H:%M:%S.000"),
                                 "ended_at": (t0 + pd.Timedelta(minutes=12)).strftime("%Y-%m-%d %H:%M:%S.000"),
                                 "start_station_name": name, "start_station_id": float(sid),
                                 "end_station_name": n2, "end_station_id": float(s2),
                                 "start_lat": lat, "start_lng": lon, "end_lat": lat2, "end_lng": lon2,
                                 "member_casual": "member"})
    trips = pd.DataFrame(rows)
    # Ruido realista: e-bike fuera de estación, anclaje fallido (< 1 min) y viaje de > 24 h
    extra = trips.iloc[:3].copy()
    extra["ride_id"] = ["X1", "X2", "X3"]
    extra.loc[extra.index[0], ["start_station_id", "end_station_id", "start_station_name", "end_station_name"]] = [np.nan, np.nan, None, None]
    extra.loc[extra.index[1], "ended_at"] = extra.loc[extra.index[1], "started_at"]
    extra.loc[extra.index[2], "ended_at"] = "2025-12-31 00:00:00.000"
    return pd.concat([trips, extra], ignore_index=True)


def weather_payload(times) -> dict:
    h = np.array([t.hour for t in times])
    n = len(times)
    return {"time": [t.strftime("%Y-%m-%dT%H:%M") for t in times],
            "temperature_2m": list(14 + 6 * np.sin((h - 9) / 24 * 2 * np.pi)),
            "apparent_temperature": list(13 + 6 * np.sin((h - 9) / 24 * 2 * np.pi)),
            "relative_humidity_2m": [65] * n, "wind_speed_10m": [10] * n,
            "weather_code": [0] * (n - 4) + [61] * 4 if n > 4 else [0] * n}


def fake_weather_history(lat, lon, start, end, tz, timeout=60.0):
    times = pd.date_range(start, pd.Timestamp(end) + pd.Timedelta(days=1), freq="h", inclusive="left")
    return APIResult("open-meteo-archive", weather_payload(times))


def fake_weather_forecast(lat, lon, hours, tz, timeout=15.0):
    times = pd.date_range("2026-12-08 03:00", periods=hours, freq="h")
    return APIResult("open-meteo", weather_payload(times))


def fake_holidays(country, year, subdivision=None, timeout=15.0):
    return APIResult("nager.date", {"holidays": [{"date": "2025-10-13", "name": "Columbus Day"}]})


def live_stations(bikes=None) -> list[dict]:
    out = []
    for i, (sid, name, lat, lon) in enumerate(STATIONS):
        cap = 15
        b = bikes[i] if bikes is not None else (1 if i % 2 == 0 else 14)  # residenciales casi vacías, oficinas casi llenas
        out.append({"station_id": f"uuid-{i}", "short_name": sid, "name": name, "lat": lat, "lon": lon,
                    "capacity": cap, "region_id": "42", "region": "Washington, DC", "bikes": b, "ebikes": 0,
                    "docks": cap - b, "is_renting": True, "is_returning": True, "is_installed": True,
                    "last_reported": 1765180800})
    out.append({**out[0], "station_id": "uuid-new", "short_name": "39999", "name": "Estación nueva",
                "lat": 38.95, "lon": -77.0, "bikes": 5, "docks": 10})  # sin histórico
    return out


def fake_gbfs(url, timeout=15.0, stations=None):
    return APIResult("gbfs", {"stations": stations or live_stations(), "fetched_at": "2026-12-08T08:00:00+00:00"})
