"""
athlete_state.py — Cálculo determinista del estado de forma actual del atleta (Fase 2).

Reutiliza:
- database.get_activities_in_date_window() (consulta por fechas 4-8 semanas, nunca LIMIT 30)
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


def _estimate_threshold_from_prs_and_runs(
    personal_records: List[Dict[str, Any]],
    recent_runs: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Estima el ritmo umbral (s/km) a partir de marcas recientes (personal_records o carreras comparables)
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
        best_sec = pr.get("best_seconds")
        if best_sec is None and pr.get("best_value"):
            # Parse MM:SS or H:MM:SS if best_seconds is absent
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
                    "source": f"Marca {cat} ({pr.get('best_value') or round(float(best_sec))}s)",
                    "achieved_date": str(pr.get("achieved_date") or "")[:10],
                    "priority": 1 if "10K" in cat else (2 if "5K" in cat else 3),
                })

    if candidates:
        candidates.sort(key=lambda c: (c["priority"], -(len(c["achieved_date"]))))
        best = candidates[0]
        return {
            "estimated_sec": best["estimated_sec"],
            "estimated_str": _fmt_pace_mmss(best["estimated_sec"]),
            "source": best["source"],
        }

    # Fallback: best steady flat run >= 5km in 20-70 min within window
    fast_runs: List[float] = []
    for r in recent_runs or []:
        dist = float(r.get("distance_km") or 0.0)
        dur = float(r.get("duration_min") or 0.0)
        elev = float(r.get("elevation_gain") or 0.0)
        if dist >= 5.0 and 20.0 <= dur <= 70.0 and (elev / dist) <= 25.0:
            pace_sec = (dur * 60.0) / dist
            if 180.0 <= pace_sec <= 540.0:
                fast_runs.append(pace_sec * 0.98)
    if fast_runs:
        est = round(min(fast_runs), 1)
        return {
            "estimated_sec": est,
            "estimated_str": _fmt_pace_mmss(est),
            "source": "Mejor carrera reciente >= 5 km",
        }

    return {"estimated_sec": None, "estimated_str": None, "source": None}


def compute_athlete_state(
    user_id: str = "aaron",
    ref_date: Optional[date] = None,
    goal_cfg: Optional[Dict[str, Any]] = None,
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

    # 1. Actividades por ventana exacta de fechas (4-8-12 semanas, nunca LIMIT 30)
    acts_84d = database.get_activities_in_date_window(d_84d, today_str, user_id=uid)
    acts_56d = [a for a in acts_84d if str(a.get("start_date") or "")[:10] >= d_56d]
    acts_28d = [a for a in acts_56d if str(a.get("start_date") or "")[:10] >= d_28d]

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

    elev_4w = round(sum(float(a.get("elevation_gain") or 0.0) for a in runs_28d), 1)
    elev_8w = round(sum(float(a.get("elevation_gain") or 0.0) for a in runs_56d), 1)
    elev_weekly_avg_4w = round(elev_4w / 4.0, 1)
    elev_weekly_avg_8w = round(elev_8w / 8.0, 1)

    bike_km_weekly_avg_4w = round(sum(float(a.get("distance_km") or 0.0) for a in bikes_28d) / 4.0, 1)
    strength_weekly_avg_4w = round(len(strength_28d) / 4.0, 2)

    # 2. Carga CTL / ATL / TSB (EWMA) y eficiencia aeróbica
    summaries = database.get_daily_summaries(date_from=d_120d, date_to=today_str)
    ewma = analytics_engine.compute_training_load_ewma(summaries, ref_date=today, output_days=42)
    latest_load = (ewma.get("curve") or [{}])[-1] if ewma.get("curve") else {}
    ctl = float(latest_load.get("ctl") or 0.0)
    atl = float(latest_load.get("atl") or 0.0)
    tsb = float(latest_load.get("tsb") or 0.0)
    acwr = round(atl / ctl, 2) if (ctl >= 15.0 and ewma.get("sample_quality") != "insufficient") else None

    aerobic_eff = analytics_engine.compute_aerobic_efficiency(acts_84d, ref_date=today)

    # 3. Recuperación (wellness + readiness + daily_checkins)
    today_well = database.get_daily_wellness(today_str)
    well_28d = database.get_daily_wellness_range((today - timedelta(days=28)).isoformat(), today_str)
    trends = wellness_engine.compute_wellness_baselines_and_trends(well_28d, ref_date=today)
    checkins_14d = database.get_daily_checkins_range((today - timedelta(days=13)).isoformat(), today_str)
    latest_checkin = checkins_14d[-1] if checkins_14d else None
    readiness = wellness_engine.evaluate_daily_readiness(
        today_wellness=today_well,
        trends=trends,
        training_load_latest={"ctl": ctl, "atl": atl, "tsb": tsb},
        checkin=latest_checkin,
    )

    # 4. Marcas y ritmo umbral (sin inventar 285s ni sobrescribir sin confirmación)
    personal_records = database.get_personal_records()
    profile = database.get_athlete_profile(uid)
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

    est_info = _estimate_threshold_from_prs_and_runs(personal_records, runs_56d)
    est_sec = est_info.get("estimated_sec")
    needs_confirmation = False
    proposal_reason: Optional[str] = None
    if est_sec is not None:
        if confirmed_sec is None:
            needs_confirmation = True
            proposal_reason = (
                f"Se estima un ritmo umbral de {est_info['estimated_str']} desde {est_info['source']}. "
                "Confírmalo si deseas prescribir ritmos desde tu umbral."
            )
        elif abs(est_sec - confirmed_sec) >= 5.0:
            needs_confirmation = True
            proposal_reason = (
                f"Tus marcas recientes ({est_info['source']}) sugieren ajustar tu umbral de "
                f"{_fmt_pace_mmss(confirmed_sec)} a {est_info['estimated_str']}. No se aplicará sin tu confirmación."
            )

    # 5. Estado de historial, nivel, fatiga, puntos débiles y confianza
    no_history = (run_sessions_8w == 0 and len(acts_56d) == 0)

    fatigue_signals: List[str] = []
    if tsb <= -15.0:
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

    if len(fatigue_signals) >= 2 or tsb <= -18.0 or (acwr is not None and acwr >= 1.5) or readiness.get("estado") == wellness_engine.READINESS_CAUTION:
        fatigue_level = "alta"
    elif len(fatigue_signals) == 1 or tsb <= -8.0:
        fatigue_level = "moderada"
    else:
        fatigue_level = "baja"

    if no_history:
        nivel = "sin_historial"
    elif run_weekly_avg_4w >= 38.0 and longest_run_km_8w >= 16.0 and ctl >= 35.0:
        nivel = "avanzado"
    elif run_weekly_avg_4w >= 18.0 and longest_run_km_8w >= 9.0 and run_freq_4w >= 2.0:
        nivel = "intermedio"
    else:
        nivel = "principiante"

    # Puntos débiles deterministas
    puntos_debiles: List[str] = []
    cfg = goal_cfg if isinstance(goal_cfg, dict) else {}
    disc = str(cfg.get("discipline") or "mantenimiento").strip().lower()
    spec = plan_config.DISCIPLINE_CATALOG.get(disc, plan_config.DISCIPLINE_CATALOG["mantenimiento"])

    if no_history:
        puntos_debiles.append("Sin historial deportivo reciente: iniciar con base suave caminar-correr (20–30 min).")
    else:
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

    # Nivel de confianza
    conf_reasons: List[str] = []
    if no_history or run_sessions_8w < 4:
        nivel_confianza = "baja"
        conf_reasons.append(f"Pocas sesiones de carrera en últimas 8 semanas ({run_sessions_8w}).")
    elif run_sessions_8w >= 12 and (ewma.get("sample_quality") == "high" or today_well is not None or latest_checkin is not None):
        nivel_confianza = "alta"
        conf_reasons.append(f"Base sólida de {run_sessions_8w} carreras en 8 semanas con seguimiento de carga.")
    else:
        nivel_confianza = "media"
        conf_reasons.append(f"Historial moderado ({run_sessions_8w} carreras en 8 semanas).")

    if today_well is None and latest_checkin is None:
        conf_reasons.append("Sin telemetría de bienestar ni check-in subjetivo reciente.")
    if confirmed_sec is None:
        conf_reasons.append("Sin ritmo umbral confirmado.")

    onboarding_questions: List[str] = []
    if no_history:
        onboarding_questions.extend([
            "No hay historial reciente registrado: ¿sales ya a correr o empezarías desde cero?",
            "Propuesta inicial conservadora: 3 sesiones suaves de 20–30 min (caminar-correr) sin objetivo de D+. Confirma tus sensaciones o realiza una prueba suave de 20 min antes de subir carga.",
        ])
    elif nivel_confianza == "baja":
        onboarding_questions.append(
            "Disponemos de pocos datos recientes: confirma si puedes completar 3 sesiones cómodas de 25–30 min antes de aumentar volumen."
        )

    return {
        "reference_date": today_str,
        "no_history": no_history,
        "nivel": nivel,
        "nivel_confianza": nivel_confianza,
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
            "elev_gain_4w_m": elev_4w,
            "elev_gain_8w_m": elev_8w,
            "elev_gain_weekly_avg_4w_m": elev_weekly_avg_4w,
            "elev_gain_weekly_avg_8w_m": elev_weekly_avg_8w,
            "bike_weekly_avg_4w_km": bike_km_weekly_avg_4w,
            "strength_weekly_avg_4w": strength_weekly_avg_4w,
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
            "needs_confirmation": needs_confirmation,
            "proposal_sec": est_sec if needs_confirmation else None,
            "proposal_str": est_info.get("estimated_str") if needs_confirmation else None,
            "proposal_reason": proposal_reason,
        },
        "puntos_debiles": puntos_debiles,
        "onboarding_questions": onboarding_questions,
    }
