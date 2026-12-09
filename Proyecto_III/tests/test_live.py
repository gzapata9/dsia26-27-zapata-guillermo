"""Tests del Proyecto III: viajes, features por estación, modelo, reequilibrado, GBFS y jobs en vivo."""
import json
import zipfile

import numpy as np
import pandas as pd
import pytest
import requests

from bikedemand import cli, jobs_live
from bikedemand.config import Settings
from bikedemand.errors import DataContractError, ModelNotFoundError, QualityGateError, UpstreamError
from bikedemand.integrations import gbfs_client
from bikedemand.integrations import open_data_client as od
from bikedemand.integrations.ai_client import AIClientError
from bikedemand.pipeline import rebalancing as rb
from bikedemand.pipeline import station_features as sf
from bikedemand.pipeline import station_model as sm
from bikedemand.pipeline import trips as tp
from live_fakes import (fake_gbfs, fake_holidays, fake_weather_forecast, fake_weather_history, live_stations,
                        make_trips)


@pytest.fixture(scope="module")
def trips_df():
    return make_trips()


@pytest.fixture
def live_settings(tmp_path, trips_df):
    trips_dir = tmp_path / "trips"
    trips_dir.mkdir()
    with zipfile.ZipFile(trips_dir / "202510-capitalbikeshare-tripdata.zip", "w") as zf:
        zf.writestr("202510-capitalbikeshare-tripdata.csv", trips_df.to_csv(index=False))
        zf.writestr("__MACOSX/._basura.csv", "x")  # los zips de Capital Bikeshare traen esta carpeta
    return Settings(trips_dir=trips_dir, data_dir=tmp_path / "data", model_dir=tmp_path / "models",
                    output_dir=tmp_path / "out", live_dir=tmp_path / "live", test_days=3, val_days=3, max_mae_ratio=1.5,
                    ai_max_attempts=1)


# ------------------------------------------------------------------ viajes
def test_validate_trips_rules(trips_df):
    q = tp.validate_trips(trips_df)
    assert q.report["rows_out_of_scope_dockless"] == 1
    assert q.report["reject_reasons"] == {"duracion_menor_1_min": 1, "duracion_mayor_24_h": 1}
    assert q.report["rows_clean"] == len(trips_df) - 3
    ids = set(q.clean["start_station_id"].dropna())
    assert "31100" in ids and not any(i.endswith(".0") for i in ids)  # '31100.0' → '31100' (= short_name GBFS)


def test_load_trip_files_contract(tmp_path, trips_df):
    with pytest.raises(DataContractError):
        tp.load_trip_files(tmp_path)  # carpeta vacía
    trips_df.drop(columns=["ended_at"]).to_csv(tmp_path / "bad.csv", index=False)
    with pytest.raises(DataContractError, match="ended_at"):
        tp.load_trip_files(tmp_path)


def test_station_hour_counts_conserve_trips(trips_df):
    q = tp.validate_trips(trips_df)
    counts = tp.station_hour_counts(q.clean)
    assert counts["departures"].sum() == q.clean["start_station_id"].notna().sum()
    assert counts["arrivals"].sum() == q.clean["end_station_id"].notna().sum()
    cat = tp.station_catalog(q.clean)
    assert len(cat) == 12 and {"name", "lat", "lon", "n_trips"} <= set(cat.columns)


# ------------------------------------------------------------------ features y modelo
@pytest.fixture(scope="module")
def grid(trips_df):
    q = tp.validate_trips(trips_df)
    g = sf.build_grid(tp.station_hour_counts(q.clean), tp.station_catalog(q.clean))
    w = sf.weather_frame(fake_weather_history(0, 0, "2025-10-01", "2025-10-14", "tz").data)
    return sf.add_calendar(g.merge(w, on="ts"), {pd.Timestamp("2025-10-13").date()})


def test_grid_is_complete_and_drops_partial_days(grid, trips_df):
    assert len(grid) == 12 * 14 * 24  # 12 estaciones × 14 días × 24 h, con ceros
    assert grid["ts"].min() == pd.Timestamp("2025-10-01")


def test_profiles_fallback_for_unknown_station(grid):
    prof = sf.compute_profiles(grid)
    new = grid.head(2).assign(station_id="nueva")
    out = sf.apply_profiles(new, prof)
    assert not out["has_history"].any() and out["prof_dep"].notna().all()


