# Proyecto III — BikeDemand Ops (en vivo, por estación)

**Plan nocturno de reequilibrado para Capital Bikeshare (Washington DC): qué estación se va a vaciar o llenar en las próximas 24 h, cuántas bicis mover, de dónde a dónde y antes de qué hora.** Incluye API REST, dashboard web y despliegue.

Autor: Guillermo Zapata Cassinello · DSIA 2026-2027 · Trabajo Final (amplía el [Proyecto II](../Proyecto_II/README.md))

```text
Ingesta (viajes mensuales + GBFS en vivo + Open-Meteo + Nager.Date) → Procesamiento (bronze/silver/gold, cuarentena)
→ Modelo sklearn por estación → Motor de decisión + LLM (Nemotron) → API FastAPI → Dashboard web → Despliegue (Render)
```

---

## Cambios tras el feedback del Proyecto II

| Comentario del profesor | Qué hemos cambiado en el Proyecto III | Dónde se ve |
|---|---|---|
| Reservar un conjunto de **validación** para comparar modelos (en el II se comparaban alternativas en el test). | Split temporal en tres tramos: **train / validación (7 días) / test (7 días)**. Las configuraciones candidatas de HistGradientBoosting se comparan **solo en validación**, y el *gate* de promoción también se decide en validación. El test se mira una sola vez, al final. | `pipeline/station_model.py` · `selection` y `metrics_validation` en `models/station_model_card.json` · test `test_model_selection_uses_validation_and_deploys_evaluated_artifact` |
| Publicar las métricas del **artefacto que realmente se despliega**, o no reentrenarlo con el test. | El modelo desplegado es la configuración ganadora reentrenada con **train + validación**, **sin el test**. Las métricas de test publicadas (README, ficha del modelo, `/api/model`, dashboard) son las de **ese mismo artefacto**. Un test comprueba que el MAE de la ficha coincide con el del modelo guardado. | `deployed_trained_on` y `metrics_test` en la ficha · sección 4 |
| Reentrenar con **viajes recientes de Capital Bikeshare** (predecir 2026 con datos de 2011-2012 resta credibilidad). | El modelo se entrena con los **viajes reales de octubre y noviembre de 2026** (1,19 M), ya no con el dataset UCI de 2011-2012. El workflow mensual descarga los dos últimos meses publicados y **reentrena solo cada mes**. | sección 3 · `.github/workflows/proyecto_iii_monthly.yml` |

## 1. Problema y solución

En el Proyecto II el sistema predecía la **demanda total de la ciudad** por hora: decía *cuándo* actuar, pero no *dónde*. El equipo de operaciones necesita saber **qué estaciones** se quedarán sin bicis (nadie puede alquilar) o sin anclajes libres (nadie puede devolver).

**BikeDemand Ops** ejecuta cada noche este proceso:

1. Lee el **estado real de cada estación** en ese momento (bicis y anclajes libres) de la API pública GBFS de Capital Bikeshare.
2. Pide el **tiempo de las próximas 24 h** (Open-Meteo) y los **festivos** (Nager.Date).
3. Un **modelo scikit-learn** predice, para cada estación y cada hora, cuántas bicis **salen** y cuántas **llegan**.
4. **Simula el stock** de cada estación hora a hora y detecta cuáles se vaciarán o llenarán, y cuándo.
5. Genera **acciones concretas**: *"mover 12 bicis de Eastern Market Metro a Lincoln Park (0,9 km) antes de las 07:00"*. Empareja estaciones con excedente y con déficit cercanas; el resto se repone o retira con furgoneta.
6. **Nemotron 3.5 Bolt** (NVIDIA) redacta el **parte para los conductores**, agrupado por zona.
7. Publica el resultado, que la **API** sirve y el **dashboard** muestra (mapa de riesgo, acciones, stock previsto, parte y salud del servicio).

El modelo se **reentrena cada mes**, porque Capital Bikeshare publica los viajes del mes anterior hacia el día 5.

## 2. Arquitectura

![Arquitectura del Proyecto III](docs/arquitectura_p3.svg)

