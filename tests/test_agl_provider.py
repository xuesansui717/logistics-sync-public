from __future__ import annotations

import json
import time
import unittest
from pathlib import Path

from logistics.config import PROVIDERS
from logistics.providers.agl import (
    AglProvider,
    _event_label,
    _fetch_bookings,
    _filter_bookings_by_age,
    _latest_milestone,
    _tracking_text,
    build_booking_rows,
    normalize_agl_row,
    parse_prefetched_data,
)


def _measurement(value: str, unit: str = "Box") -> dict[str, str]:
    return {"unit": unit, "value": value}


def _sample_prefetched() -> dict:
    return {
        "booking": {
            "data": {
                "booking": {
                    "bookingId": "AL0-TEST-BOOKING",
                    "submitTime": 1793172656157,
                    "eventCode": "EVENT_551",
                    "shipmentDetails": {
                        "transMode": "OCEAN",
                        "shipmentType": "LCL",
                        "speedMode": "PREMIUM",
                        "cargoReadyDate": 1793696400000,
                        "estimatedDeliveryDate": 1797004799500,
                    },
                    "stops": [
                        {"stopType": "POL", "stopId": "CNSZX"},
                        {"stopType": "FC", "stopId": "POC2"},
                        {"stopType": "DST_COUNTRY", "stopId": "US"},
                    ],
                }
            }
        },
        "shipTrack": {
            "data": {
                "shiptrack": {
                    "trackingNodeList": [
                        {
                            "event": {
                                "eventCode": "EVENT_500",
                                "eventDate": 1793103000000,
                            }
                        },
                        {
                            "event": {
                                "eventCode": "EVENT_509",
                                "eventDate": 1793103000000,
                            }
                        },
                        {
                            "event": {
                                "eventCode": "EVENT_516",
                                "eventDate": 1793593380000,
                            }
                        },
                    ]
                }
            }
        },
        "cargos": {
            "data": {
                "cargos": {
                    "providedCargoInfos": {
                        "providedCargoInfo": [
                            {
                                "fbaNo": "FBA19S7BR1WM",
                                "cargoAccountInfo": {
                                    "pieces": _measurement("47"),
                                    "weight": _measurement("716", "KG"),
                                    "volume": _measurement("4.000", "CBM"),
                                },
                            },
                            {
                                "fbaNo": "FBA19S7BR1WM",
                                "cargoAccountInfo": {
                                    "pieces": _measurement("47"),
                                    "weight": _measurement("716", "KG"),
                                    "volume": _measurement("4.000", "CBM"),
                                },
                            },
                            {
                                "fbaNo": "FBAOTHER2",
                                "cargoAccountInfo": {
                                    "pieces": _measurement("10"),
                                    "weight": _measurement("100", "KG"),
                                    "volume": _measurement("0.5", "CBM"),
                                },
                            },
                        ]
                    }
                }
            }
        },
        "promise": {
            "data": {
                "promise": {
                    "updatedEstimatedDeliveryDate": 1797004799500,
                }
            }
        },
    }


def _sample_booking() -> dict:
    return {
        "bookingId": "AL0-TEST-BOOKING",
        "submitTime": 1793172656157,
        "eventCode": "EVENT_551",
        "trackingDetails": {
            "eventCode": "EVENT_551",
            "eventDate": 1793593380000,
        },
    }


