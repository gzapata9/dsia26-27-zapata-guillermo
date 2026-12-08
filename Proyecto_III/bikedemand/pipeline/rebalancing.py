"""Motor de decisión: del pronóstico por estación a acciones de reequilibrado (funciones puras).

1. Simula el stock de cada estación hora a hora: stock(t) = stock(t-1) − salidas + llegadas,
   empezando por las bicis que hay AHORA (API GBFS) y acotado entre 0 y la capacidad.
2. Marca riesgo de **quedarse vacía** (bicis ≤ umbral) o **llena** (anclajes libres ≤ umbral)
   y la primera hora en que pasa.
3. Calcula cuántas bicis faltan o sobran para pasar las próximas horas sin riesgo.
4. Empareja estaciones con excedente y con déficit cercanas (≤ `max_km`) en **traslados**;
   lo que no se empareja queda como "reponer desde furgoneta" o "retirar a furgoneta".
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

EARTH_KM = 6371.0


def haversine_km(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_KM * math.asin(math.sqrt(a))


def thresholds(capacity: int, empty_pct: float, full_pct: float) -> tuple[int, int]:
    empty_thr = max(2, math.ceil(empty_pct * capacity))
    full_thr = capacity - max(2, math.ceil(full_pct * capacity))
    return empty_thr, max(full_thr, empty_thr + 1)


def simulate_station(bikes0: int, capacity: int, net: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Devuelve (stock acotado por hora, stock sin acotar) tras cada hora."""
    clipped, s = np.empty(len(net)), float(bikes0)
    for i, n in enumerate(net):
        s = min(max(s + n, 0.0), float(capacity))
        clipped[i] = s
    unclipped = bikes0 + np.cumsum(net)
    return clipped, unclipped


def assess_stations(pred: pd.DataFrame, live: pd.DataFrame, empty_pct: float = 0.10,
                    full_pct: float = 0.10) -> pd.DataFrame:
    """`pred`: station_id, ts, pred_dep, pred_arr. `live`: estado GBFS (station_id = short_name)."""
    rows = []
    hours = sorted(pred["ts"].unique())
    by_station = {sid: g.sort_values("ts") for sid, g in pred.groupby("station_id")}
    for st in live.itertuples(index=False):
        g = by_station.get(st.station_id)
        if g is None:
            continue
        cap = int(st.capacity)
        empty_thr, full_thr = thresholds(cap, empty_pct, full_pct)
        net = (g["pred_arr"] - g["pred_dep"]).to_numpy()
        stock, raw = simulate_station(int(st.bikes), cap, net)
        in_service = bool(st.is_renting and st.is_returning and st.is_installed)
        empty_idx = np.flatnonzero(stock <= empty_thr)
        full_idx = np.flatnonzero(stock >= full_thr)
        first_empty = hours[empty_idx[0]] if len(empty_idx) else None
        first_full = hours[full_idx[0]] if len(full_idx) else None
        path = np.concatenate([[st.bikes], raw])
        need = surplus = 0
        risk = "ok"
        if not in_service:
            risk = "fuera_de_servicio"
        elif first_empty is not None and (first_full is None or first_empty <= first_full):
            risk = "vacia"
            need = math.ceil(empty_thr + 1 - path.min())
            need = int(max(1, min(need, cap - int(st.bikes), cap - path.max())))
        elif first_full is not None:
            risk = "llena"
            surplus = math.ceil(path.max() - (full_thr - 1))
            surplus = int(max(1, min(surplus, int(st.bikes), path.min())))
        rows.append({
            "station_id": st.station_id, "name": st.name, "lat": st.lat, "lon": st.lon,
            "region": st.region, "capacity": cap, "bikes_now": int(st.bikes),
            "pred_departures": round(float(g["pred_dep"].sum()), 1),
            "pred_arrivals": round(float(g["pred_arr"].sum()), 1),
            "min_stock": round(float(stock.min()), 1), "max_stock": round(float(stock.max()), 1),
            "risk": risk, "first_risk_ts": (first_empty if risk == "vacia" else first_full if risk == "llena" else None),
            "bikes_needed": need, "bikes_surplus": surplus,
            "has_history": bool(g["has_history"].iloc[0]) if "has_history" in g else True,
            "stock_path": [round(float(x), 1) for x in stock],
        })
    return pd.DataFrame(rows)


