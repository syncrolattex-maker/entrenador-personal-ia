"""
plan_config.py — Catálogo único de disciplinas, validación de objetivo unificado
y normalización/migración de IDs de sesión semanal para AaronFit.
"""
import math
from datetime import date, datetime, timedelta
import re
from typing import Any, Dict, List, Optional, Tuple


DISCIPLINE_CATALOG: Dict[str, Dict[str, Any]] = {
    "mantenimiento": {
        "id": "mantenimiento",
        "label": "Base / Mantenimiento",
        "km": None,
        "min_weeks": 0,
        "max_weekly_km": 35.0,
        "max_long_km": 14.0,
        "max_long_min": None,
        "taper_weeks": 0,
        "requires_date": False,
        "is_mountain": False,
        "default_weekly_km": 20.0,
        "default_bike_km": 35.0,
    },
    "ciclismo": {
        "id": "ciclismo",
        "label": "Gran Fondo Bici",
        "km": None,
        "min_weeks": 0,
        "max_weekly_km": 20.0,
        "max_long_km": 12.0,
        "max_long_min": None,
        "taper_weeks": 0,
        "requires_date": False,
        "is_mountain": False,
        "default_weekly_km": 12.0,
        "default_bike_km": 90.0,
    },
    "10k": {
        "id": "10k",
        "label": "Plan 10K",
        "km": 10.0,
        "min_weeks": 8,
        "max_weekly_km": 35.0,
        "max_long_km": 14.0,
        "max_long_min": None,
        "taper_weeks": 1,
        "requires_date": True,
        "is_mountain": False,
        "default_weekly_km": 26.0,
        "default_bike_km": 25.0,
    },
    "21k": {
        "id": "21k",
        "label": "Media Maratón (21K)",
        "km": 21.097,
        "min_weeks": 12,
        "max_weekly_km": 45.0,
        "max_long_km": 20.0,
        "max_long_min": None,
        "taper_weeks": 2,
        "requires_date": True,
        "is_mountain": False,
        "default_weekly_km": 34.0,
        "default_bike_km": 20.0,
    },
    "42k": {
        "id": "42k",
        "label": "Maratón (42K)",
        "km": 42.195,
        "min_weeks": 16,
        "max_weekly_km": 60.0,
        "max_long_km": 27.0,
        "max_long_min": None,
        "taper_weeks": 3,
        "requires_date": True,
        "is_mountain": False,
        "default_weekly_km": 42.0,
        "default_bike_km": 15.0,
    },
    "10k_mtn": {
        "id": "10k_mtn",
        "label": "10K Montaña / Trail",
        "km": 10.0,
        "min_weeks": 10,
        "max_weekly_km": 35.0,
        "max_long_km": None,
        "max_long_min": 100,
        "taper_weeks": 1,
        "requires_date": True,
        "is_mountain": True,
        "default_weekly_km": 26.0,
        "default_bike_km": 20.0,
    },
    "21k_mtn": {
        "id": "21k_mtn",
        "label": "21K Montaña / Media Trail",
        "km": 21.0,
        "min_weeks": 14,
        "max_weekly_km": 50.0,
        "max_long_km": None,
        "max_long_min": 180,
        "taper_weeks": 2,
        "requires_date": True,
        "is_mountain": True,
        "default_weekly_km": 35.0,
        "default_bike_km": 20.0,
    },
    "25k_mtn": {
        "id": "25k_mtn",
        "label": "25K Montaña / Trail",
        "km": 25.0,
        "min_weeks": 16,
        "max_weekly_km": 55.0,
        "max_long_km": None,
        "max_long_min": 210,
        "taper_weeks": 2,
        "requires_date": True,
        "is_mountain": True,
        "default_weekly_km": 38.0,
        "default_bike_km": 15.0,
    },
}

DISCIPLINE_CONFIG = DISCIPLINE_CATALOG

PACE_ZONE_MULTIPLIERS: Dict[str, Tuple[float, float]] = {
    "suave": (1.20, 1.30),
    "maraton": (1.08, 1.12),
    "media": (1.04, 1.06),
    "umbral": (0.99, 1.02),
    "series_10k": (0.95, 0.98),
}


def format_pace_mmss(sec_per_km: float) -> str:
    s_int = max(120, int(round(float(sec_per_km))))
    return f"{s_int // 60}:{s_int % 60:02d}"


def compute_zone_pace_range(threshold_sec: Optional[float], zone_key: str) -> Optional[Dict[str, Any]]:
    """Calcula rango de ritmo (s/km y string MM:SS - MM:SS) desde el umbral confirmado."""
    if threshold_sec is None or float(threshold_sec) <= 0:
        return None
    mult_fast, mult_slow = PACE_ZONE_MULTIPLIERS.get(zone_key, PACE_ZONE_MULTIPLIERS["suave"])
    t = float(threshold_sec)
    fast_s = round(t * mult_fast, 1)
    slow_s = round(t * mult_slow, 1)
    return {
        "zone_key": zone_key,
        "fast_sec": fast_s,
        "slow_sec": slow_s,
        "mid_sec": round((fast_s + slow_s) / 2.0, 1),
        "pace_range_str": f"{format_pace_mmss(fast_s)} - {format_pace_mmss(slow_s)}",
    }


def get_soft_discipline_ceilings(
    discipline: str,
    load_avg_4w_km: float = 0.0,
    ref_long_km: float = 0.0,
) -> Dict[str, Optional[float]]:
    """
    Techos blandos por disciplina: max(techo de disciplina, 1.1 × media de carga / larga del atleta),
    para no recortar a corredores más fuertes.
    """
    spec = DISCIPLINE_CATALOG.get(discipline, DISCIPLINE_CATALOG["mantenimiento"])
    hard_wk = float(spec["max_weekly_km"])
    soft_wk = max(hard_wk, round(float(load_avg_4w_km or 0.0) * 1.10, 1))
    hard_long = float(spec["max_long_km"]) if spec.get("max_long_km") else None
    soft_long = (
        max(hard_long, round(float(ref_long_km or 0.0) * 1.10, 1))
        if hard_long is not None
        else None
    )
    return {
        "max_weekly_km": soft_wk,
        "max_long_km": soft_long,
    }


