"""Viajes de Capital Bikeshare (bronze) → validación → recuentos por estación y hora (silver).

Fuente: ficheros mensuales `YYYYMM-capitalbikeshare-tripdata.zip` de
https://capitalbikeshare.com/system-data (Capital Bikeshare Data License Agreement).
Cada fila es un viaje con hora de inicio/fin y estación de origen/destino.

Reglas:
  * Un viaje sin ninguna estación (e-bike aparcada fuera de estación) no es un error:
    queda **fuera de alcance** del modelo por estación y no cuenta en `error_rate`.
  * Un viaje con una sola estación sí cuenta (como salida o como llegada).
  * Errores → cuarentena con motivo: fecha inválida, fin antes del inicio,
    duración < 1 min (anclaje fallido) o > 24 h, `ride_id` duplicado.
"""
from __future__ import annotations

import io
import logging
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from ..errors import DataContractError

logger = logging.getLogger("bikedemand.trips")

REQUIRED_TRIP_COLUMNS = [
    "ride_id", "started_at", "ended_at", "start_station_name", "start_station_id",
    "end_station_name", "end_station_id", "start_lat", "start_lng", "end_lat", "end_lng",
]
MIN_DURATION_S, MAX_DURATION_S = 60, 24 * 3600


def _read_csv(buffer, name: str) -> pd.DataFrame:
    try:
        frame = pd.read_csv(buffer, low_memory=False, dtype={"start_station_id": str, "end_station_id": str})
    except (pd.errors.ParserError, pd.errors.EmptyDataError, UnicodeDecodeError) as exc:
        raise DataContractError(f"No se pudo leer {name}: {exc}") from exc
    missing = [c for c in REQUIRED_TRIP_COLUMNS if c not in frame.columns]
    if missing:
        raise DataContractError(f"{name}: faltan columnas {missing}")
    return frame[REQUIRED_TRIP_COLUMNS]


def load_trip_files(trips_dir: Path) -> pd.DataFrame:
    """Lee todos los `*.zip` / `*.csv` de viajes de la carpeta (bronze, nunca se modifican)."""
    files = sorted([*trips_dir.glob("*.zip"), *trips_dir.glob("*.csv")]) if trips_dir.exists() else []
    if not files:
        raise DataContractError(
            f"No hay ficheros de viajes en {trips_dir}. Ejecuta: python -m bikedemand fetch-trips --month YYYYMM")
    frames = []
    for f in files:
        if f.suffix == ".zip":
            with zipfile.ZipFile(f) as zf:
                names = [n for n in zf.namelist() if n.endswith(".csv") and not n.startswith("__MACOSX")]
                if not names:
                    raise DataContractError(f"{f.name} no contiene ningún CSV")
                for n in names:
                    frames.append(_read_csv(io.BytesIO(zf.read(n)), f"{f.name}:{n}"))
        else:
            frames.append(_read_csv(f, f.name))
        logger.info("trips_file_loaded file=%s", f.name)
    trips = pd.concat(frames, ignore_index=True)
    logger.info("trips_loaded files=%d rows=%d", len(files), len(trips))
    return trips


def _clean_id(series: pd.Series) -> pd.Series:
    """'31201.0' / '31201' / NaN → '31201' / NaN (los ids de viajes = short_name de GBFS)."""
    s = series.astype("string").str.strip().str.replace(r"\.0$", "", regex=True)
    return s.where(s.notna() & (s != "") & (s.str.lower() != "nan"))


@dataclass
class TripQuality:
    clean: pd.DataFrame
    rejected: pd.DataFrame
    report: dict