def test_station_model_train_save_load_predict(tmp_path, grid):
    res = sm.train_station_model(grid, test_days=3, val_days=3, max_iter=40)
    card = res.card
    assert card["split"]["test_from"] == "2025-10-12" and card["stations"] == 12
    assert card["split"]["val_from"] == "2025-10-09" and card["split"]["train_until"] == "2025-10-08"
    # el patrón es aprendible: el modelo no es peor que el perfil por mucho
    assert card["metrics_test"]["departures"]["mae"] <= card["metrics_baseline_profile"]["departures"]["mae"] * 1.1
    sm.save_station_model(res, tmp_path / "m.joblib", tmp_path / "card.json")
    bundle = sm.load_station_model(tmp_path / "m.joblib")
    pred = sm.predict_station_hours(bundle, grid.head(48))
    assert (pred["pred_dep"] >= 0).all() and (pred["pred_arr"] >= 0).all()
    # residencial (par) en hora punta de mañana > madrugada
    rush = grid[(grid.station_id == "31100") & (grid.hr == 8) & (grid.workingday == 1)].head(3)
    night = grid[(grid.station_id == "31100") & (grid.hr == 3)].head(3)
    assert sm.predict_station_hours(bundle, rush)["pred_dep"].mean() > sm.predict_station_hours(bundle, night)["pred_dep"].mean()


def test_station_model_errors(tmp_path, grid):
    with pytest.raises(DataContractError):
        sm.train_station_model(grid.drop(columns=["temp_c"]))
    with pytest.raises(DataContractError):
        sm.train_station_model(grid, test_days=60)
    with pytest.raises(DataContractError, match="validación"):
        sm.train_station_model(grid, test_days=3, val_days=11)  # 14 días: no queda train
    with pytest.raises(ModelNotFoundError):
        sm.load_station_model(tmp_path / "no.joblib")


def test_model_selection_uses_validation_and_deploys_evaluated_artifact(grid):
    """Feedback del Proyecto II: comparar en validación y publicar las métricas del artefacto desplegado."""
    cands = [{"max_iter": 5, "max_leaf_nodes": 7}, {"max_iter": 40, "max_leaf_nodes": 31}]
    res = sm.train_station_model(grid, test_days=3, val_days=3, candidates=cands)
    card, bundle = res.card, res.bundle
    for t in sf.TARGETS:
        sel = card["selection"][t]
        assert set(sel["validation_mae"]) == {"iter5_leaves7", "iter40_leaves31"}
        assert sel["validation_mae"][sel["chosen"]] == min(sel["validation_mae"].values())
        assert card["params"][t]["max_iter"] == bundle["models"][t].max_iter  # card = artefacto guardado
    # el desplegado NO ha visto el test: entrenado hasta el día anterior al test
    assert card["deployed_trained_on"]["to"] < card["split"]["test_from"]
    # las métricas de test publicadas son exactamente las del modelo del bundle
    test = sf.apply_profiles(grid[grid["ts"] >= pd.Timestamp(card["split"]["test_from"])], bundle["profiles"])
    pred = np.clip(bundle["models"]["departures"].predict(test[bundle["features"]]), 0, None)
    assert round(float(np.mean(np.abs(test["departures"] - pred))), 4) == card["metrics_test"]["departures"]["mae"]


# ------------------------------------------------------------------ motor de decisión
def test_simulate_station_clips_to_capacity():
    stock, raw = rb.simulate_station(2, 10, np.array([-5, 3, 20]))
    assert stock.tolist() == [0, 3, 10] and raw.tolist() == [-3, 0, 20]


def test_thresholds():
    assert rb.thresholds(15, 0.1, 0.1) == (2, 13)
    assert rb.thresholds(40, 0.1, 0.1) == (4, 36)


def _pred(rows):
    return pd.DataFrame(rows, columns=["station_id", "ts", "pred_dep", "pred_arr"]).assign(has_history=True)


