"""
adaptive_coach.py — AaronFit 2.0 Subphase 6.3: Gemini Adaptive Explanation Layer.
Explains deterministic adaptive proposals (from adaptive_rules + adaptive_plan + adaptive_history)
and contextualizes them with athlete goals and memory.
Gemini NEVER has authority to modify decisions, bounds, percentages, sessions, or proposals.
"""
import hashlib
import json
import os
import re
import time
from typing import Any, Dict, List, Literal, Optional, Set
from pydantic import BaseModel, Field

import ai_coach
import database
import perf_monitor

try:
    from google import genai
    from google.genai import types
    HAS_GENAI = True
except ImportError:
    genai = None  # type: ignore
    types = None  # type: ignore
    HAS_GENAI = False


EXPLANATION_SCHEMA_VERSION = "adaptive_explanation_v1"
_EXPLANATION_CACHE: Dict[str, Dict[str, Any]] = {}


def invalidate_explanation_cache() -> None:
    """Clears the in-memory adaptive explanation cache."""
    _EXPLANATION_CACHE.clear()


class AdaptiveExplanationResponse(BaseModel):
    proposal_id: str = Field(..., description="UUID exacto de la propuesta explicada.")
    source_data_hash: str = Field(..., description="Hash de contexto exacto de la propuesta.")
    rules_version: str = Field(..., description="Versión exacta del motor de reglas.")
    summary: str = Field(..., description="Resumen claro y conciso de la propuesta adaptativa.")
    decision_explanation: str = Field(..., description="Explicación de qué regla se activó y por qué.")
    evidence_interpretation: str = Field(..., description="Interpretación de las evidencias disponibles sin inventar métricas.")
    changes_explanation: List[str] = Field(default_factory=list, description="Explicación de los cambios por sesión dentro de los límites.")
    expected_benefits: List[str] = Field(default_factory=list, description="Beneficios potenciales expresados como posibilidades, no garantías.")
    potential_tradeoffs: List[str] = Field(default_factory=list, description="Posibles compromisos o riesgos de la decisión.")
    limitations: List[str] = Field(default_factory=list, description="Limitaciones reales de los datos o de la propuesta.")
    confidence: Literal["alta", "media", "baja"] = Field(..., description="Nivel de confianza idéntico al del motor determinista.")
    alternatives: List[str] = Field(default_factory=list, description="Alternativas descriptivas compatibles con los ActionBounds vigentes.")
    source_mode: Literal[
        "gemini_live",
        "deterministic_fallback_on_error",
        "deterministic_preview",
    ] = Field(..., description="Origen real de la explicación.")


def _extract_allowed_numbers(
    proposal: Dict[str, Any],
    context_v1: Optional[Dict[str, Any]],
) -> Set[float]:
    """Collects numeric values explicitly present in proposal, decision, evidences, diffs, and context."""
    allowed: Set[float] = set()
    num_re = re.compile(r"[-+]?\d+(?:\.\d+)?")

    def _scan(obj: Any) -> None:
        if isinstance(obj, bool):
            return
        if isinstance(obj, (int, float)):
            val = float(obj)
            allowed.add(val)
            allowed.add(abs(val))
        elif isinstance(obj, str):
            for m in num_re.findall(obj):
                try:
                    val = float(m)
                    allowed.add(val)
                    allowed.add(abs(val))
                except ValueError:
                    pass
        elif isinstance(obj, dict):
            for v in obj.values():
                _scan(v)
        elif isinstance(obj, list):
            for x in obj:
                _scan(x)

    _scan(proposal.get("decision"))
    _scan(proposal.get("evidences"))
    _scan(proposal.get("limitations"))
    _scan(proposal.get("diffs"))
    _scan(proposal.get("volume_delta_pct"))
    if isinstance(context_v1, dict):
        _scan(context_v1.get("carga_y_recuperacion"))
        _scan(context_v1.get("eficiencia_aerobica"))
        _scan(context_v1.get("sueno_y_bienestar"))
        _scan(context_v1.get("ultimas_6_semanas"))
        _scan(context_v1.get("comparacion_6_semanas_anteriores"))
        _scan(context_v1.get("perfil_y_objetivos"))
    return allowed


