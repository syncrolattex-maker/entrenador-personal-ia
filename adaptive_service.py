"""
adaptive_service.py — AaronFit 2.0 Subphase 6.4: Adaptive Coach Orchestration Service.
Connects analytics_engine, wellness_engine, adaptive_rules, adaptive_plan,
adaptive_history, and adaptive_coach into a single traceable, idempotent pipeline.

Authority invariants:
- Deterministic engine holds 100% authority over decisions, bounds, volume, and sessions.
- Gemini only explains and never mutates decisions or proposals.
- NEVER modifies locked_weekly_plan, calendar, completed/canceled sessions, or Garmin.
"""
import copy
import json
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field

import adaptive_coach
import adaptive_history
import adaptive_plan
import adaptive_rules
import analytics_engine
import database
import wellness_engine


class AdaptiveServiceStageError(RuntimeError):
    """Explicit stage-tagged error so callers can distinguish context, plan, rules, proposal, and persistence failures."""

    def __init__(self, stage: Literal["context", "plan", "rules", "proposal", "persistence"], message: str):
        super().__init__(f"[{stage}] {message}")
        self.stage = stage
        self.message = message


class AdaptiveServiceResult(BaseModel):
    proposal_id: str
    proposal_uuid: str
    week_start: str
    status: str
    applicable: bool
    triggered_rule_id: str
    allowed_action: str
    volume_delta_pct: float
    confidence_level: Literal["alta", "media", "baja"]
    source_data_hash: str
    original_plan_hash: str
    rules_version: str
    evidences: List[str] = Field(default_factory=list)
    limitations: List[str] = Field(default_factory=list)
    diffs: List[Dict[str, Any]] = Field(default_factory=list)
    decision: Dict[str, Any]
    proposal: Dict[str, Any]
    explanation: Dict[str, Any]
    persistence: Dict[str, Any]
    source_mode: str
    service_status: Literal["ok", "abstained", "fallback_explanation", "obsolete_proposal"]


def _load_locked_weekly_plan_readonly() -> Dict[str, Any]:
    """Reads locked_weekly_plan from app_settings in read-only mode without ever modifying it."""
    raw = database.get_setting("locked_weekly_plan")
    if not raw:
        raise ValueError("No existe un plan semanal bloqueado (locked_weekly_plan) disponible.")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("dias"), list):
        raise ValueError("locked_weekly_plan tiene un formato inválido.")
    return copy.deepcopy(parsed)


def _load_wellness_snapshot_readonly(ref_day: date) -> Optional[Dict[str, Any]]:
    """Builds a read-only wellness snapshot from local DB tables if records exist."""
    try:
        today_iso = ref_day.isoformat()
        rows = database.get_daily_wellness(date_from=today_iso, date_to=today_iso) if hasattr(database, "get_daily_wellness") else []
        today_w = rows[0] if rows else None
        hist_rows = database.get_daily_wellness(limit=35) if hasattr(database, "get_daily_wellness") else []
        trends = wellness_engine.compute_wellness_trends(hist_rows, ref_date=ref_day) if hist_rows else {}
        chk = database.get_daily_checkin(today_iso) if hasattr(database, "get_daily_checkin") else None
        readiness = wellness_engine.compute_readiness(today_w, trends, chk)
        return wellness_engine.build_ai_wellness_snapshot(today_w, trends, readiness, chk)
    except Exception:
        return None


def _compute_days_since_last_activity(activities: List[Dict[str, Any]], ref_day: date) -> Optional[int]:
    latest_dt: Optional[date] = None
    for act in activities or []:
        raw_dt = str(act.get("start_date") or "")[:10]
        if len(raw_dt) == 10:
            try:
                d = date.fromisoformat(raw_dt)
                if d <= ref_day and (latest_dt is None or d > latest_dt):
                    latest_dt = d
            except ValueError:
                pass
    if latest_dt is None:
        return None
    return max(0, (ref_day - latest_dt).days)