class BuildBookingRowsTests(unittest.TestCase):
    def test_expands_one_booking_into_one_row_per_fba(self) -> None:
        rows = build_booking_rows(_sample_booking(), _sample_prefetched())

        self.assertEqual(len(rows), 2)
        by_fba = {row["fba_no"]: row for row in rows}
        self.assertEqual(set(by_fba), {"FBA19S7BR1WM", "FBAOTHER2"})
        self.assertEqual(by_fba["FBA19S7BR1WM"]["booking_id"], "AL0-TEST-BOOKING")
        self.assertEqual(by_fba["FBA19S7BR1WM"]["raw_id"], "AL0-TEST-BOOKING:FBA19S7BR1WM")

    def test_uses_booking_id_as_tracking_number(self) -> None:
        rows = build_booking_rows(_sample_booking(), _sample_prefetched())
        self.assertTrue(all(row["booking_id"] == "AL0-TEST-BOOKING" for row in rows))
        normalized = normalize_agl_row(rows[0])
        self.assertEqual(
            normalized["carrier_tracking_no"],
            "AL0-TEST-BOOKING",
        )
        self.assertEqual(normalized["shipment_no"], "AL0-TEST-BOOKING")

    def test_does_not_sum_repeated_cargo_account_info(self) -> None:
        rows = build_booking_rows(_sample_booking(), _sample_prefetched())
        row = next(r for r in rows if r["fba_no"] == "FBA19S7BR1WM")
        self.assertEqual(row["pieces"], 47)
        self.assertEqual(row["actual_weight"], 716)
        self.assertEqual(row["volume_cbm"], 4.0)

    def test_uses_current_milestone_and_dates(self) -> None:
        row = build_booking_rows(_sample_booking(), _sample_prefetched())[0]
        self.assertEqual(row["status"], "已接收预订")
        self.assertEqual(
            row["latest_tracking"],
            "2026-11-02 12:23:00  已接收预订",
        )
        self.assertEqual(row["created_at"], "2026-10-28 15:30:56")
        self.assertEqual(row["received_at"], "2026-11-03 17:00:00")
        self.assertEqual(row["expected_arrival_at"], "2026-10-27")
        self.assertEqual(row["delivered_at"], "2026-11-02")

    def test_ocean_arrival_ignores_airport_event(self) -> None:
        prefetched = _sample_prefetched()
        prefetched["shipTrack"]["data"]["shiptrack"]["trackingNodeList"].append(
            {
                "event": {
                    "eventCode": "EVENT_561",
                    "eventDate": 1797004799500,
                }
            }
        )
        row = build_booking_rows(_sample_booking(), prefetched)[0]
        self.assertEqual(row["expected_arrival_at"], "2026-10-27")

    def test_airport_arrival_is_not_a_signature_event(self) -> None:
        self.assertEqual(_event_label("EVENT_561"), "已到达目的地机场")

    def test_maps_stops_to_warehouse_and_country(self) -> None:
        row = build_booking_rows(_sample_booking(), _sample_prefetched())[0]
        self.assertEqual(row["depot"], "CNSZX")
        self.assertEqual(row["warehouse_code"], "POC2")
        self.assertEqual(row["warehouse_name"], "Amazon POC2")
        self.assertEqual(row["country"], "US")
        self.assertEqual(row["service_channel"], "AGL 海运 拼箱 优先")

    def test_skips_booking_without_fba_details(self) -> None:
        prefetched = _sample_prefetched()
        prefetched["cargos"]["data"]["cargos"]["providedCargoInfos"][
            "providedCargoInfo"
        ] = []
        self.assertEqual(build_booking_rows(_sample_booking(), prefetched), [])

    def test_falls_back_to_event_code_when_tracking_details_missing(self) -> None:
        booking = _sample_booking()
        booking["trackingDetails"] = None
        booking["eventCode"] = "EVENT_552"
        row = build_booking_rows(booking, _sample_prefetched())[0]
        self.assertEqual(row["status"], "已订舱")