def _is_preventive_deload(proposal: Dict[str, Any]) -> bool:
    rule_id = str(proposal.get("triggered_rule_id") or "")
    if rule_id != "R4_DELOAD_CYCLE":
        return False
    evs = " ".join(str(x) for x in (proposal.get("evidences") or [])).lower()
    lims = " ".join(str(x) for x in (proposal.get("limitations") or [])).lower()
    return "preventiva" in evs or "preventiva" in lims


def _interpret_evidences(
    proposal: Dict[str, Any],
    context_v1: Optional[Dict[str, Any]],
) -> str:
    """Interprets available deterministic evidences and context without inventing metrics."""
    evs = [str(e) for e in (proposal.get("evidences") or [])]
    if not evs:
        return "No hay evidencias numéricas detalladas en la decisión; se mantienen las cautelas de datos."
    decision = proposal.get("decision") or {}
    rule_id = str(proposal.get("triggered_rule_id") or decision.get("triggered_rule_id") or "")
    sq = decision.get("signal_quality") or {}
    load = (context_v1 or {}).get("carga_y_recuperacion") or {}
    ctl = load.get("ctl")
    atl = load.get("atl")
    tsb = load.get("tsb")

    parts: List[str] = []
    if ctl is not None and atl is not None and tsb is not None:
        rel = "por encima de la crónica (ATL > CTL)" if float(atl) > float(ctl) else "igual o por debajo de la crónica (ATL <= CTL)"
        parts.append(f"La carga aguda (ATL={atl}) está {rel} respecto a la crónica (CTL={ctl}), con balance TSB={tsb}.")
    if rule_id == "R4_DELOAD_CYCLE":
        if _is_preventive_deload(proposal):
            parts.append("La descarga se interpreta como preventiva por acumulación de semanas crecientes, sin señales convergentes de fatiga aguda.")
        else:
            parts.append("La descarga responde a semanas de carga creciente acompañadas de carga aguda elevada o readiness desfavorable.")
    elif rule_id in ("R2_ACUTE_OVERLOAD", "R3_FATIGUE_CAUTION"):
        parts.append("Las señales de carga y recuperación apuntan a fatiga acumulada o necesidad de reducir exigencia.")
    elif rule_id == "R0_DATA_GATE":
        parts.append("La calidad de carga o actividad registrada es insuficiente para concluir tendencias fiables.")
    elif rule_id == "R7_RACE_TAPER":
        parts.append("La proximidad de la competición objetivo activa una fase de afinamiento o recuperación post-prueba ajustada a distancia y balance TSB.")
    elif rule_id == "R5_CONTROLLED_PROGRESSION":
        parts.append("La decisión evalúa asimilación de carga, continuidad, bienestar y alineación con los objetivos semanales antes de autorizar cualquier incremento.")

    if decision.get("conflict_resolution"):
        parts.append(str(decision["conflict_resolution"]))

    if sq:
        unavailable = [k for k in ("sleep", "hrv", "wellness", "threshold_pace") if sq.get(k) == "unavailable"]
        if unavailable:
            parts.append(f"Señales no disponibles ({', '.join(unavailable)}): no se asumen como favorables.")

    parts.append("Evidencias base: " + " | ".join(evs))
    return " ".join(parts)


