"""Features del modelo por estación (gold) — funciones puras.

Unidad de observación: (estación, hora). Objetivos: `departures` (bicis que salen) y
`arrivals` (bicis que llegan). Con los dos se simula el stock de cada estación.

Variables de entrada:
  * calendario: hora, día de la semana, laborable, festivo
  * tiempo (Open-Meteo): temperatura, sensación, humedad, viento, categoría de tiempo
  * estación: lat/lon y su **perfil histórico** (media de salidas/llegadas de esa estación
    a esa hora en ese tipo de día). El perfil se calcula SOLO con el periodo de entrenamiento
    para no filtrar información del test.
"""
from __future__ import annotations

from datetime import date

import pandas as pd

from .features import wmo_to_weathersit

WEATHER_COLS = ["temp_c", "feels_like_c", "humidity_pct", "wind_kmh", "weathersit"]
CALENDAR_COLS = ["hr", "weekday", "workingday", "holiday"]
PROFILE_COLS = ["prof_dep", "prof_arr", "st_dep_mean", "st_arr_mean"]
STATION_FEATURES = CALENDAR_COLS + WEATHER_COLS + ["lat", "lon"] + PROFILE_COLS
TARGETS = ("departures", "arrivals")


def weather_frame(api_data: dict) -> pd.DataFrame:
    """Respuesta horaria de Open-Meteo (previsión o histórico) → columnas del modelo."""
    w = pd.DataFrame(api_data)
    return pd.DataFrame({
        "ts": pd.to_datetime(w["time"]),
        "temp_c": w["temperature_2m"].astype(float),
        "feels_like_c": w["apparent_temperature"].astype(float),
        "humidity_pct": w["relative_humidity_2m"].astype(float),
        "wind_kmh": w["wind_speed_10m"].astype(float),
        "weathersit": w["weather_code"].map(wmo_to_weathersit).astype(int),
    })


def add_calendar(frame: pd.DataFrame, holidays: set[date]) -> pd.DataFrame:
    ts = pd.to_datetime(frame["ts"])
    out = frame.copy()
    out["hr"] = ts.dt.hour
    out["weekday"] = ts.dt.dayofweek  # 0 = lunes … 6 = domingo
    out["holiday"] = ts.dt.date.map(lambda d: int(d in holidays))
    out["workingday"] = ((out["weekday"] < 5) & (out["holiday"] == 0)).astype(int)
    return out


def build_grid(counts: pd.DataFrame, catalog: pd.DataFrame, min_trips: int = 30) -> pd.DataFrame:
    """Rejilla completa estación × hora (las horas sin viajes cuentan como 0)."""
    active = catalog.loc[catalog["n_trips"] >= min_trips, ["station_id", "lat", "lon"]]
    # Días incompletos en los bordes (p. ej. el fichero de octubre trae viajes que empezaron
    # la noche del 30/09): con menos del 25 % del volumen mediano, se descartan para no
    # meter "días vacíos" falsos en los perfiles.
    daily = counts.groupby(counts["ts"].dt.floor("D"))["departures"].sum()
    full_days = daily[daily >= 0.25 * daily.median()].index
    if len(full_days) == 0:
        raise ValueError("No hay ningún día con volumen completo en los viajes")
    counts = counts[counts["ts"].dt.floor("D").isin(full_days)]
    hours = pd.date_range(full_days.min(), full_days.max() + pd.Timedelta(days=1), freq="h", inclusive="left")
    hours = hours[hours.floor("D").isin(full_days)]
    grid = active.merge(pd.DataFrame({"ts": hours}), how="cross")
    grid = grid.merge(counts, on=["station_id", "ts"], how="left")
    grid[list(TARGETS)] = grid[list(TARGETS)].fillna(0).astype(int)
    return grid


def _daytype(frame: pd.DataFrame) -> pd.Series:
    return (frame["workingday"] == 0).astype(int)  # 0 laborable · 1 fin de semana o festivo


def compute_profiles(train: pd.DataFrame) -> dict:
    """Perfil por estación (hora × tipo de día) y medias, calculados sobre el train."""
    t = train.assign(daytype=_daytype(train))
    prof = (t.groupby(["station_id", "hr", "daytype"])[list(TARGETS)].mean()
            .rename(columns={"departures": "prof_dep", "arrivals": "prof_arr"}).reset_index())
    station_means = (t.groupby("station_id")[list(TARGETS)].mean()
                     .rename(columns={"departures": "st_dep_mean", "arrivals": "st_arr_mean"}).reset_index())
    global_prof = (t.groupby(["hr", "daytype"])[list(TARGETS)].mean()
                   .rename(columns={"departures": "prof_dep", "arrivals": "prof_arr"}).reset_index())
    return {"station": prof, "means": station_means, "global": global_prof}


def apply_profiles(frame: pd.DataFrame, profiles: dict) -> pd.DataFrame:
    """Añade las columnas de perfil. Estación sin histórico → perfil medio del sistema."""
    f = frame.assign(daytype=_daytype(frame))
    f = f.merge(profiles["station"], on=["station_id", "hr", "daytype"], how="left")
    f = f.merge(profiles["means"], on="station_id", how="left")
    g = profiles["global"].rename(columns={"prof_dep": "g_dep", "prof_arr": "g_arr"})
    f = f.merge(g, on=["hr", "daytype"], how="left")
    f["has_history"] = f["st_dep_mean"].notna()
    f["prof_dep"] = f["prof_dep"].fillna(f["g_dep"])
    f["prof_arr"] = f["prof_arr"].fillna(f["g_arr"])
    f["st_dep_mean"] = f["st_dep_mean"].fillna(profiles["global"]["prof_dep"].mean())
    f["st_arr_mean"] = f["st_arr_mean"].fillna(profiles["global"]["prof_arr"].mean())
    return f.drop(columns=["g_dep", "g_arr", "daytype"])