def test_assess_and_plan_pairs_nearby_stations():
    ts = pd.date_range("2026-12-08 06:00", periods=4, freq="h")
    pred = _pred([("A", t, 3, 0) for t in ts] + [("B", t, 0, 3) for t in ts] + [("C", t, 1, 1) for t in ts])
    live = pd.DataFrame([
        {"station_id": "A", "name": "Alfa", "lat": 38.90, "lon": -77.03, "region": "DC", "capacity": 15, "bikes": 8},
        {"station_id": "B", "name": "Beta", "lat": 38.901, "lon": -77.031, "region": "DC", "capacity": 15, "bikes": 6},
        {"station_id": "C", "name": "Gamma", "lat": 38.95, "lon": -77.0, "region": "DC", "capacity": 15, "bikes": 7},
    ]).assign(is_renting=True, is_returning=True, is_installed=True)
    a = rb.assess_stations(pred, live)
    risk = dict(zip(a["station_id"], a["risk"]))
    assert risk == {"A": "vacia", "B": "llena", "C": "ok"}
    actions = rb.plan_actions(a, ts[0])
    assert actions[0]["type"] == "traslado" and actions[0]["from_id"] == "B" and actions[0]["to_id"] == "A"
    assert actions[0]["distance_km"] < 0.2 and actions[0]["priority"] == 1
    zones = rb.zone_summary(a, actions)
    assert zones[0]["empty_risk"] == 1 and zones[0]["full_risk"] == 1


def test_plan_without_donor_nearby_uses_van_and_marks_out_of_service():
    ts = pd.date_range("2026-12-08 06:00", periods=3, freq="h")
    pred = _pred([("A", t, 4, 0) for t in ts] + [("Z", t, 0, 0) for t in ts])
    live = pd.DataFrame([
        {"station_id": "A", "name": "Alfa", "lat": 38.90, "lon": -77.03, "region": "DC", "capacity": 15, "bikes": 3,
         "is_renting": True, "is_returning": True, "is_installed": True},
        {"station_id": "Z", "name": "Zeta", "lat": 38.90, "lon": -77.03, "region": "DC", "capacity": 15, "bikes": 0,
         "is_renting": False, "is_returning": False, "is_installed": True},
    ])
    a = rb.assess_stations(pred, live)
    assert dict(zip(a["station_id"], a["risk"])) == {"A": "vacia", "Z": "fuera_de_servicio"}
    actions = rb.plan_actions(a, ts[0])
    assert [x["type"] for x in actions] == ["reponer"] and actions[0]["when"] == "cuanto antes"


# ------------------------------------------------------------------ GBFS
class _R:
    def __init__(self, payload, status=200):
        self._p, self.status_code = payload, status

    def json(self):
        return self._p


GBFS_INDEX = {"data": {"en": {"feeds": [
    {"name": "station_information", "url": "https://x/info.json"},
    {"name": "station_status", "url": "https://x/status.json"},
    {"name": "system_regions", "url": "https://x/regions.json"}]}}}
INFO = {"data": {"stations": [
    {"station_id": "u1", "short_name": "31201", "name": "15th & P St NW", "lat": 38.9, "lon": -77.03, "capacity": 15, "region_id": "42"},
    {"station_id": "u2", "short_name": "31202", "name": "Sin capacidad", "lat": 38.91, "lon": -77.02, "region_id": "99"}]}}
STATUS = {"data": {"stations": [
    {"station_id": "u1", "num_bikes_available": 4, "num_ebikes_available": 1, "num_docks_available": 11,
     "is_renting": 1, "is_returning": 1, "is_installed": 1, "last_reported": 1765180800},
    {"station_id": "u2", "num_bikes_available": 2, "num_docks_available": 8},
    {"station_id": "u3", "num_bikes_available": 2, "num_docks_available": 8}]}}
REGIONS = {"data": {"regions": [{"region_id": "42", "name": "Washington, DC"}]}}


def _patch(monkeypatch, mapping):
    def get(url, params=None, timeout=None, headers=None):
        r = mapping[url]
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(od.time, "sleep", lambda s: None)