| Componente | Tipo | Ritmo | Qué hace |
|---|---|---|---|
| Viajes Capital Bikeshare | fuente | mensual | ZIP con ~600.000 viajes/mes: hora y estación de origen y destino |
| `fetch-trips` (`jobs_live.py`) | ingesta | mensual | Descarga idempotente a `data/raw/trips/` (bronze, inmutable) |
| Validación (`pipeline/trips.py`) | transforma + control | mensual | Contrato de columnas; duración 1 min–24 h; `ride_id` duplicado. Lo rechazado va a cuarentena con su motivo. Las e-bikes aparcadas fuera de estación quedan **fuera de alcance** (no cuentan como error). Gate `error_rate ≤ 5 %` |
| Silver | almacena | — | `station_hour_counts.csv` (salidas y llegadas por estación y hora) + `stations_catalog.csv` |
| Gold (`pipeline/station_features.py`) | transforma | — | Rejilla completa estación × hora (las horas sin viajes cuentan como 0) + tiempo histórico + calendario + perfil de cada estación |
| Entrenamiento (`pipeline/station_model.py`) | modelo | mensual | 2 × `HistGradientBoostingRegressor(loss="poisson")`. Split temporal y **gate** frente al perfil histórico |
| Registro | almacena | — | `models/station_model.joblib` + `station_model_card.json` (métricas, periodo, hash de datos) |
| Bordes de datos (`integrations/gbfs_client.py`, `open_data_client.py`) | ingesta | nocturno | Timeout, reintento solo en 429/5xx/timeout, errores tipados, `APIResult` |
| Inferencia + motor de decisión (`pipeline/rebalancing.py`) | negocio | nocturno | Simula el stock, detecta el riesgo y propone traslados (≤ 2 km), reposiciones y retiradas |
| Borde IA (`integrations/ai_client.py`) | IA externa | nocturno / a demanda | `complete()` → `AIResponse`. Si falla, se publica solo el plan por reglas (`degraded`) |
| Serving (`live/` → rama `live-data`) | almacena | nocturno | `run.json`, `stations.json`, `actions.json`, `report.json`, `briefing.md`, `forecast_hours.csv` |
| API (`api/main.py`) | servicio | siempre | FastAPI; lee `live/` local o `LIVE_BASE_URL` (rama `live-data`), con caché de 5 min |
| Dashboard (`api/static/index.html`) | consume | siempre | HTML + JS que **solo** usa la API (`fetch`) |
| Orquestador | control | — | GitHub Actions (nightly, monthly, CI) y Render (despliegue automático) |
| Monitorización | control | — | `/health`, `run.json`, model card, logs `clave=valor` con `run_id` y latencia |

**Todo es batch.** El reentrenamiento es mensual porque los viajes se publican cada mes; lo que cambia cada noche es el estado de las estaciones y la previsión del tiempo. No hace falta streaming: el turno de los conductores se planifica por horas.

## 3. Datos