class ParsingTests(unittest.TestCase):
    def test_parses_prefetched_json_with_nested_braces_in_strings(self) -> None:
        payload = {
            "booking": {"data": {"booking": {"bookingId": "AL0-1"}}},
            "text": "brace } and { inside string",
        }
        html = (
            "<html><script>"
            "window.shipmentDetailPreFetchedData = "
            + json.dumps(payload)
            + ";</script></html>"
        )
        self.assertEqual(parse_prefetched_data(html), payload)

    def test_event_labels_and_tracking_text(self) -> None:
        self.assertEqual(_event_label("EVENT_509"), "已抵达卸货港")
        self.assertEqual(_event_label("EVENT_510"), "卸货港海关放行")
        self.assertEqual(_tracking_text("EVENT_509", 1793103000000), "2026-10-27 20:10:00  已抵达卸货港")
        self.assertEqual(_event_label("EVENT_UNKNOWN"), "EVENT_UNKNOWN")


class ProviderConfigTests(unittest.TestCase):
    def test_registered_as_client_side_provider(self) -> None:
        config = PROVIDERS["agl"]
        self.assertEqual(config.kind, "agl")
        provider = AglProvider(config)
        self.assertEqual(provider.storage_state_path().name, "agl_storage_state.json")

    def test_page_two_short_circuits_without_browser(self) -> None:
        provider = AglProvider(PROVIDERS["agl"])
        self.assertEqual(provider.list_shipments({"page": 2}), {"rows": []})

    def test_storage_state_falls_back_to_shared_path(self) -> None:
        provider = AglProvider(PROVIDERS["agl"])
        candidates = provider.storage_state_candidates()
        self.assertIn(
            Path("/opt/logistics-sync-db/shared/agl_storage_state.json"),
            candidates,
        )


class ListFilteringTests(unittest.TestCase):
    """AGL 列表不能再沿用页面首屏的 filters，否则整类终态订舱永远抓不到。"""

    class _FakeResponse:
        def __init__(self, payload: dict) -> None:
            self.payload = payload
            self.status = 200

        def json(self) -> dict:
            return self.payload

    class _FakeApi:
        def __init__(self, payloads: list[dict]) -> None:
            self.payloads = list(payloads)
            self.bodies: list[dict] = []

        def post(self, url, headers=None, data=None, timeout=None):
            self.bodies.append(json.loads(data))
            return ListFilteringTests._FakeResponse(self.payloads.pop(0))

    class _FakeContext:
        def __init__(self, payloads: list[dict]) -> None:
            self.request = ListFilteringTests._FakeApi(payloads)

    class _FakeRequest:
        url = "https://www.agl.amazon.com/api/get-bookings"
        post_data = json.dumps(
            {
                "filters": [
                    {
                        "type": "FILTER_EXPRESSION_EVENT_CODE",
                        "value": ["BOOKED", "DELIVERED"],
                    }
                ],
                "sortings": [{"column": "LSI_SUBMIT_TIME", "order": "DESC"}],
                "pagination": {"size": 10, "pageno": 1},
            }
        )

        def all_headers(self) -> dict[str, str]:
            return {":authority": "www.agl.amazon.com", "accept": "application/json"}

    def test_drops_inherited_filters_and_keeps_sortings(self) -> None:
        context = self._FakeContext(
            [{"totalCount": 1, "bookingsListPageResult": [{"bookingId": "AL0-1"}]}]
        )
        bookings = _fetch_bookings(context, self._FakeRequest(), timeout=30)
        self.assertEqual([b["bookingId"] for b in bookings], ["AL0-1"])
        body = context.request.bodies[0]
        self.assertEqual(body["filters"], [])
        self.assertEqual(
            body["sortings"], [{"column": "LSI_SUBMIT_TIME", "order": "DESC"}]
        )

    def test_pages_until_total_count(self) -> None:
        context = self._FakeContext(
            [
                {
                    "totalCount": 3,
                    "bookingsListPageResult": [
                        {"bookingId": "A"},
                        {"bookingId": "B"},
                    ],
                },
                {"totalCount": 3, "bookingsListPageResult": [{"bookingId": "C"}]},
            ]
        )
        bookings = _fetch_bookings(context, self._FakeRequest(), timeout=30)
        self.assertEqual([b["bookingId"] for b in bookings], ["A", "B", "C"])
        self.assertEqual(
            [body["pagination"]["pageno"] for body in context.request.bodies], [1, 2]
        )

    def test_age_filter_keeps_recent_and_undated_bookings(self) -> None:
        now_ms = int(time.time() * 1000)
        bookings = [
            {"bookingId": "recent", "submitTime": now_ms - 5 * 86400 * 1000},
            {"bookingId": "old", "submitTime": now_ms - 400 * 86400 * 1000},
            {"bookingId": "old-create", "createTime": now_ms - 400 * 86400 * 1000},
            {"bookingId": "undated"},
        ]
        kept = [b["bookingId"] for b in _filter_bookings_by_age(bookings, 120)]
        self.assertEqual(kept, ["recent", "undated"])

    def test_age_filter_disabled_when_days_not_positive(self) -> None:
        bookings = [{"bookingId": "old", "submitTime": 1}]
        self.assertEqual(_filter_bookings_by_age(bookings, 0), bookings)


