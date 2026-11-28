import unittest
from datetime import date, datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from usgs_data import (
    HUC_PREFIX,
    USGSRateLimitError,
    USGSRequestQueue,
    build_daily_mean_url,
    build_recent_gages,
    build_request_urls,
    parse_daily_means,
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


def daily_feature(
    time: str,
    value: str,
    *,
    parameter_code: str = "00060",
    statistic_id: str = "00003",
    approval_status: str = "Approved",
    qualifier: list[str] | None = None,
) -> dict:
    return {
        "type": "Feature",
        "properties": {
            "time": time,
            "value": value,
            "parameter_code": parameter_code,
            "statistic_id": statistic_id,
            "unit_of_measure": "ft^3/s",
            "approval_status": approval_status,
            "qualifier": qualifier,
        },
    }


class USGSDataTests(unittest.TestCase):
    def test_gage_names_provide_river_groups_when_usgs_metadata_omits_them(self) -> None:
        bear = inventory_feature("USGS-bear")
        bear["properties"]["monitoring_location_name"] = "BEAR RIVER AT PESCADERO ID"
        fork = inventory_feature("USGS-fork")
        fork["properties"]["monitoring_location_name"] = "BLACKSMITH F AB UPPER DAM NR HYRUM UT"
        logan = inventory_feature("USGS-logan")
        logan["properties"]["monitoring_location_name"] = "COM F LOGAN R AB ST D NR LOGAN UT"
        gages = build_recent_gages(
            [bear, fork, logan],
            [reading_feature(site, NOW, "1") for site in
             ("USGS-bear", "USGS-fork", "USGS-logan")],
            now=NOW,
        )
        groups = {gage.site_number: gage.river_name for gage in gages}
        self.assertEqual(groups, {
            "bear": "Bear River",
            "fork": "Blacksmith Fork",
            "logan": "Logan River",
        })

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

    def test_daily_mean_url_requests_five_years_of_discharge_means(self) -> None:
        url = build_daily_mean_url("10068500")
        query = parse_qs(urlsplit(url).query)

        self.assertEqual(urlsplit(url).path, "/ogcapi/v1/collections/daily/items")
        self.assertEqual(query["monitoring_location_id"], ["USGS-10068500"])
        self.assertEqual(query["parameter_code"], ["00060"])
        self.assertEqual(query["statistic_id"], ["00003"])
        self.assertEqual(query["time"], ["P5Y"])
        self.assertEqual(
            parse_qs(urlsplit(build_daily_mean_url("USGS-10068500")).query)[
                "monitoring_location_id"
            ],
            ["USGS-10068500"],
        )

    def test_daily_mean_parser_filters_bad_values_and_sorts_dates(self) -> None:
        features = [
            daily_feature(
                "2026-03-02",
                "12.5",
                approval_status="Provisional",
                qualifier=["ESTIMATED"],
            ),
            daily_feature("2026-03-01", "0"),
            daily_feature("2026-03-03", "NaN"),
            daily_feature("2026-03-04", "5", statistic_id="00001"),
            daily_feature("not-a-date", "4"),
        ]

        daily_means = parse_daily_means(features)

        self.assertEqual(
            [record.observed_on for record in daily_means],
            [date(2026, 3, 1), date(2026, 3, 2)],
        )
        self.assertEqual(daily_means[0].value, 0)
        self.assertEqual(daily_means[1].value, 12.5)
        self.assertEqual(daily_means[1].approval_status, "Provisional")
        self.assertEqual(daily_means[1].qualifier, "ESTIMATED")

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