| Fuente | Uso | Acceso | Licencia / condiciones |
|---|---|---|---|
| [Capital Bikeshare · trip history](https://capitalbikeshare.com/system-data) | entrenamiento | `https://s3.amazonaws.com/capitalbikeshare-data/YYYYMM-capitalbikeshare-tripdata.zip` | Capital Bikeshare Data License Agreement |
| [Capital Bikeshare · GBFS](https://gbfs.capitalbikeshare.com/gbfs/gbfs.json) | estado actual | JSON sin clave | ídem |
| [Open-Meteo](https://open-meteo.com/) Forecast + Historical Weather API | tiempo (24 h / histórico) | JSON sin clave | CC BY 4.0 |
| [Nager.Date](https://date.nager.at/) | festivos de EE. UU. y del Distrito de Columbia | JSON sin clave | MIT |

**Cómo se lee la API en tiempo real (GBFS).** `gbfs.json` es un índice con la URL de cada *feed*. Se usan tres:

- `station_information`: datos estáticos (`station_id`, `short_name`, nombre, lat/lon, `capacity`, `region_id`).
- `station_status`: datos vivos (`num_bikes_available`, `num_docks_available`, `is_renting`, `is_returning`, `last_reported`).
- `system_regions`: nombre de cada zona (Washington DC, Arlington, Alexandria…).

Se cruzan por `station_id`. **El enlace con el histórico de viajes es el `short_name`**: el `start_station_id` de los ficheros de viajes (p. ej. `31201`) es el `short_name` de GBFS, no su `station_id` interno. Las estaciones nuevas, sin histórico, usan el perfil medio del sistema y se marcan en el dashboard.

**Datos con los que está entrenado el modelo (octubre y noviembre de 2026):** 1.192.716 viajes; 1.120.370 válidos; 21.355 en cuarentena (`error_rate` = 1,79 %); 50.991 fuera de alcance (e-bikes sin estación). Hay 879 estaciones, de las cuales 846 superan el mínimo de 30 viajes y entran al modelo. Durante el desarrollo el *gate* detectó un caso real: el mismo mes cargado dos veces (zip y CSV) disparó el `error_rate` al 38 % por `ride_id` duplicados y el pipeline se paró sin publicar nada.

## 4. Modelo por estación

- **Objetivos:** `departures` y `arrivals` por estación y hora (recuentos: 0, 1, 2…). Por eso se usa **pérdida de Poisson**.
- **Variables:**
  - calendario: `hr`, `weekday`, `workingday`, `holiday`;
  - tiempo: `temp_c`, `feels_like_c`, `humidity_pct`, `wind_kmh`, `weathersit`;
  - estación: `lat`, `lon` y su **perfil histórico** (media de salidas/llegadas de esa estación a esa hora en ese tipo de día, y su media global).
- **Validación (tres tramos temporales):** `train` (hasta el 16/11) · `validación` (`VAL_DAYS = 7`, 17–23/11) · `test` (`TEST_DAYS = 7`, 24/11 en adelante). Los días incompletos de los extremos de cada fichero se descartan.
- **Selección de modelo en validación:** se comparan tres configuraciones (`max_iter` / `max_leaf_nodes` = 200/31, 300/63 y 400/127), por separado para salidas y llegadas, y gana la de menor MAE **en validación**.
- **Artefacto desplegado:** la configuración ganadora se reentrena con **train + validación** (perfiles incluidos). El **test no se usa nunca para entrenar ni para decidir**: solo para medir, una vez, el modelo que se despliega.
- **Sin fuga de información:** en cada paso los perfiles se calculan solo con los datos anteriores al tramo que se evalúa.
- **Línea base:** el propio perfil histórico de cada estación. Es exigente, porque ya recoge la rutina de cada estación.
- **Gate (en validación):** el modelo solo se promociona si `MAE ≤ 1,01 × MAE del perfil` en salidas **y** en llegadas. Si no, sale con exit 1 y se mantiene el modelo anterior.

### Métricas

Datos: octubre y noviembre de 2026 y el tiempo histórico real de Open-Meteo, 846 estaciones. Ficha completa en `models/station_model_card.json`.

**1) Selección en validación (17–23/11/2026).** Modelos entrenados solo con train (1/10–16/11):

| MAE en validación por estación-hora | 200 iter · 31 hojas | 300 iter · 63 hojas | 400 iter · 127 hojas | Perfil histórico |
|---|---|---|---|---|
| Salidas | **0,5337** ✓ | 0,5338 | 0,5353 | 0,5477 |
| Llegadas | **0,5175** ✓ | 0,5208 | 0,5235 | 0,5338 |

Gana la configuración más sencilla (200 iteraciones, 31 hojas) en los dos objetivos. El gate se cumple en validación: −2,6 % de MAE en salidas y −3,1 % en llegadas frente al perfil.

**2) Test del modelo desplegado (24–30/11/2026).** Es la configuración elegida, reentrenada con train + validación (1/10–23/11) y medida una sola vez:

| Test 24–30/11/2026 · modelo desplegado | Modelo | Perfil histórico (línea base) | Mejora |
|---|---|---|---|
| MAE salidas por estación-hora | **0,529** | 0,591 | −11 % |
| MAE llegadas por estación-hora | **0,524** | 0,582 | −10 % |
| R² del total del sistema por hora | **−0,02** | −0,75 | — |

**Cómo leerlo:**
- **MAE:** de media, el modelo desplegado se equivoca en ~0,5 bicis por estación y hora. Es la métrica que decide qué estación se vacía o se llena, y la que usa el gate.
- **Validación frente a test:** en una semana normal (validación) la mejora sobre el perfil es pequeña, un 3 %, porque la rutina de cada estación ya explica casi todo. En la semana de test, con Thanksgiving (26/11), la mejora sube al 10–11 %: el perfil predice una semana normal, y el modelo usa el festivo y el tiempo. Ahí es donde más aporta.
- **R² del sistema:** sale negativo porque la demanda total de la semana de Thanksgiving está muy por debajo de una semana normal. El perfil falla mucho (−0,75); el modelo corrige casi toda esa caída (−0,02).

## 5. Motor de decisión

- **Umbrales:** "casi vacía" = bicis ≤ max(2, 10 % de la capacidad); "casi llena" = anclajes libres ≤ max(2, 10 % de la capacidad).
- **Simulación:** `stock(t) = clip(stock(t−1) − salidas + llegadas, 0, capacidad)`, partiendo de las bicis reales de GBFS.
- **Cantidad:** las bicis que faltan o sobran para pasar el horizonte sin entrar en riesgo, acotadas por la capacidad.
- **Acciones:**
  - **traslado** entre una estación con excedente y otra con déficit a ≤ 2 km;
  - **reponer** desde furgoneta, si no hay donante cerca;
  - **retirar** a furgoneta, si sobra.

  Cada acción lleva su plazo ("cuanto antes" si ya está en riesgo; si no, 1 h antes del riesgo) y una prioridad (bicis / (1 + horas hasta el plazo)).
- Todas las funciones son puras y están probadas con casos concretos (`tests/test_live.py`).

## 6. IA: parte para conductores

| | |
|---|---|
| Proveedor | NVIDIA API Catalog (gratuito) · alternativa Hugging Face · `mock` en tests y CI |
| Modelo | `nvidia/nemotron-3.5-bolt-e4b` (razonamiento desactivado) |
| Entrada | Solo el plan calculado: acciones prioritarias (`TOP_ACTIONS = 15`), resumen por zona, horas de lluvia y festivos |
| Salida | Parte en español (≤ 220 palabras): resumen, acciones por zona en orden de plazo y avisos |
| Prompt | `integrations/prompts.py`, versión `stations-plan-v1`. Prohíbe inventar estaciones, barrios o cifras |
| Robustez | Reintento solo en 429/5xx/timeout. Si falla: estado `degraded` y se publica el plan por reglas, que siempre está |
| A demanda | `POST /analyze` (y el botón "Regenerar con IA" del dashboard) regenera el parte, opcionalmente para una sola zona |

## 7. API

`uvicorn bikedemand.api.main:app --reload` → <http://localhost:8000> (dashboard) y <http://localhost:8000/docs> (OpenAPI).

| Método | Ruta | Descripción |
|---|---|---|
| GET | `/health` | `ok` / `degraded`: modelo cargado, antigüedad del último plan (< 30 h) y estado de sus dependencias |
| GET | `/api/run` | Resumen del último plan |
| GET | `/api/stations?risk=vacia&zone=…` | Estaciones con riesgo, bicis ahora, previsión 24 h |
| GET | `/api/stations/{id}` | Detalle + stock previsto hora a hora + acciones de esa estación |
| GET | `/api/actions?zone=…&type=traslado&limit=50` | Acciones priorizadas |
| GET | `/api/zones` | Resumen por zona |
| GET | `/api/report` | Plan por reglas + parte IA |
| GET | `/api/model` | Ficha del modelo (métricas) |
| POST | `/predict` | `{station_id, ts, holiday, weather}` → salidas y llegadas previstas de esa hora |
| POST | `/analyze` | `{provider?, zone?, top_n?}` → parte regenerado por el LLM |

**Errores:** 400 entrada inválida (p. ej. `provider=nvidia` sin clave) · 404 estación o zona inexistente · 422 validación (Pydantic) · 502 fallo del proveedor de IA · 503 sin modelo o sin plan nocturno. Cada respuesta lleva `X-Request-ID`, y el log registra método, ruta, estado y latencia.

```bash
curl -s localhost:8000/health
curl -s -X POST localhost:8000/predict -H 'Content-Type: application/json' \
     -d '{"station_id":"31623","ts":"2026-12-09T08:00:00","weather":{"temp_c":6,"weathersit":3}}'
curl -s -X POST localhost:8000/analyze -H 'Content-Type: application/json' -d '{"zone":"Arlington"}'
```

## 8. Dashboard web

Es una sola página (`api/static/index.html`) servida por la API y que **solo consume la API real** con `fetch`:

- indicadores: estaciones evaluadas, en riesgo de vaciarse o llenarse, bicis a mover y número de acciones;
- **mapa** (Leaflet + OpenStreetMap) con las estaciones coloreadas por riesgo y un filtro por zona;
- **acciones** priorizadas: al hacer clic se abre la estación;
- **detalle de estación**: bicis ahora y curva del stock previsto en 24 h, con las líneas de capacidad y de vacía;
- **parte IA**, con el botón "Regenerar con IA" (llama a `POST /analyze`);
- **operación**: estado de `/health`, dependencias del último plan y métricas del modelo.

![Dashboard (datos simulados)](docs/dashboard_simulado.png)

*Captura con el modelo de octubre y un estado de estaciones **simulado** (sin red en el entorno de desarrollo; el mapa sale como plano SVG de respaldo porque no cargó Leaflet).*

## 9. Puesta en marcha local

```bash
cd Proyecto_III
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                     # AI_PROVIDER=nvidia + NVIDIA_API_KEY

# 1) Datos y modelo (mensual)
python -m bikedemand fetch-trips --month 202510          # o copia el zip a data/raw/trips/
python -m bikedemand fetch-trips --month 202511
python -m bikedemand prepare-trips
python -m bikedemand train-stations                      # usa el histórico de Open-Meteo (necesita red)

# 2) Plan (cada noche)
python -m bikedemand nightly                             # escribe live/

# 3) API + dashboard
uvicorn bikedemand.api.main:app --reload                 # http://localhost:8000
```

Docker: `docker build -t bikedemand . && docker run -p 8000:8000 -e LIVE_BASE_URL=… bikedemand`.

El pipeline de **ciudad** del Proyecto II sigue disponible: `prepare`, `train`, `forecast` y `run-all`.

## 10. Automatización (GitHub Actions)

| Workflow | Cuándo | Qué hace |
|---|---|---|
| `proyecto_iii_ci.yml` | cada push / PR | Tests con cobertura ≥ 80 % (incluye la API con TestClient) + smoke test de arranque de la API |
| `proyecto_iii_nightly.yml` | cada día 07:17 UTC (02:17 en DC) y manual | `nightly` con NVIDIA (o `mock` si no hay secreto) → publica `live/` en la rama **`live-data`** |
| `proyecto_iii_monthly.yml` | día 6 de cada mes y manual | `fetch-trips` de los 2 últimos meses → `prepare-trips` → `train-stations` → si pasa el gate, sube el modelo a `main` |

Configuración:
- **Settings → Secrets → Actions:** `NVIDIA_API_KEY`.
- **Settings → Actions → General → Workflow permissions:** "Read and write" (para publicar en `live-data` y subir el modelo).

## 11. Despliegue (Render)

1. Render → **New → Blueprint** → este repositorio. Lee `render.yaml` (en la raíz del repo): un servicio web gratuito con `rootDir: Proyecto_III` y `healthCheckPath: /health`.
2. En el servicio, añade la variable secreta `NVIDIA_API_KEY`. `LIVE_BASE_URL` ya apunta a la rama `live-data`.
3. Cada push a `main` redespliega. El plan nocturno **no** requiere redespliegue: la API lee la rama `live-data` (caché de 5 min).

**URL del despliegue: <https://bikedemand-ops.onrender.com>** (dashboard en `/`, salud en `/health`, documentación de la API en `/docs`). En el plan gratuito el servicio se duerme tras 15 min sin uso; la primera petición tarda unos segundos.

## 12. Tests y calidad

```bash
pytest                       # 98 tests sin red (los 11 de la API se omiten si no está FastAPI)
pytest -m integration        # pipeline completo, modelo versionado y API
```

- **Viajes:** reglas de calidad, contrato, conservación de viajes en los recuentos, ids `31201.0` → `31201`.
- **Features y modelo:** rejilla completa, días parciales, estación sin histórico, train → guardar → cargar → predecir, errores.
- **Motor de decisión:** simulación acotada, umbrales, emparejado por cercanía, furgoneta y estaciones fuera de servicio.
- **GBFS:** v2 y v3, feed ausente, regiones caídas (no fatal), capacidad ausente.
- **Jobs:** extremo a extremo; modo degradado (IA y festivos caídos); GBFS o tiempo caídos (exit 3); gates (exit 1); CLI.
- **API:** todos los endpoints, errores 400/404/422/502/503, `/health` degradado, caché remota y dashboard servido.

## 13. Limitaciones y siguientes pasos

- **Incertidumbre:** el plan usa la previsión media. Un siguiente paso es dar intervalos (cuantiles) y priorizar por probabilidad de vaciarse.
- **Rutas:** las acciones no optimizan la ruta de la furgoneta; un *vehicle routing* sencillo agruparía los traslados por recorrido.
- **Intradía:** el plan es nocturno; podría recalcularse cada pocas horas con el mismo job (GBFS se actualiza cada minuto).
- **Histórico:** con más meses de viajes, el modelo capta mejor la estacionalidad.

## 14. Uso de IA

Ver [`AI_USAGE.md`](AI_USAGE.md).