def _compute_consecutive_build_weeks(activities: List[Dict[str, Any]], ref_day: date) -> int:
    """
    Computes consecutive recent completed weeks (up to 8) of sustained/building training load
    prior to the current week, without inventing missing data.
    A week counts as a build week if it has >= 2 sessions (or >= 60 min total) and its
    total duration did not drop below 80% of the immediately preceding week (deload).
    """
    from datetime import timedelta
    cur_monday = ref_day - timedelta(days=ref_day.weekday())
    weekly_dur: Dict[date, float] = {}
    weekly_cnt: Dict[date, int] = {}
    for act in activities or []:
        raw_dt = str(act.get("start_date") or "")[:10]
        if len(raw_dt) != 10:
            continue
        try:
            d = date.fromisoformat(raw_dt)
        except ValueError:
            continue
        if d >= cur_monday:
            continue
        mon = d - timedelta(days=d.weekday())
        dur = float(act.get("duration_min") or 0.0)
        weekly_dur[mon] = weekly_dur.get(mon, 0.0) + max(0.0, dur)
        weekly_cnt[mon] = weekly_cnt.get(mon, 0) + 1

    # Walk backwards up to 8 completed weeks starting from last week
    weeks = [cur_monday - timedelta(days=7 * i) for i in range(1, 9)]
    active_flags = [
        (weekly_cnt.get(w, 0) >= 2 or weekly_dur.get(w, 0.0) >= 60.0)
        for w in weeks
    ]
    if not active_flags or not active_flags[0]:
        return 0

    streak = 0
    for idx in range(len(weeks)):
        if not active_flags[idx]:
            break
        cur_d = weekly_dur.get(weeks[idx], 0.0)
        # If there is an older active week before idx, ensure idx wasn't a sharp deload (<80% of prior)
        if idx + 1 < len(weeks) and active_flags[idx + 1]:
            prev_d = weekly_dur.get(weeks[idx + 1], 0.0)
            if prev_d > 0 and cur_d < (0.80 * prev_d):
                streak += 1
                break
        streak += 1
    return streak


def _load_context_v1_from_db(athlete_id: str, ref_day: date) -> Dict[str, Any]:
    """Constructs GeminiCoachContextV1 strictly from persisted analytics & wellness DB data."""
    database.init_db()
    activities = database.get_activities_for_analytics(days=730)
    daily_summaries = database.get_daily_summaries()
    coach_memory = database.get_coach_memory(athlete_id=athlete_id)
    wellness_payload = _load_wellness_snapshot_readonly(ref_day)

    raw_state = database.get_setting("aaron_plan_state") or database.get_setting("app_state")
    race_goal = None
    training_goals: Dict[str, Any] = {}
    if raw_state:
        try:
            st = json.loads(raw_state)
            if isinstance(st, dict):
                race_goal = st.get("carrera_objetivo")
                if isinstance(st.get("objetivos_semanales"), dict):
                    training_goals.update(st["objetivos_semanales"])
        except Exception:
            pass

    plan_type = database.get_setting("training_plan_type")
    if plan_type:
        training_goals["plan_type"] = str(plan_type).strip().lower()
    for key, cast_fn in (
        ("goal_run_km", float),
        ("goal_bike_km", float),
        ("goal_strength_sessions", int),
    ):
        raw_val = database.get_setting(key)
        if raw_val not in (None, ""):
            try:
                training_goals[key] = cast_fn(float(raw_val)) if cast_fn is int else cast_fn(raw_val)
            except Exception:
                pass

    return analytics_engine.build_gemini_coach_context_v1(
        activities,
        daily_summaries,
        streams_rows=None,
        race_goal=race_goal,
        training_goals=training_goals or None,
        wellness_payload=wellness_payload,
        coach_memory=coach_memory,
        ref_date=ref_day,
    )


