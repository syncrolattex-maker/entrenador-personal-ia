import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import database


class _FakePgCursor:
    def __init__(self, state):
        self._state = state
        self._results = []
        self.description = [("key",), ("value",)]
        self.rowcount = 0

    def execute(self, sql, params=None):
        self._state["sql"].append(sql)
        s = sql.strip()
        if self._state.get("fail_on") and self._state["fail_on"] in s:
            self._state["tx_status"] = 3  # TRANSACTION_STATUS_INERROR
            raise RuntimeError(f"Simulated PG error on: {s}")
        if s.startswith("SAVEPOINT "):
            self._state["savepoints"].append(s.split()[1])
        elif s.startswith("ROLLBACK TO SAVEPOINT "):
            self._state["tx_status"] = 2  # INTRANS recovered
            self._state["savepoint_rollbacks"].append(s.split()[3])
        elif s.startswith("RELEASE SAVEPOINT "):
            self._state["released_savepoints"].append(s.split()[2])
        elif "pg_advisory_lock" in s:
            self._state["advisory_locks"] += 1
        elif "pg_advisory_unlock" in s:
            if self._state["tx_status"] == 3:
                raise RuntimeError("InFailedSqlTransaction during unlock")
            self._state["advisory_unlocks"] += 1
        elif "SELECT key, value FROM app_settings" in s:
            self._results = list(self._state.get("versions", {}).items())
        elif "SELECT to_regclass" in s:
            self._results = [(self._state.get("activities_exists", True),)]
        elif "INSERT INTO app_settings" in s and params:
            self._state.setdefault("written_versions", {})[params[0]] = params[1]
        elif "SELECT COUNT(*) FROM gear" in s:
            self._results = [(1,)]
        else:
            self._results = []

    def fetchall(self):
        return list(self._results)

    def fetchone(self):
        return self._results[0] if self._results else None


class _FakePgConn:
    def __init__(self, state):
        self._state = state
        self._is_sqlite = False
        self._raw = self

    def cursor(self):
        return _FakePgCursor(self._state)

    def get_transaction_status(self):
        return self._state["tx_status"]

    def commit(self):
        self._state["commits"] += 1
        self._state["tx_status"] = 0

    def rollback(self):
        self._state["rollbacks"] += 1
        self._state["tx_status"] = 0

    def close(self):
        self._state["closed"] += 1