def compute_cycle_phase_and_readiness_warnings(
    discipline: str,
    today: date,
    race_date_str: Optional[str],
    recent_weekly_km: float,
    last_load_week_km: Optional[float] = None,
    consecutive_load_weeks: Optional[int] = None,
    fatigue_level: str = "baja",
    tsb: Optional[float] = None,
    plan_start_date: Optional[str] = None,
    is_first_week: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    Determina la fase del ciclo (base, construccion, especifica, descarga, post_carrera)
    anclada a la fecha de carrera, ciclos de descarga cada 4 semanas y avisos de preparación insuficiente.
    """
    spec = DISCIPLINE_CATALOG.get(discipline, DISCIPLINE_CATALOG["mantenimiento"])
    taper_weeks = int(spec.get("taper_weeks") or 0)
    min_weeks = int(spec.get("min_weeks") or 0)
    max_weekly = float(spec["max_weekly_km"])

    warnings: List[str] = []
    phase = "base"
    phase_label = "Base Aeróbica"
    is_taper = False
    is_periodic_deload = False
    deload_reason: Optional[str] = None
    days_to_race: Optional[int] = None
    weeks_to_race: Optional[int] = None
    insufficient_prep = False

    if race_date_str:
        try:
            r_dt = datetime.strptime(str(race_date_str)[:10], "%Y-%m-%d").date()
            days_to_race = (r_dt - today).days
            if days_to_race < 0:
                weeks_to_race = 0
                if days_to_race >= -10:
                    phase = "post_carrera"
                    phase_label = "Recuperación Post-Carrera"
                else:
                    phase = "base"
                    phase_label = "Base Aeróbica"
            else:
                weeks_to_race = max(1, int(math.ceil(days_to_race / 7.0))) if days_to_race > 0 else 1
                td_mon = today - timedelta(days=today.weekday())
                td_sun = td_mon + timedelta(days=6)
                is_race_week = (td_mon <= r_dt <= td_sun)
                if is_race_week:
                    phase = "carrera"
                    phase_label = "Semana de Carrera"
                    is_taper = True
                    deload_reason = "semana_carrera"
                elif (taper_weeks > 0 and days_to_race <= taper_weeks * 7) or (taper_weeks == 0 and days_to_race <= 10):
                    phase = "descarga"
                    phase_label = "Descarga Pre-Carrera (Taper)"
                    is_taper = True
                    deload_reason = "taper_pre_carrera"
                else:
                    weeks_before_taper = max(0, weeks_to_race - taper_weeks)
                    first_wk = bool(is_first_week) if is_first_week is not None else False
                    if is_first_week is None and plan_start_date:
                        try:
                            ps_dt = datetime.strptime(str(plan_start_date)[:10], "%Y-%m-%d").date()
                            ps_mon = ps_dt - timedelta(days=ps_dt.weekday())
                            td_mon = today - timedelta(days=today.weekday())
                            first_wk = (ps_mon == td_mon)
                        except ValueError:
                            first_wk = False
                    has_enough_load_history = (consecutive_load_weeks is None or consecutive_load_weeks >= 3)
                    low_fatigue_far_race = bool(
                        fatigue_level == "baja"
                        and tsb is not None
                        and float(tsb) > 0.0
                        and weeks_to_race > max(taper_weeks + 6, 8)
                    )
                    if (
                        not first_wk
                        and weeks_before_taper >= 4
                        and (weeks_before_taper % 4 == 0)
                        and has_enough_load_history
                        and not low_fatigue_far_race
                    ):
                        phase = "descarga"
                        phase_label = "Descarga Estratégica (Ciclo 4 semanas)"
                        is_periodic_deload = True
                        deload_reason = "descarga_ciclo_4_semanas"
                    elif weeks_to_race <= max(taper_weeks + 4, 6):
                        phase = "especifica"
                        phase_label = "Específica de Carrera"
                    elif weeks_to_race <= max(taper_weeks + 10, 12):
                        phase = "construccion"
                        phase_label = "Construcción Progresiva"
                    else:
                        phase = "base"
                        phase_label = "Base Aeróbica"

                # Aviso de preparación insuficiente por tiempo mínimo o base actual con +10%/sem
                if min_weeks > 0 and weeks_to_race < min_weeks:
                    insufficient_prep = True
                    warnings.append(
                        f"Preparación insuficiente por calendario: faltan {weeks_to_race} semanas para {spec['label']} "
                        f"(mínimo recomendado: {min_weeks} semanas). No se forzará la carga."
                    )
                if spec["requires_date"] and recent_weekly_km > 0 and days_to_race > 0:
                    load_wks = max(0, weeks_to_race - taper_weeks - (weeks_to_race // 4))
                    projected_max = recent_weekly_km * (1.10 ** load_wks)
                    min_safe_target = min(max_weekly, float(spec["default_weekly_km"]) * 0.85)
                    if projected_max < min_safe_target:
                        insufficient_prep = True
                        warnings.append(
                            f"Base actual insuficiente ({recent_weekly_km:.1f} km/sem): con una progresión segura máxima del +10 %/sem "
                            f"en {weeks_to_race} semanas alcanzarías ~{min(max_weekly, projected_max):.1f} km/sem "
                            f"(referencia {min_safe_target:.0f} km/sem). Priorizamos asimilación sin forzar."
                        )
        except ValueError:
            pass

    return {
        "phase": phase,
        "phase_label": phase_label,
        "is_taper": is_taper,
        "is_periodic_deload": is_periodic_deload,
        "is_deload": is_taper or is_periodic_deload,
        "deload_reason": deload_reason,
        "days_to_race": days_to_race,
        "weeks_to_race": weeks_to_race,
        "insufficient_prep": insufficient_prep,
        "warnings": warnings,
    }


def compute_mountain_elevation_plan(
    discipline: str,
    race_elev_gain_m: Optional[int],
    recent_elev_4w_avg_m: float,
    recent_elev_8w_avg_m: float,
    phase: str,
    is_deload: bool,
    fatigue_level: str,
    has_injury: bool,
    no_running_base: bool,
    accessible_terrain: List[str],
    last_load_week_elev_m: Optional[float] = None,
    real_elev_this_week_m: float = 0.0,
    weeks_to_race: Optional[int] = None,
    taper_weeks: int = 0,
    last_load_week_elev_real: float = 0.0,
    deload_factor: float = 0.78,
) -> Dict[str, Any]:
    """
    Calcula el objetivo semanal de D+, reparto por sesión (larga vs cuestas/subidas) y
    adaptación al terreno para disciplinas de montaña (10k_mtn, 21k_mtn, 25k_mtn).
    """
    spec = DISCIPLINE_CATALOG.get(discipline, {})
    if not spec.get("is_mountain"):
        return {
            "is_mountain": False,
            "weekly_elev_target_m": None,
            "base_load_elev_m": None,
            "long_run_elev_m": 0,
            "hill_session_elev_m": 0,
            "easy_run_elev_m": 0,
            "terrain_mode": "road",
            "warnings": [],
            "reajuste_desnivel": None,
        }

    warnings: List[str] = []
    terrain_set = {str(t or "").strip().lower() for t in (accessible_terrain or [])}
    has_outdoor_hills = bool(terrain_set & {"monte", "cuestas"})
    has_indoor_alt = bool(terrain_set & {"cinta", "escaleras"})
    if has_outdoor_hills:
        terrain_mode = "monte_cuestas"
    elif "escaleras" in terrain_set and "cinta" in terrain_set:
        terrain_mode = "cinta_escaleras"
    elif "escaleras" in terrain_set:
        terrain_mode = "escaleras"
    elif "cinta" in terrain_set:
        terrain_mode = "cinta"
    else:
        terrain_mode = "cinta_escaleras" if has_indoor_alt else "monte_cuestas"

    if not has_outdoor_hills and not no_running_base and not has_injury:
        warnings.append(
            "Sin acceso a monte ni cuestas: el D+ se trabaja en cinta inclinada o escaleras. "
            "Recuerda que la cinta y las escaleras NO sustituyen el entrenamiento de bajada."
        )

    if no_running_base or has_injury or phase == "post_carrera":
        return {
            "is_mountain": True,
            "weekly_elev_target_m": 0,
            "base_load_elev_m": 0,
            "long_run_elev_m": 0,
            "hill_session_elev_m": 0,
            "easy_run_elev_m": 0,
            "terrain_mode": terrain_mode,
            "has_outdoor_hills": has_outdoor_hills,
            "warnings": warnings,
            "reajuste_desnivel": None,
        }

    race_d = max(100, int(race_elev_gain_m or 600))
    recent_d = recent_elev_4w_avg_m if recent_elev_4w_avg_m > 0 else recent_elev_8w_avg_m
    real_load_d = float(last_load_week_elev_real or 0.0)
    prev_load_d = float(last_load_week_elev_m) if last_load_week_elev_m else None
    anchor_d = max(prev_load_d or 0.0, real_load_d)

    # Progresión segura del D+: parte de la última semana de carga (real o del plan), máx +13 % semanal
    if is_deload and anchor_d > 0:
        base_load_d = anchor_d
    elif anchor_d > 0:
        base_load_d = round(anchor_d * (0.85 if fatigue_level == "alta" else 1.13))
        if fatigue_level != "alta":
            base_load_d = min(round(anchor_d * 1.13), base_load_d)
    elif recent_d > 0:
        base_load_d = round(recent_d * (0.80 if fatigue_level == "alta" else 1.13))
    else:
        # Tiene base de carrera en llano pero 0 m de D+ reciente: inicio prudente proporcional al objetivo
        base_load_d = max(120, min(280, round(race_d * 0.18)))

    # Referencia de pico: 100-150% del D+ de la carrera solo si la base progresiva ya llega cerca
    peak_ceiling = round(race_d * 1.35)
    elev_insufficient = bool(phase == "especifica" and base_load_d < race_d and recent_d < race_d * 0.45)
    base_load_d = min(peak_ceiling, max(100, int(round(base_load_d))))

    if is_deload:
        weekly_target = max(80, int(round(base_load_d * float(deload_factor or 0.78))))
    else:
        weekly_target = base_load_d

    # Comparación D+ real realizado vs planificado y reajuste suave si hay exceso acumulado
    reajuste_msg: Optional[str] = None
    if real_elev_this_week_m > weekly_target * 1.25 and weekly_target > 0:
        reajuste_msg = (
            f"D+ realizado esta semana ({round(real_elev_this_week_m)} m) supera el objetivo ({weekly_target} m): "
            "evita añadir desnivel extra en las sesiones restantes."
        )
    elif real_elev_this_week_m > 0:
        reajuste_msg = f"Progreso D+ semanal: {round(real_elev_this_week_m)} / {weekly_target} m."

    # Reparto por sesión: tirada larga ~55-65% (o 60-80% en pico si base permite), cuestas ~30%, rodaje ~10-15%
    long_share = 0.65 if (phase == "especifica" and weekly_target >= race_d) else 0.55
    long_elev = int(round(weekly_target * long_share))
    if phase == "especifica" and weekly_target >= race_d:
        long_elev = min(int(round(race_d * 0.80)), max(int(round(race_d * 0.60)), long_elev))
    rem_elev = max(0, weekly_target - long_elev)
    hill_elev = int(round(rem_elev * 0.72))
    easy_elev = max(0, rem_elev - hill_elev)

    return {
        "is_mountain": True,
        "weekly_elev_target_m": weekly_target,
        "base_load_elev_m": base_load_d,
        "peak_elev_target_m": race_d,
        "peak_elev_range_m": [race_d, peak_ceiling],
        "projected_peak_elev_m": None,
        "elev_insufficient": elev_insufficient,
        "race_elev_gain_m": race_d,
        "long_run_elev_m": long_elev,
        "hill_session_elev_m": hill_elev,
        "easy_run_elev_m": easy_elev,
        "terrain_mode": terrain_mode,
        "has_outdoor_hills": has_outdoor_hills,
        "warnings": warnings,
        "reajuste_desnivel": reajuste_msg,
    }

VALID_TERRAIN_OPTIONS = ("monte", "cuestas", "cinta", "escaleras")

_CANONICAL_WEEKLY_ID_RE = re.compile(
    r"^aaronfit:weekly:(\d{4}-\d{2}-\d{2}):(s\d+|am|pm|principal|doble)$",
    re.IGNORECASE,
)
_LEGACY_WEEKLY_ID_RE = re.compile(
    r"^(?:aaronfit:)?weekly:(\d{4}-\d{2}-\d{2}):(carrera|ciclismo|fuerza|descanso|carrera objetivo|run|ride|weighttraining)$",
    re.IGNORECASE,
)


def build_weekly_session_id(fecha: str, franja: str = "s1") -> str:
    """Devuelve el ID canónico aaronfit:weekly:{YYYY-MM-DD}:{franja}."""
    day = str(fecha or "").strip()[:10]
    clean_franja = re.sub(r"[^a-z0-9_-]", "", str(franja or "s1").strip().lower()) or "s1"
    return f"aaronfit:weekly:{day}:{clean_franja}"


def is_legacy_weekly_session_id(raw_id: Optional[str]) -> bool:
    """True si raw_id usa el formato antiguo weekly:{fecha}:{tipo} o aaronfit:weekly:{fecha}:{tipo}."""
    if not raw_id:
        return False
    return bool(_LEGACY_WEEKLY_ID_RE.match(str(raw_id).strip()))


def normalize_weekly_session_id(
    raw_id: Optional[str],
    fecha: str,
    franja: str = "s1",
) -> Tuple[str, Optional[str]]:
    """
    Normaliza cualquier identificador de sesión al formato canónico con {franja}.
    Devuelve (canonical_id, migrated_legacy_id_or_None).
    """
    raw = str(raw_id or "").strip()
    clean_franja = re.sub(r"[^a-z0-9_-]", "", str(franja or "s1").strip().lower()) or "s1"
    if not raw:
        return build_weekly_session_id(fecha, clean_franja), None
    m_canon = _CANONICAL_WEEKLY_ID_RE.match(raw)
    if m_canon:
        return f"aaronfit:weekly:{m_canon.group(1)}:{m_canon.group(2).lower()}", None
    m_leg = _LEGACY_WEEKLY_ID_RE.match(raw)
    if m_leg:
        return build_weekly_session_id(m_leg.group(1), clean_franja), raw
    if raw.startswith("aaronfit:"):
        return raw, None
    return f"aaronfit:{raw}", None


def find_legacy_intervals_events_by_date(events: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    """Detecta en Intervals.icu eventos existentes con ID antiguo weekly:{fecha}:{tipo}."""
    out: Dict[str, List[str]] = {}
    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        ext_id = str(ev.get("external_id") or "").strip()
        d_str = str(ev.get("start_date_local") or ev.get("date") or "")[:10]
        if d_str and is_legacy_weekly_session_id(ext_id):
            bucket = out.setdefault(d_str, [])
            if ext_id not in bucket:
                bucket.append(ext_id)
    return out


def check_legacy_date_sync_conflict(
    fecha: str,
    day_entry: Optional[Dict[str, Any]] = None,
    db_legacy_by_date: Optional[Dict[str, List[str]]] = None,
    remote_legacy_by_date: Optional[Dict[str, List[str]]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Devuelve metadata de bloqueo si la fecha tiene algún evento ya enviado/programado con ID antiguo,
    evitando que enviar bajo el nuevo ID aaronfit:weekly:{fecha}:{franja} duplique el evento.
    """
    f_str = str(fecha or "")[:10]
    if not f_str:
        return None
    legacy_ids: List[str] = []

    def _add(sid: Optional[str]) -> None:
        s = str(sid or "").strip()
        if s and s not in legacy_ids:
            legacy_ids.append(s)

    for sid in (remote_legacy_by_date or {}).get(f_str, []):
        _add(sid)
    for sid in (db_legacy_by_date or {}).get(f_str, []):
        _add(sid)
    if isinstance(day_entry, dict):
        was_synced = bool(
            day_entry.get("garmin_scheduled")
            or day_entry.get("garmin_schedule_id")
            or day_entry.get("garmin_workout_id")
        )
        if was_synced:
            for sid in (day_entry.get("migrated_legacy_ids") or []):
                _add(sid)
            if is_legacy_weekly_session_id(day_entry.get("local_session_id")):
                _add(day_entry.get("local_session_id"))

    if not legacy_ids:
        return None
    return {
        "blocked": True,
        "fecha": f_str,
        "legacy_ids": legacy_ids,
        "message": (
            f"Envío bloqueado para {f_str}: ya existe un evento programado con ID antiguo "
            f"({', '.join(legacy_ids)}). Bloqueado para evitar duplicados hasta ejecutar la migración (Fase 5)."
        ),
    }


def is_app_managed_weekly_id(raw_id: Optional[str]) -> bool:
    """True únicamente para IDs creados por AaronFit (canónicos o legacy weekly)."""
    raw = str(raw_id or "").strip()
    if not raw:
        return False
    return bool(_CANONICAL_WEEKLY_ID_RE.match(raw) or is_legacy_weekly_session_id(raw))


def classify_remote_intervals_cleanup(
    remote_events: List[Dict[str, Any]],
    plan_dias: List[Dict[str, Any]],
    today_str: str,
) -> List[Dict[str, Any]]:
    """
    Identifica eventos futuros en Intervals.icu creados por AaronFit que deben eliminarse
    (IDs legacy weekly:{fecha}:{tipo} o sesiones futuras obsoletas tras cambiar el plan).
    Nunca toca días pasados (< today_str), días completados ni eventos externos sin ID AaronFit.
    """
    completed_dates = {
        str(d.get("fecha") or "")[:10]
        for d in (plan_dias or [])
        if isinstance(d, dict) and d.get("completado")
    }
    active_ids = set()
    for d in (plan_dias or []):
        if not isinstance(d, dict):
            continue
        f_str = str(d.get("fecha") or "")[:10]
        if not f_str or f_str < today_str:
            continue
        if d.get("tipo") == "Descanso" or d.get("cancelado") or d.get("completado"):
            continue
        franja = str(d.get("franja") or "s1")
        canon_id, _ = normalize_weekly_session_id(d.get("local_session_id"), f_str, franja)
        active_ids.add(canon_id)

    candidates: List[Dict[str, Any]] = []
    for ev in (remote_events or []):
        if not isinstance(ev, dict):
            continue
        ext_id = str(ev.get("external_id") or "").strip()
        if not is_app_managed_weekly_id(ext_id):
            continue
        d_str = str(ev.get("start_date_local") or ev.get("date") or "")[:10]
        if not d_str or d_str < today_str or d_str in completed_dates:
            continue

        if is_legacy_weekly_session_id(ext_id):
            reason = "legacy_id_migration"
        elif ext_id not in active_ids:
            reason = "obsolete_plan_session"
        else:
            continue

        candidates.append({
            "provider": "intervals_icu",
            "event_id": ev.get("id"),
            "external_id": ext_id,
            "fecha": d_str,
            "name": str(ev.get("name") or ""),
            "reason": reason,
        })
    return candidates


def default_goal_config(discipline: str = "mantenimiento") -> Dict[str, Any]:
    disc = str(discipline or "mantenimiento").strip().lower()
    if disc not in DISCIPLINE_CATALOG:
        disc = "mantenimiento"
    spec = DISCIPLINE_CATALOG[disc]
    return {
        "discipline": disc,
        "race_name": spec["label"] if spec["requires_date"] else "",
        "race_date": "",
        "distance_km": spec["km"],
        "elevation_gain_m": None,
        "elevation_loss_m": None,
        "available_days": [0, 1, 2, 3, 4, 5],
        "max_minutes_per_day": 60,
        "long_run_day": 5,
        "injury_status": "",
        "has_injury": False,
        "accessible_terrain": ["monte", "cuestas"] if spec["is_mountain"] else ["cuestas"],
        "goal_bike_km": float(spec["default_bike_km"]),
        "goal_strength_sessions": 2,
        "manual_run_km": None,
        "last_load_week_km": None,
    }


def _parse_int_days(raw_days: Any, fallback: List[int]) -> List[int]:
    if not isinstance(raw_days, (list, tuple)):
        return list(fallback)
    clean: List[int] = []
    seen = set()
    for val in raw_days:
        try:
            d = int(val)
        except Exception:
            continue
        if 0 <= d <= 6 and d not in seen:
            seen.add(d)
            clean.append(d)
    if len(clean) < 2:
        raise ValueError("Selecciona al menos 2 días disponibles a la semana.")
    return sorted(clean)


def validate_and_normalize_goal_config(
    payload: Dict[str, Any],
    prev_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Valida y normaliza un objetivo único evitando arrastre de km entre disciplinas."""
    prev = prev_config if isinstance(prev_config, dict) else default_goal_config("mantenimiento")
    disc_raw = payload.get("discipline", payload.get("plan_type", prev.get("discipline", "mantenimiento")))
    disc = str(disc_raw or "mantenimiento").strip().lower()
    if disc not in DISCIPLINE_CATALOG:
        raise ValueError(f"Disciplina no soportada: {disc}")

    spec = DISCIPLINE_CATALOG[disc]
    prev_disc = str(prev.get("discipline") or "mantenimiento").strip().lower()
    discipline_changed = disc != prev_disc

    race_date_raw = str(payload.get("race_date") if "race_date" in payload else ("" if discipline_changed else prev.get("race_date", "")) or "").strip()
    if race_date_raw:
        try:
            datetime.strptime(race_date_raw[:10], "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError("La fecha de la carrera debe tener formato YYYY-MM-DD.") from exc
        race_date = race_date_raw[:10]
    else:
        race_date = ""

    if spec["requires_date"] and not race_date:
        raise ValueError(f"La fecha de la prueba es obligatoria para {spec['label']}.")

    race_name_raw = payload.get("race_name") if "race_name" in payload else ("" if discipline_changed else prev.get("race_name", ""))
    race_name = str(race_name_raw or "").strip()[:100]
    if not race_name and (spec["requires_date"] or race_date):
        race_name = spec["label"]

    if spec["km"] is not None:
        distance_km = float(spec["km"])
    elif "distance_km" in payload and payload.get("distance_km") is not None:
        distance_km = max(1.0, float(payload["distance_km"]))
    elif not discipline_changed and prev.get("distance_km") is not None:
        distance_km = float(prev["distance_km"])
    else:
        distance_km = None

    elev_gain: Optional[int] = None
    raw_eg = payload.get("elevation_gain_m") if "elevation_gain_m" in payload else (None if discipline_changed else prev.get("elevation_gain_m"))
    if raw_eg not in (None, ""):
        try:
            elev_gain = int(float(raw_eg))
        except Exception as exc:
            raise ValueError("El desnivel positivo (D+) debe ser un número entero en metros.") from exc
        if elev_gain <= 0:
            if spec["is_mountain"]:
                raise ValueError(f"El desnivel positivo (D+) debe ser mayor que 0 m en {spec['label']}.")
            elev_gain = None
    elif spec["is_mountain"]:
        raise ValueError(f"El desnivel positivo (D+) en metros es obligatorio para {spec['label']}.")

    elev_loss: Optional[int] = None
    raw_el = payload.get("elevation_loss_m") if "elevation_loss_m" in payload else (None if discipline_changed else prev.get("elevation_loss_m"))
    if raw_el not in (None, ""):
        try:
            el_val = int(float(raw_el))
        except Exception as exc:
            raise ValueError("El desnivel negativo (D-) debe ser un número entero en metros.") from exc
        if el_val > 0:
            elev_loss = el_val

    available_days = _parse_int_days(
        payload.get("available_days", prev.get("available_days", [0, 1, 2, 3, 4, 5])),
        [0, 1, 2, 3, 4, 5],
    )

    try:
        max_min = int(float(payload.get("max_minutes_per_day", prev.get("max_minutes_per_day", 60)) or 60))
    except Exception:
        max_min = 60
    max_minutes_per_day = max(20, min(240, max_min))

    try:
        long_day = int(payload.get("long_run_day", prev.get("long_run_day", 5)))
    except Exception:
        long_day = 5
    if not (0 <= long_day <= 6):
        long_day = 5
    if long_day not in available_days:
        available_days = sorted(set(available_days + [long_day]))

    injury_raw = payload.get("injury_status", prev.get("injury_status", ""))
    injury_status = str(injury_raw or "").strip()[:160]
    has_injury = bool(injury_status)

    raw_terrain = payload.get(
        "accessible_terrain",
        ["monte", "cuestas"] if (discipline_changed and spec["is_mountain"]) else (["cuestas"] if discipline_changed else prev.get("accessible_terrain", ["cuestas"])),
    )
    terrain_list: List[str] = []
    if isinstance(raw_terrain, (list, tuple)):
        for t in raw_terrain:
            t_low = str(t or "").strip().lower()
            if t_low in VALID_TERRAIN_OPTIONS and t_low not in terrain_list:
                terrain_list.append(t_low)
    if not terrain_list:
        terrain_list = ["monte", "cuestas"] if spec["is_mountain"] else ["cuestas"]

    raw_bike = payload.get("goal_bike_km")
    if raw_bike is not None and raw_bike != "":
        goal_bike_km = max(0.0, float(raw_bike))
    elif not discipline_changed and prev.get("goal_bike_km") is not None:
        goal_bike_km = max(0.0, float(prev["goal_bike_km"]))
    else:
        goal_bike_km = float(spec["default_bike_km"])

    raw_str = payload.get("goal_strength_sessions")
    if raw_str is not None and raw_str != "":
        goal_strength_sessions = max(0, min(5, int(float(raw_str))))
    elif not discipline_changed and prev.get("goal_strength_sessions") is not None:
        goal_strength_sessions = max(0, min(5, int(prev["goal_strength_sessions"])))
    else:
        goal_strength_sessions = 2

    # Fallo 1 fix: never carry over manual_run_km across discipline changes; allow explicit override per discipline
    manual_run_km: Optional[float] = None
    if "manual_run_km" in payload:
        raw_manual = payload.get("manual_run_km")
        if raw_manual is not None and raw_manual != "":
            val = float(raw_manual)
            if val > 0:
                manual_run_km = round(min(float(spec["max_weekly_km"]), val), 1)
    elif not discipline_changed and prev.get("manual_run_km") is not None:
        manual_run_km = round(min(float(spec["max_weekly_km"]), float(prev["manual_run_km"])), 1)

    prev_race_date = prev.get("race_date")
    start_date_keep = prev.get("plan_start_date")
    if discipline_changed or (race_date != prev_race_date) or not start_date_keep:
        start_date_keep = date.today().isoformat()

    try:
        week_start_day = int(payload.get("week_start_day", prev.get("week_start_day", 0)) or 0) % 7
    except Exception:
        week_start_day = 0
    unit_pref = str(payload.get("unit_preference", prev.get("unit_preference", "km")) or "km").strip().lower()
    if unit_pref not in ("km", "mi"):
        unit_pref = "km"
    med_raw = payload.get("medical_condition", prev.get("medical_condition", ""))
    medical_condition = str(med_raw or "").strip()[:120]
    age_val: Optional[int] = None
    raw_age = payload.get("age", prev.get("age"))
    if raw_age not in (None, ""):
        try:
            a_int = int(float(raw_age))
            if 5 <= a_int <= 110:
                age_val = a_int
        except Exception:
            age_val = None
    sex_raw = str(payload.get("sex", prev.get("sex", "")) or "").strip().upper()[:1]
    sex_val = sex_raw if sex_raw in ("M", "F", "X") else None

    def _opt_pos_float(key: str, max_v: float) -> Optional[float]:
        if key in payload:
            raw_v = payload.get(key)
            if raw_v in (None, ""):
                return None
            val_f = float(raw_v)
            return round(min(max_v, val_f), 1) if val_f > 0 else None
        if not discipline_changed and prev.get(key) is not None:
            return round(min(max_v, float(prev[key])), 1)
        return None

    manual_current_weekly_km = _opt_pos_float("manual_current_weekly_km", 200.0)
    manual_current_long_km = _opt_pos_float("manual_current_long_km", 60.0)
    gap_conf_raw = payload.get("gap_confirmation", prev.get("gap_confirmation"))
    gap_confirmation = str(gap_conf_raw).strip().lower() if gap_conf_raw in ("stopped", "unsynced") else None

    return {
        "discipline": disc,
        "race_name": race_name,
        "race_date": race_date,
        "distance_km": distance_km,
        "elevation_gain_m": elev_gain,
        "elevation_loss_m": elev_loss,
        "available_days": available_days,
        "max_minutes_per_day": max_minutes_per_day,
        "long_run_day": long_day,
        "injury_status": injury_status,
        "has_injury": has_injury,
        "medical_condition": medical_condition,
        "week_start_day": week_start_day,
        "unit_preference": unit_pref,
        "age": age_val,
        "sex": sex_val,
        "accessible_terrain": terrain_list,
        "goal_bike_km": goal_bike_km,
        "goal_strength_sessions": goal_strength_sessions,
        "manual_run_km": manual_run_km,
        "manual_current_weekly_km": manual_current_weekly_km,
        "manual_current_long_km": manual_current_long_km,
        "gap_confirmation": gap_confirmation,
        "plan_start_date": start_date_keep,
        "last_load_week_km": prev.get("last_load_week_km") if not discipline_changed else None,
        "last_load_week_elev_m": prev.get("last_load_week_elev_m") if not discipline_changed else None,
        "last_load_long_km": prev.get("last_load_long_km") if not discipline_changed else None,
        "last_load_long_min": prev.get("last_load_long_min") if not discipline_changed else None,
    }


AGE_POLICY_RULES: Dict[str, str] = {
    "sex_invariant": "El sexo del atleta nunca modifica km, tirada larga ni tasa de progresión.",
    "under_18": "Atleta menor de 18 años: planificación supervisada por adulto o entrenador, priorizando técnica y progresión gradual sin especialización prematura.",
    "veteran_55_plus": "Atleta máster (≥55 años): priorizar calentamiento progresivo, fuerza preventiva y asimilación entre sesiones exigentes; sin recortar volumen que su historial soporte.",
}

_MEDICAL_KEYWORDS = (
    "embaraz", "posparto", "postparto", "patolog", "cardiopat", "cardiac",
    "arritmia", "hernia", "fractura", "postoperator", "cirug", "trombo",
)


def normalize_distance_to_km(value: float, unit: str = "km") -> float:
    """Convierte millas a km si unit es 'mi'/'miles'; en caso contrario devuelve km."""
    val = float(value or 0.0)
    if str(unit or "km").strip().lower() in ("mi", "mile", "miles"):
        return round(val * 1.60934, 2)
    return round(val, 2)


def evaluate_age_and_sex_advisories(age: Optional[int], sex: Optional[str] = None) -> List[str]:
    """
    Invariante: sexo y edad NO alteran km, tirada larga ni progresión.
    Solo devuelven avisos explícitos y documentados según las reglas de edad.
    """
    _ = sex  # Invariante explícito: el sexo nunca altera la prescripción de volumen
    advisories: List[str] = []
    if age is not None:
        if age < 18:
            advisories.append(AGE_POLICY_RULES["under_18"])
        elif age >= 55:
            advisories.append(AGE_POLICY_RULES["veteran_55_plus"])
    return advisories


def detect_medical_case(medical_condition: Optional[str], injury_status: Optional[str] = None) -> Optional[str]:
    """Detecta casos médicos (embarazo, posparto, patología) que no debe resolver el algoritmo."""
    med = str(medical_condition or "").strip()
    if med:
        return med
    inj = str(injury_status or "").strip().lower()
    for kw in _MEDICAL_KEYWORDS:
        if kw in inj:
            return str(injury_status).strip()
    return None


DISCIPLINE_PEAK_BENCHMARKS: Dict[str, Dict[str, float]] = {
    "10k": {"peak_km": 32.5, "peak_long_km": 13.0},
    "21k": {"peak_km": 40.0, "peak_long_km": 18.0},
    "42k": {"peak_km": 60.0, "peak_long_km": 30.0},
    "10k_mtn": {"peak_km": 30.0, "peak_long_km": 12.0},
    "21k_mtn": {"peak_km": 42.0, "peak_long_km": 18.0},
    "25k_mtn": {"peak_km": 48.0, "peak_long_km": 20.0},
}


def layoff_factor_for_weeks(weeks_stopped: int) -> float:
    """Porcentaje inicial sobre el pico sostenido tras parón confirmado."""
    w = max(1, int(weeks_stopped or 1))
    if w <= 2:
        return 0.90
    if w <= 4:
        return 0.75
    if w <= 8:
        return 0.55
    return 0.40


def compute_run_session_distribution(
    effective_weekly_km: float,
    larga_km: float,
    avail_cnt: int,
    easy_pace_sec: float = 360.0,
    has_injury: bool = False,
    phase: str = "base",
    is_taper: bool = False,
    days_to_race: Optional[int] = None,
    plan_type: str = "10k",
    allow_five_runs: bool = True,
    typical_non_long_km: float = 0.0,
) -> Dict[str, Any]:
    """
    Fuente única de verdad para el número de salidas (2, 3, 4 o 5) y reparto de km no-larga.
    Ninguna sesión < max(3.0 km, 20 min, 0.6 * typical_non_long_km); si no cabe, reduce salidas.
    """
    pace_s = max(240.0, min(540.0, float(easy_pace_sec or 360.0)))
    min_non_long_km = max(
        3.0,
        round((20.0 * 60.0) / pace_s, 1),
        round(0.6 * float(typical_non_long_km or 0.0), 1),
    )
    rem_km = max(0.0, round(float(effective_weekly_km) - float(larga_km), 1))
    blocked = (
        plan_type == "ciclismo"
        or has_injury
        or phase in ("post_carrera", "carrera")
        or (is_taper and days_to_race is not None and days_to_race <= 7)
    )
    use_five = bool(allow_five_runs and not blocked and avail_cnt >= 5 and (rem_km / 4.0) >= min_non_long_km and rem_km >= 4.0 * min_non_long_km)
    use_four = bool(not use_five and not blocked and avail_cnt >= 4 and (rem_km / 3.0) >= min_non_long_km and rem_km >= 3.0 * min_non_long_km)

    if use_five:
        calidad_km = max(min_non_long_km, round(rem_km * 0.28, 1))
        rodaje_km = max(min_non_long_km, round(rem_km * 0.24, 1))
        rodaje2_km = max(min_non_long_km, round(rem_km * 0.24, 1))
        rodaje3_km = round(rem_km - calidad_km - rodaje_km - rodaje2_km, 1)
        if rodaje3_km < min_non_long_km:
            base_each = round(rem_km / 4.0, 1)
            calidad_km = base_each
            rodaje_km = base_each
            rodaje2_km = base_each
            rodaje3_km = round(rem_km - 3.0 * base_each, 1)
        runs_count = 5
    elif use_four:
        calidad_km = max(min_non_long_km, round(rem_km * 0.34, 1))
        rodaje_km = max(min_non_long_km, round(rem_km * 0.33, 1))
        rodaje2_km = round(rem_km - calidad_km - rodaje_km, 1)
        if rodaje2_km < min_non_long_km:
            base_each = round(rem_km / 3.0, 1)
            calidad_km = base_each
            rodaje_km = base_each
            rodaje2_km = round(rem_km - 2.0 * base_each, 1)
        rodaje3_km = 0.0
        runs_count = 4
    elif rem_km >= 2.0 * min_non_long_km and avail_cnt >= 3:
        rodaje_km = max(min_non_long_km, round(rem_km * 0.55, 1))
        calidad_km = round(max(min_non_long_km, rem_km - rodaje_km), 1)
        if calidad_km < min_non_long_km:
            calidad_km = min_non_long_km
            rodaje_km = round(rem_km - calidad_km, 1)
        rodaje2_km = 0.0
        rodaje3_km = 0.0
        runs_count = 3
    elif rem_km >= min_non_long_km and avail_cnt >= 2:
        # No cabe una 3.ª sesión >= mínimo: reducir a 2 salidas sin crear sesiones de 1.5 km
        rodaje_km = round(rem_km, 1)
        calidad_km = 0.0
        rodaje2_km = 0.0
        rodaje3_km = 0.0
        runs_count = 2
    else:
        rodaje_km = round(rem_km * 0.55, 1) if rem_km >= 3.0 else 0.0
        calidad_km = round(max(0.0, rem_km - rodaje_km), 1) if rem_km >= 3.0 else 0.0
        rodaje2_km = 0.0
        rodaje3_km = 0.0
        runs_count = 1 if rem_km < 3.0 else min(3, max(1, avail_cnt))

    return {
        "min_non_long_km": min_non_long_km,
        "use_five_runs": use_five,
        "use_four_runs": use_four,
        "runs_count": runs_count,
        "calidad_km": round(calidad_km, 1),
        "rodaje_km": round(rodaje_km, 1),
        "rodaje2_km": round(rodaje2_km, 1),
        "rodaje3_km": round(rodaje3_km, 1),
    }


def build_training_roadmap(
    discipline: str,
    today: date,
    race_date_str: Optional[str],
    start_load_km: float,
    start_long_km: float,
    load_avg_4w_km: float = 0.0,
    start_elev_m: float = 0.0,
    race_elev_m: Optional[int] = None,
    available_days: Optional[List[int]] = None,
    consecutive_load_weeks: int = 0,
    fatigue_level: str = "baja",
    tsb: Optional[float] = None,
    no_running_base: bool = False,
    has_injury: bool = False,
    easy_pace_sec: float = 360.0,
    data_confidence: str = "media",
    medical_case: Optional[str] = None,
    sustained_peak_km: float = 0.0,
    acwr: Optional[float] = None,
    typical_non_long_km: float = 0.0,
    unconfirmed_gap: bool = False,
) -> Dict[str, Any]:
    """
    Genera la hoja de ruta determinista de las N semanas hasta la carrera y evalúa viabilidad.
    """
    spec = DISCIPLINE_CATALOG.get(discipline, DISCIPLINE_CATALOG["mantenimiento"])
    is_mtn = bool(spec.get("is_mountain"))
    taper_weeks = int(spec.get("taper_weeks") or 0)
    ceilings = get_soft_discipline_ceilings(discipline, load_avg_4w_km=load_avg_4w_km, ref_long_km=start_long_km)
    soft_wk_cap = float(ceilings["max_weekly_km"] or spec["max_weekly_km"])
    soft_long_cap = float(ceilings["max_long_km"] or (soft_wk_cap * 0.45))

    avail_cnt = len(set(available_days or [0, 1, 2, 3, 4, 5]))
    monday_0 = today - timedelta(days=today.weekday())
    total_weeks = 8
    if race_date_str:
        try:
            r_dt = datetime.strptime(str(race_date_str)[:10], "%Y-%m-%d").date()
            r_mon = r_dt - timedelta(days=r_dt.weekday())
            diff_wks = int((r_mon - monday_0).days // 7) + 1
            total_weeks = max(1, min(32, diff_wks))
        except ValueError:
            total_weeks = 8

    curr_load_km = float(start_load_km or 9.0)
    if no_running_base:
        curr_load_km = 9.0
    curr_long_km = float(start_long_km or round(curr_load_km * 0.38, 1))
    race_d = max(100, int(race_elev_m or 600)) if is_mtn else 0
    curr_elev_m = float(start_elev_m or (max(120, min(280, round(race_d * 0.18))) if is_mtn else 0.0))
    peak_elev_ceil = round(race_d * 1.35) if is_mtn else 0

    low_10k_base = (discipline == "10k" and float(start_load_km or 0.0) > 0 and float(start_load_km or 0.0) < 20.0)
    if data_confidence == "baja":
        growth_rate = 1.05
    elif low_10k_base:
        growth_rate = 1.07
    else:
        growth_rate = 1.09
    cycle_peak_cap = round(float(start_load_km) * 1.8, 1) if low_10k_base else soft_wk_cap
    effective_wk_cap = min(soft_wk_cap, cycle_peak_cap)

    reload_eligible = bool(
        not medical_case
        and not has_injury
        and fatigue_level != "alta"
        and (acwr is None or float(acwr) < 1.35)
        and float(sustained_peak_km or 0.0) >= 15.0
        and curr_load_km > 0
        and curr_load_km < (0.60 * float(sustained_peak_km))
    )
    reload_target_km = round(0.70 * float(sustained_peak_km or 0.0), 1) if reload_eligible else 0.0

    cons_load = int(consecutive_load_weeks or 0)
    init_dist = compute_run_session_distribution(
        curr_load_km,
        curr_long_km,
        avail_cnt,
        easy_pace_sec=easy_pace_sec,
        plan_type=discipline,
        typical_non_long_km=typical_non_long_km,
    )
    prev_sess_cnt = init_dist["runs_count"]
    min_nl_km = init_dist["min_non_long_km"]
    weeks_out: List[Dict[str, Any]] = []
    peak_km = 0.0
    peak_long_km = 0.0
    peak_elev_m = 0

    for w_idx in range(total_weeks):
        w_today = monday_0 + timedelta(days=7 * w_idx)
        w_sun = w_today + timedelta(days=6)
        c_info = compute_cycle_phase_and_readiness_warnings(
            discipline=discipline,
            today=w_today,
            race_date_str=race_date_str,
            recent_weekly_km=curr_load_km,
            last_load_week_km=curr_load_km,
            consecutive_load_weeks=cons_load,
            fatigue_level=fatigue_level if w_idx == 0 else "baja",
            tsb=tsb if w_idx == 0 else None,
            is_first_week=(w_idx == 0),
        )
        ph = c_info["phase"]
        is_tap = bool(c_info["is_taper"])
        is_per_del = bool(c_info["is_periodic_deload"])
        is_del = bool(c_info["is_deload"])
        d_to_r = c_info.get("days_to_race")
        race_km_wk = round(float(spec.get("km") or 0.0), 1) if ph == "carrera" else 0.0
        race_elev_wk = race_d if (ph == "carrera" and is_mtn) else 0

        if medical_case:
            wk_km = min(9.0, round(curr_load_km, 1)) if curr_load_km > 0 else 6.0
            wk_long = round(wk_km * 0.35, 1)
            wk_elev = 0
            sess_cnt = min(3, avail_cnt)
        elif no_running_base and w_idx == 0:
            wk_km = 9.0
            wk_long = 3.0
            wk_elev = 0
            sess_cnt = min(3, avail_cnt)
        elif has_injury and w_idx == 0:
            wk_km = round(curr_load_km * 0.80, 1)
            wk_long = round(wk_km * 0.38, 1)
            wk_elev = 0
            sess_cnt = min(3, avail_cnt)
        elif ph == "carrera":
            wk_target = round(curr_load_km * 0.65, 1)
            avail_pre = max(0.0, round(wk_target - race_km_wk, 1))
            pre_runs = min(3, int(avail_pre // 3.0)) if avail_pre >= 3.0 else (1 if avail_cnt >= 2 else 0)
            pre_km = avail_pre if avail_pre >= 3.0 else (3.2 if pre_runs == 1 else 0.0)
            wk_km = round(race_km_wk + pre_km, 1)
            wk_long = 0.0
            wk_elev = race_elev_wk
            cons_load = 0
            sess_cnt = 1 + pre_runs
        elif is_del or ph == "post_carrera":
            factor = 0.55 if ph == "post_carrera" else (0.80 if is_tap else 0.78)
            wk_km = round(curr_load_km * factor, 1)
            wk_long = min(soft_long_cap, round(curr_long_km * 0.75, 1)) if (is_per_del or is_tap) else min(soft_long_cap, round(wk_km * 0.38, 1))
            wk_elev = max(80, round(curr_elev_m * factor)) if is_mtn else 0
            cons_load = 0
            sess_cnt = compute_run_session_distribution(
                wk_km,
                wk_long,
                avail_cnt,
                easy_pace_sec=easy_pace_sec,
                has_injury=has_injury,
                phase=ph,
                is_taper=is_tap,
                days_to_race=d_to_r,
                plan_type=discipline,
                allow_five_runs=(prev_sess_cnt >= 5),
                typical_non_long_km=typical_non_long_km,
            )["runs_count"]
        else:
            step_up_five = (avail_cnt >= 5 and prev_sess_cnt == 4 and (curr_load_km - curr_long_km) / 4.0 >= min_nl_km)
            if w_idx == 0 and fatigue_level == "alta":
                wk_km = min(effective_wk_cap, round(curr_load_km * 0.85, 1))
            elif w_idx == 0 and unconfirmed_gap:
                wk_km = min(effective_wk_cap, round(curr_load_km, 1))
            elif step_up_five:
                # No subir frecuencia y volumen a la vez: mantener km al pasar de 4 a 5 salidas
                wk_km = min(effective_wk_cap, curr_load_km)
            else:
                wk_rate = (
                    1.13
                    if (reload_eligible and curr_load_km < reload_target_km)
                    else growth_rate
                )
                wk_km = min(effective_wk_cap, round(curr_load_km * wk_rate, 1))
            # Larga progresa hasta 45% (o relajado hasta 60% si ya era >45%), nunca > +10%
            max_share = min(0.60, max(0.45, curr_long_km / wk_km if wk_km > 0 else 0.45))
            wk_long = min(soft_long_cap, round(wk_km * max_share, 1), round(max(curr_long_km * 1.08, wk_km * 0.38), 1))
            sess_cnt = compute_run_session_distribution(
                wk_km,
                wk_long,
                avail_cnt,
                easy_pace_sec=easy_pace_sec,
                has_injury=has_injury,
                phase=ph,
                is_taper=is_tap,
                days_to_race=d_to_r,
                plan_type=discipline,
                allow_five_runs=(prev_sess_cnt >= 5 or step_up_five),
                typical_non_long_km=typical_non_long_km,
            )["runs_count"]
            prev_sess_cnt = sess_cnt
            curr_load_km = wk_km
            curr_long_km = wk_long
            if is_mtn:
                wk_elev = min(peak_elev_ceil, max(100, round(curr_elev_m * 1.13)))
                curr_elev_m = wk_elev
            else:
                wk_elev = 0
            cons_load += 1
            peak_km = max(peak_km, wk_km)
            peak_long_km = max(peak_long_km, wk_long)
            peak_elev_m = max(peak_elev_m, wk_elev)

        weeks_out.append({
            "week_num": w_idx + 1,
            "semana_inicio": w_today.isoformat(),
            "semana_fin": w_sun.isoformat(),
            "phase": ph,
            "phase_label": c_info["phase_label"],
            "is_deload": is_del,
            "is_taper": is_tap,
            "target_km": wk_km,
            "target_long_km": wk_long,
            "race_km": race_km_wk if ph == "carrera" else None,
            "race_elev_m": race_elev_wk if (ph == "carrera" and is_mtn) else None,
            "target_elev_m": wk_elev if is_mtn else None,
            "sessions_count": sess_cnt,
            "note": (
                f"Carrera {spec['label']} ({race_km_wk} km" + (f" · +{race_elev_wk} m D+" if race_elev_wk else "") + ")"
                if ph == "carrera"
                else ("Fatiga alta: mantenimiento" if (w_idx == 0 and fatigue_level == "alta") else ("Taper" if is_tap else ("Descarga" if is_per_del else "Carga")))
            ),
        })

    bench = DISCIPLINE_PEAK_BENCHMARKS.get(discipline)
    viable = True
    viability_msgs: List[str] = []
    disc_peak_km = bench["peak_km"] if bench else None
    disc_peak_long = bench["peak_long_km"] if bench else None
    if medical_case:
        viable = False
        viability_msgs.append(
            f"Caso médico detectado ({medical_case}): consulta con un médico especialista. El algoritmo no prescribe progresión."
        )
    elif bench and spec.get("requires_date") and (no_running_base or peak_km < bench["peak_km"] * 0.70):
        viable = False
        viability_msgs.append(
            f"Preparación insuficiente para esta fecha: el pico proyectado ({peak_km:.1f} km/sem) "
            f"queda por debajo del 70 % de la referencia de {spec['label']} ({bench['peak_km']:.0f} km/sem). "
            "Alternativa recomendada: considera un objetivo de 10K o retrasar la fecha de carrera para construir base suficiente."
        )
    if is_mtn and spec.get("requires_date") and peak_elev_m < race_d:
        viable = False
        viability_msgs.append(
            f"Base de desnivel insuficiente para esta fecha: con progresión máxima de +13 %/sem proyectas "
            f"{peak_elev_m} m/sem frente a {race_d} m D+ de la prueba. No aceleramos el desnivel."
        )
    viability_warning: Optional[str] = " ".join(viability_msgs) if viability_msgs else None

    return {
        "discipline": discipline,
        "total_weeks": len(weeks_out),
        "projected_peak_km": round(peak_km, 1),
        "projected_peak_long_km": round(peak_long_km, 1),
        "projected_peak_elev_m": peak_elev_m if is_mtn else None,
        "discipline_peak_km": disc_peak_km,
        "discipline_peak_long_km": disc_peak_long,
        "viable": viable,
        "viability_warning": viability_warning,
        "weeks": weeks_out,
    }
