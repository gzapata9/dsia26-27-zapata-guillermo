# AI_USAGE — Proyecto III

## 1. IA dentro del producto

| Campo | Valor |
|---|---|
| Proveedores | `nvidia` (NVIDIA API Catalog, por defecto en producción) · `hf` (Hugging Face Inference Providers) · `mock` (tests y CI) |
| Tarea | `chat_completion` (LLM instruct) |
| Modelos | `nvidia/nemotron-3.5-bolt-e4b` con `enable_thinking=false` · `hf`: `meta-llama/Llama-3.1-8B-Instruct` |
| Dónde se usa | Job `nightly` (parte para conductores) y `POST /analyze` (regenerar el parte, opcionalmente para una sola zona) |
| Entrada | Solo agregados del plan calculado por el modelo sklearn y las reglas: acciones prioritarias (estación, bicis, plazo, motivo), resumen por zona, horas de lluvia y festivos. Sin datos personales |
| Salida | Parte en español de ≤ 220 palabras |
| Prompt | `bikedemand/integrations/prompts.py`, versión `stations-plan-v1` (queda registrada en `report.json`) |
| Parámetros | `temperature=0.3`, `max_tokens=700`, timeout de 30 s, hasta 3 intentos solo en fallos transitorios (429, 5xx, timeout) |
| Salvaguardas | El LLM no decide ni predice: redacta a partir de una lista cerrada y el prompt le prohíbe inventar estaciones o cifras. El plan por reglas se publica siempre al lado, así que el texto se puede contrastar. Si el proveedor falla, el estado queda `degraded` y no se publica texto del LLM |
| Secretos | `NVIDIA_API_KEY` / `HF_TOKEN` en `.env` (ignorado por Git), en GitHub Secrets y en variables secretas de Render. Nunca aparecen en logs ni en respuestas |

## 2. IA usada durante el desarrollo

| Herramienta | Uso | Revisión del autor |
|---|---|---|
| Claude (Anthropic), asistente conversacional | Diseño de la ampliación (GBFS + viajes por estación + simulación de stock), código de `pipeline/trips.py`, `station_features.py`, `station_model.py`, `rebalancing.py`, `jobs_live.py`, `integrations/gbfs_client.py`, la API (`api/`), el dashboard, los tests, los workflows, `Dockerfile`/`render.yaml`, el diagrama y los borradores de README y de este fichero | _Completar por el autor: qué has revisado, cambiado y verificado (p. ej. umbrales de vaciado/llenado, distancia máxima de traslado, gate de 1 %, prompt; resultados de `pytest`, del `train-stations` con datos reales y de la ejecución en Render)._ |

### Evidencia de ejecución

```bash
pytest -q                                          # tests sin red
python -m bikedemand train-stations                # métricas reales → models/station_model_card.json
python -m bikedemand nightly --provider nvidia     # plan real → live/briefing.md
curl -s https://<servicio>.onrender.com/health     # despliegue
```
