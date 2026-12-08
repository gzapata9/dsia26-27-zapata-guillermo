"""Tests de la API REST y del dashboard (FastAPI TestClient, sin red; IA en mock o falsa)."""
import json

import pytest

fastapi = pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from bikedemand import jobs_live  # noqa: E402
from bikedemand.api.live_store import LiveDataUnavailable, LiveStore  # noqa: E402
from bikedemand.api.main import create_app  # noqa: E402
from bikedemand.config import Settings  # noqa: E402
from bikedemand.integrations.ai_client import AIClientError, AIResponse  # noqa: E402
from live_fakes import fake_gbfs, fake_holidays, fake_weather_forecast, fake_weather_history  # noqa: E402
from test_live import live_settings, trips_df  # noqa: E402,F401  (fixtures reutilizadas)


@pytest.fixture
def ready(live_settings):  # noqa: F811
    jobs_live.prepare_trips(live_settings, "t")
    jobs_live.train_stations(live_settings, "t", weather_history_fn=fake_weather_history,
                             holidays_fn=fake_holidays, max_iter=40)
    jobs_live.nightly(live_settings, "n", gbfs_fn=fake_gbfs, weather_fn=fake_weather_forecast,
                      holidays_fn=fake_holidays)
    return live_settings


@pytest.fixture
def client(ready):
    return TestClient(create_app(ready))


@pytest.mark.integration
def test_health_ok(client):
    r = client.get("/health")
    body = r.json()
    assert r.status_code == 200 and body["checks"]["model"]["status"] == "ok"
    assert body["checks"]["last_run"]["dependencies"]["gbfs"] == "ok"
    assert r.headers["X-Request-ID"]


def test_health_degraded_without_model_or_plan(tmp_path):
    s = Settings(model_dir=tmp_path / "m", live_dir=tmp_path / "l")
    body = TestClient(create_app(s)).get("/health").json()
    assert body["status"] == "degraded"
    assert body["checks"]["model"]["status"] == "missing" and body["checks"]["last_run"]["status"] == "missing"


def test_plan_endpoints_return_503_without_nightly(tmp_path):
    c = TestClient(create_app(Settings(model_dir=tmp_path / "m", live_dir=tmp_path / "l")))
    r = c.get("/api/run")
    assert r.status_code == 503 and r.json()["error"] == "live_data_unavailable"
    assert c.post("/predict", json={"station_id": "31100", "ts": "2026-12-09T08:00:00"}).status_code == 503


@pytest.mark.integration
def test_plan_endpoints(client):
    run = client.get("/api/run").json()
    assert run["stations"] == 13
    st = client.get("/api/stations").json()
    assert st["count"] == 13 and len(st["hours"]) == 24
    risky = client.get("/api/stations", params={"risk": "vacia"}).json()
    assert all(s["risk"] == "vacia" for s in risky["stations"])
    acts = client.get("/api/actions", params={"limit": 2}).json()
    assert len(acts["actions"]) <= 2 and acts["total"] >= len(acts["actions"])
    assert client.get("/api/zones").json()[0]["zone"] == "Washington, DC"
    rep = client.get("/api/report").json()
    assert rep["rules_plan"] and "summary" not in rep
    assert client.get("/api/model").json()["stations"] == 12
    assert client.get("/api/actions", params={"type": "otro"}).status_code == 422


@pytest.mark.integration
def test_station_detail_and_404(client):
    sid = client.get("/api/stations").json()["stations"][0]["station_id"]
    d = client.get(f"/api/stations/{sid}").json()
    assert len(d["stock_path"]) == 24 and "actions" in d
    assert client.get("/api/stations/no-existe").status_code == 404


@pytest.mark.integration
def test_predict(client):
    body = {"station_id": "31100", "ts": "2026-12-09T08:00:00", "weather": {"temp_c": 8, "weathersit": 1}}
    r = client.post("/predict", json=body)
    out = r.json()
    assert r.status_code == 200 and out["pred_departures"] >= 0 and out["has_history"]
    night = client.post("/predict", json={**body, "ts": "2026-12-09T03:00:00"}).json()
    assert out["pred_departures"] > night["pred_departures"]
    assert client.post("/predict", json={**body, "station_id": "00000"}).status_code == 404
    assert client.post("/predict", json={**body, "ts": "mal"}).status_code == 422
    assert client.post("/predict", json={**body, "weather": {"weathersit": 9}}).status_code == 422


@pytest.mark.integration
def test_analyze_with_mock_and_zone(client):
    r = client.post("/analyze", json={"zone": "Washington, DC", "top_n": 3})
    out = r.json()
    assert r.status_code == 200 and out["provider"] == "mock" and out["actions_used"] <= 3
    assert out["prompt_version"] == "stations-plan-v1"
    assert client.post("/analyze", json={"zone": "Marte"}).status_code == 404
    assert client.post("/analyze", json={"provider": "nvidia"}).status_code == 400  # sin NVIDIA_API_KEY


def test_analyze_maps_ai_errors_to_502(ready):
    def broken(*a, **k):
        raise AIClientError("nvidia: límite (429)", transient=True, status=429)
    c = TestClient(create_app(ready, ai_fn=broken))
    r = c.post("/analyze", json={})
    assert r.status_code == 502 and r.json()["transient"] is True


def test_analyze_uses_injected_provider(ready):
    seen = {}

    def fake(provider, prompt, **kw):
        seen["prompt"] = prompt
        return AIResponse(provider="nvidia", text="- Parte", model="nvidia/nemotron-3.5-bolt-e4b", latency_ms=12.0)
    c = TestClient(create_app(ready, ai_fn=fake))
    out = c.post("/analyze", json={"top_n": 2}).json()
    assert out["model"] == "nvidia/nemotron-3.5-bolt-e4b" and "Acciones prioritarias" in seen["prompt"]


def test_dashboard_is_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "BikeDemand Ops" in r.text and "/api/actions" in r.text


def test_live_store_remote_and_cache(monkeypatch, tmp_path):
    import requests
    calls = []

    class Resp:
        def __init__(self, status, text):
            self.status_code, self.text = status, text
    payloads = {"https://raw.example/live/run.json": Resp(200, json.dumps({"ok": 1}))}

    def get(url, timeout):
        calls.append(url)
        return payloads.get(url, Resp(404, ""))
    monkeypatch.setattr(requests, "get", get)
    store = LiveStore(tmp_path, base_url="https://raw.example/live/")
    assert store.get_json("run.json") == {"ok": 1} and store.get_json("run.json") == {"ok": 1}
    assert len(calls) == 1 and store.source.startswith("remote:")
    with pytest.raises(LiveDataUnavailable):
        store.get_json("actions.json")
