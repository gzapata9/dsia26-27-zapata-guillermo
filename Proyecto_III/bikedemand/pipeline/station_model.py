"""Modelo por estación: dos regresores (salidas y llegadas por estación y hora).

HistGradientBoostingRegressor con pérdida de Poisson, adecuada para recuentos (0, 1, 2…).

Metodología (ajustada tras el feedback del Proyecto II):
  train | validación (`val_days`) | test (`test_days`), en orden temporal.
  1. Cada configuración candidata se entrena con train y se compara en VALIDACIÓN.
  2. La ganadora se reentrena con train + validación: ese es el artefacto que se DESPLIEGA.
  3. Ese mismo artefacto se evalúa UNA vez en TEST, que no ha intervenido en ninguna decisión.
     Las métricas publicadas son, por tanto, las del modelo desplegado. El test nunca se usa para entrenar.
La línea base es exigente: el perfil histórico de cada estación por hora y tipo de día.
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

# Configuraciones candidatas que se comparan en validación (nunca en test)
DEFAULT_CANDIDATES: list[dict] = [
    {"max_iter": 200, "max_leaf_nodes": 31},
    {"max_iter": 300, "max_leaf_nodes": 63},
    {"max_iter": 400, "max_leaf_nodes": 127},
]


@dataclass
class StationTrainResult:
    bundle: dict
    card: dict


def build_estimator(random_state: int = 42, max_iter: int = 300,
                    max_leaf_nodes: int = 63) -> HistGradientBoostingRegressor:
    return HistGradientBoostingRegressor(loss="poisson", max_iter=max_iter, learning_rate=0.1,
                                         max_leaf_nodes=max_leaf_nodes, random_state=random_state)


def _cname(c: dict) -> str:
    return f"iter{c['max_iter']}_leaves{c['max_leaf_nodes']}"


def _fit_eval(train: pd.DataFrame, evalset: pd.DataFrame, target: str, cand: dict, random_state: int):
    est = build_estimator(random_state, **cand).fit(train[STATION_FEATURES], train[target])
    pred = np.clip(est.predict(evalset[STATION_FEATURES]), 0, None)
    return est, pred


def _m(y, p) -> dict:
    return {"mae": round(float(mean_absolute_error(y, p)), 4),
            "rmse": round(float(np.sqrt(mean_squared_error(y, p))), 4)}


def _hash(frame: pd.DataFrame) -> str:
    cols = ["station_id", "ts", *TARGETS]
    return hashlib.sha256(pd.util.hash_pandas_object(frame[cols], index=False).values.tobytes()).hexdigest()[:16]


def train_station_model(grid: pd.DataFrame, test_days: int = 7, random_state: int = 42,
                        max_iter: int | None = None, val_days: int = 7,
                        candidates: list[dict] | None = None) -> StationTrainResult:
    """`grid`: rejilla estación × hora con calendario y tiempo (sin perfiles).

    `max_iter` (opcional) fija el nº de iteraciones de todas las candidatas (los tests lo usan para ir rápido).
    """
    needed = {"station_id", "ts", "lat", "lon", *TARGETS, "hr", "weekday", "workingday", "holiday",
              "temp_c", "feels_like_c", "humidity_pct", "wind_kmh", "weathersit"}
    missing = sorted(needed - set(grid.columns))
    if missing:
        raise DataContractError(f"La tabla por estación no tiene las columnas {missing}")
    cands = [dict(c) for c in (candidates or DEFAULT_CANDIDATES)]
    if max_iter is not None:
        cands = [{**c, "max_iter": max_iter} for c in cands]

    test_cut = grid["ts"].max().floor("D") - pd.Timedelta(days=test_days - 1)
    val_cut = test_cut - pd.Timedelta(days=val_days)
    train_raw = grid[grid["ts"] < val_cut]
    val_raw = grid[(grid["ts"] >= val_cut) & (grid["ts"] < test_cut)]
    test_raw = grid[grid["ts"] >= test_cut]
    if train_raw.empty or val_raw.empty or test_raw.empty:
        raise DataContractError("El split temporal deja train, validación o test vacío "
                                "(¿menos días que val_days + test_days?)")
    logger.info("station_train_start rows_train=%d rows_val=%d rows_test=%d stations=%d val_from=%s test_from=%s",
                len(train_raw), len(val_raw), len(test_raw), grid["station_id"].nunique(),
                val_cut.date(), test_cut.date())

    # 1) Selección en VALIDACIÓN: perfiles calculados solo con train
    prof_tr = compute_profiles(train_raw)
    train, val = apply_profiles(train_raw, prof_tr), apply_profiles(val_raw, prof_tr)
    selection, chosen, metrics_val, baseline_val = {}, {}, {}, {}
    for target in TARGETS:
        scores = {}
        for cand in cands:
            _, pred = _fit_eval(train, val, target, cand, random_state)
            scores[_cname(cand)] = _m(val[target], pred)
        best = min(cands, key=lambda c: scores[_cname(c)]["mae"])
        chosen[target], metrics_val[target] = best, scores[_cname(best)]
        baseline_val[target] = _m(val[target], val[BASELINE_COL[target]])
        selection[target] = {"validation_mae": {k: v["mae"] for k, v in scores.items()}, "chosen": _cname(best)}

    # 2) Artefacto DESPLEGADO: la configuración ganadora reentrenada con train + validación
    #    (perfiles también con train + validación). El test no se usa para entrenar.
    fit_raw = grid[grid["ts"] < test_cut]
    prof_fit = compute_profiles(fit_raw)
    fit, test = apply_profiles(fit_raw, prof_fit), apply_profiles(test_raw, prof_fit)
    models, preds, metrics, baseline = {}, {}, {}, {}
    for target in TARGETS:
        models[target], preds[target] = _fit_eval(fit, test, target, chosen[target], random_state)
        # 3) Evaluación ÚNICA en TEST del modelo que se despliega
        metrics[target] = _m(test[target], preds[target])
        baseline[target] = _m(test[target], test[BASELINE_COL[target]])

    # Nivel sistema: suma de todas las estaciones por hora (¿acierta la forma del día?)
    sys_true = test.groupby("ts")["departures"].sum()
    sys_pred = pd.Series(preds["departures"], index=test.index).groupby(test["ts"]).sum()
    sys_base = test.groupby("ts")["prof_dep"].sum()
    system = {"r2_model": round(float(r2_score(sys_true, sys_pred)), 4),
              "r2_baseline": round(float(r2_score(sys_true, sys_base)), 4)}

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
        "split": {"type": "temporal", "train_until": str((val_cut - pd.Timedelta(days=1)).date()),
                  "val_from": str(val_cut.date()), "val_days": val_days,
                  "test_from": str(test_cut.date()), "test_days": test_days,
                  "rows_train": int(len(train)), "rows_val": int(len(val)), "rows_test": int(len(test))},
        "methodology": ("Candidatas comparadas en validación; la ganadora se reentrena con train+validación y "
                        "ESE artefacto (el desplegado) se evalúa una sola vez en test. El test no se usa para entrenar."),
        "selection": selection,
        "metrics_validation": metrics_val,
        "metrics_baseline_profile_validation": baseline_val,
        "deployed_trained_on": {"from": str(grid["ts"].min()), "to": str(fit_raw["ts"].max())},
        "metrics_test": metrics,
        "metrics_baseline_profile": baseline,
        "system_hourly_departures": system,
        "params": {t: {"loss": "poisson", "learning_rate": 0.1, "random_state": random_state, **chosen[t]}
                   for t in TARGETS},
    }
    logger.info("station_train_done chosen=%s dep_mae=%.3f (base %.3f) arr_mae=%.3f (base %.3f) sys_r2=%.3f",
                {t: selection[t]["chosen"] for t in TARGETS},
                metrics["departures"]["mae"], baseline["departures"]["mae"],
                metrics["arrivals"]["mae"], baseline["arrivals"]["mae"], system["r2_model"])
    stations = grid[["station_id", "lat", "lon"]].drop_duplicates("station_id").reset_index(drop=True)
    bundle = {"models": models, "features": STATION_FEATURES, "profiles": prof_fit, "stations": stations,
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
