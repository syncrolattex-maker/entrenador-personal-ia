"""
scripts/validate_garmin_staging.py — Staging validation runner (STRICTLY READ-ONLY).
1. Verifies real PostgreSQL connectivity and runs tests/test_postgres_garmin_locks.py.
2. Runs Garmin Connect read-only audit with an active HTTP guard blocking POST/PUT/PATCH/DELETE.
Never prints credentials, connection strings, tokens, or cookies.
"""
import json
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import database
import garmin_client


class ReadOnlyHttpGuard:
    """Wraps a Garmin client and blocks every non-GET HTTP method at runtime."""

    def __init__(self, inner_client):
        self._inner = inner_client
        self.counts = {"GET": 0, "POST": 0, "PUT": 0, "PATCH": 0, "DELETE": 0}
        self.blocked_attempts = []

    def connectapi(self, path: str, method: str = "GET", **kwargs):
        m = str(method or "GET").upper()
        if m != "GET":
            self.blocked_attempts.append({"method": m, "path": path})
            raise RuntimeError(f"BLOCKED_WRITE_METHOD: {m} {path} is forbidden during read-only staging audit.")
        self.counts["GET"] += 1
        return self._inner.connectapi(path, method="GET", **kwargs)

    def get_workouts(self, start: int = 0, limit: int = 100):
        self.counts["GET"] += 1
        return self._inner.get_workouts(start=start, limit=limit)

    def get_scheduled_workouts(self, start_date: str, end_date: str):
        self.counts["GET"] += 1
        return self._inner.get_scheduled_workouts(start_date, end_date)

    def upload_workout(self, *args, **kwargs):
        self.blocked_attempts.append({"method": "POST", "path": "/workout-service/workout"})
        raise RuntimeError("BLOCKED_WRITE_METHOD: upload_workout is forbidden.")

    def schedule_workout(self, *args, **kwargs):
        self.blocked_attempts.append({"method": "POST", "path": "/workout-service/schedule"})
        raise RuntimeError("BLOCKED_WRITE_METHOD: schedule_workout is forbidden.")


def check_postgres_staging() -> dict:
    has_url = bool(os.getenv("DATABASE_URL", "").strip())
    if not has_url:
        return {
            "status": "unavailable",
            "reason": "DATABASE_URL no configurado en el entorno.",
            "pg_version": None,
            "tests_ran": 0,
            "tests_passed": 0,
        }

    try:
        conn = database._get_conn()
        is_sqlite = getattr(conn, "_is_sqlite", False)
        if is_sqlite:
            conn.close()
            return {
                "status": "unavailable",
                "reason": "database._get_conn() resolvió a SQLite en lugar de PostgreSQL.",
                "pg_version": None,
                "tests_ran": 0,
                "tests_passed": 0,
            }
        cur = conn.cursor()
        cur.execute("SELECT version()")
        pg_ver = cur.fetchone()[0]
        conn.close()
    except Exception as exc:
        return {
            "status": "error",
            "reason": f"Error conectando a PostgreSQL: {type(exc).__name__}",
            "pg_version": None,
            "tests_ran": 0,
            "tests_passed": 0,
        }

    suite = unittest.defaultTestLoader.loadTestsFromName("tests.test_postgres_garmin_locks")
    res = unittest.TextTestRunner(verbosity=2).run(suite)
    return {
        "status": "ok" if res.wasSuccessful() else "failed",
        "pg_version": str(pg_ver),
        "tests_ran": res.testsRun,
        "tests_passed": res.testsRun - len(res.failures) - len(res.errors) - len(res.skipped),
        "failures": len(res.failures),
        "errors": len(res.errors),
        "skipped": len(res.skipped),
    }


def check_garmin_readonly_staging() -> dict:
    adapter = garmin_client._get_active_write_adapter()
    if not adapter:
        return {
            "status": "unavailable",
            "reason": "No hay sesión OAuth Garmin activa (.garmin_tokens / garmin_oauth_tokens_json ausentes).",
            "http_counts": {"GET": 0, "POST": 0, "PUT": 0, "PATCH": 0, "DELETE": 0},
            "blocked_write_attempts": 0,
        }

    guard = ReadOnlyHttpGuard(adapter["client"])
    guarded_adapter = {"kind": adapter["kind"], "client": guard}
    audit = garmin_client.audit_garmin_duplicates_readonly(adapter=guarded_adapter, days_window=30)

    local_rows = database.list_garmin_workout_syncs(garmin_client._get_garmin_account_id())
    unknown_rows = [r.get("local_session_id") for r in local_rows if r.get("upload_status") == "unknown" or r.get("schedule_status") == "unknown"]
    review_rows = [r.get("local_session_id") for r in local_rows if r.get("upload_status") == "needs_review" or r.get("schedule_status") == "needs_review"]

    return {
        "status": audit.get("status"),
        "http_counts": guard.counts,
        "blocked_write_attempts": len(guard.blocked_attempts),
        "total_garmin_templates": audit.get("total_garmin_templates", 0),
        "total_garmin_schedules": audit.get("total_garmin_schedules", 0),
        "duplicate_templates_count": len(audit.get("duplicate_templates", [])),
        "duplicate_schedules_count": len(audit.get("duplicate_schedules", [])),
        "local_without_garmin_count": len(audit.get("local_without_garmin", [])),
        "unmatched_templates_count": len(audit.get("unmatched_templates", [])),
        "unmatched_schedules_count": len(audit.get("unmatched_schedules", [])),
        "hash_mismatches_count": len(audit.get("hash_mismatches", [])),
        "unknown_sessions": unknown_rows,
        "needs_review_sessions": review_rows,
        "audit": audit,
    }


if __name__ == "__main__":
    out = {
        "postgresql": check_postgres_staging(),
        "garmin_readonly": check_garmin_readonly_staging(),
    }
    print(json.dumps(out, indent=2, ensure_ascii=False))
