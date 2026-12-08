"""Acceso a las salidas del job nocturno (carpeta `live/`).

Dos orígenes, mismo contrato:
  * local  — lee `settings.live_dir` (desarrollo, Docker, o si el job corre en la misma máquina);
  * remoto — lee `LIVE_BASE_URL` (p. ej. la rama `live-data` del repo en raw.githubusercontent.com),
             que es donde GitHub Actions publica cada noche. Así la API desplegada en Render
             muestra datos nuevos sin redesplegar.
Con caché de unos minutos para no pedir los ficheros en cada petición.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import requests

logger = logging.getLogger("bikedemand.api.store")


class LiveDataUnavailable(RuntimeError):
    """Todavía no hay salidas del job nocturno o no se pueden leer."""


class LiveStore:
    def __init__(self, live_dir: Path, base_url: str | None = None, ttl_s: float = 300.0, timeout: float = 10.0):
        self.live_dir = Path(live_dir)
        self.base_url = base_url.rstrip("/") if base_url else None
        self.ttl_s, self.timeout = ttl_s, timeout
        self._cache: dict[str, tuple[float, object]] = {}

    @property
    def source(self) -> str:
        return f"remote:{self.base_url}" if self.base_url else f"local:{self.live_dir}"

    def _read_text(self, name: str) -> str:
        if self.base_url:
            try:
                r = requests.get(f"{self.base_url}/{name}", timeout=self.timeout)
            except requests.RequestException as exc:
                raise LiveDataUnavailable(f"No se pudo leer {name} de {self.base_url}: {exc}") from exc
            if r.status_code != 200:
                raise LiveDataUnavailable(f"{name} no disponible en {self.base_url} ({r.status_code})")
            return r.text
        path = self.live_dir / name
        if not path.exists():
            raise LiveDataUnavailable(f"Todavía no hay {name}: ejecuta `python -m bikedemand nightly`")
        return path.read_text(encoding="utf-8")

    def get_json(self, name: str):
        now = time.monotonic()
        hit = self._cache.get(name)
        if hit and now - hit[0] < self.ttl_s:
            return hit[1]
        try:
            data = json.loads(self._read_text(name))
        except json.JSONDecodeError as exc:
            raise LiveDataUnavailable(f"{name} no es JSON válido") from exc
        self._cache[name] = (now, data)
        return data

    def clear(self) -> None:
        self._cache.clear()