def run_adaptive_coach_cycle(
    *,
    athlete_id: str = "aaron",
    context_v1: Optional[Dict[str, Any]] = None,
    weekly_plan: Optional[Dict[str, Any]] = None,
    athlete_report: Optional[Dict[str, Any]] = None,
    consecutive_build_weeks: Optional[int] = None,
    days_since_last_activity: Optional[int] = None,
    ref_date: Optional[date] = None,
    use_gemini: bool = True,
    use_cache: bool = True,
    invalidate_stale: bool = True,
) -> Dict[str, Any]:
    """
    Executes the full Subphase 6.4 adaptive orchestration pipeline:
    1. Load/validate GeminiCoachContextV1.
    2. Load/snapshot weekly_plan without modifying locked_weekly_plan.
    3. Evaluate deterministic adaptive rules.
    4. Build bounded adaptive weekly proposal.
    5. Invalidate stale proposals (if enabled) and transactionally persist proposal + event.
    6. Retrieve and verify persisted proposal identity and hashes.
    7. Generate validated Gemini (or deterministic fallback/preview) explanation.
    8. Return structured AdaptiveServiceResult without altering decisions or calendar.
    """
    aid = str(athlete_id or "aaron").strip() or "aaron"
    ref_day = ref_date or date.today()

    # Stage 1: Context
    try:
        if context_v1 is not None:
            if not isinstance(context_v1, dict):
                raise ValueError("context_v1 debe ser un diccionario válido.")
            ctx = copy.deepcopy(context_v1)
        else:
            ctx = _load_context_v1_from_db(aid, ref_day)
    except Exception as exc:
        raise AdaptiveServiceStageError("context", str(exc)) from exc

    # Stage 2: Original weekly plan (immutable snapshot)
    try:
        if weekly_plan is not None:
            if not isinstance(weekly_plan, dict) or not isinstance(weekly_plan.get("dias"), list):
                raise ValueError("weekly_plan debe ser un diccionario con lista 'dias'.")
            plan_snapshot = copy.deepcopy(weekly_plan)
        else:
            plan_snapshot = _load_locked_weekly_plan_readonly()
    except Exception as exc:
        raise AdaptiveServiceStageError("plan", str(exc)) from exc

    # Stage 3: Deterministic rules evaluation
    try:
        build_weeks, days_idle = _resolve_rules_inputs(
            context_v1, consecutive_build_weeks, days_since_last_activity, ref_day
        )
        decision = adaptive_rules.evaluate_adaptive_rules(
            ctx,
            athlete_report=athlete_report,
            consecutive_build_weeks=build_weeks,
            days_since_last_activity=days_idle,
        )
    except Exception as exc:
        raise AdaptiveServiceStageError("rules", str(exc)) from exc

    # Stage 4: Proposal generation
    try:
        proposal = adaptive_plan.build_adaptive_proposal(
            plan_snapshot,
            decision,
            ctx,
            athlete_id=aid,
        )
    except Exception as exc:
        raise AdaptiveServiceStageError("proposal", str(exc)) from exc

    # Stage 5 & 6: Persistence & verification BEFORE invalidating prior proposals
    # If save_adaptive_proposal fails, prior valid proposals remain untouched.
    try:
        saved = adaptive_history.save_adaptive_proposal(proposal)
        persisted = adaptive_history.get_adaptive_proposal(saved["proposal_uuid"], athlete_id=aid)
        if not persisted:
            raise RuntimeError("No se pudo recuperar la propuesta recién persistida.")
        if (
            persisted.get("proposal_uuid") != proposal["proposal_uuid"]
            or persisted.get("original_plan_hash") != proposal["original_plan_hash"]
            or persisted.get("source_data_hash") != proposal["source_data_hash"]
            or persisted.get("rules_version") != proposal["rules_version"]
        ):
            raise RuntimeError("Inconsistencia de identidad o hashes tras recuperar la propuesta persistida.")
        if invalidate_stale:
            adaptive_history.invalidate_stale_proposals(
                athlete_id=aid,
                week_start=proposal["week_start"],
                current_original_plan_hash=proposal["original_plan_hash"],
                current_source_data_hash=proposal["source_data_hash"],
                new_status="invalid",
                reason="Contexto deportivo o plan original actualizado.",
            )
    except Exception as exc:
        raise AdaptiveServiceStageError("persistence", str(exc)) from exc

    # Stage 7: Explanation (reuse persisted Gemini/fallback explanation if valid; otherwise generate & persist)
    existing_exp = persisted.get("explanation")
    existing_mode = str(existing_exp.get("source_mode") or "") if isinstance(existing_exp, dict) else ""
    can_reuse_persisted = (
        isinstance(existing_exp, dict)
        and existing_exp.get("proposal_id") == persisted["proposal_uuid"]
        and existing_exp.get("source_data_hash") == persisted["source_data_hash"]
        and existing_exp.get("rules_version") == persisted["rules_version"]
        and (existing_mode in ("gemini_live", "deterministic_fallback_on_error") or not use_gemini)
    )
    if can_reuse_persisted:
        explanation = dict(existing_exp)
        if use_cache:
            explanation["cache_hit"] = True
    else:
        goals = (plan_snapshot.get("goals") if isinstance(plan_snapshot.get("goals"), list) else None) or []
        memory = ctx.get("memoria_deportiva") if isinstance(ctx.get("memoria_deportiva"), dict) else None
        explanation = adaptive_coach.explain_adaptive_proposal(
            persisted,
            context_v1=ctx,
            goals=goals,
            memory=memory,
            use_gemini=use_gemini,
            use_cache=use_cache,
        )
        try:
            persisted = adaptive_history.save_proposal_explanation(
                persisted["proposal_uuid"],
                athlete_id=aid,
                explanation=explanation,
                source_data_hash=persisted["source_data_hash"],
                original_plan_hash=persisted["original_plan_hash"],
                rules_version=persisted["rules_version"],
            )
        except Exception:
            pass

    if persisted.get("status") in ("invalid", "expired"):
        svc_status: Literal["ok", "abstained", "fallback_explanation", "obsolete_proposal"] = "obsolete_proposal"
    elif explanation.get("source_mode") == "deterministic_fallback_on_error":
        svc_status = "fallback_explanation"
    elif decision.abstained:
        svc_status = "abstained"
    else:
        svc_status = "ok"

    is_abstention = bool(decision.abstained or decision.allowed_action == "ABSTAIN_INSUFFICIENT_DATA")
    is_active_rec = bool(
        persisted.get("status") == "proposed"
        and persisted.get("applicable")
        and not is_abstention
    )

    result = AdaptiveServiceResult(
        proposal_id=persisted["proposal_uuid"],
        proposal_uuid=persisted["proposal_uuid"],
        week_start=persisted["week_start"],
        status=persisted["status"],
        applicable=bool(persisted["applicable"]) and not is_abstention,
        triggered_rule_id=persisted["triggered_rule_id"],
        allowed_action=decision.allowed_action,
        volume_delta_pct=float(persisted["volume_delta_pct"]),
        confidence_level=persisted["confidence_level"],
        source_data_hash=persisted["source_data_hash"],
        original_plan_hash=persisted["original_plan_hash"],
        rules_version=persisted["rules_version"],
        evidences=list(persisted.get("evidences") or []),
        limitations=list(persisted.get("limitations") or []),
        diffs=list(persisted.get("diffs") or []),
        decision=decision.to_dict(),
        proposal=persisted,
        explanation=explanation,
        persistence={
            "saved": True,
            "deduplicated": bool(saved.get("deduplicated")),
            "verified_in_db": True,
            "proposal_uuid": persisted["proposal_uuid"],
            "audit_only": is_abstention,
            "is_active_recommendation": is_active_rec,
        },
        source_mode=str(explanation.get("source_mode") or "deterministic_preview"),
        service_status=svc_status,
    )
    return result.model_dump()