def test_gbfs_fetch_live_stations(monkeypatch):
    _patch(monkeypatch, {gbfs_client.CABI_GBFS_URL: _R(GBFS_INDEX), "https://x/info.json": _R(INFO),
                         "https://x/status.json": _R(STATUS), "https://x/regions.json": _R(REGIONS)})
    st = {s["short_name"]: s for s in gbfs_client.fetch_live_stations().data["stations"]}
    assert set(st) == {"31201", "31202"}  # u3 no tiene información estática: se descarta
    assert st["31201"]["region"] == "Washington, DC" and st["31201"]["bikes"] == 4 and st["31201"]["is_renting"]
    assert st["31202"]["capacity"] == 10 and st["31202"]["region"] == "Región 99"  # capacidad = bicis + anclajes


def test_gbfs_v3_and_missing_feed(monkeypatch):
    v3 = {"data": {"feeds": [{"name": "station_information", "url": "https://x/info.json"}]}}
    _patch(monkeypatch, {gbfs_client.CABI_GBFS_URL: _R(v3)})
    assert gbfs_client.discover_feeds() == {"station_information": "https://x/info.json"}
    with pytest.raises(od.OpenAPIError, match="station_status"):
        gbfs_client.fetch_live_stations()


def test_gbfs_regions_failure_is_not_fatal(monkeypatch):
    _patch(monkeypatch, {gbfs_client.CABI_GBFS_URL: _R(GBFS_INDEX), "https://x/info.json": _R(INFO),
                         "https://x/status.json": _R(STATUS), "https://x/regions.json": _R({}, 404)})
    st = gbfs_client.fetch_live_stations().data["stations"]
    assert st[0]["region"] == "Región 42"


def test_weather_history_parses(monkeypatch):
    payload = {"hourly": {"time": ["2025-10-01T00:00"], "temperature_2m": [15], "apparent_temperature": [14],
                          "relative_humidity_2m": [70], "wind_speed_10m": [9], "weather_code": [3]}}
    _patch(monkeypatch, {od.OPEN_METEO_ARCHIVE_URL: _R(payload)})
    res = od.hourly_weather_history(38.9, -77.0, "2025-10-01", "2025-10-01")
    assert res.source == "open-meteo-archive" and res.data["weather_code"] == [3]


# ------------------------------------------------------------------ jobs en vivo
@pytest.fixture
def trained(live_settings):
    jobs_live.prepare_trips(live_settings, "t")
    jobs_live.train_stations(live_settings, "t", weather_history_fn=fake_weather_history,
                             holidays_fn=fake_holidays, max_iter=40)
    return live_settings


@pytest.mark.integration
def test_prepare_train_nightly_end_to_end(trained):
    s = trained
    assert s.station_model_path.exists() and s.station_card_path.exists()
    run = jobs_live.nightly(s, "n", gbfs_fn=fake_gbfs, weather_fn=fake_weather_forecast, holidays_fn=fake_holidays)
    assert run["status"] == "ok" and run["stations"] == 13 and run["stations_without_history"] == 1
    assert run["horizon"]["hours"] == 24
    for f in jobs_live.LIVE_FILES:
        assert (s.live_dir / f).exists(), f
    stations_txt = (s.live_dir / "stations.json").read_text()
    assert "NaT" not in stations_txt and "NaN" not in stations_txt  # null en JSON, no texto
    ok = [x for x in json.loads(stations_txt)["stations"] if x["risk"] == "ok"]
    assert all(x["first_risk_ts"] is None for x in ok)
    actions = json.loads((s.live_dir / "actions.json").read_text())["actions"]
    assert actions and all({"type", "bikes", "when", "zone", "priority"} <= set(a) for a in actions)
    report = json.loads((s.live_dir / "report.json").read_text())
    assert report["briefing"].startswith("[mock]") and "summary" in report
    assert "Acciones prioritarias" in (s.live_dir / "briefing.md").read_text(encoding="utf-8")


def test_nightly_degrades_when_ai_and_holidays_fail(trained):
    def broken_ai(*a, **k):
        raise AIClientError("429", transient=True)

    def no_holidays(*a, **k):
        raise od.OpenAPIError("caído")

    run = jobs_live.nightly(trained, "n", gbfs_fn=fake_gbfs, weather_fn=fake_weather_forecast,
                            holidays_fn=no_holidays, ai_fn=broken_ai)
    assert run["status"] == "degraded" and run["dependencies"]["ai"] == "degraded"
    assert run["dependencies"]["holidays"] == "degraded"
    report = json.loads((trained.live_dir / "report.json").read_text())
    assert report["briefing"] is None and report["rules_plan"]


