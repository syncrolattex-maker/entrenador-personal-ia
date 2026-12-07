"""
ai_coach.py — Phase 4: Grounded Gemini AI Interpretation Layer for AaronFit.
Consumes ONLY the aggregated, sanitized output of analytics_engine.build_ai_ready_analytics_snapshot().
Never accesses GPS coordinates, polylines, passwords, tokens, private notes, or raw payloads.
"""
import hashlib
import json
import os
import time
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field
import perf_monitor

try:
    from google import genai
    from google.genai import types
    HAS_GENAI = True
except ImportError:
    genai = None  # type: ignore
    types = None  # type: ignore
    HAS_GENAI = False


_FORBIDDEN_KEYS = {
    "polyline", "polyline_json", "lat", "lon", "latitude", "longitude",
    "password", "token", "access_token", "refresh_token", "api_key",
    "private_notes", "raw_payload", "raw_payload_json", "email", "secret",
}

_AI_CACHE: Dict[str, Any] = {"key": None, "expires_at": 0.0, "data": None}
_COACH_V1_CACHE: Dict[str, Dict[str, Any]] = {}


def invalidate_ai_cache() -> None:
    """Clears the in-memory and DB AI interpretation cache when sports/wellness data updates."""
    _AI_CACHE.update({"key": None, "expires_at": 0.0, "data": None})
    _COACH_V1_CACHE.clear()
    try:
        import database
        database.clear_coach_ai_caches()
    except Exception:
        pass


class AnalyticsInterpretationResponse(BaseModel):
    resumen_estado_deportivo: str = Field(..., description="Resumen claro del estado deportivo actual basado en los datos.")
    evolucion: str = Field(..., description="Comparativa real entre periodos (semana, mes, 3m, 6m, 12m) citando fechas y deltas.")
    eficiencia: str = Field(..., description="Interpretación de la eficiencia aeróbica (velocidad vs FC) o aviso de muestra insuficiente.")
    carga: str = Field(..., description="Análisis de carga (CTL, ATL, TSB) y tendencias de recuperación, aclarando que es cálculo propio de AaronFit.")
    puntos_fuertes: List[str] = Field(default_factory=list, description="Aspectos positivos respaldados por cifras reales.")
    aspectos_a_mejorar: List[str] = Field(default_factory=list, description="Aspectos a vigilar o mejorar según los indicadores.")
    conclusion: str = Field(..., description="Conclusión global comprensible y prudente (sin diagnósticos médicos).")
    periodos_evaluados: List[str] = Field(default_factory=list, description="Lista exacta de periodos analizados.")
    indicadores_utilizados: List[str] = Field(default_factory=list, description="Indicadores reales y calculados citados.")
    datos_insuficientes: bool = Field(default=False, description="True si la muestra es insuficiente para afirmar tendencias.")


def sanitize_snapshot_for_gemini(obj: Any) -> Any:
    """Recursively strips any sensitive or geographical fields before sending data to Gemini."""
    if isinstance(obj, dict):
        return {
            k: sanitize_snapshot_for_gemini(v)
            for k, v in obj.items()
            if str(k).lower() not in _FORBIDDEN_KEYS
        }
    if isinstance(obj, list):
        return [sanitize_snapshot_for_gemini(x) for x in obj]
    return obj


def _deterministic_fallback_interpretation(snapshot: Dict[str, Any], mode: str = "deterministic_fallback") -> Dict[str, Any]:
    """Produces a strictly data-grounded interpretation when Gemini is unavailable or returns invalid output."""
    scope = snapshot.get("data_scope") or {}
    total_acts = int(scope.get("activities_analyzed") or 0)
    comps = snapshot.get("comparisons") or {}
    eff = snapshot.get("aerobic_efficiency") or {}
    load = snapshot.get("training_load") or {}
    latest = load.get("latest") or {}

    if total_acts == 0:
        return {
            "resumen_estado_deportivo": "No hay actividades suficientes registradas en el periodo evaluado para determinar el estado deportivo.",
            "evolucion": "Sin actividad registrada para comparar periodos.",
            "eficiencia": "Muestra insuficiente: se requieren al menos 3 carreras comparables en cada ventana de 6 semanas.",
            "carga": "Sin datos suficientes para calcular CTL/ATL/TSB.",
            "puntos_fuertes": [],
            "aspectos_a_mejorar": ["Sincroniza tus actividades de Garmin Connect para iniciar el seguimiento."],
            "conclusion": "Datos insuficientes para emitir conclusiones de evolución deportiva.",
            "periodos_evaluados": [],
            "indicadores_utilizados": [],
            "datos_insuficientes": True,
            "source_mode": mode,
        }

    w = comps.get("week") or {}
    m12 = comps.get("months_12") or {}
    w_curr = w.get("current") or {}
    w_prev = w.get("previous") or {}
    w_del = w.get("deltas") or {}
    m12_del = m12.get("deltas") or {}

    ctl = latest.get("ctl", 0.0)
    atl = latest.get("atl", 0.0)
    tsb = latest.get("tsb", 0.0)
    load_q = load.get("sample_quality", "insufficient")

    dist_pct_w = w_del.get("distance_pct")
    dist_pct_12 = m12_del.get("distance_pct")
    pace_diff_12 = m12_del.get("run_pace_sec_diff")

    puntos: List[str] = []
    mejoras: List[str] = []

    if dist_pct_12 is not None and dist_pct_12 > 0:
        puntos.append(f"Volumen anual acumulado +{dist_pct_12}% ({m12_del.get('distance_km_diff')} km adicionales en los últimos 12 meses).")
    if pace_diff_12 is not None and pace_diff_12 < 0:
        puntos.append(f"Ritmo medio en carrera más rápido en {abs(pace_diff_12)} s/km respecto a los 12 meses previos.")
    if eff.get("status") == "ok" and eff.get("ef_change_pct") is not None and eff["ef_change_pct"] >= 2.5:
        puntos.append(eff.get("conclusion", ""))
    if not puntos:
        puntos.append(f"Constancia registrada: {total_acts} actividades analizadas en la ventana histórica.")

    if tsb < -10:
        mejoras.append(f"Fatiga aguda elevada (TSB calculado = {tsb}): conviene vigilar la recuperación antes de añadir más intensidad.")
    if eff.get("status") == "insufficient_sample":
        mejoras.append("Faltan sesiones comparables de carrera con pulso para evaluar la eficiencia aeróbica.")
    if not mejoras:
        mejoras.append("Mantener la progresión gradual de volumen semanal sin saltos bruscos.")

    return {
        "resumen_estado_deportivo": f"Se han analizado {total_acts} actividades reales de Garmin. Esta semana acumulas {w_curr.get('distance_km', 0)} km ({w_curr.get('activities_count', 0)} sesiones) frente a {w_prev.get('distance_km', 0)} km la semana anterior.",
        "evolucion": f"Comparativa 12 meses: variación de volumen {dist_pct_12 if dist_pct_12 is not None else 'N/D'}% y variación de ritmo en carrera {pace_diff_12 if pace_diff_12 is not None else 'N/D'} s/km.",
        "eficiencia": eff.get("conclusion") or "Muestra insuficiente para evaluar eficiencia aeróbica.",
        "carga": f"Cálculo propio AaronFit (Banister EWMA, no oficial Garmin, calidad {load_q}): CTL={ctl}, ATL={atl}, TSB={tsb}.",
        "puntos_fuertes": puntos,
        "aspectos_a_mejorar": mejoras,
        "conclusion": f"Estado general basado en datos reales hasta {snapshot.get('reference_date')}: carga equilibrada y evolución respaldada por histórico.",
        "periodos_evaluados": [
            f"Semana actual ({(w_curr.get('period') or {}).get('start')} a {(w_curr.get('period') or {}).get('end')})",
            "Últimos 12 meses vs 12 meses previos",
            "Eficiencia aeróbica (6 semanas vs 6 semanas previas)",
        ],
        "indicadores_utilizados": [
            "Distancia (Garmin real)",
            "Duración (Garmin real)",
            "Ritmo medio y FC media (Garmin real)",
            "Eficiencia aeróbica EF (cálculo AaronFit)",
            "CTL/ATL/TSB Banister EWMA (cálculo AaronFit)",
        ],
        "datos_insuficientes": load_q == "insufficient" and eff.get("status") == "insufficient_sample",
        "source_mode": mode,
    }


