# Prompts para generar los informes
from __future__ import annotations

PROMPT_VERSION = "briefing-v1"

SYSTEM_BRIEFING = (
    "Eres el analista de operaciones de un sistema de bicicleta compartida. "
    "Recibes la previsión horaria de alquileres calculada por un modelo de machine learning "
    "y el tiempo previsto. Escribe en español un briefing operativo de máximo 150 palabras con "
    "tres apartados en viñetas: 1) Picos de demanda y cuándo reforzar el reequilibrado de bicis, "
    "2) Ventanas valle recomendadas para mantenimiento, 3) Avisos por meteorología o festivos. "
    "Usa solo los datos proporcionados; no inventes cifras."
)


def build_briefing_prompt(summary: dict) -> str:
    peaks = "\n".join(f"  - {p['timestamp']}: {p['pred_cnt']} alquileres/h ({p['weather']}, {p['temp_c']} °C)"
                      for p in summary["peak_hours"])
    valleys = "\n".join(f"  - {v['start']} → {v['end']} (media {v['avg_cnt']} alquileres/h)"
                        for v in summary["maintenance_windows"])
    rain = ", ".join(summary["bad_weather_hours"]) or "ninguna"
    holidays = ", ".join(summary["holidays"]) or "ninguno"
    return (
        f"Previsión de demanda para {summary['city']} ({summary['start']} → {summary['end']}, "
        f"{summary['hours']} horas).\n"
        f"Total previsto: {summary['total_pred']} alquileres. Media: {summary['avg_per_hour']} por hora.\n"
        f"Horas punta:\n{peaks}\n"
        f"Ventanas valle (mantenimiento):\n{valleys}\n"
        f"Horas con lluvia/nieve/tormenta prevista: {rain}\n"
        f"Festivos en el periodo: {holidays}\n"
    )


# ---------------------------------------------------------------- Proyecto III: plan por estación
STATIONS_PROMPT_VERSION = "stations-plan-v1"

SYSTEM_STATIONS = (
    "Eres el jefe de turno de operaciones de Capital Bikeshare (Washington DC). Recibes el plan de "
    "reequilibrado de las próximas 24 horas, calculado por un modelo de machine learning a partir de las "
    "bicis que hay ahora en cada estación y la demanda prevista. Escribe en español un parte para los "
    "conductores de furgoneta de máximo 220 palabras con: 1) un resumen de 2 frases, 2) las acciones "
    "por zona en viñetas, en orden de plazo, con estación, número de bicis y hora límite, y 3) un aviso "
    "por meteorología o festivo si lo hay. Usa SOLO las estaciones, cifras y horas de la lista; no "
    "inventes estaciones, barrios ni datos. Si no hay acciones, dilo."
)


def build_stations_prompt(summary: dict) -> str:
    lines = []
    for a in summary["actions"]:
        if a["type"] == "traslado":
            what = f"TRASLADO {a['bikes']} bicis de «{a['from_name']}» a «{a['to_name']}» ({a['distance_km']} km)"
        elif a["type"] == "reponer":
            what = f"REPONER {a['bikes']} bicis desde furgoneta en «{a['to_name']}»"
        else:
            what = f"RETIRAR {a['bikes']} bicis de «{a['from_name']}» a furgoneta"
        lines.append(f"  - [{a['zone']}] {a['when']}: {what}. Motivo: {a['reason']}.")
    zones = "\n".join(f"  - {z['zone']}: {z['empty_risk']} en riesgo de vaciarse, {z['full_risk']} de llenarse, "
                      f"{z['bikes_to_move']} bicis a mover" for z in summary["zones"])
    return (
        f"Plan de {summary['start']} a {summary['end']} ({summary['hours']} h), "
        f"{summary['stations']} estaciones evaluadas.\n"
        f"Riesgo de vaciarse: {summary['empty_risk']} estaciones. Riesgo de llenarse: {summary['full_risk']}.\n"
        f"Bicis a mover en total: {summary['bikes_to_move']}.\n"
        f"Por zona:\n{zones}\n"
        f"Acciones prioritarias ({len(summary['actions'])}):\n" + ("\n".join(lines) or "  (ninguna)") + "\n"
        f"Horas con lluvia/nieve/tormenta prevista: {', '.join(summary['bad_weather_hours']) or 'ninguna'}\n"
        f"Festivos: {', '.join(summary['holidays']) or 'ninguno'}\n"
    )
