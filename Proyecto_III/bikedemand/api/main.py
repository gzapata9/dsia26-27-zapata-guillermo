"""API REST + dashboard web (FastAPI).

    uvicorn bikedemand.api.main:app --reload            # desarrollo
    http://localhost:8000/          → dashboard (HTML + JS que consume esta misma API)
    http://localhost:8000/docs      → documentación OpenAPI interactiva

Endpoints
    GET  /health                    salud del servicio: modelo, frescura del último plan, dependencias
    GET  /api/run                   resumen del último plan nocturno
    GET  /api/stations              estaciones con riesgo (filtros: risk, zone)
    GET  /api/stations/{id}         detalle + stock previsto hora a hora
    GET  /api/actions               acciones de reequilibrado (filtros: zone, type, limit)
    GET  /api/zones                 resumen por zona
    GET  /api/report                parte para conductores (reglas + IA)
    GET  /api/model                 ficha del modelo por estación (métricas)
    POST /predict                   salidas/llegadas previstas de una estación en una hora concreta
    POST /analyze                   regenera el parte con el LLM (opcional: solo una zona)

Errores (misma taxonomía que la CLI): 400 entrada inválida · 404 no existe · 422 validación ·
502 proveedor de IA · 503 falta el modelo o el plan nocturno.
"""
from __future__ import annotations

import logging
import time
import uuid
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import pandas as pd
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from ..config import Settings
from ..errors import DataContractError, ModelNotFoundError
from ..integrations.ai_client import AIClientError, AIConfig, complete_with_retries
from ..integrations.prompts import STATIONS_PROMPT_VERSION, SYSTEM_STATIONS, build_stations_prompt
from ..pipeline import station_features as sf
from ..pipeline import station_model as sm
from .live_store import LiveDataUnavailable, LiveStore

logger = logging.getLogger("bikedemand.api")
STATIC = Path(__file__).parent / "static"
STALE_HOURS = 30  # un plan de hace más de 30 h indica que el job nocturno no ha corrido


class Weather(BaseModel):
    temp_c: float = Field(15.0, ge=-30, le=50)
    feels_like_c: float | None = Field(None, ge=-40, le=60)
    humidity_pct: float = Field(65.0, ge=0, le=100)
    wind_kmh: float = Field(10.0, ge=0, le=200)
    weathersit: int = Field(1, ge=1, le=4, description="1 despejado · 2 nublado · 3 lluvia/nieve débil · 4 temporal")


class PredictRequest(BaseModel):
    station_id: str = Field(..., examples=["31201"], description="Id de estación de los viajes = short_name GBFS")
    ts: datetime = Field(..., examples=["2026-12-09T08:00:00"], description="Hora local de Washington DC")
    holiday: bool = False
    weather: Weather = Weather()


class PredictResponse(BaseModel):
    station_id: str
    ts: datetime
    pred_departures: float
    pred_arrivals: float
    net_change: float
    has_history: bool


class AnalyzeRequest(BaseModel):
    provider: Literal["mock", "hf", "nvidia"] | None = None
    zone: str | None = Field(None, description="Si se indica, el parte solo cubre esa zona")
    top_n: int = Field(15, ge=1, le=50)


class AnalyzeResponse(BaseModel):
    text: str
    provider: str
    model: str
    latency_ms: float
    prompt_version: str
    actions_used: int


