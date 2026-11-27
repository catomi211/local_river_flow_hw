import unittest
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from usgs_data import (
    HUC_PREFIX,
    USGSRateLimitError,
    USGSRequestQueue,
    build_recent_gages,
    build_request_urls,
)


NOW = datetime(2026, 11, 27, 20, tzinfo=timezone.utc)


def inventory_feature(
    site_id: str,
    *,
    huc: str = "16010201",
    agency: str = "USGS",
    site_type: str = "ST",
) -> dict:
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [-111.5, 41.7]},
        "properties": {
            "id": site_id,
            "agency_code": agency,
            "site_type_code": site_type,
            "hydrologic_unit_code": huc,
            "monitoring_location_number": site_id.removeprefix("USGS-"),
            "monitoring_location_name": f"Test site {site_id}",
        },
    }


def reading_feature(
    site_id: str,
    time: datetime,
    value: str,
    *,
    qualifier: list[str] | None = None,
    approval_status: str = "Approved",
) -> dict:
    return {
        "type": "Feature",
        "geometry": None,
        "properties": {
            "monitoring_location_id": site_id,
            "parameter_code": "00060",
            "time": time.isoformat(),
            "value": value,
            "unit_of_measure": "ft3/s",
            "approval_status": approval_status,
            "qualifier": qualifier,
        },
    }


class USGSDataTests(unittest.TestCase):
    def test_recent_gages_require_basin_match_and_valid_recent_readings(self) -> None:
        inventory = [
            inventory_feature("USGS-valid"),
            inventory_feature("USGS-outside", huc="16020101"),
            inventory_feature("USGS-other-type", site_type="GW"),
            inventory_feature("USGS-other-agency", agency="OTHER"),
        ]
        readings = [
            reading_feature(
                "USGS-valid",
                NOW - timedelta(hours=168),
                "0",
                qualifier=["Ice affected"],
                approval_status="Provisional",
            ),
            reading_feature("USGS-valid", NOW - timedelta(hours=168, seconds=1), "8"),
            reading_feature("USGS-outside", NOW, "12"),
            reading_feature("USGS-other-type", NOW, "4"),
            reading_feature("USGS-other-agency", NOW, "5"),
            reading_feature("USGS-valid", NOW + timedelta(seconds=1), "7"),
            reading_feature("USGS-valid", NOW, "not numeric"),
        ]

        gages = build_recent_gages(inventory, readings, now=NOW)

        self.assertEqual(len(gages), 1)
        self.assertEqual(gages[0].site_number, "valid")
        self.assertEqual(gages[0].value, 0)
        self.assertEqual(gages[0].approval_status, "Provisional")
        self.assertEqual(gages[0].qualifier, "Ice affected")
        self.assertEqual(gages[0].quality_label, "Provisional; Ice affected")
        self.assertEqual((gages[0].latitude, gages[0].longitude), (41.7, -111.5))

    def test_request_urls_include_required_usgs_filters(self) -> None:
        inventory, readings, boundary = build_request_urls()
        inventory_query = parse_qs(urlsplit(inventory).query)
        readings_query = parse_qs(urlsplit(readings).query)
        boundary_query = parse_qs(urlsplit(boundary).query)

        self.assertEqual(inventory_query["hydrologic_unit_code"], [HUC_PREFIX])
        self.assertEqual(inventory_query["site_type_code"], ["ST"])
        self.assertEqual(readings_query["parameter_code"], ["00060"])
        self.assertEqual(readings_query["hydrologic_unit_code"], [HUC_PREFIX])
        self.assertEqual(boundary_query["huc4"], [HUC_PREFIX])

    def test_api_key_is_sent_only_to_water_data_host(self) -> None:
        requests = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b'{"ok": true}'

        def opener(request, timeout):
            requests.append(request)
            return Response()

        request_queue = USGSRequestQueue(
            api_key=" test-key ",
            minimum_interval=0,
            opener=opener,
        )
        try:
            request_queue.fetch_json(
                "https://api.waterdata.usgs.gov/ogcapi/v1/test"
            )
            request_queue.fetch_json("https://api.water.usgs.gov/fabric/test")
        finally:
            request_queue.shutdown()

        self.assertEqual(requests[0].get_header("X-api-key"), "test-key")
        self.assertIsNone(requests[1].get_header("X-api-key"))

    def test_retry_after_is_honored_and_wait_budget_is_enforced(self) -> None:
        attempts = []
        waits = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b'{"ok": true}'

        def opener(request, timeout):
            attempts.append(request)
            if len(attempts) == 1:
                raise HTTPError(
                    request.full_url, 429, "Too Many Requests", {"Retry-After": "3"}, None
                )
            return Response()

        request_queue = USGSRequestQueue(
            minimum_interval=0,
            opener=opener,
            sleeper=waits.append,
            retry_wait_budget=2,
        )
        try:
            with self.assertRaises(USGSRateLimitError):
                request_queue.fetch_json("https://api.waterdata.usgs.gov/ogcapi/v1/test")
        finally:
            request_queue.shutdown()

        self.assertEqual(len(attempts), 1)
        self.assertEqual(waits, [])


if __name__ == "__main__":
    unittest.main()