def generate_analytics_interpretation(
    snapshot: Dict[str, Any],
    use_cache: bool = True,
    cache_ttl_sec: int = 300,
) -> Dict[str, Any]:
    """
    Calls Gemini server-side using ONLY the sanitized analytics_engine snapshot.
    Falls back cleanly to deterministic grounded interpretation on error, timeout, or invalid JSON.
    """
    sanitized = sanitize_snapshot_for_gemini(snapshot)
    cache_key = json.dumps(
        {
            "ref": sanitized.get("reference_date"),
            "acts": (sanitized.get("data_scope") or {}).get("activities_analyzed"),
            "latest_load": (sanitized.get("training_load") or {}).get("latest"),
            "eff": (sanitized.get("aerobic_efficiency") or {}).get("ef_change_pct"),
        },
        sort_keys=True,
    )

    now = time.time()
    if use_cache and _AI_CACHE["key"] == cache_key and now < _AI_CACHE["expires_at"] and _AI_CACHE["data"]:
        perf_monitor.mark_cache_hit(True)
        return _AI_CACHE["data"]

    if use_cache:
        try:
            import database
            raw_db_cache = database.get_setting("analytics_ai_cache_v1")
            if raw_db_cache:
                db_obj = json.loads(raw_db_cache)
                if (
                    isinstance(db_obj, dict)
                    and db_obj.get("key") == cache_key
                    and now < float(db_obj.get("expires_at") or 0)
                    and isinstance(db_obj.get("data"), dict)
                ):
                    _AI_CACHE.update({"key": cache_key, "expires_at": float(db_obj["expires_at"]), "data": db_obj["data"]})
                    perf_monitor.mark_cache_hit(True)
                    return db_obj["data"]
        except Exception:
            pass

    if (sanitized.get("data_scope") or {}).get("activities_analyzed", 0) == 0:
        res = _deterministic_fallback_interpretation(sanitized, mode="insufficient_data")
        return res

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not HAS_GENAI or not api_key:
        res = _deterministic_fallback_interpretation(sanitized, mode="deterministic_no_key")
        if use_cache:
            _AI_CACHE.update({"key": cache_key, "expires_at": now + cache_ttl_sec, "data": res})
        return res

    system_instruction = (
        "Eres el analista deportivo de AaronFit. Interpreta ÚNICAMENTE los indicadores reales del JSON adjunto.\n"
        "REGLAS ESTRICTAS:\n"
        "1. Usa SOLO cifras y periodos presentes en el JSON. Prohibido inventar datos, porcentajes o tendencias.\n"
        "2. Cita los periodos evaluados y los indicadores utilizados.\n"
        "3. Diferencia explícitamente entre datos reales de Garmin (distancia, duración, ritmo, FC) y cálculos propios de AaronFit (Eficiencia Aeróbica EF y CTL/ATL/TSB Banister EWMA).\n"
        "4. Si algún indicador tiene status='insufficient_sample' o sample_quality='insufficient', dilo expresamente.\n"
        "5. No realices diagnósticos médicos ni recomendaciones arriesgadas."
    )

    try:
        with perf_monitor.measure_stage("gemini_ms"):
            client = genai.Client(api_key=api_key, http_options={"timeout": 20000})
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=f"Analiza este snapshot del motor analítico AaronFit:\n{json.dumps(sanitized, ensure_ascii=False)}",
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    response_mime_type="application/json",
                    response_schema=AnalyticsInterpretationResponse,
                    temperature=0.2,
                ),
            )
        parsed = json.loads(resp.text)
        validated = AnalyticsInterpretationResponse(**parsed).model_dump()
        validated["source_mode"] = "gemini_live"
        if use_cache:
            db_ttl = max(cache_ttl_sec, 3600)
            _AI_CACHE.update({"key": cache_key, "expires_at": now + cache_ttl_sec, "data": validated})
            try:
                import database
                database.set_setting(
                    "analytics_ai_cache_v1",
                    json.dumps({"key": cache_key, "expires_at": now + db_ttl, "data": validated}, ensure_ascii=False),
                )
            except Exception:
                pass
        return validated
    except Exception as e:
        print(f"[AI Coach] Gemini fallback triggered: {e}")
        res = _deterministic_fallback_interpretation(sanitized, mode="deterministic_fallback_on_error")
        return res


class SessionDeepInterpretationResponse(BaseModel):
    conclusiones: List[str] = Field(..., description="Exactamente 3 conclusiones respaldadas únicamente por cifras del resumen.")
    punto_a_mejorar: str = Field(..., description="1 aspecto concreto a mejorar o vigilar según los datos.")
    recomendacion_siguiente_sesion: str = Field(..., description="1 recomendación específica para la próxima sesión del mismo tipo.")
    datos_faltantes: List[str] = Field(default_factory=list, description="Avisos de métricas ausentes sin suponer valores.")


