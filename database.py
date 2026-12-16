import os
import hashlib
import json
import math
import re
import time
import sqlite3
import threading
import contextvars
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple
import perf_monitor

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

LOCAL_DB_PATH = (
    Path("/tmp/aaronfit.db")
    if os.getenv("VERCEL")
    else Path(__file__).parent / "data" / "aaronfit.db"
)

_PG_POOL = None
_PG_POOL_LOCK = threading.Lock()
_INIT_DB_LOCK = threading.Lock()
_PG_INIT_ADVISORY_LOCK_SQL = "SELECT pg_advisory_lock(hashtext('aaronfit_init_db_v1'))"
_PG_INIT_ADVISORY_UNLOCK_SQL = "SELECT pg_advisory_unlock(hashtext('aaronfit_init_db_v1'))"
_SESSION_CONN_VAR: contextvars.ContextVar[Optional[Any]] = contextvars.ContextVar(
    "aaronfit_db_session_conn", default=None
)


def _is_pg_conn_in_error(raw_conn) -> bool:
    """Returns True when a PostgreSQL connection is in an aborted transaction (INERROR)."""
    if raw_conn is None:
        return False
    try:
        status_fn = getattr(raw_conn, "get_transaction_status", None)
        if callable(status_fn):
            # psycopg2.extensions.TRANSACTION_STATUS_INERROR == 3
            return status_fn() == 3
        info = getattr(raw_conn, "info", None)
        if info is not None:
            tx_status = getattr(info, "transaction_status", None)
            if tx_status is not None:
                return getattr(tx_status, "value", tx_status) == 3 or str(tx_status).endswith("INERROR")
    except Exception:
        pass
    return False


def rollback_session_if_in_error() -> bool:
    """Rolls back the active db_session connection ONLY if it is in PostgreSQL INERROR state."""
    slot = _SESSION_CONN_VAR.get()
    if isinstance(slot, dict):
        proxy = slot.get("proxy")
        if proxy is not None and not getattr(proxy, "_is_sqlite", False):
            if _is_pg_conn_in_error(getattr(proxy, "_raw", None)):
                try:
                    proxy.rollback()
                except Exception:
                    pass
                return True
    return False


class _TimedCursor:
    """Thin cursor proxy that records SQL execution timing per request."""
    def __init__(self, cur):
        self._cur = cur

    def execute(self, sql, params=None):
        t0 = time.perf_counter()
        try:
            if params is None:
                return self._cur.execute(sql)
            return self._cur.execute(sql, params)
        finally:
            perf_monitor.add_metric("sql_ms", (time.perf_counter() - t0) * 1000.0, count_key="sql_count")

    def executemany(self, sql, seq_of_params):
        t0 = time.perf_counter()
        try:
            return self._cur.executemany(sql, seq_of_params)
        finally:
            perf_monitor.add_metric("sql_ms", (time.perf_counter() - t0) * 1000.0, count_key="sql_count")

    def __getattr__(self, name):
        return getattr(self._cur, name)

    def __iter__(self):
        return iter(self._cur)


class _PooledConnProxy:
    """Connection proxy supporting request-scoped reuse and pool return on close."""
    def __init__(self, raw_conn, is_sqlite: bool, is_session: bool = False, release_cb=None):
        self._raw = raw_conn
        self._is_sqlite = is_sqlite
        self._is_session = is_session
        self._release_cb = release_cb
        self._closed = False

    def cursor(self):
        return _TimedCursor(self._raw.cursor())

    def commit(self):
        return self._raw.commit()

    def rollback(self):
        return self._raw.rollback()

    def close(self):
        if self._is_session or self._closed:
            return
        self._closed = True
        if self._release_cb:
            self._release_cb(self._raw)
        else:
            try:
                self._raw.close()
            except Exception:
                pass

    def __getattr__(self, name):
        return getattr(self._raw, name)


def _use_postgres() -> bool:
    return bool(DATABASE_URL and DATABASE_URL.startswith(("postgres://", "postgresql://")))


def _get_pg_pool():
    global _PG_POOL
    if _PG_POOL is not None:
        return _PG_POOL
    with _PG_POOL_LOCK:
        if _PG_POOL is not None:
            return _PG_POOL
        try:
            from psycopg2 import pool as pg_pool
            max_pg_conns = 2 if os.getenv("VERCEL") else 4
            _PG_POOL = pg_pool.ThreadedConnectionPool(
                minconn=0,
                maxconn=max_pg_conns,
                dsn=DATABASE_URL,
                connect_timeout=8,
            )
            return _PG_POOL
        except Exception as e:
            print(f"[DB] ThreadedConnectionPool init fallback: {e}")
            return None


def _acquire_raw_conn() -> Tuple[Any, bool, Any]:
    t0 = time.perf_counter()
    if _use_postgres():
        pg_pool = _get_pg_pool()
        if pg_pool is not None:
            try:
                raw = pg_pool.getconn()
                # Verify connection is alive and not in aborted state
                if getattr(raw, "closed", 0):
                    pg_pool.putconn(raw, close=True)
                    raw = pg_pool.getconn()
                elif _is_pg_conn_in_error(raw):
                    try:
                        raw.rollback()
                    except Exception:
                        pg_pool.putconn(raw, close=True)
                        raw = pg_pool.getconn()
                perf_monitor.add_metric("db_connect_ms", (time.perf_counter() - t0) * 1000.0, count_key="db_connect_count")

                def _release_pg(c):
                    try:
                        if getattr(c, "closed", 0):
                            pg_pool.putconn(c, close=True)
                        else:
                            try:
                                c.rollback()
                            except Exception:
                                pass
                            pg_pool.putconn(c)
                    except Exception:
                        pass

                return raw, False, _release_pg
            except Exception as pool_err:
                print(f"[DB] Pool acquire warning: {pool_err}")
        try:
            import psycopg
            raw = psycopg.connect(DATABASE_URL)
            perf_monitor.add_metric("db_connect_ms", (time.perf_counter() - t0) * 1000.0, count_key="db_connect_count")
            return raw, False, lambda c: c.close()
        except ImportError:
            try:
                import psycopg2
                raw = psycopg2.connect(DATABASE_URL)
                perf_monitor.add_metric("db_connect_ms", (time.perf_counter() - t0) * 1000.0, count_key="db_connect_count")
                return raw, False, lambda c: c.close()
            except ImportError:
                print("[DB] psycopg/psycopg2 not installed, falling back to SQLite.")
    LOCAL_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    raw = sqlite3.connect(str(LOCAL_DB_PATH), check_same_thread=False)
    raw.row_factory = sqlite3.Row
    perf_monitor.add_metric("db_connect_ms", (time.perf_counter() - t0) * 1000.0, count_key="db_connect_count")
    return raw, True, lambda c: c.close()


@contextmanager
def db_session():
    """
    Lazy request-scoped DB session:
    - Acquires a pooled connection only if the request actually touches the DB (0ms on cache hits).
    - Reuses that single connection across all database.py calls in the request.
    """
    existing = _SESSION_CONN_VAR.get()
    if existing is not None:
        yield existing
        return
    slot: Dict[str, Any] = {"proxy": None, "thread_id": None}
    token = _SESSION_CONN_VAR.set(slot)
    try:
        yield slot
    finally:
        _SESSION_CONN_VAR.reset(token)
        proxy = slot.get("proxy")
        if proxy is not None:
            proxy._is_session = False
            proxy.close()


def is_postgres_active() -> bool:
    if not _use_postgres():
        return False
    conn = _get_conn()
    active = not getattr(conn, "_is_sqlite", isinstance(conn, sqlite3.Connection))
    conn.close()
    return active


def _get_conn():
    session_slot = _SESSION_CONN_VAR.get()
    if isinstance(session_slot, dict):
        cur_tid = threading.get_ident()
        existing_proxy = session_slot.get("proxy")
        if existing_proxy is not None:
            # Reuse if Postgres or same thread for SQLite
            if not existing_proxy._is_sqlite or session_slot.get("thread_id") == cur_tid:
                if not existing_proxy._is_sqlite and _is_pg_conn_in_error(existing_proxy._raw):
                    try:
                        existing_proxy.rollback()
                    except Exception:
                        pass
                perf_monitor.inc_counter("db_reused_count", 1)
                return existing_proxy
        else:
            raw, is_sqlite, release_cb = _acquire_raw_conn()
            proxy = _PooledConnProxy(raw, is_sqlite=is_sqlite, is_session=True, release_cb=release_cb)
            session_slot["proxy"] = proxy
            session_slot["thread_id"] = cur_tid
            return proxy
    raw, is_sqlite, release_cb = _acquire_raw_conn()
    return _PooledConnProxy(raw, is_sqlite=is_sqlite, is_session=False, release_cb=release_cb)


_DB_INITIALIZED = False


def _ensure_coach_tables(cur, id_col: str) -> None:
    """Idempotently creates Gemini Coach v1 tables and indexes without touching historical data."""
    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS coach_memory (
            id {id_col},
            athlete_id TEXT NOT NULL DEFAULT 'aaron',
            memory_version INTEGER NOT NULL DEFAULT 1,
            memory_hash TEXT NOT NULL,
            confirmed_profile_json TEXT,
            active_goals_json TEXT,
            aaronfit_history_summary_json TEXT,
            pending_hypotheses_json TEXT,
            updated_at TEXT NOT NULL,
            UNIQUE (athlete_id)
        )
    """)
    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS coach_interactions (
            id {id_col},
            athlete_id TEXT NOT NULL DEFAULT 'aaron',
            interaction_type TEXT NOT NULL,
            question_summary TEXT,
            recommendation_json TEXT,
            evidences_json TEXT,
            source_mode TEXT NOT NULL,
            source_data_hash TEXT NOT NULL,
            confidence_level TEXT,
            valid_until TEXT,
            created_at TEXT NOT NULL
        )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_coach_interactions_athlete_created "
        "ON coach_interactions(athlete_id, created_at DESC)"
    )


def _ensure_adaptive_tables(cur, id_col: str) -> None:
    """Idempotently creates Adaptive Coach v1 proposal and event tables without touching historical data."""
    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS adaptive_proposals (
            id {id_col},
            proposal_uuid TEXT NOT NULL UNIQUE,
            idempotency_key TEXT NOT NULL UNIQUE,
            athlete_id TEXT NOT NULL DEFAULT 'aaron',
            week_start TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'proposed',
            applicable INTEGER NOT NULL DEFAULT 1,
            triggered_rule_id TEXT NOT NULL,
            rules_version TEXT NOT NULL,
            source_data_hash TEXT NOT NULL,
            original_plan_hash TEXT NOT NULL,
            original_plan_json TEXT NOT NULL,
            proposed_plan_json TEXT,
            diffs_json TEXT NOT NULL,
            decision_json TEXT NOT NULL,
            evidences_json TEXT NOT NULL,
            limitations_json TEXT NOT NULL,
            confidence_level TEXT NOT NULL,
            volume_delta_pct REAL NOT NULL DEFAULT 0.0,
            explanation_json TEXT,
            explanation_source_mode TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    if id_col.startswith("SERIAL"):
        cur.execute("ALTER TABLE adaptive_proposals ADD COLUMN IF NOT EXISTS explanation_json TEXT")
        cur.execute("ALTER TABLE adaptive_proposals ADD COLUMN IF NOT EXISTS explanation_source_mode TEXT")
    else:
        cur.execute("PRAGMA table_info(adaptive_proposals)")
        existing_cols = {str(r[1]) for r in cur.fetchall()}
        if "explanation_json" not in existing_cols:
            cur.execute("ALTER TABLE adaptive_proposals ADD COLUMN explanation_json TEXT")
        if "explanation_source_mode" not in existing_cols:
            cur.execute("ALTER TABLE adaptive_proposals ADD COLUMN explanation_source_mode TEXT")
    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS adaptive_proposal_events (
            id {id_col},
            proposal_uuid TEXT NOT NULL,
            athlete_id TEXT NOT NULL DEFAULT 'aaron',
            event_type TEXT NOT NULL,
            from_status TEXT,
            to_status TEXT NOT NULL,
            reason TEXT,
            created_at TEXT NOT NULL
        )
    """)
    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS adaptive_coach_runs (
            id {id_col},
            run_uuid TEXT NOT NULL UNIQUE,
            dedup_key TEXT NOT NULL UNIQUE,
            athlete_id TEXT NOT NULL DEFAULT 'aaron',
            trigger_source TEXT NOT NULL,
            week_start TEXT NOT NULL,
            source_data_hash TEXT NOT NULL,
            original_plan_hash TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'running',
            proposal_uuid TEXT,
            reason TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_adaptive_proposals_athlete_week "
        "ON adaptive_proposals(athlete_id, week_start, status)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_adaptive_events_proposal "
        "ON adaptive_proposal_events(proposal_uuid, created_at)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_adaptive_runs_athlete_week "
        "ON adaptive_coach_runs(athlete_id, week_start, created_at)"
    )


def _table_exists(cur, is_pg: bool, table_name: str) -> bool:
    """Checks whether a table exists in PostgreSQL or SQLite without aborting the transaction."""
    if is_pg:
        cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{table_name}",))
    else:
        cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,))
    row = cur.fetchone()
    return bool(row and row[0])


def _exec_ddl_savepoint(cur, is_pg: bool, sp_name: str, fn, label: str = "DDL") -> None:
    """Executes optional DDL inside a SAVEPOINT so a non-fatal failure never aborts the outer transaction."""
    try:
        cur.execute(f"SAVEPOINT {sp_name}")
        fn()
        cur.execute(f"RELEASE SAVEPOINT {sp_name}")
    except Exception as e:
        print(f"[DB] {label} note: {e}")
        try:
            cur.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
            cur.execute(f"RELEASE SAVEPOINT {sp_name}")
        except Exception:
            pass


