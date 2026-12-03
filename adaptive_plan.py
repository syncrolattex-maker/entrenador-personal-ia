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
