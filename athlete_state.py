"""
athlete_state.py — Cálculo determinista del estado de forma actual del atleta (Fase 2).

Reutiliza:
- database.get_activities_in_date_window() (consulta por fechas 4-8-12 semanas, nunca LIMIT 30)
- analytics_engine.compute_training_load_ewma() (CTL, ATL, TSB)
- analytics_engine.compute_aerobic_efficiency() (EF 6w vs 6w)
- wellness_engine.compute_wellness_baselines_and_trends() + evaluate_daily_readiness()
- database.get_daily_checkins_range() + database.get_personal_records()
"""
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

import analytics_engine
import database
import plan_config
import wellness_engine


def _fmt_pace_mmss(sec_per_km: Optional[float]) -> Optional[str]:
    if sec_per_km is None or sec_per_km <= 0:
        return None
    s_int = int(round(float(sec_per_km)))
    return f"{s_int // 60}:{s_int % 60:02d} /km"


def _has_excessive_grade(dist_km: float, elev_gain: float, elev_loss: float) -> bool:
    """Descarta esfuerzos en ventanas con D+ alto (>25 m/km) o desnivel negativo neto (>15 m/km)."""
    if dist_km <= 0:
        return False
    if (elev_gain / dist_km) > 25.0:
        return True
    if elev_loss > 0 and ((elev_loss - elev_gain) / dist_km > 15.0 or (elev_loss / dist_km) > 25.0):
        return True
    return False


