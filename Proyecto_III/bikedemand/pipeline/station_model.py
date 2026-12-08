"""Modelo por estación: dos regresores (salidas y llegadas por estación y hora).

HistGradientBoostingRegressor con pérdida de Poisson, adecuada para recuentos (0, 1, 2…).
Evaluación con split temporal (los últimos `test_days` días son test) contra una línea base
que ya es exigente: el perfil histórico de cada estación por hora y tipo de día.
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime, timezone

import joblib
import numpy as np
import pandas as pd
import sklearn
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score

from ..errors import DataContractError, ModelNotFoundError
from .station_features import STATION_FEATURES, TARGETS, apply_profiles, compute_profiles

logger = logging.getLogger("bikedemand.station_model")

BASELINE_COL = {"departures": "prof_dep", "arrivals": "prof_arr"}


@dataclass
class StationTrainResult:
    bundle: dict
    card: dict


def build_estimator(random_state: int = 42, max_iter: int = 300) -> HistGradientBoostingRegressor:
    return HistGradientBoostingRegressor(loss="poisson", max_iter=max_iter, learning_rate=0.1,
                                         max_leaf_nodes=63, random_state=random_state)


def _m(y, p) -> dict:
    return {"mae": round(float(mean_absolute_error(y, p)), 4),
            "rmse": round(float(np.sqrt(mean_squared_error(y, p))), 4)}


def _hash(frame: pd.DataFrame) -> str:
    cols = ["station_id", "ts", *TARGETS]
    return hashlib.sha256(pd.util.hash_pandas_object(frame[cols], index=False).values.tobytes()).hexdigest()[:16]


def train_station_model(grid: pd.DataFrame, test_days: int = 7, random_state: int = 42,
                        max_iter: int = 300) -> StationTrainResult:
    """`grid`: rejilla estación × hora con calendario y tiempo (sin perfiles)."""
    needed = {"station_id", "ts", "lat", "lon", *TARGETS, "hr", "weekday", "workingday", "holiday",
              "temp_c", "feels_like_c", "humidity_pct", "wind_kmh", "weathersit"}
    missing = sorted(needed - set(grid.columns))
    if missing:
        raise DataContractError(f"La tabla por estación no tiene las columnas {missing}")

    cut = grid["ts"].max().floor("D") - pd.Timedelta(days=test_days - 1)
    train_raw, test_raw = grid[grid["ts"] < cut], grid[grid["ts"] >= cut]
    if train_raw.empty or test_raw.empty:
        raise DataContractError("El split temporal deja train o test vacío (¿menos días que test_days?)")

    prof_train = compute_profiles(train_raw)
    train, test = apply_profiles(train_raw, prof_train), apply_profiles(test_raw, prof_train)
    logger.info("station_train_start rows_train=%d rows_test=%d stations=%d test_from=%s",
                len(train), len(test), grid["station_id"].nunique(), cut.date())

    metrics, baseline = {}, {}
    preds = {}
    for target in TARGETS:
        est = build_estimator(random_state, max_iter).fit(train[STATION_FEATURES], train[target])
        preds[target] = np.clip(est.predict(test[STATION_FEATURES]), 0, None)
        metrics[target] = _m(test[target], preds[target])
        baseline[target] = _m(test[target], test[BASELINE_COL[target]])

    # Nivel sistema: suma de todas las estaciones por hora (¿acierta la forma del día?)
    sys_true = test.groupby("ts")["departures"].sum()
    sys_pred = pd.Series(preds["departures"], index=test.index).groupby(test["ts"]).sum()
    sys_base = test.groupby("ts")["prof_dep"].sum()
    system = {"r2_model": round(float(r2_score(sys_true, sys_pred)), 4),
              "r2_baseline": round(float(r2_score(sys_true, sys_base)), 4)}

    # Producción: perfiles y modelos con TODO el histórico
    prof_all = compute_profiles(grid)
    full = apply_profiles(grid, prof_all)
    models = {t: build_estimator(random_state, max_iter).fit(full[STATION_FEATURES], full[t]) for t in TARGETS}

    trained_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    card = {
        "model": "2 × HistGradientBoostingRegressor (loss=poisson): salidas y llegadas por estación y hora",
        "features": STATION_FEATURES,
        "trained_at": trained_at,
        "sklearn_version": sklearn.__version__,
        "data_hash": _hash(grid),
        "data_period": {"from": str(grid["ts"].min()), "to": str(grid["ts"].max())},
        "stations": int(grid["station_id"].nunique()),
        "rows": int(len(grid)),
        "split": {"type": "temporal", "test_from": str(cut.date()), "test_days": test_days,
                  "rows_train": int(len(train)), "rows_test": int(len(test))},
        "metrics_test": metrics,
        "metrics_baseline_profile": baseline,
        "system_hourly_departures": system,
        "params": {"loss": "poisson", "max_iter": max_iter, "learning_rate": 0.1, "max_leaf_nodes": 63,
                   "random_state": random_state},
    }
    logger.info("station_train_done dep_mae=%.3f (base %.3f) arr_mae=%.3f (base %.3f) sys_r2=%.3f",
                metrics["departures"]["mae"], baseline["departures"]["mae"],
                metrics["arrivals"]["mae"], baseline["arrivals"]["mae"], system["r2_model"])
    stations = grid[["station_id", "lat", "lon"]].drop_duplicates("station_id").reset_index(drop=True)
    bundle = {"models": models, "features": STATION_FEATURES, "profiles": prof_all, "stations": stations,
              "trained_at": trained_at, "sklearn_version": sklearn.__version__}
    return StationTrainResult(bundle=bundle, card=card)


def save_station_model(result: StationTrainResult, path, card_path) -> None:
    import json
    path.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(result.bundle, path, compress=3)
    card_path.write_text(json.dumps(result.card, indent=2, ensure_ascii=False), encoding="utf-8")
    logger.info("station_model_saved path=%s", path)


def load_station_model(path) -> dict:
    if not path.exists():
        raise ModelNotFoundError(f"No hay modelo por estación en {path}. Ejecuta: python -m bikedemand train-stations")
    bundle = joblib.load(path)
    if not isinstance(bundle, dict) or not {"models", "features", "profiles"} <= set(bundle):
        raise ModelNotFoundError(f"{path} no es un modelo por estación válido")
    if bundle.get("sklearn_version") != sklearn.__version__:
        logger.warning("station_model_version_mismatch trained=%s runtime=%s",
                       bundle.get("sklearn_version"), sklearn.__version__)
    return bundle


def predict_station_hours(bundle: dict, frame: pd.DataFrame) -> pd.DataFrame:
    """`frame`: estación × hora con calendario, tiempo y lat/lon. Devuelve pred_dep / pred_arr."""
    f = apply_profiles(frame, bundle["profiles"])
    missing = [c for c in bundle["features"] if c not in f.columns]
    if missing:
        raise DataContractError(f"Faltan features para predecir: {missing}")
    out = f.copy()
    out["pred_dep"] = np.clip(bundle["models"]["departures"].predict(f[bundle["features"]]), 0, None)
    out["pred_arr"] = np.clip(bundle["models"]["arrivals"].predict(f[bundle["features"]]), 0, None)
    return out