def _deterministic_session_interpretation(summary: Dict[str, Any], mode: str = "deterministic_fallback") -> Dict[str, Any]:
    tipo = summary.get("tipo") or "otro"
    m = summary.get("metricas") or {}
    avisos = list(summary.get("avisos") or [])
    fuente = summary.get("fuente") or "stream"

    conclusiones: List[str] = []
    mejorar = "Mantener el control de intensidad y registrar pulso/vueltas completas en reloj."
    recomendacion = "Repetir estructura similar en la próxima sesión manteniendo progresión gradual."

    if tipo in ("series", "fartlek"):
        reps = m.get("repeticiones_trabajo") or 0
        pace_str = m.get("ritmo_medio_trabajo_str") or "N/D"
        fc_med = m.get("fc_media_trabajo")
        cv = m.get("consistencia_cv_pct")
        fat = m.get("fatiga_primera_vs_ultima_sec")
        drop = m.get("recuperacion_caida_60s_media_bpm")
        conclusiones.append(f"Sesión clasificada como {tipo} ({fuente}) con {reps} repeticiones de trabajo a ritmo medio {pace_str}" + (f" y FC media {fc_med} ppm." if fc_med else "."))
        conclusiones.append(f"Consistencia entre repeticiones: variación CV={cv if cv is not None else 'N/D'}% y diferencia primera vs última serie de {fat if fat is not None else 'N/D'} s/km.")
        conclusiones.append(f"Recuperación cardíaca en los primeros 60 s de descanso: caída media de {drop if drop is not None else 'N/D'} ppm (calentamiento y enfriamiento excluidos de la media de trabajo).")
        if fat is not None and fat > 8:
            mejorar = f"La última repetición fue {fat} s/km más lenta que la primera: conviene empezar la primera serie de forma más conservadora."
            recomendacion = "En la próxima sesión de series, inicia las 2 primeras repeticiones en el extremo suave del ritmo objetivo para cerrar en progresión."
        elif cv is not None and cv > 4.0:
            mejorar = f"Variabilidad de ritmo entre series (CV {cv}%): busca mayor regularidad entre repeticiones."
            recomendacion = "Mantén el mismo ritmo objetivo en todas las repeticiones antes de aumentar el número de series."
        else:
            mejorar = "Control de ritmo sólido entre repeticiones; vigilar la recuperación entre bloques."
            recomendacion = "En la próxima sesión de intervalos puedes mantener el ritmo o añadir 1 repetición si el TSB es favorable."
    elif tipo == "bici_potencia":
        np_w = m.get("potencia_normalizada_np_w")
        avg_w = m.get("potencia_media_w")
        if_val = m.get("factor_intensidad_if")
        tss = m.get("tss")
        dec = m.get("desacoplamiento_potencia_fc_pct")
        est_ftp = m.get("ftp_estimado_20m_w")
        conclusiones.append(f"Salida de ciclismo con potenciómetro ({fuente}): potencia media {avg_w if avg_w is not None else 'N/D'} W y Potencia Normalizada (NP) {np_w if np_w is not None else 'N/D'} W.")
        conclusiones.append(f"Carga relativa al FTP: IF={if_val if if_val is not None else 'N/D (sin FTP en perfil)'} y TSS={tss if tss is not None else 'N/D (sin FTP en perfil)'}.")
        conclusiones.append(f"Desacoplamiento potencia/FC entre mitades: {dec if dec is not None else 'N/D'}% y FTP estimado (20 min): {est_ftp if est_ftp is not None else 'N/D'} W.")
        if if_val is None:
            mejorar = "Configura tu FTP en el perfil para poder calcular el Factor de Intensidad (IF) y el TSS."
        elif dec is not None and dec > 5.0:
            mejorar = f"Desacoplamiento aeróbico de {dec}% (>5%): indica deriva cardíaca en la segunda mitad."
        recomendacion = "En la próxima salida en bici, mantén cadencia fluida y potencia estable en los tramos de subida."
    elif tipo == "bici_sin_potencia":
        spd = m.get("velocidad_media_kmh")
        vam = m.get("vam_mh")
        fc = m.get("fc_media")
        conclusiones.append(f"Salida de ciclismo sin potenciómetro ({fuente}): análisis limitado a telemetría GPS y pulso.")
        conclusiones.append(f"Velocidad media {spd if spd is not None else 'N/D'} km/h y VAM {vam if vam is not None else 'N/D'} m/h.")
        conclusiones.append(f"Frecuencia cardíaca media registrada: {fc if fc is not None else 'N/D'} ppm.")
        mejorar = "Sin potenciómetro no se calculan NP, IF ni TSS; usa las zonas de FC para regular el esfuerzo en subidas."
        recomendacion = "En la próxima salida en bici, controla que la FC en subidas sostenidas no supere Z4."
    else:
        p_str = m.get("ritmo_medio_str") or "N/D"
        fc = m.get("fc_media")
        cv = m.get("estabilidad_ritmo_cv_pct")
        conclusiones.append(f"Sesión clasificada como {tipo} ({fuente}) con ritmo medio {p_str}.")
        conclusiones.append(f"Frecuencia cardíaca media: {fc if fc is not None else 'N/D'} ppm.")
        conclusiones.append(f"Estabilidad del ritmo: CV={cv if cv is not None else 'N/D'}% y deriva entre mitades={m.get('deriva_fc_mitades_bpm') if m.get('deriva_fc_mitades_bpm') is not None else 'N/D'} ppm.")

    while len(conclusiones) < 3:
        conclusiones.append("Datos verificados directamente desde el resumen estructurado de la sesión.")

    return {
        "conclusiones": conclusiones[:3],
        "punto_a_mejorar": mejorar,
        "recomendacion_siguiente_sesion": recomendacion,
        "datos_faltantes": avisos,
        "source_mode": mode,
    }