def _fmt(ts) -> str:
    return pd.Timestamp(ts).strftime("%H:%M")


def _when(deadline_ts, start) -> str:
    """Texto del plazo: "cuanto antes" si la estación ya está (o estará en 1 h) en riesgo."""
    return "cuanto antes" if pd.Timestamp(deadline_ts) <= pd.Timestamp(start) else f"antes de las {_fmt(deadline_ts)}"


def plan_actions(assessed: pd.DataFrame, start_ts, max_km: float = 2.0) -> list[dict]:
    """Empareja déficit y excedente cercanos. Ordena por urgencia (plazo) y volumen."""
    start = pd.Timestamp(start_ts)
    receivers = assessed[assessed["risk"] == "vacia"].sort_values(["first_risk_ts", "bikes_needed"],
                                                                     ascending=[True, False])
    donors = assessed[assessed["risk"] == "llena"].copy()
    donor_left = dict(zip(donors["station_id"], donors["bikes_surplus"]))
    donor_info = donors.set_index("station_id")
    actions = []

    def deadline(ts):
        d = pd.Timestamp(ts) - pd.Timedelta(hours=1)
        return max(d, start)

    for r in receivers.itertuples(index=False):
        need = int(r.bikes_needed)
        # donantes cercanos por distancia
        cands = sorted(((haversine_km(r.lat, r.lon, d.lat, d.lon), sid) for sid, d in donor_info.iterrows()
                        if donor_left.get(sid, 0) > 0), key=lambda x: x[0])
        for dist, sid in cands:
            if need <= 0 or dist > max_km:
                break
            n = min(need, donor_left[sid])
            d = donor_info.loc[sid]
            dl = min(deadline(r.first_risk_ts), deadline(d.first_risk_ts))
            actions.append({"type": "traslado", "bikes": int(n), "from_id": sid, "from_name": d["name"],
                            "to_id": r.station_id, "to_name": r.name, "zone": r.region,
                            "distance_km": round(dist, 2), "deadline_ts": str(dl), "deadline": _fmt(dl),
                            "when": _when(dl, start),
                            "reason": f"{r.name} se vacía hacia las {_fmt(r.first_risk_ts)} y "
                                      f"{d['name']} se llena hacia las {_fmt(d.first_risk_ts)}"})
            donor_left[sid] -= n
            need -= n
        if need > 0:
            dl = deadline(r.first_risk_ts)
            actions.append({"type": "reponer", "bikes": int(need), "from_id": None, "from_name": "furgoneta",
                            "to_id": r.station_id, "to_name": r.name, "zone": r.region, "distance_km": None,
                            "deadline_ts": str(dl), "deadline": _fmt(dl), "when": _when(dl, start),
                            "reason": f"se vacía hacia las {_fmt(r.first_risk_ts)}"})
    for sid, left in donor_left.items():
        if left > 0:
            d = donor_info.loc[sid]
            dl = deadline(d.first_risk_ts)
            actions.append({"type": "retirar", "bikes": int(left), "from_id": sid, "from_name": d["name"],
                            "to_id": None, "to_name": "furgoneta", "zone": d.region, "distance_km": None,
                            "deadline_ts": str(dl), "deadline": _fmt(dl), "when": _when(dl, start),
                            "reason": f"se llena hacia las {_fmt(d.first_risk_ts)}"})

    def score(a):  # antes y más bicis = más prioritario
        hours = max((pd.Timestamp(a["deadline_ts"]) - start).total_seconds() / 3600, 0)
        return a["bikes"] / (1 + hours)

    actions.sort(key=lambda a: (pd.Timestamp(a["deadline_ts"]), -a["bikes"]))
    for i, a in enumerate(sorted(actions, key=score, reverse=True), start=1):
        a["priority"] = i
    actions.sort(key=lambda a: a["priority"])
    return actions


def zone_summary(assessed: pd.DataFrame, actions: list[dict]) -> list[dict]:
    zones = []
    for zone, g in assessed.groupby("region"):
        za = [a for a in actions if a["zone"] == zone]
        zones.append({"zone": zone, "stations": int(len(g)),
                      "empty_risk": int((g["risk"] == "vacia").sum()),
                      "full_risk": int((g["risk"] == "llena").sum()),
                      "bikes_to_move": int(sum(a["bikes"] for a in za)),
                      "actions": len(za)})
    return sorted(zones, key=lambda z: z["bikes_to_move"], reverse=True)