def _estimate_threshold_from_prs_and_runs(
    personal_records: List[Dict[str, Any]],
    recent_runs: List[Dict[str, Any]],
    ref_date: date,
    acts_by_id: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Estima el ritmo umbral (s/km) a partir de marcas recientes (<= 12 meses)
    SIN sobrescribir el umbral confirmado del usuario.
    """
    candidates: List[Dict[str, Any]] = []
    pr_specs = {
        "10K": (10.0, 1.00),
        "OFFICIAL_10K": (10.0, 1.00),
        "5K": (5.0, 1.06),
        "OFFICIAL_5K": (5.0, 1.06),
        "21K": (21.097, 0.95),
        "OFFICIAL_21K": (21.097, 0.95),
        "HALF": (21.097, 0.95),
    }

    for pr in personal_records or []:
        if not isinstance(pr, dict):
            continue
        cat = str(pr.get("category") or "").strip().upper()
        if cat not in pr_specs:
            continue
        dist_km, mult = pr_specs[cat]

        ach_str = str(pr.get("achieved_date") or "").strip()[:10]
        if not ach_str:
            continue
        try:
            ach_dt = date.fromisoformat(ach_str)
        except ValueError:
            continue
        age_days = (ref_date - ach_dt).days
        if age_days > 365 or age_days < -1:
            continue

        # Descartar marcas cuya actividad asociada tenga D+ alto o desnivel negativo acusado
        act_id = str(pr.get("activity_id") or "").strip()
        if act_id and acts_by_id and act_id in acts_by_id:
            act_ref = acts_by_id[act_id]
            if _has_excessive_grade(
                float(act_ref.get("distance_km") or dist_km),
                float(act_ref.get("elevation_gain") or 0.0),
                float(act_ref.get("elevation_loss") or 0.0),
            ):
                continue

        best_sec = pr.get("best_seconds")
        if best_sec is None and pr.get("best_value"):
            parts = str(pr.get("best_value")).strip().split(":")
            try:
                if len(parts) == 2:
                    best_sec = int(parts[0]) * 60 + int(parts[1])
                elif len(parts) == 3:
                    best_sec = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
            except Exception:
                best_sec = None
        if best_sec and float(best_sec) > 0:
            pace_pr = float(best_sec) / dist_km
            est = pace_pr * mult
            if 170.0 <= est <= 540.0:
                candidates.append({
                    "estimated_sec": round(est, 1),
                    "source": f"Marca {cat} ({pr.get('best_value') or round(float(best_sec))}s, {ach_str})",
                    "achieved_date": ach_str,
                    "age_days": age_days,
                    "priority": 1 if "10K" in cat else (2 if "5K" in cat else 3),
                })

    if candidates:
        # Preferir siempre la marca más reciente (sin len(achieved_date))
        candidates.sort(key=lambda c: (-c["achieved_date"].replace("-", "") if False else c["age_days"], c["priority"]))
        best = candidates[0]
        return {
            "estimated_sec": best["estimated_sec"],
            "estimated_str": _fmt_pace_mmss(best["estimated_sec"]),
            "source": best["source"],
            "age_days": best["age_days"],
            "stale_over_6m": best["age_days"] > 180,
        }

    # Fallback: mejor carrera llana reciente >= 5 km en 20-70 min dentro de ventana (<= 84 días)
    fast_runs: List[Dict[str, Any]] = []
    for r in recent_runs or []:
        dist = float(r.get("distance_km") or 0.0)
        dur = float(r.get("duration_min") or 0.0)
        elev = float(r.get("elevation_gain") or 0.0)
        elev_loss = float(r.get("elevation_loss") or 0.0)
        d_str = str(r.get("start_date") or "")[:10]
        if dist >= 5.0 and 20.0 <= dur <= 70.0 and not _has_excessive_grade(dist, elev, elev_loss):
            pace_sec = (dur * 60.0) / dist
            if 180.0 <= pace_sec <= 540.0:
                try:
                    age_days = (ref_date - date.fromisoformat(d_str)).days if d_str else 30
                except ValueError:
                    age_days = 30
                fast_runs.append({
                    "est": pace_sec * 0.98,
                    "age_days": age_days,
                    "date": d_str,
                })
    if fast_runs:
        fast_runs.sort(key=lambda x: x["est"])
        top = fast_runs[0]
        est = round(top["est"], 1)
        return {
            "estimated_sec": est,
            "estimated_str": _fmt_pace_mmss(est),
            "source": f"Mejor carrera llana reciente >= 5 km ({top['date']})",
            "age_days": top["age_days"],
            "stale_over_6m": top["age_days"] > 180,
        }

    return {"estimated_sec": None, "estimated_str": None, "source": None, "age_days": None, "stale_over_6m": False}


def _week_start_for(dt: date, week_start_day: int = 0) -> date:
    """Devuelve el inicio de semana configurable (0=lunes..6=domingo) para dt."""
    offset = (dt.weekday() - (int(week_start_day or 0) % 7)) % 7
    return dt - timedelta(days=offset)


def _source_priority(src: Optional[str]) -> int:
    s = str(src or "").strip().lower()
    if "garmin" in s:
        return 0
    if "strava" in s:
        return 1
    if "intervals" in s:
        return 2
    if "polar" in s:
        return 3
    return 4


def _canon_sport_bucket(sport_type: Optional[str]) -> str:
    st = str(sport_type or "").strip().lower()
    if st in ("carrera", "running", "trail", "trail_running", "treadmill_running"):
        return "run"
    if st in ("ciclismo", "cycling", "ride", "bici"):
        return "bike"
    if st in ("fuerza", "strength", "strength_training"):
        return "strength"
    return st or "other"


def _deduplicate_and_normalize_activities(acts: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Normaliza unidades (km/mi), detecta trail mal clasificado, conserva actividades sin FC/GPS (cinta)
    y deduplica actividades repetidas entre fuentes priorizando Garmin Connect.
    """
    valid: List[Dict[str, Any]] = []
    discarded_corrupt = 0
    no_hr_or_gps_count = 0
    sources: set = set()

    for raw in acts or []:
        if not isinstance(raw, dict):
            discarded_corrupt += 1
            continue
        d_raw = str(raw.get("start_date") or "").strip()
        if len(d_raw) < 10:
            discarded_corrupt += 1
            continue
        unit = str(raw.get("unit") or raw.get("distance_unit") or "km").strip().lower()
        dist_km = plan_config.normalize_distance_to_km(float(raw.get("distance_km") or 0.0), unit=unit)
        dur_min = float(raw.get("duration_min") or 0.0)
        bucket = _canon_sport_bucket(raw.get("sport_type"))
        if bucket == "run" and (dist_km <= 0.05 or dur_min <= 1.0):
            discarded_corrupt += 1
            continue

        a = dict(raw)
        a["distance_km"] = dist_km
        elev = float(a.get("elevation_gain") or 0.0)
        name_low = str(a.get("name") or "").strip().lower()
        # Detectar trail mal clasificado como carrera llana
        if bucket == "run" and (
            "trail" in name_low or "montaña" in name_low or (dist_km >= 2.0 and (elev / dist_km) >= 25.0)
        ):
            a["_is_trail_effort"] = True
        if a.get("avg_hr") is None or "cinta" in name_low or "treadmill" in name_low or a.get("has_gps") is False:
            no_hr_or_gps_count += 1
        src = str(a.get("source") or "Garmin Connect").strip() or "Garmin Connect"
        sources.add(src)
        valid.append(a)

    # Ordenar por prioridad de fuente para quedarnos con la fuente principal en duplicados
    valid.sort(key=lambda x: (_source_priority(x.get("source")), str(x.get("start_date") or "")))
    kept: List[Dict[str, Any]] = []
    dedup_discarded = 0
    for a in valid:
        d_day = str(a.get("start_date") or "")[:10]
        b = _canon_sport_bucket(a.get("sport_type"))
        dist = float(a.get("distance_km") or 0.0)
        is_dup = False
        for k in kept:
            if str(k.get("start_date") or "")[:10] == d_day and _canon_sport_bucket(k.get("sport_type")) == b:
                k_dist = float(k.get("distance_km") or 0.0)
                if abs(dist - k_dist) <= max(0.25, 0.03 * max(dist, k_dist)):
                    is_dup = True
                    # Enriquecer campos faltantes sin duplicar volumen
                    if not k.get("avg_hr") and a.get("avg_hr"):
                        k["avg_hr"] = a["avg_hr"]
                    if not k.get("elevation_gain") and a.get("elevation_gain"):
                        k["elevation_gain"] = a["elevation_gain"]
                    break
        if is_dup:
            dedup_discarded += 1
        else:
            kept.append(a)

    return {
        "activities": kept,
        "discarded_count": discarded_corrupt + dedup_discarded,
        "dedup_discarded": dedup_discarded,
        "no_hr_or_gps_count": no_hr_or_gps_count,
        "sources": sorted(sources),
    }


def compute_athlete_state(
    user_id: str = "aaron",
    ref_date: Optional[date] = None,
    goal_cfg: Optional[Dict[str, Any]] = None,
    week_start_day: Optional[int] = None,
    intake_questionnaire: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Calcula el perfil completo de estado de forma del deportista antes de generar la semana.
    No modifica ninguna tabla ni sobrescribe umbrales sin confirmación explícita.
    """
    uid = str(user_id or "aaron").strip() or "aaron"
    today = ref_date or date.today()
    today_str = today.isoformat()
    d_28d = (today - timedelta(days=27)).isoformat()
    d_56d = (today - timedelta(days=55)).isoformat()
    d_84d = (today - timedelta(days=83)).isoformat()
    d_120d = (today - timedelta(days=119)).isoformat()
    d_365d = (today - timedelta(days=365)).isoformat()

    # 1. Actividades por ventana exacta de fechas (4-8-12 semanas, nunca LIMIT 30)
    raw_acts_365d = database.get_activities_in_date_window(d_365d, today_str, user_id=uid)
    norm_info = _deduplicate_and_normalize_activities(raw_acts_365d)
    acts_365d = norm_info["activities"]
    acts_84d = [a for a in acts_365d if str(a.get("start_date") or "")[:10] >= d_84d]
    acts_56d = [a for a in acts_84d if str(a.get("start_date") or "")[:10] >= d_56d]
    acts_28d = [a for a in acts_56d if str(a.get("start_date") or "")[:10] >= d_28d]
    acts_by_id = {str(a.get("external_id") or a.get("id") or ""): a for a in acts_365d if a.get("external_id") or a.get("id")}
    wk_start_day = int(
        week_start_day
        if week_start_day is not None
        else ((goal_cfg or {}).get("week_start_day") or 0)
    ) % 7

    def _is_run(a: Dict[str, Any]) -> bool:
        st = str(a.get("sport_type") or "").strip().lower()
        return st in ("carrera", "running", "trail", "trail_running", "treadmill_running")

    def _is_bike(a: Dict[str, Any]) -> bool:
        st = str(a.get("sport_type") or "").strip().lower()
        return st in ("ciclismo", "cycling", "ride", "bici")

    def _is_strength(a: Dict[str, Any]) -> bool:
        st = str(a.get("sport_type") or "").strip().lower()
        return st in ("fuerza", "strength", "strength_training")

    runs_28d = [a for a in acts_28d if _is_run(a)]
    runs_56d = [a for a in acts_56d if _is_run(a)]
    bikes_28d = [a for a in acts_28d if _is_bike(a)]
    strength_28d = [a for a in acts_28d if _is_strength(a)]

    run_km_4w = round(sum(float(a.get("distance_km") or 0.0) for a in runs_28d), 1)
    run_km_8w = round(sum(float(a.get("distance_km") or 0.0) for a in runs_56d), 1)
    run_weekly_avg_4w = round(run_km_4w / 4.0, 1)
    run_weekly_avg_8w = round(run_km_8w / 8.0, 1)
    run_sessions_4w = len(runs_28d)
    run_sessions_8w = len(runs_56d)
    run_freq_4w = round(run_sessions_4w / 4.0, 2)
    run_freq_8w = round(run_sessions_8w / 8.0, 2)

    longest_run_km_8w = round(max((float(a.get("distance_km") or 0.0) for a in runs_56d), default=0.0), 1)
    longest_run_min_8w = round(max((float(a.get("duration_min") or 0.0) for a in runs_56d), default=0.0), 1)

    # Larga de referencia: mediana de las últimas 3-4 largas semanales completas (w_off 1..8, sin semana en curso); si < 3, 0.95 x máximo
    import statistics as _stats
    monday_ref = _week_start_for(today, wk_start_day)
    weekly_long_kms: List[float] = []
    weekly_long_mins: List[float] = []
    for w_off in range(1, 9):
        w_m = (monday_ref - timedelta(days=7 * w_off)).isoformat()
        w_s = (monday_ref - timedelta(days=7 * w_off) + timedelta(days=6)).isoformat()
        w_r = [a for a in runs_56d if w_m <= str(a.get("start_date") or "")[:10] <= w_s]
        if w_r:
            weekly_long_kms.append(max(float(a.get("distance_km") or 0.0) for a in w_r))
            weekly_long_mins.append(max(float(a.get("duration_min") or 0.0) for a in w_r))
    if len(weekly_long_kms) >= 3:
        ref_long_run_km_8w = round(float(_stats.median(weekly_long_kms[:4])), 1)
        ref_long_run_min_8w = round(float(_stats.median(weekly_long_mins[:4])), 1)
    else:
        max_km_comp = max(weekly_long_kms) if weekly_long_kms else longest_run_km_8w
        max_min_comp = max(weekly_long_mins) if weekly_long_mins else longest_run_min_8w
        ref_long_run_km_8w = round(max_km_comp * 0.95, 1)
        ref_long_run_min_8w = round(max_min_comp * 0.95, 1)

    elev_4w = round(sum(float(a.get("elevation_gain") or 0.0) for a in runs_28d), 1)
    elev_8w = round(sum(float(a.get("elevation_gain") or 0.0) for a in runs_56d), 1)
    elev_weekly_avg_4w = round(elev_4w / 4.0, 1)
    elev_weekly_avg_8w = round(elev_8w / 8.0, 1)

    bike_km_weekly_avg_4w = round(sum(float(a.get("distance_km") or 0.0) for a in bikes_28d) / 4.0, 1)
    strength_weekly_avg_4w = round(len(strength_28d) / 4.0, 2)

    # Semanas consecutivas reales de carga previas (semanas lunes-domingo, igual que el plan)
    # Cuenta como carga si llega al >= 70 % de la media de 4 semanas y tiene >= 2 salidas.
    # Una semana floja (w=1) no pone a 0 el contador si las 3 anteriores (w=2,3,4) eran de carga.
    monday = _week_start_for(today, wk_start_day)
    # Trayectoria larga (26-52 semanas) sobre todas las carreras limpias de 365 días
    runs_365d = [a for a in acts_365d if _is_run(a)]
    weekly_stats_52w: List[Dict[str, Any]] = []
    non_long_run_kms_52w: List[float] = []
    long_runs_52w: List[float] = []
    for w_off in range(1, 53):
        w_mon = monday - timedelta(days=7 * w_off)
        w_sun = w_mon + timedelta(days=6)
        w_runs = [
            a for a in runs_365d
            if w_mon.isoformat() <= str(a.get("start_date") or "")[:10] <= w_sun.isoformat()
        ]
        w_km = round(sum(float(a.get("distance_km") or 0.0) for a in w_runs), 1)
        w_elev = round(sum(float(a.get("elevation_gain") or 0.0) for a in w_runs), 1)
        weekly_stats_52w.append({"w_off": w_off, "runs": len(w_runs), "km": w_km, "elev": w_elev})
        if w_runs:
            dists_w = sorted((float(a.get("distance_km") or 0.0) for a in w_runs), reverse=True)
            long_runs_52w.append(dists_w[0])
            non_long_run_kms_52w.extend(dists_w[1:])

    active_52w = [w for w in weekly_stats_52w if w["runs"] >= 1]
    weeks_with_history_52w = len(active_52w)
    trailing_zero_weeks = 0
    for w in weekly_stats_52w:
        if w["runs"] == 0:
            trailing_zero_weeks += 1
        else:
            break
    if not active_52w:
        trailing_zero_weeks = 0
    best_week_km_52w = round(max((w["km"] for w in weekly_stats_52w), default=0.0), 1)
    best_long_run_km_52w = round(max(long_runs_52w, default=0.0), 1)
    sustained_peak_km = 0.0
    for i in range(len(weekly_stats_52w) - 3):
        avg4 = sum(weekly_stats_52w[j]["km"] for j in range(i, i + 4)) / 4.0
        if avg4 > sustained_peak_km:
            sustained_peak_km = avg4
    sustained_peak_km = round(sustained_peak_km, 1)
    typical_runs_per_week = round(float(_stats.median([w["runs"] for w in active_52w])), 1) if active_52w else 0.0
    typical_non_long_km = round(float(_stats.median(non_long_run_kms_52w)), 1) if non_long_run_kms_52w else 0.0
    paces_52w = [
        (float(a.get("duration_min") or 0.0) * 60.0) / float(a.get("distance_km") or 1.0)
        for a in runs_365d
        if float(a.get("distance_km") or 0.0) >= 2.0 and float(a.get("duration_min") or 0.0) >= 10.0
    ]
    pace_median_sec_km = round(float(_stats.median(paces_52w)), 1) if paces_52w else None

    weekly_stats_8w: List[Dict[str, Any]] = weekly_stats_52w[:8]

    # Media de las semanas activas (>= 2 salidas) para detectar descargas sin dejarse arrastrar por semanas vacías
    active_wks = [w for w in weekly_stats_8w if w["runs"] >= 2 and w["km"] >= 3.0]
    active_avg_km = (sum(w["km"] for w in active_wks[:4]) / len(active_wks[:4])) if active_wks else run_weekly_avg_4w
    min_load_km = round(max(3.0, min(run_weekly_avg_4w, active_avg_km) * 0.70), 2) if active_avg_km > 0 else 3.0

    def _is_load_week(week_offset: int) -> bool:
        w_mon = monday - timedelta(days=7 * week_offset)
        w_sun = w_mon + timedelta(days=6)
        w_runs = [
            a for a in runs_56d
            if w_mon.isoformat() <= str(a.get("start_date") or "")[:10] <= w_sun.isoformat()
        ]
        w_km = sum(float(a.get("distance_km") or 0.0) for a in w_runs)
        return len(w_runs) >= 2 and w_km >= min_load_km

    # Identificar semanas de CARGA reales (excluyendo descargas > 15% respecto a la semana previa o < 75% de la media activa)
    load_weeks_only: List[Dict[str, Any]] = []
    for idx_w, w in enumerate(weekly_stats_8w):
        if w["runs"] < 2 or w["km"] < 3.0:
            continue
        prev_w_km = weekly_stats_8w[idx_w + 1]["km"] if (idx_w + 1) < len(weekly_stats_8w) else 0.0
        is_deload_hist = (prev_w_km > 0 and w["km"] < prev_w_km * 0.85 and w["km"] < active_avg_km * 0.90)
        if not is_deload_hist and w["km"] >= active_avg_km * 0.70:
            load_weeks_only.append(w)

    last_load_wk = load_weeks_only[0] if load_weeks_only else (active_wks[0] if active_wks else None)
    last_load_week_km_real = last_load_wk["km"] if last_load_wk else 0.0
    last_load_week_elev_m_real = last_load_wk["elev"] if last_load_wk else 0.0
    load_weeks_avg_4w_km = (
        round(sum(w["km"] for w in load_weeks_only[:4]) / len(load_weeks_only[:4]), 1)
        if load_weeks_only
        else run_weekly_avg_4w
    )

    consecutive_load_weeks = 0
    if _is_load_week(1):
        for w_idx in range(1, 8):
            if _is_load_week(w_idx):
                consecutive_load_weeks += 1
            else:
                break
        if _is_load_week(0):
            consecutive_load_weeks += 1
    else:
        # Semana floja en w=1: si las 3 anteriores (w=2,3,4) eran de carga, no se pone a 0
        if _is_load_week(2) and _is_load_week(3) and _is_load_week(4):
            for w_idx in range(2, 8):
                if _is_load_week(w_idx):
                    consecutive_load_weeks += 1
                else:
                    break

    # 2. Carga CTL / ATL / TSB (EWMA) y eficiencia aeróbica
    summaries = database.get_daily_summaries(date_from=d_120d, date_to=today_str)
    ewma = analytics_engine.compute_training_load_ewma(summaries, ref_date=today, output_days=42)
    latest_load = (ewma.get("curve") or [{}])[-1] if ewma.get("curve") else {}
    ctl = float(latest_load.get("ctl") or 0.0)
    atl = float(latest_load.get("atl") or 0.0)
    tsb = float(latest_load.get("tsb") or 0.0)
    acwr = round(atl / ctl, 2) if (ctl >= 15.0 and ewma.get("sample_quality") != "insufficient") else None

    aerobic_eff = analytics_engine.compute_aerobic_efficiency(acts_84d, ref_date=today)

    # 3. Recuperación: check-in solo si tiene 3 días o menos
    today_well = database.get_daily_wellness(today_str)
    well_28d = database.get_daily_wellness_range((today - timedelta(days=28)).isoformat(), today_str)
    trends = wellness_engine.compute_wellness_baselines_and_trends(well_28d, ref_date=today)
    d_3d = (today - timedelta(days=3)).isoformat()
    checkins_3d = database.get_daily_checkins_range(d_3d, today_str)
    latest_checkin = checkins_3d[-1] if checkins_3d else None
    readiness = wellness_engine.evaluate_daily_readiness(
        today_wellness=today_well,
        trends=trends,
        training_load_latest={"ctl": ctl, "atl": atl, "tsb": tsb},
        checkin=latest_checkin,
    )

    # 4. Marcas y ritmo umbral (sin inventar 285s ni sobrescribir sin confirmación)
    personal_records = database.get_personal_records()
    profile = database.get_athlete_profile(uid)
    raw_setting_thresh = database.get_setting(f"threshold_pace_sec:{uid}")
    if raw_setting_thresh is None and uid == "aaron":
        raw_setting_thresh = database.get_setting("threshold_pace_sec")
    confirmed_sec: Optional[float] = None
    confirmed_source: Optional[str] = None
    try:
        if raw_setting_thresh is not None and str(raw_setting_thresh).strip() != "":
            val = float(raw_setting_thresh)
            if 150.0 <= val <= 600.0:
                confirmed_sec = round(val, 1)
                confirmed_source = "app_settings"
    except Exception:
        confirmed_sec = None
    if confirmed_sec is None and profile.get("threshold_pace_sec_km") is not None:
        try:
            val_p = float(profile["threshold_pace_sec_km"])
            if 150.0 <= val_p <= 600.0:
                confirmed_sec = round(val_p, 1)
                confirmed_source = "athlete_profiles"
        except Exception:
            confirmed_sec = None

    est_info = _estimate_threshold_from_prs_and_runs(personal_records, runs_56d, today, acts_by_id=acts_by_id)
    est_sec = est_info.get("estimated_sec")
    needs_confirmation = False
    proposal_reason: Optional[str] = None
    if est_sec is not None:
        stale_note = " (confianza reducida: marca de hace más de 6 meses)" if est_info.get("stale_over_6m") else ""
        if confirmed_sec is None:
            needs_confirmation = True
            proposal_reason = (
                f"Se estima un ritmo umbral de {est_info['estimated_str']} desde {est_info['source']}{stale_note}. "
                "Confírmalo si deseas prescribir ritmos desde tu umbral."
            )
        elif abs(est_sec - confirmed_sec) >= 5.0:
            needs_confirmation = True
            proposal_reason = (
                f"Tu marca ({est_info['source']}{stale_note}) sugiere ajustar tu umbral de "
                f"{_fmt_pace_mmss(confirmed_sec)} a {est_info['estimated_str']}. No se aplicará sin tu confirmación."
            )

    # 5. Estado de historial: si run_sessions_8w == 0, activar base conservadora de carrera aunque haya bici/fuerza
    no_history = (run_sessions_8w == 0 and len(acts_56d) == 0)
    no_running_base = (run_sessions_8w == 0)

    fatigue_signals: List[str] = []
    if ctl >= 12.0 and tsb <= -15.0:
        fatigue_signals.append(f"TSB bajo ({tsb:+.1f})")
    if acwr is not None and acwr >= 1.45:
        fatigue_signals.append(f"ACWR elevado ({acwr:.2f})")
    if readiness.get("estado") == wellness_engine.READINESS_CAUTION:
        fatigue_signals.append("Readiness en Precaución / Fatiga")
    if latest_checkin:
        if (latest_checkin.get("muscle_fatigue") or 0) >= 4:
            fatigue_signals.append(f"Fatiga muscular percibida ({latest_checkin.get('muscle_fatigue')}/5)")
        if (latest_checkin.get("perceived_stress") or 0) >= 4:
            fatigue_signals.append(f"Estrés percibido elevado ({latest_checkin.get('perceived_stress')}/5)")
        if latest_checkin.get("energy") is not None and int(latest_checkin.get("energy")) <= 2:
            fatigue_signals.append(f"Energía baja ({latest_checkin.get('energy')}/5)")
        if latest_checkin.get("physical_discomfort"):
            fatigue_signals.append(f"Molestia reportada: {latest_checkin.get('physical_discomfort')}")

    if (
        len(fatigue_signals) >= 2
        or (ctl >= 12.0 and tsb <= -18.0)
        or (acwr is not None and acwr >= 1.5)
        or readiness.get("estado") == wellness_engine.READINESS_CAUTION
    ):
        fatigue_level = "alta"
    elif len(fatigue_signals) == 1 or (ctl >= 12.0 and tsb <= -8.0):
        fatigue_level = "moderada"
    else:
        fatigue_level = "baja"

    if no_running_base and weeks_with_history_52w < 2:
        nivel = "sin_historial" if no_history else "principiante_sin_base_carrera"
    elif weeks_with_history_52w < 4 or len(runs_365d) < 8 or sustained_peak_km < 10.0:
        nivel = "principiante"
    elif sustained_peak_km >= 38.0 and best_long_run_km_52w >= 16.0 and ctl >= 35.0:
        nivel = "avanzado"
    elif sustained_peak_km >= 20.0 and typical_runs_per_week >= 2.5:
        nivel = "intermedio"
    elif run_weekly_avg_4w >= 18.0 and longest_run_km_8w >= 9.0 and run_freq_4w >= 2.0:
        nivel = "intermedio"
    else:
        nivel = "principiante"

    # Puntos débiles deterministas
    puntos_debiles: List[str] = []
    cfg = goal_cfg if isinstance(goal_cfg, dict) else {}
    disc = str(cfg.get("discipline") or "mantenimiento").strip().lower()
    spec = plan_config.DISCIPLINE_CATALOG.get(disc, plan_config.DISCIPLINE_CATALOG["mantenimiento"])

    if no_running_base and disc != "ciclismo":
        puntos_debiles.append(
            "Sin base reciente de carrera (0 sesiones en 8 semanas): iniciar con base suave caminar-correr (20–30 min)."
        )
    elif not no_history:
        if run_freq_4w < 2.5 and disc != "ciclismo":
            puntos_debiles.append(f"Frecuencia de carrera baja ({run_freq_4w:.1f} ses/sem en últimas 4 semanas).")
        if spec.get("km") and spec["km"] >= 20.0 and longest_run_km_8w < (spec["km"] * 0.5):
            puntos_debiles.append(f"Tirada más larga reciente ({longest_run_km_8w} km) corta para {spec['label']}.")
        if spec.get("is_mountain"):
            target_elev = float(cfg.get("elevation_gain_m") or 0)
            if target_elev > 0 and elev_weekly_avg_4w < (target_elev * 0.25):
                puntos_debiles.append(
                    f"Desnivel D+ semanal reciente bajo ({elev_weekly_avg_4w:.0f} m/sem frente a {int(target_elev)} m de la prueba)."
                )
        if aerobic_eff.get("comparable") and aerobic_eff.get("ef_change_pct") is not None and float(aerobic_eff["ef_change_pct"]) <= -2.5:
            puntos_debiles.append(f"Eficiencia aeróbica a la baja ({aerobic_eff['ef_change_pct']:+.1f}%).")
    if fatigue_level == "alta":
        puntos_debiles.append("Fatiga aguda o recuperación comprometida: priorizar asimilación sobre intensidad.")
    if confirmed_sec is None:
        puntos_debiles.append("Ritmo umbral sin confirmar: usar esfuerzo percibido (RPE) o pulso hasta confirmar marca o prueba.")

    # Nivel de confianza (data_confidence) según semanas con datos, huecos, fuentes y descartadas
    weeks_with_data = sum(1 for w in weekly_stats_8w if w["runs"] >= 1)
    gaps_in_last_4w = sum(1 for w in weekly_stats_8w[:4] if w["runs"] == 0)
    discarded_count = int(norm_info["discarded_count"])
    conf_reasons: List[str] = []
    if no_running_base or run_sessions_8w < 4 or weeks_with_data < 3 or gaps_in_last_4w >= 2:
        nivel_confianza = "baja"
        conf_reasons.append(
            f"Datos limitados o con huecos ({run_sessions_8w} carreras, {weeks_with_data}/8 sem con datos, {gaps_in_last_4w} huecos en 4 sem)."
        )
    elif run_sessions_8w >= 12 and weeks_with_data >= 6 and gaps_in_last_4w == 0 and (ewma.get("sample_quality") == "high" or today_well is not None or latest_checkin is not None):
        nivel_confianza = "alta"
        conf_reasons.append(f"Base sólida de {run_sessions_8w} carreras en {weeks_with_data}/8 semanas con seguimiento de carga.")
    else:
        nivel_confianza = "media"
        conf_reasons.append(f"Historial moderado ({run_sessions_8w} carreras en {weeks_with_data}/8 semanas).")
    if discarded_count > 0:
        conf_reasons.append(f"Actividades descartadas/duplicadas: {discarded_count}.")

    # Cuestionario inicial opcional cuando la confianza es baja (peso menor que datos reales)
    intake = intake_questionnaire
    if intake is None:
        try:
            import json as _json
            raw_iq = database.get_setting(f"athlete_intake:{uid}")
            intake = _json.loads(raw_iq) if raw_iq else None
        except Exception:
            intake = None
    intake_applied = False
    if nivel_confianza == "baja" and isinstance(intake, dict) and intake:
        hab_km = float(intake.get("habitual_km_sem") or 0.0)
        iq_long = float(intake.get("tirada_larga_reciente_km") or 0.0)
        iq_years = float(intake.get("anos_corriendo") or 0.0)
        if hab_km > 0:
            intake_applied = True
            if run_weekly_avg_4w > 0:
                # Peso menor que datos reales: 70% real + 30% cuestionario acotado
                blended = round(0.70 * run_weekly_avg_4w + 0.30 * min(hab_km, run_weekly_avg_4w * 1.5), 1)
                run_weekly_avg_4w = blended
                if last_load_week_km_real <= 0:
                    last_load_week_km_real = blended
            elif iq_years >= 1.0:
                # Regreso conservador con experiencia previa (sin extrapolar al 100%)
                conservative_km = min(20.0, round(hab_km * 0.55, 1))
                run_weekly_avg_4w = conservative_km
                last_load_week_km_real = conservative_km
                no_running_base = False
                nivel = "principiante"
            if iq_long > 0 and longest_run_km_8w <= 0 and not no_running_base:
                longest_run_km_8w = min(round(iq_long * 0.70, 1), round(run_weekly_avg_4w * 0.45, 1))
                ref_long_run_km_8w = longest_run_km_8w
        if intake.get("lesiones") and not cfg.get("injury_status"):
            puntos_debiles.append(f"Lesión reportada en cuestionario: {str(intake.get('lesiones'))[:80]}")

    if est_info.get("stale_over_6m"):
        if nivel_confianza == "alta":
            nivel_confianza = "media"
        conf_reasons.append("Marca de referencia con más de 6 meses de antigüedad.")
    if today_well is None and latest_checkin is None:
        conf_reasons.append("Sin telemetría de bienestar ni check-in subjetivo reciente (<= 3 días).")
    if confirmed_sec is None:
        conf_reasons.append("Sin ritmo umbral confirmado.")

    onboarding_questions: List[str] = []
    if no_running_base:
        onboarding_questions.extend([
            "No hay sesiones recientes de carrera registradas en las últimas 8 semanas: ¿vienes de otro deporte o empiezas a correr desde cero?",
            "Propuesta inicial conservadora: 3 sesiones suaves de 20–30 min (caminar-correr) sin objetivo de D+. Confirma tus sensaciones o realiza una prueba suave de 20 min antes de subir carga.",
        ])
    elif nivel_confianza == "baja":
        onboarding_questions.append(
            "Disponemos de pocos datos recientes: confirma si puedes completar 3 sesiones cómodas de 25–30 min antes de aumentar volumen."
        )

    last_garmin_sync_at: Optional[str] = None
    garmin_sync_days_ago: Optional[int] = None
    try:
        devs = database.list_device_connections(uid) if hasattr(database, "list_device_connections") else []
        for dv in devs or []:
            if "garmin" in str(dv.get("provider") or "").lower() and dv.get("last_sync_at"):
                last_garmin_sync_at = str(dv.get("last_sync_at"))[:19]
                break
        if not last_garmin_sync_at:
            raw_sync = database.get_setting(f"garmin_last_sync:{uid}") or (database.get_setting("garmin_last_sync") if uid == "aaron" else None)
            if raw_sync:
                last_garmin_sync_at = str(raw_sync)[:19]
        if last_garmin_sync_at:
            sync_dt = date.fromisoformat(last_garmin_sync_at[:10])
            garmin_sync_days_ago = max(0, (today - sync_dt).days)
    except Exception:
        last_garmin_sync_at = None
        garmin_sync_days_ago = None

    return {
        "reference_date": today_str,
        "no_history": no_history,
        "no_running_base": no_running_base,
        "nivel": nivel,
        "nivel_confianza": nivel_confianza,
        "data_confidence": nivel_confianza,
        "data_confidence_details": {
            "weeks_with_data_8w": weeks_with_data,
            "gaps_in_last_4w": gaps_in_last_4w,
            "sources": norm_info["sources"],
            "discarded_count": discarded_count,
            "no_hr_or_gps_count": int(norm_info["no_hr_or_gps_count"]),
            "intake_applied": intake_applied,
            "trailing_zero_weeks": trailing_zero_weeks,
            "last_garmin_sync_at": last_garmin_sync_at,
            "garmin_sync_days_ago": garmin_sync_days_ago,
        },
        "motivos_confianza": conf_reasons,
        "base_volumen": {
            "window_4w_km": run_km_4w,
            "window_8w_km": run_km_8w,
            "run_weekly_avg_4w_km": run_weekly_avg_4w,
            "run_weekly_avg_8w_km": run_weekly_avg_8w,
            "run_sessions_4w": run_sessions_4w,
            "run_sessions_8w": run_sessions_8w,
            "run_freq_per_week_4w": run_freq_4w,
            "run_freq_per_week_8w": run_freq_8w,
            "longest_run_km_8w": longest_run_km_8w,
            "longest_run_min_8w": longest_run_min_8w,
            "ref_long_run_km_8w": ref_long_run_km_8w,
            "ref_long_run_min_8w": ref_long_run_min_8w,
            "elev_gain_4w_m": elev_4w,
            "elev_gain_8w_m": elev_8w,
            "elev_gain_weekly_avg_4w_m": elev_weekly_avg_4w,
            "elev_gain_weekly_avg_8w_m": elev_weekly_avg_8w,
            "bike_weekly_avg_4w_km": bike_km_weekly_avg_4w,
            "strength_weekly_avg_4w": strength_weekly_avg_4w,
            "consecutive_load_weeks": consecutive_load_weeks,
            "last_load_week_km_real": last_load_week_km_real,
            "last_load_week_elev_m_real": last_load_week_elev_m_real,
            "load_weeks_avg_4w_km": load_weeks_avg_4w_km,
            "sustained_peak_km": sustained_peak_km,
            "best_week_km_52w": best_week_km_52w,
            "best_long_run_km_52w": best_long_run_km_52w,
            "weeks_with_history_52w": weeks_with_history_52w,
            "typical_runs_per_week": typical_runs_per_week,
            "typical_non_long_km": typical_non_long_km,
            "pace_median_sec_km": pace_median_sec_km,
            "trailing_zero_weeks": trailing_zero_weeks,
            "total_activities_8w": len(acts_56d),
        },
        "fatiga": {
            "estado": fatigue_level,
            "ctl": round(ctl, 1),
            "atl": round(atl, 1),
            "tsb": round(tsb, 1),
            "acwr": acwr,
            "ewma_sample_quality": ewma.get("sample_quality"),
            "readiness_estado": readiness.get("estado"),
            "readiness_confianza": readiness.get("confianza"),
            "latest_checkin_date": latest_checkin.get("date") if latest_checkin else None,
            "checkin_energy": latest_checkin.get("energy") if latest_checkin else None,
            "checkin_muscle_fatigue": latest_checkin.get("muscle_fatigue") if latest_checkin else None,
            "checkin_stress": latest_checkin.get("perceived_stress") if latest_checkin else None,
            "signals": fatigue_signals,
        },
        "eficiencia_aerobica": {
            "status": aerobic_eff.get("status"),
            "comparable": bool(aerobic_eff.get("comparable")),
            "ef_change_pct": aerobic_eff.get("ef_change_pct"),
            "conclusion": aerobic_eff.get("conclusion"),
        },
        "threshold_pace": {
            "confirmed": confirmed_sec is not None,
            "confirmed_sec": confirmed_sec,
            "confirmed_str": _fmt_pace_mmss(confirmed_sec),
            "confirmed_source": confirmed_source,
            "estimated_sec": est_sec,
            "estimated_str": est_info.get("estimated_str"),
            "estimated_source": est_info.get("source"),
            "stale_over_6m": bool(est_info.get("stale_over_6m")),
            "needs_confirmation": needs_confirmation,
            "proposal_sec": est_sec if needs_confirmation else None,
            "proposal_str": est_info.get("estimated_str") if needs_confirmation else None,
            "proposal_reason": proposal_reason,
        },
        "puntos_debiles": puntos_debiles,
        "onboarding_questions": onboarding_questions,
    }
