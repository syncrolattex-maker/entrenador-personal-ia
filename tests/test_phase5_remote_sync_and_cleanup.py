import json
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import auth
import database
import device_providers
import main
import plan_config


class TestPhase5RemoteSyncAndCleanup(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_init = database._DB_INITIALIZED
        self._orig_readonly = os.environ.get("AARONFIT_GARMIN_READONLY")
        database.DATABASE_URL = ""
        database.LOCAL_DB_PATH = Path(self._tmp.name) / "test_p5.db"
        database._DB_INITIALIZED = False
        database.init_db()
        os.environ["AARONFIT_GARMIN_READONLY"] = "0"
        main.invalidate_dashboard_cache()

        device_providers.REGISTRY.get("intervals_icu")
        database.upsert_device_connection_oauth(
            "aaron",
            "intervals_icu",
            status="connected",
            auth_type="api_key",
            access_token_enc=device_providers.encrypt_oauth_token("apikey:p5_test_key"),
            external_user_id="i999",
        )

    def tearDown(self):
        main.app.dependency_overrides.clear()
        if self._orig_readonly is None:
            os.environ.pop("AARONFIT_GARMIN_READONLY", None)
        else:
            os.environ["AARONFIT_GARMIN_READONLY"] = self._orig_readonly
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_init
        self._tmp.cleanup()

    def _seed_week_plan(self):
        today = date.today()
        monday = today - timedelta(days=today.weekday())
        # Use today+1 and today+2 as future days in week (or fallback within monday..sunday)
        f_active = (today + timedelta(days=1)).isoformat() if today.weekday() < 6 else today.isoformat()
        f_rest = (today + timedelta(days=2)).isoformat() if today.weekday() < 5 else today.isoformat()
        if f_rest == f_active:
            f_rest = (today + timedelta(days=1)).isoformat()
        f_completed = today.isoformat()

        dias = []
        for i in range(7):
            d_str = (monday + timedelta(days=i)).isoformat()
            if d_str == f_active:
                dias.append({
                    "dia": f"Dia {i+1}",
                    "fecha": d_str,
                    "franja": "s1",
                    "local_session_id": plan_config.build_weekly_session_id(d_str, "s1"),
                    "tipo": "Carrera",
                    "titulo": "Rodaje Activo",
                    "detalle": "Z2",
                    "duracion_min": 40,
                    "completado": False,
                    "cancelado": False,
                    "phases": [{"name": "Z2", "type": "WORK", "duration_seconds": 2400}],
                })
            else:
                dias.append({
                    "dia": f"Dia {i+1}",
                    "fecha": d_str,
                    "franja": "s1",
                    "local_session_id": plan_config.build_weekly_session_id(d_str, "s1"),
                    "tipo": "Descanso",
                    "titulo": "Descanso",
                    "detalle": "",
                    "duracion_min": 0,
                    "completado": False,
                    "cancelado": False,
                })
        database.set_setting("locked_weekly_plan", json.dumps({"semana_inicio": monday.isoformat(), "dias": dias}))
        return monday, today, f_active, f_rest, f_completed

    def test_01_classify_remote_cleanup_protects_past_completed_and_external_events(self):
        today = date.today()
        past_str = (today - timedelta(days=3)).isoformat()
        future_active = (today + timedelta(days=1)).isoformat()
        future_rest = (today + timedelta(days=2)).isoformat()
        today_str = today.isoformat()

        plan_dias = [
            {
                "fecha": today_str,
                "franja": "s1",
                "local_session_id": plan_config.build_weekly_session_id(today_str, "s1"),
                "tipo": "Carrera",
                "completado": True,
                "cancelado": False,
            },
            {
                "fecha": future_active,
                "franja": "s1",
                "local_session_id": plan_config.build_weekly_session_id(future_active, "s1"),
                "tipo": "Carrera",
                "completado": False,
                "cancelado": False,
            },
            {
                "fecha": future_rest,
                "franja": "s1",
                "local_session_id": plan_config.build_weekly_session_id(future_rest, "s1"),
                "tipo": "Descanso",
                "completado": False,
                "cancelado": False,
            },
        ]

        remote_events = [
            # Past legacy -> NEVER touch
            {"id": 1, "external_id": f"weekly:{past_str}:carrera", "start_date_local": f"{past_str}T08:00:00", "name": "Pasado"},
            # External user event -> NEVER touch
            {"id": 2, "external_id": "strava:999", "start_date_local": f"{future_rest}T08:00:00", "name": "Manual"},
            # Completed day -> NEVER touch
            {"id": 3, "external_id": f"weekly:{today_str}:carrera", "start_date_local": f"{today_str}T08:00:00", "name": "Hoy"},
            # Active canonical -> keep/upsert
            {"id": 4, "external_id": f"aaronfit:weekly:{future_active}:s1", "start_date_local": f"{future_active}T08:00:00", "name": "Activo"},
            # Future legacy -> migrate/delete
            {"id": 5, "external_id": f"weekly:{future_active}:carrera", "start_date_local": f"{future_active}T08:00:00", "name": "Legacy Futuro"},
            # Future obsolete canonical (day became Descanso) -> delete
            {"id": 6, "external_id": f"aaronfit:weekly:{future_rest}:s1", "start_date_local": f"{future_rest}T08:00:00", "name": "Obsoleto"},
        ]

        cands = plan_config.classify_remote_intervals_cleanup(remote_events, plan_dias, today_str)
        cand_ids = {c["event_id"]: c["reason"] for c in cands}
        self.assertEqual(cand_ids, {5: "legacy_id_migration", 6: "obsolete_plan_session"})

    def test_02_sync_default_dry_run_never_deletes_and_counts_updates(self):
        _, today, f_active, f_rest, _ = self._seed_week_plan()
        main.app.dependency_overrides[auth.require_authenticated_athlete] = lambda: "aaron"
        client = TestClient(main.app)

        remote_events = [
            {"id": 101, "external_id": f"aaronfit:weekly:{f_active}:s1", "start_date_local": f"{f_active}T08:00:00", "name": "Prev"},
            {"id": 102, "external_id": f"aaronfit:weekly:{f_rest}:s1", "start_date_local": f"{f_rest}T08:00:00", "name": "Obsoleto"},
        ]

        with patch.object(device_providers.IntervalsIcuOAuthProvider, "fetch_events", return_value=remote_events), \
             patch.object(device_providers.IntervalsIcuOAuthProvider, "delete_event") as mock_del, \
             patch.object(device_providers.IntervalsIcuOAuthProvider, "push_workouts_bulk", return_value=[{"id": "101", "external_id": f"aaronfit:weekly:{f_active}:s1"}]) as mock_push:
            resp = client.post("/api/training/sync-garmin-calendar")
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            sm = body["sync_summary"]
            self.assertTrue(sm["delete_dry_run"])
            self.assertEqual(sm["deleted_count"], 0)
            self.assertEqual(mock_del.call_count, 0)
            if f_rest >= today.isoformat() and f_rest != f_active:
                self.assertEqual(len(sm["obsolete_delete_candidates"]), 1)
                self.assertEqual(sm["obsolete_delete_candidates"][0]["event_id"], 102)
            self.assertEqual(sm["updated_count"], 1)
            self.assertEqual(mock_push.call_count, 1)

    def test_03_sync_delete_obsolete_true_migrates_legacy_without_duplicates(self):
        _, today, f_active, f_rest, _ = self._seed_week_plan()
        if f_active < today.isoformat():
            self.skipTest("Sin días futuros disponibles en la semana")

        main.app.dependency_overrides[auth.require_authenticated_athlete] = lambda: "aaron"
        client = TestClient(main.app)

        remote_events = [
            {"id": 201, "external_id": f"weekly:{f_active}:carrera", "start_date_local": f"{f_active}T08:00:00", "name": "Legacy"},
        ]

        with patch.object(device_providers.IntervalsIcuOAuthProvider, "fetch_events", return_value=remote_events), \
             patch.object(device_providers.IntervalsIcuOAuthProvider, "delete_event", return_value=True) as mock_del, \
             patch.object(device_providers.IntervalsIcuOAuthProvider, "push_workouts_bulk", return_value=[{"id": "301", "external_id": f"aaronfit:weekly:{f_active}:s1"}]) as mock_push:
            resp = client.post("/api/training/sync-garmin-calendar?delete_obsolete=true")
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            sm = body["sync_summary"]
            self.assertFalse(sm["delete_dry_run"])
            self.assertEqual(sm["deleted_count"], 1)
            self.assertEqual(sm["migration_blocked_count"], 0)
            self.assertEqual(sm["uploaded_count"], 1)
            mock_del.assert_called_once()
            mock_push.assert_called_once()
            sent_ext_id = mock_push.call_args[0][1][0]["local_session_id"]
            self.assertEqual(sent_ext_id, f"aaronfit:weekly:{f_active}:s1")

    def test_04_cleanup_preview_requires_auth_and_runs_readonly(self):
        self._seed_week_plan()
        client = TestClient(main.app)
        unauth = client.get("/api/training/sync-cleanup-preview")
        self.assertEqual(unauth.status_code, 401)

        main.app.dependency_overrides[auth.require_authenticated_athlete] = lambda: "aaron"
        with patch.object(device_providers.IntervalsIcuOAuthProvider, "fetch_events", return_value=[]), \
             patch.object(device_providers.IntervalsIcuOAuthProvider, "delete_event") as mock_del, \
             patch.object(device_providers.IntervalsIcuOAuthProvider, "push_workouts_bulk") as mock_push:
            resp = client.get("/api/training/sync-cleanup-preview")
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertTrue(data["dry_run"])
            self.assertEqual(data["count"], 0)
            self.assertEqual(mock_del.call_count, 0)
            self.assertEqual(mock_push.call_count, 0)

    def test_05_intervals_simulated_integration_dry_run_no_network(self):
        """Test de integración simulado (nivel HTTP requests, sin red):
        - Evento obsoleto aaronfit:weekly futuro aparece en dry-run
        - Evento manual (sin prefijo), evento pasado y día completado nunca aparecen
        """
        from unittest.mock import MagicMock

        today = date.today()
        monday = today - timedelta(days=today.weekday())
        today_str = today.isoformat()
        past_str = (today - timedelta(days=2)).isoformat()
        future_active = (today + timedelta(days=1)).isoformat() if today.weekday() < 6 else today_str
        future_obsolete = (today + timedelta(days=2)).isoformat() if today.weekday() < 5 else today_str
        if future_obsolete in (today_str, future_active):
            self.skipTest("Requiere al menos 2 días futuros dentro de la semana actual")

        # Actividad real completada hoy para que _refresh_locked_plan_progress mantenga completado=True
        database.upsert_activities([{
            "id": "p5_done_today",
            "fuente": "Garmin Connect",
            "tipo": "Carrera",
            "nombre": "Rodaje Hoy",
            "fecha": f"{today_str}T07:30:00",
            "distancia_km": 6.0,
            "duracion_min": 33.0,
        }], user_id="aaron")

        dias = []
        for i in range(7):
            d_str = (monday + timedelta(days=i)).isoformat()
            if d_str == future_active:
                dias.append({
                    "dia": f"Dia {i+1}",
                    "fecha": d_str,
                    "franja": "s1",
                    "local_session_id": plan_config.build_weekly_session_id(d_str, "s1"),
                    "tipo": "Carrera",
                    "titulo": "Sesión Activa",
                    "detalle": "Z2",
                    "duracion_min": 40,
                    "completado": False,
                    "cancelado": False,
                    "phases": [{"name": "Z2", "type": "WORK", "duration_seconds": 2400}],
                })
            elif d_str == today_str:
                dias.append({
                    "dia": f"Dia {i+1}",
                    "fecha": d_str,
                    "franja": "s1",
                    "local_session_id": plan_config.build_weekly_session_id(d_str, "s1"),
                    "tipo": "Carrera",
                    "titulo": "Sesión Hoy",
                    "detalle": "Z2",
                    "duracion_min": 33,
                    "completado": True,
                    "cancelado": False,
                })
            else:
                dias.append({
                    "dia": f"Dia {i+1}",
                    "fecha": d_str,
                    "franja": "s1",
                    "local_session_id": plan_config.build_weekly_session_id(d_str, "s1"),
                    "tipo": "Descanso",
                    "titulo": "Descanso",
                    "detalle": "",
                    "duracion_min": 0,
                    "completado": False,
                    "cancelado": False,
                })
        database.set_setting("locked_weekly_plan", json.dumps({"semana_inicio": monday.isoformat(), "dias": dias}))

        simulated_remote = [
            # 1. Evento obsoleto aaronfit:weekly futuro (día ahora es Descanso) -> DEBE aparecer
            {"id": 9001, "external_id": f"aaronfit:weekly:{future_obsolete}:s1", "start_date_local": f"{future_obsolete}T08:00:00", "name": "Obsoleto Futuro"},
            # 2. Evento activo aaronfit:weekly futuro -> NO aparece
            {"id": 9002, "external_id": f"aaronfit:weekly:{future_active}:s1", "start_date_local": f"{future_active}T08:00:00", "name": "Activo"},
            # 3. Evento manual sin prefijo aaronfit -> NUNCA aparece
            {"id": 9003, "external_id": "", "start_date_local": f"{future_obsolete}T18:00:00", "name": "Entreno Manual"},
            # 4. Evento pasado aaronfit:weekly -> NUNCA aparece
            {"id": 9004, "external_id": f"aaronfit:weekly:{past_str}:s1", "start_date_local": f"{past_str}T08:00:00", "name": "Pasado"},
            # 5. Día completado hoy -> NUNCA aparece
            {"id": 9005, "external_id": f"aaronfit:weekly:{today_str}:s1", "start_date_local": f"{today_str}T08:00:00", "name": "Completado Hoy"},
        ]

        def _fake_resp(payload):
            r = MagicMock()
            r.ok = True
            r.status_code = 200
            r.content = b"1"
            r.json.return_value = payload
            return r

        main.app.dependency_overrides[auth.require_authenticated_athlete] = lambda: "aaron"
        client = TestClient(main.app)

        with patch("device_providers.requests.get", return_value=_fake_resp(simulated_remote)) as mock_get, \
             patch("device_providers.requests.post", return_value=_fake_resp([{"id": "9002", "external_id": f"aaronfit:weekly:{future_active}:s1"}])) as mock_post, \
             patch("device_providers.requests.delete") as mock_del:
            prev = client.get("/api/training/sync-cleanup-preview")
            self.assertEqual(prev.status_code, 200)
            pdata = prev.json()
            self.assertTrue(pdata["dry_run"])
            self.assertEqual([c["event_id"] for c in pdata["candidates"]], [9001])

            sync_resp = client.post("/api/training/sync-garmin-calendar")
            self.assertEqual(sync_resp.status_code, 200)
            sm = sync_resp.json()["sync_summary"]
            self.assertTrue(sm["delete_dry_run"])
            self.assertEqual(sm["deleted_count"], 0)
            self.assertEqual([c["event_id"] for c in sm["obsolete_delete_candidates"]], [9001])
            self.assertGreaterEqual(mock_get.call_count, 2)
            self.assertEqual(mock_post.call_count, 1)
            self.assertEqual(mock_del.call_count, 0)


    def test_06_local_db_legacy_block_resolved_for_intervals_without_remote_event(self):
        _, today, f_active, _, _ = self._seed_week_plan()
        if f_active < today.isoformat():
            self.skipTest("Sin días futuros disponibles en la semana")

        # Insertar bloqueo legacy solo en la tabla local garmin_workout_sync (sin evento remoto en Intervals)
        database.upsert_garmin_workout_sync(
            local_session_id=f"weekly:{f_active}:carrera",
            garmin_account_id="default",
            workout_fingerprint="leg_fp_1",
            content_hash="leg_hash_1",
            garmin_workout_id="7701",
            garmin_schedule_id="7702",
            scheduled_date=f_active,
            upload_status="uploaded",
            schedule_status="scheduled",
        )

        main.app.dependency_overrides[auth.require_authenticated_athlete] = lambda: "aaron"
        client = TestClient(main.app)

        with patch.object(device_providers.IntervalsIcuOAuthProvider, "fetch_events", return_value=[]), \
             patch.object(device_providers.IntervalsIcuOAuthProvider, "push_workouts_bulk", return_value=[{"id": "991", "external_id": f"aaronfit:weekly:{f_active}:s1"}]) as mock_push:
            # 1. Bloqueado inicialmente
            r1 = client.post("/api/training/sync-garmin-calendar")
            self.assertEqual(r1.status_code, 200)
            sm1 = r1.json()["sync_summary"]
            self.assertEqual(sm1["migration_blocked_count"], 1)
            self.assertEqual(sm1["sessions"][0]["status"], "migration_blocked")
            self.assertEqual(mock_push.call_count, 0)

            # 2. Preview lista el bloqueo local
            prev = client.get("/api/training/sync-cleanup-preview")
            self.assertEqual(prev.status_code, 200)
            self.assertEqual(prev.json()["count"], 1)
            self.assertTrue(prev.json()["candidates"][0]["local_only"])

            # 3. Confirmar limpieza -> marca migrado en local (sin sumar en deleted_count) y envía sin duplicados
            r2 = client.post("/api/training/sync-garmin-calendar?delete_obsolete=true")
            self.assertEqual(r2.status_code, 200)
            sm2 = r2.json()["sync_summary"]
            self.assertEqual(sm2["deleted_count"], 0)
            self.assertEqual(sm2["local_migrated_count"], 1)
            self.assertEqual(sm2["migration_blocked_count"], 0)
            self.assertEqual(sm2["uploaded_count"], 1)
            mock_push.assert_called_once()

    def test_07_garmin_direct_legacy_block_preview_delete_and_failure_protection(self):
        import garmin_client

        _, today, f_active, _, _ = self._seed_week_plan()
        if f_active < today.isoformat():
            self.skipTest("Sin días futuros disponibles en la semana")

        database.upsert_garmin_workout_sync(
            local_session_id=f"weekly:{f_active}:carrera",
            garmin_account_id="default",
            workout_fingerprint="leg_garmin_fp_1",
            content_hash="leg_garmin_1",
            garmin_workout_id="8801",
            garmin_schedule_id="88801",
            scheduled_date=f_active,
            upload_status="uploaded",
            schedule_status="scheduled",
        )

        main.app.dependency_overrides[auth.require_authenticated_athlete] = lambda: "aaron"
        client = TestClient(main.app)

        fake_adapter = {"kind": "garth", "client": object()}
        fake_cal = [{"workout_id": "8801", "schedule_id": "88801", "date": f_active}]

        with patch.object(device_providers, "has_intervals_write_bridge", return_value=False), \
             patch.object(garmin_client, "has_garmin_write_session", return_value=True), \
             patch.object(garmin_client, "_get_active_write_adapter", return_value=fake_adapter), \
             patch.object(garmin_client, "_get_garmin_account_id", return_value="default"), \
             patch.object(garmin_client, "list_garmin_workouts_paginated", return_value=[]), \
             patch.object(garmin_client, "get_garmin_scheduled_workouts", return_value=fake_cal):
            # 1. Bloqueado en modo normal
            r_blk = client.post("/api/training/sync-garmin-calendar")
            self.assertEqual(r_blk.status_code, 200)
            self.assertEqual(r_blk.json()["sync_summary"]["migration_blocked_count"], 1)

            # 2. Si falla el borrado remoto, informa el error y mantiene protegido (no marca migrado)
            with patch.object(garmin_client, "delete_garmin_scheduled_workout", side_effect=RuntimeError("Garmin 503")):
                r_fail = client.post("/api/training/sync-garmin-calendar?delete_obsolete=true")
                self.assertEqual(r_fail.status_code, 200)
                sm_f = r_fail.json()["sync_summary"]
                self.assertGreaterEqual(sm_f["errors_count"], 1)
                self.assertEqual(sm_f["migration_blocked_count"], 1)

            # 3. Cuando el borrado remoto tiene éxito, limpia y envía la nueva sesión sin duplicados
            with patch.object(garmin_client, "delete_garmin_scheduled_workout", return_value=True) as mock_del, \
                 patch.object(garmin_client, "sync_workout_to_garmin_idempotent", return_value={
                     "status": "sent",
                     "workout_id": "9901",
                     "schedule_id": "99901",
                     "upload_status": "uploaded",
                     "schedule_status": "scheduled",
                 }) as mock_sync:
                r_ok = client.post("/api/training/sync-garmin-calendar?delete_obsolete=true")
                self.assertEqual(r_ok.status_code, 200)
                sm_ok = r_ok.json()["sync_summary"]
                self.assertEqual(sm_ok["deleted_count"], 1)
                self.assertEqual(sm_ok["migration_blocked_count"], 0)
                self.assertEqual(sm_ok["scheduled_new_count"], 1)
                mock_del.assert_called_once_with(fake_adapter, "88801")
                mock_sync.assert_called_once()

    def test_08_unreadable_or_mismatched_calendar_schema_marks_desconocido_never_local_only_or_duplicate(self):
        import garmin_client

        _, today, f_active, _, _ = self._seed_week_plan()
        if f_active < today.isoformat():
            self.skipTest("Sin días futuros disponibles en la semana")

        database.upsert_garmin_workout_sync(
            local_session_id=f"weekly:{f_active}:carrera",
            garmin_account_id="default",
            workout_fingerprint="leg_garmin_fp_2",
            content_hash="leg_garmin_2",
            garmin_workout_id="8802",
            garmin_schedule_id="88802",
            scheduled_date=f_active,
            upload_status="uploaded",
            schedule_status="scheduled",
        )

        main.app.dependency_overrides[auth.require_authenticated_athlete] = lambda: "aaron"
        client = TestClient(main.app)
        fake_adapter = {"kind": "garth", "client": object()}

        with patch.object(device_providers, "has_intervals_write_bridge", return_value=False), \
             patch.object(garmin_client, "has_garmin_write_session", return_value=True), \
             patch.object(garmin_client, "_get_active_write_adapter", return_value=fake_adapter), \
             patch.object(garmin_client, "_get_garmin_account_id", return_value="default"), \
             patch.object(garmin_client, "list_garmin_workouts_paginated", return_value=[]):
            # A. Calendario no legible -> preview marca 'desconocido', nunca local_only, y avisa
            with patch.object(garmin_client, "get_garmin_scheduled_workouts", side_effect=RuntimeError("Garmin 503")):
                prev = client.get("/api/training/sync-cleanup-preview").json()
                self.assertFalse(prev["calendar_readable"])
                self.assertTrue(bool(prev.get("warning")))
                self.assertEqual(prev["candidates"][0]["status"], "desconocido")
                self.assertFalse(prev["candidates"][0]["local_only"])
                self.assertFalse(prev["candidates"][0]["can_delete"])

            # B. Calendario con campos que NO coinciden con los esperados -> tampoco local_only ni borra/migra/duplica
            mismatched_cal = [{"unexpected_id": 123, "calendarDay": f_active}]
            with patch.object(garmin_client, "get_garmin_scheduled_workouts", return_value=mismatched_cal), \
                 patch.object(garmin_client, "delete_garmin_scheduled_workout") as mock_del, \
                 patch.object(garmin_client, "sync_workout_to_garmin_idempotent") as mock_sync:
                prev_m = client.get("/api/training/sync-cleanup-preview").json()
                self.assertFalse(prev_m["calendar_readable"])
                self.assertEqual(prev_m["candidates"][0]["status"], "desconocido")
                self.assertFalse(prev_m["candidates"][0]["local_only"])

                r_sync = client.post("/api/training/sync-garmin-calendar?delete_obsolete=true").json()
                sm = r_sync["sync_summary"]
                self.assertEqual(sm["deleted_count"], 0)
                self.assertEqual(sm["local_migrated_count"], 0)
                self.assertEqual(sm["migration_blocked_count"], 1)
                self.assertEqual(mock_del.call_count, 0)
                self.assertEqual(mock_sync.call_count, 0)

    def test_09_delete_garmin_scheduled_workout_checks_exact_http_404_not_substring(self):
        import garmin_client
        from unittest.mock import MagicMock

        # Excepción HTTP 500 cuyo mensaje contiene "404" NO debe tratarse como 404
        err_500 = RuntimeError("Error borrando schedule 40499 en Garmin")
        err_500.status_code = 500  # type: ignore[attr-defined]
        with patch.object(garmin_client, "_api_call", side_effect=err_500):
            with self.assertRaises(RuntimeError):
                garmin_client.delete_garmin_scheduled_workout({"kind": "garth", "client": object()}, "40499")

        # Excepción con response.status_code == 404 SÍ devuelve True
        resp_404 = MagicMock()
        resp_404.status_code = 404
        err_404 = RuntimeError("Not Found")
        err_404.response = resp_404  # type: ignore[attr-defined]
        with patch.object(garmin_client, "_api_call", side_effect=err_404):
            self.assertTrue(garmin_client.delete_garmin_scheduled_workout({"kind": "garth", "client": object()}, "999"))


if __name__ == "__main__":
    unittest.main()
