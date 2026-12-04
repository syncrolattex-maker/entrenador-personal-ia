"""
adaptive_history.py — AaronFit 2.0 Subphase 6.2: Transactional Persistence & Query
for Adaptive Weekly Proposals and Proposal Events (SQLite + PostgreSQL compatible).
Does NOT implement accept/reject/apply yet and never modifies locked_weekly_plan.
"""
import copy
import json
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import adaptive_plan
import database
from adaptive_plan import ALLOWED_INITIAL_STATUSES


class AdaptiveProposalError(ValueError):
    """Base error for adaptive proposal lifecycle transitions."""


class AdaptiveProposalNotFoundError(AdaptiveProposalError):
    """Raised when the requested proposal does not exist for the athlete."""


class AdaptiveProposalConflictError(AdaptiveProposalError):
    """Raised when a transition conflicts with the current proposal status or concurrency race."""


class AdaptiveProposalValidationError(AdaptiveProposalError):
    """Raised when preconditions, hashes, reason, diffs, or protected days fail validation."""


_SENSITIVE_KEYS = {
    "password", "token", "access_token", "refresh_token", "api_key",
    "email", "secret", "polyline", "raw_payload", "private_notes",
}


def _strip_sensitive(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            k: _strip_sensitive(v)
            for k, v in obj.items()
            if str(k).lower() not in _SENSITIVE_KEYS
        }
    if isinstance(obj, list):
        return [_strip_sensitive(x) for x in obj]
    return obj


