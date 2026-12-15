"""
plan_config.py — Catálogo único de disciplinas, validación de objetivo unificado
y normalización/migración de IDs de sesión semanal para AaronFit.
"""
import math
from datetime import date, datetime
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


def compute_cycle_phase_and_readiness_warnings(
    discipline: str,
    today: date,
    race_date_str: Optional[str],
    recent_weekly_km: float,
    last_load_week_km: Optional[float] = None,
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
                if (taper_weeks > 0 and days_to_race <= taper_weeks * 7) or (taper_weeks == 0 and days_to_race <= 10):
                    phase = "descarga"
                    phase_label = "Descarga Pre-Carrera (Taper)"
                    is_taper = True
                    deload_reason = "taper_pre_carrera"
                else:
                    weeks_before_taper = max(0, weeks_to_race - taper_weeks)
                    if weeks_before_taper >= 4 and (weeks_before_taper % 4 == 0):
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
        "accessible_terrain": terrain_list,
        "goal_bike_km": goal_bike_km,
        "goal_strength_sessions": goal_strength_sessions,
        "manual_run_km": manual_run_km,
        "last_load_week_km": prev.get("last_load_week_km") if not discipline_changed else None,
    }