def _ensure_phase6_tables(cur, id_col: str) -> None:
    """Idempotently creates Phase 6 tables (routes, privacy_zones, training_goals) in both full and incremental paths."""
    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS routes (
            id {id_col},
            name TEXT NOT NULL,
            sport_type TEXT NOT NULL,
            distance_m REAL DEFAULT 0,
            elevation_gain REAL DEFAULT 0,
            elevation_loss REAL DEFAULT 0,
            polyline_json TEXT NOT NULL,
            elevations_json TEXT,
            source_activity_id TEXT,
            created_at TEXT DEFAULT ''
        )
    """)

    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS privacy_zones (
            id {id_col},
            label TEXT NOT NULL,
            lat REAL NOT NULL,
            lon REAL NOT NULL,
            radius_m REAL DEFAULT 250,
            enabled INTEGER DEFAULT 1,
            created_at TEXT DEFAULT ''
        )
    """)

    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS training_goals (
            id {id_col},
            period TEXT NOT NULL,
            sport_type TEXT DEFAULT 'all',
            target_km REAL DEFAULT 0,
            target_sessions INTEGER DEFAULT 0,
            label TEXT DEFAULT '',
            active INTEGER DEFAULT 1,
            created_at TEXT DEFAULT ''
        )
    """)


def _ensure_multidevice_tables(cur, is_pg: bool, id_col: str) -> None:
    """Idempotent migration for Phase 2.1/2.3/3.3/4.1/6 tables and columns."""
    cols = [("user_id", "TEXT DEFAULT 'aaron'"), ("elevation_source", "TEXT DEFAULT 'device'")]
    if _table_exists(cur, is_pg, "activities"):
        if is_pg:
            for col_name, col_type in cols:
                cur.execute(f"ALTER TABLE activities ADD COLUMN IF NOT EXISTS {col_name} {col_type}")
        else:
            cur.execute("PRAGMA table_info(activities)")
            existing_cols = [r[1] for r in cur.fetchall()]
            for col_name, col_type in cols:
                if col_name not in existing_cols:
                    cur.execute(f"ALTER TABLE activities ADD COLUMN {col_name} {col_type}")

    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS device_connections (
            id {id_col},
            user_id TEXT NOT NULL DEFAULT 'aaron',
            provider TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'connected',
            account_label TEXT,
            metadata_json TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(user_id, provider)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS athlete_profiles (
            user_id TEXT PRIMARY KEY,
            age INTEGER,
            weight_kg REAL,
            height_cm REAL,
            max_hr INTEGER,
            resting_hr INTEGER,
            threshold_pace_sec_km REAL,
            ftp_w REAL,
            weekly_days_target INTEGER DEFAULT 4,
            equipment_json TEXT,
            updated_at TEXT NOT NULL
        )
    """)

    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS segments (
            id {id_col},
            name TEXT NOT NULL,
            sport_type TEXT NOT NULL,
            start_lat REAL NOT NULL,
            start_lon REAL NOT NULL,
            end_lat REAL NOT NULL,
            end_lon REAL NOT NULL,
            distance_m REAL DEFAULT 0,
            elevation_gain REAL DEFAULT 0
        )
    """)

    seg_cols = [("path_polyline_json", "TEXT"), ("user_id", "TEXT DEFAULT 'aaron'")]
    if is_pg:
        for col_name, col_type in seg_cols:
            cur.execute(f"ALTER TABLE segments ADD COLUMN IF NOT EXISTS {col_name} {col_type}")
    else:
        cur.execute("PRAGMA table_info(segments)")
        existing_seg_cols = [r[1] for r in cur.fetchall()]
        for col_name, col_type in seg_cols:
            if col_name not in existing_seg_cols:
                cur.execute(f"ALTER TABLE segments ADD COLUMN {col_name} {col_type}")

    _ensure_phase6_tables(cur, id_col)
    _ensure_user_isolation_and_oauth_v5(cur, is_pg)
    _ensure_user_isolation_and_oauth_v5(cur, is_pg)


def _add_cols_if_table_exists(cur, is_pg: bool, table_name: str, cols: List[Tuple[str, str]]) -> None:
    if not _table_exists(cur, is_pg, table_name):
        return
    if is_pg:
        for col_name, col_type in cols:
            cur.execute(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {col_name} {col_type}")
    else:
        cur.execute(f"PRAGMA table_info({table_name})")
        existing = {r[1] for r in cur.fetchall()}
        for col_name, col_type in cols:
            if col_name not in existing:
                cur.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_type}")


def _ensure_user_isolation_and_oauth_v5(cur, is_pg: bool) -> None:
    """Idempotent v5 migration: OAuth2 columns on device_connections + user_id isolation across user tables."""
    oauth_cols = [
        ("auth_type", "TEXT DEFAULT 'oauth2'"),
        ("access_token_enc", "TEXT"),
        ("refresh_token_enc", "TEXT"),
        ("expires_at", "TEXT"),
        ("external_user_id", "TEXT"),
        ("scopes", "TEXT"),
        ("last_sync_at", "TEXT"),
        ("last_error", "TEXT"),
    ]
    _add_cols_if_table_exists(cur, is_pg, "device_connections", oauth_cols)

    for tbl in (
        "routes",
        "privacy_zones",
        "training_goals",
        "gear",
        "personal_records",
        "daily_summaries",
        "daily_wellness",
        "daily_checkins",
        "activity_streams",
        "segment_efforts",
    ):
        _add_cols_if_table_exists(cur, is_pg, tbl, [("user_id", "TEXT DEFAULT 'aaron'")])

    _exec_ddl_savepoint(
        cur,
        is_pg,
        "sp_idx_dev_conn_v5",
        lambda: cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_device_connections_user_provider "
            "ON device_connections(user_id, provider)"
        ),
        "Device connections index",
    )


def init_db() -> None:
    """Creates core tables and runs independent idempotent schema migrations (Garmin + Coach + Adaptive + Multidevice + Phase 6)."""
    global _DB_INITIALIZED
    if _DB_INITIALIZED:
        return
    with _INIT_DB_LOCK:
        if _DB_INITIALIZED:
            return
        conn = _get_conn()
        cur = conn.cursor()
        is_pg = _use_postgres() and not getattr(conn, "_is_sqlite", isinstance(conn, sqlite3.Connection))
        id_col = "SERIAL PRIMARY KEY" if is_pg else "INTEGER PRIMARY KEY AUTOINCREMENT"
        ph = "%s" if is_pg else "?"
        pg_lock_acquired = False

        try:
            if is_pg:
                if _is_pg_conn_in_error(getattr(conn, "_raw", conn)):
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                cur.execute(_PG_INIT_ADVISORY_LOCK_SQL)
                pg_lock_acquired = True

            # Fast-path on Vercel cold starts: check independent Garmin, Coach, Adaptive, and Multidevice schema versions
            garmin_v3_ok = False
            coach_v1_ok = False
            adaptive_v1_ok = False
            autonomous_v1_ok = False
            multidevice_v1_ok = False
            try:
                cur.execute(
                    f"SELECT key, value FROM app_settings WHERE key IN ({ph}, {ph}, {ph}, {ph}, {ph})",
                    (
                        "schema_version_garmin_sync_v3",
                        "schema_version_coach_v1",
                        "schema_version_adaptive_v1",
                        "schema_version_autonomous_coach_v1",
                        "schema_version_multidevice_v1",
                    ),
                )
                ver_map = {str(r[0]): str(r[1]) for r in cur.fetchall()}
                garmin_v3_ok = ver_map.get("schema_version_garmin_sync_v3") == "1"
                coach_v1_ok = ver_map.get("schema_version_coach_v1") == "1"
                adaptive_v1_ok = ver_map.get("schema_version_adaptive_v1") == "2"
                autonomous_v1_ok = ver_map.get("schema_version_autonomous_coach_v1") == "1"
                multidevice_v1_ok = ver_map.get("schema_version_multidevice_v1") == "5"
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass

            if garmin_v3_ok and coach_v1_ok and adaptive_v1_ok and autonomous_v1_ok and multidevice_v1_ok:
                _DB_INITIALIZED = True
                return

            if garmin_v3_ok and (not coach_v1_ok or not adaptive_v1_ok or not autonomous_v1_ok or not multidevice_v1_ok):
                try:
                    versions_to_record: List[Tuple[str, str]] = []
                    if not coach_v1_ok:
                        _ensure_coach_tables(cur, id_col)
                        versions_to_record.append(("schema_version_coach_v1", "1"))
                    if not adaptive_v1_ok or not autonomous_v1_ok:
                        _ensure_adaptive_tables(cur, id_col)
                        versions_to_record.append(("schema_version_adaptive_v1", "2"))
                        versions_to_record.append(("schema_version_autonomous_coach_v1", "1"))
                    if not multidevice_v1_ok:
                        _ensure_multidevice_tables(cur, is_pg, id_col)
                        versions_to_record.append(("schema_version_multidevice_v1", "5"))

                    for v_key, v_val in versions_to_record:
                        cur.execute(
                            f"INSERT INTO app_settings (key, value) VALUES ({ph}, {ph}) "
                            f"ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                            (v_key, v_val),
                        )
                    conn.commit()
                    _DB_INITIALIZED = True
                    return
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    raise

            # Full-init path
            try:
                _init_db_full_schema(cur, conn, is_pg, id_col, ph)
                conn.commit()
                _DB_INITIALIZED = True
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise
        finally:
            if is_pg and pg_lock_acquired:
                try:
                    if _is_pg_conn_in_error(getattr(conn, "_raw", conn)):
                        conn.rollback()
                except Exception:
                    pass
                try:
                    cur.execute(_PG_INIT_ADVISORY_UNLOCK_SQL)
                    conn.commit()
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
            try:
                conn.close()
            except Exception:
                pass


def _init_db_full_schema(cur, conn, is_pg: bool, id_col: str, ph: str) -> None:
    """Executes the full idempotent schema creation inside init_db()."""

    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS activities (
            id {id_col},
            external_id TEXT UNIQUE NOT NULL,
            source TEXT DEFAULT 'Garmin Connect',
            sport_type TEXT NOT NULL,
            name TEXT NOT NULL,
            start_date TEXT NOT NULL,
            distance_km REAL DEFAULT 0,
            duration_min REAL DEFAULT 0,
            elevation_gain REAL DEFAULT 0,
            avg_hr INTEGER,
            max_hr INTEGER,
            calories INTEGER,
            avg_pace_str TEXT,
            aerobic_te REAL,
            polyline_json TEXT,
            relative_effort REAL,
            rpe INTEGER,
            avg_power_w REAL,
            energy_kj REAL,
            intensity_pct REAL,
            vam_mh REAL,
            moving_duration_min REAL,
            elapsed_duration_min REAL,
            avg_cadence INTEGER,
            avg_temp_c REAL,
            device_name TEXT,
            gear_id INTEGER,
            description TEXT,
            private_notes TEXT
        )
    """)

    # Safe migrations for activities
    act_new_cols = [
        ("relative_effort", "REAL"),
        ("rpe", "INTEGER"),
        ("avg_power_w", "REAL"),
        ("energy_kj", "REAL"),
        ("intensity_pct", "REAL"),
        ("vam_mh", "REAL"),
        ("moving_duration_min", "REAL"),
        ("elapsed_duration_min", "REAL"),
        ("avg_cadence", "INTEGER"),
        ("avg_temp_c", "REAL"),
        ("device_name", "TEXT"),
        ("gear_id", "INTEGER"),
        ("description", "TEXT"),
        ("private_notes", "TEXT"),
        ("elevation_loss", "REAL"),
        ("timezone", "TEXT"),
        ("strava_id", "TEXT"),
        ("raw_payload_json", "TEXT"),
        ("data_quality_json", "TEXT"),
        ("updated_at", "TEXT"),
        ("user_id", "TEXT DEFAULT 'aaron'"),
        ("elevation_source", "TEXT DEFAULT 'device'"),
    ]
    def _migrate_activities_cols():
        if is_pg:
            for col_name, col_type in act_new_cols:
                cur.execute(f"ALTER TABLE activities ADD COLUMN IF NOT EXISTS {col_name} {col_type}")
        else:
            cur.execute("PRAGMA table_info(activities)")
            existing_act_cols = [r[1] for r in cur.fetchall()]
            for col_name, col_type in act_new_cols:
                if col_name not in existing_act_cols:
                    cur.execute(f"ALTER TABLE activities ADD COLUMN {col_name} {col_type}")

    _exec_ddl_savepoint(cur, is_pg, "sp_activities_mig", _migrate_activities_cols, "Activities migration")

    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS device_connections (
            id {id_col},
            user_id TEXT NOT NULL DEFAULT 'aaron',
            provider TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'connected',
            account_label TEXT,
            metadata_json TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(user_id, provider)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS athlete_profiles (
            user_id TEXT PRIMARY KEY,
            age INTEGER,
            weight_kg REAL,
            height_cm REAL,
            max_hr INTEGER,
            resting_hr INTEGER,
            threshold_pace_sec_km REAL,
            ftp_w REAL,
            weekly_days_target INTEGER DEFAULT 4,
            equipment_json TEXT,
            updated_at TEXT NOT NULL
        )
    """)

    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS segments (
            id {id_col},
            name TEXT NOT NULL,
            sport_type TEXT NOT NULL,
            start_lat REAL NOT NULL,
            start_lon REAL NOT NULL,
            end_lat REAL NOT NULL,
            end_lon REAL NOT NULL,
            distance_m REAL DEFAULT 0,
            elevation_gain REAL DEFAULT 0
        )
    """)

    seg_cols = [("path_polyline_json", "TEXT"), ("user_id", "TEXT DEFAULT 'aaron'")]
    if is_pg:
        for col_name, col_type in seg_cols:
            cur.execute(f"ALTER TABLE segments ADD COLUMN IF NOT EXISTS {col_name} {col_type}")
    else:
        cur.execute("PRAGMA table_info(segments)")
        existing_seg_cols = [r[1] for r in cur.fetchall()]
        for col_name, col_type in seg_cols:
            if col_name not in existing_seg_cols:
                cur.execute(f"ALTER TABLE segments ADD COLUMN {col_name} {col_type}")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS activity_streams (
            activity_id TEXT PRIMARY KEY,
            splits_json TEXT,
            hr_zones_json TEXT,
            chart_series_json TEXT,
            laps_json TEXT,
            analysis_json TEXT
        )
    """)

    stream_new_cols = [
        ("laps_json", "TEXT"),
        ("analysis_json", "TEXT"),
    ]
    def _migrate_streams_cols():
        if is_pg:
            for col_name, col_type in stream_new_cols:
                cur.execute(f"ALTER TABLE activity_streams ADD COLUMN IF NOT EXISTS {col_name} {col_type}")
        else:
            cur.execute("PRAGMA table_info(activity_streams)")
            existing_st_cols = [r[1] for r in cur.fetchall()]
            for col_name, col_type in stream_new_cols:
                if col_name not in existing_st_cols:
                    cur.execute(f"ALTER TABLE activity_streams ADD COLUMN {col_name} {col_type}")

    _exec_ddl_savepoint(cur, is_pg, "sp_streams_mig", _migrate_streams_cols, "Activity streams migration")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS personal_records (
            category TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            best_value TEXT NOT NULL,
            best_seconds REAL,
            activity_id TEXT,
            activity_name TEXT,
            achieved_date TEXT,
            is_official INTEGER DEFAULT 0
        )
    """)

    def _migrate_pr_cols():
        if is_pg:
            cur.execute("ALTER TABLE personal_records ADD COLUMN IF NOT EXISTS is_official INTEGER DEFAULT 0")
        else:
            cur.execute("PRAGMA table_info(personal_records)")
            pr_cols = [r[1] for r in cur.fetchall()]
            if "is_official" not in pr_cols:
                cur.execute("ALTER TABLE personal_records ADD COLUMN is_official INTEGER DEFAULT 0")

    _exec_ddl_savepoint(cur, is_pg, "sp_pr_mig", _migrate_pr_cols, "PR migration")

    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS segment_efforts (
            id {id_col},
            segment_id INTEGER NOT NULL,
            activity_id TEXT NOT NULL,
            elapsed_sec REAL NOT NULL,
            avg_hr INTEGER,
            vam_mh REAL,
            achieved_date TEXT
        )
    """)

    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS gear (
            id {id_col},
            name TEXT NOT NULL,
            gear_type TEXT NOT NULL,
            brand TEXT DEFAULT '',
            initial_km REAL DEFAULT 0,
            logged_km REAL DEFAULT 0,
            alert_km REAL DEFAULT 650,
            active INTEGER DEFAULT 1,
            created_at TEXT DEFAULT ''
        )
    """)

    # Safe migration if gear table already existed without created_at
    def _migrate_gear_cols():
        if is_pg:
            cur.execute("ALTER TABLE gear ADD COLUMN IF NOT EXISTS created_at TEXT DEFAULT ''")
        else:
            cur.execute("PRAGMA table_info(gear)")
            cols = [r[1] for r in cur.fetchall()]
            if "created_at" not in cols:
                cur.execute("ALTER TABLE gear ADD COLUMN created_at TEXT DEFAULT ''")

    _exec_ddl_savepoint(cur, is_pg, "sp_gear_mig", _migrate_gear_cols, "Gear migration")

    _ensure_phase6_tables(cur, id_col)
    _ensure_user_isolation_and_oauth_v5(cur, is_pg)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_summaries (
            date TEXT PRIMARY KEY,
            run_km REAL DEFAULT 0,
            bike_km REAL DEFAULT 0,
            other_km REAL DEFAULT 0,
            total_min REAL DEFAULT 0,
            elevation_gain REAL DEFAULT 0,
            elevation_loss REAL DEFAULT 0,
            relative_effort REAL DEFAULT 0,
            activities_count INTEGER DEFAULT 0,
            sports_json TEXT,
            updated_at TEXT
        )
    """)

    # Performance indexes for paginated history, date-range analytics, and deduplication
    cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_wellness (
            date TEXT PRIMARY KEY,
            timezone TEXT DEFAULT 'Europe/Madrid',
            sleep_total_sec INTEGER,
            sleep_start_local TEXT,
            sleep_end_local TEXT,
            time_in_bed_sec INTEGER,
            sleep_score INTEGER,
            deep_sleep_sec INTEGER,
            light_sleep_sec INTEGER,
            rem_sleep_sec INTEGER,
            awake_sec INTEGER,
            interruptions_count INTEGER,
            nap_sec INTEGER,
            steps INTEGER,
            step_goal INTEGER,
            steps_distance_m REAL,
            floors_climbed REAL,
            moderate_intensity_min INTEGER,
            vigorous_intensity_min INTEGER,
            active_calories INTEGER,
            total_calories INTEGER,
            sedentary_sec INTEGER,
            hrv_last_night REAL,
            hrv_weekly_avg REAL,
            hrv_status TEXT,
            resting_hr INTEGER,
            avg_hr INTEGER,
            stress_avg INTEGER,
            stress_max INTEGER,
            body_battery_most_recent INTEGER,
            body_battery_max INTEGER,
            body_battery_min INTEGER,
            body_battery_charged INTEGER,
            body_battery_drained INTEGER,
            respiration_avg REAL,
            spo2_avg REAL,
            day_status TEXT DEFAULT 'pending',
            data_quality_json TEXT,
            sources_json TEXT,
            synced_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_checkins (
            date TEXT PRIMARY KEY,
            energy INTEGER,
            sleep_quality INTEGER,
            muscle_fatigue INTEGER,
            perceived_stress INTEGER,
            general_feeling INTEGER,
            physical_discomfort TEXT,
            notes TEXT,
            created_at TEXT,
            updated_at TEXT
        )
    """)

    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS garmin_workout_sync (
            id {id_col},
            local_session_id TEXT NOT NULL,
            garmin_account_id TEXT NOT NULL DEFAULT 'default',
            garmin_workout_id TEXT,
            garmin_schedule_id TEXT,
            workout_fingerprint TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            scheduled_date TEXT,
            upload_status TEXT NOT NULL DEFAULT 'pending',
            schedule_status TEXT NOT NULL DEFAULT 'pending',
            locked_by TEXT,
            locked_at TEXT,
            fence_token INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            last_checked_at TEXT,
            last_synced_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (garmin_account_id, local_session_id)
        )
    """)

    _ensure_coach_tables(cur, id_col)
    _ensure_adaptive_tables(cur, id_col)

    alter_stmts = (
        [
            "ALTER TABLE garmin_workout_sync ADD COLUMN IF NOT EXISTS locked_by TEXT",
            "ALTER TABLE garmin_workout_sync ADD COLUMN IF NOT EXISTS locked_at TEXT",
            "ALTER TABLE garmin_workout_sync ADD COLUMN IF NOT EXISTS fence_token INTEGER NOT NULL DEFAULT 0",
        ]
        if is_pg
        else [
            "ALTER TABLE garmin_workout_sync ADD COLUMN locked_by TEXT",
            "ALTER TABLE garmin_workout_sync ADD COLUMN locked_at TEXT",
            "ALTER TABLE garmin_workout_sync ADD COLUMN fence_token INTEGER NOT NULL DEFAULT 0",
        ]
    )
    for idx_i, alter_sql in enumerate(alter_stmts):
        _exec_ddl_savepoint(
            cur,
            is_pg,
            f"sp_garmin_sync_alter_{idx_i}",
            lambda sql=alter_sql: cur.execute(sql),
            "Garmin sync alter",
        )

    for idx_i, idx_sql in enumerate([
        "CREATE INDEX IF NOT EXISTS idx_activities_start_date ON activities (start_date DESC)",
        "CREATE INDEX IF NOT EXISTS idx_activities_sport_date ON activities (sport_type, start_date DESC)",
        "CREATE INDEX IF NOT EXISTS idx_activities_source ON activities (source)",
        "CREATE INDEX IF NOT EXISTS idx_activities_strava_id ON activities (strava_id)",
        "CREATE INDEX IF NOT EXISTS idx_daily_summaries_date ON daily_summaries (date DESC)",
        "CREATE INDEX IF NOT EXISTS idx_daily_wellness_date ON daily_wellness (date DESC)",
        "CREATE INDEX IF NOT EXISTS idx_daily_wellness_status ON daily_wellness (day_status)",
        "CREATE INDEX IF NOT EXISTS idx_daily_checkins_date ON daily_checkins (date DESC)",
        "CREATE INDEX IF NOT EXISTS idx_garmin_sync_fp ON garmin_workout_sync (garmin_account_id, workout_fingerprint)",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_garmin_sync_sched ON garmin_workout_sync (garmin_account_id, garmin_workout_id, scheduled_date) WHERE garmin_workout_id IS NOT NULL AND scheduled_date IS NOT NULL AND scheduled_date <> ''",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_garmin_sync_schedule_id ON garmin_workout_sync (garmin_account_id, garmin_schedule_id) WHERE garmin_schedule_id IS NOT NULL AND garmin_schedule_id <> ''",
    ]):
        _exec_ddl_savepoint(
            cur,
            is_pg,
            f"sp_idx_{idx_i}",
            lambda sql=idx_sql: cur.execute(sql),
            "Index",
        )

    # Seed default gear if empty
    cur.execute("SELECT COUNT(*) FROM gear")
    count = cur.fetchone()[0]
    if count == 0:
        cur.execute(
            f"INSERT INTO gear (name, gear_type, brand, initial_km, logged_km, alert_km, active) VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph})",
            ("Zapatillas Running", "shoes", "Principal", 0.0, 0.0, 650.0, 1),
        )
        cur.execute(
            f"INSERT INTO gear (name, gear_type, brand, initial_km, logged_km, alert_km, active) VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph})",
            ("Bici de Carretera", "bike", "Cadena / Cubiertas", 0.0, 0.0, 3000.0, 1),
        )

    for ver_key in (
        "schema_version_garmin_sync_v3",
        "schema_version_coach_v1",
        "schema_version_adaptive_v1",
        "schema_version_autonomous_coach_v1",
        "schema_version_multidevice_v1",
    ):
        ver_val = "5" if ver_key == "schema_version_multidevice_v1" else ("2" if ver_key == "schema_version_adaptive_v1" else "1")
        cur.execute(
            f"INSERT INTO app_settings (key, value) VALUES ({ph}, {ph}) "
            f"ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (ver_key, ver_val),
        )


def _ph(conn) -> str:
    return "?" if getattr(conn, "_is_sqlite", isinstance(conn, sqlite3.Connection)) else "%s"


def _rows_to_dicts(cur, rows) -> List[Dict[str, Any]]:
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in rows]


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in meters between two WGS84 coordinates."""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def compute_relative_effort(
    duration_min: float,
    hr_zones: Optional[List[Dict[str, Any]]] = None,
    rpe: Optional[int] = None,
    avg_hr: Optional[float] = None,
) -> Optional[float]:
    """Calculates Strava-style TRIMP Relative Effort from HR zones or RPE (1-10)."""
    dur = float(duration_min or 0)
    if dur <= 0:
        return None
    if hr_zones and sum(float(z.get("pct") or 0) for z in hr_zones) > 0:
        weights = [0.8, 1.3, 2.0, 3.2, 4.8]
        trimp = sum(
            dur * (float(z.get("pct") or 0) / 100.0) * weights[i]
            for i, z in enumerate(hr_zones[:5])
        )
        return round(trimp, 1)
    if rpe is not None and 1 <= int(rpe) <= 10:
        return round(dur * (int(rpe) ** 1.5) * 0.4, 1)
    if avg_hr is not None and float(avg_hr) > 40:
        hr = float(avg_hr)
        w = 0.8 if hr < 125 else 1.3 if hr < 145 else 2.0 if hr < 160 else 3.2 if hr < 175 else 4.8
        return round(dur * w, 1)
    return None


def _get_ftp_from_conn(cur, p: str) -> float:
    cur.execute(f"SELECT value FROM app_settings WHERE key = {p}", ("ftp",))
    row = cur.fetchone()
    if row and row[0]:
        try:
            return max(80.0, float(row[0]))
        except Exception:
            pass
    return 220.0


def compute_cycling_and_vam_metrics(
    sport_type: str,
    distance_km: float,
    duration_min: float,
    elevation_gain: float,
    chart_series: Optional[Dict[str, Any]] = None,
    ftp: float = 220.0,
    existing_power_w: Optional[float] = None,
) -> Dict[str, Optional[float]]:
    """Computes VAM (m/h) and cycling power (W), energy (kJ), intensity (% FTP)."""
    dur_min = float(duration_min or 0)
    dist_km = float(distance_km or 0)
    elev_m = float(elevation_gain or 0)

    vam_mh: Optional[float] = None
    if elev_m > 20 and dur_min > 0:
        vam_mh = round(elev_m / (dur_min / 60.0))

    avg_power_w: Optional[float] = float(existing_power_w) if existing_power_w and float(existing_power_w) > 0 else None
    energy_kj: Optional[float] = None
    intensity_pct: Optional[float] = None

    if sport_type == "Ciclismo" and dur_min > 0:
        if avg_power_w is None and dist_km > 0:
            # Basic cycling physics: total mass = 102 kg (93 kg athlete + 9 kg bike)
            m_total = 102.0
            g = 9.81
            crr = 0.005
            rho = 1.225
            cda = 0.36
            dur_sec = dur_min * 60.0
            samples_power = []

            if chart_series and len(chart_series.get("dist_km") or []) > 3:
                dists = chart_series.get("dist_km") or []
                elevs = chart_series.get("elevation_m") or []
                times = chart_series.get("time_sec") or []
                paces = chart_series.get("pace_sec") or []
                for i in range(1, len(dists)):
                    dd_m = (float(dists[i] or 0) - float(dists[i - 1] or 0)) * 1000.0
                    if dd_m <= 0.5:
                        continue
                    dt = None
                    if i < len(times) and times[i] is not None and times[i - 1] is not None:
                        dt = float(times[i]) - float(times[i - 1])
                    elif i < len(paces) and paces[i]:
                        dt = (dd_m / 1000.0) * float(paces[i])
                    if not dt or dt <= 0.2:
                        continue
                    v = min(25.0, dd_m / dt)
                    de = (float(elevs[i]) - float(elevs[i - 1])) if (i < len(elevs) and elevs[i] is not None and elevs[i - 1] is not None) else 0.0
                    grade = max(-0.15, min(0.25, de / dd_m))
                    p_inst = m_total * g * (crr + grade) * v + 0.5 * rho * cda * (v ** 3)
                    samples_power.append(max(0.0, p_inst))

            if samples_power:
                avg_power_w = round(max(40.0, sum(samples_power) / len(samples_power)), 1)
            else:
                v = (dist_km * 1000.0) / dur_sec
                grade = elev_m / (dist_km * 1000.0)
                p_est = m_total * g * (crr + grade) * v + 0.5 * rho * cda * (v ** 3)
                avg_power_w = round(max(40.0, p_est), 1)

        if avg_power_w is not None:
            dur_sec = dur_min * 60.0
            energy_kj = round((avg_power_w * dur_sec) / 1000.0)
            intensity_pct = round((avg_power_w / max(1.0, ftp)) * 100.0)

    return {
        "avg_power_w": avg_power_w,
        "energy_kj": energy_kj,
        "intensity_pct": intensity_pct,
        "vam_mh": vam_mh,
    }


