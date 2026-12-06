import contextlib
import io
import unittest
from unittest.mock import MagicMock, patch

import requests

import garmin_client


def _fake_details_payload():
    return {
        "geoPolylineDTO": {
            "polyline": [
                {"lat": 39.3101, "lon": -0.5581},
                {"lat": 39.3112, "lon": -0.5570},
                {"lat": 39.3125, "lon": -0.5558},
            ]
        },
        "metricDescriptors": [
            {"key": "sumDistance", "metricsIndex": 0},
            {"key": "sumElapsedDuration", "metricsIndex": 1},
            {"key": "directHeartRate", "metricsIndex": 2},
            {"key": "directElevation", "metricsIndex": 3},
            {"key": "directSpeed", "metricsIndex": 4},
        ],
        "activityDetailMetrics": [
            {"metrics": [0.0, 0.0, 130, 120.0, 2.5]},
            {"metrics": [500.0, 240.0, 148, 145.0, 2.6]},
            {"metrics": [1050.0, 480.0, 155, 170.0, 2.7]},
        ],
    }


class TestGarminDetailsFallback695(unittest.TestCase):
    def test_01_garth_oauth_fallback_loads_polyline_and_charts_when_personal_api_unavailable(self):
        mock_garth = MagicMock()
        mock_garth.connectapi.side_effect = [
            _fake_details_payload(),  # /details
            {"lapDTOs": []},          # /splits inside get_garmin_activity_laps
        ]
        with patch.object(garmin_client, "_get_personal_api_token", return_value=None), \
             patch.object(garmin_client, "_get_garth_client", return_value=mock_garth) as mock_get_garth:
            res = garmin_client.get_garmin_activity_details("25301629659")

        self.assertEqual(len(res["polyline"]), 3)
        self.assertEqual(res["polyline"][0], [39.3101, -0.5581])
        self.assertEqual(len(res["splits"]), 1)
        self.assertEqual(len(res["chart_series"]["hr"]), 3)
        self.assertEqual(res["elevation_gain"], 50)
        mock_get_garth.assert_any_call(allow_login=False)
        mock_garth.connectapi.assert_any_call(
            "/activity-service/activity/25301629659/details",
            params={"maxChartSize": 1500, "maxPolylineSize": 400},
        )

    def test_02_garth_fallback_retries_max_chart_size_180_on_1500_error(self):
        resp_500 = MagicMock()
        resp_500.status_code = 500
        resp_500.reason = "Internal Server Error"
        resp_500.url = "https://connectapi.garmin.com/activity-service/activity/999/details?maxChartSize=1500"
        mock_garth = MagicMock()
        mock_garth.connectapi.side_effect = [
            requests.HTTPError("500", response=resp_500),
            _fake_details_payload(),
            {"lapDTOs": []},
        ]
        with patch.object(garmin_client, "_get_personal_api_token", return_value=None), \
             patch.object(garmin_client, "_get_garth_client", return_value=mock_garth):
            res = garmin_client.get_garmin_activity_details("999", max_chart_size=1500)

        self.assertEqual(len(res["polyline"]), 3)
        mock_garth.connectapi.assert_any_call(
            "/activity-service/activity/999/details",
            params={"maxChartSize": 180, "maxPolylineSize": 400},
        )

    def test_03_both_channels_fail_returns_empty_without_leaking_secrets(self):
        resp_401 = MagicMock()
        resp_401.status_code = 401
        resp_401.reason = "Unauthorized"
        resp_401.url = "https://connectapi.garmin.com/activity-service/activity/999/details?token=SECRET_Q"
        resp_401.text = "SECRET_BODY_COOKIE_JWT"
        mock_garth = MagicMock()
        mock_garth.connectapi.side_effect = requests.HTTPError("401 SECRET_BODY_COOKIE_JWT", response=resp_401)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), \
             patch.object(garmin_client, "_get_personal_api_token", return_value=None), \
             patch.object(garmin_client, "_get_garth_client", return_value=mock_garth):
            res = garmin_client.get_garmin_activity_details("999")

        self.assertEqual(res, {"polyline": [], "splits": [], "hr_zones": [], "chart_series": {}, "laps": []})
        logs = buf.getvalue()
        self.assertNotIn("SECRET_BODY_COOKIE_JWT", logs)
        self.assertNotIn("SECRET_Q", logs)
        self.assertIn("status=401", logs)


if __name__ == "__main__":
    unittest.main()