def generate_session_deep_interpretation(analysis_summary: Dict[str, Any]) -> Dict[str, Any]:
    """
    Paso 5: Interprets ONLY the structured session summary from Paso 3 (never raw streams or GPS).
    Returns 3 conclusions, 1 point to improve, and 1 recommendation for the next session of the same type.
    """
    compact_summary = sanitize_snapshot_for_gemini({
        "tipo": analysis_summary.get("tipo"),
        "fuente": analysis_summary.get("fuente"),
        "metricas": analysis_summary.get("metricas"),
        "calentamiento": analysis_summary.get("calentamiento"),
        "enfriamiento": analysis_summary.get("enfriamiento"),
        "avisos": analysis_summary.get("avisos"),
        "resumen_laps": [
            {
                "index": l.get("index"),
                "role": l.get("role"),
                "rep_num": l.get("rep_num"),
                "duration_sec": l.get("duration_sec"),
                "distance_m": l.get("distance_m"),
                "pace_str": l.get("pace_str"),
                "avg_hr": l.get("avg_hr"),
                "avg_power_w": l.get("avg_power_w"),
                "recovery_drop_60s_bpm": l.get("recovery_drop_60s_bpm"),
            }
            for l in (analysis_summary.get("series_o_laps") or [])[:25]
        ],
    })

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not HAS_GENAI or not api_key:
        return _deterministic_session_interpretation(compact_summary, mode="deterministic_no_key")

    system_instruction = (
        "Eres el analista fisiológico de AaronFit. Recibes ÚNICAMENTE el resumen estructurado de una sesión (nunca el stream crudo).\n"
        "REGLAS ESTRICTAS:\n"
        "1. Devuelve exactamente 3 conclusiones en 'conclusiones', 1 'punto_a_mejorar' y 1 'recomendacion_siguiente_sesion' del mismo tipo.\n"
        "2. PROHIBIDO citar cifras que no estén presentes en el JSON recibido.\n"
        "3. Si una métrica es null/None o está en 'avisos' (ej. sin potencia, sin FTP, sin FC), indícalo explícitamente en vez de suponerla."
    )

    try:
        client = genai.Client(api_key=api_key, http_options={"timeout": 15000})
        resp = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=f"Analiza este resumen estructurado de sesión:\n{json.dumps(compact_summary, ensure_ascii=False)}",
            config=types.GenerateContentConfig(
                system_instruction=system_instruction,
                response_mime_type="application/json",
                response_schema=SessionDeepInterpretationResponse,
                temperature=0.15,
            ),
        )
        parsed = json.loads(resp.text)
        validated = SessionDeepInterpretationResponse(**parsed).model_dump()
        validated["conclusiones"] = (validated.get("conclusiones") or [])[:3]
        validated["source_mode"] = "gemini_live"
        return validated
    except Exception as e:
        print(f"[AI Coach Session] Gemini fallback triggered: {e}")
        return _deterministic_session_interpretation(compact_summary, mode="deterministic_fallback_on_error")


class PostWorkoutIntelligenceResponse(BaseModel):
    headline: str = Field(..., description="Titular breve (max 12 palabras) resumiendo la sesión.")
    summary: str = Field(..., description="Resumen claro de 2-3 frases comparando la sesión con la ventana de 30 días sin inventar cifras.")
    next_step: str = Field(..., description="Recomendación práctica breve de recuperación o siguiente paso.")


def generate_post_workout_intelligence(
    intel_ctx: Dict[str, Any],
    use_gemini: bool = True,
) -> Dict[str, Any]:
    """
    Generates Strava Athlete Intelligence-style post-workout takeaway strictly grounded in
    build_post_workout_intelligence() numbers, with deterministic fallback.
    """
    milestones = intel_ctx.get("milestones") or []
    sport = intel_ctx.get("sport") or "Entrenamiento"
    headline_det = milestones[0] if milestones else f"Resumen de {sport} ({intel_ctx.get('date') or ''})"
    next_det = (
        "Hidratación y descanso suave antes de la próxima sesión de calidad."
        if (intel_ctx.get("deltas_vs_30d") or {}).get("load_pct", 0) and (intel_ctx.get("deltas_vs_30d") or {}).get("load_pct", 0) > 15
        else "Mantén tu progresión habitual según sensaciones y descanso."
    )
    base_result = {
        **intel_ctx,
        "headline": headline_det,
        "summary": intel_ctx.get("deterministic_summary") or "",
        "next_step": next_det,
        "source_mode": "deterministic_fallback",
    }

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not use_gemini or not HAS_GENAI or not api_key:
        return base_result

    compact = sanitize_snapshot_for_gemini({
        "sport": intel_ctx.get("sport"),
        "date": intel_ctx.get("date"),
        "sample_count_30d": intel_ctx.get("sample_count_30d"),
        "sample_sufficient": intel_ctx.get("sample_sufficient"),
        "session_metrics": intel_ctx.get("session_metrics"),
        "baseline_30d": intel_ctx.get("baseline_30d"),
        "deltas_vs_30d": intel_ctx.get("deltas_vs_30d"),
        "milestones": milestones,
    })
    system_instruction = (
        "Eres el analista deportivo de AaronFit. Redacta un resumen breve tipo Athlete Intelligence.\n"
        "REGLAS ESTRICTAS:\n"
        "1. Cita ÚNICAMENTE cifras presentes en el JSON recibido.\n"
        "2. Si sample_sufficient es false, indica que la muestra de 30 días es insuficiente y NO inventes tendencias.\n"
        "3. No prescribas planes ni modifiques el calendario."
    )
    try:
        client = genai.Client(api_key=api_key, http_options={"timeout": 12000})
        resp = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=f"Resume esta sesión y su comparativa de 30 días:\n{json.dumps(compact, ensure_ascii=False)}",
            config=types.GenerateContentConfig(
                system_instruction=system_instruction,
                response_mime_type="application/json",
                response_schema=PostWorkoutIntelligenceResponse,
                temperature=0.15,
            ),
        )
        parsed = json.loads(resp.text)
        validated = PostWorkoutIntelligenceResponse(**parsed).model_dump()
        return {
            **intel_ctx,
            "headline": validated["headline"],
            "summary": validated["summary"],
            "next_step": validated["next_step"],
            "source_mode": "gemini_live",
        }
    except Exception as e:
        print(f"[AI Coach Intelligence] Gemini fallback triggered: {e}")
        return base_result


class WellnessCoachResponse(BaseModel):
    estado_diario: str = Field(..., description="Estado de preparación del día (RECUPERACIÓN FAVORABLE, ESTADO NORMAL, PRECAUCIÓN / FATIGA, DATOS INSUFICIENTES).")
    lectura_descanso: str = Field(..., description="Análisis del sueño nocturno frente a la media personal de 7 y 28 días.")
    lectura_recuperacion: str = Field(..., description="Análisis de HRV, FC en reposo, Body Battery y estrés frente al histórico individual.")
    lectura_movilidad_y_carga: str = Field(..., description="Relación entre pasos/movilidad cotidiana y carga deportiva (CTL/ATL/TSB).")
    recomendacion_entrenamiento_hoy: str = Field(..., description="Si es razonable mantener o adaptar la sesión prevista hoy, sin modificar el plan automáticamente.")
    respuesta_pregunta: Optional[str] = Field(default=None, description="Respuesta directa si el usuario formuló una pregunta específica.")
    fuentes_citadas: List[str] = Field(default_factory=list, description="Separación explícita: Garmin real, cálculo AaronFit y check-in subjetivo.")
    datos_faltantes: List[str] = Field(default_factory=list, description="Métricas no disponibles hoy.")


