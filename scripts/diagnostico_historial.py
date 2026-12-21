#!/usr/bin/env python3
"""
Diagnóstico de solo lectura del historial deportivo de AaronFit.

Imprime únicamente agregados anónimos (km/semana de 52 semanas, salidas,
medianas, fuentes, huecos, valores de athlete_state y fecha de última
sincronización de Garmin). NO imprime tokens, credenciales ni datos personales.

Uso (en una línea):
  DATABASE_URL="postgresql://..." python scripts/diagnostico_historial.py
"""
import argparse
import json
import os
import statistics
import sys
from datetime import date, timedelta

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import athlete_state  # noqa: E402
import database  # noqa: E402


def _resolve_user_id(explicit_uid):
    if explicit_uid is not None and str(explicit_uid).strip():
        return str(explicit_uid).strip()
    try:
        with database.db_session() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT user_id FROM activities WHERE user_id IS NOT NULL "
                "GROUP BY user_id ORDER BY COUNT(*) DESC LIMIT 1"
            )
            row = cur.fetchone()
            if row:
                uid = row[0] if isinstance(row, (tuple, list)) else row.get("user_id")
                if uid is not None and str(uid).strip():
                    return str(uid).strip()
    except Exception:
        pass
    return "aaron"


def run_diagnostic(user_id=None):
    today = date.today()
    uid = _resolve_user_id(user_id)
    d_365 = (today - timedelta(days=365)).strftime("%Y-%m-%d")
    today_str = today.strftime("%Y-%m-%d")

    raw_acts = database.get_activities_in_date_window(d_365, today_str, user_id=uid) or []
    norm_info = athlete_state._deduplicate_and_normalize_activities(raw_acts)
    clean_acts = norm_info.get("activities") or []
    discarded_count = int(norm_info.get("discarded_count") or 0)
    sources = norm_info.get("sources") or []

    running_acts = [
        a for a in clean_acts
        if athlete_state._canon_sport_bucket(a.get("sport_type")) == "run"
    ]
    current_monday = today - timedelta(days=today.weekday())

    weeks_52 = []
    for w_off in range(1, 53):
        w_start = current_monday - timedelta(days=7 * w_off)
        w_end = w_start + timedelta(days=6)
        w_start_s = w_start.strftime("%Y-%m-%d")
        w_end_s = w_end.strftime("%Y-%m-%d")
        w_runs = [
            a for a in running_acts
            if w_start_s <= str(a.get("start_date") or "")[:10] <= w_end_s
        ]
        km = round(sum(float(a.get("distance_km") or 0.0) for a in w_runs), 2)
        mins = round(sum(float(a.get("duration_min") or 0.0) for a in w_runs), 1)
        elev = round(sum(float(a.get("elevation_gain") or 0.0) for a in w_runs), 0)
        long_km = round(max((float(a.get("distance_km") or 0.0) for a in w_runs), default=0.0), 2)
        w_sources = sorted({str(a.get("source") or "desconocido") for a in w_runs})
        weeks_52.append({
            "w_off": w_off,
            "week_start": w_start_s,
            "runs": len(w_runs),
            "km": km,
            "min": mins,
            "elev_m": int(elev),
            "long_km": long_km,
            "sources": w_sources,
        })

    state = athlete_state.compute_athlete_state(user_id=uid, ref_date=today)
    bv = state.get("base_volumen") or {}
    conf_details = state.get("data_confidence_details") or {}

    all_run_kms = [float(a.get("distance_km") or 0.0) for a in running_acts if float(a.get("distance_km") or 0.0) > 0]
    all_paces = []
    for a in running_acts:
        dkm = float(a.get("distance_km") or 0.0)
        dmin = float(a.get("duration_min") or 0.0)
        if dkm > 0.5 and dmin > 1.0:
            p = (dmin * 60.0) / dkm
            if 180.0 <= p <= 720.0:
                all_paces.append(p)
    active_weeks = [w for w in weeks_52 if w["runs"] > 0]

    report = {
        "reference_date": today_str,
        "summary": {
            "total_activities_raw_52w": len(raw_acts),
            "total_runs_clean_52w": len(running_acts),
            "discarded_count": discarded_count,
            "weeks_with_running_52w": len(active_weeks),
            "trailing_zero_weeks": int(bv.get("trailing_zero_weeks") or 0),
            "sustained_peak_4w_km": bv.get("sustained_peak_km"),
            "best_week_km": max((w["km"] for w in weeks_52), default=0.0),
            "best_long_km": round(max(all_run_kms, default=0.0), 2),
            "median_run_km": round(statistics.median(all_run_kms), 2) if all_run_kms else 0.0,
            "median_non_long_km": bv.get("typical_non_long_km"),
            "median_runs_per_active_wk": round(statistics.median([w["runs"] for w in active_weeks]), 1) if active_weeks else 0.0,
            "median_pace_sec_km": round(statistics.median(all_paces), 1) if all_paces else None,
            "sources": sources,
            "last_garmin_sync_at": conf_details.get("last_garmin_sync_at"),
            "garmin_sync_days_ago": conf_details.get("garmin_sync_days_ago"),
        },
        "athlete_state": {
            "nivel": state.get("nivel"),
            "data_confidence": state.get("data_confidence"),
            "fatiga": state.get("fatiga"),
            "no_history": state.get("no_history"),
            "no_running_base": state.get("no_running_base"),
            "base_volumen": {
                "run_weekly_avg_4w_km": bv.get("run_weekly_avg_4w_km"),
                "run_weekly_avg_8w_km": bv.get("run_weekly_avg_8w_km"),
                "last_load_week_km_real": bv.get("last_load_week_km_real"),
                "sustained_peak_km": bv.get("sustained_peak_km"),
                "typical_runs_per_week": bv.get("typical_runs_per_week"),
                "typical_non_long_km": bv.get("typical_non_long_km"),
                "ref_long_run_km_8w": bv.get("ref_long_run_km_8w"),
                "trailing_zero_weeks": bv.get("trailing_zero_weeks"),
                "consecutive_load_weeks": bv.get("consecutive_load_weeks"),
                "weeks_with_history_52w": bv.get("weeks_with_history_52w"),
            },
        },
        "weeks_52": weeks_52,
    }
    return report


def main():
    parser = argparse.ArgumentParser(description="Diagnóstico solo lectura del historial AaronFit (solo agregados)")
    parser.add_argument("--user-id", type=str, default=None, help="ID interno de usuario (opcional)")
    args = parser.parse_args()
    report = run_diagnostic(user_id=args.user_id)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
