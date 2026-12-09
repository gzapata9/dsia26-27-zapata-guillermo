"""Jobs del Proyecto III: previsión por estación "en vivo".

    fetch-trips    : descarga el fichero mensual de viajes (bronze)              [mensual, día 6]
    prepare-trips  : viajes → validación/cuarentena → recuentos estación-hora     [mensual]
    train-stations : + tiempo histórico (Open-Meteo) → 2 modelos con gate         [mensual]
    nightly        : GBFS (bicis ahora) + previsión 24 h → stock → acciones → IA  [cada noche]

Los jobs devuelven un dict de métricas y lanzan errores tipados; la CLI y la API los reutilizan.
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable

import pandas as pd
import requests

from .config import Settings
from .errors import DataContractError, QualityGateError, UpstreamError
from .integrations import gbfs_client
from .integrations import open_data_client as od
from .integrations.ai_client import AIClientError, AIConfig, AIResponse, complete_with_retries
from .integrations.prompts import STATIONS_PROMPT_VERSION, SYSTEM_STATIONS, build_stations_prompt
from .jobs import WEATHER_LABEL
from .pipeline import rebalancing as rb
from .pipeline import station_features as sf
from .pipeline import station_model as sm
from .pipeline import trips as tp

logger = logging.getLogger("bikedemand.jobs_live")

LIVE_FILES = ("run.json", "stations.json", "actions.json", "report.json", "briefing.md", "forecast_hours.csv")


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False, default=str), encoding="utf-8")


# ------------------------------------------------------------------ fetch-trips
def fetch_trips(settings: Settings, month: str, force: bool = False, timeout: float = 120.0) -> Path:
    """Descarga YYYYMM-capitalbikeshare-tripdata.zip. Idempotente (no repite si ya existe)."""
    if len(month) != 6 or not month.isdigit():
        raise DataContractError(f"--month debe ser YYYYMM, no '{month}'")
    dest = settings.trips_dir / f"{month}-capitalbikeshare-tripdata.zip"
    if dest.exists() and not force:
        logger.info("fetch_trips_skip path=%s", dest)
        return dest
    url = settings.trips_url_template.format(yyyymm=month)
    try:
        r = requests.get(url, timeout=timeout)
        r.raise_for_status()
    except requests.RequestException as exc:
        raise UpstreamError(f"No se pudo descargar {url}: {exc}") from exc
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(r.content)
    logger.info("fetch_trips_ok path=%s bytes=%d", dest, len(r.content))
    return dest


# ------------------------------------------------------------------ prepare-trips
def prepare_trips(settings: Settings, run_id: str = "-") -> dict:
    raw = tp.load_trip_files(settings.trips_dir)
    q = tp.validate_trips(raw)
    report = {"job": "prepare-trips", "run_id": run_id, **q.report, "max_error_rate": settings.max_error_rate}
    if q.report["error_rate"] > settings.max_error_rate:
        report["status"] = "gate_failed"
        _write_json(settings.output_dir / "prepare_trips_metrics.json", report)
        raise QualityGateError(f"error_rate de viajes {q.report['error_rate']:.3f} > {settings.max_error_rate:.3f}")
    counts = tp.station_hour_counts(q.clean)
    catalog = tp.station_catalog(q.clean)
    for p in (settings.trips_silver_path, settings.trips_quarantine_path):
        p.parent.mkdir(parents=True, exist_ok=True)
    counts.to_csv(settings.trips_silver_path, index=False)
    catalog.to_csv(settings.stations_catalog_path, index=False)
    q.rejected.to_csv(settings.trips_quarantine_path, index=False)
    report.update(status="ok", station_hours=len(counts), stations=len(catalog))
    _write_json(settings.output_dir / "prepare_trips_metrics.json", report)
    logger.info("prepare_trips_ok run_id=%s station_hours=%d stations=%d", run_id, len(counts), len(catalog))
    return report


# ------------------------------------------------------------------ train-stations
def _holidays(settings: Settings, years, holidays_fn) -> tuple[dict, str]:
    out: dict = {}
    try:
        for y in years:
            res = holidays_fn(settings.country_code, y, settings.subdivision, timeout=settings.open_data_timeout)
            out.update({date.fromisoformat(h["date"]): h["name"] for h in res.data["holidays"]})
        return out, "ok"
    except od.OpenAPIError as exc:
        logger.warning("holidays_degraded cause=%s", exc)
        return {}, "degraded"


def train_stations(settings: Settings, run_id: str = "-", weather_history_fn: Callable | None = None,
                   holidays_fn: Callable | None = None, max_iter: int | None = None, min_trips: int = 30) -> dict:
    weather_history_fn = weather_history_fn or od.hourly_weather_history
    holidays_fn = holidays_fn or od.public_holidays
    if not settings.trips_silver_path.exists():
        raise DataContractError("No hay recuentos por estación. Ejecuta antes: python -m bikedemand prepare-trips")
    counts = pd.read_csv(settings.trips_silver_path, parse_dates=["ts"], dtype={"station_id": str})
    catalog = pd.read_csv(settings.stations_catalog_path, dtype={"station_id": str})
    grid = sf.build_grid(counts, catalog, min_trips=min_trips)

    start, end = grid["ts"].min().date(), grid["ts"].max().date()
    try:
        w = weather_history_fn(settings.latitude, settings.longitude, str(start), str(end), settings.timezone,
                               timeout=60.0)
    except od.OpenAPIError as exc:
        raise UpstreamError(f"Histórico de Open-Meteo no disponible: {exc}") from exc
    weather = sf.weather_frame(w.data)
    hol, hol_status = _holidays(settings, range(start.year, end.year + 1), holidays_fn)
    grid = grid.merge(weather, on="ts", how="inner")
    grid = sf.add_calendar(grid, set(hol))
    if grid.empty:
        raise DataContractError("El tiempo histórico no cubre las horas de los viajes")

    result = sm.train_station_model(grid, settings.test_days, settings.random_state, max_iter,
                                    val_days=settings.val_days)
    card = result.card
    card["holidays_status"] = hol_status
    # Gate de promoción sobre VALIDACIÓN (es una decisión: no se toma mirando el test)
    ratios = {t: card["metrics_validation"][t]["mae"]
              / max(card["metrics_baseline_profile_validation"][t]["mae"], 1e-9) for t in sf.TARGETS}
    ratios_test = {t: round(card["metrics_test"][t]["mae"] / max(card["metrics_baseline_profile"][t]["mae"], 1e-9), 4)
                   for t in sf.TARGETS}
    report = {"job": "train-stations", "run_id": run_id, "gate_on": "validation",
              "mae_ratio_vs_baseline": {t: round(r, 4) for t, r in ratios.items()},
              "mae_ratio_vs_baseline_test": ratios_test, "max_mae_ratio": settings.max_mae_ratio, **card}
    if any(r > settings.max_mae_ratio for r in ratios.values()):
        report["status"] = "gate_failed"
        _write_json(settings.output_dir / "train_stations_metrics.json", report)
        raise QualityGateError(f"El modelo no mejora la línea base (ratio MAE {ratios}); no se promociona")
    sm.save_station_model(result, settings.station_model_path, settings.station_card_path)
    report["status"] = "ok"
    _write_json(settings.output_dir / "train_stations_metrics.json", report)
    return report


# ------------------------------------------------------------------ nightly
def build_summary(assessed: pd.DataFrame, actions: list[dict], zones: list[dict], weather: pd.DataFrame,
                  holidays_in_period: list[str], top_n: int) -> dict:
    fmt = lambda ts: pd.Timestamp(ts).strftime("%d/%m %H:%M")  # noqa: E731
    return {
        "start": fmt(weather["ts"].iloc[0]), "end": fmt(weather["ts"].iloc[-1]), "hours": int(len(weather)),
        "stations": int(len(assessed)),
        "empty_risk": int((assessed["risk"] == "vacia").sum()),
        "full_risk": int((assessed["risk"] == "llena").sum()),
        "bikes_to_move": int(sum(a["bikes"] for a in actions)),
        "zones": zones, "actions": actions[:top_n],
        "bad_weather_hours": [fmt(t) for t in weather.loc[weather["weathersit"] >= 3, "ts"]],
        "holidays": holidays_in_period,
    }


def _bikes(n: int) -> str:
    return f"{n} bici" if n == 1 else f"{n} bicis"


def rules_plan_text(summary: dict) -> str:
    """Parte determinista (sin IA): siempre se publica; es el respaldo si el LLM falla."""
    if not summary["actions"]:
        return "- No se prevén estaciones vacías ni llenas en las próximas 24 h."
    out = []
    for a in summary["actions"]:
        if a["type"] == "traslado":
            out.append(f"- [{a['zone']}] {a['when']}: mover {_bikes(a['bikes'])} de "
                       f"{a['from_name']} a {a['to_name']} ({a['distance_km']} km).")
        elif a["type"] == "reponer":
            out.append(f"- [{a['zone']}] {a['when']}: reponer {_bikes(a['bikes'])} en {a['to_name']}.")
        else:
            out.append(f"- [{a['zone']}] {a['when']}: retirar {_bikes(a['bikes'])} de {a['from_name']}.")
    return "\n".join(out)


def nightly(settings: Settings, run_id: str = "-", gbfs_fn: Callable | None = None,
            weather_fn: Callable | None = None, holidays_fn: Callable | None = None,
            ai_fn: Callable | None = None) -> dict:
    gbfs_fn = gbfs_fn or gbfs_client.fetch_live_stations
    weather_fn = weather_fn or od.hourly_weather_forecast
    holidays_fn = holidays_fn or od.public_holidays
    ai_fn = ai_fn or complete_with_retries
    statuses = {"gbfs": "ok", "weather": "ok", "holidays": "ok", "ai": "ok"}

    bundle = sm.load_station_model(settings.station_model_path)
    try:
        live_res = gbfs_fn(settings.gbfs_url, timeout=settings.open_data_timeout)
    except od.OpenAPIError as exc:  # sin el estado actual no hay plan
        raise UpstreamError(f"GBFS de Capital Bikeshare no disponible: {exc}") from exc
    try:
        w = weather_fn(settings.latitude, settings.longitude, settings.nightly_hours, settings.timezone,
                       timeout=settings.open_data_timeout)
    except od.OpenAPIError as exc:
        raise UpstreamError(f"Open-Meteo no disponible: {exc}") from exc
    weather = sf.weather_frame(w.data)
    hol, statuses["holidays"] = _holidays(settings, sorted({t.year for t in weather["ts"]}), holidays_fn)

    live = pd.DataFrame(live_res.data["stations"])
    live = live.rename(columns={"station_id": "gbfs_id", "short_name": "station_id"})
    frame = live[["station_id", "lat", "lon"]].merge(weather, how="cross")
    frame = sf.add_calendar(frame, set(hol))
    pred = sm.predict_station_hours(bundle, frame)

    assessed = rb.assess_stations(pred, live, settings.empty_pct, settings.full_pct)
    actions = rb.plan_actions(assessed, weather["ts"].iloc[0], settings.max_transfer_km)
    zones = rb.zone_summary(assessed, actions)
    period_days = set(weather["ts"].dt.date)
    hol_names = [f"{n} ({d:%d/%m})" for d, n in sorted(hol.items()) if d in period_days]
    summary = build_summary(assessed, actions, zones, weather, hol_names, settings.top_actions)

    ai_cfg = AIConfig(hf_token=settings.hf_token, hf_model=settings.hf_model,
                      nvidia_api_key=settings.nvidia_api_key, nvidia_model=settings.nvidia_model,
                      nvidia_base_url=settings.nvidia_base_url, timeout=settings.ai_timeout,
                      max_tokens=max(settings.ai_max_tokens, 700))
    ai: AIResponse | None = None
    try:
        ai = ai_fn(settings.ai_provider, build_stations_prompt(summary), system=SYSTEM_STATIONS,
                   config=ai_cfg, attempts=settings.ai_max_attempts)
    except AIClientError as exc:
        statuses["ai"] = "degraded"
        logger.error("nightly_ai_degraded run_id=%s cause=%s", run_id, exc)

    generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    out = settings.live_dir
    out.mkdir(parents=True, exist_ok=True)
    st_df = assessed.drop(columns=["stock_path"]).copy()
    # NaT/NaN → null en el JSON (si no, se serializan como el texto "NaT")
    st_df["first_risk_ts"] = [None if pd.isna(t) else str(pd.Timestamp(t)) for t in st_df["first_risk_ts"]]
    stations_out = st_df.astype(object).where(st_df.notna(), None).to_dict(orient="records")
    hours = [str(t) for t in weather["ts"]]
    fc = pred[["station_id", "ts", "pred_dep", "pred_arr"]].round({"pred_dep": 3, "pred_arr": 3})
    fc.to_csv(out / "forecast_hours.csv", index=False)
    _write_json(out / "stations.json", {"generated_at": generated_at, "hours": hours,
                                        "stations": stations_out,
                                        "stock_paths": dict(zip(assessed["station_id"], assessed["stock_path"]))})
    _write_json(out / "actions.json", {"generated_at": generated_at, "actions": actions, "zones": zones})
    rules = rules_plan_text(summary)
    report = {"generated_at": generated_at, "rules_plan": rules, "summary": summary,
              "briefing": ai.text if ai else None,
              "ai": asdict(ai) | {"text": None} if ai else None, "prompt_version": STATIONS_PROMPT_VERSION}
    _write_json(out / "report.json", report)
    (out / "briefing.md").write_text(_render_md(summary, rules, ai, statuses), encoding="utf-8")

    run = {
        "job": "nightly", "run_id": run_id, "generated_at": generated_at,
        "status": "ok" if all(v == "ok" for v in statuses.values()) else "degraded",
        "dependencies": statuses, "horizon": {"start": hours[0], "end": hours[-1], "hours": len(hours)},
        "gbfs_fetched_at": live_res.data.get("fetched_at"),
        "stations": summary["stations"], "empty_risk": summary["empty_risk"],
        "full_risk": summary["full_risk"], "bikes_to_move": summary["bikes_to_move"],
        "actions": len(actions), "stations_without_history": int((~assessed["has_history"]).sum()),
        "model_trained_at": bundle.get("trained_at"),
        "weather_bad_hours": len(summary["bad_weather_hours"]), "holidays": hol_names,
    }
    _write_json(out / "run.json", run)
    logger.info("nightly_ok run_id=%s stations=%d empty=%d full=%d actions=%d status=%s", run_id,
                run["stations"], run["empty_risk"], run["full_risk"], run["actions"], run["status"])
    return run


def _render_md(summary: dict, rules: str, ai: AIResponse | None, statuses: dict) -> str:
    zones = "\n".join(f"| {z['zone']} | {z['empty_risk']} | {z['full_risk']} | {z['bikes_to_move']} |"
                      for z in summary["zones"])
    src = (f"_Generado por `{ai.provider}` · `{ai.model}` · {ai.latency_ms} ms · {STATIONS_PROMPT_VERSION}_"
           if ai else "_IA no disponible: se publica solo el plan por reglas._")
    return (
        f"# Plan de reequilibrado — Capital Bikeshare\n\n"
        f"Periodo: **{summary['start']} → {summary['end']}** · {summary['stations']} estaciones · "
        f"riesgo de vaciarse: **{summary['empty_risk']}** · de llenarse: **{summary['full_risk']}** · "
        f"bicis a mover: **{summary['bikes_to_move']}**\n\n"
        f"## Por zona\n\n| Zona | Vaciarse | Llenarse | Bicis a mover |\n|---|---|---|---|\n{zones}\n\n"
        f"## Acciones prioritarias (reglas)\n\n{rules}\n\n"
        f"## Parte para conductores (IA)\n\n{ai.text if ai else '_No disponible en esta ejecución._'}\n\n{src}\n\n"
        f"## Dependencias\n\n" + "\n".join(f"- {k}: `{v}`" for k, v in statuses.items()) + "\n"
    )