def _deterministic_wellness_interpretation(
    wellness_snapshot: Dict[str, Any],
    question: Optional[str] = None,
    mode: str = "deterministic_fallback",
) -> Dict[str, Any]:
    readiness = wellness_snapshot.get("readiness") or {}
    trends = wellness_snapshot.get("trends_7d_vs_28d") or {}
    slp = trends.get("sleep") or {}
    mob = trends.get("mobility") or {}
    rec = trends.get("recovery") or {}
    chk = wellness_snapshot.get("subjective_checkin") or {}
    sug = readiness.get("sugerencia_plan") or {}

    estado = readiness.get("estado") or "DATOS INSUFICIENTES"
    missing = list(readiness.get("datos_faltantes") or [])

    slp_last = slp.get("last_night_hours")
    slp_7 = slp.get("avg_hours_7d")
    slp_28 = slp.get("avg_hours_28d")
    slp_scr = slp.get("last_night_score")
    if slp_last is not None:
        lectura_descanso = (
            f"Última noche: {slp_last} h (Garmin real"
            + (f", puntuación {slp_scr}/100" if slp_scr is not None else "")
            + f") frente a tu media calculada de 7 días ({slp_7 if slp_7 is not None else 'N/D'} h) y 28 días ({slp_28 if slp_28 is not None else 'N/D'} h)."
        )
    else:
        lectura_descanso = "Sin datos de sueño nocturno registrados hoy en Garmin."

    hrv_last = rec.get("hrv_last_night")
    hrv_28 = rec.get("hrv_baseline_28d")
    rhr_today = rec.get("resting_hr_today")
    rhr_28 = rec.get("resting_hr_baseline_28d")
    bb_max = rec.get("body_battery_max_today")
    if any(x is not None for x in (hrv_last, rhr_today, bb_max)):
        lectura_rec = (
            f"HRV nocturna: {hrv_last if hrv_last is not None else 'N/D'} ms (referencia personal 28d AaronFit: {hrv_28 if hrv_28 is not None else 'N/D'} ms); "
            f"FC reposo: {rhr_today if rhr_today is not None else 'N/D'} ppm (base 28d: {rhr_28 if rhr_28 is not None else 'N/D'} ppm); "
            f"Body Battery máx: {bb_max if bb_max is not None else 'N/D'}/100."
        )
    else:
        lectura_rec = "Sin mediciones de HRV, FC en reposo ni Body Battery disponibles para hoy."

    steps_today = mob.get("today_steps")
    steps_7 = mob.get("avg_steps_7d")
    steps_28 = mob.get("avg_steps_28d")
    tsb = ((readiness.get("metricas_justificativas") or {}).get("aaronfit_calculado") or {}).get("tsb_banister_ewma")
    lectura_mob = (
        f"Pasos hoy: {steps_today if steps_today is not None else 'N/D'} (media 7d: {steps_7 if steps_7 is not None else 'N/D'}, 28d: {steps_28 if steps_28 is not None else 'N/D'}). "
        f"Balance de carga deportiva (TSB Banister EWMA AaronFit): {tsb if tsb is not None else 'N/D'}."
    )

    fuentes = ["Garmin Connect (sueño, pasos, HRV, FC reposo, Body Battery)", "AaronFit (medias 7d/28d, referencias personales y TSB)"]
    if chk and any(chk.get(k) is not None for k in ("energy", "sleep_quality", "muscle_fatigue", "general_feeling")):
        fuentes.append(f"Check-in subjetivo del usuario (energía {chk.get('energy')}/5, fatiga {chk.get('muscle_fatigue')}/5)")

    ans = None
    if question:
        ans = f"{readiness.get('recomendacion') or ''} {lectura_descanso} {lectura_rec}".strip()

    return {
        "estado_diario": estado,
        "lectura_descanso": lectura_descanso,
        "lectura_recuperacion": lectura_rec,
        "lectura_movilidad_y_carga": lectura_mob,
        "recomendacion_entrenamiento_hoy": sug.get("mensaje") or readiness.get("recomendacion") or "Sin recomendación.",
        "respuesta_pregunta": ans,
        "fuentes_citadas": fuentes,
        "datos_faltantes": missing,
        "source_mode": mode,
    }


_WELLNESS_AI_CACHE: Dict[str, Any] = {"key": None, "expires_at": 0.0, "data": None}


def generate_wellness_and_readiness_interpretation(
    wellness_snapshot: Dict[str, Any],
    question: Optional[str] = None,
    use_cache: bool = True,
    cache_ttl_sec: int = 1800,
) -> Dict[str, Any]:
    """
    Section 7: Grounded Gemini interpretation for Daily Wellness, Mobility & Readiness.
    Strictly separates Garmin measurements, AaronFit calculations, and subjective check-in data.
    Never invents missing values or emits medical diagnoses.
    """
    sanitized = sanitize_snapshot_for_gemini(wellness_snapshot)
    cache_key = None
    now = time.time()
    if use_cache and not question:
        cache_key = json.dumps(
            {
                "date": sanitized.get("date"),
                "readiness": (sanitized.get("readiness") or {}).get("estado"),
                "garmin": sanitized.get("garmin_real"),
                "checkin": sanitized.get("subjetivo_usuario"),
            },
            sort_keys=True,
        )
        if _WELLNESS_AI_CACHE["key"] == cache_key and now < _WELLNESS_AI_CACHE["expires_at"] and _WELLNESS_AI_CACHE["data"]:
            perf_monitor.mark_cache_hit(True)
            return _WELLNESS_AI_CACHE["data"]
        try:
            import database
            raw_db = database.get_setting("wellness_ai_cache_v1")
            if raw_db:
                db_obj = json.loads(raw_db)
                if (
                    isinstance(db_obj, dict)
                    and db_obj.get("key") == cache_key
                    and now < float(db_obj.get("expires_at") or 0)
                    and isinstance(db_obj.get("data"), dict)
                ):
                    _WELLNESS_AI_CACHE.update({"key": cache_key, "expires_at": float(db_obj["expires_at"]), "data": db_obj["data"]})
                    perf_monitor.mark_cache_hit(True)
                    return db_obj["data"]
        except Exception:
            pass

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not HAS_GENAI or not api_key:
        return _deterministic_wellness_interpretation(sanitized, question=question, mode="deterministic_no_key")

    system_instruction = (
        "Eres el entrenador personal integral de AaronFit. Analizas descanso, recuperación fisiológica, movilidad diaria y carga deportiva.\n"
        "REGLAS ESTRICTAS:\n"
        "1. Cita ÚNICAMENTE métricas reales presentes en el JSON y menciona los periodos comparados (última noche vs 7 días vs 28 días).\n"
        "2. Separa expresamente qué datos provienen de Garmin, cuáles son cálculos propios de AaronFit (medias 7d/28d, TSB) y cuáles del check-in subjetivo.\n"
        "3. Reconoce explícitamente cualquier dato que falte en 'datos_faltantes'. Prohibido inventar mediciones o asumir 0 cuando es null.\n"
        "4. No emitas diagnósticos médicos ni uses una única métrica aislada para conclusiones contundentes.\n"
        "5. No confundas un día de pocos pasos con mala recuperación fisiológica."
    )
    prompt_text = f"Analiza este resumen de bienestar y preparación diaria:\n{json.dumps(sanitized, ensure_ascii=False)}"
    if question:
        prompt_text += f"\n\nPregunta específica del atleta: {question}"

    try:
        with perf_monitor.measure_stage("gemini_ms"):
            client = genai.Client(api_key=api_key, http_options={"timeout": 15000})
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt_text,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    response_mime_type="application/json",
                    response_schema=WellnessCoachResponse,
                    temperature=0.15,
                ),
            )
        parsed = json.loads(resp.text)
        validated = WellnessCoachResponse(**parsed).model_dump()
        validated["source_mode"] = "gemini_live"
        if use_cache and cache_key:
            _WELLNESS_AI_CACHE.update({"key": cache_key, "expires_at": now + cache_ttl_sec, "data": validated})
            try:
                import database
                database.set_setting(
                    "wellness_ai_cache_v1",
                    json.dumps({"key": cache_key, "expires_at": now + cache_ttl_sec, "data": validated}, ensure_ascii=False),
                )
            except Exception:
                pass
        return validated
    except Exception as e:
        print(f"[AI Coach Wellness] Gemini fallback triggered: {e}")
        return _deterministic_wellness_interpretation(sanitized, question=question, mode="deterministic_fallback_on_error")