def _parse_json(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _hydrate_proposal(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "proposal_uuid": row.get("proposal_uuid"),
        "idempotency_key": row.get("idempotency_key"),
        "athlete_id": row.get("athlete_id"),
        "week_start": row.get("week_start"),
        "status": row.get("status"),
        "applicable": bool(row.get("applicable")),
        "triggered_rule_id": row.get("triggered_rule_id"),
        "rules_version": row.get("rules_version"),
        "source_data_hash": row.get("source_data_hash"),
        "original_plan_hash": row.get("original_plan_hash"),
        "original_plan": _parse_json(row.get("original_plan_json"), {}),
        "proposed_plan": _parse_json(row.get("proposed_plan_json"), None),
        "diffs": _parse_json(row.get("diffs_json"), []),
        "decision": _parse_json(row.get("decision_json"), {}),
        "evidences": _parse_json(row.get("evidences_json"), []),
        "limitations": _parse_json(row.get("limitations_json"), []),
        "confidence_level": row.get("confidence_level"),
        "volume_delta_pct": float(row.get("volume_delta_pct") or 0.0),
        "explanation": _parse_json(row.get("explanation_json"), None),
        "explanation_source_mode": row.get("explanation_source_mode"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def save_adaptive_proposal(proposal: Dict[str, Any]) -> Dict[str, Any]:
    """
    Transactionally stores an adaptive proposal + its initial creation event.
    Idempotent by idempotency_key: never duplicates or overwrites existing proposals.
    Contract: manages its own transaction scope; on PostgreSQL conflict (rowcount == 0),
    if the current snapshot (e.g. REPEATABLE READ) cannot see the winning row,
    recovers it via bounded fresh-snapshot queries without rolling back external scopes.
    """
    database.init_db()
    status = str(proposal.get("status") or "proposed")
    if status not in ALLOWED_INITIAL_STATUSES:
        raise ValueError(f"Estado inicial no permitido en Subfase 6.2: '{status}'.")

    aid = str(proposal.get("athlete_id") or "aaron").strip() or "aaron"
    idem_key = str(proposal.get("idempotency_key") or "").strip()
    p_uuid = str(proposal.get("proposal_uuid") or "").strip()
    if not idem_key or not p_uuid:
        raise ValueError("La propuesta debe incluir proposal_uuid e idempotency_key.")

    clean_orig = _strip_sensitive(proposal.get("original_plan") or {})
    clean_prop = _strip_sensitive(proposal.get("proposed_plan")) if proposal.get("proposed_plan") is not None else None
    clean_diffs = _strip_sensitive(proposal.get("diffs") or [])
    clean_dec = _strip_sensitive(proposal.get("decision") or {})
    clean_evs = [str(e) for e in (proposal.get("evidences") or [])]
    clean_lims = [str(l) for l in (proposal.get("limitations") or [])]
    now_iso = datetime.now(timezone.utc).isoformat()
    created_at = str(proposal.get("created_at") or now_iso)

    conn = database._get_conn()
    cur = conn.cursor()
    p = database._ph(conn)
    is_pg = (p == "%s")
    try:
        if not is_pg:
            cur.execute("BEGIN IMMEDIATE")

        cur.execute(
            f"SELECT * FROM adaptive_proposals WHERE idempotency_key = {p}",
            (idem_key,),
        )
        existing_rows = database._rows_to_dicts(cur, cur.fetchall())
        if existing_rows:
            conn.commit()
            out = _hydrate_proposal(existing_rows[0])
            out["deduplicated"] = True
            return out

        on_conflict = " ON CONFLICT (idempotency_key) DO NOTHING" if is_pg else ""
        cur.execute(
            f"""
            INSERT INTO adaptive_proposals (
                proposal_uuid, idempotency_key, athlete_id, week_start, status, applicable,
                triggered_rule_id, rules_version, source_data_hash, original_plan_hash,
                original_plan_json, proposed_plan_json, diffs_json, decision_json,
                evidences_json, limitations_json, confidence_level, volume_delta_pct,
                created_at, updated_at
            )
            VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}){on_conflict}
            """,
            (
                p_uuid,
                idem_key,
                aid,
                str(proposal.get("week_start") or ""),
                status,
                1 if proposal.get("applicable") else 0,
                str(proposal.get("triggered_rule_id") or ""),
                str(proposal.get("rules_version") or ""),
                str(proposal.get("source_data_hash") or ""),
                str(proposal.get("original_plan_hash") or ""),
                json.dumps(clean_orig, ensure_ascii=False),
                json.dumps(clean_prop, ensure_ascii=False) if clean_prop is not None else None,
                json.dumps(clean_diffs, ensure_ascii=False),
                json.dumps(clean_dec, ensure_ascii=False),
                json.dumps(clean_evs, ensure_ascii=False),
                json.dumps(clean_lims, ensure_ascii=False),
                str(proposal.get("confidence_level") or "baja"),
                float(proposal.get("volume_delta_pct") or 0.0),
                created_at,
                now_iso,
            ),
        )
        if is_pg and getattr(cur, "rowcount", 1) == 0:
            cur.execute(
                f"SELECT * FROM adaptive_proposals WHERE idempotency_key = {p}",
                (idem_key,),
            )
            race_rows = database._rows_to_dicts(cur, cur.fetchall())
            if not race_rows:
                # Under REPEATABLE READ / SERIALIZABLE, the current transaction's snapshot
                # predates the winning commit. Query via bounded fresh snapshots without
                # rolling back any outer transaction scope.
                for attempt in range(3):
                    raw_c, raw_sqlite, rel_cb = database._acquire_raw_conn()
                    try:
                        r_cur = raw_c.cursor()
                        r_ph = "?" if raw_sqlite else "%s"
                        r_cur.execute(
                            f"SELECT * FROM adaptive_proposals WHERE idempotency_key = {r_ph}",
                            (idem_key,),
                        )
                        race_rows = database._rows_to_dicts(r_cur, r_cur.fetchall())
                        if race_rows:
                            break
                    finally:
                        try:
                            rel_cb(raw_c)
                        except Exception:
                            pass
                    if attempt < 2:
                        time.sleep(0.02 * (attempt + 1))
            if race_rows:
                conn.commit()
                out = _hydrate_proposal(race_rows[0])
                out["deduplicated"] = True
                return out
            raise AdaptiveProposalConflictError(
                "Colisión de idempotencia sin fila recuperable tras reintentos acotados."
            )
        cur.execute(
            f"""
            INSERT INTO adaptive_proposal_events (
                proposal_uuid, athlete_id, event_type, from_status, to_status, reason, created_at
            )
            VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p})
            """,
            (
                p_uuid,
                aid,
                "created",
                None,
                status,
                f"Propuesta generada por regla {proposal.get('triggered_rule_id')}",
                now_iso,
            ),
        )
        conn.commit()
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        pgcode = str(getattr(exc, "pgcode", "") or "")
        msg_low = str(exc).lower()
        if pgcode in ("40001", "40P01") or "could not serialize" in msg_low or "deadlock detected" in msg_low:
            raise AdaptiveProposalConflictError(
                "Conflicto de concurrencia transaccional al aplicar la propuesta."
            ) from exc
        raise
    finally:
        conn.close()

    res = dict(proposal)
    res["deduplicated"] = False
    return res


def get_adaptive_proposal(proposal_uuid: str, athlete_id: str = "aaron") -> Optional[Dict[str, Any]]:
    database.init_db()
    aid = str(athlete_id or "aaron").strip() or "aaron"
    conn = database._get_conn()
    cur = conn.cursor()
    p = database._ph(conn)
    try:
        cur.execute(
            f"SELECT * FROM adaptive_proposals WHERE proposal_uuid = {p} AND athlete_id = {p}",
            (str(proposal_uuid), aid),
        )
        rows = database._rows_to_dicts(cur, cur.fetchall())
        return _hydrate_proposal(rows[0]) if rows else None
    finally:
        conn.close()


def list_adaptive_proposals(
    athlete_id: str = "aaron",
    week_start: Optional[str] = None,
    limit: int = 20,
    active_only: bool = False,
    statuses: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    database.init_db()
    aid = str(athlete_id or "aaron").strip() or "aaron"
    lim = max(1, min(100, int(limit)))
    conn = database._get_conn()
    cur = conn.cursor()
    p = database._ph(conn)
    status_params: List[Any] = []
    if statuses:
        clean_statuses = [str(s) for s in statuses if str(s)]
        placeholders = ", ".join(p for _ in clean_statuses)
        status_clause = f" AND status IN ({placeholders})"
        status_params.extend(clean_statuses)
    elif active_only:
        status_clause = " AND status = 'proposed'"
    else:
        status_clause = ""
    try:
        if week_start:
            cur.execute(
                f"""
                SELECT * FROM adaptive_proposals
                WHERE athlete_id = {p} AND week_start = {p}{status_clause}
                ORDER BY created_at DESC, id DESC
                LIMIT {p}
                """,
                tuple([aid, str(week_start)[:10], *status_params, lim]),
            )
        else:
            cur.execute(
                f"""
                SELECT * FROM adaptive_proposals
                WHERE athlete_id = {p}{status_clause}
                ORDER BY created_at DESC, id DESC
                LIMIT {p}
                """,
                tuple([aid, *status_params, lim]),
            )
        return [_hydrate_proposal(r) for r in database._rows_to_dicts(cur, cur.fetchall())]
    finally:
        conn.close()


def save_proposal_explanation(
    proposal_uuid: str,
    *,
    athlete_id: str = "aaron",
    explanation: Dict[str, Any],
    source_data_hash: str,
    original_plan_hash: str,
    rules_version: str,
) -> Dict[str, Any]:
    """
    Persists a validated explanation (Gemini or deterministic fallback) for a specific proposal.
    Never overwrites an existing persisted explanation and rejects mismatched identity/hashes/version.
    """
    database.init_db()
    aid = str(athlete_id or "aaron").strip() or "aaron"
    pid = str(proposal_uuid or "").strip()
    if not pid or not isinstance(explanation, dict):
        raise AdaptiveProposalValidationError("Explicación o identificador de propuesta no válidos.")
    exp_pid = str(explanation.get("proposal_id") or "").strip()
    if exp_pid and exp_pid != pid:
        raise AdaptiveProposalValidationError("La explicación pertenece a otro proposal_id.")

    clean_exp = _strip_sensitive(explanation)
    src_mode = str(clean_exp.get("source_mode") or "deterministic_preview")
    now_iso = datetime.now(timezone.utc).isoformat()

    conn = database._get_conn()
    cur = conn.cursor()
    p = database._ph(conn)
    is_pg = (p == "%s")
    try:
        if not is_pg:
            cur.execute("BEGIN IMMEDIATE")

        for_update = " FOR UPDATE" if is_pg else ""
        cur.execute(
            f"SELECT * FROM adaptive_proposals WHERE proposal_uuid = {p} AND athlete_id = {p}{for_update}",
            (pid, aid),
        )
        rows = database._rows_to_dicts(cur, cur.fetchall())
        row = rows[0] if rows else None
        if not row:
            raise AdaptiveProposalNotFoundError(f"Propuesta no encontrada: {pid}")
        if str(row.get("source_data_hash") or "") != str(source_data_hash or ""):
            raise AdaptiveProposalValidationError("source_data_hash no coincide con la propuesta.")
        if str(row.get("original_plan_hash") or "") != str(original_plan_hash or ""):
            raise AdaptiveProposalValidationError("original_plan_hash no coincide con la propuesta.")
        if str(row.get("rules_version") or "") != str(rules_version or ""):
            raise AdaptiveProposalValidationError("rules_version no coincide con la propuesta.")

        existing_mode = str(row.get("explanation_source_mode") or "")
        if row.get("explanation_json") and not (
            existing_mode == "deterministic_preview" and src_mode in ("gemini_live", "deterministic_fallback_on_error")
        ):
            conn.rollback()
            return _hydrate_proposal(row)

        cur.execute(
            f"""
            UPDATE adaptive_proposals
            SET explanation_json = {p}, explanation_source_mode = {p}, updated_at = {p}
            WHERE proposal_uuid = {p} AND athlete_id = {p}
              AND (explanation_json IS NULL OR explanation_json = '' OR explanation_source_mode = 'deterministic_preview')
            """,
            (json.dumps(clean_exp, ensure_ascii=False), src_mode, now_iso, pid, aid),
        )
        conn.commit()
        cur.execute(
            f"SELECT * FROM adaptive_proposals WHERE proposal_uuid = {p} AND athlete_id = {p}",
            (pid, aid),
        )
        updated_rows = database._rows_to_dicts(cur, cur.fetchall())
        return _hydrate_proposal(updated_rows[0] if updated_rows else row)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def get_active_adaptive_proposal(
    athlete_id: str = "aaron",
    *,
    week_start: str,
) -> Optional[Dict[str, Any]]:
    """Returns only the latest active ('proposed') proposal for athlete_id and week_start."""
    rows = list_adaptive_proposals(athlete_id=athlete_id, week_start=week_start, limit=1, active_only=True)
    return rows[0] if rows else None


def get_proposal_events(proposal_uuid: str, athlete_id: str = "aaron") -> List[Dict[str, Any]]:
    database.init_db()
    aid = str(athlete_id or "aaron").strip() or "aaron"
    conn = database._get_conn()
    cur = conn.cursor()
    p = database._ph(conn)
    try:
        cur.execute(
            f"""
            SELECT id, proposal_uuid, athlete_id, event_type, from_status, to_status, reason, created_at
            FROM adaptive_proposal_events
            WHERE proposal_uuid = {p} AND athlete_id = {p}
            ORDER BY created_at ASC, id ASC
            """,
            (str(proposal_uuid), aid),
        )
        return database._rows_to_dicts(cur, cur.fetchall())
    finally:
        conn.close()


def invalidate_stale_proposals(
    athlete_id: str = "aaron",
    *,
    week_start: str,
    current_original_plan_hash: Optional[str] = None,
    current_source_data_hash: Optional[str] = None,
    new_status: str = "invalid",
    reason: str = "Plan original o contexto de origen modificado.",
) -> int:
    """
    Marks active 'proposed' rows for week_start as 'invalid' or 'expired' when their
    original_plan_hash or source_data_hash no longer matches the current state.
    Records an audit event for each transition inside a single transaction.
    """
    if new_status not in ("invalid", "expired"):
        raise ValueError("new_status debe ser 'invalid' o 'expired'.")
    database.init_db()
    aid = str(athlete_id or "aaron").strip() or "aaron"
    w_start = str(week_start)[:10]
    now_iso = datetime.now(timezone.utc).isoformat()
    ev_type = "marked_invalid" if new_status == "invalid" else "marked_expired"

    conn = database._get_conn()
    cur = conn.cursor()
    p = database._ph(conn)
    is_pg = (p == "%s")
    for_update = " FOR UPDATE" if is_pg else ""
    updated_count = 0
    try:
        if not is_pg:
            cur.execute("BEGIN IMMEDIATE")
        cur.execute(
            f"""
            SELECT proposal_uuid, status, original_plan_hash, source_data_hash
            FROM adaptive_proposals
            WHERE athlete_id = {p} AND week_start = {p} AND status IN ('proposed', 'accepted')
            ORDER BY proposal_uuid ASC{for_update}
            """,
            (aid, w_start),
        )
        candidates = database._rows_to_dicts(cur, cur.fetchall())
        for c in candidates:
            plan_changed = bool(current_original_plan_hash and c.get("original_plan_hash") != current_original_plan_hash)
            ctx_changed = bool(current_source_data_hash and c.get("source_data_hash") != current_source_data_hash)
            if not (plan_changed or ctx_changed):
                continue
            p_uuid = c["proposal_uuid"]
            prev_status = str(c.get("status") or "proposed")
            cur.execute(
                f"UPDATE adaptive_proposals SET status = {p}, updated_at = {p} "
                f"WHERE proposal_uuid = {p} AND athlete_id = {p} AND status IN ('proposed', 'accepted')",
                (new_status, now_iso, p_uuid, aid),
            )
            if cur.rowcount == 1:
                cur.execute(
                    f"""
                    INSERT INTO adaptive_proposal_events (
                        proposal_uuid, athlete_id, event_type, from_status, to_status, reason, created_at
                    )
                    VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p})
                    """,
                    (p_uuid, aid, ev_type, prev_status, new_status, reason, now_iso),
                )
                updated_count += 1
        conn.commit()
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        pgcode = str(getattr(exc, "pgcode", "") or "")
        msg_low = str(exc).lower()
        if pgcode in ("40001", "40P01") or "could not serialize" in msg_low or "deadlock detected" in msg_low:
            raise AdaptiveProposalConflictError(
                "Conflicto de concurrencia transaccional al aplicar la propuesta."
            ) from exc
        raise
    finally:
        conn.close()

    return updated_count


def _sanitize_reason(reason: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(reason or "")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:500]


def accept_adaptive_proposal(
    proposal_uuid: str,
    athlete_id: str = "aaron",
    *,
    current_original_plan_hash: Optional[str] = None,
    current_source_data_hash: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Atomically transitions an applicable, non-abstained 'proposed' proposal to 'accepted'
    after verifying athlete ownership and current original_plan_hash + source_data_hash.
    """
    if not current_original_plan_hash or not current_source_data_hash:
        raise AdaptiveProposalValidationError(
            "Se requieren current_original_plan_hash y current_source_data_hash para verificar la vigencia antes de aceptar."
        )

    database.init_db()
    aid = str(athlete_id or "aaron").strip() or "aaron"
    p_uuid = str(proposal_uuid or "").strip()
    now_iso = datetime.now(timezone.utc).isoformat()

    conn = database._get_conn()
    cur = conn.cursor()
    p = database._ph(conn)
    is_pg = (p == "%s")
    for_update = " FOR UPDATE" if is_pg else ""
    try:
        if not is_pg:
            cur.execute("BEGIN IMMEDIATE")

        cur.execute(
            f"SELECT * FROM adaptive_proposals WHERE proposal_uuid = {p} AND athlete_id = {p}{for_update}",
            (p_uuid, aid),
        )
        rows = database._rows_to_dicts(cur, cur.fetchall())
        if not rows:
            raise AdaptiveProposalNotFoundError(f"Propuesta '{p_uuid}' no encontrada para el atleta '{aid}'.")

        row = rows[0]
        cur_status = str(row.get("status") or "")
        if cur_status != "proposed":
            raise AdaptiveProposalConflictError(
                f"La propuesta '{p_uuid}' está en estado '{cur_status}' y no puede aceptarse."
            )

        decision = _parse_json(row.get("decision_json"), {})
        if (
            not bool(row.get("applicable"))
            or bool(decision.get("abstained"))
            or decision.get("allowed_action") == "ABSTAIN_INSUFFICIENT_DATA"
        ):
            raise AdaptiveProposalValidationError(
                "No se puede aceptar una abstención o propuesta no aplicable."
            )

        if (
            row.get("original_plan_hash") != current_original_plan_hash
            or row.get("source_data_hash") != current_source_data_hash
        ):
            raise AdaptiveProposalValidationError(
                "La propuesta está obsoleta: el plan original o el contexto deportivo han cambiado."
            )

        cur.execute(
            f"UPDATE adaptive_proposals SET status = {p}, updated_at = {p} "
            f"WHERE proposal_uuid = {p} AND athlete_id = {p} AND status = 'proposed'",
            ("accepted", now_iso, p_uuid, aid),
        )
        if cur.rowcount != 1:
            raise AdaptiveProposalConflictError(
                f"Conflicto de concurrencia al aceptar la propuesta '{p_uuid}'."
            )

        cur.execute(
            f"""
            INSERT INTO adaptive_proposal_events (
                proposal_uuid, athlete_id, event_type, from_status, to_status, reason, created_at
            )
            VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p})
            """,
            (p_uuid, aid, "accepted", "proposed", "accepted", "Propuesta aceptada explícitamente por el atleta.", now_iso),
        )
        conn.commit()
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        pgcode = str(getattr(exc, "pgcode", "") or "")
        msg_low = str(exc).lower()
        if pgcode in ("40001", "40P01") or "could not serialize" in msg_low or "deadlock detected" in msg_low:
            raise AdaptiveProposalConflictError(
                "Conflicto de concurrencia transaccional al aplicar la propuesta."
            ) from exc
        raise
    finally:
        conn.close()

    return get_adaptive_proposal(p_uuid, athlete_id=aid) or {}


def reject_adaptive_proposal(
    proposal_uuid: str,
    athlete_id: str = "aaron",
    reason: str = "",
) -> Dict[str, Any]:
    """
    Atomically transitions a 'proposed' proposal to 'rejected' with a mandatory sanitized reason.
    """
    clean_reason = _sanitize_reason(reason)
    if not clean_reason:
        raise AdaptiveProposalValidationError("El motivo de rechazo es obligatorio y no puede estar vacío.")

    database.init_db()
    aid = str(athlete_id or "aaron").strip() or "aaron"
    p_uuid = str(proposal_uuid or "").strip()
    now_iso = datetime.now(timezone.utc).isoformat()

    conn = database._get_conn()
    cur = conn.cursor()
    p = database._ph(conn)
    is_pg = (p == "%s")
    for_update = " FOR UPDATE" if is_pg else ""
    try:
        if not is_pg:
            cur.execute("BEGIN IMMEDIATE")

        cur.execute(
            f"SELECT * FROM adaptive_proposals WHERE proposal_uuid = {p} AND athlete_id = {p}{for_update}",
            (p_uuid, aid),
        )
        rows = database._rows_to_dicts(cur, cur.fetchall())
        if not rows:
            raise AdaptiveProposalNotFoundError(f"Propuesta '{p_uuid}' no encontrada para el atleta '{aid}'.")

        cur_status = str(rows[0].get("status") or "")
        if cur_status != "proposed":
            raise AdaptiveProposalConflictError(
                f"La propuesta '{p_uuid}' está en estado '{cur_status}' y no puede rechazarse."
            )

        cur.execute(
            f"UPDATE adaptive_proposals SET status = {p}, updated_at = {p} "
            f"WHERE proposal_uuid = {p} AND athlete_id = {p} AND status = 'proposed'",
            ("rejected", now_iso, p_uuid, aid),
        )
        if cur.rowcount != 1:
            raise AdaptiveProposalConflictError(
                f"Conflicto de concurrencia al rechazar la propuesta '{p_uuid}'."
            )

        cur.execute(
            f"""
            INSERT INTO adaptive_proposal_events (
                proposal_uuid, athlete_id, event_type, from_status, to_status, reason, created_at
            )
            VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p})
            """,
            (p_uuid, aid, "rejected", "proposed", "rejected", clean_reason, now_iso),
        )
        conn.commit()
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        pgcode = str(getattr(exc, "pgcode", "") or "")
        msg_low = str(exc).lower()
        if pgcode in ("40001", "40P01") or "could not serialize" in msg_low or "deadlock detected" in msg_low:
            raise AdaptiveProposalConflictError(
                "Conflicto de concurrencia transaccional al aplicar la propuesta."
            ) from exc
        raise
    finally:
        conn.close()

    return get_adaptive_proposal(p_uuid, athlete_id=aid) or {}


def apply_adaptive_proposal(
    proposal_uuid: str,
    athlete_id: str = "aaron",
    *,
    current_source_data_hash: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Transactionally applies an explicitly 'accepted' adaptive proposal onto locked_weekly_plan
    inside a single DB transaction (updating adaptive_proposals, app_settings['locked_weekly_plan'],
    and adaptive_proposal_events atomically) after re-verifying BOTH original_plan_hash and
    current_source_data_hash. Rolls back everything on any failure.
    """
    if not current_source_data_hash or not str(current_source_data_hash).strip():
        raise AdaptiveProposalValidationError(
            "Se requiere current_source_data_hash verificado desde el contexto actual para aplicar la propuesta."
        )

    database.init_db()
    aid = str(athlete_id or "aaron").strip() or "aaron"
    p_uuid = str(proposal_uuid or "").strip()
    now_iso = datetime.now(timezone.utc).isoformat()

    conn = database._get_conn()
    cur = conn.cursor()
    p = database._ph(conn)
    is_pg = (p == "%s")
    for_update = " FOR UPDATE" if is_pg else ""
    try:
        if not is_pg:
            cur.execute("BEGIN IMMEDIATE")

        cur.execute(
            f"SELECT * FROM adaptive_proposals WHERE proposal_uuid = {p} AND athlete_id = {p}{for_update}",
            (p_uuid, aid),
        )
        rows = database._rows_to_dicts(cur, cur.fetchall())
        if not rows:
            raise AdaptiveProposalNotFoundError(f"Propuesta '{p_uuid}' no encontrada para el atleta '{aid}'.")

        row = rows[0]
        cur_status = str(row.get("status") or "")
        if cur_status == "applied":
            raise AdaptiveProposalConflictError(f"La propuesta '{p_uuid}' ya fue aplicada anteriormente.")
        if cur_status != "accepted":
            raise AdaptiveProposalConflictError(
                f"Solo se pueden aplicar propuestas aceptadas (estado actual: '{cur_status}')."
            )

        decision = _parse_json(row.get("decision_json"), {})
        if (
            not bool(row.get("applicable"))
            or bool(decision.get("abstained"))
            or decision.get("allowed_action") == "ABSTAIN_INSUFFICIENT_DATA"
        ):
            raise AdaptiveProposalValidationError("No se puede aplicar una abstención o propuesta no aplicable.")

        if row.get("source_data_hash") != str(current_source_data_hash).strip():
            raise AdaptiveProposalValidationError(
                "El contexto deportivo (source_data_hash) ha cambiado después de aceptar la propuesta."
            )

        diffs = _parse_json(row.get("diffs_json"), [])
        if not isinstance(diffs, list) or not diffs:
            raise AdaptiveProposalValidationError("La propuesta no contiene diffs válidos para aplicar.")

        proposed_plan = _parse_json(row.get("proposed_plan_json"), None)
        if not isinstance(proposed_plan, dict) or not isinstance(proposed_plan.get("dias"), list):
            raise AdaptiveProposalValidationError("La propuesta carece de proposed_plan válido.")
        proposed_by_date = {
            str(d.get("fecha")): d
            for d in proposed_plan["dias"]
            if isinstance(d, dict) and d.get("fecha")
        }

        # Load and lock current locked_weekly_plan in the SAME transaction
        cur.execute(f"SELECT value FROM app_settings WHERE key = {p}{for_update}", ("locked_weekly_plan",))
        setting_row = cur.fetchone()
        if not setting_row or not setting_row[0]:
            raise AdaptiveProposalValidationError("No existe un calendario locked_weekly_plan para aplicar la propuesta.")
        raw_current_plan = str(setting_row[0])
        current_plan = json.loads(raw_current_plan)
        if not isinstance(current_plan, dict) or not isinstance(current_plan.get("dias"), list):
            raise AdaptiveProposalValidationError("El calendario locked_weekly_plan tiene formato inválido.")

        current_hash = adaptive_plan.compute_plan_hash(current_plan)
        if current_hash != row.get("original_plan_hash"):
            raise AdaptiveProposalValidationError(
                "El calendario locked_weekly_plan cambió después de generar/aceptar la propuesta (hash incompatible)."
            )

        updated_plan = copy.deepcopy(current_plan)
        days_by_date = {
            str(d.get("fecha")): d
            for d in updated_plan["dias"]
            if isinstance(d, dict) and d.get("fecha")
        }

        for diff in diffs:
            if not isinstance(diff, dict) or not diff.get("fecha") or not isinstance(diff.get("after"), dict):
                raise AdaptiveProposalValidationError("Diff inválido o incompleto en la propuesta.")
            fecha = str(diff["fecha"])
            target_day = days_by_date.get(fecha)
            if target_day is None:
                raise AdaptiveProposalValidationError(f"La fecha '{fecha}' del diff no existe en locked_weekly_plan.")

            if target_day.get("completado") or target_day.get("cancelado"):
                raise AdaptiveProposalValidationError(
                    f"No se puede modificar la sesión del {fecha}: está completada o cancelada."
                )
            tipo = str(target_day.get("tipo") or "")
            if tipo in ("Descanso", "Carrera Objetivo"):
                raise AdaptiveProposalValidationError(
                    f"No se puede modificar la sesión protegida '{tipo}' del {fecha}."
                )

            before = diff.get("before") or {}
            if before.get("titulo") is not None and target_day.get("titulo") != before.get("titulo"):
                raise AdaptiveProposalValidationError(f"Incompatibilidad de título en {fecha} antes de aplicar.")
            if before.get("duracion_min") is not None and target_day.get("duracion_min") != before.get("duracion_min"):
                raise AdaptiveProposalValidationError(f"Incompatibilidad de duración en {fecha} antes de aplicar.")

            after = diff["after"]
            for field in ("titulo", "duracion_min", "distancia_km", "zona_objetivo"):
                if field in after:
                    target_day[field] = after[field]
            prop_day = proposed_by_date.get(fecha)
            if isinstance(prop_day, dict):
                if "detalle" in prop_day:
                    target_day["detalle"] = prop_day["detalle"]
                if "tipo" in prop_day and prop_day["tipo"] in ("Carrera", "Ciclismo", "Fuerza", "Descanso"):
                    target_day["tipo"] = prop_day["tipo"]

        cur.execute(
            f"UPDATE adaptive_proposals SET status = {p}, updated_at = {p} "
            f"WHERE proposal_uuid = {p} AND athlete_id = {p} AND status = 'accepted'",
            ("applied", now_iso, p_uuid, aid),
        )
        if cur.rowcount != 1:
            raise AdaptiveProposalConflictError(
                f"Conflicto de concurrencia al marcar como aplicada la propuesta '{p_uuid}'."
            )

        updated_plan_json = json.dumps(updated_plan, ensure_ascii=False)
        cur.execute(
            f"UPDATE app_settings SET value = {p} WHERE key = {p} AND value = {p}",
            (updated_plan_json, "locked_weekly_plan", raw_current_plan),
        )
        if cur.rowcount != 1:
            raise AdaptiveProposalConflictError(
                "Conflicto de concurrencia: el calendario locked_weekly_plan cambió durante la aplicación."
            )

        cur.execute(
            f"""
            INSERT INTO adaptive_proposal_events (
                proposal_uuid, athlete_id, event_type, from_status, to_status, reason, created_at
            )
            VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p})
            """,
            (
                p_uuid,
                aid,
                "applied",
                "accepted",
                "applied",
                f"Propuesta aplicada al calendario semanal ({len(diffs)} cambios).",
                now_iso,
            ),
        )
        conn.commit()
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        pgcode = str(getattr(exc, "pgcode", "") or "")
        msg_low = str(exc).lower()
        if pgcode in ("40001", "40P01") or "could not serialize" in msg_low or "deadlock detected" in msg_low:
            raise AdaptiveProposalConflictError(
                "Conflicto de concurrencia transaccional al aplicar la propuesta."
            ) from exc
        raise
    finally:
        conn.close()

    return {
        "applied": True,
        "proposal": get_adaptive_proposal(p_uuid, athlete_id=aid),
        "updated_plan": updated_plan,
        "changes_applied": len(diffs),
    }


def _is_run_stale(row: Dict[str, Any], now_dt: datetime, stale_after_seconds: int) -> bool:
    if str(row.get("status") or "") != "running":
        return False
    raw_ts = row.get("updated_at") or row.get("created_at")
    if not raw_ts:
        return True
    try:
        ts = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return (now_dt - ts).total_seconds() >= max(1, int(stale_after_seconds))
    except Exception:
        return True


def claim_autonomous_run(
    *,
    athlete_id: str = "aaron",
    trigger_source: str,
    week_start: str,
    source_data_hash: str,
    original_plan_hash: str,
    stale_after_seconds: int = 180,
) -> Dict[str, Any]:
    """
    Atomically claims an execution slot for (athlete_id, week_start, source_data_hash, original_plan_hash).
    - Recovers stale 'running' locks older than `stale_after_seconds` so crashed invocations never
      block future evaluations permanently.
    - Returns {"claimed": True, "run_uuid": ...} for the winning concurrent caller,
      or {"claimed": False, "existing_run": ..., "existing_status": ...} when active or completed.
    """
    import uuid as _uuid_mod
    database.init_db()
    aid = str(athlete_id or "aaron").strip() or "aaron"
    w_start = str(week_start)[:10]
    s_hash = str(source_data_hash or "").strip()
    p_hash = str(original_plan_hash or "").strip()
    dedup_key = f"{aid}:{w_start}:{s_hash}:{p_hash}"
    run_uuid = str(_uuid_mod.uuid4())
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()

    conn = database._get_conn()
    cur = conn.cursor()
    p = database._ph(conn)
    is_pg = (p == "%s")
    try:
        if not is_pg:
            cur.execute("BEGIN IMMEDIATE")

        for_update = " FOR UPDATE" if is_pg else ""
        cur.execute(
            f"SELECT * FROM adaptive_coach_runs WHERE dedup_key = {p}{for_update}",
            (dedup_key,),
        )
        existing = database._rows_to_dicts(cur, cur.fetchall())
        if existing:
            row = existing[0]
            row_status = str(row.get("status") or "")
            if row_status in ("failed", "expired") or _is_run_stale(row, now_dt, stale_after_seconds):
                new_status = "expired" if row_status == "running" else row_status
                stale_reason = "stale_lock_recovered" if row_status == "running" else (row.get("reason") or "retry_reclaimed")
                cur.execute(
                    f"""
                    UPDATE adaptive_coach_runs
                    SET status = {p}, dedup_key = {p}, reason = {p}, updated_at = {p}
                    WHERE run_uuid = {p} AND dedup_key = {p}
                    """,
                    (new_status, f"{new_status}:{row['run_uuid']}", _sanitize_reason(stale_reason)[:300], now_iso, row["run_uuid"], dedup_key),
                )
            else:
                conn.commit()
                return {
                    "claimed": False,
                    "dedup_key": dedup_key,
                    "run_uuid": row.get("run_uuid"),
                    "existing_status": row_status,
                    "existing_run": row,
                }

        on_conflict = " ON CONFLICT (dedup_key) DO NOTHING" if is_pg else ""
        cur.execute(
            f"""
            INSERT INTO adaptive_coach_runs (
                run_uuid, dedup_key, athlete_id, trigger_source, week_start,
                source_data_hash, original_plan_hash, status, proposal_uuid, reason,
                created_at, updated_at
            )
            VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}){on_conflict}
            """,
            (
                run_uuid,
                dedup_key,
                aid,
                str(trigger_source or "unknown")[:64],
                w_start,
                s_hash,
                p_hash,
                "running",
                None,
                None,
                now_iso,
                now_iso,
            ),
        )
        if is_pg and getattr(cur, "rowcount", 1) == 0:
            cur.execute(
                f"SELECT * FROM adaptive_coach_runs WHERE dedup_key = {p}",
                (dedup_key,),
            )
            race_rows = database._rows_to_dicts(cur, cur.fetchall())
            if not race_rows:
                raw_c, raw_sqlite, rel_cb = database._acquire_raw_conn()
                try:
                    r_cur = raw_c.cursor()
                    r_ph = "?" if raw_sqlite else "%s"
                    r_cur.execute(
                        f"SELECT * FROM adaptive_coach_runs WHERE dedup_key = {r_ph}",
                        (dedup_key,),
                    )
                    race_rows = database._rows_to_dicts(r_cur, r_cur.fetchall())
                finally:
                    try:
                        rel_cb(raw_c)
                    except Exception:
                        pass
            conn.commit()
            return {"claimed": False, "dedup_key": dedup_key, "existing_run": race_rows[0] if race_rows else None}

        conn.commit()
        return {"claimed": True, "run_uuid": run_uuid, "dedup_key": dedup_key}
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        if "unique" in str(exc).lower() or "integrity" in str(exc).lower():
            return {"claimed": False, "dedup_key": dedup_key, "existing_run": None}
        raise
    finally:
        conn.close()


def finalize_autonomous_run(
    run_uuid: str,
    *,
    status: str,
    proposal_uuid: Optional[str] = None,
    reason: Optional[str] = None,
    release_dedup_on_failure: bool = False,
) -> None:
    database.init_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = database._get_conn()
    cur = conn.cursor()
    p = database._ph(conn)
    try:
        if release_dedup_on_failure:
            cur.execute(
                f"""
                UPDATE adaptive_coach_runs
                SET status = {p}, dedup_key = {p}, proposal_uuid = {p}, reason = {p}, updated_at = {p}
                WHERE run_uuid = {p}
                """,
                (status, f"failed:{run_uuid}", proposal_uuid, _sanitize_reason(reason or "")[:300], now_iso, run_uuid),
            )
        else:
            cur.execute(
                f"""
                UPDATE adaptive_coach_runs
                SET status = {p}, proposal_uuid = {p}, reason = {p}, updated_at = {p}
                WHERE run_uuid = {p}
                """,
                (status, proposal_uuid, _sanitize_reason(reason or "")[:300] if reason else None, now_iso, run_uuid),
            )
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def recover_stale_autonomous_runs(stale_after_seconds: int = 180) -> int:
    """
    Marks any stuck 'running' rows older than `stale_after_seconds` as 'expired'
    and releases their dedup_key so future evaluations are never blocked.
    """
    database.init_db()
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    conn = database._get_conn()
    cur = conn.cursor()
    p = database._ph(conn)
    recovered = 0
    try:
        cur.execute(
            f"SELECT run_uuid, status, created_at, updated_at FROM adaptive_coach_runs WHERE status = {p}",
            ("running",),
        )
        rows = database._rows_to_dicts(cur, cur.fetchall())
        for row in rows:
            if _is_run_stale(row, now_dt, stale_after_seconds):
                ruid = str(row["run_uuid"])
                cur.execute(
                    f"""
                    UPDATE adaptive_coach_runs
                    SET status = {p}, dedup_key = {p}, reason = {p}, updated_at = {p}
                    WHERE run_uuid = {p} AND status = {p}
                    """,
                    ("expired", f"expired:{ruid}", "stale_lock_recovered", now_iso, ruid, "running"),
                )
                recovered += max(0, getattr(cur, "rowcount", 1) or 0)
        conn.commit()
        return recovered
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def list_autonomous_runs(
    athlete_id: str = "aaron",
    week_start: Optional[str] = None,
    limit: int = 20,
) -> List[Dict[str, Any]]:
    database.init_db()
    aid = str(athlete_id or "aaron").strip() or "aaron"
    lim = max(1, min(100, int(limit)))
    conn = database._get_conn()
    cur = conn.cursor()
    p = database._ph(conn)
    try:
        if week_start:
            cur.execute(
                f"""
                SELECT * FROM adaptive_coach_runs
                WHERE athlete_id = {p} AND week_start = {p}
                ORDER BY created_at DESC, id DESC
                LIMIT {p}
                """,
                (aid, str(week_start)[:10], lim),
            )
        else:
            cur.execute(
                f"""
                SELECT * FROM adaptive_coach_runs
                WHERE athlete_id = {p}
                ORDER BY created_at DESC, id DESC
                LIMIT {p}
                """,
                (aid, lim),
            )
        return database._rows_to_dicts(cur, cur.fetchall())
    finally:
        conn.close()