class LatestMilestoneTests(unittest.TestCase):
    """D 列不能只照抄 AGL 的订单阶段，否则到了目的港就永远不推进。"""

    NOW = 1_795_000_000_000

    def _event(self, code: str, minutes: int, status: str = "ARBITRATED") -> dict:
        return {
            "code": code,
            "ts": self.NOW - minutes * 60_000,
            "status": status,
            "location": {"city": "USLAX"},
        }

    def test_prefers_newer_arbitrated_event_over_stale_stage(self) -> None:
        events = [
            self._event("EVENT_509", 3000),
            self._event("EVENT_510", 600),
        ]
        code, ts = _latest_milestone(
            events, "EVENT_509", self.NOW - 3000 * 60_000, now_ms=self.NOW
        )
        self.assertEqual(code, "EVENT_510")
        self.assertEqual(ts, self.NOW - 600 * 60_000)

    def test_ignores_unarbitrated_future_and_noise_events(self) -> None:
        events = [
            self._event("EVENT_509", 3000),
            self._event("EVENT_514", 60, status="UNARBITRATED"),  # 未仲裁
            self._event("EVENT_514", -1440, status="ARBITRATED"),  # 未来时间
            self._event("EVENT_308", 30),  # 柜状态噪音
        ]
        code, ts = _latest_milestone(
            events, "EVENT_509", self.NOW - 3000 * 60_000, now_ms=self.NOW
        )
        self.assertEqual(code, "EVENT_509")

    def test_ignores_codes_without_translation(self) -> None:
        events = [
            self._event("EVENT_509", 3000),
            self._event("EVENT_558", 60),  # 货代内部码，不该写进 D 列
        ]
        code, _ = _latest_milestone(
            events, "EVENT_509", self.NOW - 3000 * 60_000, now_ms=self.NOW
        )
        self.assertEqual(code, "EVENT_509")

    def test_falls_back_to_stage_when_events_are_older(self) -> None:
        events = [self._event("EVENT_501", 5000)]
        code, ts = _latest_milestone(
            events, "EVENT_509", self.NOW - 3000 * 60_000, now_ms=self.NOW
        )
        self.assertEqual(code, "EVENT_509")
        self.assertEqual(ts, self.NOW - 3000 * 60_000)

    def test_untranslated_stage_code_is_not_used(self) -> None:
        events = [self._event("EVENT_566", 4000)]
        code, ts = _latest_milestone(
            events, "EVENT_595", self.NOW - 100 * 60_000, now_ms=self.NOW
        )
        self.assertEqual(code, "EVENT_566")
        self.assertEqual(ts, self.NOW - 4000 * 60_000)

    def test_handles_missing_stage(self) -> None:
        events = [self._event("EVENT_553", 100)]
        code, _ = _latest_milestone(events, None, None, now_ms=self.NOW)
        self.assertEqual(code, "EVENT_553")


if __name__ == "__main__":
    unittest.main()