# ==============================================================================
# AARONFIT 2.0 — GEMINI COACH V1 (GROUNDED, EVIDENCE-BACKED INTERPRETATION)
# ==============================================================================

class NextWorkoutRecommendation(BaseModel):
    titulo: str = Field(..., description="Título claro del siguiente entrenamiento recomendado.")
    disciplina: Literal["Carrera", "Ciclismo", "Fuerza", "Descanso"] = Field(..., description="Disciplina recomendada.")
    duracion_min: Optional[int] = Field(default=None, description="Duración sugerida en minutos o null si es descanso.")
    intensidad_objetivo: str = Field(..., description="Zona o ritmo objetivo basado en datos reales.")
    justificacion: str = Field(..., description="Justificación respaldada por métricas y periodos concretos.")


class CoachConfidence(BaseModel):
    nivel: Literal["alta", "media", "baja"] = Field(..., description="Nivel de confianza según cobertura y calidad de los datos.")
    motivo: str = Field(..., description="Explicación breve de por qué la confianza es alta, media o baja.")


class GeminiCoachV1Response(BaseModel):
    observaciones: List[str] = Field(default_factory=list, description="Hechos observables directamente en el contexto JSON.")
    evidencias: List[str] = Field(default_factory=list, description="Cifras, fechas, ventanas y deltas concretos que respaldan las observaciones.")
    interpretacion: str = Field(..., description="Explicación del estado deportivo, evolución 6s vs 6s previas, carga/recuperación o respuesta a la pregunta.")
    recomendacion_siguiente_entrenamiento: NextWorkoutRecommendation
    confianza: CoachConfidence
    limitaciones: List[str] = Field(default_factory=list, description="Limitaciones explícitas y métricas ausentes (null) sin inventar valores.")


