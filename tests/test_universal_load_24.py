import os
import tempfile
import unittest
from pathlib import Path

import analytics_engine
import database


class TestUniversalLoad24(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = database.LOCAL_DB_PATH
        self._orig_db_url = database.DATABASE_URL
        self._orig_db_init = database._DB_INITIALIZED
        database.DATABASE_URL = None
        database.LOCAL_DB_PATH = Path(self._tmp_dir.name) / "test_load_24.db"
        database._DB_INITIALIZED = False
        database.init_db()

    def tearDown(self):
        database.LOCAL_DB_PATH = self._orig_db_path
        database.DATABASE_URL = self._orig_db_url
        database._DB_INITIALIZED = self._orig_db_init
        self._tmp_dir.cleanup()

    def test_01_sanitize_hr_stream_removes_optical_spikes_and_invalid_values(self):
        raw_hr = [135, 138, 240, 140, 198, 142, 10, 144]
        cleaned = analytics_engine.sanitize_hr_stream(raw_hr)
        # 240 (>210 cap) -> None; 198 (single-sample +58/+56 spike) -> interpolated 141; 10 (<35) -> None
        self.assertEqual(cleaned, [135, 138, None, 140, 141, 142, None, 144])

    def test_02_tier1_external_power_tss_prioritized_over_hr(self):
        # 60 min at FTP (220W) -> IF=1.0, TSS=100.0 regardless of watch brand
        res = analytics_engine.compute_universal_session_load(
            60.0,
            sport="Ciclismo",
            avg_hr=140,
            real_power_w=220.0,
            ftp=220.0,
        )
        self.assertEqual(res["load_method"], "tss_power")
        self.assertEqual(res["intensity_factor"], 1.0)
        self.assertEqual(res["load_score"], 100.0)

    def test_03_tier2_same_hr_stream_gives_identical_load_across_devices(self):
        cs = {"hr": [130, 135, 150, 155, 148, 199, 146]}  # includes 199 optical spike
        garmin_res = analytics_engine.compute_universal_session_load(45.0, sport="Carrera", chart_series=cs)
        apple_res = analytics_engine.compute_universal_session_load(45.0, sport="Carrera", chart_series=cs)
        self.assertEqual(garmin_res["load_method"], "trimp_hr_stream")
        self.assertEqual(garmin_res["load_score"], apple_res["load_score"])
        # Verify spike 199 was filtered out (146..148 -> 147, so Z3 not Z5)
        no_spike_res = analytics_engine.compute_universal_session_load(
            45.0, sport="Carrera", chart_series={"hr": [130, 135, 150, 155, 148, 147, 146]}
        )
        self.assertEqual(garmin_res["load_score"], no_spike_res["load_score"])

    def test_04_tier3_rpe_and_modality_fallbacks(self):
        rpe_res = analytics_engine.compute_universal_session_load(40.0, sport="Fuerza", rpe=7)
        self.assertEqual(rpe_res["load_method"], "rpe")
        self.assertGreater(rpe_res["load_score"], 0.0)

        mod_run = analytics_engine.compute_universal_session_load(40.0, sport="Carrera")
        mod_strength = analytics_engine.compute_universal_session_load(40.0, sport="Fuerza")
        self.assertEqual(mod_run["load_method"], "duration_modality")
        self.assertEqual(mod_run["load_score"], 36.0)
        self.assertEqual(mod_strength["load_score"], 26.0)

    def test_05_upsert_activities_persists_universal_load_into_ewma_pipeline(self):
        database.upsert_activities([
            {
                "id": "apple_1",
                "fecha": "2026-12-06",
                "tipo": "Carrera",
                "nombre": "Rodaje Apple",
                "duracion_min": 50.0,
                "distancia_km": 9.0,
                "frecuencia_cardiaca_media": 150,
                "fuente": "Apple Health",
            },
            {
                "id": "wahoo_1",
                "fecha": "2026-12-07",
                "tipo": "Ciclismo",
                "nombre": "Rodillo Wahoo",
                "duracion_min": 60.0,
                "distancia_km": 30.0,
                "avg_power_w": 220.0,
                "fuente": "Wahoo FIT",
            },
        ])
        d1 = database.get_activity_detail("apple_1")
        d2 = database.get_activity_detail("wahoo_1")
        self.assertEqual(d1["relative_effort"], 100.0)  # 50 * 2.0 (Z3)
        self.assertEqual(d2["relative_effort"], 100.0)  # 60 min at 220W FTP -> 100 TSS


if __name__ == "__main__":
    unittest.main()
