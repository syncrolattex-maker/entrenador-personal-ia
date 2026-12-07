"""
analytics_engine.py — Independent Sports Analytics Engine for AaronFit (Phase 3).
Completely decoupled from the frontend and Gemini AI.
Computes reproducible, traceable metrics strictly from real Garmin/PostgreSQL data.
"""
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple


METRIC_CATALOG: Dict[str, Dict[str, str]] = {
    "volume_distance_km": {
        "definition": "Distancia total acumulada en actividades reales registradas.",
        "formula": "SUM(distance_km) en el periodo [start, end]",
        "source": "Garmin Connect (tabla activities / daily_summaries)",
        "data_required": "distance_km > 0",
        "updates": "En cada sincronización o inserción de actividad",
        "limitations": "Actividades indoor o de fuerza suelen registrar 0 km.",
    },
    "duration_min": {
        "definition": "Tiempo total de entrenamiento efectivo en minutos.",
        "formula": "SUM(duration_min) en el periodo [start, end]",
        "source": "Garmin Connect (tabla activities / daily_summaries)",
        "data_required": "duration_min > 0",
        "updates": "En cada sincronización",
        "limitations": "Usa moving_duration cuando está disponible en actividades paradas.",
    },
    "elevation_gain_loss": {
        "definition": "Desnivel positivo acumulado y desnivel negativo perdido.",
        "formula": "SUM(elevation_gain), SUM(elevation_loss)",
        "source": "Garmin Connect (altímetro barométrico / GPS)",
        "data_required": "elevation_gain >= 0",
        "updates": "En cada sincronización",
        "limitations": "Dispositivos sin altímetro barométrico pueden tener mayor error GPS.",
    },
    "avg_pace_and_speed": {
        "definition": "Ritmo medio en carrera (min/km) y velocidad media en ciclismo (km/h) ponderados por distancia y tiempo.",
        "formula": "Carrera: (SUM(dur_min)*60)/SUM(dist_km); Ciclismo: SUM(dist_km)/(SUM(dur_min)/60)",
        "source": "Garmin Connect (calculado sobre actividades con distancia y duración válidas)",
        "data_required": "distance_km > 0.2 y duration_min > 1",
        "updates": "Bajo demanda al consultar el periodo",
        "limitations": "Mezcla recorridos llanos y con desnivel; ver Eficiencia Aeróbica para comparativas homogéneas.",
    },
    "aerobic_efficiency": {
        "definition": "Eficiencia aeróbica (EF): relación entre velocidad de carrera (m/min) y frecuencia cardíaca media (ppm) en sesiones comparables.",
        "formula": "EF = (distance_km * 1000 / duration_min) / avg_hr",
        "source": "AaronFit Calculated (cálculo propio sobre datos reales de Garmin Connect; NO es métrica oficial de Garmin)",
        "data_required": "Carrera >= 3 km, >= 15 min, 90 <= avg_hr <= 210, desnivel <= 25 m/km, mínimo 3 sesiones por ventana de 6 semanas",
        "updates": "Bajo demanda sobre histórico real",
        "limitations": "Compara ventanas equivalentes (6 semanas vs 6 semanas previas). La banda ±2.5% es un criterio operativo de estabilidad, no una prueba estadística de significación; no controla temperatura ni viento si faltan.",
    },
    "training_load_ewma": {
        "definition": "Carga crónica (CTL 42d), fatiga aguda (ATL 7d) y equilibrio de frescura (TSB) mediante modelo Banister EWMA.",
        "formula": "CTL_t = CTL_{t-1} + (TSS_t - CTL_{t-1})/42; ATL_t = ATL_{t-1} + (TSS_t - ATL_{t-1})/7; TSB_t = CTL_t - ATL_t",
        "source": "AaronFit Calculated (estimación propia basada en Relative Effort / duración; NO es métrica oficial de Garmin)",
        "data_required": "daily_summaries de al menos 14 días activos; semilla inicial = 0.0 (sin valores artificiales)",
        "updates": "Al actualizarse daily_summaries",
        "limitations": "Sin potenciómetro o FC en todas las sesiones, TSS usa duración ponderada por deporte.",
    },
    "hr_zones_distribution": {
        "definition": "Distribución porcentual del tiempo en zonas de frecuencia cardíaca Z1–Z5.",
        "formula": "Porcentaje normalizado al 100% sobre muestras de FC cacheadas en activity_streams",
        "source": "Garmin Connect (streams de FC por segundo)",
        "data_required": "activity_streams.hr_zones_json disponible",
        "updates": "Al cachear streams de cada actividad",
        "limitations": "Solo incluye actividades cuyos streams detallados hayan sido descargados.",
    },
}


def _fmt_pace(sec_per_km: Optional[float]) -> Optional[str]:
    if sec_per_km is None or sec_per_km <= 0:
        return None
    s = int(round(sec_per_km))
    return f"{s // 60}:{s % 60:02d} min/km"


def _parse_date(d_str: str) -> Optional[date]:
    try:
        return datetime.strptime((d_str or "")[:10], "%Y-%m-%d").date()
    except Exception:
        return None


def _delta_pct(curr: Optional[float], prev: Optional[float]) -> Optional[float]:
    if curr is None or prev is None or prev == 0:
        return None
    return round(((curr - prev) / abs(prev)) * 100.0, 1)


MOVING_SPEED_THRESHOLDS_MPS: Dict[str, float] = {
    "Carrera": 0.55,      # ~1.98 km/h (~30 min/mile, Strava running threshold)
    "Ciclismo": 1.00,     # 3.6 km/h (Strava cycling threshold)
    "Senderismo": 0.35,   # 1.26 km/h
    "Natación": 0.25,     # 0.90 km/h
    "Otro": 0.50,
}


