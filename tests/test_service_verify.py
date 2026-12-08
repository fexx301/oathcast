from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlencode, urlparse

from oathcast.receipts import SqliteReceiptStore
from oathcast.service import ForecastService, VERIFY_DETAILS_PATH, VERIFY_PATH
from tests.test_service import RunningForecastServer, socket_get


FIXED_NOW = datetime(2026, 9, 28, 12, tzinfo=timezone.utc)
LISBON = {"name": "Lisbon", "latitude": 38.71667, "longitude": -9.13333, "country": "Portugal"}


class FakeUpstream:
    """Open-Meteo geocoding and archive stand-in that records every URL."""

    def __init__(self, daily_value=3.4, fail=False, places=(LISBON,), utc_offset_seconds=3600):
        self.utc_offset_seconds = utc_offset_seconds
        self.urls = []
        self.daily_value = daily_value
        self.fail = fail
        self.places = list(places)
        self.weather_code = 61

    def __call__(self, url):
        self.urls.append(url)
        if self.fail:
            raise TimeoutError("upstream timed out")
        parsed = urlparse(url)
        query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
        if parsed.netloc.startswith("geocoding-api"):
            return {"results": self.places} if self.places else {"generationtime_ms": 0.1}
        start = date.fromisoformat(query["start_date"])
        end = date.fromisoformat(query["end_date"])
        days = [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]
        fields = query["daily"].split(",")

        def unit(field):
            return "°C" if "temperature" in field else "km/h" if "wind" in field else "wmo code" if "code" in field else "mm"

        def value(field):
            return self.weather_code if field == "weather_code" else self.daily_value

        return {
            "latitude": 38.7,
            "longitude": -9.1,
            "timezone": "Europe/Lisbon",
            "utc_offset_seconds": self.utc_offset_seconds,
            "daily_units": {"time": "iso8601", **{f: unit(f) for f in fields}},
            "daily": {"time": days, **{f: [value(f)] * len(days) for f in fields}},
        }

    def count(self, host_prefix):
        return sum(urlparse(url).netloc.startswith(host_prefix) for url in self.urls)


def make_service(upstream, *, receipt_store=None, verify_enabled=True, require_auth=False, now=FIXED_NOW):
    return ForecastService(
        fetcher=upstream,
        provider_order=["open_meteo"],
        receipt_store=receipt_store,
        require_auth=require_auth,
        auth_tokens=["secret-token"] if require_auth else None,
        clock=lambda: now,
        verify_enabled=verify_enabled,
    )


def get(address, params, headers=()):
    status, body, response_headers = socket_get(address, f"{VERIFY_PATH}?{urlencode(params)}", list(headers))
    return status, json.loads(body), response_headers


CLAIM = {
    "location": "Lisbon",
    "date": "2026-09-15",
    "variable": "precipitation",
    "forecast_value": "12",
    "unit": "mm",
}


