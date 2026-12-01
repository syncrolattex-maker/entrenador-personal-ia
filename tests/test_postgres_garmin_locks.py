"""
tests/test_postgres_garmin_locks.py — Real PostgreSQL distributed lock & fencing tests.
Strictly requires DATABASE_URL; NEVER substitutes SQLite.
"""
import os
import threading
import unittest

import database

HAS_REAL_POSTGRES = bool(os.getenv("DATABASE_URL", "").strip())


@unittest.skipUnless(HAS_REAL_POSTGRES, "DATABASE_URL no configurado — validación PostgreSQL real pendiente")
class TestPostgresGarminDistributedLocks(unittest.TestCase):
    ACCT = "pg_validation@aaronfit.local"

    def setUp(self):
        database._DB_INITIALIZED = False
        database.init_db()
        conn = database._get_conn()
        cur = conn.cursor()
        cur.execute("DELETE FROM garmin_workout_sync WHERE garmin_account_id = %s", (self.ACCT,))
        conn.commit()
        conn.close()

    def test_pg_1_concurrent_acquisition_two_independent_connections(self):
        results = []
        barrier = threading.Barrier(2)

        def worker():
            barrier.wait()
            results.append(
                database.acquire_garmin_sync_checking(
                    self.ACCT, "pg_sess_1", "fp_pg1", "ch_pg1", scheduled_date="2026-12-25", lock_ttl_sec=30
                )
            )

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start(); t2.start()
        t1.join(timeout=10); t2.join(timeout=10)

        winners = [r for r in results if r["acquired"]]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len({r["owner_id"] for r in results}), 2)

    def test_pg_2_expiration_fence_increment_renewal_and_stale_write_rejection(self):
        c1 = database.acquire_garmin_sync_checking(
            self.ACCT, "pg_sess_2", "fp_pg2", "ch_pg2", scheduled_date="2026-12-26", lock_ttl_sec=30
        )
        self.assertTrue(c1["acquired"])
        f1 = c1["fence_token"]

        # Heartbeat renewal succeeds for active owner
        self.assertTrue(database.renew_garmin_sync_lock(self.ACCT, "pg_sess_2", c1["owner_id"], f1))

        # Expire lock in PostgreSQL
        conn = database._get_conn()
        cur = conn.cursor()
        cur.execute(
            "UPDATE garmin_workout_sync SET locked_at = %s WHERE garmin_account_id = %s AND local_session_id = %s",
            ("2020-01-01T00:00:00", self.ACCT, "pg_sess_2"),
        )
        conn.commit()
        conn.close()

        # Second instance acquires with fence_token > f1
        c2 = database.acquire_garmin_sync_checking(
            self.ACCT, "pg_sess_2", "fp_pg2", "ch_pg2", scheduled_date="2026-12-26", lock_ttl_sec=30
        )
        self.assertTrue(c2["acquired"])
        self.assertGreater(c2["fence_token"], f1)

        # Old owner cannot renew, release, or write state (rollback / GarminLockLostError)
        self.assertFalse(database.renew_garmin_sync_lock(self.ACCT, "pg_sess_2", c1["owner_id"], f1))
        self.assertFalse(database.release_garmin_sync_lock(self.ACCT, "pg_sess_2", c1["owner_id"], f1))
        with self.assertRaises(database.GarminLockLostError):
            database.upsert_garmin_workout_sync(
                self.ACCT, "pg_sess_2", "fp_pg2", "ch_pg2",
                garmin_workout_id="1234", upload_status="uploaded",
                expected_owner_id=c1["owner_id"], expected_fence_token=f1,
            )

        # Active owner releases cleanly
        self.assertTrue(database.release_garmin_sync_lock(self.ACCT, "pg_sess_2", c2["owner_id"], c2["fence_token"]))


if __name__ == "__main__":
    unittest.main()