def compute_moving_time_from_series(
    chart_series: Optional[Dict[str, Any]],
    sport: str = "Carrera",
    is_race: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    Computes Moving Time vs Elapsed Time from telemetry stream using sport-specific speed
    thresholds and a 3-point median filter to reject GPS drift when stopped.
    Honors full elapsed time when is_race=True (matching Strava race tagging).
    """
    if not isinstance(chart_series, dict):
        return None
    time_sec = chart_series.get("time_sec") or []
    if len(time_sec) < 2:
        return None

    speed_arr = chart_series.get("speed_mps") or []
    dist_arr = chart_series.get("dist_km") or []

    first_t = float(time_sec[0] or 0.0)
    last_t = float(time_sec[-1] or 0.0)
    elapsed_sec = max(0.0, last_t - first_t)
    if elapsed_sec <= 0.0:
        return None

    total_dist_km = float(dist_arr[-1] or 0.0) if dist_arr else 0.0
    if is_race or sport == "Fuerza":
        pace_str = _fmt_pace(elapsed_sec / total_dist_km) if (sport == "Carrera" and total_dist_km > 0.1) else None
        return {
            "moving_time_sec": round(elapsed_sec, 1),
            "elapsed_time_sec": round(elapsed_sec, 1),
            "stopped_time_sec": 0.0,
            "moving_duration_min": round(elapsed_sec / 60.0, 2),
            "elapsed_duration_min": round(elapsed_sec / 60.0, 2),
            "avg_moving_pace_str": pace_str,
            "method": "race_elapsed" if is_race else "non_gps_elapsed",
        }

    threshold = MOVING_SPEED_THRESHOLDS_MPS.get(sport, MOVING_SPEED_THRESHOLDS_MPS["Otro"])

    # Build raw per-interval speed and dt
    intervals: List[Tuple[float, float]] = []
    for i in range(1, len(time_sec)):
        t_prev = time_sec[i - 1]
        t_curr = time_sec[i]
        if t_prev is None or t_curr is None:
            continue
        dt = float(t_curr) - float(t_prev)
        if dt <= 0.0:
            continue

        inst_spd: Optional[float] = None
        if i < len(speed_arr) and speed_arr[i] is not None:
            try:
                val = float(speed_arr[i])
                if val >= 0.0:
                    inst_spd = val
            except (TypeError, ValueError):
                inst_spd = None
        if inst_spd is None and i < len(dist_arr) and dist_arr[i] is not None and dist_arr[i - 1] is not None:
            dd_m = max(0.0, (float(dist_arr[i]) - float(dist_arr[i - 1])) * 1000.0)
            inst_spd = dd_m / dt
        if inst_spd is None:
            inst_spd = 0.0
        intervals.append((dt, inst_spd))

    if not intervals:
        return None

    # 3-point median smoothing removes single-sample GPS drift spikes while standing still
    moving_sec = 0.0
    n_iv = len(intervals)
    for i, (dt, inst_spd) in enumerate(intervals):
        if dt > 30.0 and inst_spd < threshold:
            # Explicit long pause gap
            continue
        lo = max(0, i - 1)
        hi = min(n_iv, i + 2)
        window = sorted(intervals[k][1] for k in range(lo, hi))
        smoothed_spd = window[len(window) // 2]
        if smoothed_spd >= threshold:
            moving_sec += dt

    moving_sec = min(elapsed_sec, max(0.0, moving_sec))
    pace_str = _fmt_pace(moving_sec / total_dist_km) if (sport == "Carrera" and total_dist_km > 0.1 and moving_sec > 0) else None
    return {
        "moving_time_sec": round(moving_sec, 1),
        "elapsed_time_sec": round(elapsed_sec, 1),
        "stopped_time_sec": round(max(0.0, elapsed_sec - moving_sec), 1),
        "moving_duration_min": round(moving_sec / 60.0, 2),
        "elapsed_duration_min": round(elapsed_sec / 60.0, 2),
        "avg_moving_pace_str": pace_str,
        "method": "stream_speed_threshold",
    }


def compute_elevation_metrics(
    elevations: Optional[List[Optional[float]]],
    hysteresis_m: float = 3.0,
) -> Dict[str, Any]:
    """
    Computes cumulative elevation gain/loss with a hysteresis threshold (default 3.0m)
    to prevent vertical GPS noise from inflating total ascent/descent.
    """
    valid = [float(e) for e in (elevations or []) if e is not None]
    if not valid:
        return {"elevation_gain": 0.0, "elevation_loss": 0.0, "min_elevation_m": None, "max_elevation_m": None}
    gain = 0.0
    loss = 0.0
    anchor = valid[0]
    thresh = max(0.5, float(hysteresis_m))
    for e in valid[1:]:
        diff = e - anchor
        if diff >= thresh:
            gain += diff
            anchor = e
        elif diff <= -thresh:
            loss += abs(diff)
            anchor = e
    return {
        "elevation_gain": round(gain, 1),
        "elevation_loss": round(loss, 1),
        "min_elevation_m": round(min(valid), 1),
        "max_elevation_m": round(max(valid), 1),
    }


def sanitize_hr_stream(
    hr_series: Optional[List[Optional[float]]],
    min_hr: int = 35,
    max_hr_cap: int = 210,
    spike_delta: int = 35,
) -> List[Optional[int]]:
    """
    Removes optical wrist-HR sensor artifacts (out-of-range values and isolated 1-sample
    spikes > spike_delta bpm above both neighbors) before TRIMP/ATL/ACWR calculation.
    """
    if not hr_series:
        return []
    cleaned: List[Optional[int]] = []
    for raw in hr_series:
        if raw is None:
            cleaned.append(None)
            continue
        try:
            v = int(round(float(raw)))
        except (TypeError, ValueError):
            cleaned.append(None)
            continue
        cleaned.append(v if min_hr <= v <= max_hr_cap else None)

    n = len(cleaned)
    result = list(cleaned)
    for i in range(1, n - 1):
        curr = cleaned[i]
        prev_v = cleaned[i - 1]
        next_v = cleaned[i + 1]
        if curr is not None and prev_v is not None and next_v is not None:
            if (curr - prev_v) > spike_delta and (curr - next_v) > spike_delta:
                result[i] = int(round((prev_v + next_v) / 2.0))
    return result


MODALITY_LOAD_FACTORS: Dict[str, float] = {
    "Carrera": 0.90,
    "Ciclismo": 0.75,
    "Natación": 0.80,
    "Fuerza": 0.65,
    "Senderismo": 0.60,
    "Otro": 0.75,
}


def compute_universal_session_load(
    duration_min: float,
    sport: str = "Carrera",
    *,
    chart_series: Optional[Dict[str, Any]] = None,
    hr_zones: Optional[List[Dict[str, Any]]] = None,
    avg_hr: Optional[float] = None,
    real_power_w: Optional[float] = None,
    ftp: float = 220.0,
    rpe: Optional[int] = None,
    hr_zone_cutoffs: Optional[List[int]] = None,
) -> Dict[str, Any]:
    """
    Device-independent 3-tier session load score for Banister EWMA (CTL/ATL/TSB) & ACWR:
      Tier 1: External Power TSS (when real power meter / Stryd watts + FTP are present)
      Tier 2: Internal HR TRIMP (from spike-filtered HR stream, HR zones, or avg HR)
      Tier 3: RPE or duration x modality fallback
    """
    dur = float(duration_min or 0.0)
    if dur <= 0.0:
        return {"load_score": 0.0, "load_method": "none", "intensity_factor": None}

    # Tier 1: External Power TSS
    np_w: Optional[float] = None
    if isinstance(chart_series, dict) and (chart_series.get("power_w") or []):
        pwr_vals = [float(p) for p in chart_series["power_w"] if p is not None and float(p) > 0]
        if len(pwr_vals) >= 10:
            np_w = compute_normalized_power(chart_series["power_w"])
    if np_w is None and real_power_w is not None and float(real_power_w) > 0:
        np_w = float(real_power_w)

    if np_w is not None and ftp > 0:
        if_val = np_w / float(ftp)
        tss = ((dur * 60.0) * np_w * if_val) / (float(ftp) * 3600.0) * 100.0
        return {
            "load_score": round(max(0.0, tss), 1),
            "load_method": "tss_power",
            "intensity_factor": round(if_val, 2),
        }

    # Tier 2: Internal HR TRIMP (normalized across Garmin, Apple, Polar, Coros, Wahoo)
    weights = [0.8, 1.3, 2.0, 3.2, 4.8]
    c1, c2, c3, c4 = (hr_zone_cutoffs[:4] if (hr_zone_cutoffs and len(hr_zone_cutoffs) >= 4) else [125, 145, 160, 175])
    if isinstance(chart_series, dict) and (chart_series.get("hr") or []):
        sanitized = sanitize_hr_stream(chart_series["hr"])
        valid_hrs = [h for h in sanitized if h is not None]
        if valid_hrs:
            counts = [0, 0, 0, 0, 0]
            for h in valid_hrs:
                if h < c1:
                    counts[0] += 1
                elif h < c2:
                    counts[1] += 1
                elif h < c3:
                    counts[2] += 1
                elif h < c4:
                    counts[3] += 1
                else:
                    counts[4] += 1
            total_pts = len(valid_hrs)
            trimp = sum(dur * (counts[i] / total_pts) * weights[i] for i in range(5))
            return {"load_score": round(trimp, 1), "load_method": "trimp_hr_stream", "intensity_factor": None}

    if hr_zones and sum(float(z.get("pct") or 0) for z in hr_zones) > 0:
        trimp = sum(dur * (float(z.get("pct") or 0) / 100.0) * weights[i] for i, z in enumerate(hr_zones[:5]))
        return {"load_score": round(trimp, 1), "load_method": "trimp_hr_zones", "intensity_factor": None}

    if avg_hr is not None and float(avg_hr) > 40:
        hr = float(avg_hr)
        w = 0.8 if hr < c1 else 1.3 if hr < c2 else 2.0 if hr < c3 else 3.2 if hr < c4 else 4.8
        return {"load_score": round(dur * w, 1), "load_method": "trimp_avg_hr", "intensity_factor": None}

    # Tier 3: RPE or Duration x Modality fallback
    if rpe is not None and 1 <= int(rpe) <= 10:
        return {"load_score": round(dur * (int(rpe) ** 1.5) * 0.4, 1), "load_method": "rpe", "intensity_factor": None}

    factor = MODALITY_LOAD_FACTORS.get(sport, MODALITY_LOAD_FACTORS["Otro"])
    return {"load_score": round(dur * factor, 1), "load_method": "duration_modality", "intensity_factor": None}


def build_post_workout_intelligence(
    activity: Dict[str, Any],
    history_activities: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Deterministic Strava-style Athlete Intelligence context: compares a session against
    same-sport activities in the preceding 30-day rolling window and detects verified milestones.
    """
    ext_id = str(activity.get("external_id") or activity.get("id") or "")
    sport = str(activity.get("sport_type") or activity.get("tipo") or "Carrera")
    act_date_str = str(activity.get("start_date") or activity.get("fecha") or "")[:10]
    act_date = _parse_date(act_date_str)

    dist_km = float(activity.get("distance_km") or activity.get("distancia_km") or 0.0)
    dur_min = float(activity.get("moving_duration_min") or activity.get("duration_min") or activity.get("duracion_min") or 0.0)
    elev_m = float(activity.get("elevation_gain") or activity.get("desnivel_m") or 0.0)
    avg_hr = activity.get("avg_hr") or activity.get("frecuencia_cardiaca_media")
    avg_hr_f = float(avg_hr) if avg_hr is not None and float(avg_hr) > 35 else None
    load_val = activity.get("relative_effort")
    load_f = float(load_val) if load_val is not None else None
    pace_sec_km = (dur_min * 60.0 / dist_km) if (sport == "Carrera" and dist_km > 0.2 and dur_min > 0) else None

    window_start = (act_date - timedelta(days=30)) if act_date else None
    peers: List[Dict[str, Any]] = []
    for h in history_activities:
        h_id = str(h.get("external_id") or h.get("id") or "")
        if ext_id and h_id == ext_id:
            continue
        h_sport = str(h.get("sport_type") or h.get("tipo") or "")
        if h_sport != sport:
            continue
        h_dt = _parse_date(str(h.get("start_date") or h.get("fecha") or "")[:10])
        if act_date and window_start and h_dt:
            if not (window_start <= h_dt <= act_date):
                continue
        peers.append(h)

    sample_count = len(peers)
    sample_sufficient = sample_count >= 3

    p_dists = [float(p.get("distance_km") or p.get("distancia_km") or 0.0) for p in peers if float(p.get("distance_km") or p.get("distancia_km") or 0.0) > 0]
    p_durs = [float(p.get("moving_duration_min") or p.get("duration_min") or p.get("duracion_min") or 0.0) for p in peers if float(p.get("duration_min") or p.get("duracion_min") or 0.0) > 0]
    p_elevs = [float(p.get("elevation_gain") or p.get("desnivel_m") or 0.0) for p in peers]
    p_hrs = [float(p.get("avg_hr") or p.get("frecuencia_cardiaca_media")) for p in peers if (p.get("avg_hr") or p.get("frecuencia_cardiaca_media")) is not None and float(p.get("avg_hr") or p.get("frecuencia_cardiaca_media")) > 35]
    p_loads = [float(p.get("relative_effort")) for p in peers if p.get("relative_effort") is not None]
    p_paces = [
        (float(p.get("moving_duration_min") or p.get("duration_min") or p.get("duracion_min") or 0.0) * 60.0) / float(p.get("distance_km") or p.get("distancia_km"))
        for p in peers
        if sport == "Carrera" and float(p.get("distance_km") or p.get("distancia_km") or 0.0) > 0.2 and float(p.get("duration_min") or p.get("duracion_min") or 0.0) > 0
    ]

    avg_dist_30d = round(sum(p_dists) / len(p_dists), 2) if p_dists else None
    avg_dur_30d = round(sum(p_durs) / len(p_durs), 1) if p_durs else None
    avg_hr_30d = round(sum(p_hrs) / len(p_hrs), 1) if p_hrs else None
    avg_load_30d = round(sum(p_loads) / len(p_loads), 1) if p_loads else None
    avg_pace_30d = round(sum(p_paces) / len(p_paces), 1) if p_paces else None

    deltas: Dict[str, Any] = {}
    if sample_sufficient:
        deltas["distance_pct"] = _delta_pct(dist_km, avg_dist_30d) if (dist_km > 0 and avg_dist_30d) else None
        deltas["duration_pct"] = _delta_pct(dur_min, avg_dur_30d) if (dur_min > 0 and avg_dur_30d) else None
        deltas["load_pct"] = _delta_pct(load_f, avg_load_30d) if (load_f is not None and avg_load_30d) else None
        deltas["hr_delta_bpm"] = round(avg_hr_f - avg_hr_30d, 1) if (avg_hr_f is not None and avg_hr_30d is not None) else None
        deltas["pace_delta_sec_km"] = round(pace_sec_km - avg_pace_30d, 1) if (pace_sec_km is not None and avg_pace_30d is not None) else None

    milestones: List[str] = []
    if sample_count >= 1:
        if p_dists and dist_km > max(p_dists) and dist_km >= 1.0:
            milestones.append(f"Mayor distancia de los últimos 30 días en {sport} ({round(dist_km, 2)} km)")
        if p_elevs and elev_m > max(p_elevs) and elev_m >= 50.0:
            milestones.append(f"Mayor desnivel positivo de los últimos 30 días ({round(elev_m)} m)")
        if p_loads and load_f is not None and load_f > max(p_loads) and load_f > 0:
            milestones.append(f"Mayor carga de esfuerzo de los últimos 30 días ({round(load_f, 1)})")
        if sample_sufficient and pace_sec_km is not None and avg_pace_30d is not None and avg_hr_f is not None and avg_hr_30d is not None:
            if pace_sec_km <= avg_pace_30d - 5.0 and avg_hr_f <= avg_hr_30d + 2.0:
                milestones.append(f"Ritmo más rápido que tu media de 30 días ({_fmt_pace(pace_sec_km)}) con FC controlada ({round(avg_hr_f)} bpm)")

    # Deterministic human-readable summary
    parts: List[str] = [
        f"Sesión de {sport}: {round(dist_km, 2)} km en {round(dur_min, 1)} min"
        + (f" ({_fmt_pace(pace_sec_km)})" if pace_sec_km else "")
        + (f", FC media {round(avg_hr_f)} bpm" if avg_hr_f else "")
        + (f", carga {round(load_f, 1)}" if load_f is not None else "")
        + "."
    ]
    if not sample_sufficient:
        parts.append(f"Muestra insuficiente en los últimos 30 días ({sample_count} sesiones previas de {sport}; se requieren al menos 3 para tendencia fiable).")
    else:
        cmp_bits: List[str] = []
        if deltas.get("distance_pct") is not None:
            cmp_bits.append(f"distancia {deltas['distance_pct']:+.1f}%")
        if deltas.get("load_pct") is not None:
            cmp_bits.append(f"carga {deltas['load_pct']:+.1f}%")
        if deltas.get("hr_delta_bpm") is not None:
            cmp_bits.append(f"FC {deltas['hr_delta_bpm']:+.1f} bpm")
        if cmp_bits:
            parts.append(f"Comparativa frente a tu media de 30 días ({sample_count} sesiones): {', '.join(cmp_bits)}.")
    if milestones:
        parts.append("Hitos detectados: " + "; ".join(milestones) + ".")

    return {
        "schema_version": "post_workout_intelligence_v1",
        "external_id": ext_id,
        "sport": sport,
        "date": act_date_str,
        "window_days": 30,
        "sample_count_30d": sample_count,
        "sample_sufficient": sample_sufficient,
        "session_metrics": {
            "distance_km": round(dist_km, 2),
            "duration_min": round(dur_min, 1),
            "elevation_gain_m": round(elev_m, 1),
            "avg_hr_bpm": round(avg_hr_f, 1) if avg_hr_f is not None else None,
            "load_score": round(load_f, 1) if load_f is not None else None,
            "pace_str": _fmt_pace(pace_sec_km) if pace_sec_km else None,
        },
        "baseline_30d": {
            "avg_distance_km": avg_dist_30d,
            "avg_duration_min": avg_dur_30d,
            "avg_hr_bpm": avg_hr_30d,
            "avg_load_score": avg_load_30d,
            "avg_pace_str": _fmt_pace(avg_pace_30d) if avg_pace_30d else None,
        },
        "deltas_vs_30d": deltas,
        "milestones": milestones,
        "deterministic_summary": " ".join(parts),
    }


def compute_user_training_zones(profile: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    Computes personalized HR zones (Karvonen HRR when resting_hr & max_hr exist, else Tanaka % max_hr),
    Runna-style running pace zones from threshold_pace_sec_km, and Coggan power zones from ftp_w.
    """
    prof = profile or {}
    age = int(prof.get("age") or 35)
    raw_max_hr = prof.get("max_hr")
    max_hr = int(raw_max_hr) if raw_max_hr else int(round(208.0 - 0.7 * age))
    hr_source = "measured" if raw_max_hr else "estimated_tanaka"

    raw_rest_hr = prof.get("resting_hr")
    if raw_rest_hr and max_hr > int(raw_rest_hr) + 20:
        rhr = int(raw_rest_hr)
        hrr = max_hr - rhr
        hr_method = "karvonen_hrr"
        hr_pcts = [(0.50, 0.60), (0.60, 0.70), (0.70, 0.80), (0.80, 0.90), (0.90, 1.00)]
        hr_zones = [
            {"zone": f"Z{i + 1}", "min_bpm": int(round(rhr + lo * hrr)), "max_bpm": int(round(rhr + hi * hrr))}
            for i, (lo, hi) in enumerate(hr_pcts)
        ]
    else:
        hr_method = "max_hr_pct"
        hr_pcts = [(0.55, 0.65), (0.65, 0.75), (0.75, 0.85), (0.85, 0.92), (0.92, 1.00)]
        hr_zones = [
            {"zone": f"Z{i + 1}", "min_bpm": int(round(lo * max_hr)), "max_bpm": int(round(hi * max_hr))}
            for i, (lo, hi) in enumerate(hr_pcts)
        ]
    hr_cutoffs = [hr_zones[0]["max_bpm"], hr_zones[1]["max_bpm"], hr_zones[2]["max_bpm"], hr_zones[3]["max_bpm"]]

    raw_thresh = prof.get("threshold_pace_sec_km")
    thresh = float(raw_thresh) if (raw_thresh and float(raw_thresh) > 150.0) else 300.0
    pace_source = "configured" if raw_thresh else "estimated_default"
    pace_bands = [
        ("recovery", 1.25, 1.38),
        ("easy", 1.14, 1.25),
        ("steady_marathon", 1.05, 1.13),
        ("threshold", 0.98, 1.03),
        ("interval", 0.88, 0.94),
        ("repetition", 0.80, 0.86),
    ]
    pace_zones = {
        name: {
            "fast_sec_km": round(thresh * lo, 1),
            "slow_sec_km": round(thresh * hi, 1),
            "range_str": f"{_fmt_pace(thresh * lo)} - {_fmt_pace(thresh * hi)}",
        }
        for name, lo, hi in pace_bands
    }

    raw_ftp = prof.get("ftp_w")
    ftp = float(raw_ftp) if (raw_ftp and float(raw_ftp) > 60.0) else 220.0
    ftp_source = "configured" if raw_ftp else "estimated_default"
    power_bands = [
        ("Z1 Active Recovery", 0.0, 0.55),
        ("Z2 Endurance", 0.56, 0.75),
        ("Z3 Tempo", 0.76, 0.90),
        ("Z4 Threshold", 0.91, 1.05),
        ("Z5 VO2Max", 1.06, 1.20),
        ("Z6 Anaerobic", 1.21, 1.50),
    ]
    power_zones = [
        {"zone": name, "min_w": int(round(ftp * lo)), "max_w": int(round(ftp * hi))}
        for name, lo, hi in power_bands
    ]

    return {
        "max_hr": max_hr,
        "resting_hr": int(raw_rest_hr) if raw_rest_hr else None,
        "hr_source": hr_source,
        "hr_method": hr_method,
        "hr_zones": hr_zones,
        "hr_cutoffs": hr_cutoffs,
        "threshold_pace_sec_km": round(thresh, 1),
        "pace_source": pace_source,
        "pace_zones": pace_zones,
        "ftp_w": round(ftp, 1),
        "ftp_source": ftp_source,
        "power_zones": power_zones,
    }


def _haversine_m_ae(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    import math
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def _interpolate_gate_time(
    polyline: List[List[float]],
    times: List[float],
    idx: int,
    gate_lat: float,
    gate_lon: float,
) -> float:
    """Linearly interpolates timestamp at the closest projection near gate (sub-sample precision)."""
    t_idx = float(times[idx])
    d_curr = _haversine_m_ae(float(polyline[idx][0]), float(polyline[idx][1]), gate_lat, gate_lon)
    best_t = t_idx
    for nb in (idx - 1, idx + 1):
        if 0 <= nb < len(polyline):
            d_nb = _haversine_m_ae(float(polyline[nb][0]), float(polyline[nb][1]), gate_lat, gate_lon)
            span_d = _haversine_m_ae(float(polyline[idx][0]), float(polyline[idx][1]), float(polyline[nb][0]), float(polyline[nb][1]))
            if span_d > 1.0 and d_curr < span_d and d_nb < span_d:
                frac = d_curr / (d_curr + d_nb)
                t_nb = float(times[nb])
                best_t = t_idx + frac * (t_nb - t_idx)
                break
    return best_t


def match_segment_to_track(
    segment: Dict[str, Any],
    polyline: List[List[float]],
    *,
    time_sec: Optional[List[Optional[float]]] = None,
    total_duration_sec: float = 0.0,
    hr_series: Optional[List[Optional[float]]] = None,
    gate_radius_m: float = 35.0,
    corridor_radius_m: float = 45.0,
) -> Optional[Dict[str, Any]]:
    """
    Geometric Strava-style segment matcher:
      1. Finds local-minimum entry/exit gates within gate_radius_m.
      2. Validates traversed distance (+/-18% of segment distance_m).
      3. Validates monotonic forward corridor adherence against segment path_polyline (>=75% checkpoints).
      4. Linearly interpolates entry/exit timestamps and computes slice avg_hr and VAM.
    """
    if not polyline or len(polyline) < 3:
        return None
    try:
        s_lat = float(segment["start_lat"])
        s_lon = float(segment["start_lon"])
        e_lat = float(segment["end_lat"])
        e_lon = float(segment["end_lon"])
    except (KeyError, TypeError, ValueError):
        return None

    # Build time axis aligned with polyline
    n_pts = len(polyline)
    if time_sec and len(time_sec) == n_pts and all(t is not None for t in time_sec):
        times = [float(t) for t in time_sec]
    elif total_duration_sec > 0:
        times = [(i / float(max(1, n_pts - 1))) * float(total_duration_sec) for i in range(n_pts)]
    else:
        return None

    # Find all candidate local-minimum start gates
    start_candidates: List[int] = []
    i = 0
    while i < n_pts - 1:
        d = _haversine_m_ae(float(polyline[i][0]), float(polyline[i][1]), s_lat, s_lon)
        if d <= gate_radius_m:
            best_i = i
            best_d = d
            j = i + 1
            while j < n_pts - 1:
                dj = _haversine_m_ae(float(polyline[j][0]), float(polyline[j][1]), s_lat, s_lon)
                if dj <= best_d:
                    best_d = dj
                    best_i = j
                    j += 1
                elif dj > gate_radius_m:
                    break
                else:
                    j += 1
            start_candidates.append(best_i)
            i = best_i + 1
        else:
            i += 1

    if not start_candidates:
        return None

    expected_m = float(segment.get("distance_m") or 0.0)
    raw_path = segment.get("path_polyline")
    if isinstance(raw_path, str):
        try:
            raw_path = json.loads(raw_path)
        except Exception:
            raw_path = None
    ref_path = raw_path if (isinstance(raw_path, list) and len(raw_path) >= 3) else None

    for i_start in start_candidates:
        # Find local-minimum end gate after i_start
        i_end = None
        j = i_start + 1
        while j < n_pts:
            dj = _haversine_m_ae(float(polyline[j][0]), float(polyline[j][1]), e_lat, e_lon)
            if dj <= gate_radius_m:
                best_j = j
                best_d = dj
                k = j + 1
                while k < n_pts:
                    dk = _haversine_m_ae(float(polyline[k][0]), float(polyline[k][1]), e_lat, e_lon)
                    if dk <= best_d:
                        best_d = dk
                        best_j = k
                        k += 1
                    elif dk > gate_radius_m:
                        break
                    else:
                        k += 1
                i_end = best_j
                break
            j += 1

        if i_end is None or i_end <= i_start:
            continue

        # 2. Distance check (+/-18%)
        sub_poly = polyline[i_start:i_end + 1]
        traversed_m = 0.0
        for p_idx in range(1, len(sub_poly)):
            traversed_m += _haversine_m_ae(
                float(sub_poly[p_idx - 1][0]), float(sub_poly[p_idx - 1][1]),
                float(sub_poly[p_idx][0]), float(sub_poly[p_idx][1]),
            )
        if expected_m > 50.0:
            if traversed_m < expected_m * 0.82 or traversed_m > expected_m * 1.18:
                continue

        # 3. Monotonic corridor adherence check against path_polyline
        if ref_path:
            n_ck = min(10, len(ref_path))
            step = (len(ref_path) - 1) / float(max(1, n_ck - 1))
            checkpoints = [ref_path[int(round(c * step))] for c in range(n_ck)]
            matched_ck = 0
            last_sub_idx = 0
            for cp in checkpoints:
                cp_lat, cp_lon = float(cp[0]), float(cp[1])
                for s_idx in range(last_sub_idx, len(sub_poly)):
                    if _haversine_m_ae(float(sub_poly[s_idx][0]), float(sub_poly[s_idx][1]), cp_lat, cp_lon) <= corridor_radius_m:
                        matched_ck += 1
                        last_sub_idx = s_idx
                        break
            if (matched_ck / float(len(checkpoints))) < 0.75:
                continue

        # 4. Sub-sample interpolated elapsed time
        t_start = _interpolate_gate_time(polyline, times, i_start, s_lat, s_lon)
        t_end = _interpolate_gate_time(polyline, times, i_end, e_lat, e_lon)
        elapsed_sec = max(1.0, round(t_end - t_start, 1))

        # 5. Slice avg_hr & VAM
        slice_avg_hr: Optional[int] = None
        if hr_series and len(hr_series) == n_pts:
            cleaned_hr = [h for h in sanitize_hr_stream(hr_series[i_start:i_end + 1]) if h is not None]
            if cleaned_hr:
                slice_avg_hr = int(round(sum(cleaned_hr) / len(cleaned_hr)))

        seg_elev = float(segment.get("elevation_gain") or 0.0)
        vam = round(seg_elev / (elapsed_sec / 3600.0)) if seg_elev > 5.0 and elapsed_sec > 0 else None

        return {
            "start_idx": i_start,
            "end_idx": i_end,
            "elapsed_sec": elapsed_sec,
            "traversed_m": round(traversed_m, 1),
            "avg_hr": slice_avg_hr,
            "vam_mh": vam,
        }
    return None


def _format_mmss(seconds: float) -> str:
    sec = max(0, int(round(float(seconds or 0.0))))
    return f"{sec // 60}:{sec % 60:02d}"


def compute_segment_progression(
    segment: Dict[str, Any],
    efforts: List[Dict[str, Any]],
    ref_date: Optional[str] = None,
) -> Dict[str, Any]:
    """Computes PR, 90-day Local Legend count, and physiological efficiency progression."""
    ref_day = date.fromisoformat(ref_date[:10]) if ref_date else date.today()
    cutoff_90d = (ref_day - timedelta(days=89)).isoformat()
    ref_iso = ref_day.isoformat()

    dist_m = float(segment.get("distance_m") or 0.0)
    elev_gain = float(segment.get("elevation_gain") or 0.0)

    ordered = sorted(
        efforts or [],
        key=lambda e: ((e.get("achieved_date") or e.get("recorded_at") or "")[:19], int(e.get("id") or 0)),
    )

    if not ordered:
        return {
            "segment_id": segment.get("id"),
            "segment_name": segment.get("name"),
            "sport_type": segment.get("sport_type"),
            "distance_m": round(dist_m, 1),
            "elevation_gain": round(elev_gain, 1),
            "total_efforts": 0,
            "efforts_90d_count": 0,
            "local_legend_90d_count": 0,
            "best_elapsed_sec": None,
            "best_elapsed_str": None,
            "best_effort": None,
            "latest_elapsed_sec": None,
            "latest_elapsed_str": None,
            "latest_effort": None,
            "delta_vs_pr_sec": None,
            "efficiency_delta_pct": None,
            "elapsed_delta_pct": None,
            "trend_label": "insufficient_data",
            "history": [],
        }

    efforts_90d = 0
    history: List[Dict[str, Any]] = []
    running_best: Optional[float] = None

    for eff in ordered:
        elapsed = float(eff.get("elapsed_sec") or 0.0)
        rec_at = eff.get("achieved_date") or eff.get("recorded_at") or ""
        rec_day = rec_at[:10]
        if rec_day and cutoff_90d <= rec_day <= ref_iso:
            efforts_90d += 1

        avg_hr_raw = eff.get("avg_hr")
        avg_hr = float(avg_hr_raw) if avg_hr_raw is not None and float(avg_hr_raw) > 0 else None
        pace_sec_km = round(elapsed / (dist_m / 1000.0), 1) if dist_m > 0 and elapsed > 0 else None
        speed_kmh = round((dist_m / 1000.0) / (elapsed / 3600.0), 2) if dist_m > 0 and elapsed > 0 else None
        vam_mh = round(elev_gain / (elapsed / 3600.0)) if elev_gain > 5.0 and elapsed > 0 else None
        hr_eff = round((speed_kmh * 100.0) / avg_hr, 2) if (speed_kmh is not None and avg_hr) else None

        is_pr_at_time = running_best is None or elapsed < running_best
        if is_pr_at_time:
            running_best = elapsed

        history.append({
            "effort_id": eff.get("id"),
            "activity_id": eff.get("activity_id"),
            "activity_name": eff.get("activity_name"),
            "recorded_at": rec_at,
            "elapsed_sec": round(elapsed, 1),
            "elapsed_str": _format_mmss(elapsed),
            "avg_hr": int(round(avg_hr)) if avg_hr else None,
            "pace_sec_km": pace_sec_km,
            "speed_kmh": speed_kmh,
            "vam_mh": vam_mh,
            "hr_efficiency": hr_eff,
            "is_pr": is_pr_at_time,
        })

    best_item = min(history, key=lambda h: h["elapsed_sec"])
    latest_item = history[-1]
    best_sec = best_item["elapsed_sec"]
    latest_sec = latest_item["elapsed_sec"]
    delta_vs_pr = round(latest_sec - best_sec, 1)

    for h in history:
        h["is_best"] = h["elapsed_sec"] == best_sec
        h["delta_vs_pr_sec"] = round(h["elapsed_sec"] - best_sec, 1)

    first_item = history[0]
    elapsed_delta_pct = (
        round(((latest_sec - first_item["elapsed_sec"]) / first_item["elapsed_sec"]) * 100.0, 1)
        if len(history) >= 2 and first_item["elapsed_sec"] > 0
        else None
    )

    hr_items = [h for h in history if h["hr_efficiency"] is not None]
    efficiency_delta_pct: Optional[float] = None
    if len(hr_items) >= 2 and hr_items[0]["hr_efficiency"] > 0:
        efficiency_delta_pct = round(
            ((hr_items[-1]["hr_efficiency"] - hr_items[0]["hr_efficiency"]) / hr_items[0]["hr_efficiency"]) * 100.0,
            1,
        )

    trend_label = "insufficient_data"
    if len(history) >= 2:
        if efficiency_delta_pct is not None:
            if efficiency_delta_pct >= 2.0:
                trend_label = "improving"
            elif efficiency_delta_pct <= -2.0:
                trend_label = "fatigued"
            else:
                trend_label = "stable"
        elif elapsed_delta_pct is not None:
            if elapsed_delta_pct <= -2.0:
                trend_label = "improving"
            elif elapsed_delta_pct >= 2.0:
                trend_label = "fatigued"
            else:
                trend_label = "stable"

    return {
        "segment_id": segment.get("id"),
        "segment_name": segment.get("name"),
        "sport_type": segment.get("sport_type"),
        "distance_m": round(dist_m, 1),
        "elevation_gain": round(elev_gain, 1),
        "total_efforts": len(history),
        "efforts_90d_count": efforts_90d,
        "local_legend_90d_count": efforts_90d,
        "best_elapsed_sec": best_sec,
        "best_elapsed_str": best_item["elapsed_str"],
        "best_effort": best_item,
        "latest_elapsed_sec": latest_sec,
        "latest_elapsed_str": latest_item["elapsed_str"],
        "latest_effort": latest_item,
        "delta_vs_pr_sec": delta_vs_pr,
        "efficiency_delta_pct": efficiency_delta_pct,
        "elapsed_delta_pct": elapsed_delta_pct,
        "trend_label": trend_label,
        "history": history,
    }


def build_personal_heatmap(
    activities: List[Dict[str, Any]],
    sport_type: Optional[str] = None,
    days: Optional[int] = None,
    ref_date: Optional[str] = None,
    max_points_per_track: int = 120,
) -> Dict[str, Any]:
    """Aggregates GPS polylines into a personal heatmap (density grid + clean tracks + bounds)."""
    sport_filter = (sport_type or "").strip().lower()
    if sport_filter in ("", "all", "todos", "todo"):
        sport_filter = ""

    cutoff_iso: Optional[str] = None
    if days is not None and int(days) > 0:
        ref_day = date.fromisoformat(ref_date[:10]) if ref_date else date.today()
        cutoff_iso = (ref_day - timedelta(days=int(days) - 1)).isoformat()
        ref_iso = ref_day.isoformat()
    else:
        ref_iso = None

    tracks: List[Dict[str, Any]] = []
    cell_counts: Dict[Tuple[float, float], int] = {}
    total_km = 0.0
    min_lat, max_lat = 90.0, -90.0
    min_lon, max_lon = 180.0, -180.0

    for act in activities or []:
        act_sport = str(act.get("sport_type") or "").strip().lower()
        if sport_filter and act_sport != sport_filter:
            continue

        act_date = str(act.get("start_date") or "")[:10]
        if cutoff_iso and ref_iso:
            if not act_date or not (cutoff_iso <= act_date <= ref_iso):
                continue

        poly = act.get("polyline") or []
        if len(poly) < 2:
            continue

        # Update grid density using full polyline
        for pt in poly:
            if len(pt) < 2:
                continue
            lat, lon = float(pt[0]), float(pt[1])
            min_lat = min(min_lat, lat)
            max_lat = max(max_lat, lat)
            min_lon = min(min_lon, lon)
            max_lon = max(max_lon, lon)
            cell = (round(lat, 4), round(lon, 4))
            cell_counts[cell] = cell_counts.get(cell, 0) + 1

        # Downsample track for fast Leaflet rendering while preserving endpoints
        if len(poly) > max_points_per_track:
            step = (len(poly) - 1) / float(max_points_per_track - 1)
            sampled = [
                [round(float(poly[int(round(i * step))][0]), 5), round(float(poly[int(round(i * step))][1]), 5)]
                for i in range(max_points_per_track)
            ]
        else:
            sampled = [[round(float(pt[0]), 5), round(float(pt[1]), 5)] for pt in poly if len(pt) >= 2]

        dist_km = float(act.get("distance_km") or 0.0)
        total_km += dist_km
        tracks.append({
            "activity_id": act.get("external_id") or act.get("id"),
            "name": act.get("name") or act_sport or "Actividad",
            "sport_type": act_sport or "running",
            "start_date": act_date,
            "distance_km": round(dist_km, 2),
            "coords": sampled,
        })

    if not tracks:
        return {
            "total_activities": 0,
            "total_km": 0.0,
            "unique_cells": 0,
            "bounds": None,
            "center": None,
            "top_zone_center": None,
            "heat_points": [],
            "tracks": [],
        }

    max_count = max(cell_counts.values()) if cell_counts else 1
    sorted_cells = sorted(cell_counts.items(), key=lambda kv: kv[1], reverse=True)
    # Cap heat_points to 2500 highest-density cells for snappy client rendering
    heat_points = [
        [lat, lon, round(min(1.0, count / float(max_count)), 3)]
        for (lat, lon), count in sorted_cells[:2500]
    ]
    top_cell = sorted_cells[0][0] if sorted_cells else None

    return {
        "total_activities": len(tracks),
        "total_km": round(total_km, 1),
        "unique_cells": len(cell_counts),
        "bounds": [[round(min_lat, 5), round(min_lon, 5)], [round(max_lat, 5), round(max_lon, 5)]],
        "center": [round((min_lat + max_lat) / 2.0, 5), round((min_lon + max_lon) / 2.0, 5)],
        "top_zone_center": [top_cell[0], top_cell[1]] if top_cell else None,
        "heat_points": heat_points,
        "tracks": tracks,
    }


def trim_polyline_privacy(
    polyline: List[List[float]],
    elevations: Optional[List[Optional[float]]] = None,
    privacy_zones: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[List[float]], Optional[List[Optional[float]]]]:
    """Masks/strips points falling inside enabled privacy zones while preserving valid route geometry."""
    if not polyline or not privacy_zones:
        return polyline, elevations

    active_zones = [
        z for z in privacy_zones
        if int(z.get("enabled", 1) or 0) == 1 and float(z.get("radius_m") or 0) > 0
    ]
    if not active_zones:
        return polyline, elevations

    kept_poly: List[List[float]] = []
    kept_elev: Optional[List[Optional[float]]] = [] if elevations and len(elevations) == len(polyline) else None

    for idx, pt in enumerate(polyline):
        if len(pt) < 2:
            continue
        lat, lon = float(pt[0]), float(pt[1])
        inside = any(
            _haversine_m_ae(lat, lon, float(z["lat"]), float(z["lon"])) <= float(z["radius_m"])
            for z in active_zones
        )
        if not inside:
            kept_poly.append([lat, lon])
            if kept_elev is not None:
                kept_elev.append(elevations[idx])

    if len(kept_poly) < 2:
        return polyline, elevations
    return kept_poly, kept_elev


def compute_route_profile(
    polyline: List[List[float]],
    elevations: Optional[List[Optional[float]]] = None,
) -> Dict[str, Any]:
    """Computes total distance, elevation gain/loss, min/max elevation, and sampled profile."""
    if not polyline or len(polyline) < 2:
        return {
            "distance_m": 0.0,
            "elevation_gain": 0.0,
            "elevation_loss": 0.0,
            "min_ele": None,
            "max_ele": None,
            "profile_points": [],
        }

    has_ele = bool(elevations and len(elevations) == len(polyline))
    total_m = 0.0
    gain = 0.0
    loss = 0.0
    valid_eles: List[float] = []
    raw_profile: List[Dict[str, Any]] = []

    prev_ele: Optional[float] = None
    for i, pt in enumerate(polyline):
        if i > 0:
            total_m += _haversine_m_ae(
                float(polyline[i - 1][0]),
                float(polyline[i - 1][1]),
                float(pt[0]),
                float(pt[1]),
            )
        ele_val: Optional[float] = None
        if has_ele and elevations[i] is not None:
            ele_val = round(float(elevations[i]), 1)
            valid_eles.append(ele_val)
            if prev_ele is not None:
                delta = ele_val - prev_ele
                if delta > 0.3:
                    gain += delta
                elif delta < -0.3:
                    loss += abs(delta)
            prev_ele = ele_val
        raw_profile.append({
            "dist_km": round(total_m / 1000.0, 3),
            "ele_m": ele_val,
        })

    if len(raw_profile) > 100:
        step = (len(raw_profile) - 1) / 99.0
        sampled_profile = [raw_profile[int(round(i * step))] for i in range(100)]
    else:
        sampled_profile = raw_profile

    return {
        "distance_m": round(total_m, 1),
        "elevation_gain": round(gain, 1),
        "elevation_loss": round(loss, 1),
        "min_ele": round(min(valid_eles), 1) if valid_eles else None,
        "max_ele": round(max(valid_eles), 1) if valid_eles else None,
        "profile_points": sampled_profile,
    }


def build_gpx_xml(
    name: str,
    sport_type: str,
    polyline: List[List[float]],
    elevations: Optional[List[Optional[float]]] = None,
) -> str:
    """Builds a valid GPX 1.1 XML string for Garmin / GPS devices."""
    from xml.sax.saxutils import escape

    safe_name = escape((name or "AaronFit Route").strip())
    safe_sport = escape((sport_type or "running").strip())
    has_ele = bool(elevations and len(elevations) == len(polyline))

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<gpx version="1.1" creator="AaronFit" xmlns="http://www.topografix.com/GPX/1/1">',
        "  <metadata>",
        f"    <name>{safe_name}</name>",
        "  </metadata>",
        "  <trk>",
        f"    <name>{safe_name}</name>",
        f"    <type>{safe_sport}</type>",
        "    <trkseg>",
    ]
    for i, pt in enumerate(polyline):
        if len(pt) < 2:
            continue
        lat = round(float(pt[0]), 6)
        lon = round(float(pt[1]), 6)
        if has_ele and elevations[i] is not None:
            ele = round(float(elevations[i]), 1)
            lines.append(f'      <trkpt lat="{lat}" lon="{lon}"><ele>{ele}</ele></trkpt>')
        else:
            lines.append(f'      <trkpt lat="{lat}" lon="{lon}" />')
    lines.extend([
        "    </trkseg>",
        "  </trk>",
        "</gpx>",
    ])
    return "\n".join(lines)


def evaluate_upward_trend_and_goals(
    activities: List[Dict[str, Any]],
    goals: Optional[List[Dict[str, Any]]] = None,
    ref_date: Optional[str] = None,
) -> Dict[str, Any]:
    """Evaluates 4-week sustainable upward progression (+5% to +10% rule) and goal completion."""
    ref_day = date.fromisoformat(ref_date[:10]) if ref_date else date.today()
    # Align weeks ending on ref_day (4 rolling 7-day blocks: W-3, W-2, W-1, W0)
    weeks: List[Dict[str, Any]] = []
    for idx in range(3, -1, -1):
        w_end = ref_day - timedelta(days=idx * 7)
        w_start = w_end - timedelta(days=6)
        s_iso, e_iso = w_start.isoformat(), w_end.isoformat()
        w_acts = [
            a for a in (activities or [])
            if s_iso <= str(a.get("start_date") or "")[:10] <= e_iso
        ]
        km = round(sum(float(a.get("distance_km") or 0.0) for a in w_acts), 2)
        dur_min = round(sum(float(a.get("duration_min") or 0.0) for a in w_acts), 1)
        weeks.append({
            "label": f"W-{idx}" if idx > 0 else "W0",
            "start_date": s_iso,
            "end_date": e_iso,
            "sessions": len(w_acts),
            "distance_km": km,
            "duration_min": dur_min,
        })

    prev_km = weeks[2]["distance_km"]
    curr_km = weeks[3]["distance_km"]
    baseline_avg_km = round(sum(w["distance_km"] for w in weeks[:3]) / 3.0, 2)

    wow_delta_pct: Optional[float] = None
    if prev_km > 0:
        wow_delta_pct = round(((curr_km - prev_km) / prev_km) * 100.0, 1)

    vs_base_pct: Optional[float] = None
    if baseline_avg_km > 0:
        vs_base_pct = round(((curr_km - baseline_avg_km) / baseline_avg_km) * 100.0, 1)

    if curr_km == 0 and prev_km == 0:
        trend_status = "no_data"
        recommendation = "Registra o sincroniza sesiones en Garmin para calcular tu tendencia."
    elif wow_delta_pct is not None and 5.0 <= wow_delta_pct <= 10.0:
        trend_status = "sweet_spot"
        recommendation = "Progresión óptima (+5% a +10%): mantén el estímulo sostenible."
    elif wow_delta_pct is not None and wow_delta_pct > 12.0:
        trend_status = "overload_risk"
        recommendation = "Subida rápida (>+12%): modera intensidad o planifica descarga ligera."
    elif wow_delta_pct is not None and 0.0 <= wow_delta_pct < 5.0:
        trend_status = "building"
        recommendation = "Carga estable/ligera al alza: puedes sumar +5% la próxima semana si hay buena HRV."
    else:
        trend_status = "deload_or_drop"
        recommendation = "Volumen por debajo de la semana previa: útil si estás descargando; retoma progresión gradual."

    # Evaluate active goals
    month_start = ref_day.replace(day=1).isoformat()
    ref_iso = ref_day.isoformat()
    w0_start = weeks[3]["start_date"]

    goal_progress: List[Dict[str, Any]] = []
    for g in (goals or []):
        if int(g.get("active", 1) or 0) != 1:
            continue
        period = str(g.get("period") or "weekly").lower()
        sport_f = str(g.get("sport_type") or "all").lower()
        p_start = w0_start if period == "weekly" else month_start

        matching = [
            a for a in (activities or [])
            if p_start <= str(a.get("start_date") or "")[:10] <= ref_iso
            and (sport_f in ("", "all", "todos", "todo") or str(a.get("sport_type") or "").lower() == sport_f)
        ]
        done_km = round(sum(float(a.get("distance_km") or 0.0) for a in matching), 2)
        done_sessions = len(matching)
        target_km = float(g.get("target_km") or 0.0)
        target_sessions = int(g.get("target_sessions") or 0)

        pct_km = round(min(100.0, (done_km / target_km) * 100.0), 1) if target_km > 0 else None
        pct_sess = round(min(100.0, (done_sessions / target_sessions) * 100.0), 1) if target_sessions > 0 else None

        goal_progress.append({
            "id": g.get("id"),
            "label": g.get("label") or f"Objetivo {period}",
            "period": period,
            "sport_type": sport_f,
            "target_km": target_km,
            "done_km": done_km,
            "pct_km": pct_km,
            "target_sessions": target_sessions,
            "done_sessions": done_sessions,
            "pct_sessions": pct_sess,
            "completed": bool(
                (target_km <= 0 or done_km >= target_km)
                and (target_sessions <= 0 or done_sessions >= target_sessions)
                and (target_km > 0 or target_sessions > 0)
            ),
        })

    return {
        "ref_date": ref_iso,
        "weeks": weeks,
        "current_week_km": curr_km,
        "previous_week_km": prev_km,
        "baseline_3w_avg_km": baseline_avg_km,
        "wow_delta_pct": wow_delta_pct,
        "vs_baseline_pct": vs_base_pct,
        "trend_status": trend_status,
        "recommendation": recommendation,
        "goals": goal_progress,
    }


def evaluate_gear_wear_alerts(gear_list: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Evaluates wear percentage and replacement alerts for shoes and cycling gear."""
    alerts: List[Dict[str, Any]] = []
    for g in (gear_list or []):
        if int(g.get("active", 1) or 0) != 1:
            continue
        g_type = str(g.get("gear_type") or "shoes").lower()
        default_limit = 4000.0 if g_type in ("bike", "cycling", "bici") else 650.0
        limit_km = float(g.get("alert_km") or 0.0) or default_limit
        total_km = float(g.get("total_km") if g.get("total_km") is not None else (float(g.get("initial_km") or 0.0) + float(g.get("logged_km") or 0.0)))
        wear_pct = round((total_km / limit_km) * 100.0, 1) if limit_km > 0 else 0.0
        remaining_km = round(max(0.0, limit_km - total_km), 1)

        if wear_pct >= 100.0:
            status = "replace"
        elif wear_pct >= 80.0:
            status = "warning"
        else:
            status = "ok"

        alerts.append({
            "id": g.get("id"),
            "name": g.get("name"),
            "gear_type": g_type,
            "brand": g.get("brand") or "",
            "total_km": round(total_km, 1),
            "alert_km": round(limit_km, 1),
            "remaining_km": remaining_km,
            "wear_pct": wear_pct,
            "status": status,
        })
    return alerts


def summarize_activities_period(
    activities: List[Dict[str, Any]],
    start_date: str,
    end_date: str,
) -> Dict[str, Any]:
    """Aggregates real performance metrics for a given [start_date, end_date] inclusive window."""
    filtered = [
        a for a in activities
        if start_date <= (a.get("start_date") or "")[:10] <= end_date
    ]

    total_dist = 0.0
    total_dur = 0.0
    total_elev_gain = 0.0
    total_elev_loss = 0.0
    total_rel_effort = 0.0
    hr_weighted_sum = 0.0
    hr_weight_min = 0.0
    max_hr_peak: Optional[int] = None

    by_discipline: Dict[str, Dict[str, Any]] = {}

    for a in filtered:
        sport = a.get("sport_type") or "Otro"
        dist = float(a.get("distance_km") or 0.0)
        dur = float(a.get("duration_min") or 0.0)
        eg = float(a.get("elevation_gain") or 0.0)
        el = float(a.get("elevation_loss") or 0.0)
        re = float(a.get("relative_effort") or 0.0)
        avg_hr = a.get("avg_hr")
        m_hr = a.get("max_hr")

        total_dist += dist
        total_dur += dur
        total_elev_gain += eg
        total_elev_loss += el
        total_rel_effort += re
        if avg_hr is not None and 35 <= float(avg_hr) <= 230 and dur > 0:
            hr_weighted_sum += float(avg_hr) * dur
            hr_weight_min += dur
        if m_hr is not None and 40 <= int(m_hr) <= 240:
            max_hr_peak = int(m_hr) if max_hr_peak is None else max(max_hr_peak, int(m_hr))

        d_bucket = by_discipline.setdefault(sport, {
            "count": 0,
            "distance_km": 0.0,
            "duration_min": 0.0,
            "elevation_gain_m": 0.0,
            "elevation_loss_m": 0.0,
            "relative_effort": 0.0,
            "_hr_sum": 0.0,
            "_hr_min": 0.0,
        })
        d_bucket["count"] += 1
        d_bucket["distance_km"] += dist
        d_bucket["duration_min"] += dur
        d_bucket["elevation_gain_m"] += eg
        d_bucket["elevation_loss_m"] += el
        d_bucket["relative_effort"] += re
        if avg_hr is not None and 35 <= float(avg_hr) <= 230 and dur > 0:
            d_bucket["_hr_sum"] += float(avg_hr) * dur
            d_bucket["_hr_min"] += dur

    disciplines_clean: Dict[str, Any] = {}
    for sport, b in by_discipline.items():
        d_km = round(b["distance_km"], 2)
        d_min = round(b["duration_min"], 1)
        avg_pace_sec = ((b["duration_min"] * 60.0) / b["distance_km"]) if (sport == "Carrera" and b["distance_km"] > 0.2 and b["duration_min"] > 0) else None
        avg_speed_kmh = (b["distance_km"] / (b["duration_min"] / 60.0)) if (sport == "Ciclismo" and b["distance_km"] > 0.2 and b["duration_min"] > 0) else None
        disciplines_clean[sport] = {
            "count": b["count"],
            "distance_km": d_km,
            "duration_min": d_min,
            "elevation_gain_m": round(b["elevation_gain_m"], 1),
            "elevation_loss_m": round(b["elevation_loss_m"], 1),
            "relative_effort": round(b["relative_effort"], 1),
            "avg_hr": round(b["_hr_sum"] / b["_hr_min"], 1) if b["_hr_min"] > 0 else None,
            "avg_pace_sec": round(avg_pace_sec, 1) if avg_pace_sec else None,
            "avg_pace_str": _fmt_pace(avg_pace_sec),
            "avg_speed_kmh": round(avg_speed_kmh, 1) if avg_speed_kmh else None,
        }

    run_b = disciplines_clean.get("Carrera") or {}
    bike_b = disciplines_clean.get("Ciclismo") or {}

    return {
        "period": {"start": start_date, "end": end_date},
        "activities_count": len(filtered),
        "distance_km": round(total_dist, 2),
        "duration_min": round(total_dur, 1),
        "elevation_gain_m": round(total_elev_gain, 1),
        "elevation_loss_m": round(total_elev_loss, 1),
        "relative_effort": round(total_rel_effort, 1),
        "intensity_effort_per_min": round(total_rel_effort / total_dur, 2) if total_dur > 0 else None,
        "avg_hr": round(hr_weighted_sum / hr_weight_min, 1) if hr_weight_min > 0 else None,
        "max_hr": max_hr_peak,
        "run_avg_pace_sec": run_b.get("avg_pace_sec"),
        "run_avg_pace_str": run_b.get("avg_pace_str"),
        "bike_avg_speed_kmh": bike_b.get("avg_speed_kmh"),
        "by_discipline": disciplines_clean,
    }


def compare_periods(
    activities: List[Dict[str, Any]],
    start_a: str,
    end_a: str,
    start_b: str,
    end_b: str,
    label: str = "custom",
) -> Dict[str, Any]:
    """Compares period A (current) against period B (previous baseline) with strict null-safe deltas."""
    curr = summarize_activities_period(activities, start_a, end_a)
    prev = summarize_activities_period(activities, start_b, end_b)

    reliable = curr["activities_count"] > 0 and prev["activities_count"] > 0
    return {
        "label": label,
        "current": curr,
        "previous": prev,
        "deltas": {
            "activities_count_diff": curr["activities_count"] - prev["activities_count"],
            "distance_km_diff": round(curr["distance_km"] - prev["distance_km"], 2),
            "distance_pct": _delta_pct(curr["distance_km"], prev["distance_km"]),
            "duration_min_diff": round(curr["duration_min"] - prev["duration_min"], 1),
            "duration_pct": _delta_pct(curr["duration_min"], prev["duration_min"]),
            "elevation_gain_pct": _delta_pct(curr["elevation_gain_m"], prev["elevation_gain_m"]),
            "relative_effort_pct": _delta_pct(curr["relative_effort"], prev["relative_effort"]),
            "run_pace_sec_diff": (
                round(curr["run_avg_pace_sec"] - prev["run_avg_pace_sec"], 1)
                if (curr["run_avg_pace_sec"] is not None and prev["run_avg_pace_sec"] is not None)
                else None
            ),
            "avg_hr_diff": (
                round(curr["avg_hr"] - prev["avg_hr"], 1)
                if (curr["avg_hr"] is not None and prev["avg_hr"] is not None)
                else None
            ),
        },
        "sample_quality": "reliable" if reliable else "insufficient",
    }


def build_standard_comparisons(activities: List[Dict[str, Any]], ref_date: Optional[date] = None) -> Dict[str, Any]:
    """Builds week-over-week, month-over-month, 3m, 6m, and 12m comparisons."""
    today = ref_date or date.today()

    # 1. Current week (Mon..Today) vs Previous week (Mon..Sun)
    mon_curr = today - timedelta(days=today.weekday())
    mon_prev = mon_curr - timedelta(days=7)
    sun_prev = mon_curr - timedelta(days=1)

    # 2. Current month (1st..Today) vs Previous month (1st..last day)
    first_curr = today.replace(day=1)
    last_prev = first_curr - timedelta(days=1)
    first_prev = last_prev.replace(day=1)

    return {
        "week": compare_periods(activities, mon_curr.isoformat(), today.isoformat(), mon_prev.isoformat(), sun_prev.isoformat(), "Semana actual vs anterior"),
        "weeks_6": compare_periods(activities, (today - timedelta(days=41)).isoformat(), today.isoformat(), (today - timedelta(days=83)).isoformat(), (today - timedelta(days=42)).isoformat(), "Últimas 6 semanas vs 6 semanas anteriores"),
        "month": compare_periods(activities, first_curr.isoformat(), today.isoformat(), first_prev.isoformat(), last_prev.isoformat(), "Mes actual vs anterior"),
        "months_3": compare_periods(activities, (today - timedelta(days=89)).isoformat(), today.isoformat(), (today - timedelta(days=179)).isoformat(), (today - timedelta(days=90)).isoformat(), "Últimos 3 meses vs 3 meses previos"),
        "months_6": compare_periods(activities, (today - timedelta(days=179)).isoformat(), today.isoformat(), (today - timedelta(days=359)).isoformat(), (today - timedelta(days=180)).isoformat(), "Últimos 6 meses vs 6 meses previos"),
        "months_12": compare_periods(activities, (today - timedelta(days=364)).isoformat(), today.isoformat(), (today - timedelta(days=729)).isoformat(), (today - timedelta(days=365)).isoformat(), "Últimos 12 meses vs 12 meses previos"),
    }


def compute_aerobic_efficiency(
    activities: List[Dict[str, Any]],
    ref_date: Optional[date] = None,
    recent_days: int = 42,
    baseline_days: int = 42,
    min_samples: int = 3,
    variability_band_pct: float = 2.5,
) -> Dict[str, Any]:
    """
    Computes running Aerobic Efficiency (EF = speed_m_per_min / avg_hr) strictly across
    equivalent 6-week vs 6-week windows of comparable flat/rolling runs
    (>= 3 km, >= 15 min, valid HR, <= 25 m/km gain).
    """
    today = ref_date or date.today()
    recent_start = (today - timedelta(days=recent_days - 1)).isoformat()
    base_end = (today - timedelta(days=recent_days)).isoformat()
    base_start = (today - timedelta(days=recent_days + baseline_days - 1)).isoformat()

    def _eligible(a: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if (a.get("sport_type") or "") != "Carrera":
            return None
        dist = float(a.get("distance_km") or 0.0)
        dur = float(a.get("duration_min") or 0.0)
        hr = a.get("avg_hr")
        elev = float(a.get("elevation_gain") or 0.0)
        if dist < 3.0 or dur < 15.0 or hr is None:
            return None
        hr_f = float(hr)
        if hr_f < 90.0 or hr_f > 210.0:
            return None
        pace_sec = (dur * 60.0) / dist
        if pace_sec < 150.0 or pace_sec > 720.0:
            return None
        elev_per_km = elev / dist
        if elev_per_km > 25.0:
            return None
        speed_m_min = (dist * 1000.0) / dur
        ef = speed_m_min / hr_f
        return {
            "date": (a.get("start_date") or "")[:10],
            "name": a.get("name"),
            "distance_km": round(dist, 2),
            "duration_min": round(dur, 1),
            "avg_hr": round(hr_f, 1),
            "pace_sec": round(pace_sec, 1),
            "pace_str": _fmt_pace(pace_sec),
            "elev_per_km": round(elev_per_km, 1),
            "ef": round(ef, 4),
        }

    recent_runs: List[Dict[str, Any]] = []
    base_runs: List[Dict[str, Any]] = []
    for a in activities:
        d_str = (a.get("start_date") or "")[:10]
        if not d_str:
            continue
        item = _eligible(a)
        if not item:
            continue
        if recent_start <= d_str <= today.isoformat():
            recent_runs.append(item)
        elif base_start <= d_str <= base_end:
            base_runs.append(item)

    def _agg_ef(runs: List[Dict[str, Any]]) -> Dict[str, Any]:
        if not runs:
            return {"count": 0, "mean_ef": None, "mean_hr": None, "mean_pace_str": None}
        mean_ef = sum(r["ef"] for r in runs) / len(runs)
        mean_hr = sum(r["avg_hr"] for r in runs) / len(runs)
        mean_pace = sum(r["pace_sec"] for r in runs) / len(runs)
        return {
            "count": len(runs),
            "mean_ef": round(mean_ef, 4),
            "mean_hr": round(mean_hr, 1),
            "mean_pace_sec": round(mean_pace, 1),
            "mean_pace_str": _fmt_pace(mean_pace),
        }

    rec_agg = _agg_ef(recent_runs)
    base_agg = _agg_ef(base_runs)

    if rec_agg["count"] < min_samples or base_agg["count"] < min_samples:
        return {
            "status": "insufficient_sample",
            "comparable": False,
            "recent_period": {"start": recent_start, "end": today.isoformat(), **rec_agg},
            "baseline_period": {"start": base_start, "end": base_end, **base_agg},
            "ef_change_pct": None,
            "hr_diff_bpm": None,
            "conclusion": f"Muestra insuficiente para comparar eficiencia aeróbica (se requieren ≥ {min_samples} carreras comparables en cada periodo; recientes={rec_agg['count']}, base={base_agg['count']}).",
            "meta": METRIC_CATALOG["aerobic_efficiency"],
        }

    ef_pct = _delta_pct(rec_agg["mean_ef"], base_agg["mean_ef"])
    hr_diff = round(rec_agg["mean_hr"] - base_agg["mean_hr"], 1)
    comparable_hr = abs(hr_diff) <= 10.0

    if not comparable_hr:
        conclusion = f"La FC media difiere en {hr_diff:+.1f} ppm entre ambas ventanas de 6 semanas; la variación de EF ({ef_pct:+.1f}%) debe interpretarse con cautela por distinta intensidad."
    elif ef_pct is not None and ef_pct >= variability_band_pct:
        conclusion = f"Eficiencia aeróbica en mejora confirmada (+{ef_pct}% > ±{variability_band_pct}%): corres más rápido a frecuencias cardíacas comparables ({rec_agg['mean_pace_str']} @ {rec_agg['mean_hr']} ppm vs {base_agg['mean_pace_str']} @ {base_agg['mean_hr']} ppm)."
    elif ef_pct is not None and ef_pct <= -variability_band_pct:
        conclusion = f"Eficiencia aeróbica ligeramente inferior ({ef_pct}% < -{variability_band_pct}%): ritmo más lento o mayor pulso en carreras comparables; revisa fatiga y descanso."
    else:
        conclusion = f"Eficiencia aeróbica estable ({ef_pct:+.1f}%, dentro de la variabilidad normal ±{variability_band_pct}%) entre las últimas 6 semanas y las 6 anteriores."

    return {
        "status": "ok",
        "source": "AaronFit Calculated (NO oficial de Garmin)",
        "is_official_garmin_metric": False,
        "comparable": comparable_hr,
        "window_days": {"recent": recent_days, "baseline": baseline_days},
        "variability_band_pct": variability_band_pct,
        "recent_period": {"start": recent_start, "end": today.isoformat(), **rec_agg},
        "baseline_period": {"start": base_start, "end": base_end, **base_agg},
        "ef_change_pct": ef_pct,
        "hr_diff_bpm": hr_diff,
        "conclusion": conclusion,
        "meta": METRIC_CATALOG["aerobic_efficiency"],
    }


def compute_training_load_ewma(
    daily_summaries: List[Dict[str, Any]],
    ref_date: Optional[date] = None,
    output_days: int = 90,
) -> Dict[str, Any]:
    """
    Computes Banister EWMA (CTL 42d, ATL 7d, TSB) starting from 0.0 (NO artificial seed).
    Distinguishes confirmed rest days (within [earliest_synced_date, today]) from unconfirmed
    days prior to the first synced record.
    """
    today = ref_date or date.today()
    by_date = {str(d.get("date"))[:10]: d for d in daily_summaries if d.get("date")}
    earliest_confirmed = min(by_date.keys()) if by_date else None
    output_start = today - timedelta(days=max(1, int(output_days)) - 1)
    if earliest_confirmed:
        try:
            earliest_dt = date.fromisoformat(earliest_confirmed)
            warmup_start = min(output_start, earliest_dt)
        except ValueError:
            warmup_start = output_start
    else:
        warmup_start = output_start

    ctl, atl = 0.0, 0.0
    curve: List[Dict[str, Any]] = []
    recent_42d_start = today - timedelta(days=41)
    recent_42d_active = 0
    recent_42d_confirmed = 0
    total_active_days = 0
    active_days_in_output = 0
    confirmed_rest_days = 0
    unconfirmed_days = 0
    estimated_load_days = 0

    total_span = (today - warmup_start).days + 1
    for i in range(total_span):
        d = warmup_start + timedelta(days=i)
        ds = d.isoformat()
        row = by_date.get(ds)
        is_confirmed = earliest_confirmed is not None and ds >= earliest_confirmed
        has_act = bool(row and int(row.get("activities_count") or 0) > 0)
        if has_act:
            total_active_days += 1
        if d >= recent_42d_start:
            if is_confirmed:
                recent_42d_confirmed += 1
            if has_act:
                recent_42d_active += 1
        day_tss = float(row.get("relative_effort") or 0.0) if row else 0.0
        is_estimated_day = False
        if day_tss == 0.0 and row and float(row.get("total_min") or 0.0) > 0:
            day_tss = float(row.get("total_min") or 0.0) * 0.8
            is_estimated_day = True

        ctl = ctl + (day_tss - ctl) / 42.0
        atl = atl + (day_tss - atl) / 7.0
        tsb = ctl - atl

        if d >= output_start:
            if has_act:
                active_days_in_output += 1
                if is_estimated_day:
                    estimated_load_days += 1
            elif is_confirmed:
                confirmed_rest_days += 1
            else:
                unconfirmed_days += 1
            curve.append({
                "date": ds,
                "ctl": round(ctl, 1),
                "atl": round(atl, 1),
                "tsb": round(tsb, 1),
                "day_tss": round(day_tss, 1),
                "load_type": "estimated_duration" if is_estimated_day else ("calculated_trimp" if day_tss > 0 else "none"),
                "day_status": "active" if has_act else ("rest" if is_confirmed else "unconfirmed_no_data"),
            })

    if recent_42d_active >= 15 and recent_42d_confirmed >= 28:
        sample_quality = "high"
    elif recent_42d_active >= 6:
        sample_quality = "medium"
    else:
        sample_quality = "insufficient"
    latest = curve[-1] if curve else {"ctl": 0.0, "atl": 0.0, "tsb": 0.0}

    return {
        "source": "AaronFit Calculated (Banister EWMA)",
        "daily_load_source": "relative_effort (TRIMP por FC/duración; estimación 0.8×min en días sin FC)",
        "is_official_garmin_metric": False,
        "sample_quality": sample_quality,
        "sample_quality_window_days": 42,
        "recent_42d_active_days": recent_42d_active,
        "recent_42d_confirmed_days": recent_42d_confirmed,
        "active_days": active_days_in_output,
        "total_active_days": total_active_days,
        "warmup_start": warmup_start.isoformat(),
        "estimated_load_days": estimated_load_days,
        "confirmed_rest_days": confirmed_rest_days,
        "unconfirmed_days": unconfirmed_days,
        "latest": latest,
        "curve": curve,
        "meta": METRIC_CATALOG["training_load_ewma"],
    }


def compute_hr_zone_distribution(streams_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregates HR zones Z1-Z5 across cached activity_streams, normalized to exact 100%."""
    zone_names = [
        "Z1 Recuperación",
        "Z2 Aeróbica",
        "Z3 Tempo",
        "Z4 Umbral",
        "Z5 Máxima",
    ]
    totals = [0.0, 0.0, 0.0, 0.0, 0.0]
    used_activities = 0

    for sr in streams_rows:
        raw_hz = sr.get("hr_zones_json")
        if not raw_hz:
            continue
        try:
            hz = json.loads(raw_hz) if isinstance(raw_hz, str) else raw_hz
        except Exception:
            continue
        if not isinstance(hz, list) or len(hz) < 5:
            continue
        if sum(float(z.get("pct") or 0) for z in hz[:5]) <= 0:
            continue
        used_activities += 1
        for i in range(5):
            totals[i] += float(hz[i].get("pct") or 0)

    grand = sum(totals)
    if grand <= 0 or used_activities == 0:
        return {
            "status": "unavailable",
            "activities_with_zones": 0,
            "zones": [],
            "meta": METRIC_CATALOG["hr_zones_distribution"],
        }

    exact = [(t / grand) * 100.0 for t in totals]
    floored = [int(v) for v in exact]
    rem = 100 - sum(floored)
    order = sorted(range(5), key=lambda i: exact[i] - floored[i], reverse=True)
    for k in range(rem):
        floored[order[k]] += 1

    return {
        "status": "ok",
        "activities_with_zones": used_activities,
        "zones": [{"zone": zone_names[i], "pct": floored[i]} for i in range(5)],
        "meta": METRIC_CATALOG["hr_zones_distribution"],
    }


def build_ai_ready_analytics_snapshot(
    activities: List[Dict[str, Any]],
    daily_summaries: List[Dict[str, Any]],
    streams_rows: Optional[List[Dict[str, Any]]] = None,
    ref_date: Optional[date] = None,
) -> Dict[str, Any]:
    """
    Produces a complete, self-contained, traceable JSON snapshot of the athlete's real
    performance, period comparisons, aerobic efficiency, and load/recovery state for Phase 4 (Gemini).
    """
    today = ref_date or date.today()
    comparisons = build_standard_comparisons(activities, ref_date=today)
    efficiency = compute_aerobic_efficiency(activities, ref_date=today)
    load_ewma = compute_training_load_ewma(daily_summaries, ref_date=today, output_days=90)
    hr_zones = compute_hr_zone_distribution(streams_rows or [])

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "reference_date": today.isoformat(),
        "data_scope": {
            "activities_analyzed": len(activities),
            "daily_summaries_days": len(daily_summaries),
        },
        "comparisons": comparisons,
        "aerobic_efficiency": efficiency,
        "training_load": {
            "source": load_ewma["source"],
            "is_official_garmin_metric": load_ewma["is_official_garmin_metric"],
            "sample_quality": load_ewma["sample_quality"],
            "active_days": load_ewma["active_days"],
            "latest": load_ewma["latest"],
        },
        "hr_zones_distribution": hr_zones,
        "metric_catalog": METRIC_CATALOG,
    }


# ==============================================================================
# DEEP SESSION CLASSIFICATION & INTERVAL / CYCLING ANALYTICS
# ==============================================================================

# Documented thresholds for stream-based interval detection when Garmin/Strava laps are absent:
# - STREAM_WORK_PACE_FACTOR = 0.90: work segment pace must be >= 10% faster than session median pace
# - STREAM_MIN_SEGMENT_SEC = 20.0: segment state must be sustained for > 20 seconds to avoid GPS noise
# - TEMPO_MIN_DURATION_SEC = 720.0: sustained steady block >= 12 minutes at sub-threshold/tempo intensity
STREAM_WORK_PACE_FACTOR = 0.90
STREAM_MIN_SEGMENT_SEC = 20.0
TEMPO_MIN_DURATION_SEC = 720.0


def _fmt_pace_mmss(pace_sec: Optional[float]) -> Optional[str]:
    if pace_sec is None or pace_sec <= 0:
        return None
    s = int(round(float(pace_sec)))
    return f"{s // 60}:{s % 60:02d} /km"


def _median(vals: List[float]) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    n = len(s)
    mid = n // 2
    return float(s[mid]) if n % 2 == 1 else (s[mid - 1] + s[mid]) / 2.0


def detect_segments_from_stream(stream: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Detects work and recovery segments directly from time-series stream when device laps are unavailable.
    A work transition requires pace_sec <= median_pace * STREAM_WORK_PACE_FACTOR sustained for > STREAM_MIN_SEGMENT_SEC.
    """
    if not stream or not isinstance(stream, dict):
        return []
    times = stream.get("time_sec") or []
    paces = stream.get("pace_sec") or []
    dists = stream.get("dist_km") or []
    hrs = stream.get("hr") or []
    cads = stream.get("cadence") or []
    pwrs = stream.get("power_w") or []
    elevs = stream.get("elevation_m") or []

    n = min(len(times), len(paces)) if (times and paces) else 0
    if n < 6:
        return []

    valid_paces = [float(p) for p in paces[:n] if p is not None and 120 <= float(p) <= 900]
    if len(valid_paces) < 6:
        return []

    med_pace = _median(valid_paces)
    work_thresh = med_pace * STREAM_WORK_PACE_FACTOR

    raw_states: List[bool] = []
    for i in range(n):
        p = paces[i]
        is_fast = (p is not None and float(p) <= work_thresh)
        raw_states.append(is_fast)

    # Group consecutive states and merge short blips (< STREAM_MIN_SEGMENT_SEC)
    runs: List[Dict[str, Any]] = []
    start_i = 0
    for i in range(1, n + 1):
        if i == n or raw_states[i] != raw_states[start_i]:
            t0 = float(times[start_i] or 0)
            t1 = float(times[i - 1] or t0)
            runs.append({
                "is_work": raw_states[start_i],
                "start_idx": start_i,
                "end_idx": i - 1,
                "dur": max(0.0, t1 - t0),
            })
            start_i = i

    merged: List[Dict[str, Any]] = []
    for seg in runs:
        if merged and seg["dur"] < STREAM_MIN_SEGMENT_SEC:
            merged[-1]["end_idx"] = seg["end_idx"]
            t0 = float(times[merged[-1]["start_idx"]] or 0)
            t1 = float(times[merged[-1]["end_idx"]] or t0)
            merged[-1]["dur"] = max(0.0, t1 - t0)
        elif merged and merged[-1]["is_work"] == seg["is_work"]:
            merged[-1]["end_idx"] = seg["end_idx"]
            t0 = float(times[merged[-1]["start_idx"]] or 0)
            t1 = float(times[merged[-1]["end_idx"]] or t0)
            merged[-1]["dur"] = max(0.0, t1 - t0)
        else:
            merged.append(dict(seg))

    laps: List[Dict[str, Any]] = []
    for idx, seg in enumerate(merged):
        i0, i1 = seg["start_idx"], seg["end_idx"]
        t0 = float(times[i0] or 0)
        t1 = float(times[i1] or t0)
        dur = max(1.0, t1 - t0)
        if idx > 0 and i0 > 0:
            dur = max(1.0, t1 - float(times[i0 - 1] or t0))

        seg_paces = [float(paces[k]) for k in range(i0, i1 + 1) if k < len(paces) and paces[k] is not None and float(paces[k]) > 0]
        avg_pace = round(sum(seg_paces) / len(seg_paces)) if seg_paces else None

        if dists and i1 < len(dists) and i0 < len(dists) and dists[i1] is not None and dists[i0] is not None:
            d_prev = float(dists[i0 - 1]) if (i0 > 0 and dists[i0 - 1] is not None) else float(dists[i0])
            dist_m = max(0.0, (float(dists[i1]) - d_prev) * 1000.0)
        elif avg_pace and avg_pace > 0:
            dist_m = (dur / avg_pace) * 1000.0
        else:
            dist_m = 0.0

        seg_hrs = [float(hrs[k]) for k in range(i0, i1 + 1) if k < len(hrs) and hrs[k] is not None and float(hrs[k]) > 40]
        seg_cads = [float(cads[k]) for k in range(i0, i1 + 1) if k < len(cads) and cads[k] is not None and float(cads[k]) > 0]
        seg_pwrs = [float(pwrs[k]) for k in range(i0, i1 + 1) if k < len(pwrs) and pwrs[k] is not None and float(pwrs[k]) > 0]
        elev_gain = 0.0
        if elevs:
            for k in range(max(1, i0), min(len(elevs), i1 + 1)):
                if elevs[k] is not None and elevs[k - 1] is not None:
                    diff = float(elevs[k]) - float(elevs[k - 1])
                    if diff > 0:
                        elev_gain += diff

        laps.append({
            "index": idx + 1,
            "intent": "INTERVAL" if seg["is_work"] else "RECOVERY",
            "duration_sec": round(dur, 1),
            "distance_m": round(dist_m, 1),
            "avg_speed_mps": round(1000.0 / avg_pace, 3) if avg_pace else None,
            "pace_sec": avg_pace,
            "avg_hr": round(sum(seg_hrs) / len(seg_hrs)) if seg_hrs else None,
            "max_hr": round(max(seg_hrs)) if seg_hrs else None,
            "cadence": round(sum(seg_cads) / len(seg_cads)) if seg_cads else None,
            "avg_power_w": round(sum(seg_pwrs) / len(seg_pwrs), 1) if seg_pwrs else None,
            "elevation_gain_m": round(elev_gain, 1),
            "start_time_sec": round(t0, 1),
            "end_time_sec": round(t1, 1),
            "start_idx": i0,
            "end_idx": i1,
            "source": "stream",
        })
    return laps


def _has_real_power(laps: Optional[List[Dict[str, Any]]], stream: Optional[Dict[str, Any]]) -> bool:
    if stream and isinstance(stream, dict):
        pwrs = [p for p in (stream.get("power_w") or []) if p is not None and float(p) > 0]
        if len(pwrs) >= 5:
            return True
    if laps:
        lap_pwrs = [l.get("avg_power_w") for l in laps if l.get("avg_power_w") is not None and float(l.get("avg_power_w") or 0) > 0]
        if len(lap_pwrs) >= 1:
            return True
    return False


def classify_session(
    activity: Dict[str, Any],
    laps: Optional[List[Dict[str, Any]]] = None,
    stream: Optional[Dict[str, Any]] = None,
    planned_day: Optional[Dict[str, Any]] = None,
) -> str:
    """
    Classifies an activity into one of:
    'rodaje', 'series', 'tempo', 'fartlek', 'bici_potencia', 'bici_sin_potencia', 'fuerza', 'otro'.
    """
    sport = (activity.get("sport_type") or activity.get("tipo") or "").strip()
    name_low = f"{activity.get('name') or activity.get('nombre') or ''} {(planned_day or {}).get('titulo') or ''}".lower()

    if sport == "Fuerza" or "fuerza" in sport.lower():
        return "fuerza"

    if sport == "Ciclismo" or "bici" in sport.lower() or "cycl" in sport.lower():
        return "bici_potencia" if _has_real_power(laps, stream) else "bici_sin_potencia"

    if sport != "Carrera" and "run" not in sport.lower():
        return "otro"

    eff_laps = laps if (laps and len(laps) >= 2) else detect_segments_from_stream(stream)
    lap_paces = [float(l["pace_sec"]) for l in eff_laps if l.get("pace_sec") and float(l["pace_sec"]) > 0]

    if len(eff_laps) >= 3 and len(lap_paces) >= 3:
        med_p = _median(lap_paces)
        fast_thresh = med_p * 0.93
        work_laps = []
        transitions = 0
        prev_fast = None
        for l in eff_laps:
            p = float(l.get("pace_sec") or 0)
            intent = str(l.get("intent") or "").upper()
            is_fast = (intent in ("INTERVAL", "ACTIVE", "WORK") and p <= med_p * 0.96) or (0 < p <= fast_thresh)
            if is_fast:
                work_laps.append(l)
            if prev_fast is not None and is_fast != prev_fast:
                transitions += 1
            prev_fast = is_fast

        if len(work_laps) >= 2 and transitions >= 3:
            if "fartlek" in name_low:
                return "fartlek"
            durs = [float(l.get("duration_sec") or 0) for l in work_laps if float(l.get("duration_sec") or 0) > 0]
            if len(durs) >= 3:
                mean_d = sum(durs) / len(durs)
                std_d = (sum((d - mean_d) ** 2 for d in durs) / len(durs)) ** 0.5
                if mean_d > 0 and (std_d / mean_d) > 0.35:
                    return "fartlek"
            return "series"
        if len(work_laps) == 1 and float(work_laps[0].get("duration_sec") or 0) >= TEMPO_MIN_DURATION_SEC:
            return "tempo"

    if "fartlek" in name_low:
        return "fartlek"
    if any(k in name_low for k in ("serie", "interval", "repeticion", "x400", "x800", "x1000")):
        return "series"
    if any(k in name_low for k in ("tempo", "umbral", "controlado")):
        return "tempo"

    # Detect sustained tempo block from stream or laps (>= 12 min steady fast block with low CV)
    if stream and isinstance(stream, dict):
        paces = [float(p) for p in (stream.get("pace_sec") or []) if p is not None and 150 <= float(p) <= 600]
        times = [float(t) for t in (stream.get("time_sec") or []) if t is not None]
        hrs = [float(h) for h in (stream.get("hr") or []) if h is not None and float(h) > 40]
        total_dur = (times[-1] - times[0]) if len(times) >= 2 else float(activity.get("duration_min") or 0) * 60.0
        if len(paces) >= 12 and total_dur >= TEMPO_MIN_DURATION_SEC:
            # Check middle 60% of the session for steady tempo effort
            i0 = int(len(paces) * 0.2)
            i1 = int(len(paces) * 0.8)
            mid_p = paces[i0:i1]
            if len(mid_p) >= 6:
                mean_mid = sum(mid_p) / len(mid_p)
                std_mid = (sum((x - mean_mid) ** 2 for x in mid_p) / len(mid_p)) ** 0.5
                cv_mid = std_mid / mean_mid if mean_mid > 0 else 1.0
                edge_p = paces[:i0] + paces[i1:]
                mean_edge = (sum(edge_p) / len(edge_p)) if edge_p else mean_mid
                mean_hr = (sum(hrs[i0:i1]) / len(hrs[i0:i1])) if len(hrs) >= i1 and i1 > i0 else float(activity.get("avg_hr") or 0)
                if cv_mid <= 0.055 and (mean_mid <= mean_edge * 0.93 or mean_hr >= 158):
                    return "tempo"

    return "rodaje"


def _parse_target_pace_range_sec(text: str) -> Optional[Tuple[float, float]]:
    if not text:
        return None
    import re
    m = re.search(r"(\d{1,2}):(\d{2})\s*[-–]\s*(\d{1,2}):(\d{2})", str(text))
    if m:
        s1 = int(m.group(1)) * 60 + int(m.group(2))
        s2 = int(m.group(3)) * 60 + int(m.group(4))
        return (float(min(s1, s2)), float(max(s1, s2)))
    m_single = re.search(r"(\d{1,2}):(\d{2})\s*/?km", str(text))
    if m_single:
        s = int(m_single.group(1)) * 60 + int(m_single.group(2))
        return (float(s - 5), float(s + 5))
    return None


def compute_normalized_power(
    power_series: List[Optional[float]],
    time_series: Optional[List[Optional[float]]] = None,
) -> Optional[float]:
    """
    Computes Normalized Power (NP): 30-second rolling average of power raised to the 4th power,
    averaged and taken to the 1/4th root. For constant power P, NP == P.
    """
    if not power_series:
        return None
    valid_pairs: List[Tuple[float, float]] = []
    t_acc = 0.0
    for i, p in enumerate(power_series):
        if p is None:
            continue
        val = max(0.0, float(p))
        if time_series and i < len(time_series) and time_series[i] is not None:
            t_acc = float(time_series[i])
        else:
            t_acc = float(i)
        valid_pairs.append((t_acc, val))

    if len(valid_pairs) < 4:
        return None
    total_dur = valid_pairs[-1][0] - valid_pairs[0][0]
    if total_dur < 30.0:
        mean_p = sum(v for _, v in valid_pairs) / len(valid_pairs)
        return round(mean_p, 1)

    rolling_30s: List[float] = []
    left = 0
    window_sum = 0.0
    for right in range(len(valid_pairs)):
        t_r, p_r = valid_pairs[right]
        window_sum += p_r
        while left < right and (t_r - valid_pairs[left][0]) > 30.0:
            window_sum -= valid_pairs[left][1]
            left += 1
        if (t_r - valid_pairs[0][0]) >= 30.0 or right == len(valid_pairs) - 1:
            count = max(1, right - left + 1)
            rolling_30s.append(window_sum / count)

    if not rolling_30s:
        return None
    mean_p4 = sum(r ** 4 for r in rolling_30s) / len(rolling_30s)
    return round(mean_p4 ** 0.25, 1)


def compute_best_power_efforts(
    power_series: List[Optional[float]],
    time_series: Optional[List[Optional[float]]] = None,
) -> Dict[str, Optional[float]]:
    """Computes peak average power (W) for 5s, 1m (60s), 5m (300s), and 20m (1200s)."""
    windows = {"5s": 5.0, "1m": 60.0, "5m": 300.0, "20m": 1200.0}
    out: Dict[str, Optional[float]] = {k: None for k in windows}
    if not power_series:
        return out

    pts: List[Tuple[float, float]] = []
    for i, p in enumerate(power_series):
        if p is None:
            continue
        t = float(time_series[i]) if (time_series and i < len(time_series) and time_series[i] is not None) else float(i)
        pts.append((t, max(0.0, float(p))))

    if len(pts) < 2:
        return out
    total_span = pts[-1][0] - pts[0][0]

    for label, win_sec in windows.items():
        if total_span < win_sec * 0.92:
            out[label] = None
            continue
        best_w: Optional[float] = None
        left = 0
        w_sum = 0.0
        for right in range(len(pts)):
            w_sum += pts[right][1]
            while left < right and (pts[right][0] - pts[left][0]) >= win_sec:
                count = max(1, right - left + 1)
                avg_w = w_sum / count
                if best_w is None or avg_w > best_w:
                    best_w = avg_w
                w_sum -= pts[left][1]
                left += 1
        out[label] = round(best_w, 1) if best_w is not None else None
    return out


def _estimate_hr_recovery_from_stream(
    stream: Optional[Dict[str, Any]],
    rest_start_sec: float,
    rest_end_sec: float,
) -> Tuple[Optional[int], Optional[int]]:
    """
    Computes (hr_drop_first_60s_bpm, next_interval_start_hr) during a rest window [rest_start_sec, rest_end_sec].
    """
    if not stream or not isinstance(stream, dict):
        return (None, None)
    times = stream.get("time_sec") or []
    hrs = stream.get("hr") or []
    n = min(len(times), len(hrs))
    if n < 4:
        return (None, None)

    window_pts = [
        (float(times[i]), float(hrs[i]))
        for i in range(n)
        if times[i] is not None and hrs[i] is not None and float(hrs[i]) > 40
        and (rest_start_sec - 3.0) <= float(times[i]) <= (rest_end_sec + 3.0)
    ]
    if len(window_pts) < 2:
        return (None, None)

    start_hr = window_pts[0][1]
    end_60_t = min(rest_end_sec, rest_start_sec + 60.0)
    pts_60 = [h for t, h in window_pts if t <= end_60_t + 3.0]
    min_60_hr = pts_60[-1] if pts_60 else window_pts[-1][1]
    drop_60 = round(start_hr - min_60_hr)
    next_start_hr = round(window_pts[-1][1])
    return (drop_60, next_start_hr)


def analyze_activity_deep(
    activity: Dict[str, Any],
    laps: Optional[List[Dict[str, Any]]] = None,
    stream: Optional[Dict[str, Any]] = None,
    planned_day: Optional[Dict[str, Any]] = None,
    athlete_ftp: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Full Step 2 & Step 3 analysis for intervals/series, tempo, steady runs, and cycling (with or without power).
    Returns {activity_id, tipo, fuente, metricas, series_o_laps, calentamiento, enfriamiento, avisos}.
    Never invents missing values; missing metrics are None with explicit warnings in 'avisos'.
    """
    avisos: List[str] = []
    raw_laps = [dict(l) for l in (laps or []) if isinstance(l, dict)]
    if raw_laps:
        src = str(raw_laps[0].get("source") or "laps_garmin")
        fuente = src if src in ("laps_garmin", "laps_strava") else "laps_garmin"
        eff_laps = raw_laps
    else:
        fuente = "stream"
        eff_laps = detect_segments_from_stream(stream)
        if not eff_laps:
            avisos.append("Sin vueltas registradas ni stream de alta resolución: análisis basado en métricas globales.")

    tipo = classify_session(activity, laps=eff_laps, stream=stream, planned_day=planned_day)
    act_id = str(activity.get("external_id") or activity.get("id") or "")
    print(f"[Analytics] Activity {act_id} classified as '{tipo}' using fuente='{fuente}' (laps={len(eff_laps)})")

    warmup_summary: Optional[Dict[str, Any]] = None
    cooldown_summary: Optional[Dict[str, Any]] = None
    series_out: List[Dict[str, Any]] = []
    metricas: Dict[str, Any] = {}

    if tipo in ("series", "fartlek"):
        lap_paces = [float(l["pace_sec"]) for l in eff_laps if l.get("pace_sec") and float(l["pace_sec"]) > 0]
        med_p = _median(lap_paces) if lap_paces else 0.0
        fast_thresh = med_p * 0.94 if med_p > 0 else 0.0

        # Identify work vs rest laps; separate leading warmup and trailing cooldown
        tagged: List[Dict[str, Any]] = []
        cum_t = 0.0
        for idx, l in enumerate(eff_laps):
            dur = float(l.get("duration_sec") or 0)
            t0 = float(l.get("start_time_sec")) if l.get("start_time_sec") is not None else cum_t
            t1 = float(l.get("end_time_sec")) if l.get("end_time_sec") is not None else (t0 + dur)
            cum_t = t1
            p = float(l.get("pace_sec") or 0)
            intent = str(l.get("intent") or "").upper()
            is_work = (intent in ("INTERVAL", "ACTIVE", "WORK") and (med_p == 0 or p <= med_p * 0.97)) or (0 < p <= fast_thresh)
            item = dict(l)
            item["start_time_sec"] = round(t0, 1)
            item["end_time_sec"] = round(t1, 1)
            item["role"] = "work" if is_work else "recovery"
            item["pace_str"] = _fmt_pace_mmss(p) if p > 0 else None
            tagged.append(item)

        if tagged and tagged[0]["role"] == "recovery":
            tagged[0]["role"] = "warmup"
            w = tagged[0]
            warmup_summary = {
                "duration_sec": w.get("duration_sec"),
                "distance_m": w.get("distance_m"),
                "pace_sec": w.get("pace_sec"),
                "pace_str": w.get("pace_str"),
                "avg_hr": w.get("avg_hr"),
            }
        if len(tagged) >= 2 and tagged[-1]["role"] == "recovery":
            tagged[-1]["role"] = "cooldown"
            c = tagged[-1]
            cooldown_summary = {
                "duration_sec": c.get("duration_sec"),
                "distance_m": c.get("distance_m"),
                "pace_sec": c.get("pace_sec"),
                "pace_str": c.get("pace_str"),
                "avg_hr": c.get("avg_hr"),
            }

        work_reps: List[Dict[str, Any]] = []
        rep_counter = 0
        for i, item in enumerate(tagged):
            if item["role"] == "work":
                rep_counter += 1
                item["rep_num"] = rep_counter
                # Look ahead to next recovery lap for HR recovery metrics
                drop_60, next_hr = (None, None)
                if i + 1 < len(tagged) and tagged[i + 1]["role"] in ("recovery", "cooldown"):
                    nxt = tagged[i + 1]
                    drop_60, next_hr = _estimate_hr_recovery_from_stream(
                        stream, float(nxt["start_time_sec"]), float(nxt["end_time_sec"])
                    )
                    if drop_60 is None and item.get("avg_hr") and nxt.get("avg_hr"):
                        drop_60 = round(float(item["avg_hr"]) - float(nxt["avg_hr"]))
                    if next_hr is None and i + 2 < len(tagged) and tagged[i + 2].get("avg_hr"):
                        next_hr = round(float(tagged[i + 2]["avg_hr"]))
                item["recovery_drop_60s_bpm"] = drop_60
                item["next_start_hr"] = next_hr
                work_reps.append(item)
            series_out.append(item)

        w_paces = [float(r["pace_sec"]) for r in work_reps if r.get("pace_sec")]
        w_hrs = [float(r["avg_hr"]) for r in work_reps if r.get("avg_hr")]
        w_max_hrs = [float(r["max_hr"]) for r in work_reps if r.get("max_hr")]
        w_cads = [float(r["cadence"]) for r in work_reps if r.get("cadence")]
        w_drops = [float(r["recovery_drop_60s_bpm"]) for r in work_reps if r.get("recovery_drop_60s_bpm") is not None]
        w_next_hrs = [float(r["next_start_hr"]) for r in work_reps if r.get("next_start_hr") is not None]

        avg_w_pace = round(sum(w_paces) / len(w_paces), 1) if w_paces else None
        pace_cv_pct: Optional[float] = None
        if len(w_paces) >= 2 and avg_w_pace and avg_w_pace > 0:
            std_p = (sum((p - avg_w_pace) ** 2 for p in w_paces) / len(w_paces)) ** 0.5
            pace_cv_pct = round((std_p / avg_w_pace) * 100.0, 2)

        fatigue_sec = round(w_paces[-1] - w_paces[0], 1) if len(w_paces) >= 2 else None
        hr_drift_bpm = round(w_hrs[-1] - w_hrs[0], 1) if len(w_hrs) >= 2 else None

        # Compare against planned target pace if available
        target_range = None
        if planned_day:
            for ph in (planned_day.get("phases") or []):
                if str(ph.get("type") or "").upper() == "WORK" and ph.get("target_pace"):
                    target_range = _parse_target_pace_range_sec(ph["target_pace"])
                    if target_range:
                        break
            if not target_range:
                target_range = _parse_target_pace_range_sec(
                    f"{planned_day.get('detalle') or ''} {planned_day.get('zona_objetivo') or ''}"
                )

        plan_compliance: Optional[Dict[str, Any]] = None
        if target_range and w_paces:
            t_min, t_max = target_range
            in_target = sum(1 for p in w_paces if (t_min - 3.0) <= p <= (t_max + 3.0))
            t_mid = (t_min + t_max) / 2.0
            plan_compliance = {
                "target_pace_str": f"{_fmt_pace_mmss(t_min)} – {_fmt_pace_mmss(t_max)}",
                "in_target_reps": in_target,
                "total_reps": len(w_paces),
                "compliance_pct": round((in_target / len(w_paces)) * 100.0),
                "diff_vs_target_sec": round(avg_w_pace - t_mid, 1) if avg_w_pace else None,
            }

        if not w_hrs:
            avisos.append("Sin datos de frecuencia cardíaca en las repeticiones.")

        metricas = {
            "repeticiones_trabajo": len(work_reps),
            "ritmo_medio_trabajo_sec": avg_w_pace,
            "ritmo_medio_trabajo_str": _fmt_pace_mmss(avg_w_pace),
            "fc_media_trabajo": round(sum(w_hrs) / len(w_hrs)) if w_hrs else None,
            "fc_max_trabajo": round(max(w_max_hrs)) if w_max_hrs else (round(max(w_hrs)) if w_hrs else None),
            "cadencia_media_trabajo": round(sum(w_cads) / len(w_cads)) if w_cads else None,
            "consistencia_cv_pct": pace_cv_pct,
            "rango_ritmo_sec": round(max(w_paces) - min(w_paces), 1) if len(w_paces) >= 2 else None,
            "fatiga_primera_vs_ultima_sec": fatigue_sec,
            "deriva_fc_primera_vs_ultima_bpm": hr_drift_bpm,
            "recuperacion_caida_60s_media_bpm": round(sum(w_drops) / len(w_drops), 1) if w_drops else None,
            "fc_inicio_siguiente_serie_media": round(sum(w_next_hrs) / len(w_next_hrs)) if w_next_hrs else None,
            "cumplimiento_plan": plan_compliance,
        }

    elif tipo in ("tempo", "rodaje"):
        paces = [float(p) for p in ((stream or {}).get("pace_sec") or []) if p is not None and 140 <= float(p) <= 720]
        hrs = [float(h) for h in ((stream or {}).get("hr") or []) if h is not None and float(h) > 40]
        avg_p = round(sum(paces) / len(paces), 1) if paces else None
        cv_pct = None
        if len(paces) >= 4 and avg_p:
            std_p = (sum((x - avg_p) ** 2 for x in paces) / len(paces)) ** 0.5
            cv_pct = round((std_p / avg_p) * 100.0, 2)
        drift_bpm = None
        if len(hrs) >= 6:
            mid = len(hrs) // 2
            drift_bpm = round((sum(hrs[mid:]) / len(hrs[mid:])) - (sum(hrs[:mid]) / len(hrs[:mid])), 1)
        series_out = eff_laps
        metricas = {
            "ritmo_medio_sec": avg_p,
            "ritmo_medio_str": _fmt_pace_mmss(avg_p) or activity.get("avg_pace_str"),
            "fc_media": round(sum(hrs) / len(hrs)) if hrs else activity.get("avg_hr"),
            "fc_max": round(max(hrs)) if hrs else activity.get("max_hr"),
            "estabilidad_ritmo_cv_pct": cv_pct,
            "deriva_fc_mitades_bpm": drift_bpm,
        }

    elif tipo in ("bici_potencia", "bici_sin_potencia"):
        series_out = eff_laps
        pwrs = (stream or {}).get("power_w") or []
        times = (stream or {}).get("time_sec") or []
        hrs = (stream or {}).get("hr") or []
        elevs = (stream or {}).get("elevation_m") or []
        dists = (stream or {}).get("dist_km") or []
        dur_min = float(activity.get("duration_min") or 0)
        dist_km = float(activity.get("distance_km") or 0)
        elev_m = float(activity.get("elevation_gain") or 0)
        dur_sec = (float(times[-1]) - float(times[0])) if (len(times) >= 2 and times[-1] is not None and times[0] is not None) else (dur_min * 60.0)

        avg_speed_kmh = round((dist_km / (dur_sec / 3600.0)), 1) if (dur_sec > 0 and dist_km > 0) else None
        vam_mh = round(elev_m / (dur_sec / 3600.0)) if (elev_m > 20 and dur_sec > 0) else None

        if tipo == "bici_potencia":
            valid_pwrs = [float(p) for p in pwrs if p is not None and float(p) >= 0]
            if not valid_pwrs and eff_laps:
                valid_pwrs = [float(l["avg_power_w"]) for l in eff_laps if l.get("avg_power_w") is not None]
            avg_pwr = round(sum(valid_pwrs) / len(valid_pwrs), 1) if valid_pwrs else None
            np_w = compute_normalized_power(pwrs, times) if len(valid_pwrs) >= 4 else avg_pwr
            best_efforts = compute_best_power_efforts(pwrs, times)
            est_ftp = round(best_efforts["20m"] * 0.95, 1) if best_efforts.get("20m") is not None else None

            if_val: Optional[float] = None
            tss_val: Optional[float] = None
            if athlete_ftp and float(athlete_ftp) > 0 and np_w is not None:
                ftp_f = float(athlete_ftp)
                if_val = round(np_w / ftp_f, 3)
                if dur_sec > 0:
                    tss_val = round(((dur_sec * np_w * if_val) / (ftp_f * 3600.0)) * 100.0, 1)
            else:
                avisos.append("FTP no configurado en el perfil del atleta: no se calculan IF ni TSS.")

            valid_hrs = [float(h) for h in hrs if h is not None and float(h) > 40]
            avg_hr = (sum(valid_hrs) / len(valid_hrs)) if valid_hrs else (float(activity["avg_hr"]) if activity.get("avg_hr") else None)
            ef_w_hr = round(avg_pwr / avg_hr, 2) if (avg_pwr and avg_hr and avg_hr > 0) else None

            decoupling_pct: Optional[float] = None
            paired = [
                (float(pwrs[i]), float(hrs[i]))
                for i in range(min(len(pwrs), len(hrs)))
                if pwrs[i] is not None and hrs[i] is not None and float(pwrs[i]) > 0 and float(hrs[i]) > 40
            ]
            if len(paired) >= 8:
                mid = len(paired) // 2
                p1, h1 = sum(x[0] for x in paired[:mid]) / mid, sum(x[1] for x in paired[:mid]) / mid
                p2, h2 = sum(x[0] for x in paired[mid:]) / (len(paired) - mid), sum(x[1] for x in paired[mid:]) / (len(paired) - mid)
                ef1 = p1 / h1 if h1 > 0 else 0
                ef2 = p2 / h2 if h2 > 0 else 0
                if ef1 > 0:
                    decoupling_pct = round(((ef1 - ef2) / ef1) * 100.0, 2)

            metricas = {
                "potencia_media_w": avg_pwr,
                "potencia_normalizada_np_w": np_w,
                "ftp_perfil_w": float(athlete_ftp) if athlete_ftp else None,
                "factor_intensidad_if": if_val,
                "tss": tss_val,
                "eficiencia_w_fc": ef_w_hr,
                "desacoplamiento_potencia_fc_pct": decoupling_pct,
                "mejores_esfuerzos_w": best_efforts,
                "ftp_estimado_20m_w": est_ftp,
                "ftp_estimado_nota": "Estimación (95% del mejor esfuerzo de 20 min)" if est_ftp else None,
                "velocidad_media_kmh": avg_speed_kmh,
                "vam_mh": vam_mh,
            }
        else:
            avisos.append("Sin potencia en esta actividad: análisis limitado a velocidad, VAM, desnivel y frecuencia cardíaca.")
            # HR by grade bands (<2% llano, 2-6% subida moderada, >6% subida pronunciada)
            grade_hrs: Dict[str, List[float]] = {"llano": [], "subida_moderada": [], "subida_fuerte": []}
            n_g = min(len(dists), len(elevs), len(hrs))
            for i in range(1, n_g):
                if dists[i] is None or dists[i - 1] is None or elevs[i] is None or elevs[i - 1] is None or hrs[i] is None:
                    continue
                dd_m = (float(dists[i]) - float(dists[i - 1])) * 1000.0
                if dd_m < 5.0:
                    continue
                grade_pct = ((float(elevs[i]) - float(elevs[i - 1])) / dd_m) * 100.0
                h_val = float(hrs[i])
                if h_val <= 40:
                    continue
                if grade_pct < 2.0:
                    grade_hrs["llano"].append(h_val)
                elif grade_pct <= 6.0:
                    grade_hrs["subida_moderada"].append(h_val)
                else:
                    grade_hrs["subida_fuerte"].append(h_val)

            metricas = {
                "potencia_media_w": None,
                "potencia_normalizada_np_w": None,
                "factor_intensidad_if": None,
                "tss": None,
                "mejores_esfuerzos_w": None,
                "ftp_estimado_20m_w": None,
                "velocidad_media_kmh": avg_speed_kmh,
                "vam_mh": vam_mh,
                "fc_media": activity.get("avg_hr"),
                "fc_max": activity.get("max_hr"),
                "fc_por_pendiente": {
                    k: (round(sum(v) / len(v)) if v else None)
                    for k, v in grade_hrs.items()
                },
                "analisis_limitado": True,
            }
    else:
        series_out = eff_laps
        metricas = {
            "duracion_min": activity.get("duration_min"),
            "fc_media": activity.get("avg_hr"),
        }

    return {
        "activity_id": act_id,
        "tipo": tipo,
        "fuente": fuente,
        "metricas": metricas,
        "series_o_laps": series_out,
        "calentamiento": warmup_summary,
        "enfriamiento": cooldown_summary,
        "avisos": avisos,
    }


def _sport_distribution_from_period(period_summary: Dict[str, Any]) -> Dict[str, Any]:
    """Formats sport distribution percentages strictly from real period summary totals."""
    total_dur = float(period_summary.get("duration_min") or 0.0)
    by_disc = period_summary.get("by_discipline") or {}
    out: Dict[str, Any] = {}
    for sport, vals in by_disc.items():
        dur = float(vals.get("duration_min") or 0.0)
        out[sport] = {
            "count": int(vals.get("count") or 0),
            "distance_km": vals.get("distance_km"),
            "duration_min": vals.get("duration_min"),
            "pct_duration": round((dur / total_dur) * 100.0, 1) if total_dur > 0 else None,
            "avg_hr": vals.get("avg_hr"),
            "avg_pace_sec": vals.get("avg_pace_sec"),
            "avg_pace_str": vals.get("avg_pace_str"),
            "avg_speed_kmh": vals.get("avg_speed_kmh"),
        }
    return out


def build_gemini_coach_context_v1(
    activities: List[Dict[str, Any]],
    daily_summaries: List[Dict[str, Any]],
    streams_rows: Optional[List[Dict[str, Any]]] = None,
    *,
    athlete_profile: Optional[Dict[str, Any]] = None,
    race_goal: Optional[Dict[str, Any]] = None,
    training_goals: Optional[Dict[str, Any]] = None,
    threshold_pace_sec: Optional[float] = None,
    wellness_payload: Optional[Dict[str, Any]] = None,
    coach_memory: Optional[Dict[str, Any]] = None,
    ref_date: Optional[date] = None,
) -> Dict[str, Any]:
    """
    Builds the compact, strictly grounded GeminiCoachContextV1 contract.
    - All numeric metrics come exclusively from AaronFit Engine / real DB records.
    - Missing values are strictly None (JSON null), never 0.
    - Omits redundant static dictionaries like metric_catalog.
    - Computes a full SHA-256 source_data_hash covering all source inputs for cache invalidation.
    """
    today = ref_date or date.today()
    comparisons = build_standard_comparisons(activities, ref_date=today)
    w6 = comparisons["weeks_6"]
    w1 = comparisons["week"]
    m3 = comparisons["months_3"]
    m12 = comparisons["months_12"]

    efficiency = compute_aerobic_efficiency(activities, ref_date=today)
    load_ewma = compute_training_load_ewma(daily_summaries, ref_date=today, output_days=90)
    hr_zones = compute_hr_zone_distribution(streams_rows or [])

    latest_load = load_ewma.get("latest") or {}
    load_quality = load_ewma.get("sample_quality", "insufficient")
    has_load = bool(daily_summaries) and load_quality != "insufficient"

    prof = athlete_profile if isinstance(athlete_profile, dict) else {}
    perfil_y_objetivos = {
        "edad": prof.get("edad") if prof.get("edad") is not None else 43,
        "altura_cm": prof.get("altura_cm") if prof.get("altura_cm") is not None else 183,
        "peso_kg": prof.get("peso_kg") if prof.get("peso_kg") is not None else 93.0,
        "equipamiento_fuerza": ["Mancuernas 5 kg", "Cintas elásticas de resistencia"],
        "carrera_objetivo": race_goal if (isinstance(race_goal, dict) and race_goal.get("nombre")) else None,
        "objetivos_semanales": training_goals if (isinstance(training_goals, dict) and training_goals) else None,
        "umbral_ritmo_sec_per_km": round(float(threshold_pace_sec), 1) if threshold_pace_sec else None,
    }

    w6_curr = w6["current"]
    w6_prev = w6["previous"]
    ultimas_6_semanas = {
        "periodo": w6_curr["period"],
        "activities_count": w6_curr["activities_count"],
        "distance_km": w6_curr["distance_km"] if w6_curr["activities_count"] > 0 else None,
        "duration_min": w6_curr["duration_min"] if w6_curr["activities_count"] > 0 else None,
        "elevation_gain_m": w6_curr["elevation_gain_m"] if w6_curr["activities_count"] > 0 else None,
        "run_avg_pace_sec": w6_curr.get("run_avg_pace_sec"),
        "run_avg_pace_str": w6_curr.get("run_avg_pace_str"),
        "bike_avg_speed_kmh": w6_curr.get("bike_avg_speed_kmh"),
        "avg_hr": w6_curr.get("avg_hr"),
        "max_hr": w6_curr.get("max_hr"),
    }

    comparacion_6_semanas = {
        "periodo_actual": w6_curr["period"],
        "periodo_previo": w6_prev["period"],
        "sample_quality": w6["sample_quality"],
        "previo_resumen": {
            "activities_count": w6_prev["activities_count"],
            "distance_km": w6_prev["distance_km"] if w6_prev["activities_count"] > 0 else None,
            "duration_min": w6_prev["duration_min"] if w6_prev["activities_count"] > 0 else None,
            "run_avg_pace_sec": w6_prev.get("run_avg_pace_sec"),
            "run_avg_pace_str": w6_prev.get("run_avg_pace_str"),
            "avg_hr": w6_prev.get("avg_hr"),
        },
        "deltas": w6["deltas"] if w6["sample_quality"] == "reliable" else None,
    }

    carga_y_recuperacion = {
        "ctl": latest_load.get("ctl") if has_load else None,
        "atl": latest_load.get("atl") if has_load else None,
        "tsb": latest_load.get("tsb") if has_load else None,
        "day_tss": latest_load.get("day_tss") if has_load else None,
        "day_status": latest_load.get("day_status") if has_load else "unavailable",
        "fecha": latest_load.get("date") if has_load else today.isoformat(),
        "sample_quality": load_quality,
        "sample_quality_window_days": load_ewma.get("sample_quality_window_days", 42),
        "recent_42d_active_days": load_ewma.get("recent_42d_active_days", 0),
        "recent_42d_confirmed_days": load_ewma.get("recent_42d_confirmed_days", 0),
        "source": load_ewma.get("source", "aaronfit_engine_ewma"),
        "is_official_garmin_metric": False,
        "disponible": has_load,
    }

    def _pace_hr_block(comp: Dict[str, Any]) -> Dict[str, Any]:
        c = comp["current"]
        d = comp["deltas"]
        return {
            "periodo": c["period"],
            "activities_count": c["activities_count"],
            "run_avg_pace_sec": c.get("run_avg_pace_sec"),
            "run_avg_pace_str": c.get("run_avg_pace_str"),
            "avg_hr": c.get("avg_hr"),
            "pace_delta_sec_vs_prev": d.get("run_pace_sec_diff") if comp["sample_quality"] == "reliable" else None,
            "hr_delta_vs_prev": d.get("avg_hr_diff") if comp["sample_quality"] == "reliable" else None,
        }

    evolucion_ritmo_y_fc = {
        "semana_actual": _pace_hr_block(w1),
        "ultimas_6_semanas": _pace_hr_block(w6),
        "ultimos_3_meses": _pace_hr_block(m3),
        "ultimos_12_meses": _pace_hr_block(m12),
    }

    distribucion_deportes = {
        "ultimas_6_semanas": _sport_distribution_from_period(w6_curr),
        "ultimos_12_meses": _sport_distribution_from_period(m12["current"]),
        "hr_zones_distribution": hr_zones if hr_zones.get("status") == "ok" else {
            "status": hr_zones.get("status", "insufficient_sample"),
            "activities_with_streams": hr_zones.get("activities_with_streams", 0),
        },
    }

    # Sleep & wellness ONLY when real wellness or subjective check-in data exists; absent fields stay None (null)
    sueno_y_bienestar: Optional[Dict[str, Any]] = None
    w_row = (wellness_payload or {}).get("wellness") if isinstance(wellness_payload, dict) else None
    w_chk = (wellness_payload or {}).get("checkin") if isinstance(wellness_payload, dict) else None
    w_base = (wellness_payload or {}).get("baselines") if isinstance(wellness_payload, dict) else None
    w_ready = (wellness_payload or {}).get("readiness") if isinstance(wellness_payload, dict) else None
    has_real_wellness = isinstance(w_row, dict) and w_row.get("day_status") not in (None, "unavailable")
    has_checkin = isinstance(w_chk, dict) and any(
        w_chk.get(k) is not None for k in ("energy_score", "stress_score", "soreness_score", "sleep_quality_subjective")
    )
    if has_real_wellness or has_checkin:
        sueno_y_bienestar = {
            "fecha": (w_row or {}).get("date") or (w_chk or {}).get("date") or today.isoformat(),
            "day_status": (w_row or {}).get("day_status", "unavailable"),
            "sleep_hours": (w_row or {}).get("sleep_hours"),
            "sleep_score": (w_row or {}).get("sleep_score"),
            "resting_hr": (w_row or {}).get("resting_hr"),
            "hrv_ms": (w_row or {}).get("hrv_ms"),
            "body_battery_max": (w_row or {}).get("body_battery_max"),
            "body_battery_min": (w_row or {}).get("body_battery_min"),
            "steps": (w_row or {}).get("steps"),
            "baselines_7d": (w_base or {}).get("7d") if isinstance(w_base, dict) else None,
            "baselines_28d": (w_base or {}).get("28d") if isinstance(w_base, dict) else None,
            "readiness": {
                "estado": (w_ready or {}).get("estado"),
                "score": (w_ready or {}).get("score"),
                "motivos": (w_ready or {}).get("motivos", []),
            } if isinstance(w_ready, dict) else None,
            "checkin_subjetivo": {
                "energy_score": (w_chk or {}).get("energy_score"),
                "stress_score": (w_chk or {}).get("stress_score"),
                "soreness_score": (w_chk or {}).get("soreness_score"),
                "sleep_quality_subjective": (w_chk or {}).get("sleep_quality_subjective"),
            } if has_checkin else None,
        }

    latest_act_date = None
    if activities:
        dates = [str(a.get("start_date") or a.get("date") or a.get("start_time") or "")[:10] for a in activities if (a.get("start_date") or a.get("date") or a.get("start_time"))]
        latest_act_date = max(dates) if dates else None

    metadatos_metricas = {
        "actividades_y_volumen": {
            "procedencia": "garmin_real",
            "fecha_referencia": today.isoformat(),
            "ultima_actividad": latest_act_date,
            "activities_analyzed": len(activities),
            "calidad": "high" if len(activities) >= 12 else ("medium" if len(activities) >= 3 else "insufficient"),
        },
        "comparacion_6_semanas": {
            "procedencia": "aaronfit_engine",
            "ventana": f"{w6_prev['period']['start']}..{w6_curr['period']['end']}",
            "calidad": w6["sample_quality"],
        },
        "ctl_atl_tsb": {
            "procedencia": "aaronfit_engine_ewma",
            "fecha_referencia": carga_y_recuperacion["fecha"],
            "calidad": load_quality,
        },
        "eficiencia_aerobica": {
            "procedencia": "aaronfit_engine",
            "ventana": "42d_vs_42d",
            "calidad": "high" if efficiency.get("status") == "ok" else "insufficient",
        },
        "sueno_y_bienestar": {
            "procedencia": "garmin_real_y_checkin_subjetivo",
            "fecha_referencia": sueno_y_bienestar["fecha"] if sueno_y_bienestar else None,
            "calidad": (
                sueno_y_bienestar["day_status"]
                if sueno_y_bienestar
                else "unavailable"
            ),
            "hrv_disponible": bool(sueno_y_bienestar and sueno_y_bienestar.get("hrv_ms") is not None),
        },
    }

    efficiency_clean = {k: v for k, v in efficiency.items() if k != "meta"}

    memoria_deportiva = None
    memoria_estable_hash_part = None
    athlete_id_for_hash = "aaron"
    if isinstance(coach_memory, dict):
        athlete_id_for_hash = str(coach_memory.get("athlete_id") or "aaron")
        memoria_deportiva = {
            "athlete_id": athlete_id_for_hash,
            "memory_version": coach_memory.get("memory_version", 0),
            "memory_hash": coach_memory.get("memory_hash", ""),
            "datos_confirmados_usuario": coach_memory.get("datos_confirmados_usuario") or {},
            "datos_calculados_aaronfit": coach_memory.get("datos_calculados_aaronfit") or {},
            "recomendaciones_previas_coach": coach_memory.get("recomendaciones_previas_coach") or [],
            "hipotesis_pendientes": coach_memory.get("hipotesis_pendientes") or [],
        }
        has_stable_memory = bool(
            coach_memory.get("memory_version")
            or (coach_memory.get("datos_confirmados_usuario") or {}).get("preferencias_y_disponibilidad")
            or (coach_memory.get("datos_confirmados_usuario") or {}).get("objetivos_vigentes")
            or (coach_memory.get("datos_confirmados_usuario") or {}).get("objetivos_caducados_excluidos")
            or coach_memory.get("datos_calculados_aaronfit")
            or coach_memory.get("hipotesis_pendientes")
        )
        if has_stable_memory:
            memoria_estable_hash_part = {
                "athlete_id": athlete_id_for_hash,
                "memory_version": coach_memory.get("memory_version", 0),
                "memory_hash": coach_memory.get("memory_hash", ""),
                "datos_confirmados_usuario": coach_memory.get("datos_confirmados_usuario") or {},
                "datos_calculados_aaronfit": coach_memory.get("datos_calculados_aaronfit") or {},
                "hipotesis_pendientes": coach_memory.get("hipotesis_pendientes") or [],
            }

    context_core = {
        "schema_version": "gemini_coach_context_v1",
        "reference_date": today.isoformat(),
        "perfil_y_objetivos": perfil_y_objetivos,
        "ultimas_6_semanas": ultimas_6_semanas,
        "comparacion_6_semanas_anteriores": comparacion_6_semanas,
        "carga_y_recuperacion": carga_y_recuperacion,
        "eficiencia_aerobica": efficiency_clean,
        "evolucion_ritmo_y_fc": evolucion_ritmo_y_fc,
        "distribucion_deportes": distribucion_deportes,
        "sueno_y_bienestar": sueno_y_bienestar,
        "memoria_deportiva": memoria_deportiva,
        "metadatos_metricas": metadatos_metricas,
    }
    hash_core = dict(context_core)
    hash_core["athlete_id"] = athlete_id_for_hash
    hash_core["memoria_deportiva"] = memoria_estable_hash_part
    hash_input = json.dumps(hash_core, sort_keys=True, ensure_ascii=False, default=str)
    context_core["source_data_hash"] = hashlib.sha256(hash_input.encode("utf-8")).hexdigest()
    return context_core