def _deterministic_explanation(
    proposal: Dict[str, Any],
    *,
    mode: Literal["deterministic_fallback_on_error", "deterministic_preview"],
    goals: Optional[List[Dict[str, Any]]] = None,
    memory: Optional[Dict[str, Any]] = None,
    context_v1: Optional[Dict[str, Any]] = None,
    fallback_reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Generates a strictly grounded deterministic explanation preserving all engine invariants."""
    p_uuid = str(proposal.get("proposal_uuid") or "")
    src_hash = str(proposal.get("source_data_hash") or "")
    rules_ver = str(proposal.get("rules_version") or "adaptive_rules_v1")
    decision = proposal.get("decision") or {}
    rule_id = str(proposal.get("triggered_rule_id") or decision.get("triggered_rule_id") or "")
    action = str(decision.get("allowed_action") or "HOLD_PLAN")
    abstained = bool(decision.get("abstained"))
    bounds = decision.get("bounds") or {}
    conf = str(proposal.get("confidence_level") or decision.get("confidence") or "baja")
    if conf not in ("alta", "media", "baja"):
        conf = "baja"
    vol_delta = float(proposal.get("volume_delta_pct") or 0.0)
    evs = [str(e) for e in (proposal.get("evidences") or [])]
    lims = [str(l) for l in (proposal.get("limitations") or [])]
    diffs = proposal.get("diffs") or []
    status = str(proposal.get("status") or "proposed")
    is_preventive = _is_preventive_deload(proposal)

    goal_note = ""
    active_goals = goals or (proposal.get("original_plan") or {}).get("goals") or []
    if active_goals and isinstance(active_goals, list):
        g0 = active_goals[0]
        if isinstance(g0, dict) and g0.get("nombre"):
            goal_note = f" En el contexto del objetivo '{g0.get('nombre')}'."

    stale_prefix = ""
    if status in ("invalid", "expired"):
        stale_prefix = f"[Propuesta obsoleta: estado '{status}'] "
        lims.append(f"Esta propuesta está marcada como '{status}' porque el plan o los datos de origen cambiaron.")

    if abstained or action == "ABSTAIN_INSUFFICIENT_DATA":
        summary = (
            f"{stale_prefix}El motor adaptativo ({rule_id}) se abstiene de proponer cambios automáticos "
            f"por datos insuficientes o señal de precaución.{goal_note}"
        )
        dec_exp = (
            str(decision.get("abstention_reason") or "Abstención activada por la regla de seguridad.")
            + " No se genera ni modifica ninguna sesión de entrenamiento."
        )
        changes_exp = ["Sin cambios propuestos: el plan semanal permanece intacto."]
        benefits = ["Objetivo esperado: evitar ajustes automáticos hasta contar con datos suficientes o valoración del deportista."]
        tradeoffs = ["Requiere esperar a nueva información o valoración del deportista antes de ajustar la semana."]
        alts = ["Mantener observación y registrar evolución antes de decidir ajustes."]
    elif action == "HOLD_PLAN":
        summary = (
            f"{stale_prefix}Se recomienda mantener el plan semanal actual (HOLD_PLAN, variación {vol_delta:+.1f}%) "
            f"bajo la regla {rule_id}.{goal_note}"
        )
        dec_exp = (
            f"La regla {rule_id} mantiene la estructura vigente sin aumentar volumen ({vol_delta:+.1f}%) "
            f"con límites [{bounds.get('min_volume_delta_pct', 0)}%, {bounds.get('max_volume_delta_pct', 0)}%]."
        )
        changes_exp = ["Sin modificaciones en las sesiones pendientes de la semana."]
        benefits = ["Objetivo esperado: conservar la estructura semanal planificada sin añadir carga adicional; su efecto se verificará en registros posteriores."]
        tradeoffs = ["No introduce progresión adicional de volumen esta semana."]
        alts = ["Conservar las sesiones tal como están o ajustar solo el esfuerzo percibido si aparece fatiga."]
    elif action == "INCREASE_VOLUME_MODERATE":
        summary = (
            f"{stale_prefix}Progresión moderada aprobada ({vol_delta:+.1f}%) bajo {rule_id}, "
            f"siempre dentro del techo máximo (+10%).{goal_note}"
        )
        dec_exp = (
            f"La regla {rule_id} autoriza un incremento controlado de volumen ({vol_delta:+.1f}%) "
            f"respetando los límites [{bounds.get('min_volume_delta_pct', 0)}%, {bounds.get('max_volume_delta_pct', 10)}%]."
        )
        changes_exp = [
            f"{d.get('dia')} ({d.get('fecha')}): {d.get('before', {}).get('titulo')} -> {d.get('after', {}).get('titulo')} "
            f"({d.get('before', {}).get('duracion_min')} min, {d.get('before', {}).get('distancia_km')} km -> "
            f"{d.get('after', {}).get('duracion_min')} min, {d.get('after', {}).get('distancia_km')} km; "
            f"zona {d.get('after', {}).get('zona_objetivo')})."
            for d in diffs
        ] or ["Incremento moderado repartido en sesiones cardiovasculares pendientes."]
        benefits = ["Objetivo esperado: aplicar una progresión gradual de volumen dentro del límite del +10%, sujeto a verificación en sesiones posteriores."]
        tradeoffs = ["Un aumento de volumen exige vigilar la recuperación entre sesiones."]
        alts = ["Si notas fatiga puntual, puedes mantener la duración original dentro del límite mínimo (+0%)."]
    elif action == "REDUCE_VOLUME":
        deload_kind = (
            "descarga preventiva por tendencia de carga acumulada (sin fatiga aguda demostrada)"
            if is_preventive
            else "reducción de volumen por fatiga demostrada o señales convergentes de carga"
        )
        summary = (
            f"{stale_prefix}Propuesta de {deload_kind} ({vol_delta:+.1f}%) bajo {rule_id}.{goal_note}"
        )
        dec_exp = (
            f"La regla {rule_id} plantea una {deload_kind}, "
            f"aplicando {vol_delta:+.1f}% dentro del rango [{bounds.get('min_volume_delta_pct', -30)}%, {bounds.get('max_volume_delta_pct', 0)}%]."
        )
        changes_exp = [
            f"{d.get('dia')} ({d.get('fecha')}): {d.get('before', {}).get('titulo')} -> {d.get('after', {}).get('titulo')} "
            f"({d.get('before', {}).get('duracion_min')} min, {d.get('before', {}).get('distancia_km')} km -> "
            f"{d.get('after', {}).get('duracion_min')} min, {d.get('after', {}).get('distancia_km')} km; "
            f"zona {d.get('after', {}).get('zona_objetivo')})."
            for d in diffs
        ] or ["Reducción moderada de duración en sesiones cardiovasculares pendientes."]
        benefits = [
            "Objetivo esperado: reducir de forma temporal el volumen semanal planificado; no acredita adaptaciones fisiológicas sin datos posteriores que lo confirmen."
        ]
        tradeoffs = ["Menor volumen semanal temporalmente respecto al plan base."]
        alts = [
            f"Mantener la reducción dentro del rango [{bounds.get('min_volume_delta_pct', -30)}%, {bounds.get('max_volume_delta_pct', -10)}%] "
            "priorizando rodajes suaves en Z2."
        ]
    else:
        summary = (
            f"{stale_prefix}Ajuste protector ({action}, {vol_delta:+.1f}%) bajo {rule_id} sin alta intensidad.{goal_note}"
        )
        dec_exp = (
            f"La regla {rule_id} ejecuta {action} limitando el máximo de sesiones de calidad a "
            f"{bounds.get('max_quality_sessions_per_week', 0)}."
        )
        changes_exp = [
            f"{d.get('dia')} ({d.get('fecha')}): {d.get('before', {}).get('titulo')} -> {d.get('after', {}).get('titulo')} "
            f"({d.get('before', {}).get('zona_objetivo')} -> {d.get('after', {}).get('zona_objetivo')})."
            for d in diffs
        ] or ["Suavizado de sesiones exigentes manteniendo trabajo aeróbico controlado."]
        benefits = ["Objetivo esperado: disminuir la exigencia planificada según las señales actuales, quedando su efecto sujeto a seguimiento posterior."]
        tradeoffs = ["Se posponen estímulos de alta intensidad hasta recuperar estabilidad."]
        alts = ["Priorizar sesiones aeróbicas suaves por sensaciones (RPE 3-4/10) o descanso según evolución."]

    ev_interp = _interpret_evidences(proposal, context_v1)
    if fallback_reason:
        lims.append(f"Explicación determinista de respaldo ({fallback_reason}).")

    validated = AdaptiveExplanationResponse(
        proposal_id=p_uuid,
        source_data_hash=src_hash,
        rules_version=rules_ver,
        summary=summary,
        decision_explanation=dec_exp,
        evidence_interpretation=ev_interp,
        changes_explanation=changes_exp,
        expected_benefits=benefits,
        potential_tradeoffs=tradeoffs,
        limitations=lims,
        confidence=conf,  # type: ignore[arg-type]
        alternatives=alts,
        source_mode=mode,
    ).model_dump()
    validated["schema_version"] = EXPLANATION_SCHEMA_VERSION
    validated["proposal_status"] = status
    if status in ("invalid", "expired"):
        validated["stale_warning"] = f"Propuesta en estado '{status}': no vigente para aplicación."
    return validated


def _validate_gemini_explanation(
    parsed: Dict[str, Any],
    proposal: Dict[str, Any],
    context_v1: Optional[Dict[str, Any]],
) -> AdaptiveExplanationResponse:
    """
    Strictly validates a Gemini explanation against deterministic proposal invariants.
    Raises ValueError if Gemini altered IDs, hashes, rules_version, confidence, bounds,
    invented percentages/metrics, or contradicted abstention/preventive-deload semantics.
    """
    p_uuid = str(proposal.get("proposal_uuid") or "")
    src_hash = str(proposal.get("source_data_hash") or "")
    rules_ver = str(proposal.get("rules_version") or "")
    decision = proposal.get("decision") or {}
    bounds = decision.get("bounds") or {}
    conf = str(proposal.get("confidence_level") or decision.get("confidence") or "baja")

    # Force/verify identity & authority fields
    if str(parsed.get("proposal_id") or "") != p_uuid:
        raise ValueError("proposal_id mismatch in Gemini response")
    if str(parsed.get("source_data_hash") or "") != src_hash:
        raise ValueError("source_data_hash mismatch in Gemini response")
    if str(parsed.get("rules_version") or "") != rules_ver:
        raise ValueError("rules_version mismatch in Gemini response")
    if str(parsed.get("confidence") or "") != conf:
        raise ValueError("Gemini attempted to alter deterministic confidence level")

    # Ensure source_mode is gemini_live before Pydantic validation
    parsed_copy = dict(parsed)
    parsed_copy["source_mode"] = "gemini_live"
    model = AdaptiveExplanationResponse(**parsed_copy)

    if not model.summary.strip() or not model.decision_explanation.strip() or not model.evidence_interpretation.strip():
        raise ValueError("Empty required explanation fields")

    full_text = " ".join([
        model.summary,
        model.decision_explanation,
        model.evidence_interpretation,
        " ".join(model.changes_explanation),
        " ".join(model.expected_benefits),
        " ".join(model.potential_tradeoffs),
        " ".join(model.alternatives),
    ])
    full_lower = full_text.lower()

    # 1. Abstention cannot be turned into active workout prescription
    if decision.get("abstained") or decision.get("allowed_action") == "ABSTAIN_INSUFFICIENT_DATA":
        forbidden_rx = ("haz series", "añade una sesión", "incrementa el volumen", "corre 10 km", "realiza intervalos")
        if any(tok in full_lower for tok in forbidden_rx):
            raise ValueError("Gemini converted abstention into training prescription")

    # 2. High intensity forbidden when allow_high_intensity is False
    if not bounds.get("allow_high_intensity", True):
        alts_and_changes = (" ".join(model.alternatives) + " " + " ".join(model.changes_explanation)).lower()
        for tok in ("añade series", "haz series", "intervalos z4", "z5", "entrenamiento de alta intensidad"):
            if tok in alts_and_changes:
                raise ValueError("Gemini proposed high intensity despite allow_high_intensity=False")

    # 3. Guarantee phrasing & ungrounded physiological outcome claims check
    forbidden_physio_claims = (
        "garantiza",
        "asegura al 100%",
        "sin duda mejorará",
        "seguro que",
        "supercompensación",
        "previene lesiones",
        "prevención de lesiones",
        "evita lesiones",
        "reduce el riesgo de lesión",
        "reduce la sobrecarga",
        "mejora tu rendimiento",
        "mejorará tu rendimiento",
    )
    for text_item in list(model.expected_benefits) + [model.summary, model.decision_explanation]:
        t_low = text_item.lower()
        for tok in forbidden_physio_claims:
            if tok in t_low:
                raise ValueError(f"Gemini made ungrounded physiological or guarantee claim: '{tok}'")

    # 3b. Coherence between triggered_rule_id and explanation
    rule_id = str(proposal.get("triggered_rule_id") or decision.get("triggered_rule_id") or "")
    if rule_id and rule_id not in model.decision_explanation and rule_id not in model.summary:
        raise ValueError(f"Explanation does not reference triggered_rule_id '{rule_id}'")

    # 3c. Reject generic changes_explanation when concrete diffs exist
    diffs = proposal.get("diffs") or []
    if diffs:
        if len(model.changes_explanation) < len(diffs):
            raise ValueError("changes_explanation does not cover all session diffs")
        generic_phrases = ("ajuste registrado", "cambio aplicado", "sesión modificada", "modificación realizada")
        for ch in model.changes_explanation:
            ch_low = ch.lower()
            has_detail = any(tok in ch_low for tok in ("min", "km", "->", "z1", "z2", "z3", "z4", "rpe", "descanso", "rodaje", "tempo", "series"))
            if any(gp in ch_low for gp in generic_phrases) and not has_detail:
                raise ValueError(f"Generic changes_explanation rejected when concrete diff data exists: '{ch}'")

    # 3d. Reject invented physiological metrics not present in context/proposal
    ctx_json_low = json.dumps(context_v1 or {}, ensure_ascii=False).lower()
    for metric_tok in ("vo2max", "lactato", "ftp="):
        if metric_tok in full_lower and metric_tok.rstrip("=") not in ctx_json_low:
            raise ValueError(f"Gemini invented metric '{metric_tok}' absent from context")

    # 4. Preventive deload must not be misrepresented as proven acute fatigue
    if _is_preventive_deload(proposal):
        if "fatiga aguda demostrada" in full_lower or "sobrecarga aguda confirmada" in full_lower:
            raise ValueError("Gemini misrepresented preventive deload as demonstrated acute fatigue")

    # 5. Grounded percentage check: any explicit X% mentioned must match allowed grounded numbers
    allowed_nums = _extract_allowed_numbers(proposal, context_v1)
    pct_matches = re.findall(r"([-+]?\d+(?:\.\d+)?)\s*%", full_text)
    for m in pct_matches:
        val = float(m)
        if val not in allowed_nums and abs(val) not in allowed_nums:
            raise ValueError(f"Gemini cited ungrounded percentage: {m}%")

    # 6. No invented sessions/dates outside plan
    plan_dates = {
        str(d.get("fecha"))
        for d in ((proposal.get("original_plan") or {}).get("dias") or [])
        if isinstance(d, dict) and d.get("fecha")
    }
    cited_dates = re.findall(r"\b20\d{2}-\d{2}-\d{2}\b", full_text)
    ref_date = str(decision.get("reference_date") or "")
    for dt in cited_dates:
        if dt not in plan_dates and dt != ref_date:
            raise ValueError(f"Gemini cited unknown date outside plan/context: {dt}")

    return model


def explain_adaptive_proposal(
    proposal: Dict[str, Any],
    *,
    context_v1: Optional[Dict[str, Any]] = None,
    goals: Optional[List[Dict[str, Any]]] = None,
    memory: Optional[Dict[str, Any]] = None,
    use_gemini: bool = True,
    use_cache: bool = True,
    cache_ttl_sec: int = 1800,
) -> Dict[str, Any]:
    """
    Explains an adaptive weekly proposal using Gemini with strict authority validation
    and deterministic fallback. Never modifies the proposal, its status, or locked_weekly_plan.
    """
    p_uuid = str(proposal.get("proposal_uuid") or "")
    src_hash = str(proposal.get("source_data_hash") or "")
    rules_ver = str(proposal.get("rules_version") or "")
    status = str(proposal.get("status") or "proposed")
    if not p_uuid or not src_hash or not rules_ver:
        raise ValueError("La propuesta debe incluir proposal_uuid, source_data_hash y rules_version.")

    cache_key = hashlib.sha256(
        f"{p_uuid}|{src_hash}|{rules_ver}|{EXPLANATION_SCHEMA_VERSION}|{status}|{bool(use_gemini)}".encode("utf-8")
    ).hexdigest()
    db_cache_key = f"adaptive_expl_cache:{cache_key[:24]}"
    now = time.time()

    if use_cache:
        mem_entry = _EXPLANATION_CACHE.get(cache_key)
        if isinstance(mem_entry, dict) and now < float(mem_entry.get("expires_at") or 0) and isinstance(mem_entry.get("data"), dict):
            perf_monitor.mark_cache_hit(True)
            out = dict(mem_entry["data"])
            out["cache_hit"] = True
            return out
        try:
            raw_db = database.get_setting(db_cache_key)
            if raw_db:
                db_obj = json.loads(raw_db)
                if (
                    isinstance(db_obj, dict)
                    and db_obj.get("key") == cache_key
                    and now < float(db_obj.get("expires_at") or 0)
                    and isinstance(db_obj.get("data"), dict)
                ):
                    _EXPLANATION_CACHE[cache_key] = {"expires_at": float(db_obj["expires_at"]), "data": db_obj["data"]}
                    perf_monitor.mark_cache_hit(True)
                    out = dict(db_obj["data"])
                    out["cache_hit"] = True
                    return out
        except Exception:
            pass

    # Obsolete proposals or disabled Gemini -> deterministic preview without mutating status
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if status in ("invalid", "expired") or not use_gemini or not HAS_GENAI or not api_key:
        res = _deterministic_explanation(
            proposal,
            mode="deterministic_preview",
            goals=goals,
            memory=memory,
            context_v1=context_v1,
        )
        res["cache_hit"] = False
        if use_cache:
            if len(_EXPLANATION_CACHE) >= 32:
                _EXPLANATION_CACHE.clear()
            _EXPLANATION_CACHE[cache_key] = {"expires_at": now + cache_ttl_sec, "data": dict(res)}
        return res

    sanitized_payload = ai_coach.sanitize_snapshot_for_gemini({
        "proposal_id": p_uuid,
        "source_data_hash": src_hash,
        "rules_version": rules_ver,
        "decision": proposal.get("decision"),
        "volume_delta_pct": proposal.get("volume_delta_pct"),
        "evidences": proposal.get("evidences"),
        "limitations": proposal.get("limitations"),
        "confidence": proposal.get("confidence_level"),
        "original_plan": proposal.get("original_plan"),
        "proposed_plan": proposal.get("proposed_plan"),
        "diffs": proposal.get("diffs"),
        "goals": goals or (proposal.get("original_plan") or {}).get("goals") or [],
        "memory": memory or {},
    })

    system_instruction = (
        "Eres el módulo de explicación adaptativa de AaronFit 2.0.\n"
        "REGLAS ABSOLUTAS:\n"
        "1. NO puedes modificar allowed_action, bounds, volume_delta_pct, sesiones, duraciones, distancias ni confidence.\n"
        "2. Usa EXCLUSIVAMENTE proposal_id, source_data_hash, rules_version y los números presentes en el JSON.\n"
        "3. Identifica explícitamente triggered_rule_id, explica por qué se activó e interpreta las evidencias reales sin copiarlas literalmente.\n"
        "4. Explica cada cambio de sesión de diffs de forma individual con cifras concretas (duración/distancia/zona); prohibido usar frases genéricas como 'ajuste registrado'.\n"
        "5. Formula expected_benefits como objetivos esperados o intenciones de carga; PROHIBIDO afirmar supercompensación, prevención de lesiones, reducción de sobrecarga o mejora de rendimiento sin datos posteriores.\n"
        "6. Distingue descarga preventiva por tendencia de carga de fatiga demostrada.\n"
        "7. Si es abstención, NO prescribas entrenamientos. Todas las alternativas deben ser descriptivas y compatibles con bounds."
    )
    prompt_text = f"Explica esta propuesta adaptativa sin alterar sus datos:\n{json.dumps(sanitized_payload, ensure_ascii=False)}"

    try:
        with perf_monitor.measure_stage("gemini_ms"):
            client = genai.Client(api_key=api_key, http_options={"timeout": 20000})
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt_text,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    response_mime_type="application/json",
                    response_schema=AdaptiveExplanationResponse,
                    temperature=0.2,
                ),
            )
        parsed = json.loads(resp.text)
        validated_model = _validate_gemini_explanation(parsed, proposal, context_v1)
        out = validated_model.model_dump()
        out["schema_version"] = EXPLANATION_SCHEMA_VERSION
        out["proposal_status"] = status
        out["cache_hit"] = False

        if use_cache:
            if len(_EXPLANATION_CACHE) >= 32:
                _EXPLANATION_CACHE.clear()
            _EXPLANATION_CACHE[cache_key] = {"expires_at": now + cache_ttl_sec, "data": dict(out)}
            try:
                database.set_setting(
                    db_cache_key,
                    json.dumps({"key": cache_key, "expires_at": now + max(cache_ttl_sec, 3600), "data": out}, ensure_ascii=False),
                )
            except Exception:
                pass
        return out
    except Exception as exc:
        print(f"[Adaptive Coach] Gemini fallback triggered: {exc}")
        res = _deterministic_explanation(
            proposal,
            mode="deterministic_fallback_on_error",
            goals=goals,
            memory=memory,
            context_v1=context_v1,
            fallback_reason=str(exc),
        )
        res["cache_hit"] = False
        return res