class VerifyRouteTests(unittest.TestCase):
    def test_route_is_hidden_when_disabled(self):
        with RunningForecastServer(make_service(FakeUpstream(), verify_enabled=False)) as address:
            status, body, _ = get(address, CLAIM)
            details_status, _, _ = socket_get(address, f"{VERIFY_DETAILS_PATH}?{urlencode(CLAIM)}", [])
        self.assertEqual((status, body), (404, {"error": "not_found"}))
        self.assertEqual(details_status, 404)

    def test_answer_keeps_the_claim_out_of_the_scored_text(self):
        upstream = FakeUpstream(daily_value=3.4)
        with RunningForecastServer(make_service(upstream)) as address:
            status, body, headers = get(address, CLAIM)
        self.assertEqual(status, 200)
        self.assertEqual(
            body["content"],
            "Open-Meteo's historical weather model data estimates 3.4 mm of precipitation for "
            "Lisbon, Portugal on 15 September 2026.",
        )
        self.assertNotIn("12", json.dumps(body))
        self.assertEqual(
            set(body), {"content", "verified", "verdict", "observed_value", "unit"}
        )
        self.assertEqual((body["verdict"], body["verified"], body["observed_value"]), ("not_verified", False, 3.4))
        self.assertIn("x-oathcast-request-id", headers)
        self.assertEqual((upstream.count("geocoding-api"), upstream.count("archive-api")), (1, 1))

    def test_receipt_keeps_the_full_comparison(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SqliteReceiptStore(Path(directory) / "receipts.sqlite3")
            service = make_service(FakeUpstream(daily_value=3.4), receipt_store=store)
            result = service.verify_forecast(CLAIM, request_id="r1")
            receipt = store.get(result.event_id)
        self.assertEqual(receipt["kind"], "forecast_verification")
        self.assertEqual(
            (receipt["verification"]["forecast_value"], receipt["verification"]["error"],
             receipt["verification"]["tolerance"]),
            (12.0, -8.6, 3.0),
        )
        self.assertEqual(receipt["question"]["intent"], "WEATHER_FORECAST_VERIFY")

    def test_details_route_serves_the_structured_account(self):
        upstream = FakeUpstream(daily_value=3.4)
        with tempfile.TemporaryDirectory() as directory:
            store = SqliteReceiptStore(Path(directory) / "receipts.sqlite3")
            with RunningForecastServer(make_service(upstream, receipt_store=store)) as address:
                unanswered = socket_get(address, f"{VERIFY_DETAILS_PATH}?{urlencode(CLAIM)}", [])
                answer = get(address, CLAIM)
                status, raw, _ = socket_get(address, f"{VERIFY_DETAILS_PATH}?{urlencode(CLAIM)}", [])
        self.assertEqual((unanswered[0], json.loads(unanswered[1])["code"]), (404, "not_answered"))
        self.assertEqual(upstream.count("archive-api"), 1)  # the details route never fetches the archive
        body = json.loads(raw)
        self.assertEqual(status, 200)
        self.assertEqual(body["answer"], answer[1])
        self.assertEqual(body["receipt_sha256"], answer[2]["x-oathcast-receipt-sha256"])
        details = body["details"]
        self.assertEqual(details["kind"], "verification")
        self.assertEqual(details["claim"], {"value": 12.0, "unit": "mm", "as_supplied": {"value": 12.0, "unit": "mm"}})
        self.assertEqual(details["period"], {"start": "2026-09-15", "end": "2026-09-15", "days": 1,
                                             "timezone": "Europe/Lisbon"})
        self.assertEqual((details["location"]["resolved"], details["location"]["grid_latitude"]),
                         ("Lisbon, Portugal", 38.7))
        self.assertEqual(details["comparison"], {"error": -8.6, "tolerance": 3.0,
                                                 "tolerance_rule": "max(1 mm, 25% of the forecast)",
                                                 "within_tolerance": False})
        self.assertIn("not a station measurement", details["source"]["kind"])
        self.assertTrue(details["limitations"])

    def test_details_route_requires_the_same_auth(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SqliteReceiptStore(Path(directory) / "receipts.sqlite3")
            service = make_service(FakeUpstream(), receipt_store=store, require_auth=True)
            with RunningForecastServer(service) as address:
                status, _, _ = socket_get(address, f"{VERIFY_DETAILS_PATH}?{urlencode(CLAIM)}", [])
        self.assertEqual(status, 401)

    def test_replay_serves_the_stored_receipt(self):
        upstream = FakeUpstream()
        with tempfile.TemporaryDirectory() as directory:
            store = SqliteReceiptStore(Path(directory) / "receipts.sqlite3")
            with RunningForecastServer(make_service(upstream, receipt_store=store)) as address:
                first = get(address, CLAIM)
                upstream.daily_value = 99.0  # a later archive revision must not change the answer
                second = get(address, CLAIM)
        self.assertEqual(first[0], 200)
        self.assertEqual(first[1], second[1])
        self.assertEqual(
            first[2]["x-oathcast-receipt-sha256"], second[2]["x-oathcast-receipt-sha256"]
        )
        self.assertEqual(upstream.count("archive-api"), 1)

    def test_coordinates_skip_geocoding(self):
        upstream = FakeUpstream()
        params = {**CLAIM, "location": "38.7167, -9.1333"}
        with RunningForecastServer(make_service(upstream)) as address:
            status, body, _ = get(address, params)
        self.assertEqual(status, 200)
        self.assertEqual(upstream.count("geocoding-api"), 0)
        self.assertIn("for 38.7167, -9.1333 on", body["content"])

    def test_question_only_request(self):
        upstream = FakeUpstream(daily_value=11.0)
        params = {"question": "The forecast for Lisbon on 15 September 2026 called for 12 mm of rain. Did it verify?"}
        with RunningForecastServer(make_service(upstream)) as address:
            status, body, _ = get(address, params)
        self.assertEqual(status, 200)
        self.assertEqual(body["verdict"], "verified")

    def test_place_and_date_alone_get_the_recorded_day(self):
        """The Intent's request is only location and date; the answer carries its scored fields."""
        upstream = FakeUpstream(daily_value=3.4)
        with RunningForecastServer(make_service(upstream)) as address:
            status, body, _ = get(address, {"location": "Lisbon", "date": "2026-09-15"})
            again, replay, _ = get(address, {"location": "Lisbon", "date": "2026-09-15"})
        self.assertEqual(status, 200)
        self.assertEqual(
            body,
            {
                "content": "Open-Meteo's historical weather model data estimates a high of 3.4°C, a low of 3.4°C "
                "and 3.4 mm of precipitation for Lisbon, Portugal on 15 September 2026 (slight rain).",
                "location": "Lisbon, Portugal",
                "date": "2026-09-15",
                "temp_max_c": 3.4,
                "temp_min_c": 3.4,
                "precipitation_mm": 3.4,
                "condition": "slight rain",
                "verdict": "no_forecast_supplied",
            },
        )
        self.assertEqual((again, replay), (200, body))
        archive = [u for u in upstream.urls if "archive-api" in u][0]
        self.assertIn("daily=temperature_2m_max%2Ctemperature_2m_min%2Cprecipitation_sum%2Cweather_code", archive)

    def test_a_coming_day_is_answered_from_the_forecast_and_labelled(self):
        upstream = FakeUpstream(daily_value=2.5)
        with RunningForecastServer(make_service(upstream)) as address:
            status, body, _ = get(address, {"location": "Lisbon", "date": "2026-09-30"})
        self.assertEqual(status, 200)
        self.assertEqual(
            body,
            {
                "content": "Open-Meteo's weather forecast estimates a high of 2.5°C, a low of 2.5°C and 2.5 mm of "
                "precipitation for Lisbon, Portugal on 30 September 2026 (slight rain). "
                "This is a forecast: the day has not been recorded yet.",
                "location": "Lisbon, Portugal",
                "date": "2026-09-30",
                "temp_max_c": 2.5,
                "temp_min_c": 2.5,
                "precipitation_mm": 2.5,
                "condition": "slight rain",
                "verdict": "forecast_not_yet_recorded",
            },
        )
        self.assertEqual(upstream.count("archive-api"), 0)
        self.assertEqual(upstream.count("api.open-meteo"), 1)

    def test_today_is_answered_even_before_it_ends_at_the_place(self):
        # 12:00 UTC: today is unfinished everywhere; the archive path would refuse it, the forecast answers it.
        with RunningForecastServer(make_service(FakeUpstream())) as address:
            status, body, _ = get(address, {"location": "Lisbon"})
        self.assertEqual((status, body["date"], body["verdict"]), (200, "2026-09-28", "forecast_not_yet_recorded"))

    def test_a_forecast_receipt_names_the_forecast_and_is_never_replayed_as_the_record(self):
        upstream = FakeUpstream(daily_value=2.5)
        with tempfile.TemporaryDirectory() as tmp:
            store = SqliteReceiptStore(Path(tmp) / "receipts.sqlite3")
            with RunningForecastServer(make_service(upstream, receipt_store=store)) as address:
                _, early, _ = get(address, {"location": "Lisbon", "date": "2026-09-29"})
                get(address, {"location": "Lisbon", "date": "2026-09-29"})  # same day: replayed
            self.assertEqual(upstream.count("api.open-meteo"), 1)
            later_upstream = FakeUpstream(daily_value=7.0)
            later = make_service(later_upstream, receipt_store=store, now=FIXED_NOW + timedelta(days=3))
            with RunningForecastServer(later) as address:
                status, recorded, _ = get(address, {"location": "Lisbon", "date": "2026-09-29"})
        self.assertEqual(early["verdict"], "forecast_not_yet_recorded")
        self.assertEqual((status, recorded["verdict"], recorded["precipitation_mm"]), (200, "no_forecast_supplied", 7.0))
        self.assertEqual(later_upstream.count("archive-api"), 1)

    def test_recorded_day_refuses_a_missing_value(self):
        upstream = FakeUpstream(daily_value=None)
        with RunningForecastServer(make_service(upstream)) as address:
            status, body, _ = get(address, {"location": "Lisbon", "date": "2026-09-15"})
        self.assertEqual((status, body["code"]), (422, "no_archive_value"))

    def test_bad_requests_are_400_with_a_code(self):
        cases = [
            ({**CLAIM, "provider": "open_meteo"}, "invalid_request"),  # not a verify parameter
            ({"date": "2026-09-15", "variable": "precipitation"}, "location_required"),
            ({**CLAIM, "date": "15/09/2026"}, "invalid_date"),
            ({**CLAIM, "date": ""}, "invalid_request"),  # empty parameter
            ({**{k: v for k, v in CLAIM.items() if k != "date"}, "start": "2026-08-01", "end": "2026-09-15"},
             "window_too_long"),
            ({**CLAIM, "forecast_value": "lots"}, "invalid_number"),
            ({**CLAIM, "unit": "F"}, "unit_incompatible"),
        ]
        with RunningForecastServer(make_service(FakeUpstream())) as address:
            for params, code in cases:
                with self.subTest(params=params):
                    status, body, headers = get(address, params)
                    self.assertEqual((status, body["code"]), (400, code))
                    self.assertIn("error", body)
                    self.assertNotIn("retry-after", headers)

    def test_unfinished_window_says_when_to_retry(self):
        with RunningForecastServer(make_service(FakeUpstream())) as address:
            status, body, headers = get(address, {**CLAIM, "date": "2026-09-29"})
        self.assertEqual((status, body["code"]), (422, "window_not_finished"))
        self.assertEqual(body["retry_after"], 2 * 86_400)
        self.assertEqual(headers["retry-after"], str(2 * 86_400))

    def test_window_unfinished_at_the_place_is_refused(self):
        # 00:30 UTC on 28 September is still 19:30 on the 27th in Chicago (UTC-5),
        # and the archive would fill the rest of the 27th from forecast hours.
        just_after_utc_midnight = datetime(2026, 9, 28, 0, 30, tzinfo=timezone.utc)
        upstream = FakeUpstream(utc_offset_seconds=-5 * 3600)
        service = make_service(upstream, now=just_after_utc_midnight)
        with RunningForecastServer(service) as address:
            status, body, headers = get(address, {**CLAIM, "date": "2026-09-27"})
        self.assertEqual((status, body["code"]), (422, "window_not_finished"))
        self.assertEqual(body["retry_after"], 4 * 3600 + 30 * 60)  # local midnight is 05:00 UTC
        self.assertEqual(headers["retry-after"], str(4 * 3600 + 30 * 60))

    def test_window_finished_at_the_place_is_answered(self):
        just_after_utc_midnight = datetime(2026, 9, 28, 0, 30, tzinfo=timezone.utc)
        service = make_service(FakeUpstream(utc_offset_seconds=3 * 3600), now=just_after_utc_midnight)
        with RunningForecastServer(service) as address:
            status, body, _ = get(address, {**CLAIM, "date": "2026-09-27"})
        self.assertEqual((status, body["verdict"]), (200, "not_verified"))

    def test_unknown_place_is_422(self):
        with RunningForecastServer(make_service(FakeUpstream(places=()))) as address:
            status, body, _ = get(address, CLAIM)
        self.assertEqual((status, body["code"]), (422, "place_not_found"))

    def test_unknown_place_logs_the_refused_name_only(self):
        with RunningForecastServer(make_service(FakeUpstream(places=()))) as address:
            with self.assertLogs("oathcast.service", level="WARNING") as captured:
                status, _, _ = get(address, {**CLAIM, "location": "Nowhere-" + "x" * 100})
        self.assertEqual(status, 422)
        records = [json.loads(line.split(":", 2)[2]) for line in captured.output if "forecast_request_refused" in line]
        self.assertEqual(records[0]["refused_place"], ("Nowhere-" + "x" * 100)[:80])

    def test_weather_station_label_retries_with_its_town(self):
        # Telegraph's probe, 2 Dec: a GHCN station label, not a place name.
        class NamedPlaces(FakeUpstream):
            def __call__(self, url):
                parsed = urlparse(url)
                if parsed.netloc.startswith("geocoding-api"):
                    name = parse_qs(parsed.query)["name"][0]
                    self.urls.append(url)
                    return {"results": self.places} if name.upper() == "BOISE" else {"generationtime_ms": 0.1}
                return super().__call__(url)

        upstream = NamedPlaces()
        with RunningForecastServer(make_service(upstream)) as address:
            status, body, _ = get(address, {**CLAIM, "location": "BOISE AIR TERMINAL (KBOI, GHCN USW00024131)"})
            self.assertEqual(status, 200, body)
            status, body, _ = get(address, {**CLAIM, "location": "Nowhere Field Airport (XXXX)"})
            self.assertEqual((status, body["code"]), (422, "place_not_found"))
            self.assertIn("Nowhere Field Airport (XXXX)", body["error"])  # the caller's own text, not the cleaned retry

    def test_station_place_name(self):
        from oathcast.verify import station_place_name

        self.assertEqual(station_place_name("BOISE AIR TERMINAL (KBOI, GHCN USW00024131)"), "BOISE")
        self.assertEqual(station_place_name("SEATTLE TACOMA INTL AP"), "SEATTLE TACOMA")
        self.assertEqual(station_place_name("Denver International Airport"), "Denver")
        self.assertIsNone(station_place_name("Lisbon"))
        self.assertIsNone(station_place_name("Lleida, Spain"))

    def test_weather_forecast_general_request_is_answered_for_today(self):
        # WEATHER_FORECAST_GENERAL sends location + window_hours (64173, 3 Dec).
        today_noon = datetime(2026, 9, 28, 12, 0, tzinfo=timezone.utc)
        with RunningForecastServer(make_service(FakeUpstream(), now=today_noon)) as address:
            status, body, _ = get(address, {"location": "Lisbon", "window_hours": "24"})
            self.assertEqual((status, body["verdict"], body["date"]), (200, "forecast_not_yet_recorded", "2026-09-28"), body)
            self.assertIn("temp_max_c", body)
            status, body, _ = get(address, {"location": "Lisbon", "window_hours": "72"})
            self.assertEqual((status, body["verdict"], body["date"], body["end_date"]),
                             (200, "forecast_not_yet_recorded", "2026-09-28", "2026-09-30"), body)
            self.assertIn("these days have not been recorded yet", body["content"])
            status, body, _ = get(address, {"location": "Lisbon", "window_hours": "241"})
            self.assertEqual((status, body["code"]), (400, "invalid_number"))
            status, body, _ = get(address, {"location": "Lisbon", "window_hours": "soon"})
            self.assertEqual((status, body["code"]), (400, "invalid_number"))

    def test_multi_day_fields_aggregate_across_the_window(self):
        from oathcast.verify import recorded_day_fields

        payload = {
            "daily_units": {"temperature_2m_max": "°C", "temperature_2m_min": "°C", "precipitation_sum": "mm", "weather_code": "wmo code"},
            "daily": {"time": ["2026-09-28", "2026-09-29", "2026-09-30"],
                      "temperature_2m_max": [21.0, 24.5, 19.0], "temperature_2m_min": [12.0, 9.5, 11.0],
                      "precipitation_sum": [0.0, 3.2, 1.1], "weather_code": [3, 61, 2]},
        }
        self.assertEqual(recorded_day_fields(payload),
                         {"temp_max_c": 24.5, "temp_min_c": 9.5, "precipitation_mm": 4.3, "condition": "slight rain"})
        payload["daily"]["precipitation_sum"][1] = None
        with self.assertRaises(Exception):
            recorded_day_fields(payload)

    def test_upstream_failure_is_502(self):
        with RunningForecastServer(make_service(FakeUpstream(fail=True))) as address:
            status, body, _ = get(address, CLAIM)
        self.assertEqual((status, body["error"], body["code"]), (502, "provider_unavailable", "provider_unavailable"))

    def test_archive_gap_is_refused_not_zeroed(self):
        with RunningForecastServer(make_service(FakeUpstream(daily_value=None))) as address:
            status, body, _ = get(address, CLAIM)
        self.assertEqual((status, body["code"], body["retry_after"]), (422, "no_archive_value", 86_400))
        self.assertIn("no value yet", body["error"])

    def test_authentication_applies(self):
        service = make_service(FakeUpstream(), require_auth=True)
        with RunningForecastServer(service) as address:
            unauthorized = get(address, CLAIM)
            authorized = get(address, CLAIM, headers=[("Authorization", "Bearer secret-token")])
        self.assertEqual(unauthorized[0], 401)
        self.assertEqual(authorized[0], 200)


if __name__ == "__main__":
    unittest.main()