def get_active_recommendation(
    athlete_id: str = "aaron",
    *,
    week_start: str,
) -> Optional[Dict[str, Any]]:
    """
    Returns the latest active, applicable, non-abstained proposal ('proposed' or 'accepted')
    for (athlete_id, week_start).
    Abstentions and terminal/invalidated/expired proposals are never returned as active recommendations.
    """
    rows = adaptive_history.list_adaptive_proposals(
        athlete_id=athlete_id,
        week_start=week_start,
        limit=20,
        statuses=("proposed", "accepted"),
    )
    for r in rows:
        dec = r.get("decision") or {}
        if (
            r.get("status") in ("proposed", "accepted")
            and r.get("applicable")
            and not dec.get("abstained")
            and dec.get("allowed_action") != "ABSTAIN_INSUFFICIENT_DATA"
        ):
            return r
    return None


def accept_proposal(
    proposal_uuid: str,
    athlete_id: str = "aaron",
    *,
    context_v1: Optional[Dict[str, Any]] = None,
    weekly_plan: Optional[Dict[str, Any]] = None,
    athlete_report: Optional[Dict[str, Any]] = None,
    consecutive_build_weeks: Optional[int] = None,
    days_since_last_activity: Optional[int] = None,
    ref_date: Optional[date] = None,
) -> Dict[str, Any]:
    """
    Service-layer acceptance: verifies current plan & context hashes against the stored proposal
    before delegating atomic transition to adaptive_history.accept_adaptive_proposal().
    """
    aid = str(athlete_id or "aaron").strip() or "aaron"
    ref_day = ref_date or date.today()
    ctx = copy.deepcopy(context_v1) if isinstance(context_v1, dict) else _load_context_v1_from_db(aid, ref_day)
    plan_snapshot = copy.deepcopy(weekly_plan) if isinstance(weekly_plan, dict) else _load_locked_weekly_plan_readonly()

    build_weeks, days_idle = _resolve_rules_inputs(
        context_v1, consecutive_build_weeks, days_since_last_activity, ref_day
    )
    decision = adaptive_rules.evaluate_adaptive_rules(
        ctx,
        athlete_report=athlete_report,
        consecutive_build_weeks=build_weeks,
        days_since_last_activity=days_idle,
    )
    current_plan_hash = adaptive_plan.compute_plan_hash(plan_snapshot)
    current_src_hash = adaptive_plan.compute_source_data_hash(ctx, decision)
    return adaptive_history.accept_adaptive_proposal(
        proposal_uuid,
        athlete_id=aid,
        current_original_plan_hash=current_plan_hash,
        current_source_data_hash=current_src_hash,
    )