def test_nightly_fails_without_gbfs_or_model(trained, live_settings, tmp_path):
    def down(*a, **k):
        raise od.OpenAPIError("caído", transient=True)
    with pytest.raises(UpstreamError):
        jobs_live.nightly(trained, "n", gbfs_fn=down, weather_fn=fake_weather_forecast, holidays_fn=fake_holidays)
    with pytest.raises(UpstreamError):
        jobs_live.nightly(trained, "n", gbfs_fn=fake_gbfs, weather_fn=down, holidays_fn=fake_holidays)
    empty = Settings(model_dir=tmp_path / "nada", live_dir=tmp_path / "l")
    with pytest.raises(ModelNotFoundError):
        jobs_live.nightly(empty, "n", gbfs_fn=fake_gbfs, weather_fn=fake_weather_forecast)


def test_train_gate_blocks_promotion(live_settings):
    jobs_live.prepare_trips(live_settings, "t")
    strict = live_settings.with_overrides(max_mae_ratio=0.5)
    with pytest.raises(QualityGateError):
        jobs_live.train_stations(strict, "t", weather_history_fn=fake_weather_history, holidays_fn=fake_holidays,
                                 max_iter=20)
    assert not strict.station_model_path.exists()


def test_train_requires_weather_history(live_settings):
    jobs_live.prepare_trips(live_settings, "t")

    def down(*a, **k):
        raise od.OpenAPIError("caído")
    with pytest.raises(UpstreamError):
        jobs_live.train_stations(live_settings, "t", weather_history_fn=down, holidays_fn=fake_holidays)


def test_prepare_trips_gate(live_settings):
    strict = live_settings.with_overrides(max_error_rate=0.0)
    with pytest.raises(QualityGateError):
        jobs_live.prepare_trips(strict, "t")
    assert not strict.trips_silver_path.exists()


def test_fetch_trips(live_settings, monkeypatch):
    calls = []

    class Resp:
        content, status_code = b"zip-bytes", 200

        def raise_for_status(self):
            pass
    monkeypatch.setattr(requests, "get", lambda url, timeout: calls.append(url) or Resp())
    path = jobs_live.fetch_trips(live_settings, "202511")
    assert path.read_bytes() == b"zip-bytes" and calls[0].endswith("202511-capitalbikeshare-tripdata.zip")
    jobs_live.fetch_trips(live_settings, "202511")  # idempotente
    assert len(calls) == 1
    with pytest.raises(DataContractError):
        jobs_live.fetch_trips(live_settings, "2025-11")


def test_cli_live_commands(live_settings, monkeypatch, capsys):
    for k, v in {"TRIPS_DIR": live_settings.trips_dir, "DATA_DIR": live_settings.data_dir,
                 "MODEL_DIR": live_settings.model_dir, "LIVE_DIR": live_settings.live_dir}.items():
        monkeypatch.setenv(k, str(v))
    monkeypatch.setenv("AI_PROVIDER", "mock")
    monkeypatch.setattr(od, "hourly_weather_history", fake_weather_history)
    monkeypatch.setattr(od, "hourly_weather_forecast", fake_weather_forecast)
    monkeypatch.setattr(od, "public_holidays", fake_holidays)
    monkeypatch.setattr(gbfs_client, "fetch_live_stations", fake_gbfs)
    monkeypatch.setenv("TEST_DAYS", "3")
    monkeypatch.setenv("MAX_MAE_RATIO", "1.5")
    base = ["--env-file", "", "--output-dir", str(live_settings.output_dir)]
    assert cli.main(base + ["nightly"]) == 2  # sin modelo todavía
    assert cli.main(base + ["prepare-trips"]) == 0
    assert cli.main(base + ["train-stations"]) == 0
    assert cli.main(base + ["nightly", "--provider", "mock", "--hours", "12"]) == 0
    out = capsys.readouterr().out
    assert "prepare-trips OK" in out and "train-stations OK" in out and "nightly OK" in out
    assert json.loads((live_settings.live_dir / "run.json").read_text())["horizon"]["hours"] == 12
    assert cli.main(base + ["fetch-trips", "--month", "mal"]) == 2


def test_live_stations_fixture_shape():
    assert len(live_stations()) == 13