def _detect_segments_in_conn(
    cur,
    p: str,
    external_id: str,
    sport_type: str,
    polyline: List[List[float]],
    duration_min: float,
    avg_hr: Optional[int],
    start_date: str,
    chart_series: Optional[Dict[str, Any]] = None,
) -> None:
    if not polyline or len(polyline) < 3:
        return
    cur.execute(f"SELECT * FROM segments WHERE sport_type = {p}", (sport_type,))
    segs = _rows_to_dicts(cur, cur.fetchall())
    if not segs:
        return

    import analytics_engine
    times = (chart_series or {}).get("time_sec") or []
    hr_series = (chart_series or {}).get("hr") or []
    total_sec = float(duration_min or 0) * 60.0

    for seg in segs:
        matched = analytics_engine.match_segment_to_track(
            {
                **seg,
                "path_polyline": seg.get("path_polyline_json"),
            },
            polyline,
            time_sec=times if times else None,
            total_duration_sec=total_sec,
            hr_series=hr_series if hr_series else None,
        )
        if not matched:
            continue

        elapsed_sec = matched["elapsed_sec"]
        effort_hr = matched["avg_hr"] if matched.get("avg_hr") is not None else avg_hr
        vam = matched.get("vam_mh")

        cur.execute(
            f"SELECT id FROM segment_efforts WHERE segment_id = {p} AND activity_id = {p}",
            (seg["id"], str(external_id)),
        )
        existing = cur.fetchone()
        if existing:
            cur.execute(
                f"UPDATE segment_efforts SET elapsed_sec = {p}, avg_hr = {p}, vam_mh = {p}, achieved_date = {p} WHERE id = {p}",
                (round(elapsed_sec, 1), effort_hr, vam, start_date, existing[0]),
            )
        else:
            cur.execute(
                f"INSERT INTO segment_efforts (segment_id, activity_id, elapsed_sec, avg_hr, vam_mh, achieved_date) VALUES ({','.join([p]*6)})",
                (seg["id"], str(external_id), round(elapsed_sec, 1), effort_hr, vam, start_date),
            )


def validate_activity_record(a: Dict[str, Any]) -> Dict[str, Any]:
    """Validates an incoming activity record, flagging anomalies and recording metric provenance."""
    from datetime import date, datetime, timezone
    anomalies: List[str] = []
    source = str(a.get("fuente") or a.get("source") or "Garmin Connect")
    is_garmin = "garmin" in source.lower()
    src_tag = "garmin_real" if is_garmin else "strava_geo" if "strava" in source.lower() else "manual"

    dist_km = float(a.get("distancia_km") or a.get("distance_km") or 0)
    dur_min = float(a.get("duracion_min") or a.get("duracion_minutos") or a.get("duration_min") or 0)
    avg_hr = a.get("frecuencia_cardiaca_media") if a.get("frecuencia_cardiaca_media") is not None else a.get("avg_hr")
    max_hr = a.get("frecuencia_cardiaca_max") if a.get("frecuencia_cardiaca_max") is not None else a.get("max_hr")
    sport = a.get("tipo") or a.get("sport_type") or "Carrera"

    if dist_km > 0 and dur_min <= 0:
        anomalies.append("distance_without_duration")
    if avg_hr is not None and (avg_hr < 35 or avg_hr > 230):
        anomalies.append("anomalous_avg_hr")
        avg_hr = None
    if max_hr is not None and (max_hr < 40 or max_hr > 240):
        anomalies.append("anomalous_max_hr")
        max_hr = None
    if sport == "Carrera" and dist_km > 0.2 and dur_min > 0:
        pace_sec = (dur_min * 60.0) / dist_km
        if pace_sec < 120 or pace_sec > 1500:
            anomalies.append("anomalous_avg_pace")
    if avg_hr is None and sport in ("Carrera", "Ciclismo"):
        anomalies.append("missing_hr")

    provenance = {
        "source": source,
        "distance": src_tag if dist_km > 0 else "unavailable",
        "duration": src_tag if dur_min > 0 else "unavailable",
        "hr": src_tag if avg_hr is not None else "unavailable",
        "elevation": src_tag if (a.get("desnivel_m") or a.get("elevation_gain")) else "unavailable",
        "cadence": src_tag if (a.get("cadencia_media") or a.get("avg_cadence")) else "unavailable",
        "power": src_tag if a.get("avg_power_w") else ("estimated" if sport == "Ciclismo" and dist_km > 0 else "unavailable"),
        "relative_effort": "calculated",
    }
    return {
        "anomalies": anomalies,
        "provenance": provenance,
        "validated_at": datetime.now(timezone.utc).isoformat(),
    }


def _find_duplicate_activity(cur, p: str, ext_id: str, strava_id: Optional[str], sport: str, fecha: str, dist_km: float, dur_min: float, user_id: str = "aaron"):
    """Detects duplicates by external_id, strava_id, or (user + sport + date + distance ±3% + duration ±5%)."""
    cur.execute(f"SELECT id, external_id, source, polyline_json, strava_id, avg_hr, max_hr, avg_cadence, avg_temp_c, elevation_loss, avg_power_w, device_name, raw_payload_json FROM activities WHERE external_id = {p}", (ext_id,))
    row = cur.fetchone()
    if row:
        return _rows_to_dicts(cur, [row])[0]
    if strava_id:
        cur.execute(f"SELECT id, external_id, source, polyline_json, strava_id, avg_hr, max_hr, avg_cadence, avg_temp_c, elevation_loss, avg_power_w, device_name, raw_payload_json FROM activities WHERE strava_id = {p}", (str(strava_id),))
        row = cur.fetchone()
        if row:
            return _rows_to_dicts(cur, [row])[0]
    d_day = (fecha or "")[:10]
    if d_day and dur_min > 1.0:
        cur.execute(
            f"SELECT id, external_id, source, polyline_json, strava_id, avg_hr, max_hr, avg_cadence, avg_temp_c, elevation_loss, avg_power_w, device_name, raw_payload_json, distance_km, duration_min FROM activities WHERE sport_type = {p} AND start_date LIKE {p} AND (user_id = {p} OR user_id IS NULL)",
            (sport, f"{d_day}%", user_id),
        )
        for cand in _rows_to_dicts(cur, cur.fetchall()):
            c_dist = float(cand.get("distance_km") or 0)
            c_dur = float(cand.get("duration_min") or 0)
            dur_ok = abs(c_dur - dur_min) <= max(2.0, dur_min * 0.05)
            dist_ok = (dist_km == 0 and c_dist == 0) or (max(dist_km, c_dist) > 0 and abs(c_dist - dist_km) <= max(0.25, max(dist_km, c_dist) * 0.03))
            if dur_ok and dist_ok:
                return cand
    return None


def rebuild_daily_summaries(date_from: Optional[str] = None) -> int:
    """Rebuilds precomputed daily_summaries rollups from real activities in DB."""
    from datetime import date, datetime, timezone
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)

    if date_from:
        cur.execute(
            f"SELECT start_date, sport_type, distance_km, duration_min, elevation_gain, elevation_loss, relative_effort FROM activities WHERE start_date >= {p}",
            (date_from,),
        )
    else:
        cur.execute("SELECT start_date, sport_type, distance_km, duration_min, elevation_gain, elevation_loss, relative_effort FROM activities")

    rows = _rows_to_dicts(cur, cur.fetchall())
    by_day: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        d_str = (r.get("start_date") or "")[:10]
        if not d_str or len(d_str) < 10:
            continue
        agg = by_day.setdefault(d_str, {
            "run_km": 0.0, "bike_km": 0.0, "other_km": 0.0,
            "total_min": 0.0, "elevation_gain": 0.0, "elevation_loss": 0.0,
            "relative_effort": 0.0, "count": 0, "sports": {},
        })
        st = r.get("sport_type") or "Otro"
        dist = float(r.get("distance_km") or 0)
        dur = float(r.get("duration_min") or 0)
        eg = float(r.get("elevation_gain") or 0)
        el = float(r.get("elevation_loss") or 0)
        re = float(r.get("relative_effort") or 0)
        if st == "Carrera":
            agg["run_km"] += dist
        elif st == "Ciclismo":
            agg["bike_km"] += dist
        else:
            agg["other_km"] += dist
        agg["total_min"] += dur
        agg["elevation_gain"] += eg
        agg["elevation_loss"] += el
        agg["relative_effort"] += re
        agg["count"] += 1
        agg["sports"][st] = agg["sports"].get(st, 0) + 1

    now_iso = datetime.now(timezone.utc).isoformat()
    for d_str, agg in by_day.items():
        cur.execute(f"DELETE FROM daily_summaries WHERE date = {p}", (d_str,))
        cur.execute(
            f"""
            INSERT INTO daily_summaries
            (date, run_km, bike_km, other_km, total_min, elevation_gain, elevation_loss, relative_effort, activities_count, sports_json, updated_at)
            VALUES ({','.join([p]*11)})
            """,
            (
                d_str,
                round(agg["run_km"], 2),
                round(agg["bike_km"], 2),
                round(agg["other_km"], 2),
                round(agg["total_min"], 1),
                round(agg["elevation_gain"], 1),
                round(agg["elevation_loss"], 1),
                round(agg["relative_effort"], 1),
                agg["count"],
                json.dumps(agg["sports"]),
                now_iso,
            ),
        )
    conn.commit()
    conn.close()

    try:
        import ai_coach
        ai_coach.invalidate_ai_cache()
    except Exception:
        pass
    return len(by_day)


def upsert_activities(activities: List[Dict[str, Any]], user_id: str = "aaron") -> int:
    """Inserts new activities incrementally and enriches existing ones respecting multi-device source priority."""
    from datetime import date, datetime, timezone
    import ingest_engine
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    ftp = _get_ftp_from_conn(cur, p)
    inserted = 0
    touched = 0
    now_iso = datetime.now(timezone.utc).isoformat()

    for a in activities:
        ext_id = str(a.get("id") or a.get("external_id") or "")
        if not ext_id:
            continue

        row_user_id = str(a.get("user_id") or user_id or "aaron")
        sport = a.get("tipo", "Carrera")
        fecha = a.get("fecha", "")
        dist_km = float(a.get("distancia_km") or 0)
        dur_min = float(a.get("duracion_min") or a.get("duracion_minutos") or 0)
        elev_m = float(a.get("desnivel_m") if a.get("desnivel_m") is not None else (a.get("elevacion_m") or 0))
        elev_loss = float(a.get("desnivel_negativo_m") or a.get("elevation_loss") or 0)
        avg_hr = a.get("frecuencia_cardiaca_media") if a.get("frecuencia_cardiaca_media") is not None else a.get("fc_media")
        max_hr = a.get("frecuencia_cardiaca_max") if a.get("frecuencia_cardiaca_max") is not None else a.get("fc_max")
        power_w = a.get("avg_power_w") if a.get("avg_power_w") is not None else a.get("potencia_media_w")
        pace_str = a.get("ritmo_medio")
        if not pace_str and sport == "Carrera" and dist_km > 0 and dur_min > 0:
            pace_sec = int(round((dur_min * 60.0) / dist_km))
            pace_str = f"{pace_sec // 60}:{pace_sec % 60:02d} /km"
        poly = a.get("polyline")
        incoming_source = a.get("fuente") or a.get("source") or "Garmin Connect"
        strava_id = str(a.get("strava_id") or (ext_id if "strava" in str(incoming_source).lower() else "") or "") or None
        quality = validate_activity_record(a)
        raw_json = json.dumps(a.get("raw_payload") or {k: v for k, v in a.items() if k != "polyline"})

        existing = _find_duplicate_activity(cur, p, ext_id, strava_id, sport, fecha, dist_km, dur_min, user_id=row_user_id)
        if existing:
            can_enrich = ingest_engine.should_enrich_existing(existing.get("source"), incoming_source)
            updates = []
            params = []
            if strava_id and not existing.get("strava_id"):
                updates.append(f"strava_id = {p}")
                params.append(strava_id)
            if poly and not existing.get("polyline_json"):
                updates.append(f"polyline_json = {p}")
                params.append(json.dumps(poly))
            if can_enrich:
                for col, val in [
                    ("avg_cadence", a.get("cadencia_media") or a.get("avg_cadence")),
                    ("avg_temp_c", a.get("avg_temp_c")),
                    ("elevation_loss", elev_loss if elev_loss > 0 else None),
                    ("avg_power_w", power_w),
                    ("device_name", a.get("device_name")),
                ]:
                    if val is not None and existing.get(col) is None:
                        updates.append(f"{col} = {p}")
                        params.append(val)
                if not existing.get("raw_payload_json"):
                    updates.append(f"raw_payload_json = {p}")
                    params.append(raw_json)
            if updates:
                if can_enrich:
                    updates.append(f"data_quality_json = {p}")
                    params.append(json.dumps(quality))
                updates.append(f"updated_at = {p}")
                params.append(now_iso)
                params.append(existing["id"])
                cur.execute(f"UPDATE activities SET {', '.join(updates)} WHERE id = {p}", tuple(params))
                touched += 1
            continue

        import analytics_engine
        load_info = analytics_engine.compute_universal_session_load(
            dur_min,
            sport=sport,
            avg_hr=avg_hr,
            real_power_w=power_w,
            ftp=ftp,
            rpe=a.get("rpe"),
        )
        rel_effort = load_info["load_score"] if load_info["load_method"] != "none" else None
        phys = compute_cycling_and_vam_metrics(
            sport, dist_km, dur_min, elev_m, chart_series=None, ftp=ftp, existing_power_w=power_w
        )

        cur.execute(
            f"""
            INSERT INTO activities
            (external_id, source, sport_type, name, start_date, distance_km, duration_min,
             elevation_gain, elevation_loss, avg_hr, max_hr, calories, avg_pace_str, aerobic_te, polyline_json,
             relative_effort, rpe, avg_power_w, energy_kj, intensity_pct, vam_mh,
             moving_duration_min, elapsed_duration_min, avg_cadence, avg_temp_c, device_name, gear_id,
             description, private_notes, timezone, strava_id, raw_payload_json, data_quality_json, updated_at, user_id)
            VALUES ({','.join([p]*35)})
            """,
            (
                ext_id,
                incoming_source,
                sport,
                a.get("nombre", "Entrenamiento"),
                fecha,
                dist_km,
                dur_min,
                elev_m,
                elev_loss,
                avg_hr,
                max_hr,
                a.get("calorias") or a.get("calorias_activas"),
                pace_str,
                a.get("efecto_aerobico"),
                json.dumps(poly) if poly else None,
                rel_effort,
                None,
                phys["avg_power_w"],
                phys["energy_kj"],
                phys["intensity_pct"],
                phys["vam_mh"],
                a.get("moving_duration_min") or dur_min,
                a.get("elapsed_duration_min") or dur_min,
                a.get("cadencia_media") or a.get("avg_cadence"),
                a.get("avg_temp_c"),
                a.get("device_name") or incoming_source,
                a.get("gear_id"),
                a.get("description") or "",
                a.get("private_notes") or "",
                a.get("timezone") or "Europe/Madrid",
                strava_id,
                raw_json,
                json.dumps(quality),
                now_iso,
                row_user_id,
            ),
        )
        if poly:
            _detect_segments_in_conn(cur, p, ext_id, sport, poly, dur_min, avg_hr, fecha)
        inserted += 1

    conn.commit()
    conn.close()


    if inserted > 0 or touched > 0:
        rebuild_daily_summaries()
        if inserted > 0:
            recalculate_gear_and_prs()
    return inserted