def reject_proposal(
    proposal_uuid: str,
    athlete_id: str = "aaron",
    *,
    reason: str,
) -> Dict[str, Any]:
    """Service-layer rejection with mandatory sanitized reason."""
    return adaptive_history.reject_adaptive_proposal(
        proposal_uuid,
        athlete_id=athlete_id,
        reason=reason,
    )


def apply_proposal(
    proposal_uuid: str,
    athlete_id: str = "aaron",
    *,
    context_v1: Optional[Dict[str, Any]] = None,
    athlete_report: Optional[Dict[str, Any]] = None,
    consecutive_build_weeks: Optional[int] = None,
    days_since_last_activity: Optional[int] = None,
    ref_date: Optional[date] = None,
) -> Dict[str, Any]:
    """
    Service-layer controlled application of an explicitly accepted proposal onto locked_weekly_plan.
    Recomputes current_source_data_hash from a verified context (never trusting the proposal's own stored hash)
    before delegating to adaptive_history.apply_adaptive_proposal().
    """
    aid = str(athlete_id or "aaron").strip() or "aaron"
    ref_day = ref_date or date.today()
    try:
        if context_v1 is not None:
            if not isinstance(context_v1, dict) or not context_v1:
                raise ValueError("context_v1 inválido o vacío.")
            ctx = copy.deepcopy(context_v1)
        else:
            ctx = _load_context_v1_from_db(aid, ref_day)
            if not isinstance(ctx, dict) or not ctx:
                raise ValueError("No se pudo obtener el contexto deportivo actual desde la base de datos.")
        build_weeks, days_idle = _resolve_rules_inputs(
            context_v1, consecutive_build_weeks, days_since_last_activity, ref_day
        )
        decision = adaptive_rules.evaluate_adaptive_rules(
            ctx,
            athlete_report=athlete_report,
            consecutive_build_weeks=build_weeks,
            days_since_last_activity=days_idle,
        )
        current_src_hash = adaptive_plan.compute_source_data_hash(ctx, decision)
    except Exception as exc:
        raise adaptive_history.AdaptiveProposalValidationError(
            f"Contexto actual ausente o inválido para verificar vigencia al aplicar: {exc}"
        ) from exc

    return adaptive_history.apply_adaptive_proposal(
        proposal_uuid,
        athlete_id=aid,
        current_source_data_hash=current_src_hash,
    )


def _resolve_rules_inputs(
    context_v1: Optional[Dict[str, Any]],
    consecutive_build_weeks: Optional[int],
    days_since_last_activity: Optional[int],
    ref_day: date,
) -> tuple[int, Optional[int]]:
    """
    Resuelve `consecutive_build_weeks` y `days_since_last_activity` de forma
    determinista e idéntica entre evaluación, aceptación, aplicación y disparo autónomo.
    """
    build_weeks = consecutive_build_weeks
    days_idle = days_since_last_activity
    if (build_weeks is None or days_idle is None) and context_v1 is None:
        acts = database.get_activities_for_analytics(days=60)
        if build_weeks is None:
            build_weeks = _compute_consecutive_build_weeks(acts, ref_day)
        if days_idle is None:
            days_idle = _compute_days_since_last_activity(acts, ref_day)
    return (int(build_weeks) if build_weeks is not None else 0), days_idle