def _deterministic_coach_v1(
    ctx: Dict[str, Any],
    question: Optional[str] = None,
    mode: str = "deterministic_fallback",
) -> Dict[str, Any]:
    """Produces a strictly data-grounded Coach v1 response when Gemini is unavailable or fails."""
    perfil = ctx.get("perfil_y_objetivos") or {}
    w6 = ctx.get("ultimas_6_semanas") or {}
    comp6 = ctx.get("comparacion_6_semanas_anteriores") or {}
    deltas6 = comp6.get("deltas") or {}
    load = ctx.get("carga_y_recuperacion") or {}
    eff = ctx.get("eficiencia_aerobica") or {}
    wellness = ctx.get("sueno_y_bienestar")
    meta = ctx.get("metadatos_metricas") or {}

    acts_6w = int(w6.get("activities_count") or 0)
    dist_6w = w6.get("distance_km")
    dur_6w = w6.get("duration_min")
    pace_6w_str = w6.get("run_avg_pace_str")
    hr_6w = w6.get("avg_hr")

    load_q = load.get("sample_quality", "insufficient")
    load_available = bool(load.get("disponible")) and load_q != "insufficient"
    ctl = load.get("ctl") if load_available else None
    atl = load.get("atl") if load_available else None
    tsb = load.get("tsb") if load_available else None

    threshold_pace_sec = perfil.get("umbral_ritmo_sec_per_km")
    has_validated_threshold = threshold_pace_sec is not None and float(threshold_pace_sec) > 0

    observaciones: List[str] = []
    evidencias: List[str] = []
    limitaciones: List[str] = []

    if acts_6w == 0:
        observaciones.append("No hay actividades registradas en las últimas 6 semanas dentro del contexto actual.")
        limitaciones.append("Sin actividades en las últimas 6 semanas para comparar volumen, ritmo o eficiencia.")
    else:
        p_curr = w6.get("periodo") or {}
        observaciones.append(
            f"En las últimas 6 semanas ({p_curr.get('start')} a {p_curr.get('end')}) acumulas {acts_6w} sesiones"
            + (f" y {dist_6w} km ({dur_6w} min)." if dist_6w is not None else ".")
        )
        evidencias.append(
            f"Últimas 6 semanas: {acts_6w} actividades, {dist_6w if dist_6w is not None else 'N/D'} km, "
            f"ritmo medio carrera {pace_6w_str or 'N/D'}, FC media {hr_6w if hr_6w is not None else 'N/D'} ppm."
        )

    if comp6.get("sample_quality") == "reliable" and deltas6:
        p_prev = comp6.get("periodo_previo") or {}
        dist_pct = deltas6.get("distance_pct")
        pace_diff = deltas6.get("run_pace_sec_diff")
        observaciones.append(
            f"Frente a las 6 semanas anteriores ({p_prev.get('start')} a {p_prev.get('end')}), "
            f"la variación de distancia es {dist_pct if dist_pct is not None else 'N/D'}%."
        )
        evidencias.append(
            f"Delta 6s vs 6s previas: distancia {deltas6.get('distance_km_diff')} km "
            f"({dist_pct if dist_pct is not None else 'N/D'}%), ritmo carrera {pace_diff if pace_diff is not None else 'N/D'} s/km."
        )
    else:
        limitaciones.append("Muestra insuficiente en alguna de las dos ventanas de 6 semanas para comparar tendencias con fiabilidad.")

    if load_available and ctl is not None and atl is not None and tsb is not None:
        observaciones.append(f"Carga AaronFit Engine (Banister EWMA, calidad {load_q}): CTL={ctl}, ATL={atl}, TSB={tsb}.")
        evidencias.append(f"Carga a fecha {load.get('fecha')}: CTL={ctl}, ATL={atl}, TSB={tsb} ({load.get('recent_42d_active_days')} días activos/42d).")
    else:
        observaciones.append(f"Estado de carga (CTL/ATL/TSB) no disponible con fiabilidad suficiente (sample_quality={load_q}, días activos 42d={load.get('recent_42d_active_days', 0)}).")
        limitaciones.append(f"Métricas CTL/ATL/TSB no disponibles o insuficientes (sample_quality={load_q}): no se pueden extraer conclusiones de carga ni fatiga EWMA.")

    if eff.get("status") == "ok" and eff.get("comparable") is True:
        evidencias.append(f"Eficiencia aeróbica (42d vs 42d): cambio {eff.get('ef_change_pct')}% ({eff.get('conclusion')}).")
    elif eff.get("status") == "ok":
        limitaciones.append(f"Eficiencia aeróbica inconclusa por baja comparabilidad de FC ({eff.get('conclusion')}).")
    else:
        limitaciones.append("Eficiencia aeróbica con muestra insuficiente (<3 carreras comparables con FC por ventana de 42 días).")

    if not has_validated_threshold:
        limitaciones.append("Sin umbral de ritmo validado en perfil: la intensidad recomendada se expresa por esfuerzo percibido, no por ritmo objetivo.")

    if wellness is None:
        limitaciones.append("Sin datos de sueño ni bienestar registrados para la fecha de referencia (valores ausentes en null).")
    else:
        if wellness.get("hrv_ms") is None:
            limitaciones.append("HRV ausente (null): no se dispone de variabilidad cardíaca para confirmar recuperación autonómica.")
        evidencias.append(
            f"Bienestar ({wellness.get('fecha')}): sueño={wellness.get('sleep_hours') if wellness.get('sleep_hours') is not None else 'null'} h, "
            f"FC reposo={wellness.get('resting_hr') if wellness.get('resting_hr') is not None else 'null'} ppm, "
            f"readiness={((wellness.get('readiness') or {}).get('estado')) or 'null'}."
        )

    # Intensity guidance: NEVER invent a Z2 pace without a validated threshold
    if has_validated_threshold:
        tp_min = int(float(threshold_pace_sec) // 60)
        tp_sec = int(round(float(threshold_pace_sec) % 60))
        intensidad_suave = f"Esfuerzo aeróbico suave Z2 (umbral validado {tp_min}:{tp_sec:02d} min/km)"
    else:
        intensidad_suave = "Esfuerzo suave y conversacional (RPE 3-4/10, sin ritmo objetivo fijo por ausencia de umbral validado)"

    # Next workout recommendation strictly grounded in available metrics
    if wellness and ((wellness.get("readiness") or {}).get("estado") == "descanso_recomendado"):
        rec = NextWorkoutRecommendation(
            titulo="Descanso activo o pausa completa",
            disciplina="Descanso",
            duracion_min=None,
            intensidad_objetivo="Recuperación",
            justificacion=f"Readiness en 'descanso_recomendado' ({wellness.get('fecha')}) y prioridad de recuperación fisiológica.",
        )
    elif load_available and tsb is not None and tsb < -12:
        rec = NextWorkoutRecommendation(
            titulo="Rodaje suave regenerativo por esfuerzo",
            disciplina="Carrera",
            duracion_min=35,
            intensidad_objetivo=intensidad_suave,
            justificacion=f"TSB calculado={tsb} (< -12) indica fatiga aguda elevada; conviene reducir intensidad manteniendo hábito aeróbico.",
        )
    elif acts_6w == 0 or not load_available:
        rec = NextWorkoutRecommendation(
            titulo="Sesión aeróbica suave de toma de contacto",
            disciplina="Carrera",
            duracion_min=30,
            intensidad_objetivo="Esfuerzo suave y conversacional (RPE 3-4/10; sin intensidad específica por datos insuficientes)",
            justificacion=(
                "No hay datos suficientes de carga EWMA (CTL/ATL/TSB no disponibles) para prescribir carga específica; "
                "se prioriza sesión suave de control hasta acumular más registros."
            ),
        )
    else:
        if tsb is not None and atl is not None and ctl is not None and atl > ctl and tsb < 0:
            load_desc = f"Carga aguda superior a la crónica (CTL={ctl}, ATL={atl}, TSB={tsb})"
        else:
            load_desc = f"Carga registrada (CTL={ctl}, ATL={atl}, TSB={tsb})"
        rec = NextWorkoutRecommendation(
            titulo="Rodaje aeróbico continuo suave",
            disciplina="Carrera",
            duracion_min=45,
            intensidad_objetivo=intensidad_suave,
            justificacion=f"{load_desc} y volumen reciente de {dist_6w} km en 6 semanas.",
        )

    conf_level: Literal["alta", "media", "baja"] = "alta"
    conf_reason = "Cobertura sólida en actividades, comparación de 6 semanas y carga EWMA."
    if acts_6w == 0 or not load_available:
        conf_level = "baja"
        conf_reason = "Faltan actividades recientes o días activos suficientes en la ventana de 42 días (CTL/ATL/TSB no disponibles)."
    elif wellness is None or not (meta.get("sueno_y_bienestar") or {}).get("hrv_disponible") or eff.get("status") != "ok":
        conf_level = "media"
        conf_reason = "Datos históricos consistentes, pero faltan métricas fisiológicas complementarias (p. ej. HRV, umbral validado o streams)."

    load_interp = (
        f"Carga actual: CTL={ctl}, ATL={atl}, TSB={tsb}."
        if (load_available and ctl is not None and atl is not None and tsb is not None)
        else f"Carga actual: no disponible con fiabilidad suficiente (sample_quality={load_q})."
    )
    interp_parts = [
        observaciones[0] if observaciones else "Sin observaciones suficientes.",
        load_interp,
    ]
    if question:
        interp_parts.append(f"Respecto a tu consulta ('{question}'): la respuesta se limita estrictamente a las métricas verificadas en el periodo {ctx.get('reference_date')}.")

    validated = GeminiCoachV1Response(
        observaciones=observaciones,
        evidencias=evidencias,
        interpretacion=" ".join(interp_parts),
        recomendacion_siguiente_entrenamiento=rec,
        confianza=CoachConfidence(nivel=conf_level, motivo=conf_reason),
        limitaciones=limitaciones,
    ).model_dump()
    validated["source_mode"] = mode
    validated["source_data_hash"] = ctx.get("source_data_hash")
    validated["schema_version"] = "gemini_coach_v1"
    return validated


def generate_gemini_coach_v1(
    context_v1: Dict[str, Any],
    question: Optional[str] = None,
    athlete_id: str = "aaron",
    operation_type: Optional[str] = None,
    use_cache: bool = True,
    cache_ttl_sec: int = 1800,
) -> Dict[str, Any]:
    """
    Generates a strictly grounded Gemini Coach v1 structured response from GeminiCoachContextV1.
    Uses multi-key cache keyed by (athlete_id, source_data_hash, operation_type, question, schema_version)
    and deterministic fallback when offline.
    """
    sanitized = sanitize_snapshot_for_gemini(context_v1)
    q_norm = " ".join((question or "").strip().lower().split())
    op_type = operation_type or ("ask" if q_norm else "briefing")
    aid = str(athlete_id or ((sanitized.get("memoria_deportiva") or {}).get("athlete_id")) or "aaron").strip() or "aaron"
    src_hash = str(sanitized.get("source_data_hash") or "")
    schema_ver = str(sanitized.get("schema_version") or "gemini_coach_context_v1")
    cache_key = hashlib.sha256(
        f"gemini_coach_v1|{schema_ver}|{aid}|{src_hash}|{op_type}|{q_norm}".encode("utf-8")
    ).hexdigest()
    db_cache_key = f"gemini_coach_v1_cache:{cache_key[:24]}"

    now = time.time()
    mem_entry = _COACH_V1_CACHE.get(cache_key)
    if use_cache and isinstance(mem_entry, dict) and now < float(mem_entry.get("expires_at") or 0) and isinstance(mem_entry.get("data"), dict):
        perf_monitor.mark_cache_hit(True)
        out = dict(mem_entry["data"])
        out["cache_hit"] = True
        return out

    if use_cache:
        try:
            import database
            raw_db = database.get_setting(db_cache_key)
            if raw_db:
                db_obj = json.loads(raw_db)
                if (
                    isinstance(db_obj, dict)
                    and db_obj.get("key") == cache_key
                    and now < float(db_obj.get("expires_at") or 0)
                    and isinstance(db_obj.get("data"), dict)
                ):
                    _COACH_V1_CACHE[cache_key] = {"expires_at": float(db_obj["expires_at"]), "data": db_obj["data"]}
                    perf_monitor.mark_cache_hit(True)
                    out = dict(db_obj["data"])
                    out["cache_hit"] = True
                    return out
        except Exception:
            pass

    if (sanitized.get("ultimas_6_semanas") or {}).get("activities_count", 0) == 0 and not (sanitized.get("carga_y_recuperacion") or {}).get("disponible"):
        res = _deterministic_coach_v1(sanitized, question=question, mode="insufficient_data")
        res["cache_hit"] = False
        return res

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not HAS_GENAI or not api_key:
        res = _deterministic_coach_v1(sanitized, question=question, mode="deterministic_no_key")
        res["cache_hit"] = False
        if use_cache:
            if len(_COACH_V1_CACHE) >= 32:
                _COACH_V1_CACHE.clear()
            _COACH_V1_CACHE[cache_key] = {"expires_at": now + cache_ttl_sec, "data": dict(res)}
        return res

    system_instruction = (
        "Eres Gemini Coach v1 de AaronFit, entrenador personal de Aarón (43 años, 1.83 m, 93 kg, mancuernas de 5 kg y cintas elásticas; NO realiza Yoga).\n"
        "REGLAS ESTRICTAS DE VERACIDAD:\n"
        "1. Usa EXCLUSIVAMENTE los valores presentes en el JSON GeminiCoachContextV1. PROHIBIDO inventar métricas, calcular cifras nuevas o extrapolar.\n"
        "2. Todo campo en null significa dato ausente: nunca lo trates como 0 ni lo rellenes; inclúyelo en 'limitaciones'.\n"
        "3. Separa claramente observaciones factuales, evidencias numéricas (con fechas/ventanas), interpretación, recomendación y limitaciones.\n"
        "4. No presentes hipótesis como diagnósticos médicos ni atribuyas causalidad sin evidencia directa.\n"
        "5. Justifica 'recomendacion_siguiente_entrenamiento' citando métricas y periodos concretos del JSON.\n"
        "6. En 'memoria_deportiva', distingue estrictamente datos_confirmados_usuario, datos_calculados_aaronfit, recomendaciones_previas_coach (no son hechos ni están necesariamente vigentes) e hipotesis_pendientes."
    )
    prompt_text = f"Analiza este contexto deportivo GeminiCoachContextV1:\n{json.dumps(sanitized, ensure_ascii=False)}"
    if q_norm:
        prompt_text += f"\n\nPregunta específica del atleta: {q_norm}"

    try:
        with perf_monitor.measure_stage("gemini_ms"):
            client = genai.Client(api_key=api_key, http_options={"timeout": 20000})
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt_text,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    response_mime_type="application/json",
                    response_schema=GeminiCoachV1Response,
                    temperature=0.2,
                ),
            )
        parsed = json.loads(resp.text)
        validated = GeminiCoachV1Response(**parsed).model_dump()
        validated["source_mode"] = "gemini_live"
        validated["source_data_hash"] = src_hash
        validated["schema_version"] = "gemini_coach_v1"
        validated["cache_hit"] = False
        if use_cache:
            db_ttl = max(cache_ttl_sec, 3600)
            if len(_COACH_V1_CACHE) >= 32:
                _COACH_V1_CACHE.clear()
            _COACH_V1_CACHE[cache_key] = {"expires_at": now + cache_ttl_sec, "data": dict(validated)}
            try:
                import database
                database.set_setting(
                    db_cache_key,
                    json.dumps({"key": cache_key, "expires_at": now + db_ttl, "data": validated}, ensure_ascii=False),
                )
            except Exception:
                pass
        return validated
    except Exception as e:
        print(f"[Gemini Coach v1] Gemini fallback triggered: {e}")
        res = _deterministic_coach_v1(sanitized, question=question, mode="deterministic_fallback_on_error")
        res["cache_hit"] = False
        return res