def upsert_device_connection(
    user_id: str,
    provider: str,
    status: str = "connected",
    account_label: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Creates or updates a multi-device connection record for a given user_id and provider."""
    from datetime import datetime, timezone
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    now_iso = datetime.now(timezone.utc).isoformat()
    uid = str(user_id or "aaron").strip() or "aaron"
    prov = str(provider or "").strip().lower()
    if not prov:
        raise ValueError("provider es obligatorio")
    meta_json = json.dumps(metadata or {})

    cur.execute(
        f"""
        INSERT INTO device_connections (user_id, provider, status, account_label, metadata_json, created_at, updated_at)
        VALUES ({','.join([p]*7)})
        ON CONFLICT(user_id, provider) DO UPDATE SET
            status = EXCLUDED.status,
            account_label = COALESCE(EXCLUDED.account_label, device_connections.account_label),
            metadata_json = EXCLUDED.metadata_json,
            updated_at = EXCLUDED.updated_at
        """,
        (uid, prov, status, account_label, meta_json, now_iso, now_iso),
    )
    conn.commit()
    conn.close()
    return {
        "user_id": uid,
        "provider": prov,
        "status": status,
        "account_label": account_label,
        "metadata": metadata or {},
        "updated_at": now_iso,
    }


def get_device_connections(user_id: str = "aaron") -> List[Dict[str, Any]]:
    """Lists configured device connections for the specified user."""
    init_db()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        uid = str(user_id or "aaron").strip() or "aaron"
        cur.execute(
            f"""SELECT user_id, provider, status, account_label, auth_type, expires_at,
                       external_user_id, scopes, last_sync_at, last_error, metadata_json,
                       created_at, updated_at
                FROM device_connections
                WHERE user_id = {p}
                ORDER BY updated_at DESC""",
            (uid,),
        )
        rows = _rows_to_dicts(cur, cur.fetchall())
    finally:
        conn.close()
    out: List[Dict[str, Any]] = []
    for r in rows:
        try:
            meta = json.loads(r.get("metadata_json") or "{}")
        except Exception:
            meta = {}
        out.append({
            "user_id": r["user_id"],
            "provider": r["provider"],
            "status": r["status"],
            "auth_type": r.get("auth_type") or "oauth2",
            "account_label": r.get("account_label"),
            "expires_at": r.get("expires_at"),
            "external_user_id": r.get("external_user_id"),
            "scopes": r.get("scopes"),
            "last_sync_at": r.get("last_sync_at"),
            "last_error": r.get("last_error"),
            "metadata": meta,
            "created_at": r.get("created_at"),
            "updated_at": r.get("updated_at"),
        })
    return out


def upsert_device_connection_oauth(
    user_id: str,
    provider: str,
    *,
    status: str = "connected",
    auth_type: str = "oauth2",
    account_label: Optional[str] = None,
    access_token_enc: Optional[str] = None,
    refresh_token_enc: Optional[str] = None,
    expires_at: Optional[str] = None,
    external_user_id: Optional[str] = None,
    scopes: Optional[str] = None,
    last_sync_at: Optional[str] = None,
    last_error: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Stores or updates encrypted OAuth2 credentials and connection metadata per (user_id, provider)."""
    from datetime import datetime, timezone
    init_db()
    uid = str(user_id or "aaron").strip() or "aaron"
    prov = str(provider or "").strip().lower()
    if not prov:
        raise ValueError("provider es obligatorio")
    now_iso = datetime.now(timezone.utc).isoformat()
    meta_json = json.dumps(metadata or {})

    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        cur.execute(
            f"""
            INSERT INTO device_connections (
                user_id, provider, status, auth_type, account_label,
                access_token_enc, refresh_token_enc, expires_at,
                external_user_id, scopes, last_sync_at, last_error,
                metadata_json, created_at, updated_at
            )
            VALUES ({','.join([p]*15)})
            ON CONFLICT(user_id, provider) DO UPDATE SET
                status = EXCLUDED.status,
                auth_type = EXCLUDED.auth_type,
                account_label = COALESCE(EXCLUDED.account_label, device_connections.account_label),
                access_token_enc = COALESCE(EXCLUDED.access_token_enc, device_connections.access_token_enc),
                refresh_token_enc = COALESCE(EXCLUDED.refresh_token_enc, device_connections.refresh_token_enc),
                expires_at = COALESCE(EXCLUDED.expires_at, device_connections.expires_at),
                external_user_id = COALESCE(EXCLUDED.external_user_id, device_connections.external_user_id),
                scopes = COALESCE(EXCLUDED.scopes, device_connections.scopes),
                last_sync_at = COALESCE(EXCLUDED.last_sync_at, device_connections.last_sync_at),
                last_error = EXCLUDED.last_error,
                metadata_json = EXCLUDED.metadata_json,
                updated_at = EXCLUDED.updated_at
            """,
            (
                uid, prov, status, auth_type, account_label,
                access_token_enc, refresh_token_enc, expires_at,
                external_user_id, scopes, last_sync_at, last_error,
                meta_json, now_iso, now_iso,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "user_id": uid,
        "provider": prov,
        "status": status,
        "auth_type": auth_type,
        "account_label": account_label,
        "expires_at": expires_at,
        "external_user_id": external_user_id,
        "scopes": scopes,
        "last_sync_at": last_sync_at,
        "last_error": last_error,
        "updated_at": now_iso,
    }


def get_device_connection_oauth(user_id: str, provider: str) -> Optional[Dict[str, Any]]:
    """Fetches a single user's provider row including encrypted token fields (for server-side use only)."""
    init_db()
    uid = str(user_id or "aaron").strip() or "aaron"
    prov = str(provider or "").strip().lower()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        cur.execute(
            f"SELECT * FROM device_connections WHERE user_id = {p} AND provider = {p}",
            (uid, prov),
        )
        rows = _rows_to_dicts(cur, cur.fetchall())
        return rows[0] if rows else None
    finally:
        conn.close()


def find_user_by_external_provider_id(
    provider: str,
    external_user_id: str,
    include_inactive: bool = False,
) -> Optional[str]:
    """Resolves AaronFit user_id from a provider's external athlete/user ID."""
    init_db()
    prov = str(provider or "").strip().lower()
    ext_id = str(external_user_id or "").strip()
    if not prov or not ext_id:
        return None
    status_clause = "status != 'disconnected'" if include_inactive else "status = 'connected'"
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        cur.execute(
            f"""SELECT user_id FROM device_connections
                WHERE provider = {p} AND external_user_id = {p} AND {status_clause}
                ORDER BY updated_at DESC LIMIT 1""",
            (prov, ext_id),
        )
        row = cur.fetchone()
        return str(row[0]) if row and row[0] else None
    finally:
        conn.close()


def find_duplicate_activity_for_user(
    user_id: str,
    start_date: str,
    distance_km: float,
    duration_min: float,
    sport_type: str,
    exclude_external_id: Optional[str] = None,
) -> Optional[str]:
    """Detects cross-provider duplicate activities (e.g. Garmin + Strava) within ±90s and ±3% distance."""
    init_db()
    uid = str(user_id or "aaron").strip() or "aaron"
    day_str = str(start_date or "")[:10]
    if len(day_str) != 10:
        return None

    def _norm_sp(val: str) -> str:
        s = (val or "").strip().lower()
        if "cycl" in s or "bici" in s or "ride" in s:
            return "cycling"
        if "fuerza" in s or "strength" in s:
            return "strength"
        if "walk" in s or "camin" in s:
            return "walking"
        return "running"

    target_sp = _norm_sp(sport_type)
    try:
        target_dt = datetime.fromisoformat(str(start_date).replace("Z", "+00:00"))
        if target_dt.tzinfo is not None:
            target_dt = target_dt.replace(tzinfo=None)
    except Exception:
        target_dt = None

    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        cur.execute(
            f"""SELECT external_id, sport_type, start_date, distance_km, duration_min
                FROM activities
                WHERE user_id = {p} AND start_date >= {p} AND start_date <= {p}""",
            (uid, day_str, f"{day_str}Z"),
        )
        rows = _rows_to_dicts(cur, cur.fetchall())
    finally:
        conn.close()

    for r in rows:
        ext_id = str(r.get("external_id") or "")
        if exclude_external_id and ext_id == str(exclude_external_id):
            continue
        if _norm_sp(r.get("sport_type") or "") != target_sp:
            continue

        # Time check: within 90s when timestamps include HH:MM:SS
        if target_dt and len(str(r.get("start_date") or "")) >= 19:
            try:
                cand_dt = datetime.fromisoformat(str(r["start_date"]).replace("Z", "+00:00"))
                if cand_dt.tzinfo is not None:
                    cand_dt = cand_dt.replace(tzinfo=None)
                if abs((cand_dt - target_dt).total_seconds()) > 90.0:
                    continue
            except Exception:
                pass

        d1 = float(distance_km or 0.0)
        d2 = float(r.get("distance_km") or 0.0)
        dist_tol = max(0.15, max(d1, d2) * 0.03)
        if abs(d1 - d2) > dist_tol:
            continue

        t1 = float(duration_min or 0.0)
        t2 = float(r.get("duration_min") or 0.0)
        dur_tol = max(2.0, max(t1, t2) * 0.05)
        if abs(t1 - t2) > dur_tol:
            continue

        return ext_id
    return None


def disconnect_device_connection(user_id: str, provider: str) -> bool:
    """Marks a user's device provider connection as disconnected."""
    from datetime import datetime, timezone
    init_db()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        uid = str(user_id or "aaron").strip() or "aaron"
        prov = str(provider or "").strip().lower()
        now_iso = datetime.now(timezone.utc).isoformat()
        cur.execute(
            f"UPDATE device_connections SET status = {p}, access_token_enc = NULL, refresh_token_enc = NULL, expires_at = NULL, updated_at = {p} WHERE user_id = {p} AND provider = {p}",
            ("disconnected", now_iso, uid, prov),
        )
        changed = cur.rowcount > 0
        conn.commit()
        return changed
    finally:
        conn.close()


def get_athlete_profile(user_id: str = "aaron") -> Dict[str, Any]:
    """Returns persisted athlete profile for user_id, with safe defaults when unconfigured."""
    init_db()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        uid = str(user_id or "aaron").strip() or "aaron"
        cur.execute(f"SELECT * FROM athlete_profiles WHERE user_id = {p}", (uid,))
        rows = _rows_to_dicts(cur, cur.fetchall())
    finally:
        conn.close()
    if rows:
        r = rows[0]
        try:
            equip = json.loads(r.get("equipment_json") or "[]")
        except Exception:
            equip = []
        return {
            "user_id": uid,
            "age": r.get("age"),
            "weight_kg": r.get("weight_kg"),
            "height_cm": r.get("height_cm"),
            "max_hr": r.get("max_hr"),
            "resting_hr": r.get("resting_hr"),
            "threshold_pace_sec_km": r.get("threshold_pace_sec_km"),
            "ftp_w": r.get("ftp_w"),
            "weekly_days_target": r.get("weekly_days_target") or 4,
            "equipment": equip,
            "is_configured": True,
            "updated_at": r.get("updated_at"),
        }
    if uid == "aaron":
        return {
            "user_id": "aaron",
            "age": 43,
            "weight_kg": 93.0,
            "height_cm": 183.0,
            "max_hr": None,
            "resting_hr": None,
            "threshold_pace_sec_km": None,
            "ftp_w": 220.0,
            "weekly_days_target": 4,
            "equipment": ["Mancuernas 5 kg", "Cintas elásticas"],
            "is_configured": False,
            "updated_at": None,
        }
    return {
        "user_id": uid,
        "age": 35,
        "weight_kg": None,
        "height_cm": None,
        "max_hr": None,
        "resting_hr": None,
        "threshold_pace_sec_km": None,
        "ftp_w": 200.0,
        "weekly_days_target": 4,
        "equipment": [],
        "is_configured": False,
        "updated_at": None,
    }


def upsert_athlete_profile(user_id: str = "aaron", **fields: Any) -> Dict[str, Any]:
    """Creates or updates an athlete profile for user_id."""
    from datetime import datetime, timezone
    current = get_athlete_profile(user_id)
    uid = current["user_id"]
    age = fields.get("age", current.get("age"))
    weight_kg = fields.get("weight_kg", current.get("weight_kg"))
    height_cm = fields.get("height_cm", current.get("height_cm"))
    max_hr = fields.get("max_hr", current.get("max_hr"))
    resting_hr = fields.get("resting_hr", current.get("resting_hr"))
    threshold_pace_sec_km = fields.get("threshold_pace_sec_km", current.get("threshold_pace_sec_km"))
    ftp_w = fields.get("ftp_w", current.get("ftp_w"))
    weekly_days_target = fields.get("weekly_days_target", current.get("weekly_days_target") or 4)
    equipment = fields.get("equipment", current.get("equipment") or [])
    now_iso = datetime.now(timezone.utc).isoformat()

    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    cur.execute(
        f"""
        INSERT INTO athlete_profiles
        (user_id, age, weight_kg, height_cm, max_hr, resting_hr, threshold_pace_sec_km, ftp_w, weekly_days_target, equipment_json, updated_at)
        VALUES ({','.join([p]*11)})
        ON CONFLICT(user_id) DO UPDATE SET
            age = EXCLUDED.age,
            weight_kg = EXCLUDED.weight_kg,
            height_cm = EXCLUDED.height_cm,
            max_hr = EXCLUDED.max_hr,
            resting_hr = EXCLUDED.resting_hr,
            threshold_pace_sec_km = EXCLUDED.threshold_pace_sec_km,
            ftp_w = EXCLUDED.ftp_w,
            weekly_days_target = EXCLUDED.weekly_days_target,
            equipment_json = EXCLUDED.equipment_json,
            updated_at = EXCLUDED.updated_at
        """,
        (
            uid,
            int(age) if age is not None else None,
            float(weight_kg) if weight_kg is not None else None,
            float(height_cm) if height_cm is not None else None,
            int(max_hr) if max_hr is not None else None,
            int(resting_hr) if resting_hr is not None else None,
            float(threshold_pace_sec_km) if threshold_pace_sec_km is not None else None,
            float(ftp_w) if ftp_w is not None else None,
            int(weekly_days_target) if weekly_days_target is not None else 4,
            json.dumps(list(equipment)),
            now_iso,
        ),
    )
    conn.commit()
    conn.close()
    return get_athlete_profile(uid)


def update_activity_moving_time(
    external_id: str,
    moving_duration_min: float,
    elapsed_duration_min: float,
    avg_pace_str: Optional[str] = None,
) -> bool:
    """Updates moving_duration_min, elapsed_duration_min, duration_min, and optional avg_pace_str."""
    from datetime import datetime, timezone
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    now_iso = datetime.now(timezone.utc).isoformat()
    if avg_pace_str is not None:
        cur.execute(
            f"UPDATE activities SET moving_duration_min = {p}, elapsed_duration_min = {p}, duration_min = {p}, avg_pace_str = {p}, updated_at = {p} WHERE external_id = {p}",
            (moving_duration_min, elapsed_duration_min, moving_duration_min, avg_pace_str, now_iso, external_id),
        )
    else:
        cur.execute(
            f"UPDATE activities SET moving_duration_min = {p}, elapsed_duration_min = {p}, duration_min = {p}, updated_at = {p} WHERE external_id = {p}",
            (moving_duration_min, elapsed_duration_min, moving_duration_min, now_iso, external_id),
        )
    changed = cur.rowcount > 0
    conn.commit()
    conn.close()
    return changed


def update_activity_elevation(
    external_id: str,
    elevation_gain: float,
    elevation_loss: float,
    elevation_source: str = "dem_corrected",
    elevations_m: Optional[List[float]] = None,
) -> bool:
    """Updates activity elevation_gain/loss/source and backs up device_elevation_m in chart_series_json."""
    from datetime import datetime, timezone
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    now_iso = datetime.now(timezone.utc).isoformat()
    cur.execute(
        f"UPDATE activities SET elevation_gain = {p}, elevation_loss = {p}, elevation_source = {p}, updated_at = {p} WHERE external_id = {p}",
        (elevation_gain, elevation_loss, elevation_source, now_iso, external_id),
    )
    changed = cur.rowcount > 0
    if changed and elevations_m is not None:
        cur.execute(f"SELECT chart_series_json FROM activity_streams WHERE activity_id = {p}", (external_id,))
        row = cur.fetchone()
        if row:
            raw_cs = row[0] if not isinstance(row, dict) else row.get("chart_series_json")
            try:
                cs = json.loads(raw_cs) if raw_cs else {}
            except Exception:
                cs = {}
            if isinstance(cs, dict):
                if "device_elevation_m" not in cs and "elevation_m" in cs:
                    cs["device_elevation_m"] = cs["elevation_m"]
                cs["elevation_m"] = elevations_m
                cur.execute(
                    f"UPDATE activity_streams SET chart_series_json = {p} WHERE activity_id = {p}",
                    (json.dumps(cs), external_id),
                )
    conn.commit()
    conn.close()
    return changed


def get_activities_in_date_window(
    date_from: str,
    date_to: str,
    sport_type: Optional[str] = None,
    user_id: str = "aaron",
) -> List[Dict[str, Any]]:
    """Fetches activities within [date_from, date_to] scoped by user_id and optional sport_type."""
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    uid = str(user_id or "aaron").strip() or "aaron"
    clauses = [f"start_date >= {p}", f"start_date <= {p}", f"(user_id = {p} OR user_id IS NULL)"]
    params: List[Any] = [date_from[:10], f"{date_to[:10]}~", uid]
    if sport_type:
        clauses.append(f"sport_type = {p}")
        params.append(sport_type)
    cur.execute(
        f"""
        SELECT id, external_id, source, sport_type, name, start_date, distance_km, duration_min,
               moving_duration_min, elapsed_duration_min, elevation_gain, elevation_loss,
               avg_hr, max_hr, relative_effort, avg_power_w, avg_pace_str, user_id
        FROM activities
        WHERE {' AND '.join(clauses)}
        ORDER BY start_date DESC
        """,
        tuple(params),
    )
    rows = _rows_to_dicts(cur, cur.fetchall())
    conn.close()
    return rows


def save_activity_intelligence(external_id: str, intelligence: Dict[str, Any]) -> None:
    """Persists athlete_intelligence inside activity_streams.analysis_json without clobbering deep analysis."""
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    cur.execute(f"SELECT analysis_json FROM activity_streams WHERE activity_id = {p}", (str(external_id),))
    row = cur.fetchone()
    existing_analysis: Dict[str, Any] = {}
    if row:
        raw = row[0] if not isinstance(row, dict) else row.get("analysis_json")
        try:
            parsed = json.loads(raw) if raw else {}
            if isinstance(parsed, dict):
                existing_analysis = parsed
        except Exception:
            existing_analysis = {}
        existing_analysis["athlete_intelligence"] = intelligence
        cur.execute(
            f"UPDATE activity_streams SET analysis_json = {p} WHERE activity_id = {p}",
            (json.dumps(existing_analysis), str(external_id)),
        )
    else:
        existing_analysis["athlete_intelligence"] = intelligence
        cur.execute(
            f"INSERT INTO activity_streams (activity_id, splits_json, hr_zones_json, chart_series_json, laps_json, analysis_json) VALUES ({p}, {p}, {p}, {p}, {p}, {p})",
            (str(external_id), "[]", "[]", "{}", "[]", json.dumps(existing_analysis)),
        )
    conn.commit()
    conn.close()


def save_activity_stream(
    external_id: str,
    polyline: Optional[List[List[float]]],
    splits: List[Dict[str, Any]],
    hr_zones: List[Dict[str, Any]],
    chart_series: Dict[str, Any],
    elevation_gain: float = 0.0,
    laps: Optional[List[Dict[str, Any]]] = None,
    analysis: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)

    if polyline is not None:
        cur.execute(
            f"UPDATE activities SET polyline_json = {p}, elevation_gain = CASE WHEN elevation_gain = 0 THEN {p} ELSE elevation_gain END WHERE external_id = {p}",
            (json.dumps(polyline), float(elevation_gain or 0), str(external_id)),
        )

    laps_str = json.dumps(laps) if laps is not None else None
    analysis_str = json.dumps(analysis) if analysis is not None else None

    cur.execute(f"SELECT activity_id FROM activity_streams WHERE activity_id = {p}", (str(external_id),))
    if cur.fetchone():
        cur.execute(
            f"""
            UPDATE activity_streams
            SET splits_json = {p},
                hr_zones_json = {p},
                chart_series_json = {p},
                laps_json = COALESCE({p}, laps_json),
                analysis_json = COALESCE({p}, analysis_json)
            WHERE activity_id = {p}
            """,
            (json.dumps(splits), json.dumps(hr_zones), json.dumps(chart_series), laps_str, analysis_str, str(external_id)),
        )
    else:
        cur.execute(
            f"INSERT INTO activity_streams (activity_id, splits_json, hr_zones_json, chart_series_json, laps_json, analysis_json) VALUES ({p}, {p}, {p}, {p}, {p}, {p})",
            (str(external_id), json.dumps(splits), json.dumps(hr_zones), json.dumps(chart_series), laps_str, analysis_str),
        )

    # Recompute physiological metrics with real streams + detect segments
    cur.execute(f"SELECT * FROM activities WHERE external_id = {p}", (str(external_id),))
    act_rows = _rows_to_dicts(cur, cur.fetchall())
    act_result: Optional[Dict[str, Any]] = None
    if act_rows:
        act = act_rows[0]
        ftp = _get_ftp_from_conn(cur, p)
        dur_min = float(act.get("duration_min") or 0)
        rel_effort = compute_relative_effort(dur_min, hr_zones=hr_zones, rpe=act.get("rpe"), avg_hr=act.get("avg_hr"))
        phys = compute_cycling_and_vam_metrics(
            act.get("sport_type", "Carrera"),
            float(act.get("distance_km") or 0),
            dur_min,
            float(act.get("elevation_gain") or elevation_gain or 0),
            chart_series=chart_series,
            ftp=ftp,
            existing_power_w=act.get("avg_power_w"),
        )
        cur.execute(
            f"UPDATE activities SET relative_effort={p}, avg_power_w={p}, energy_kj={p}, intensity_pct={p}, vam_mh={p} WHERE external_id={p}",
            (rel_effort, phys["avg_power_w"], phys["energy_kj"], phys["intensity_pct"], phys["vam_mh"], str(external_id)),
        )
        if polyline:
            _detect_segments_in_conn(
                cur, p, str(external_id), act.get("sport_type", "Carrera"),
                polyline, dur_min, act.get("avg_hr"), act.get("start_date", ""), chart_series=chart_series
            )

        cur.execute(
            f"""
            SELECT se.*, s.name AS segment_name, s.distance_m
            FROM segment_efforts se
            JOIN segments s ON s.id = se.segment_id
            WHERE se.activity_id = {p}
            ORDER BY se.elapsed_sec ASC
            """,
            (str(external_id),),
        )
        seg_efforts = _rows_to_dicts(cur, cur.fetchall())
        for se in seg_efforts:
            sec = int(round(float(se.get("elapsed_sec") or 0)))
            se["elapsed_str"] = f"{sec // 60}:{sec % 60:02d}"

        act["relative_effort"] = rel_effort
        act.update(phys)
        act["polyline"] = polyline if polyline is not None else (json.loads(act["polyline_json"]) if act.get("polyline_json") else [])
        act["splits"] = splits
        act["hr_zones"] = hr_zones
        act["chart_series"] = chart_series
        act["segment_efforts"] = seg_efforts
        act_result = act

    conn.commit()
    conn.close()

    recalculate_gear_and_prs()
    return act_result


_ACT_COLS_NO_POLY = (
    "id, external_id, source, sport_type, name, start_date, distance_km, duration_min, "
    "elevation_gain, elevation_loss, avg_hr, max_hr, calories, avg_pace_str, aerobic_te, relative_effort, "
    "rpe, avg_power_w, energy_kj, intensity_pct, vam_mh, moving_duration_min, "
    "elapsed_duration_min, avg_cadence, avg_temp_c, device_name, gear_id, description, private_notes, "
    "timezone, strava_id, data_quality_json"
)


def get_activities_paginated(
    limit: int = 20,
    offset: int = 0,
    sport_type: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    include_polyline: bool = True,
    user_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Optimized paginated query with optional sport/date/user_id filters; never loads activity_streams."""
    init_db()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)

        clauses = []
        params: List[Any] = []
        if user_id:
            clauses.append(f"user_id = {p}")
            params.append(str(user_id).strip())
        if sport_type and sport_type not in ("Todo", "all", ""):
            clauses.append(f"sport_type = {p}")
            params.append(sport_type)
        if date_from:
            clauses.append(f"start_date >= {p}")
            params.append(date_from[:10])
        if date_to:
            clauses.append(f"start_date <= {p}")
            params.append(f"{date_to[:10]}Z")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cols = f"{_ACT_COLS_NO_POLY}, polyline_json" if include_polyline else _ACT_COLS_NO_POLY
        cur.execute(
            f"SELECT {cols}, COUNT(*) OVER() AS _total_count FROM activities {where_sql} ORDER BY start_date DESC LIMIT {p} OFFSET {p}",
            tuple(params + [limit, offset]),
        )
        rows = _rows_to_dicts(cur, cur.fetchall())
    finally:
        conn.close()

    total_count = int(rows[0]["_total_count"]) if rows else 0
    for r in rows:
        r.pop("_total_count", None)

    for r in rows:
        if include_polyline and r.get("polyline_json"):
            try:
                r["polyline"] = json.loads(r["polyline_json"])
            except Exception:
                r["polyline"] = []
        else:
            r["polyline"] = []
        r.pop("polyline_json", None)

    return {
        "activities": rows,
        "total_count": total_count,
        "has_more": (offset + len(rows)) < total_count,
        "limit": limit,
        "offset": offset,
    }


def get_daily_summaries(date_from: Optional[str] = None, date_to: Optional[str] = None) -> List[Dict[str, Any]]:
    """Returns precomputed daily rollups; auto-seeds from activities if empty."""
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)

    clauses = []
    params: List[Any] = []
    if date_from:
        clauses.append(f"date >= {p}")
        params.append(date_from[:10])
    if date_to:
        clauses.append(f"date <= {p}")
        params.append(date_to[:10])
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    cur.execute(f"SELECT * FROM daily_summaries {where_sql} ORDER BY date ASC", tuple(params))
    rows = _rows_to_dicts(cur, cur.fetchall())

    if not rows:
        cur.execute("SELECT COUNT(*) FROM daily_summaries")
        cnt = int(cur.fetchone()[0] or 0)
        if cnt == 0:
            cur.execute("SELECT COUNT(*) FROM activities")
            if int(cur.fetchone()[0] or 0) > 0:
                conn.close()
                rebuild_daily_summaries()
                conn = _get_conn()
                cur = conn.cursor()
                cur.execute(f"SELECT * FROM daily_summaries {where_sql} ORDER BY date ASC", tuple(params))
                rows = _rows_to_dicts(cur, cur.fetchall())

    conn.close()
    return rows


def get_activities_for_analytics(days: int = 730, user_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Lightweight projection (no polylines or raw payloads) for analytics_engine."""
    from datetime import timedelta
    init_db()
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        if user_id:
            cur.execute(
                f"SELECT external_id, source, sport_type, name, start_date, distance_km, duration_min, "
                f"elevation_gain, elevation_loss, avg_hr, max_hr, relative_effort, avg_cadence, avg_power_w "
                f"FROM activities WHERE user_id = {p} AND start_date >= {p} ORDER BY start_date DESC",
                (str(user_id).strip(), cutoff),
            )
        else:
            cur.execute(
                f"SELECT external_id, source, sport_type, name, start_date, distance_km, duration_min, "
                f"elevation_gain, elevation_loss, avg_hr, max_hr, relative_effort, avg_cadence, avg_power_w "
                f"FROM activities WHERE start_date >= {p} ORDER BY start_date DESC",
                (cutoff,),
            )
        return _rows_to_dicts(cur, cur.fetchall())
    finally:
        conn.close()


def get_cached_hr_zones(limit: int = 150) -> List[Dict[str, Any]]:
    """Returns cached hr_zones_json rows from activity_streams without loading chart_series."""
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    cur.execute(
        f"SELECT activity_id, hr_zones_json FROM activity_streams WHERE hr_zones_json IS NOT NULL LIMIT {p}",
        (limit,),
    )
    rows = _rows_to_dicts(cur, cur.fetchall())
    conn.close()
    return rows
    """Returns data integrity, source distribution, cache coverage, and anomaly counts."""
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM activities")
    total = int(cur.fetchone()[0] or 0)
    cur.execute("SELECT source, COUNT(*) FROM activities GROUP BY source")
    by_source = {str(r[0] or "Desconocida"): int(r[1]) for r in cur.fetchall()}
    cur.execute("SELECT COUNT(*) FROM activity_streams")
    streams_cached = int(cur.fetchone()[0] or 0)
    cur.execute("SELECT COUNT(*) FROM daily_summaries")
    summaries_days = int(cur.fetchone()[0] or 0)
    cur.execute("SELECT MIN(start_date), MAX(start_date) FROM activities")
    min_d, max_d = cur.fetchone()
    cur.execute("SELECT data_quality_json FROM activities WHERE data_quality_json IS NOT NULL")
    anomaly_counts: Dict[str, int] = {}
    for (dq_raw,) in cur.fetchall():
        try:
            dq = json.loads(dq_raw)
            for anom in dq.get("anomalies", []):
                anomaly_counts[anom] = anomaly_counts.get(anom, 0) + 1
        except Exception:
            pass
    conn.close()
    return {
        "activities_total": total,
        "by_source": by_source,
        "streams_cached": streams_cached,
        "daily_summaries_days": summaries_days,
        "date_range": {"min": min_d, "max": max_d},
        "anomalies": anomaly_counts,
    }


def get_all_activities(
    limit: int = 50,
    include_polyline: bool = True,
    user_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    return get_activities_paginated(
        limit=limit, offset=0, include_polyline=include_polyline, user_id=user_id
    )["activities"]


def get_streamed_activity_ids() -> set:
    """Returns set of external_ids that already have cached streams in activity_streams."""
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    cur.execute("SELECT activity_id FROM activity_streams")
    ids = {str(row[0]) for row in cur.fetchall() if row[0]}
    conn.close()
    return ids


def get_activity_detail(external_id: str, user_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    if user_id:
        cur.execute(
            f"SELECT * FROM activities WHERE external_id = {p} AND user_id = {p}",
            (str(external_id), str(user_id).strip()),
        )
    else:
        cur.execute(f"SELECT * FROM activities WHERE external_id = {p}", (str(external_id),))
    act_rows = _rows_to_dicts(cur, cur.fetchall())
    if not act_rows:
        conn.close()
        return None
    act = act_rows[0]
    act["polyline"] = json.loads(act["polyline_json"]) if act.get("polyline_json") else []

    cur.execute(f"SELECT * FROM activity_streams WHERE activity_id = {p}", (str(external_id),))
    st_rows = _rows_to_dicts(cur, cur.fetchall())

    cur.execute(
        f"""
        SELECT se.*, s.name AS segment_name, s.distance_m
        FROM segment_efforts se
        JOIN segments s ON s.id = se.segment_id
        WHERE se.activity_id = {p}
        ORDER BY se.elapsed_sec ASC
        """,
        (str(external_id),),
    )
    seg_efforts = _rows_to_dicts(cur, cur.fetchall())
    for se in seg_efforts:
        sec = int(round(float(se.get("elapsed_sec") or 0)))
        se["elapsed_str"] = f"{sec // 60}:{sec % 60:02d}"
    act["segment_efforts"] = seg_efforts

    conn.close()

    if st_rows:
        st = st_rows[0]
        act["splits"] = json.loads(st["splits_json"]) if st.get("splits_json") else []
        act["hr_zones"] = json.loads(st["hr_zones_json"]) if st.get("hr_zones_json") else []
        act["chart_series"] = json.loads(st["chart_series_json"]) if st.get("chart_series_json") else {}
        act["laps"] = json.loads(st["laps_json"]) if st.get("laps_json") else []
        act["analysis"] = json.loads(st["analysis_json"]) if st.get("analysis_json") else None
    else:
        act["splits"] = []
        act["hr_zones"] = []
        act["chart_series"] = {}
        act["laps"] = []
        act["analysis"] = None

    # Lazy-fill physiological metrics for pre-existing activities
    if act.get("relative_effort") is None:
        act["relative_effort"] = compute_relative_effort(
            float(act.get("duration_min") or 0),
            hr_zones=act["hr_zones"] or None,
            rpe=act.get("rpe"),
            avg_hr=act.get("avg_hr"),
        )
    if act.get("vam_mh") is None or (act.get("sport_type") == "Ciclismo" and act.get("avg_power_w") is None):
        ftp_str = get_setting("ftp")
        ftp = float(ftp_str) if ftp_str else 220.0
        phys = compute_cycling_and_vam_metrics(
            act.get("sport_type", "Carrera"),
            float(act.get("distance_km") or 0),
            float(act.get("duration_min") or 0),
            float(act.get("elevation_gain") or 0),
            chart_series=act["chart_series"] or None,
            ftp=ftp,
            existing_power_w=act.get("avg_power_w"),
        )
        for k, v in phys.items():
            if act.get(k) is None:
                act[k] = v
    return act


def _sliding_window_best_time_sec(chart_series: Dict[str, Any], target_km: float) -> Optional[float]:
    """Finds fastest sliding window elapsed seconds for target_km in chart_series."""
    dists = chart_series.get("dist_km") or []
    if len(dists) < 4:
        return None
    times = chart_series.get("time_sec") or []
    paces = chart_series.get("pace_sec") or []

    # Reconstruct cumulative time if time_sec is missing or incomplete
    cum_t: List[float] = []
    if len(times) == len(dists) and all(t is not None for t in times):
        cum_t = [float(t) for t in times]
    else:
        t_acc = 0.0
        cum_t.append(0.0)
        for i in range(1, len(dists)):
            dd = max(0.0, float(dists[i] or 0) - float(dists[i - 1] or 0))
            pace = float(paces[i]) if (i < len(paces) and paces[i]) else 330.0
            t_acc += dd * pace
            cum_t.append(t_acc)

    d_arr = [float(d or 0) for d in dists]
    if d_arr[-1] < target_km:
        return None

    best_sec: Optional[float] = None
    left = 0
    for right in range(1, len(d_arr)):
        while left < right and (d_arr[right] - d_arr[left]) >= target_km:
            span_d = d_arr[right] - d_arr[left]
            span_t = cum_t[right] - cum_t[left]
            if span_d > 0 and span_t > 0:
                # Linearly normalize exact target_km segment
                est = span_t * (target_km / span_d)
                if est > target_km * 120.0:  # Sanity floor: faster than 2:00/km is GPS glitch
                    if best_sec is None or est < best_sec:
                        best_sec = est
            left += 1
    return best_sec


def recalculate_gear_and_prs() -> None:
    """Recomputes active Gear km and GPS Personal Records (sliding window 1K, 5K, 10K, 21K, Bike) from DB."""
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)

    cur.execute("SELECT external_id, name, sport_type, distance_km, duration_min, start_date FROM activities")
    acts = _rows_to_dicts(cur, cur.fetchall())

    cur.execute("SELECT activity_id, chart_series_json FROM activity_streams")
    stream_rows = _rows_to_dicts(cur, cur.fetchall())
    streams_by_id: Dict[str, Dict[str, Any]] = {}
    for sr in stream_rows:
        if sr.get("chart_series_json"):
            try:
                streams_by_id[str(sr["activity_id"])] = json.loads(sr["chart_series_json"])
            except Exception:
                pass

    cur.execute("SELECT * FROM gear WHERE active = 1")
    active_gear = _rows_to_dicts(cur, cur.fetchall())

    for g in active_gear:
        target_sport = "Carrera" if g.get("gear_type") == "shoes" else "Ciclismo"
        created_dt = (g.get("created_at") or "").strip()[:10]
        km_sum = sum(
            float(a["distance_km"] or 0)
            for a in acts
            if a.get("sport_type") == target_sport
            and (not created_dt or (a.get("start_date") or "")[:10] >= created_dt)
        )
        cur.execute(f"UPDATE gear SET logged_km = {p} WHERE id = {p}", (round(km_sum, 1), g["id"]))

    # Compute running GPS PRs using sliding window when chart_series exists, else global pace
    run_targets = [("1K", 1.0), ("5K", 5.0), ("10K", 10.0), ("21K", 21.1)]
    prs = []
    for label, target_km in run_targets:
        eligible = [
            a for a in acts
            if a["sport_type"] == "Carrera"
            and float(a["distance_km"] or 0) >= target_km
            and float(a["duration_min"] or 0) > 0
        ]
        if eligible:
            best_act = None
            best_sec = None
            for a in eligible:
                cs = streams_by_id.get(str(a["external_id"]))
                win_sec = _sliding_window_best_time_sec(cs, target_km) if cs else None
                est_sec = win_sec if win_sec is not None else ((float(a["duration_min"]) * 60.0) / float(a["distance_km"])) * target_km
                if best_sec is None or est_sec < best_sec:
                    best_sec = est_sec
                    best_act = a
            if best_act and best_sec is not None:
                m = int(best_sec // 60)
                s = int(best_sec % 60)
                h = m // 60
                val_str = f"{h}:{m%60:02d}:{s:02d}" if h > 0 else f"{m}:{s:02d}"
                prs.append((label, f"Mejor {label}", val_str, round(best_sec, 1), best_act["external_id"], best_act["name"], best_act["start_date"]))

    bikes = [a for a in acts if a["sport_type"] == "Ciclismo" and float(a["distance_km"] or 0) > 0]
    if bikes:
        best_dist = max(bikes, key=lambda a: float(a["distance_km"] or 0))
        prs.append(("BIKE_DIST", "Mayor Distancia Bici", f"{best_dist['distance_km']} km", float(best_dist["distance_km"]), best_dist["external_id"], best_dist["name"], best_dist["start_date"]))
        best_speed = max(bikes, key=lambda a: (float(a["distance_km"]) / (float(a["duration_min"]) / 60.0)) if float(a["duration_min"] or 0) > 0 else 0)
        spd = float(best_speed["distance_km"]) / (float(best_speed["duration_min"]) / 60.0)
        prs.append(("BIKE_SPD", "Mejor Media Bici", f"{spd:.1f} km/h", round(spd, 2), best_speed["external_id"], best_speed["name"], best_speed["start_date"]))

    for cat, lbl, val, sec, aid, aname, dt in prs:
        cur.execute(f"SELECT category, COALESCE(is_official, 0) FROM personal_records WHERE category = {p}", (cat,))
        row = cur.fetchone()
        if row:
            if int(row[1] or 0) == 0:
                cur.execute(
                    f"UPDATE personal_records SET label={p}, best_value={p}, best_seconds={p}, activity_id={p}, activity_name={p}, achieved_date={p}, is_official=0 WHERE category={p}",
                    (lbl, val, sec, aid, aname, dt, cat),
                )
        else:
            cur.execute(
                f"INSERT INTO personal_records (category, label, best_value, best_seconds, activity_id, activity_name, achieved_date, is_official) VALUES ({','.join([p]*8)})",
                (cat, lbl, val, sec, aid, aname, dt, 0),
            )

    conn.commit()
    conn.close()



def update_activity_metadata(
    external_id: str,
    description: Optional[str] = None,
    private_notes: Optional[str] = None,
    gear_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Updates editable Strava-style activity metadata (description, private_notes, gear_id)."""
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)

    sets = []
    vals: List[Any] = []
    if description is not None:
        sets.append(f"description = {p}")
        vals.append(description)
    if private_notes is not None:
        sets.append(f"private_notes = {p}")
        vals.append(private_notes)
    if gear_id is not None:
        sets.append(f"gear_id = {p}")
        vals.append(int(gear_id) if gear_id > 0 else None)

    if sets:
        vals.append(str(external_id))
        cur.execute(f"UPDATE activities SET {', '.join(sets)} WHERE external_id = {p}", tuple(vals))
        conn.commit()
    conn.close()

    return get_activity_detail(external_id)


def save_activity_analysis(
    external_id: str,
    analysis: Dict[str, Any],
    laps: Optional[List[Dict[str, Any]]] = None,
) -> None:
    """Caches deep activity analysis and optional resolved laps in activity_streams."""
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    laps_str = json.dumps(laps) if laps is not None else None
    analysis_str = json.dumps(analysis)
    cur.execute(f"SELECT activity_id FROM activity_streams WHERE activity_id = {p}", (str(external_id),))
    if cur.fetchone():
        cur.execute(
            f"""
            UPDATE activity_streams
            SET analysis_json = {p},
                laps_json = COALESCE({p}, laps_json)
            WHERE activity_id = {p}
            """,
            (analysis_str, laps_str, str(external_id)),
        )
    else:
        cur.execute(
            f"INSERT INTO activity_streams (activity_id, splits_json, hr_zones_json, chart_series_json, laps_json, analysis_json) VALUES ({p}, {p}, {p}, {p}, {p}, {p})",
            (str(external_id), "[]", "[]", "{}", laps_str or "[]", analysis_str),
        )
    conn.commit()
    conn.close()



def update_activity_rpe(external_id: str, rpe: int) -> Optional[Dict[str, Any]]:
    """Stores RPE (1-10) and recalculates relative_effort when HR zones are absent (or updates RPE)."""
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)

    cur.execute(f"SELECT * FROM activities WHERE external_id = {p}", (str(external_id),))
    rows = _rows_to_dicts(cur, cur.fetchall())
    if not rows:
        conn.close()
        return None
    act = rows[0]

    cur.execute(f"SELECT hr_zones_json FROM activity_streams WHERE activity_id = {p}", (str(external_id),))
    st = cur.fetchone()
    hr_zones = json.loads(st[0]) if (st and st[0]) else None

    dur_min = float(act.get("duration_min") or 0)
    # Use RPE formula if no HR zones exist, or if user explicitly overrides via RPE when no HR stream
    if hr_zones and sum(float(z.get("pct") or 0) for z in hr_zones) > 0:
        rel_effort = compute_relative_effort(dur_min, hr_zones=hr_zones, rpe=rpe, avg_hr=act.get("avg_hr"))
    else:
        rel_effort = compute_relative_effort(dur_min, hr_zones=None, rpe=rpe, avg_hr=None)

    cur.execute(
        f"UPDATE activities SET rpe = {p}, relative_effort = {p} WHERE external_id = {p}",
        (int(rpe), rel_effort, str(external_id)),
    )
    conn.commit()
    conn.close()

    return {"external_id": external_id, "rpe": int(rpe), "relative_effort": rel_effort}


def upsert_official_pr(category: str, label: str, best_value: str, achieved_date: str = "") -> List[Dict[str, Any]]:
    """Creates or updates a manual Official Personal Record (is_official = 1)."""
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    cat_key = f"OFFICIAL_{category.strip().upper().replace(' ', '_')}"
    dt = achieved_date.strip() or date.today().isoformat()

    cur.execute(f"SELECT category FROM personal_records WHERE category = {p}", (cat_key,))
    if cur.fetchone():
        cur.execute(
            f"UPDATE personal_records SET label={p}, best_value={p}, achieved_date={p}, is_official=1 WHERE category={p}",
            (label.strip(), best_value.strip(), dt, cat_key),
        )
    else:
        cur.execute(
            f"INSERT INTO personal_records (category, label, best_value, best_seconds, activity_id, activity_name, achieved_date, is_official) VALUES ({','.join([p]*8)})",
            (cat_key, label.strip(), best_value.strip(), None, "", "Marca Oficial", dt, 1),
        )
    conn.commit()
    conn.close()

    return get_personal_records()


def create_segment(
    name: str,
    sport_type: str,
    start_lat: float,
    start_lon: float,
    end_lat: float,
    end_lon: float,
    distance_m: float = 0.0,
    elevation_gain: float = 0.0,
    path_polyline: Optional[List[List[float]]] = None,
    user_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Creates a custom segment and scans existing activities with polylines for efforts."""
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)

    dist = float(distance_m or 0)
    if dist <= 0 and path_polyline and len(path_polyline) >= 2:
        dist = sum(
            haversine_m(
                float(path_polyline[i - 1][0]),
                float(path_polyline[i - 1][1]),
                float(path_polyline[i][0]),
                float(path_polyline[i][1]),
            )
            for i in range(1, len(path_polyline))
        )
    if dist <= 0:
        dist = haversine_m(start_lat, start_lon, end_lat, end_lon)
    dist = round(dist, 1)

    poly_json = json.dumps(path_polyline) if path_polyline and len(path_polyline) >= 2 else None
    cur.execute(
        f"""INSERT INTO segments
            (name, sport_type, start_lat, start_lon, end_lat, end_lon, distance_m, elevation_gain, path_polyline_json, user_id)
            VALUES ({','.join([p]*10)})""",
        (
            name.strip(),
            sport_type,
            float(start_lat),
            float(start_lon),
            float(end_lat),
            float(end_lon),
            dist,
            float(elevation_gain or 0),
            poly_json,
            user_id,
        ),
    )
    cur.execute("SELECT MAX(id) FROM segments")
    row_id = cur.fetchone()
    seg_id = int(row_id[0]) if row_id and row_id[0] is not None else None
    conn.commit()

    # Scan existing activities with polylines + streams so historical efforts appear immediately
    cur.execute(
        f"""SELECT a.*, s.chart_series_json
            FROM activities a
            LEFT JOIN activity_streams s ON s.activity_id = a.external_id
            WHERE a.sport_type = {p} AND a.polyline_json IS NOT NULL""",
        (sport_type,),
    )
    acts = _rows_to_dicts(cur, cur.fetchall())
    for a in acts:
        try:
            poly = json.loads(a["polyline_json"])
        except Exception:
            poly = []
        try:
            cs = json.loads(a["chart_series_json"]) if a.get("chart_series_json") else None
        except Exception:
            cs = None
        if poly:
            _detect_segments_in_conn(
                cur,
                p,
                a["external_id"],
                sport_type,
                poly,
                float(a.get("duration_min") or 0),
                a.get("avg_hr"),
                a.get("start_date", ""),
                chart_series=cs,
            )
    conn.commit()
    conn.close()

    return {"status": "ok", "segment_id": seg_id, "name": name.strip()}


def create_segment_from_activity(
    name: str,
    activity_id: str,
    start_idx: int,
    end_idx: int,
    user_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Creates a personal segment from an activity GPS slice [start_idx..end_idx] and rescans history."""
    act = get_activity_detail(str(activity_id))
    if not act:
        raise ValueError("Actividad no encontrada")
    poly = act.get("polyline") or []
    if len(poly) < 2:
        raise ValueError("La actividad no tiene polilínea GPS")
    if start_idx < 0 or end_idx >= len(poly) or start_idx >= end_idx:
        raise ValueError("Rango de índices GPS inválido para crear segmento")

    sub_poly = [[float(pt[0]), float(pt[1])] for pt in poly[start_idx : end_idx + 1]]
    dist_m = sum(
        haversine_m(sub_poly[i - 1][0], sub_poly[i - 1][1], sub_poly[i][0], sub_poly[i][1])
        for i in range(1, len(sub_poly))
    )

    elev_gain = 0.0
    chart_series = act.get("chart_series") or {}
    elev_series = chart_series.get("elevation") or []
    if len(elev_series) == len(poly):
        sub_elev = [float(v) for v in elev_series[start_idx : end_idx + 1] if v is not None]
        for i in range(1, len(sub_elev)):
            delta = sub_elev[i] - sub_elev[i - 1]
            if delta > 0.3:
                elev_gain += delta

    sport = act.get("sport_type") or "running"
    return create_segment(
        name=name,
        sport_type=sport,
        start_lat=sub_poly[0][0],
        start_lon=sub_poly[0][1],
        end_lat=sub_poly[-1][0],
        end_lon=sub_poly[-1][1],
        distance_m=round(dist_m, 1),
        elevation_gain=round(elev_gain, 1),
        path_polyline=sub_poly,
        user_id=user_id,
    )


def rescan_segment_efforts(segment_id: int) -> Dict[str, Any]:
    """Re-scans stored activities for a specific segment using corridor matching."""
    import analytics_engine

    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)

    cur.execute(f"SELECT * FROM segments WHERE id = {p}", (int(segment_id),))
    seg_rows = _rows_to_dicts(cur, cur.fetchall())
    if not seg_rows:
        conn.close()
        raise ValueError("Segmento no encontrado")
    seg = seg_rows[0]

    cur.execute(
        f"""SELECT a.*, s.chart_series_json
            FROM activities a
            LEFT JOIN activity_streams s ON s.activity_id = a.external_id
            WHERE a.sport_type = {p} AND a.polyline_json IS NOT NULL""",
        (seg["sport_type"],),
    )
    acts = _rows_to_dicts(cur, cur.fetchall())
    matched_count = 0

    for a in acts:
        try:
            poly = json.loads(a["polyline_json"])
        except Exception:
            poly = []
        if not poly or len(poly) < 3:
            continue
        try:
            cs = json.loads(a["chart_series_json"]) if a.get("chart_series_json") else None
        except Exception:
            cs = None

        times = (cs or {}).get("time_sec") or []
        hr_series = (cs or {}).get("hr") or []
        total_sec = float(a.get("duration_min") or 0) * 60.0

        matched = analytics_engine.match_segment_to_track(
            seg,
            poly,
            time_sec=times if times else None,
            total_duration_sec=total_sec,
            hr_series=hr_series if hr_series else None,
        )
        if not matched:
            continue

        matched_count += 1
        elapsed_sec = matched["elapsed_sec"]
        effort_hr = matched["avg_hr"] if matched.get("avg_hr") is not None else a.get("avg_hr")
        vam = matched.get("vam_mh")
        start_date = a.get("start_date", "")

        cur.execute(
            f"SELECT id FROM segment_efforts WHERE segment_id = {p} AND activity_id = {p}",
            (seg["id"], str(a["external_id"])),
        )
        existing = cur.fetchone()
        if existing:
            cur.execute(
                f"UPDATE segment_efforts SET elapsed_sec = {p}, avg_hr = {p}, vam_mh = {p}, achieved_date = {p} WHERE id = {p}",
                (round(elapsed_sec, 1), effort_hr, vam, start_date, existing[0]),
            )
        else:
            cur.execute(
                f"INSERT INTO segment_efforts (segment_id, activity_id, elapsed_sec, avg_hr, vam_mh, achieved_date) VALUES ({','.join([p]*6)})",
                (seg["id"], str(a["external_id"]), round(elapsed_sec, 1), effort_hr, vam, start_date),
            )

    conn.commit()
    conn.close()
    return {"status": "ok", "segment_id": int(segment_id), "matched_activities": matched_count}


def get_segment_progression(segment_id: int, ref_date: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Returns physiological progression (PR, 90d Local Legend, HR efficiency) for one segment."""
    import analytics_engine

    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)

    cur.execute(f"SELECT * FROM segments WHERE id = {p}", (int(segment_id),))
    seg_rows = _rows_to_dicts(cur, cur.fetchall())
    if not seg_rows:
        conn.close()
        return None
    seg = seg_rows[0]

    cur.execute(
        f"""
        SELECT se.*, a.name AS activity_name
        FROM segment_efforts se
        LEFT JOIN activities a ON a.external_id = se.activity_id
        WHERE se.segment_id = {p}
        ORDER BY se.achieved_date ASC, se.id ASC
        """,
        (seg["id"],),
    )
    efforts = _rows_to_dicts(cur, cur.fetchall())
    conn.close()

    return analytics_engine.compute_segment_progression(seg, efforts, ref_date=ref_date)


def get_segments_with_efforts() -> List[Dict[str, Any]]:
    """Returns all saved segments along with their historical efforts sorted fastest-first."""
    import analytics_engine

    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    cur.execute("SELECT * FROM segments ORDER BY id DESC")
    segs = _rows_to_dicts(cur, cur.fetchall())
    for seg in segs:
        cur.execute(
            f"""
            SELECT se.*, a.name AS activity_name
            FROM segment_efforts se
            LEFT JOIN activities a ON a.external_id = se.activity_id
            WHERE se.segment_id = {p}
            ORDER BY se.elapsed_sec ASC
            """,
            (seg["id"],),
        )
        efforts = _rows_to_dicts(cur, cur.fetchall())
        for e in efforts:
            sec = int(round(float(e.get("elapsed_sec") or 0)))
            m, s = sec // 60, sec % 60
            e["elapsed_str"] = f"{m}:{s:02d}"
        seg["efforts"] = efforts
        seg["best_effort"] = efforts[0] if efforts else None
        prog = analytics_engine.compute_segment_progression(seg, efforts)
        seg["efforts_90d_count"] = prog["efforts_90d_count"]
        seg["local_legend_90d_count"] = prog["local_legend_90d_count"]
        seg["trend_label"] = prog["trend_label"]
        seg["efficiency_delta_pct"] = prog["efficiency_delta_pct"]
    conn.close()
    return segs


def get_personal_heatmap_data(
    sport_type: Optional[str] = None,
    days: Optional[int] = None,
    ref_date: Optional[str] = None,
    user_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Loads stored GPS polylines and builds the personal heatmap payload."""
    import analytics_engine

    init_db()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)

        clauses = ["polyline_json IS NOT NULL"]
        params: List[Any] = []
        if user_id:
            clauses.append(f"user_id = {p}")
            params.append(str(user_id).strip())
        sport_filter = (sport_type or "").strip().lower()
        if sport_filter and sport_filter not in ("all", "todos", "todo"):
            clauses.append(f"LOWER(sport_type) = {p}")
            params.append(sport_filter)

        cur.execute(
            f"""SELECT external_id, name, sport_type, distance_km, start_date, polyline_json
                FROM activities
                WHERE {' AND '.join(clauses)}
                ORDER BY start_date DESC""",
            tuple(params),
        )
        rows = _rows_to_dicts(cur, cur.fetchall())
    finally:
        conn.close()

    parsed_acts: List[Dict[str, Any]] = []
    for r in rows:
        try:
            poly = json.loads(r["polyline_json"])
        except Exception:
            poly = []
        if poly and len(poly) >= 2:
            parsed_acts.append({
                "external_id": r.get("external_id"),
                "name": r.get("name"),
                "sport_type": r.get("sport_type"),
                "distance_km": r.get("distance_km"),
                "start_date": r.get("start_date"),
                "polyline": poly,
            })

    return analytics_engine.build_personal_heatmap(
        parsed_acts,
        sport_type=sport_type,
        days=days,
        ref_date=ref_date,
    )


def save_privacy_zone(label: str, lat: float, lon: float, radius_m: float = 250.0, user_id: str = "aaron") -> Dict[str, Any]:
    init_db()
    uid = str(user_id or "aaron").strip() or "aaron"
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        now_str = datetime.now().isoformat()
        cur.execute(
            f"INSERT INTO privacy_zones (label, lat, lon, radius_m, enabled, created_at, user_id) VALUES ({','.join([p]*7)})",
            ((label or "Casa").strip(), float(lat), float(lon), max(50.0, float(radius_m or 250.0)), 1, now_str, uid),
        )
        cur.execute("SELECT MAX(id) FROM privacy_zones")
        row = cur.fetchone()
        zone_id = int(row[0]) if row and row[0] is not None else None
        conn.commit()
        return {"status": "ok", "id": zone_id, "label": (label or "Casa").strip()}
    finally:
        conn.close()


def get_privacy_zones(user_id: Optional[str] = None) -> List[Dict[str, Any]]:
    init_db()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        if user_id:
            cur.execute(f"SELECT * FROM privacy_zones WHERE user_id = {p} ORDER BY id DESC", (str(user_id).strip(),))
        else:
            cur.execute("SELECT * FROM privacy_zones ORDER BY id DESC")
        return _rows_to_dicts(cur, cur.fetchall())
    finally:
        conn.close()


def delete_privacy_zone(zone_id: int, user_id: Optional[str] = None) -> Dict[str, Any]:
    init_db()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        if user_id:
            cur.execute(f"DELETE FROM privacy_zones WHERE id = {p} AND user_id = {p}", (int(zone_id), str(user_id).strip()))
        else:
            cur.execute(f"DELETE FROM privacy_zones WHERE id = {p}", (int(zone_id),))
        conn.commit()
        return {"status": "ok", "deleted_id": int(zone_id)}
    finally:
        conn.close()


def create_route_from_activity(name: str, activity_id: str, apply_privacy: bool = True, user_id: str = "aaron") -> Dict[str, Any]:
    import analytics_engine

    uid = str(user_id or "aaron").strip() or "aaron"
    act = get_activity_detail(str(activity_id), user_id=uid if user_id else None)
    if not act:
        raise ValueError("Actividad no encontrada")
    poly = act.get("polyline") or []
    if len(poly) < 2:
        raise ValueError("La actividad no tiene polilínea GPS")

    elevs = (act.get("chart_series") or {}).get("elevation")
    if elevs and len(elevs) != len(poly):
        elevs = None

    if apply_privacy:
        zones = get_privacy_zones(user_id=uid)
        poly, elevs = analytics_engine.trim_polyline_privacy(poly, elevs, zones)

    profile = analytics_engine.compute_route_profile(poly, elevs)
    sport = act.get("sport_type") or "running"
    now_str = datetime.now().isoformat()

    init_db()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        cur.execute(
            f"""INSERT INTO routes
                (name, sport_type, distance_m, elevation_gain, elevation_loss, polyline_json, elevations_json, source_activity_id, created_at, user_id)
                VALUES ({','.join([p]*10)})""",
            (
                name.strip(),
                sport,
                profile["distance_m"],
                profile["elevation_gain"],
                profile["elevation_loss"],
                json.dumps(poly),
                json.dumps(elevs) if elevs else None,
                str(activity_id),
                now_str,
                uid,
            ),
        )
        cur.execute("SELECT MAX(id) FROM routes")
        row = cur.fetchone()
        route_id = int(row[0]) if row and row[0] is not None else None
        conn.commit()
    finally:
        conn.close()

    return {
        "status": "ok",
        "route_id": route_id,
        "name": name.strip(),
        "sport_type": sport,
        "profile": profile,
    }


def get_routes(user_id: Optional[str] = None) -> List[Dict[str, Any]]:
    import analytics_engine

    init_db()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        if user_id:
            cur.execute(f"SELECT * FROM routes WHERE user_id = {p} ORDER BY id DESC", (str(user_id).strip(),))
        else:
            cur.execute("SELECT * FROM routes ORDER BY id DESC")
        rows = _rows_to_dicts(cur, cur.fetchall())
    finally:
        conn.close()

    for r in rows:
        try:
            poly = json.loads(r.get("polyline_json") or "[]")
        except Exception:
            poly = []
        try:
            elevs = json.loads(r["elevations_json"]) if r.get("elevations_json") else None
        except Exception:
            elevs = None
        r["polyline"] = poly
        r["profile"] = analytics_engine.compute_route_profile(poly, elevs)
    return rows


def get_route_gpx(route_id: int, apply_privacy: bool = True, user_id: Optional[str] = None) -> Optional[Tuple[str, str]]:
    import analytics_engine

    init_db()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        if user_id:
            cur.execute(f"SELECT * FROM routes WHERE id = {p} AND user_id = {p}", (int(route_id), str(user_id).strip()))
        else:
            cur.execute(f"SELECT * FROM routes WHERE id = {p}", (int(route_id),))
        rows = _rows_to_dicts(cur, cur.fetchall())
    finally:
        conn.close()
    if not rows:
        return None
    r = rows[0]
    try:
        poly = json.loads(r.get("polyline_json") or "[]")
    except Exception:
        poly = []
    try:
        elevs = json.loads(r["elevations_json"]) if r.get("elevations_json") else None
    except Exception:
        elevs = None

    if apply_privacy:
        zones = get_privacy_zones(user_id=r.get("user_id") or user_id)
        poly, elevs = analytics_engine.trim_polyline_privacy(poly, elevs, zones)

    gpx_xml = analytics_engine.build_gpx_xml(r.get("name") or "Ruta", r.get("sport_type") or "running", poly, elevs)
    safe_filename = re.sub(r"[^a-zA-Z0-9_-]+", "_", (r.get("name") or f"route_{route_id}").strip()).strip("_") or f"route_{route_id}"
    return gpx_xml, f"{safe_filename}.gpx"


def save_training_goal(
    period: str,
    sport_type: str = "all",
    target_km: float = 0.0,
    target_sessions: int = 0,
    label: str = "",
    user_id: str = "aaron",
) -> Dict[str, Any]:
    init_db()
    uid = str(user_id or "aaron").strip() or "aaron"
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        now_str = datetime.now().isoformat()
        clean_period = "monthly" if str(period or "").lower() == "monthly" else "weekly"
        clean_sport = (sport_type or "all").strip().lower()
        clean_label = (label or f"Objetivo {clean_period} ({clean_sport})").strip()
        cur.execute(
            f"""INSERT INTO training_goals (period, sport_type, target_km, target_sessions, label, active, created_at, user_id)
                VALUES ({','.join([p]*8)})""",
            (clean_period, clean_sport, float(target_km or 0.0), int(target_sessions or 0), clean_label, 1, now_str, uid),
        )
        cur.execute("SELECT MAX(id) FROM training_goals")
        row = cur.fetchone()
        goal_id = int(row[0]) if row and row[0] is not None else None
        conn.commit()
        return {"status": "ok", "id": goal_id, "label": clean_label}
    finally:
        conn.close()


def get_training_goals(user_id: Optional[str] = None) -> List[Dict[str, Any]]:
    init_db()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        if user_id:
            cur.execute(
                f"SELECT * FROM training_goals WHERE active = 1 AND user_id = {p} ORDER BY id DESC",
                (str(user_id).strip(),),
            )
        else:
            cur.execute("SELECT * FROM training_goals WHERE active = 1 ORDER BY id DESC")
        return _rows_to_dicts(cur, cur.fetchall())
    finally:
        conn.close()


def get_upward_trend_report(ref_date: Optional[str] = None, user_id: Optional[str] = None) -> Dict[str, Any]:
    import analytics_engine

    init_db()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        if user_id:
            cur.execute(
                f"SELECT external_id, sport_type, distance_km, duration_min, start_date FROM activities WHERE user_id = {p} ORDER BY start_date DESC LIMIT 400",
                (str(user_id).strip(),),
            )
        else:
            cur.execute("SELECT external_id, sport_type, distance_km, duration_min, start_date FROM activities ORDER BY start_date DESC LIMIT 400")
        acts = _rows_to_dicts(cur, cur.fetchall())
    finally:
        conn.close()

    goals = get_training_goals(user_id=user_id)
    return analytics_engine.evaluate_upward_trend_and_goals(acts, goals=goals, ref_date=ref_date)


def get_gear_wear_alerts(user_id: Optional[str] = None) -> List[Dict[str, Any]]:
    import analytics_engine

    gear = get_gear_list(user_id=user_id)
    return analytics_engine.evaluate_gear_wear_alerts(gear)


def get_personal_records() -> List[Dict[str, Any]]:
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    cur.execute("SELECT * FROM personal_records")
    rows = _rows_to_dicts(cur, cur.fetchall())
    conn.close()
    return rows


def get_gear_list(user_id: Optional[str] = None) -> List[Dict[str, Any]]:
    init_db()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        if user_id:
            cur.execute(f"SELECT * FROM gear WHERE user_id = {p} ORDER BY id ASC", (str(user_id).strip(),))
        else:
            cur.execute("SELECT * FROM gear ORDER BY id ASC")
        rows = _rows_to_dicts(cur, cur.fetchall())
    finally:
        conn.close()
    for r in rows:
        r["total_km"] = round(float(r.get("initial_km") or 0) + float(r.get("logged_km") or 0), 1)
    return rows


def add_or_update_gear(name: str, gear_type: str, brand: str, initial_km: float, alert_km: float, user_id: str = "aaron") -> List[Dict[str, Any]]:
    init_db()
    uid = str(user_id or "aaron").strip() or "aaron"
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        today_str = date.today().isoformat()
        cur.execute(
            f"INSERT INTO gear (name, gear_type, brand, initial_km, logged_km, alert_km, active, created_at, user_id) VALUES ({','.join([p]*9)})",
            (name, gear_type, brand, float(initial_km), 0.0, float(alert_km), 1, today_str, uid),
        )
        conn.commit()
    finally:
        conn.close()

    recalculate_gear_and_prs()
    return get_gear_list(user_id=uid if user_id else None)


def get_setting(key: str) -> Optional[str]:
    init_db()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        cur.execute(f"SELECT value FROM app_settings WHERE key = {p}", (key,))
        row = cur.fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def set_setting(key: str, value: str) -> None:
    init_db()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        cur.execute(f"SELECT key FROM app_settings WHERE key = {p}", (key,))
        if cur.fetchone():
            cur.execute(f"UPDATE app_settings SET value = {p} WHERE key = {p}", (value, key))
        else:
            cur.execute(f"INSERT INTO app_settings (key, value) VALUES ({p}, {p})", (key, value))
        conn.commit()
    finally:
        conn.close()


def atomic_update_setting(key: str, transform_fn) -> str:
    """
    Atomically reads, transforms, and updates an app_settings row inside a locked
    transaction (BEGIN IMMEDIATE on SQLite, SELECT ... FOR UPDATE + CAS on PostgreSQL).
    transform_fn(current_raw: Optional[str]) -> Optional[str]:
      returns new string value to write, or None to leave unchanged.
    """
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    is_pg = (p == "%s")
    for_update = " FOR UPDATE" if is_pg else ""
    try:
        if not is_pg:
            cur.execute("BEGIN IMMEDIATE")
        cur.execute(f"SELECT value FROM app_settings WHERE key = {p}{for_update}", (key,))
        row = cur.fetchone()
        current_raw = row[0] if row else None
        new_val = transform_fn(current_raw)
        if new_val is None:
            conn.rollback()
            return str(current_raw or "")
        if row is not None:
            cur.execute(
                f"UPDATE app_settings SET value = {p} WHERE key = {p} AND value = {p}",
                (new_val, key, current_raw),
            )
            if cur.rowcount != 1:
                raise RuntimeError(f"Conflicto CAS al actualizar setting '{key}'.")
        else:
            cur.execute(f"INSERT INTO app_settings (key, value) VALUES ({p}, {p})", (key, new_val))
        conn.commit()
        return new_val
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


# ==============================================================================
# FASE 5 — DAILY WELLNESS & SUBJECTIVE CHECK-INS PERSISTENCE
# ==============================================================================

_WELLNESS_COLS = [
    "date", "timezone",
    "sleep_total_sec", "sleep_start_local", "sleep_end_local", "time_in_bed_sec",
    "sleep_score", "deep_sleep_sec", "light_sleep_sec", "rem_sleep_sec",
    "awake_sec", "interruptions_count", "nap_sec",
    "steps", "step_goal", "steps_distance_m", "floors_climbed",
    "moderate_intensity_min", "vigorous_intensity_min", "active_calories",
    "total_calories", "sedentary_sec",
    "hrv_last_night", "hrv_weekly_avg", "hrv_status",
    "resting_hr", "avg_hr", "stress_avg", "stress_max",
    "body_battery_most_recent", "body_battery_max", "body_battery_min",
    "body_battery_charged", "body_battery_drained",
    "respiration_avg", "spo2_avg",
    "day_status", "data_quality_json", "sources_json", "synced_at",
]


def _deserialize_wellness_row(row: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(row)
    for jcol in ("data_quality_json", "sources_json"):
        raw = out.get(jcol)
        key = jcol.replace("_json", "")
        if isinstance(raw, str) and raw:
            try:
                out[key] = json.loads(raw)
            except Exception:
                out[key] = {}
        elif isinstance(raw, dict):
            out[key] = raw
        else:
            out[key] = {}
    return out


def upsert_daily_wellness(records: List[Dict[str, Any]]) -> int:
    """
    Idempotent UPSERT into daily_wellness using COALESCE on non-null fields so partial
    syncs never overwrite previously stored valid measurements with NULL.
    Never stores raw personal payloads.
    """
    if not records:
        return 0
    from datetime import date, datetime, timezone as dt_tz
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    now_iso = datetime.now(dt_tz.utc).isoformat()
    touched = 0

    update_cols = [c for c in _WELLNESS_COLS if c != "date"]
    set_clauses = ", ".join(
        f"{c} = COALESCE(EXCLUDED.{c}, daily_wellness.{c})"
        for c in update_cols
    )
    placeholders = ", ".join([p] * len(_WELLNESS_COLS))
    sql = f"""
        INSERT INTO daily_wellness ({', '.join(_WELLNESS_COLS)})
        VALUES ({placeholders})
        ON CONFLICT (date) DO UPDATE SET {set_clauses}
    """

    for rec in records:
        d_str = str(rec.get("date") or rec.get("fecha") or "")[:10]
        if not d_str:
            continue
        dq = rec.get("data_quality") or rec.get("data_quality_json")
        if isinstance(dq, dict):
            dq_str = json.dumps(dq)
        elif isinstance(dq, str):
            dq_str = dq
        else:
            dq_str = None

        src = rec.get("sources") or rec.get("sources_json")
        if isinstance(src, dict):
            src_str = json.dumps(src)
        elif isinstance(src, str):
            src_str = src
        else:
            src_str = None

        vals = [
            d_str,
            rec.get("timezone") or "Europe/Madrid",
            rec.get("sleep_total_sec"),
            rec.get("sleep_start_local"),
            rec.get("sleep_end_local"),
            rec.get("time_in_bed_sec"),
            rec.get("sleep_score"),
            rec.get("deep_sleep_sec"),
            rec.get("light_sleep_sec"),
            rec.get("rem_sleep_sec"),
            rec.get("awake_sec"),
            rec.get("interruptions_count"),
            rec.get("nap_sec"),
            rec.get("steps"),
            rec.get("step_goal"),
            rec.get("steps_distance_m"),
            rec.get("floors_climbed"),
            rec.get("moderate_intensity_min"),
            rec.get("vigorous_intensity_min"),
            rec.get("active_calories"),
            rec.get("total_calories"),
            rec.get("sedentary_sec"),
            rec.get("hrv_last_night"),
            rec.get("hrv_weekly_avg"),
            rec.get("hrv_status"),
            rec.get("resting_hr"),
            rec.get("avg_hr"),
            rec.get("stress_avg"),
            rec.get("stress_max"),
            rec.get("body_battery_most_recent"),
            rec.get("body_battery_max"),
            rec.get("body_battery_min"),
            rec.get("body_battery_charged"),
            rec.get("body_battery_drained"),
            rec.get("respiration_avg"),
            rec.get("spo2_avg"),
            rec.get("day_status") or "pending",
            dq_str,
            src_str,
            rec.get("synced_at") or now_iso,
        ]
        cur.execute(sql, tuple(vals))
        touched += 1

    conn.commit()
    conn.close()

    return touched


def get_daily_wellness(target_date: str) -> Optional[Dict[str, Any]]:
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    cur.execute(f"SELECT * FROM daily_wellness WHERE date = {p}", (str(target_date)[:10],))
    rows = _rows_to_dicts(cur, cur.fetchall())
    conn.close()
    return _deserialize_wellness_row(rows[0]) if rows else None


def get_daily_wellness_range(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = 365,
) -> List[Dict[str, Any]]:
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    clauses: List[str] = []
    params: List[Any] = []
    if date_from:
        clauses.append(f"date >= {p}")
        params.append(str(date_from)[:10])
    if date_to:
        clauses.append(f"date <= {p}")
        params.append(str(date_to)[:10])
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(1000, int(limit))))
    cur.execute(
        f"SELECT * FROM daily_wellness {where_sql} ORDER BY date ASC LIMIT {p}",
        tuple(params),
    )
    rows = _rows_to_dicts(cur, cur.fetchall())
    conn.close()
    return [_deserialize_wellness_row(r) for r in rows]


def get_complete_wellness_dates(date_from: str, date_to: str) -> set:
    """Returns dates already marked as 'complete' so incremental sync skips redundant API requests."""
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    cur.execute(
        f"SELECT date FROM daily_wellness WHERE date >= {p} AND date <= {p} AND day_status = 'complete'",
        (str(date_from)[:10], str(date_to)[:10]),
    )
    done = {str(r[0]) for r in cur.fetchall() if r[0]}
    conn.close()
    return done


def upsert_daily_checkin(checkin: Dict[str, Any]) -> Dict[str, Any]:
    """Saves or updates a voluntary subjective check-in (1-5 ratings + optional discomfort/notes)."""
    from datetime import date, datetime, timezone as dt_tz
    init_db()
    d_str = str(checkin.get("date") or date.today().isoformat())[:10]
    now_iso = datetime.now(dt_tz.utc).isoformat()

    def _clamp_1_5(val: Any) -> Optional[int]:
        if val is None or val == "":
            return None
        v = int(val)
        return max(1, min(5, v))

    energy = _clamp_1_5(checkin.get("energy"))
    sleep_q = _clamp_1_5(checkin.get("sleep_quality"))
    fatigue = _clamp_1_5(checkin.get("muscle_fatigue"))
    stress = _clamp_1_5(checkin.get("perceived_stress"))
    feeling = _clamp_1_5(checkin.get("general_feeling"))
    discomfort = (str(checkin.get("physical_discomfort")).strip()[:500]) if checkin.get("physical_discomfort") else None
    notes = (str(checkin.get("notes")).strip()[:1000]) if checkin.get("notes") else None

    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    cur.execute(
        f"""
        INSERT INTO daily_checkins
        (date, energy, sleep_quality, muscle_fatigue, perceived_stress, general_feeling, physical_discomfort, notes, created_at, updated_at)
        VALUES ({','.join([p]*10)})
        ON CONFLICT (date) DO UPDATE SET
            energy = COALESCE(EXCLUDED.energy, daily_checkins.energy),
            sleep_quality = COALESCE(EXCLUDED.sleep_quality, daily_checkins.sleep_quality),
            muscle_fatigue = COALESCE(EXCLUDED.muscle_fatigue, daily_checkins.muscle_fatigue),
            perceived_stress = COALESCE(EXCLUDED.perceived_stress, daily_checkins.perceived_stress),
            general_feeling = COALESCE(EXCLUDED.general_feeling, daily_checkins.general_feeling),
            physical_discomfort = COALESCE(EXCLUDED.physical_discomfort, daily_checkins.physical_discomfort),
            notes = COALESCE(EXCLUDED.notes, daily_checkins.notes),
            updated_at = EXCLUDED.updated_at
        """,
        (d_str, energy, sleep_q, fatigue, stress, feeling, discomfort, notes, now_iso, now_iso),
    )
    conn.commit()
    conn.close()

    return get_daily_checkin(d_str) or {"date": d_str}


def get_daily_checkin(target_date: str) -> Optional[Dict[str, Any]]:
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    cur.execute(f"SELECT * FROM daily_checkins WHERE date = {p}", (str(target_date)[:10],))
    rows = _rows_to_dicts(cur, cur.fetchall())
    conn.close()
    return rows[0] if rows else None


def get_daily_checkins_range(date_from: str, date_to: str) -> List[Dict[str, Any]]:
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    cur.execute(
        f"SELECT * FROM daily_checkins WHERE date >= {p} AND date <= {p} ORDER BY date ASC",
        (str(date_from)[:10], str(date_to)[:10]),
    )
    rows = _rows_to_dicts(cur, cur.fetchall())
    conn.close()
    return rows


# ==============================================================================
# GARMIN WORKOUT & CALENDAR SYNC PERSISTENCE (IDEMPOTENT)
# ==============================================================================

def get_garmin_workout_sync(garmin_account_id: str, local_session_id: str) -> Optional[Dict[str, Any]]:
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    cur.execute(
        f"SELECT * FROM garmin_workout_sync WHERE garmin_account_id = {p} AND local_session_id = {p}",
        (str(garmin_account_id or "default"), str(local_session_id)),
    )
    rows = _rows_to_dicts(cur, cur.fetchall())
    conn.close()
    return rows[0] if rows else None


def find_garmin_workout_by_fingerprint(garmin_account_id: str, workout_fingerprint: str) -> Optional[Dict[str, Any]]:
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    cur.execute(
        f"""
        SELECT * FROM garmin_workout_sync
        WHERE garmin_account_id = {p}
          AND workout_fingerprint = {p}
          AND garmin_workout_id IS NOT NULL
          AND garmin_workout_id <> ''
        ORDER BY updated_at DESC
        LIMIT 1
        """,
        (str(garmin_account_id or "default"), str(workout_fingerprint)),
    )
    rows = _rows_to_dicts(cur, cur.fetchall())
    conn.close()
    return rows[0] if rows else None


class GarminLockLostError(RuntimeError):
    """Raised when a distributed Garmin sync lock or fence token is lost before a state write."""


def acquire_garmin_sync_checking(
    garmin_account_id: str,
    local_session_id: str,
    workout_fingerprint: str,
    content_hash: str,
    scheduled_date: Optional[str] = None,
    owner_id: Optional[str] = None,
    lock_ttl_sec: float = 30.0,
) -> Dict[str, Any]:
    """
    Distributed DB lock across Vercel serverless instances.
    Uses atomic INSERT + conditional UPDATE (locked_by / locked_at / monotonic fence_token)
    without overwriting upload_status or schedule_status.
    """
    import uuid
    from datetime import timedelta

    init_db()
    acct = str(garmin_account_id or "default")
    sess = str(local_session_id)
    sched = str(scheduled_date)[:10] if scheduled_date else None
    lock_owner = owner_id or uuid.uuid4().hex
    now_dt = datetime.utcnow()
    now_iso = now_dt.isoformat()
    ttl_val = max(0.05, float(lock_ttl_sec))
    stale_iso = (now_dt - timedelta(seconds=ttl_val)).isoformat()

    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    try:
        cur.execute(
            f"""
            INSERT INTO garmin_workout_sync
            (local_session_id, garmin_account_id, workout_fingerprint, content_hash,
             scheduled_date, upload_status, schedule_status, locked_by, locked_at,
             fence_token, last_checked_at, created_at, updated_at)
            VALUES ({','.join([p]*13)})
            ON CONFLICT (garmin_account_id, local_session_id) DO NOTHING
            """,
            (sess, acct, workout_fingerprint, content_hash, sched, "pending", "pending", lock_owner, now_iso, 1, now_iso, now_iso, now_iso),
        )
        inserted = (cur.rowcount == 1)
        if not inserted:
            # Atomic conditional claim for existing rows (only succeeds if unlocked or lock expired)
            cur.execute(
                f"""
                UPDATE garmin_workout_sync
                SET locked_by = {p},
                    locked_at = {p},
                    fence_token = COALESCE(fence_token, 0) + 1,
                    last_checked_at = {p},
                    updated_at = {p}
                WHERE garmin_account_id = {p}
                  AND local_session_id = {p}
                  AND (locked_by IS NULL OR locked_by = '' OR locked_by = {p} OR locked_at IS NULL OR locked_at < {p})
                """,
                (lock_owner, now_iso, now_iso, now_iso, acct, sess, lock_owner, stale_iso),
            )
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass

    cur.execute(
        f"SELECT * FROM garmin_workout_sync WHERE garmin_account_id = {p} AND local_session_id = {p}",
        (acct, sess),
    )
    rows = _rows_to_dicts(cur, cur.fetchall())
    conn.close()
    row = rows[0] if rows else None
    if not row:
        return {"acquired": False, "owner_id": lock_owner, "fence_token": 0, "record": None}
    acquired = (row.get("locked_by") == lock_owner)
    return {
        "acquired": acquired,
        "owner_id": lock_owner,
        "fence_token": int(row.get("fence_token") or 0),
        "record": row,
    }


def renew_garmin_sync_lock(
    garmin_account_id: str,
    local_session_id: str,
    owner_id: str,
    fence_token: int,
) -> bool:
    """Atomically extends locked_at only if owner_id AND fence_token still match."""
    if not owner_id:
        return False
    init_db()
    acct = str(garmin_account_id or "default")
    sess = str(local_session_id)
    now_iso = datetime.utcnow().isoformat()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    try:
        cur.execute(
            f"""
            UPDATE garmin_workout_sync
            SET locked_at = {p}, last_checked_at = {p}, updated_at = {p}
            WHERE garmin_account_id = {p}
              AND local_session_id = {p}
              AND locked_by = {p}
              AND COALESCE(fence_token, 0) = {p}
            """,
            (now_iso, now_iso, now_iso, acct, sess, owner_id, int(fence_token)),
        )
        ok = (cur.rowcount == 1)
        conn.commit()
        return ok
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return False
    finally:
        conn.close()


def release_garmin_sync_lock(
    garmin_account_id: str,
    local_session_id: str,
    owner_id: str,
    fence_token: Optional[int] = None,
) -> bool:
    if not owner_id:
        return False
    init_db()
    acct = str(garmin_account_id or "default")
    sess = str(local_session_id)
    now_iso = datetime.utcnow().isoformat()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    try:
        if fence_token is not None:
            cur.execute(
                f"""
                UPDATE garmin_workout_sync
                SET locked_by = NULL, locked_at = NULL, updated_at = {p}
                WHERE garmin_account_id = {p}
                  AND local_session_id = {p}
                  AND locked_by = {p}
                  AND COALESCE(fence_token, 0) = {p}
                """,
                (now_iso, acct, sess, owner_id, int(fence_token)),
            )
        else:
            cur.execute(
                f"""
                UPDATE garmin_workout_sync
                SET locked_by = NULL, locked_at = NULL, updated_at = {p}
                WHERE garmin_account_id = {p} AND local_session_id = {p} AND locked_by = {p}
                """,
                (now_iso, acct, sess, owner_id),
            )
        released = (cur.rowcount == 1)
        conn.commit()
        return released
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return False
    finally:
        conn.close()


def upsert_garmin_workout_sync(
    garmin_account_id: str,
    local_session_id: str,
    workout_fingerprint: str,
    content_hash: str,
    garmin_workout_id: Optional[str] = None,
    garmin_schedule_id: Optional[str] = None,
    scheduled_date: Optional[str] = None,
    upload_status: str = "pending",
    schedule_status: str = "pending",
    last_error: Optional[str] = None,
    synced: bool = False,
    expected_owner_id: Optional[str] = None,
    expected_fence_token: Optional[int] = None,
) -> Dict[str, Any]:
    init_db()
    acct = str(garmin_account_id or "default")
    sess = str(local_session_id)
    wid = str(garmin_workout_id) if garmin_workout_id is not None else None
    sid = str(garmin_schedule_id) if garmin_schedule_id is not None else None
    sched = str(scheduled_date)[:10] if scheduled_date else None
    now_iso = datetime.utcnow().isoformat()
    synced_iso = now_iso if synced else None

    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)

    if expected_owner_id is not None and expected_fence_token is not None:
        cur.execute(
            f"""
            UPDATE garmin_workout_sync
            SET garmin_workout_id = COALESCE({p}, garmin_workout_id),
                garmin_schedule_id = COALESCE({p}, garmin_schedule_id),
                workout_fingerprint = {p},
                content_hash = {p},
                scheduled_date = COALESCE({p}, scheduled_date),
                upload_status = {p},
                schedule_status = {p},
                last_error = {p},
                last_checked_at = {p},
                last_synced_at = COALESCE({p}, last_synced_at),
                updated_at = {p}
            WHERE garmin_account_id = {p}
              AND local_session_id = {p}
              AND locked_by = {p}
              AND COALESCE(fence_token, 0) = {p}
            """,
            (
                wid, sid, workout_fingerprint, content_hash, sched,
                upload_status, schedule_status, last_error, now_iso, synced_iso, now_iso,
                acct, sess, expected_owner_id, int(expected_fence_token),
            ),
        )
        if cur.rowcount != 1:
            conn.rollback()
            conn.close()
            raise GarminLockLostError(f"Sync lock lost for {acct}/{sess} (owner={expected_owner_id}, fence={expected_fence_token})")
        conn.commit()
        conn.close()
        return get_garmin_workout_sync(acct, sess) or {"local_session_id": sess, "garmin_account_id": acct}

    cur.execute(
        f"""
        INSERT INTO garmin_workout_sync
        (local_session_id, garmin_account_id, garmin_workout_id, garmin_schedule_id,
         workout_fingerprint, content_hash, scheduled_date, upload_status, schedule_status,
         last_error, last_checked_at, last_synced_at, created_at, updated_at)
        VALUES ({','.join([p]*14)})
        ON CONFLICT (garmin_account_id, local_session_id) DO UPDATE SET
            garmin_workout_id = COALESCE(EXCLUDED.garmin_workout_id, garmin_workout_sync.garmin_workout_id),
            garmin_schedule_id = COALESCE(EXCLUDED.garmin_schedule_id, garmin_workout_sync.garmin_schedule_id),
            workout_fingerprint = EXCLUDED.workout_fingerprint,
            content_hash = EXCLUDED.content_hash,
            scheduled_date = COALESCE(EXCLUDED.scheduled_date, garmin_workout_sync.scheduled_date),
            upload_status = EXCLUDED.upload_status,
            schedule_status = EXCLUDED.schedule_status,
            last_error = EXCLUDED.last_error,
            last_checked_at = EXCLUDED.last_checked_at,
            last_synced_at = COALESCE(EXCLUDED.last_synced_at, garmin_workout_sync.last_synced_at),
            updated_at = EXCLUDED.updated_at
        """,
        (
            sess, acct, wid, sid, workout_fingerprint, content_hash, sched,
            upload_status, schedule_status, last_error, now_iso, synced_iso, now_iso, now_iso
        ),
    )
    conn.commit()
    conn.close()

    return get_garmin_workout_sync(acct, sess) or {"local_session_id": sess, "garmin_account_id": acct}


def list_garmin_workout_syncs(garmin_account_id: str = "default") -> List[Dict[str, Any]]:
    init_db()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        cur.execute(
            f"SELECT * FROM garmin_workout_sync WHERE garmin_account_id = {p} ORDER BY updated_at DESC",
            (str(garmin_account_id or "default"),),
        )
        return _rows_to_dicts(cur, cur.fetchall())
    finally:
        conn.close()


def find_legacy_garmin_syncs_for_dates(
    dates: List[str],
    garmin_account_id: Optional[str] = None,
) -> Dict[str, List[str]]:
    """Devuelve {YYYY-MM-DD: [legacy_local_session_id, ...]} si existen envíos previos con ID antiguo."""
    import plan_config

    clean_dates = sorted({str(d or "")[:10] for d in (dates or []) if str(d or "").strip()})
    if not clean_dates:
        return {}
    init_db()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        placeholders = ",".join([p] * len(clean_dates))
        clauses = [
            f"scheduled_date IN ({placeholders})",
            "(schedule_status IN ('scheduled', 'already_scheduled', 'unknown') OR (garmin_schedule_id IS NOT NULL AND garmin_schedule_id <> ''))",
        ]
        params: List[Any] = list(clean_dates)
        if garmin_account_id:
            clauses.append(f"garmin_account_id = {p}")
            params.append(str(garmin_account_id))
        cur.execute(
            f"SELECT local_session_id, scheduled_date FROM garmin_workout_sync WHERE {' AND '.join(clauses)}",
            tuple(params),
        )
        rows = _rows_to_dicts(cur, cur.fetchall())
    finally:
        conn.close()

    out: Dict[str, List[str]] = {}
    for r in rows:
        sid = str(r.get("local_session_id") or "").strip()
        d_str = str(r.get("scheduled_date") or "")[:10]
        if d_str and plan_config.is_legacy_weekly_session_id(sid):
            bucket = out.setdefault(d_str, [])
            if sid not in bucket:
                bucket.append(sid)
    return out


def find_legacy_garmin_sync_rows_for_dates(
    dates: List[str],
    garmin_account_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Devuelve filas completas de garmin_workout_sync con ID antiguo para las fechas dadas."""
    import plan_config

    clean_dates = sorted({str(d or "")[:10] for d in (dates or []) if str(d or "").strip()})
    if not clean_dates:
        return []
    init_db()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        placeholders = ",".join([p] * len(clean_dates))
        clauses = [
            f"scheduled_date IN ({placeholders})",
            "(schedule_status IN ('scheduled', 'already_scheduled', 'unknown') OR (garmin_schedule_id IS NOT NULL AND garmin_schedule_id <> ''))",
        ]
        params: List[Any] = list(clean_dates)
        if garmin_account_id:
            clauses.append(f"garmin_account_id = {p}")
            params.append(str(garmin_account_id))
        cur.execute(
            f"""
            SELECT local_session_id, scheduled_date, garmin_workout_id, garmin_schedule_id, schedule_status
            FROM garmin_workout_sync
            WHERE {' AND '.join(clauses)}
            """,
            tuple(params),
        )
        rows = _rows_to_dicts(cur, cur.fetchall())
    finally:
        conn.close()

    return [
        r for r in rows
        if plan_config.is_legacy_weekly_session_id(str(r.get("local_session_id") or "").strip())
    ]


def mark_legacy_garmin_syncs_migrated(
    legacy_session_ids: List[str],
    garmin_account_id: Optional[str] = None,
) -> int:
    """Marca filas legacy en garmin_workout_sync como migradas tras el borrado para que no bloqueen futuras sincronizaciones."""
    clean_ids = sorted({str(s or "").strip() for s in (legacy_session_ids or []) if str(s or "").strip()})
    if not clean_ids:
        return 0
    init_db()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        p = _ph(conn)
        placeholders = ",".join([p] * len(clean_ids))
        clauses = [f"local_session_id IN ({placeholders})"]
        params: List[Any] = list(clean_ids)
        if garmin_account_id:
            clauses.append(f"garmin_account_id = {p}")
            params.append(str(garmin_account_id))
        cur.execute(
            f"""
            UPDATE garmin_workout_sync
            SET schedule_status = 'migrated',
                garmin_schedule_id = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE {' AND '.join(clauses)}
            """,
            tuple(params),
        )
        updated = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        conn.commit()
        return int(updated)
    finally:
        conn.close()


def get_data_health_report() -> Dict[str, Any]:
    """
    Returns a read-only, non-sensitive summary of database health and data
    completeness across activities, wellness, streams, gear, and Garmin syncs.
    Compatible with both SQLite and PostgreSQL.
    """
    init_db()
    conn = _get_conn()
    try:
        cur = conn.cursor()
        backend = "postgresql" if is_postgres_active() else "sqlite"

        cur.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN avg_hr IS NOT NULL AND avg_hr > 0 THEN 1 ELSE 0 END) AS with_hr,
                SUM(CASE WHEN polyline_json IS NOT NULL AND LENGTH(polyline_json) > 4 THEN 1 ELSE 0 END) AS with_polyline,
                MIN(CASE WHEN start_date IS NOT NULL AND start_date <> '' THEN start_date END) AS earliest_date,
                MAX(CASE WHEN start_date IS NOT NULL AND start_date <> '' THEN start_date END) AS latest_date
            FROM activities
            """
        )
        act_row = _rows_to_dicts(cur, [cur.fetchone()])[0]

        cur.execute("SELECT COUNT(*) AS cnt FROM activity_streams")
        streams_cnt = int((_rows_to_dicts(cur, [cur.fetchone()])[0] or {}).get("cnt") or 0)

        cur.execute(
            """
            SELECT
                COUNT(*) AS total_days,
                SUM(CASE WHEN day_status = 'complete' THEN 1 ELSE 0 END) AS complete_days,
                SUM(CASE WHEN day_status = 'partial' THEN 1 ELSE 0 END) AS partial_days,
                SUM(CASE WHEN sleep_total_sec IS NOT NULL AND sleep_total_sec > 0 THEN 1 ELSE 0 END) AS with_sleep,
                SUM(CASE WHEN hrv_last_night IS NOT NULL AND hrv_last_night > 0 THEN 1 ELSE 0 END) AS with_hrv,
                SUM(CASE WHEN resting_hr IS NOT NULL AND resting_hr > 0 THEN 1 ELSE 0 END) AS with_resting_hr,
                MAX(date) AS latest_date
            FROM daily_wellness
            """
        )
        well_row = _rows_to_dicts(cur, [cur.fetchone()])[0]

        cur.execute(
            """
            SELECT
                COUNT(*) AS total_records,
                SUM(CASE WHEN schedule_status IN ('scheduled', 'already_scheduled') THEN 1 ELSE 0 END) AS scheduled_records
            FROM garmin_workout_sync
            """
        )
        sync_row = _rows_to_dicts(cur, [cur.fetchone()])[0]

        cur.execute("SELECT COUNT(*) AS cnt FROM personal_records")
        pr_cnt = int((_rows_to_dicts(cur, [cur.fetchone()])[0] or {}).get("cnt") or 0)

        cur.execute("SELECT COUNT(*) AS cnt FROM gear WHERE active = 1")
        gear_cnt = int((_rows_to_dicts(cur, [cur.fetchone()])[0] or {}).get("cnt") or 0)

        cur.execute("SELECT COUNT(*) AS cnt FROM segments")
        seg_cnt = int((_rows_to_dicts(cur, [cur.fetchone()])[0] or {}).get("cnt") or 0)

        return {
            "db_backend": backend,
            "activities": {
                "total": int(act_row.get("total") or 0),
                "with_hr": int(act_row.get("with_hr") or 0),
                "with_polyline": int(act_row.get("with_polyline") or 0),
                "with_streams": streams_cnt,
                "earliest_date": act_row.get("earliest_date"),
                "latest_date": act_row.get("latest_date"),
            },
            "wellness": {
                "total_days": int(well_row.get("total_days") or 0),
                "complete_days": int(well_row.get("complete_days") or 0),
                "partial_days": int(well_row.get("partial_days") or 0),
                "with_sleep": int(well_row.get("with_sleep") or 0),
                "with_hrv": int(well_row.get("with_hrv") or 0),
                "with_resting_hr": int(well_row.get("with_resting_hr") or 0),
                "latest_date": well_row.get("latest_date"),
            },
            "garmin_workout_sync": {
                "total_records": int(sync_row.get("total_records") or 0),
                "scheduled_records": int(sync_row.get("scheduled_records") or 0),
            },
            "personal_records_count": pr_cnt,
            "gear_count": gear_cnt,
            "segments_count": seg_cnt,
        }
    finally:
        conn.close()


# ==============================================================================
# AARONFIT 2.0 — PERSISTENT COACH MEMORY & INTERACTIONS (SQLite + PostgreSQL)
# ==============================================================================

_SENSITIVE_MEMORY_KEYS = {
    "password", "token", "access_token", "refresh_token", "api_key",
    "email", "secret", "polyline", "raw_payload", "private_notes",
}

_INLINE_SECRET_RE = re.compile(
    r"(GCDC_[A-Za-z0-9_\-]+|AIza[A-Za-z0-9_\-]{10,}|sk-[A-Za-z0-9_\-]{10,}|Bearer\s+[A-Za-z0-9._\-]+|[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})",
    re.IGNORECASE,
)


def _sanitize_text(val: str, max_len: int = 500) -> str:
    cleaned = _INLINE_SECRET_RE.sub("[REDACTED]", val.strip())
    return cleaned[:max_len]


def _sanitize_memory_obj(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            k: _sanitize_memory_obj(v)
            for k, v in obj.items()
            if str(k).lower() not in _SENSITIVE_MEMORY_KEYS
        }
    if isinstance(obj, list):
        return [_sanitize_memory_obj(x) for x in obj]
    if isinstance(obj, str):
        return _sanitize_text(obj)
    return obj


def _safe_json_loads(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _recommendation_origin_for_mode(source_mode: Optional[str]) -> str:
    sm = str(source_mode or "").strip()
    if sm == "gemini_live":
        return "recomendacion_gemini_previa"
    if sm == "deterministic_preview":
        return "preview_determinista"
    return "recomendacion_determinista_previa"


def _validate_active_goals(
    goals: List[Dict[str, Any]],
    existing_race_goal: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    if not isinstance(goals, list):
        raise ValueError("active_goals debe ser una lista.")
    validated: List[Dict[str, Any]] = []
    seen_pairs = set()
    by_date: Dict[str, str] = {}

    for g in goals:
        if not isinstance(g, dict):
            raise ValueError("Cada objetivo en active_goals debe ser un objeto JSON.")
        origen_raw = str(g.get("origen") or "").strip().lower()
        if origen_raw in ("recomendacion_gemini_previa", "recomendacion_determinista_previa", "preview_determinista", "hipotesis"):
            raise ValueError("No se puede guardar una recomendación previa o hipótesis como objetivo confirmado.")
        nombre = _sanitize_text(str(g.get("nombre") or ""), max_len=140)
        if not nombre:
            raise ValueError("Cada objetivo debe incluir un nombre no vacío.")
        fecha_raw = str(g.get("fecha") or "").strip()
        try:
            datetime.strptime(fecha_raw, "%Y-%m-%d")
        except ValueError:
            raise ValueError(f"Fecha de objetivo inválida '{fecha_raw}': debe tener formato YYYY-MM-DD.")

        norm_name = re.sub(r"\s+", " ", nombre.lower())
        if (norm_name, fecha_raw) in seen_pairs:
            raise ValueError(f"Objetivo duplicado: '{nombre}' en {fecha_raw}.")
        if fecha_raw in by_date and by_date[fecha_raw] != norm_name:
            raise ValueError(f"Objetivos contradictorios en la misma fecha {fecha_raw}: '{by_date[fecha_raw]}' vs '{nombre}'.")
        seen_pairs.add((norm_name, fecha_raw))
        by_date[fecha_raw] = norm_name

        if isinstance(existing_race_goal, dict) and existing_race_goal.get("nombre") and existing_race_goal.get("fecha"):
            rg_date = str(existing_race_goal.get("fecha") or "").strip()[:10]
            rg_name = re.sub(r"\s+", " ", str(existing_race_goal.get("nombre") or "").strip().lower())
            if rg_date == fecha_raw and rg_name and rg_name != norm_name:
                raise ValueError(
                    f"Contradicción con carrera_objetivo actual ('{existing_race_goal.get('nombre')}' en {rg_date})."
                )

        item = _sanitize_memory_obj(dict(g))
        item["nombre"] = nombre
        item["fecha"] = fecha_raw
        item["origen"] = "confirmado_usuario"
        validated.append(item)

    return validated


def clear_coach_ai_caches() -> None:
    """Clears analytics/wellness/coach_v1 cache entries from app_settings (SQLite & PostgreSQL)."""
    init_db()
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    try:
        cur.execute(
            f"DELETE FROM app_settings WHERE key IN ({p}, {p}, {p}) OR key LIKE {p}",
            ("analytics_ai_cache_v1", "wellness_ai_cache_v1", "gemini_coach_v1_cache", "gemini_coach_v1_cache:%"),
        )
        conn.commit()
    finally:
        conn.close()


def get_coach_memory(athlete_id: str = "aaron") -> Optional[Dict[str, Any]]:
    init_db()
    aid = str(athlete_id or "aaron").strip() or "aaron"
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    try:
        cur.execute(
            f"""
            SELECT athlete_id, memory_version, memory_hash,
                   confirmed_profile_json, active_goals_json,
                   aaronfit_history_summary_json, pending_hypotheses_json, updated_at
            FROM coach_memory
            WHERE athlete_id = {p}
            """,
            (aid,),
        )
        raw_row = cur.fetchone()
        rows = _rows_to_dicts(cur, [raw_row]) if raw_row else []
        row = rows[0] if rows else None
        if not row:
            return None
        return {
            "athlete_id": row["athlete_id"],
            "memory_version": int(row.get("memory_version") or 1),
            "memory_hash": row.get("memory_hash") or "",
            "confirmed_profile": _safe_json_loads(row.get("confirmed_profile_json"), {}),
            "active_goals": _safe_json_loads(row.get("active_goals_json"), []),
            "aaronfit_history_summary": _safe_json_loads(row.get("aaronfit_history_summary_json"), {}),
            "pending_hypotheses": _safe_json_loads(row.get("pending_hypotheses_json"), []),
            "updated_at": row.get("updated_at"),
        }
    finally:
        conn.close()


def upsert_coach_memory(
    athlete_id: str = "aaron",
    *,
    confirmed_profile: Optional[Dict[str, Any]] = None,
    active_goals: Optional[List[Dict[str, Any]]] = None,
    aaronfit_history_summary: Optional[Dict[str, Any]] = None,
    pending_hypotheses: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Transactional, atomic upsert for coach_memory isolated by athlete_id.
    - Uses single-connection transaction (BEGIN IMMEDIATE in SQLite, FOR UPDATE in PostgreSQL)
      so concurrent partial updates never suffer lost updates.
    - Increments memory_version atomically in SQL on conflict.
    - Validates active_goals dates and contradictions before persisting.
    """
    init_db()
    aid = str(athlete_id or "aaron").strip() or "aaron"
    existing_race_goal = _safe_json_loads(get_setting("carrera_objetivo"), None)
    if active_goals is not None:
        validated_goals = _validate_active_goals(active_goals, existing_race_goal=existing_race_goal)
    else:
        validated_goals = None

    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    is_pg = (p == "%s")
    try:
        if not is_pg:
            cur.execute("BEGIN IMMEDIATE")

        select_sql = f"""
            SELECT athlete_id, memory_version, memory_hash,
                   confirmed_profile_json, active_goals_json,
                   aaronfit_history_summary_json, pending_hypotheses_json, updated_at
            FROM coach_memory
            WHERE athlete_id = {p}
        """
        if is_pg:
            select_sql += " FOR UPDATE"
        cur.execute(select_sql, (aid,))
        raw_row = cur.fetchone()
        rows = _rows_to_dicts(cur, [raw_row]) if raw_row else []
        existing = rows[0] if rows else None

        existing_profile = _safe_json_loads(existing.get("confirmed_profile_json"), {}) if existing else {}
        existing_goals = _safe_json_loads(existing.get("active_goals_json"), []) if existing else []
        existing_summary = _safe_json_loads(existing.get("aaronfit_history_summary_json"), {}) if existing else {}
        existing_hypotheses = _safe_json_loads(existing.get("pending_hypotheses_json"), []) if existing else []

        merged_profile = _sanitize_memory_obj(
            confirmed_profile if confirmed_profile is not None else existing_profile
        )
        merged_goals = _sanitize_memory_obj(
            validated_goals if validated_goals is not None else existing_goals
        )
        merged_summary = _sanitize_memory_obj(
            aaronfit_history_summary if aaronfit_history_summary is not None else existing_summary
        )
        merged_hypotheses = _sanitize_memory_obj(
            pending_hypotheses if pending_hypotheses is not None else existing_hypotheses
        )

        core_for_hash = {
            "athlete_id": aid,
            "confirmed_profile": merged_profile,
            "active_goals": merged_goals,
            "aaronfit_history_summary": merged_summary,
            "pending_hypotheses": merged_hypotheses,
        }
        mem_hash = hashlib.sha256(
            json.dumps(core_for_hash, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        now_iso = datetime.utcnow().isoformat()

        cur.execute(
            f"""
            INSERT INTO coach_memory (
                athlete_id, memory_version, memory_hash,
                confirmed_profile_json, active_goals_json,
                aaronfit_history_summary_json, pending_hypotheses_json, updated_at
            )
            VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p})
            ON CONFLICT (athlete_id) DO UPDATE SET
                memory_version = coach_memory.memory_version + 1,
                memory_hash = EXCLUDED.memory_hash,
                confirmed_profile_json = EXCLUDED.confirmed_profile_json,
                active_goals_json = EXCLUDED.active_goals_json,
                aaronfit_history_summary_json = EXCLUDED.aaronfit_history_summary_json,
                pending_hypotheses_json = EXCLUDED.pending_hypotheses_json,
                updated_at = EXCLUDED.updated_at
            """,
            (
                aid,
                1,
                mem_hash,
                json.dumps(merged_profile, ensure_ascii=False),
                json.dumps(merged_goals, ensure_ascii=False),
                json.dumps(merged_summary, ensure_ascii=False),
                json.dumps(merged_hypotheses, ensure_ascii=False),
                now_iso,
            ),
        )
        cur.execute(f"SELECT memory_version FROM coach_memory WHERE athlete_id = {p}", (aid,))
        ver_row = cur.fetchone()
        persisted_version = (
            int(ver_row["memory_version"] if isinstance(ver_row, dict) else ver_row[0])
            if ver_row
            else ((int(existing.get("memory_version") or 0) + 1) if existing else 1)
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

    return {
        "athlete_id": aid,
        "memory_version": persisted_version,
        "memory_hash": mem_hash,
        "confirmed_profile": merged_profile,
        "active_goals": merged_goals,
        "aaronfit_history_summary": merged_summary,
        "pending_hypotheses": merged_hypotheses,
        "updated_at": now_iso,
    }


def record_coach_interaction(
    athlete_id: str = "aaron",
    *,
    interaction_type: str,
    question_summary: Optional[str] = None,
    recommendation: Optional[Dict[str, Any]] = None,
    evidences: Optional[List[str]] = None,
    source_mode: str = "deterministic_fallback",
    source_data_hash: str = "",
    confidence_level: Optional[str] = None,
    valid_until: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Stores a compact, sanitized Coach decision/recommendation record (never full raw chats).
    Deduplicates consecutive identical interactions for the same athlete_id, type,
    source_data_hash, question_summary, and valid_until.
    """
    init_db()
    aid = str(athlete_id or "aaron").strip() or "aaron"
    now_iso = datetime.utcnow().isoformat()
    q_clean = _sanitize_text(str(question_summary or ""), max_len=240) or None
    rec_clean = _sanitize_memory_obj(recommendation or {})
    ev_clean = [_sanitize_text(str(e), max_len=220) for e in (evidences or [])[:6]]
    v_until = str(valid_until)[:10] if valid_until else None

    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    try:
        cur.execute(
            f"""
            SELECT id, interaction_type, question_summary, source_data_hash, valid_until, created_at
            FROM coach_interactions
            WHERE athlete_id = {p}
            ORDER BY created_at DESC, id DESC
            LIMIT 1
            """,
            (aid,),
        )
        last_rows = _rows_to_dicts(cur, cur.fetchall())
        if last_rows:
            last = last_rows[0]
            if (
                last.get("interaction_type") == str(interaction_type)
                and (last.get("question_summary") or None) == q_clean
                and str(last.get("source_data_hash") or "") == str(source_data_hash)
                and (last.get("valid_until") or None) == v_until
            ):
                return {
                    "athlete_id": aid,
                    "interaction_type": interaction_type,
                    "question_summary": q_clean,
                    "recommendation": rec_clean,
                    "evidences": ev_clean,
                    "source_mode": source_mode,
                    "source_data_hash": source_data_hash,
                    "confidence_level": confidence_level,
                    "valid_until": v_until,
                    "created_at": last.get("created_at"),
                    "deduplicated": True,
                }

        cur.execute(
            f"""
            INSERT INTO coach_interactions (
                athlete_id, interaction_type, question_summary,
                recommendation_json, evidences_json, source_mode,
                source_data_hash, confidence_level, valid_until, created_at
            )
            VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p})
            """,
            (
                aid,
                str(interaction_type),
                q_clean,
                json.dumps(rec_clean, ensure_ascii=False),
                json.dumps(ev_clean, ensure_ascii=False),
                str(source_mode),
                str(source_data_hash),
                confidence_level,
                v_until,
                now_iso,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "athlete_id": aid,
        "interaction_type": interaction_type,
        "question_summary": q_clean,
        "recommendation": rec_clean,
        "evidences": ev_clean,
        "source_mode": source_mode,
        "source_data_hash": source_data_hash,
        "confidence_level": confidence_level,
        "valid_until": v_until,
        "created_at": now_iso,
        "deduplicated": False,
    }


def get_recent_coach_interactions(athlete_id: str = "aaron", limit: int = 5) -> List[Dict[str, Any]]:
    init_db()
    aid = str(athlete_id or "aaron").strip() or "aaron"
    lim = max(1, min(20, int(limit)))
    conn = _get_conn()
    cur = conn.cursor()
    p = _ph(conn)
    try:
        cur.execute(
            f"""
            SELECT id, athlete_id, interaction_type, question_summary,
                   recommendation_json, evidences_json, source_mode,
                   source_data_hash, confidence_level, valid_until, created_at
            FROM coach_interactions
            WHERE athlete_id = {p}
            ORDER BY created_at DESC, id DESC
            LIMIT {p}
            """,
            (aid, lim),
        )
        rows = _rows_to_dicts(cur, cur.fetchall())
        out = []
        for r in rows:
            out.append({
                "id": r.get("id"),
                "athlete_id": r.get("athlete_id"),
                "interaction_type": r.get("interaction_type"),
                "question_summary": r.get("question_summary"),
                "recommendation": _safe_json_loads(r.get("recommendation_json"), {}),
                "evidences": _safe_json_loads(r.get("evidences_json"), []),
                "source_mode": r.get("source_mode"),
                "source_data_hash": r.get("source_data_hash"),
                "confidence_level": r.get("confidence_level"),
                "valid_until": r.get("valid_until"),
                "created_at": r.get("created_at"),
            })
        return out
    finally:
        conn.close()


def build_coach_memory_snapshot(
    athlete_id: str = "aaron",
    ref_date: Optional[str] = None,
    interactions_limit: int = 4,
) -> Optional[Dict[str, Any]]:
    """
    Builds a sanitized, non-duplicative, date-validated memory snapshot for GeminiCoachContextV1.
    - Isolates strictly by athlete_id.
    - Excludes expired goals (fecha < today).
    - Separates user-confirmed facts, AaronFit calculations, prior Coach recommendations, and hypotheses.
    """
    aid = str(athlete_id or "aaron").strip() or "aaron"
    today_str = str(ref_date or date.today().isoformat())[:10]
    mem = get_coach_memory(aid)
    recent_ints = get_recent_coach_interactions(aid, limit=interactions_limit)
    if not mem and not recent_ints:
        return None

    active_goals_valid: List[Dict[str, Any]] = []
    expired_goals_count = 0
    for g in (mem.get("active_goals") if mem else []) or []:
        if not isinstance(g, dict):
            continue
        g_date = str(g.get("fecha") or "")[:10]
        if g_date and g_date < today_str:
            expired_goals_count += 1
            continue
        active_goals_valid.append(g)

    prior_recs: List[Dict[str, Any]] = []
    for it in recent_ints:
        rec = it.get("recommendation") or {}
        v_until = str(it.get("valid_until") or "")[:10]
        is_vigente = bool(v_until and v_until >= today_str)
        prior_recs.append({
            "fecha": str(it.get("created_at") or "")[:10],
            "tipo": it.get("interaction_type"),
            "titulo": rec.get("titulo"),
            "disciplina": rec.get("disciplina"),
            "source_mode": it.get("source_mode"),
            "valid_until": v_until or None,
            "vigente": is_vigente,
            "origen": _recommendation_origin_for_mode(it.get("source_mode")),
        })

    mem_version = int(mem.get("memory_version") or 0) if mem else 0
    mem_hash = str(mem.get("memory_hash") or "") if mem else ""
    stable_hash = hashlib.sha256(
        json.dumps(
            {
                "athlete_id": aid,
                "memory_version": mem_version,
                "memory_hash": mem_hash,
                "ref_date": today_str,
                "objetivos_caducados_excluidos": expired_goals_count,
            },
            sort_keys=True,
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()

    return {
        "athlete_id": aid,
        "memory_version": mem_version,
        "memory_hash": stable_hash,
        "datos_confirmados_usuario": {
            "preferencias_y_disponibilidad": (mem.get("confirmed_profile") if mem else {}) or {},
            "objetivos_vigentes": active_goals_valid,
            "objetivos_caducados_excluidos": expired_goals_count,
        },
        "datos_calculados_aaronfit": (mem.get("aaronfit_history_summary") if mem else {}) or {},
        "recomendaciones_previas_coach": prior_recs,
        "hipotesis_pendientes": (mem.get("pending_hypotheses") if mem else []) or [],
    }