def maybe_run_autonomous_coach(
    trigger_source: str,
    athlete_id: str = "aaron",
    *,
    force: bool = False,
    use_gemini: bool = True,
    ref_date: Optional[date] = None,
) -> Dict[str, Any]:
    """
    Disparador autónomo e idempotente del Coach Adaptativo (Fase 6.7.1).
    - Carga contexto real y plan bloqueado vigente (solo lectura).
    - Calcula `source_data_hash` y `original_plan_hash`.
    - Evita ejecuciones duplicadas o llamadas redundantes a Gemini si no hay cambios relevantes.
    - Protege contra concurrencia mediante `adaptive_history.claim_autonomous_run()`.
    - Nunca modifica `locked_weekly_plan` ni escribe en Garmin.
    """
    aid = str(athlete_id or "aaron").strip() or "aaron"
    ref_day = ref_date or date.today()
    w_start = (ref_day - timedelta(days=ref_day.weekday())).isoformat()
    source = str(trigger_source or "unknown").strip()[:80] or "unknown"

    try:
        ctx = _load_context_v1_from_db(aid, ref_day)
        plan_snapshot = _load_locked_weekly_plan_readonly()
        if not isinstance(ctx, dict) or not ctx or not isinstance(plan_snapshot, dict) or not isinstance(plan_snapshot.get("dias"), list):
            return {
                "status": "skipped",
                "reason": "context_or_plan_unavailable",
                "trigger_source": source,
                "week_start": w_start,
            }

        build_weeks, days_idle = _resolve_rules_inputs(None, None, None, ref_day)
        decision = adaptive_rules.evaluate_adaptive_rules(
            ctx,
            consecutive_build_weeks=build_weeks,
            days_since_last_activity=days_idle,
        )
        source_data_hash = adaptive_plan.compute_source_data_hash(ctx, decision)
        original_plan_hash = adaptive_plan.compute_plan_hash(plan_snapshot)
    except Exception as exc:
        return {
            "status": "error",
            "reason": f"precheck_failed: {exc}",
            "trigger_source": source,
            "week_start": w_start,
        }

    if not force:
        try:
            existing = adaptive_history.list_adaptive_proposals(
                athlete_id=aid,
                week_start=w_start,
                limit=10,
            )
            for row in existing:
                if (
                    row.get("source_data_hash") == source_data_hash
                    and row.get("original_plan_hash") == original_plan_hash
                ):
                    return {
                        "status": "skipped_no_change",
                        "reason": "existing_proposal_same_hashes",
                        "proposal_uuid": row.get("proposal_uuid"),
                        "source_data_hash": source_data_hash,
                        "original_plan_hash": original_plan_hash,
                        "trigger_source": source,
                        "week_start": w_start,
                    }
        except Exception:
            pass

    claim = adaptive_history.claim_autonomous_run(
        athlete_id=aid,
        trigger_source=source,
        week_start=w_start,
        source_data_hash=source_data_hash,
        original_plan_hash=original_plan_hash,
    )
    if not claim.get("claimed") and not force:
        return {
            "status": "skipped_duplicate_run",
            "reason": "concurrent_or_recent_identical_run",
            "run_uuid": claim.get("run_uuid"),
            "existing_status": claim.get("existing_status"),
            "source_data_hash": source_data_hash,
            "original_plan_hash": original_plan_hash,
            "trigger_source": source,
            "week_start": w_start,
        }

    run_uuid = claim.get("run_uuid")
    should_call_gemini = bool(use_gemini and not decision.abstained)
    try:
        result = run_adaptive_coach_cycle(
            athlete_id=aid,
            context_v1=ctx,
            weekly_plan=plan_snapshot,
            consecutive_build_weeks=build_weeks,
            days_since_last_activity=days_idle,
            use_gemini=should_call_gemini,
            use_cache=True,
            ref_date=ref_day,
        )
        if run_uuid:
            adaptive_history.finalize_autonomous_run(
                run_uuid,
                status="completed",
                proposal_uuid=result["proposal_uuid"],
                reason=f"rule={result['triggered_rule_id']},status={result['status']}",
            )
        return {
            "status": "executed",
            "run_uuid": run_uuid,
            "proposal_uuid": result["proposal_uuid"],
            "proposal_status": result["status"],
            "applicable": result["applicable"],
            "triggered_rule_id": result["triggered_rule_id"],
            "source_data_hash": source_data_hash,
            "original_plan_hash": original_plan_hash,
            "trigger_source": source,
            "week_start": w_start,
            "gemini_called": bool(should_call_gemini and not (result.get("explanation") or {}).get("cache_hit")),
        }
    except Exception as exc:
        if run_uuid:
            adaptive_history.finalize_autonomous_run(
                run_uuid,
                status="failed",
                reason=str(exc)[:240],
                release_dedup_on_failure=True,
            )
        return {
            "status": "error",
            "error": str(exc),
            "run_uuid": run_uuid,
            "source_data_hash": source_data_hash,
            "original_plan_hash": original_plan_hash,
            "trigger_source": source,
            "week_start": w_start,
        }