def create_app(settings: Settings | None = None, store: LiveStore | None = None,
               ai_fn=complete_with_retries) -> FastAPI:
    settings = settings or Settings.from_env()
    store = store or LiveStore(settings.live_dir, settings.live_base_url)
    app = FastAPI(title="BikeDemand Ops API", version="0.3.0",
                  description="Previsión por estación y plan de reequilibrado de Capital Bikeshare (DSIA Proyecto III)")
    state = {"bundle": None, "bundle_error": None}

    def bundle() -> dict:
        if state["bundle"] is None:
            try:
                state["bundle"] = sm.load_station_model(settings.station_model_path)
            except ModelNotFoundError as exc:
                state["bundle_error"] = str(exc)
                raise
        return state["bundle"]

    # ------------------------------------------------------------- middleware y errores
    @app.middleware("http")
    async def log_requests(request: Request, call_next):
        rid = uuid.uuid4().hex[:8]
        t0 = time.perf_counter()
        response = await call_next(request)
        logger.info("http rid=%s method=%s path=%s status=%d latency_ms=%.1f", rid, request.method,
                    request.url.path, response.status_code, (time.perf_counter() - t0) * 1000)
        response.headers["X-Request-ID"] = rid
        return response

    @app.exception_handler(LiveDataUnavailable)
    async def _live(_: Request, exc: LiveDataUnavailable):
        return JSONResponse(status_code=503, content={"error": "live_data_unavailable", "detail": str(exc)})

    @app.exception_handler(ModelNotFoundError)
    async def _model(_: Request, exc: ModelNotFoundError):
        return JSONResponse(status_code=503, content={"error": "model_unavailable", "detail": str(exc)})

    @app.exception_handler(DataContractError)
    async def _contract(_: Request, exc: DataContractError):
        return JSONResponse(status_code=400, content={"error": "invalid_input", "detail": str(exc)})

    @app.exception_handler(AIClientError)
    async def _ai(_: Request, exc: AIClientError):
        return JSONResponse(status_code=502, content={"error": "ai_provider_error", "detail": str(exc),
                                                      "transient": exc.transient})

    # ------------------------------------------------------------- dashboard
    @app.get("/", include_in_schema=False)
    def dashboard():
        return FileResponse(STATIC / "index.html")

    # ------------------------------------------------------------- salud
    @app.get("/health", tags=["operación"])
    def health():
        checks: dict = {"live_source": store.source}
        status = "ok"
        try:
            b = bundle()
            checks["model"] = {"status": "ok", "trained_at": b.get("trained_at")}
        except ModelNotFoundError as exc:
            checks["model"] = {"status": "missing", "detail": str(exc)}
            status = "degraded"
        try:
            run = store.get_json("run.json")
            gen = datetime.fromisoformat(run["generated_at"])
            age_h = round((datetime.now(timezone.utc) - gen).total_seconds() / 3600, 1)
            checks["last_run"] = {"generated_at": run["generated_at"], "age_hours": age_h,
                                  "status": run.get("status"), "dependencies": run.get("dependencies")}
            if age_h > STALE_HOURS or run.get("status") != "ok":
                status = "degraded"
        except LiveDataUnavailable as exc:
            checks["last_run"] = {"status": "missing", "detail": str(exc)}
            status = "degraded"
        return {"status": status, "service": "bikedemand-api", "version": app.version,
                "ai_provider": settings.ai_provider, "checks": checks}

    # ------------------------------------------------------------- lectura del plan
    @app.get("/api/run", tags=["plan"])
    def api_run():
        return store.get_json("run.json")

    @app.get("/api/stations", tags=["plan"])
    def api_stations(risk: Literal["vacia", "llena", "ok", "fuera_de_servicio"] | None = None,
                     zone: str | None = None):
        data = store.get_json("stations.json")
        st = [s for s in data["stations"] if (risk is None or s["risk"] == risk) and (zone is None or s["region"] == zone)]
        return {"generated_at": data["generated_at"], "hours": data["hours"], "count": len(st), "stations": st}

    @app.get("/api/stations/{station_id}", tags=["plan"])
    def api_station(station_id: str):
        data = store.get_json("stations.json")
        match = next((s for s in data["stations"] if s["station_id"] == station_id), None)
        if match is None:
            raise HTTPException(status_code=404, detail=f"Estación {station_id} no encontrada en el último plan")
        actions = [a for a in store.get_json("actions.json")["actions"]
                   if station_id in (a.get("from_id"), a.get("to_id"))]
        return {**match, "hours": data["hours"], "stock_path": data["stock_paths"].get(station_id, []),
                "actions": actions}

    @app.get("/api/actions", tags=["plan"])
    def api_actions(zone: str | None = None, type: Literal["traslado", "reponer", "retirar"] | None = None,
                    limit: int = Query(50, ge=1, le=1000)):
        data = store.get_json("actions.json")
        acts = [a for a in data["actions"] if (zone is None or a["zone"] == zone) and (type is None or a["type"] == type)]
        return {"generated_at": data["generated_at"], "total": len(acts), "actions": acts[:limit]}

    @app.get("/api/zones", tags=["plan"])
    def api_zones():
        return store.get_json("actions.json")["zones"]

    @app.get("/api/report", tags=["plan"])
    def api_report():
        rep = store.get_json("report.json")
        return {k: v for k, v in rep.items() if k != "summary"}

    @app.get("/api/model", tags=["operación"])
    def api_model():
        import json
        if not settings.station_card_path.exists():
            raise ModelNotFoundError(f"No hay ficha del modelo en {settings.station_card_path}")
        return json.loads(settings.station_card_path.read_text(encoding="utf-8"))

    # ------------------------------------------------------------- predicción y análisis
    @app.post("/predict", response_model=PredictResponse, tags=["modelo"])
    def predict(req: PredictRequest):
        b = bundle()
        stations = b.get("stations")
        row = stations[stations["station_id"] == req.station_id] if stations is not None else pd.DataFrame()
        if row.empty:
            raise HTTPException(status_code=404, detail=f"La estación {req.station_id} no está en el modelo")
        ts = pd.Timestamp(req.ts).tz_localize(None).floor("h")
        w = req.weather
        frame = pd.DataFrame([{
            "station_id": req.station_id, "lat": float(row["lat"].iat[0]), "lon": float(row["lon"].iat[0]),
            "ts": ts, "temp_c": w.temp_c, "feels_like_c": w.feels_like_c if w.feels_like_c is not None else w.temp_c,
            "humidity_pct": w.humidity_pct, "wind_kmh": w.wind_kmh, "weathersit": w.weathersit,
        }])
        frame = sf.add_calendar(frame, {ts.date()} if req.holiday else set())
        out = sm.predict_station_hours(b, frame).iloc[0]
        return PredictResponse(station_id=req.station_id, ts=ts.to_pydatetime(),
                               pred_departures=round(float(out["pred_dep"]), 3),
                               pred_arrivals=round(float(out["pred_arr"]), 3),
                               net_change=round(float(out["pred_arr"] - out["pred_dep"]), 3),
                               has_history=bool(out["has_history"]))

    @app.post("/analyze", response_model=AnalyzeResponse, tags=["IA"])
    def analyze(req: AnalyzeRequest):
        report = store.get_json("report.json")
        if "summary" not in report:
            raise LiveDataUnavailable("El último plan no incluye el resumen; vuelve a ejecutar `nightly`")
        summary = dict(report["summary"])
        acts = store.get_json("actions.json")["actions"]
        if req.zone:
            acts = [a for a in acts if a["zone"] == req.zone]
            summary["zones"] = [z for z in summary["zones"] if z["zone"] == req.zone]
            if not summary["zones"]:
                raise HTTPException(status_code=404, detail=f"Zona '{req.zone}' no encontrada")
        summary["actions"] = acts[:req.top_n]
        provider = req.provider or settings.ai_provider
        cfg_settings = replace(settings, ai_provider=provider).validate()
        cfg = AIConfig(hf_token=cfg_settings.hf_token, hf_model=cfg_settings.hf_model,
                       nvidia_api_key=cfg_settings.nvidia_api_key, nvidia_model=cfg_settings.nvidia_model,
                       nvidia_base_url=cfg_settings.nvidia_base_url, timeout=cfg_settings.ai_timeout,
                       max_tokens=max(cfg_settings.ai_max_tokens, 700))
        resp = ai_fn(provider, build_stations_prompt(summary), system=SYSTEM_STATIONS, config=cfg,
                     attempts=settings.ai_max_attempts)
        return AnalyzeResponse(**asdict(resp), prompt_version=STATIONS_PROMPT_VERSION,
                               actions_used=len(summary["actions"]))

    return app


def _default_app() -> FastAPI:
    from ..logging_conf import setup_logging
    s = Settings.from_env()
    setup_logging(s.log_level, None)
    return create_app(s)


app = _default_app()