class PostgresMigrationsStabilizationTests(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = ""
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_mig_stab.db"
        database._DB_INITIALIZED = False

    def tearDown(self):
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        self._tmp_dir.cleanup()

    def _seed_legacy_sqlite(self, versions, with_activities=True, with_phase6=False):
        conn = sqlite3.connect(str(database.LOCAL_DB_PATH))
        conn.execute("CREATE TABLE app_settings (key TEXT PRIMARY KEY, value TEXT)")
        for k, v in versions.items():
            conn.execute("INSERT INTO app_settings (key, value) VALUES (?, ?)", (k, v))
        if with_activities:
            conn.execute(
                "CREATE TABLE activities (id INTEGER PRIMARY KEY AUTOINCREMENT, external_id TEXT UNIQUE NOT NULL, source TEXT, sport_type TEXT NOT NULL, name TEXT NOT NULL, start_date TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT INTO activities (external_id, source, sport_type, name, start_date) VALUES ('act-keep-1', 'Garmin', 'running', 'Tirada Guardada', '2026-06-01')"
            )
        if with_phase6:
            conn.execute("CREATE TABLE routes (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, sport_type TEXT NOT NULL, distance_m REAL DEFAULT 0, elevation_gain REAL DEFAULT 0, elevation_loss REAL DEFAULT 0, polyline_json TEXT NOT NULL, elevations_json TEXT, source_activity_id TEXT, created_at TEXT DEFAULT '')")
            conn.execute("INSERT INTO routes (name, sport_type, polyline_json) VALUES ('Ruta Existente', 'running', '[[40.4,-3.7],[40.41,-3.71]]')")
        conn.commit()
        conn.close()

    def test_fresh_db_and_repeated_init_idempotent(self):
        database.init_db()
        database._DB_INITIALIZED = False
        database.init_db()

        conn = sqlite3.connect(str(database.LOCAL_DB_PATH))
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        ver = conn.execute("SELECT value FROM app_settings WHERE key='schema_version_multidevice_v1'").fetchone()[0]
        conn.close()

        for tbl in ("activities", "device_connections", "athlete_profiles", "segments", "routes", "privacy_zones", "training_goals"):
            self.assertIn(tbl, tables)
        self.assertEqual(ver, "5")

    def test_incremental_migrations_from_v1_v2_v3_and_preserve_data(self):
        for old_ver in ("1", "2", "3", "4"):
            with self.subTest(old_ver=old_ver):
                if database.LOCAL_DB_PATH.exists():
                    database.LOCAL_DB_PATH.unlink()
                database._DB_INITIALIZED = False
                self._seed_legacy_sqlite(
                    {
                        "schema_version_garmin_sync_v3": "1",
                        "schema_version_coach_v1": "1",
                        "schema_version_adaptive_v1": "2",
                        "schema_version_autonomous_coach_v1": "1",
                        "schema_version_multidevice_v1": old_ver,
                    },
                    with_activities=True,
                    with_phase6=(old_ver == "3"),
                )
                database.init_db()

                conn = sqlite3.connect(str(database.LOCAL_DB_PATH))
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                act_row = conn.execute("SELECT name FROM activities WHERE external_id='act-keep-1'").fetchone()
                new_ver = conn.execute("SELECT value FROM app_settings WHERE key='schema_version_multidevice_v1'").fetchone()[0]
                if old_ver == "3":
                    route_row = conn.execute("SELECT name FROM routes WHERE name='Ruta Existente'").fetchone()
                    self.assertIsNotNone(route_row)
                conn.close()

                self.assertIn("routes", tables)
                self.assertIn("privacy_zones", tables)
                self.assertIn("training_goals", tables)
                self.assertEqual(act_row[0], "Tirada Guardada")
                self.assertEqual(new_ver, "5")

    def test_legacy_without_activities_table_migrates_cleanly(self):
        self._seed_legacy_sqlite({"schema_version_garmin_sync_v3": "1"}, with_activities=False)
        database.init_db()
        conn = sqlite3.connect(str(database.LOCAL_DB_PATH))
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        conn.close()
        self.assertIn("device_connections", tables)
        self.assertIn("routes", tables)
        self.assertIn("privacy_zones", tables)
        self.assertIn("training_goals", tables)

    def test_concurrent_init_db_threads_succeed(self):
        errors = []

        def _worker():
            try:
                database.init_db()
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=_worker)
        t2 = threading.Thread(target=_worker)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertTrue(database._DB_INITIALIZED)

    def test_mocked_pg_advisory_lock_savepoint_and_failure_release(self):
        # 1. Non-fatal ALTER failure uses SAVEPOINT and preserves outer transaction
        state_sp = {
            "sql": [],
            "savepoints": [],
            "savepoint_rollbacks": [],
            "released_savepoints": [],
            "advisory_locks": 0,
            "advisory_unlocks": 0,
            "commits": 0,
            "rollbacks": 0,
            "closed": 0,
            "tx_status": 0,
            "versions": {},
            "fail_on": "ALTER TABLE gear ADD COLUMN IF NOT EXISTS created_at",
        }
        fake_conn = _FakePgConn(state_sp)
        with patch.object(database, "_use_postgres", return_value=True), \
             patch.object(database, "_get_conn", return_value=fake_conn):
            database.init_db()
        self.assertEqual(state_sp["advisory_locks"], 1)
        self.assertEqual(state_sp["advisory_unlocks"], 1)
        self.assertEqual(state_sp["closed"], 1)
        self.assertIn("sp_gear_mig", state_sp["savepoint_rollbacks"])
        self.assertEqual(state_sp["written_versions"].get("schema_version_multidevice_v1"), "5")

        # 2. Fatal CREATE TABLE failure in incremental migration does NOT mark version and unlocks advisory lock
        database._DB_INITIALIZED = False
        state_fail = {
            "sql": [],
            "savepoints": [],
            "savepoint_rollbacks": [],
            "released_savepoints": [],
            "advisory_locks": 0,
            "advisory_unlocks": 0,
            "commits": 0,
            "rollbacks": 0,
            "closed": 0,
            "tx_status": 0,
            "versions": {
                "schema_version_garmin_sync_v3": "1",
                "schema_version_coach_v1": "1",
                "schema_version_adaptive_v1": "2",
                "schema_version_autonomous_coach_v1": "1",
                "schema_version_multidevice_v1": "3",
            },
            "fail_on": "CREATE TABLE IF NOT EXISTS training_goals",
        }
        fake_conn_fail = _FakePgConn(state_fail)
        with patch.object(database, "_use_postgres", return_value=True), \
             patch.object(database, "_get_conn", return_value=fake_conn_fail):
            with self.assertRaises(RuntimeError):
                database.init_db()

        self.assertFalse(database._DB_INITIALIZED)
        self.assertEqual(state_fail["advisory_locks"], 1)
        self.assertEqual(state_fail["advisory_unlocks"], 1)
        self.assertEqual(state_fail["closed"], 1)
        self.assertGreaterEqual(state_fail["rollbacks"], 1)
        self.assertNotIn("schema_version_multidevice_v1", state_fail.get("written_versions", {}))

    def test_inerror_session_recovery_and_non_error_preserved(self):
        state = {"tx_status": 0, "rollbacks": 0}

        class _MockRaw:
            def get_transaction_status(self):
                return state["tx_status"]

            def rollback(self):
                state["rollbacks"] += 1
                state["tx_status"] = 0

        proxy = database._PooledConnProxy(_MockRaw(), is_sqlite=False, is_session=True)
        token = database._SESSION_CONN_VAR.set({"proxy": proxy, "thread_id": threading.get_ident()})
        try:
            # Healthy transaction is NOT rolled back
            state["tx_status"] = 2  # INTRANS
            self.assertFalse(database.rollback_session_if_in_error())
            self.assertEqual(state["rollbacks"], 0)

            # Aborted INERROR transaction IS rolled back cleanly
            state["tx_status"] = 3  # INERROR
            self.assertTrue(database.rollback_session_if_in_error())
            self.assertEqual(state["rollbacks"], 1)
            self.assertEqual(state["tx_status"], 0)

            # _get_conn also refuses to return an INERROR connection without rolling back
            state["tx_status"] = 3
            reused = database._get_conn()
            self.assertIs(reused, proxy)
            self.assertEqual(state["rollbacks"], 2)
            self.assertEqual(state["tx_status"], 0)
        finally:
            database._SESSION_CONN_VAR.reset(token)


if __name__ == "__main__":
    unittest.main()
