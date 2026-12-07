"""
adaptive_plan.py — AaronFit 2.0 Subphase 6.2: Pure Adaptive Weekly Proposal Builder.
Transforms an AdaptiveDecision + weekly_plan snapshot into a traceable, bounded,
reproducible weekly proposal WITHOUT modifying the real calendar or locked_weekly_plan.
"""
import copy
import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from adaptive_rules import AdaptiveDecision, MAX_WEEKLY_VOLUME_INCREASE_PCT


ALLOWED_INITIAL_STATUSES = ("proposed", "invalid", "expired")


_VOLATILE_CTX_KEYS = {"generated_at", "created_at", "updated_at", "request_id", "cache_hit", "elapsed_ms"}


def _clean_context_for_hash(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            str(k): _clean_context_for_hash(v)
            for k, v in sorted(obj.items(), key=lambda item: str(item[0]))
            if str(k) not in _VOLATILE_CTX_KEYS
        }
    if isinstance(obj, list):
        return [_clean_context_for_hash(x) for x in obj]
    return obj


def compute_source_data_hash(
    context_v1: Optional[Dict[str, Any]],
    decision: AdaptiveDecision,
) -> str:
    """
    Computes a deterministic SHA-256 fingerprint of the athletic context, metrics,
    signal quality, and AdaptiveDecision that produced this proposal.
    Ignores volatile metadata so identical inputs yield the same hash.
    """
    ctx = context_v1 if isinstance(context_v1, dict) else {}
    relevant_ctx_keys = (
        "schema_version",
        "reference_date",
        "source_data_hash",
        "context_hash",
        "carga_y_recuperacion",
        "eficiencia_aerobica",
        "sueno_y_bienestar",
        "ultimas_6_semanas",
        "comparacion_6_semanas_anteriores",
        "perfil_y_objetivos",
        "athlete_profile",
    )
    ctx_payload = {
        k: _clean_context_for_hash(ctx[k])
        for k in relevant_ctx_keys
        if k in ctx
    }
    if not ctx_payload and ctx:
        ctx_payload = _clean_context_for_hash(ctx)

    payload = {
        "rules_version": decision.rules_version,
        "reference_date": decision.reference_date,
        "triggered_rule_id": decision.triggered_rule_id,
        "allowed_action": decision.allowed_action,
        "abstained": bool(decision.abstained),
        "recommended_volume_delta_pct": float(decision.recommended_volume_delta_pct or 0.0),
        "confidence": decision.confidence,
        "bounds": {
            "max_volume_delta_pct": decision.bounds.max_volume_delta_pct,
            "min_volume_delta_pct": decision.bounds.min_volume_delta_pct,
            "allow_high_intensity": decision.bounds.allow_high_intensity,
            "require_rpe_only": decision.bounds.require_rpe_only,
            "max_quality_sessions_per_week": decision.bounds.max_quality_sessions_per_week,
        },
        "signal_quality": (
            {
                "load": decision.signal_quality.load,
                "efficiency": decision.signal_quality.efficiency,
                "wellness": decision.signal_quality.wellness,
                "sleep": decision.signal_quality.sleep,
                "hrv": decision.signal_quality.hrv,
                "threshold_pace": decision.signal_quality.threshold_pace,
                "continuity": decision.signal_quality.continuity,
            }
            if decision.signal_quality is not None
            else None
        ),
        "context": ctx_payload,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def compute_plan_hash(weekly_plan: Dict[str, Any]) -> str:
    """Computes a deterministic SHA-256 hash of a weekly plan's schedule and goals."""
    core = {
        "semana_inicio": weekly_plan.get("semana_inicio"),
        "semana_fin": weekly_plan.get("semana_fin"),
        "plan_type": weekly_plan.get("plan_type"),
        "goals": weekly_plan.get("goals"),
        "dias": [
            {
                "fecha": d.get("fecha"),
                "tipo": d.get("tipo"),
                "titulo": d.get("titulo"),
                "duracion_min": d.get("duracion_min"),
                "distancia_km": d.get("distancia_km"),
                "zona_objetivo": d.get("zona_objetivo"),
                "completado": bool(d.get("completado")),
                "cancelado": bool(d.get("cancelado")),
            }
            for d in (weekly_plan.get("dias") or [])
            if isinstance(d, dict)
        ],
    }
    return hashlib.sha256(json.dumps(core, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _is_quality_session(day: Dict[str, Any]) -> bool:
    txt = f"{day.get('titulo') or ''} {day.get('zona_objetivo') or ''} {day.get('detalle') or ''}".lower()
    return any(tok in txt for tok in ("calidad", "interval", "tempo", "z3", "z4", "series", "umbral", "progresiv"))


def _is_modifiable_day(day: Dict[str, Any]) -> bool:
    if not isinstance(day, dict):
        return False
    if day.get("completado") or day.get("cancelado"):
        return False
    tipo = str(day.get("tipo") or "")
    if tipo in ("Descanso", "Carrera Objetivo"):
        return False
    return True


def _scale_day(day: Dict[str, Any], factor: float, require_rpe_only: bool) -> Dict[str, Any]:
    updated = copy.deepcopy(day)
    orig_dur = float(day.get("duracion_min") or 0.0)
    orig_dist = float(day.get("distancia_km") or 0.0)
    if orig_dur > 0:
        scaled_dur = int(orig_dur * factor) if factor > 1.0 else int(round(orig_dur * factor))
        updated["duracion_min"] = max(15, scaled_dur)
    if orig_dist > 0:
        updated["distancia_km"] = round(max(1.0, orig_dist * factor), 1)
    if require_rpe_only:
        updated["zona_objetivo"] = "Esfuerzo suave (RPE 3-4/10)"
        updated["detalle"] = "Intensidad guiada por esfuerzo percibido (sin umbral de ritmo validado)."
    return updated


def _count_quality_sessions(dias: List[Dict[str, Any]]) -> int:
    return sum(1 for d in dias if _is_modifiable_day(d) and _is_quality_session(d))


def build_adaptive_proposal(
    weekly_plan: Dict[str, Any],
    decision: AdaptiveDecision,
    context_v1: Optional[Dict[str, Any]] = None,
    *,
    athlete_id: str = "aaron",
    created_at: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Pure builder that produces a traceable weekly proposal from an immutable snapshot
    of weekly_plan and an AdaptiveDecision. Never mutates weekly_plan in place.
    """
    aid = str(athlete_id or "aaron").strip() or "aaron"
    original_snapshot = copy.deepcopy(weekly_plan)
    week_start = str(original_snapshot.get("semana_inicio") or decision.reference_date)[:10]
    original_plan_hash = compute_plan_hash(original_snapshot)
    src_hash = compute_source_data_hash(context_v1, decision)

    idempotency_key = hashlib.sha256(
        json.dumps(
            {
                "athlete_id": aid,
                "week_start": week_start,
                "source_data_hash": src_hash,
                "original_plan_hash": original_plan_hash,
                "rules_version": decision.rules_version,
                "triggered_rule_id": decision.triggered_rule_id,
                "allowed_action": decision.allowed_action,
            },
            sort_keys=True,
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()
    proposal_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"aaronfit:adaptive:{idempotency_key}"))
    now_iso = created_at or datetime.now(timezone.utc).isoformat()

    action = decision.allowed_action
    bounds = decision.bounds
    limitations = list(decision.limitations or [])

    # 1. Abstention -> no modified plan
    if decision.abstained or action == "ABSTAIN_INSUFFICIENT_DATA":
        return {
            "proposal_uuid": proposal_uuid,
            "idempotency_key": idempotency_key,
            "athlete_id": aid,
            "week_start": week_start,
            "created_at": now_iso,
            "rules_version": decision.rules_version,
            "source_data_hash": src_hash,
            "original_plan_hash": original_plan_hash,
            "original_plan": original_snapshot,
            "proposed_plan": None,
            "diffs": [],
            "decision": decision.to_dict(),
            "triggered_rule_id": decision.triggered_rule_id,
            "evidences": list(decision.evidences),
            "limitations": limitations,
            "confidence_level": decision.confidence,
            "volume_delta_pct": 0.0,
            "applicable": False,
            "status": "proposed",
        }

    proposed_plan = copy.deepcopy(original_snapshot)
    dias = proposed_plan.get("dias") or []
    diffs: List[Dict[str, Any]] = []

    if action == "HOLD_PLAN":
        return {
            "proposal_uuid": proposal_uuid,
            "idempotency_key": idempotency_key,
            "athlete_id": aid,
            "week_start": week_start,
            "created_at": now_iso,
            "rules_version": decision.rules_version,
            "source_data_hash": src_hash,
            "original_plan_hash": original_plan_hash,
            "original_plan": original_snapshot,
            "proposed_plan": proposed_plan,
            "diffs": [],
            "decision": decision.to_dict(),
            "triggered_rule_id": decision.triggered_rule_id,
            "evidences": list(decision.evidences),
            "limitations": limitations,
            "confidence_level": decision.confidence,
            "volume_delta_pct": 0.0,
            "applicable": False,
            "status": "proposed",
        }

    # Clamp requested volume delta strictly inside decision.bounds and global ceiling
    req_delta = float(decision.recommended_volume_delta_pct or 0.0)
    clamped_delta = max(bounds.min_volume_delta_pct, min(bounds.max_volume_delta_pct, req_delta))
    if clamped_delta > MAX_WEEKLY_VOLUME_INCREASE_PCT:
        clamped_delta = MAX_WEEKLY_VOLUME_INCREASE_PCT

    eligible_cardio_indices = [
        idx for idx, d in enumerate(dias)
        if _is_modifiable_day(d) and str(d.get("tipo") or "") in ("Carrera", "Ciclismo")
    ]

    if action == "INCREASE_VOLUME_MODERATE":
        factor = 1.0 + (clamped_delta / 100.0)
        for idx in eligible_cardio_indices:
            before = copy.deepcopy(dias[idx])
            after = _scale_day(before, factor, bounds.require_rpe_only)
            if not bounds.allow_high_intensity and _is_quality_session(after):
                after["titulo"] = f"Rodaje Aeróbico Controlado ({after.get('distancia_km')} km)" if after.get("distancia_km") else "Rodaje Aeróbico Controlado"
                after["zona_objetivo"] = "Esfuerzo suave (RPE 3-4/10)" if bounds.require_rpe_only else "Z2 Base"
                after["detalle"] = "Sesión ajustada sin alta intensidad según límites de seguridad."
            if after != before:
                dias[idx] = after
                diffs.append({
                    "fecha": before.get("fecha"),
                    "dia": before.get("dia"),
                    "change_type": "volume_increase",
                    "before": {"titulo": before.get("titulo"), "duracion_min": before.get("duracion_min"), "distancia_km": before.get("distancia_km"), "zona_objetivo": before.get("zona_objetivo")},
                    "after": {"titulo": after.get("titulo"), "duracion_min": after.get("duracion_min"), "distancia_km": after.get("distancia_km"), "zona_objetivo": after.get("zona_objetivo")},
                    "reason": decision.reasons[0] if decision.reasons else "Progresión moderada autorizada.",
                })

    elif action == "REDUCE_VOLUME":
        factor = max(0.5, 1.0 + (clamped_delta / 100.0))
        for idx in eligible_cardio_indices:
            before = copy.deepcopy(dias[idx])
            after = _scale_day(before, factor, bounds.require_rpe_only)
            if not bounds.allow_high_intensity and _is_quality_session(after):
                after["titulo"] = f"Rodaje Aeróbico Suave ({after.get('distancia_km')} km)" if after.get("distancia_km") else "Rodaje Aeróbico Suave"
                after["zona_objetivo"] = "Esfuerzo suave (RPE 3-4/10)" if bounds.require_rpe_only else "Z2 Base"
                after["detalle"] = "Sesión suavizada durante descarga estratégica."
            if after != before:
                dias[idx] = after
                diffs.append({
                    "fecha": before.get("fecha"),
                    "dia": before.get("dia"),
                    "change_type": "volume_reduction",
                    "before": {"titulo": before.get("titulo"), "duracion_min": before.get("duracion_min"), "distancia_km": before.get("distancia_km"), "zona_objetivo": before.get("zona_objetivo")},
                    "after": {"titulo": after.get("titulo"), "duracion_min": after.get("duracion_min"), "distancia_km": after.get("distancia_km"), "zona_objetivo": after.get("zona_objetivo")},
                    "reason": decision.reasons[0] if decision.reasons else "Reducción de volumen.",
                })

    elif action in ("REDUCE_INTENSITY", "SWAP_HARD_TO_EASY"):
        hard_indices = [idx for idx in eligible_cardio_indices if _is_quality_session(dias[idx])]
        target_indices = hard_indices if hard_indices else eligible_cardio_indices[:1]
        for idx in target_indices:
            before = copy.deepcopy(dias[idx])
            after = _scale_day(before, 0.85 if action == "SWAP_HARD_TO_EASY" else 0.9, bounds.require_rpe_only)
            after["titulo"] = f"Rodaje Suave Regenerativo ({after.get('distancia_km')} km)"
            after["zona_objetivo"] = "Esfuerzo suave (RPE 3-4/10)" if bounds.require_rpe_only else "Z1-Z2 Aeróbico Suave"
            after["detalle"] = "Sustitución de sesión exigente por trabajo aeróbico suave."
            dias[idx] = after
            diffs.append({
                "fecha": before.get("fecha"),
                "dia": before.get("dia"),
                "change_type": "intensity_reduction",
                "before": {"titulo": before.get("titulo"), "duracion_min": before.get("duracion_min"), "distancia_km": before.get("distancia_km"), "zona_objetivo": before.get("zona_objetivo")},
                "after": {"titulo": after.get("titulo"), "duracion_min": after.get("duracion_min"), "distancia_km": after.get("distancia_km"), "zona_objetivo": after.get("zona_objetivo")},
                "reason": decision.reasons[0] if decision.reasons else "Reducción de intensidad.",
            })

    elif action == "RECOMMEND_REST":
        rest_targets = [idx for idx in eligible_cardio_indices if _is_quality_session(dias[idx])] or eligible_cardio_indices[:1]
        if rest_targets:
            idx = rest_targets[0]
            before = copy.deepcopy(dias[idx])
            after = copy.deepcopy(before)
            after["tipo"] = "Descanso"
            after["titulo"] = "Descanso / Recuperación Adaptativa"
            after["detalle"] = "Sesión sustituida por descanso ante señales convergentes de sobrecarga."
            after["duracion_min"] = 0
            after["distancia_km"] = 0.0
            after["zona_objetivo"] = "Recuperación"
            after.pop("phases", None)
            dias[idx] = after
            diffs.append({
                "fecha": before.get("fecha"),
                "dia": before.get("dia"),
                "change_type": "rest_substitution",
                "before": {"titulo": before.get("titulo"), "duracion_min": before.get("duracion_min"), "distancia_km": before.get("distancia_km"), "zona_objetivo": before.get("zona_objetivo")},
                "after": {"titulo": after.get("titulo"), "duracion_min": 0, "distancia_km": 0.0, "zona_objetivo": "Recuperación"},
                "reason": decision.reasons[0] if decision.reasons else "Descanso recomendado.",
            })

    # Enforce max_quality_sessions_per_week bound
    if _count_quality_sessions(dias) > bounds.max_quality_sessions_per_week:
        excess = _count_quality_sessions(dias) - bounds.max_quality_sessions_per_week
        for idx in reversed(eligible_cardio_indices):
            if excess <= 0:
                break
            if _is_quality_session(dias[idx]):
                before = copy.deepcopy(dias[idx])
                after = _scale_day(before, 0.9, bounds.require_rpe_only)
                after["titulo"] = f"Rodaje Aeróbico Controlado ({after.get('distancia_km')} km)"
                after["zona_objetivo"] = "Esfuerzo suave (RPE 3-4/10)" if bounds.require_rpe_only else "Z2 Base"
                after["detalle"] = "Ajustado para respetar el límite semanal de sesiones de calidad."
                dias[idx] = after
                diffs.append({
                    "fecha": before.get("fecha"),
                    "dia": before.get("dia"),
                    "change_type": "quality_cap",
                    "before": {"titulo": before.get("titulo"), "zona_objetivo": before.get("zona_objetivo")},
                    "after": {"titulo": after.get("titulo"), "zona_objetivo": after.get("zona_objetivo")},
                    "reason": f"Límite máximo de calidad ({bounds.max_quality_sessions_per_week}/sem).",
                })
                excess -= 1

    orig_cardio_dur = sum(
        float(d.get("duracion_min") or 0)
        for d in (original_snapshot.get("dias") or [])
        if _is_modifiable_day(d) and str(d.get("tipo") or "") in ("Carrera", "Ciclismo")
    )
    prop_cardio_dur = sum(
        float(d.get("duracion_min") or 0)
        for d in dias
        if _is_modifiable_day(d) and str(d.get("tipo") or "") in ("Carrera", "Ciclismo")
    )
    real_vol_delta = round(((prop_cardio_dur - orig_cardio_dur) / orig_cardio_dur) * 100.0, 1) if orig_cardio_dur > 0 else 0.0

    applicable = len(diffs) > 0
    if not applicable:
        limitations.append("No hay sesiones pendientes modificables en la semana actual para aplicar esta acción.")

    return {
        "proposal_uuid": proposal_uuid,
        "idempotency_key": idempotency_key,
        "athlete_id": aid,
        "week_start": week_start,
        "created_at": now_iso,
        "rules_version": decision.rules_version,
        "source_data_hash": src_hash,
        "original_plan_hash": original_plan_hash,
        "original_plan": original_snapshot,
        "proposed_plan": proposed_plan,
        "diffs": diffs,
        "decision": decision.to_dict(),
        "triggered_rule_id": decision.triggered_rule_id,
        "evidences": list(decision.evidences),
        "limitations": limitations,
        "confidence_level": decision.confidence,
        "volume_delta_pct": real_vol_delta,
        "applicable": applicable,
        "status": "proposed",
    }


_WORKOUT_PAYLOAD_KEYS = (
    "tipo",
    "titulo",
    "detalle",
    "opcional",
    "duracion_min",
    "distancia_km",
    "zona_objetivo",
    "workout_steps",
    "garmin_workout",
    "fuerza_ejercicios",
    "cancelado",
)


def reschedule_weekly_plan(
    plan: Dict[str, Any],
    source_date: str,
    action: str = "move",
    target_date: Optional[str] = None,
    *,
    today_str: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Runna-style deterministic calendar rescheduler:
      - action='move': moves a pending workout to target_date (swapping if target has a workout,
        or placing Descanso on source_date) while enforcing NO back-to-back quality sessions and
        protecting past/completed sessions and Taper phases.
      - action='skip': marks source_date as cancelled and, outside Taper/Descarga, safely redistributes
        up to +15% (max +2.5 km) onto one future non-adjacent easy/moderate running day if available.
    """
    if not isinstance(plan, dict) or not isinstance(plan.get("dias"), list):
        raise ValueError("Plan semanal inválido o sin días.")

    src_d = str(source_date or "")[:10]
    act = str(action or "move").strip().lower()
    if act not in ("move", "skip"):
        raise ValueError("Acción de reprogramación no válida (usa 'move' o 'skip').")

    updated = copy.deepcopy(plan)
    dias = updated["dias"]
    idx_by_date = {str(d.get("fecha") or "")[:10]: i for i, d in enumerate(dias) if isinstance(d, dict)}
    if src_d not in idx_by_date:
        raise ValueError(f"La fecha origen {src_d} no pertenece al plan semanal actual.")

    src_idx = idx_by_date[src_d]
    src_day = dias[src_idx]
    if src_day.get("completado"):
        raise ValueError("No se puede reprogramar una sesión ya completada.")
    if str(src_day.get("tipo") or "") == "Descanso":
        raise ValueError("No hay sesión activa que reprogramar en un día de descanso.")
    if today_str and src_d < today_str[:10]:
        raise ValueError("No se puede reprogramar una fecha pasada.")

    plan_phase = str(updated.get("plan_type") or "").strip().lower()
    is_taper_or_deload = any(k in plan_phase for k in ("taper", "descarga", "recuperaci"))

    def _active_quality_at(pos: int) -> bool:
        if pos < 0 or pos >= len(dias):
            return False
        day = dias[pos]
        if day.get("cancelado") or str(day.get("tipo") or "") == "Descanso":
            return False
        return _is_quality_session(day)

    summary: Dict[str, Any] = {"action": act, "source_date": src_d, "target_date": None, "redistributed_to": None}

    if act == "move":
        tgt_d = str(target_date or "")[:10]
        if not tgt_d or tgt_d not in idx_by_date:
            raise ValueError("Debes indicar una fecha destino válida dentro de la semana actual.")
        if tgt_d == src_d:
            raise ValueError("La fecha destino debe ser distinta de la fecha origen.")
        if today_str and tgt_d < today_str[:10]:
            raise ValueError("No se puede mover una sesión a una fecha pasada.")

        tgt_idx = idx_by_date[tgt_d]
        tgt_day = dias[tgt_idx]
        if tgt_day.get("completado"):
            raise ValueError("No se puede mover a un día ya completado.")

        if is_taper_or_deload and _is_quality_session(src_day) and tgt_idx >= len(dias) - 1:
            raise ValueError("En fase de Taper/Descarga no se puede mover una sesión de calidad al último día previo a la competición.")

        src_payload = {k: copy.deepcopy(src_day[k]) for k in _WORKOUT_PAYLOAD_KEYS if k in src_day}
        tgt_payload = {k: copy.deepcopy(tgt_day[k]) for k in _WORKOUT_PAYLOAD_KEYS if k in tgt_day}

        # Apply swap (target gets source workout; source gets target workout or Descanso if target was cancelled)
        for k in _WORKOUT_PAYLOAD_KEYS:
            if k in src_payload:
                tgt_day[k] = src_payload[k]
            else:
                tgt_day.pop(k, None)
        tgt_day["cancelado"] = False

        if tgt_payload.get("tipo") and tgt_payload.get("tipo") != "Descanso" and not tgt_payload.get("cancelado"):
            for k in _WORKOUT_PAYLOAD_KEYS:
                if k in tgt_payload:
                    src_day[k] = tgt_payload[k]
                else:
                    src_day.pop(k, None)
            src_day["cancelado"] = False
        else:
            src_day["tipo"] = "Descanso"
            src_day["titulo"] = "Descanso (Reprogramado)"
            src_day["detalle"] = f"Sesión movida al {tgt_d}."
            src_day["duracion_min"] = 0
            src_day["distancia_km"] = 0.0
            src_day["zona_objetivo"] = "Z1"
            src_day["cancelado"] = False
            for extra_k in ("workout_steps", "garmin_workout", "fuerza_ejercicios"):
                src_day.pop(extra_k, None)

        # Enforce NO back-to-back quality sessions after move/swap
        for check_idx in (tgt_idx, src_idx):
            if _active_quality_at(check_idx) and (_active_quality_at(check_idx - 1) or _active_quality_at(check_idx + 1)):
                raise ValueError("No se pueden encadenar dos sesiones de alta intensidad en días consecutivos.")

        tgt_day["rescheduled_note"] = f"Movido desde {src_d}"
        summary["target_date"] = tgt_d
        return {"plan": updated, "summary": summary}

    # action == "skip"
    skipped_km = float(src_day.get("distancia_km") or 0.0)
    skipped_min = float(src_day.get("duracion_min") or 0.0)
    skipped_sport = str(src_day.get("tipo") or "")
    src_day["cancelado"] = True
    src_day["rescheduled_note"] = "Sesión saltada por el atleta"

    if not is_taper_or_deload and skipped_sport == "Carrera" and skipped_km > 0:
        # Find best future pending easy/moderate running day to absorb up to +15% (max +2.5 km)
        for idx in range(src_idx + 1, len(dias)):
            cand = dias[idx]
            cand_d = str(cand.get("fecha") or "")[:10]
            if today_str and cand_d < today_str[:10]:
                continue
            if cand.get("completado") or cand.get("cancelado"):
                continue
            if str(cand.get("tipo") or "") != "Carrera":
                continue
            if _is_quality_session(cand):
                continue
            cur_km = float(cand.get("distancia_km") or 0.0)
            cur_min = float(cand.get("duracion_min") or 0.0)
            if cur_km <= 0:
                continue
            add_km = round(min(2.5, cur_km * 0.15, skipped_km * 0.5), 1)
            add_min = int(round(min(12.0, cur_min * 0.15, skipped_min * 0.5))) if cur_min > 0 else 0
            if add_km > 0:
                cand["distancia_km"] = round(cur_km + add_km, 1)
                if add_min > 0:
                    cand["duracion_min"] = int(cur_min + add_min)
                cand["rescheduled_note"] = f"+{add_km} km compensando sesión saltada del {src_d}"
                summary["redistributed_to"] = cand_d
                summary["redistributed_km"] = add_km
                break

    return {"plan": updated, "summary": summary}
