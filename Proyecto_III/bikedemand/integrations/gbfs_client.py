"""Borde de datos en tiempo real: API GBFS de Capital Bikeshare (sin clave).

GBFS (General Bikeshare Feed Specification) es el estándar abierto de los sistemas de
bicicleta compartida (el mismo formato que CitiBike en el Proyecto I):

  * gbfs.json               → índice ("discovery") con la URL de cada feed
  * station_information     → datos estáticos: id, short_name, nombre, lat/lon, capacidad, región
  * station_status          → datos vivos: bicis y anclajes libres, si alquila/devuelve, hora del dato
  * system_regions          → nombre de cada región (Washington DC, Arlington, Alexandria…)

Cruce con el histórico de viajes: el `start_station_id` / `end_station_id` de los ficheros
mensuales de viajes es el `short_name` de GBFS (p. ej. "31201"), no su `station_id` interno.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from .open_data_client import APIResult, OpenAPIError, _get_json

logger = logging.getLogger("bikedemand.gbfs")

CABI_GBFS_URL = "https://gbfs.capitalbikeshare.com/gbfs/gbfs.json"


def discover_feeds(gbfs_url: str = CABI_GBFS_URL, lang: str = "en", timeout: float = 15.0) -> dict[str, str]:
    """Lee gbfs.json y devuelve {nombre_feed: url}. Soporta GBFS v1/v2 (por idioma) y v3."""
    payload = _get_json(gbfs_url, timeout=timeout)
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise OpenAPIError("gbfs.json sin bloque 'data'")
    feeds = data.get("feeds")
    if feeds is None:  # v1/v2: data -> {idioma: {feeds: [...]}}
        block = data.get(lang) or next(iter(data.values()), {})
        feeds = block.get("feeds") if isinstance(block, dict) else None
    if not feeds:
        raise OpenAPIError("gbfs.json no lista ningún feed")
    return {f["name"]: f["url"] for f in feeds if "name" in f and "url" in f}


def _stations(payload, feed: str) -> list[dict]:
    stations = payload.get("data", {}).get("stations") if isinstance(payload, dict) else None
    if not isinstance(stations, list):
        raise OpenAPIError(f"{feed}: respuesta sin data.stations")
    return stations


def _name(value) -> str:
    """GBFS v3 da los nombres como lista de {text, language}; v1/v2 como texto."""
    if isinstance(value, list) and value:
        return str(value[0].get("text", ""))
    return str(value or "")


def fetch_live_stations(gbfs_url: str = CABI_GBFS_URL, timeout: float = 15.0) -> APIResult:
    """Estado actual de todas las estaciones (info estática + estado vivo + región)."""
    feeds = discover_feeds(gbfs_url, timeout=timeout)
    for needed in ("station_information", "station_status"):
        if needed not in feeds:
            raise OpenAPIError(f"El sistema no publica el feed {needed}")

    info_payload = _get_json(feeds["station_information"], timeout=timeout)
    status_payload = _get_json(feeds["station_status"], timeout=timeout)
    info = {s["station_id"]: s for s in _stations(info_payload, "station_information") if "station_id" in s}
    status = {s["station_id"]: s for s in _stations(status_payload, "station_status") if "station_id" in s}

    regions: dict[str, str] = {}
    if "system_regions" in feeds:
        try:
            reg_payload = _get_json(feeds["system_regions"], timeout=timeout)
            for r in reg_payload.get("data", {}).get("regions", []):
                regions[str(r.get("region_id"))] = _name(r.get("name"))
        except OpenAPIError as exc:  # las regiones solo sirven para agrupar: no es crítico
            logger.warning("gbfs_regions_degraded cause=%s", exc)

    merged = []
    for sid, st in status.items():
        meta = info.get(sid)
        if meta is None:
            continue
        bikes = st.get("num_bikes_available", st.get("num_vehicles_available"))
        docks = st.get("num_docks_available")
        capacity = meta.get("capacity")
        if bikes is None or meta.get("lat") is None or meta.get("lon") is None:
            continue
        if not capacity:  # algunas estaciones no publican capacidad: bicis + anclajes libres
            capacity = int(bikes) + int(docks or 0)
        region_id = str(meta.get("region_id")) if meta.get("region_id") is not None else None
        merged.append({
            "station_id": str(sid),
            "short_name": str(meta.get("short_name") or sid),
            "name": _name(meta.get("name")),
            "lat": float(meta["lat"]),
            "lon": float(meta["lon"]),
            "capacity": int(capacity),
            "region_id": region_id,
            "region": regions.get(region_id, f"Región {region_id}" if region_id else "Sin región"),
            "bikes": int(bikes),
            "ebikes": int(st.get("num_ebikes_available") or 0),
            "docks": int(docks or 0),
            "is_renting": bool(st.get("is_renting", True)),
            "is_returning": bool(st.get("is_returning", True)),
            "is_installed": bool(st.get("is_installed", True)),
            "last_reported": st.get("last_reported"),
        })
    if not merged:
        raise OpenAPIError("GBFS no devolvió estaciones válidas")
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    logger.info("gbfs_ok stations=%d regions=%d", len(merged), len(regions))
    return APIResult(source="gbfs", data={"stations": merged, "fetched_at": fetched_at})