def validate_trips(trips: pd.DataFrame) -> TripQuality:
    work = trips.copy()
    work["start_station_id"] = _clean_id(work["start_station_id"])
    work["end_station_id"] = _clean_id(work["end_station_id"])
    work["started_at"] = pd.to_datetime(work["started_at"], errors="coerce", format="mixed")
    work["ended_at"] = pd.to_datetime(work["ended_at"], errors="coerce", format="mixed")

    reasons = pd.Series("", index=work.index, dtype=object)

    def flag(mask, reason):
        reasons[mask & (reasons == "")] = reason

    flag(work["started_at"].isna() | work["ended_at"].isna(), "fecha_invalida")
    dur = (work["ended_at"] - work["started_at"]).dt.total_seconds()
    flag(dur < 0, "fin_antes_de_inicio")
    flag(dur.between(0, MIN_DURATION_S, inclusive="left"), "duracion_menor_1_min")
    flag(dur > MAX_DURATION_S, "duracion_mayor_24_h")
    flag(work["ride_id"].duplicated(keep="first"), "ride_id_duplicado")

    rejected_mask = reasons != ""
    out_of_scope = ~rejected_mask & work["start_station_id"].isna() & work["end_station_id"].isna()
    clean = work.loc[~rejected_mask & ~out_of_scope].copy()
    rejected = trips.loc[rejected_mask].copy()
    rejected["reject_reason"] = reasons[rejected_mask]

    rows_in = len(trips)
    report = {
        "rows_in": rows_in,
        "rows_clean": int(len(clean)),
        "rows_rejected": int(rejected_mask.sum()),
        "rows_out_of_scope_dockless": int(out_of_scope.sum()),
        "error_rate": round(float(rejected_mask.sum()) / rows_in, 4) if rows_in else 0.0,
        "reject_reasons": rejected["reject_reason"].value_counts().to_dict(),
        "date_min": str(clean["started_at"].min()) if len(clean) else None,
        "date_max": str(clean["started_at"].max()) if len(clean) else None,
    }
    logger.info("trips_quality rows_in=%d clean=%d rejected=%d out_of_scope=%d error_rate=%.4f",
                rows_in, report["rows_clean"], report["rows_rejected"], report["rows_out_of_scope_dockless"],
                report["error_rate"])
    return TripQuality(clean=clean, rejected=rejected, report=report)


def station_hour_counts(clean: pd.DataFrame) -> pd.DataFrame:
    """Salidas y llegadas por (estación, hora). Formato largo, solo horas con actividad."""
    dep = (clean.dropna(subset=["start_station_id"])
           .assign(ts=lambda d: d["started_at"].dt.floor("h"))
           .groupby(["start_station_id", "ts"]).size().rename("departures"))
    dep.index = dep.index.set_names(["station_id", "ts"])
    arr = (clean.dropna(subset=["end_station_id"])
           .assign(ts=lambda d: d["ended_at"].dt.floor("h"))
           .groupby(["end_station_id", "ts"]).size().rename("arrivals"))
    arr.index = arr.index.set_names(["station_id", "ts"])
    counts = pd.concat([dep, arr], axis=1).fillna(0).astype(int).reset_index()
    counts["station_id"] = counts["station_id"].astype(str)
    return counts.sort_values(["station_id", "ts"]).reset_index(drop=True)


def station_catalog(clean: pd.DataFrame) -> pd.DataFrame:
    """Catálogo de estaciones visto en los viajes: nombre, coordenadas medianas y volumen."""
    starts = clean.dropna(subset=["start_station_id"]).rename(columns={
        "start_station_id": "station_id", "start_station_name": "name", "start_lat": "lat", "start_lng": "lon"})
    ends = clean.dropna(subset=["end_station_id"]).rename(columns={
        "end_station_id": "station_id", "end_station_name": "name", "end_lat": "lat", "end_lng": "lon"})
    both = pd.concat([starts[["station_id", "name", "lat", "lon"]], ends[["station_id", "name", "lat", "lon"]]])
    cat = both.groupby("station_id").agg(
        name=("name", lambda s: s.mode().iat[0] if not s.mode().empty else ""),
        lat=("lat", "median"), lon=("lon", "median"), n_trips=("name", "size")).reset_index()
    cat["station_id"] = cat["station_id"].astype(str)
    return cat.sort_values("n_trips", ascending=False).reset_index(drop=True)