def get_autonomous_coach_status(
    athlete_id: str = "aaron",
    week_start: Optional[str] = None,
    *,
    eval_interval_hours: int = 24,
) -> Dict[str, Any]:
    """
    Pure read-only summary of the autonomous Coach state for explainability & UI:
    - Last analysis run (`last_analysis`)
    - Next scheduled evaluation (`next_evaluation_at`)
    - Detected changes, data used, period analyzed, rules involved, confidence
    Never executes evaluations, never mutates DB, and never calls Gemini or Garmin.
    """
    from datetime import timezone
    aid = str(athlete_id or "aaron").strip() or "aaron"
    today = date.today()
    w_start = str(week_start or (today - timedelta(days=today.weekday())).isoformat())[:10]
    interval_h = max(1, min(168, int(eval_interval_hours or 24)))

    runs = adaptive_history.list_autonomous_runs(athlete_id=aid, limit=5)
    last_run = runs[0] if runs else None

    proposals = adaptive_history.list_adaptive_proposals(athlete_id=aid, week_start=w_start, limit=5)
    latest_prop = proposals[0] if proposals else None

    last_analysis_ts: Optional[str] = None
    if last_run:
        last_analysis_ts = str(last_run.get("updated_at") or last_run.get("created_at") or "") or None
    elif latest_prop:
        last_analysis_ts = str(latest_prop.get("updated_at") or latest_prop.get("created_at") or "") or None

    next_eval_iso: Optional[str] = None
    if last_analysis_ts:
        try:
            dt = datetime.fromisoformat(last_analysis_ts.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            next_eval_iso = (dt + timedelta(hours=interval_h)).isoformat()
        except Exception:
            next_eval_iso = None

    detected_changes: List[str] = []
    data_used: List[str] = []
    rules_involved: List[str] = []
    discarded_rules: List[Dict[str, str]] = []
    conflict_resolution: Optional[str] = None
    sport_load_summary: Optional[Dict[str, Any]] = None
    confidence: Optional[str] = None
    decision_action: Optional[str] = None
    why_decision: Optional[str] = None

    if latest_prop:
        if latest_prop.get("triggered_rule_id"):
            rules_involved.append(str(latest_prop["triggered_rule_id"]))
        dec_obj = latest_prop.get("decision") if isinstance(latest_prop.get("decision"), dict) else {}
        if isinstance(dec_obj.get("discarded_rules"), list):
            discarded_rules = list(dec_obj["discarded_rules"])
        conflict_resolution = dec_obj.get("conflict_resolution")
        sport_load_summary = dec_obj.get("sport_load_summary") if isinstance(dec_obj.get("sport_load_summary"), dict) else None
        confidence = latest_prop.get("confidence_level")
        decision_action = latest_prop.get("allowed_action")
        for r in (latest_prop.get("reasons") or []):
            if r and str(r) not in detected_changes:
                detected_changes.append(str(r))
        for ev in (latest_prop.get("evidences") or []):
            if ev and str(ev) not in data_used:
                data_used.append(str(ev))
        exp = latest_prop.get("explanation") if isinstance(latest_prop.get("explanation"), dict) else None
        if exp:
            why_decision = exp.get("decision_explanation") or exp.get("summary")
        elif detected_changes:
            why_decision = detected_changes[0]

    coherence = evaluate_coach_coherence(athlete_id=aid, limit=12)

    return {
        "week_start": w_start,
        "period_analyzed": f"Semana {w_start} + ventana móvil 6 semanas",
        "eval_interval_hours": interval_h,
        "last_analysis": {
            "run_uuid": last_run.get("run_uuid") if last_run else None,
            "status": last_run.get("status") if last_run else ("evaluated" if latest_prop else "never_evaluated"),
            "trigger_source": last_run.get("trigger_source") if last_run else None,
            "reason": last_run.get("reason") if last_run else None,
            "timestamp": last_analysis_ts,
        },
        "next_evaluation_at": next_eval_iso,
        "explainability": {
            "detected_changes": detected_changes,
            "data_used": data_used,
            "period_analyzed": f"Semana {w_start} + ventana móvil 6 semanas",
            "rules_involved": rules_involved,
            "discarded_rules": discarded_rules,
            "conflict_resolution": conflict_resolution,
            "sport_load_summary": sport_load_summary,
            "decision": decision_action,
            "why": why_decision,
            "confidence": confidence,
        },
        "coherence": coherence,
    }


def evaluate_coach_coherence(
    athlete_id: str = "aaron",
    *,
    limit: int = 12,
) -> Dict[str, Any]:
    """
    Pure read-only quality evaluator across recent Coach proposals (Phase 6.8).
    Detects:
    - Unjustified recommendation flips (e.g. increase <-> reduce without data change or rapid reversal)
    - Repeated identical recommendations
    - Excessive progression frequency
    - Excessive deload frequency
    """
    aid = str(athlete_id or "aaron").strip() or "aaron"
    rows = adaptive_history.list_adaptive_proposals(athlete_id=aid, limit=max(2, min(50, int(limit))))
    alerts: List[Dict[str, str]] = []

    if len(rows) >= 2:
        seen_hashes: Dict[tuple, int] = {}
        inc_count = 0
        deload_count = 0
        for r in rows:
            act = str(r.get("allowed_action") or (r.get("decision") or {}).get("allowed_action") or "")
            if act == "INCREASE_VOLUME_MODERATE":
                inc_count += 1
            elif act in ("REDUCE_VOLUME", "RECOMMEND_REST"):
                deload_count += 1
            sig = (str(r.get("triggered_rule_id") or ""), act, str(r.get("source_data_hash") or ""))
            seen_hashes[sig] = seen_hashes.get(sig, 0) + 1

        if any(c >= 2 for c in seen_hashes.values()):
            alerts.append({
                "code": "repeated_recommendation",
                "message": "Se detectaron propuestas repetidas con idéntico hash de datos y regla.",
            })
        if inc_count >= 3:
            alerts.append({
                "code": "frequent_progressions",
                "message": f"Alta frecuencia de progresiones ({inc_count} en las últimas {len(rows)} evaluaciones).",
            })
        if deload_count >= 3:
            alerts.append({
                "code": "frequent_deloads",
                "message": f"Múltiples descargas recientes ({deload_count} en las últimas {len(rows)} evaluaciones).",
            })

        for i in range(len(rows) - 1):
            curr = rows[i]
            prev = rows[i + 1]
            c_act = str(curr.get("allowed_action") or (curr.get("decision") or {}).get("allowed_action") or "")
            p_act = str(prev.get("allowed_action") or (prev.get("decision") or {}).get("allowed_action") or "")
            opposite = (
                (c_act == "INCREASE_VOLUME_MODERATE" and p_act in ("REDUCE_VOLUME", "SWAP_HARD_TO_EASY", "RECOMMEND_REST"))
                or (p_act == "INCREASE_VOLUME_MODERATE" and c_act in ("REDUCE_VOLUME", "SWAP_HARD_TO_EASY", "RECOMMEND_REST"))
            )
            if opposite and curr.get("source_data_hash") == prev.get("source_data_hash"):
                alerts.append({
                    "code": "unjustified_flip",
                    "message": f"Cambio de dirección ({p_act} -> {c_act}) sin variación en source_data_hash.",
                })
                break

    latest_vs_prev = None
    if len(rows) >= 2:
        l_act = str(rows[0].get("allowed_action") or (rows[0].get("decision") or {}).get("allowed_action") or "")
        p_act = str(rows[1].get("allowed_action") or (rows[1].get("decision") or {}).get("allowed_action") or "")
        latest_vs_prev = {
            "latest_action": l_act,
            "latest_rule": rows[0].get("triggered_rule_id"),
            "previous_action": p_act,
            "previous_rule": rows[1].get("triggered_rule_id"),
            "changed": (l_act != p_act or rows[0].get("triggered_rule_id") != rows[1].get("triggered_rule_id")),
        }

    return {
        "status": "warning" if alerts else "ok",
        "proposals_analyzed": len(rows),
        "alerts": alerts,
        "latest_vs_previous": latest_vs_prev,
    }


def run_scheduled_autonomous_check(
    athlete_id: str = "aaron",
    *,
    eval_interval_hours: int = 24,
    stale_lock_seconds: int = 180,
    use_gemini: bool = True,
    ref_date: Optional[date] = None,
) -> Dict[str, Any]:
    """
    Periodic evaluation entry point (designed for Vercel Cron / scheduled execution):
    1. Recovers any stale 'running' locks older than `stale_lock_seconds`.
    2. Executes `maybe_run_autonomous_coach("scheduled_cron", ...)` which is
       hash-idempotent across instances and skips Gemini when nothing changed.
    """
    aid = str(athlete_id or "aaron").strip() or "aaron"
    recovered = adaptive_history.recover_stale_autonomous_runs(stale_after_seconds=stale_lock_seconds)
    run_res = maybe_run_autonomous_coach(
        "scheduled_cron",
        athlete_id=aid,
        use_gemini=use_gemini,
        ref_date=ref_date,
    )
    return {
        "status": "ok",
        "recovered_stale_locks": recovered,
        "eval_interval_hours": max(1, min(168, int(eval_interval_hours or 24))),
        "autonomous_run": run_res,
    }
