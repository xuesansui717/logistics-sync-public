from __future__ import annotations

import unittest
from unittest.mock import Mock

from logistics.config import PROVIDERS
from logistics.providers.lfgjwl import (
    LfgjwlProvider,
    extract_detail_tracking_numbers,
)


class DetailTrackingNumberTests(unittest.TestCase):
    def test_extracts_current_outer_carrier_code_rows(self) -> None:
        detail = {
            "data": {
                "rows": [
                    {
                        "components": [
                            {
                                "data": {
                                    "table": {
                                        "dataSource": [
                                            {
                                                "outer_carrier_code": (
                                                    '<span>UPS<br>'
                                                    "1Z0E784C0400813726</span>"
                                                )
                                            },
                                            {
                                                "outer_carrier_code": (
                                                    '<span>UPS<br>'
                                                    "1Z0E784C0409262136</span>"
                                                )
                                            },
                                        ]
                                    }
                                }
                            }
                        ]
                    }
                ]
            }
        }

        self.assertEqual(
            extract_detail_tracking_numbers(detail),
            [
                "1Z0E784C0400813726",
                "1Z0E784C0409262136",
            ],
        )

    def test_keeps_support_for_legacy_tracknum_links(self) -> None:
        detail = {
            "data": {
                "html": (
                    '<a href="/track?tracknum=1Z0E784C0400813726">'
                    "first</a>"
                    '<a href="/track?tracknum=1Z0E784C0409262136">'
                    "second</a>"
                )
            }
        }

        self.assertEqual(
            extract_detail_tracking_numbers(detail),
            [
                "1Z0E784C0400813726",
                "1Z0E784C0409262136",
            ],
        )

    def test_enrich_replaces_list_value_with_all_detail_numbers(self) -> None:
        provider = LfgjwlProvider(PROVIDERS["angtai"], token="test-token")
        provider.get_shipment_detail = Mock(
            return_value={
                "data": {
                    "packages": [
                        {
                            "outer_carrier_code": (
                                "UPS<br>1Z0E784C0400813726"
                            )
                        },
                        {
                            "outer_carrier_code": (
                                "UPS<br>1Z0E784C0409262136"
                            )
                        },
                    ]
                }
            }
        )
        row = {
            "raw_id": "6a69592d1dfb8d2e1b2781c9",
            "carrier_tracking_no": "1Z0E784C0400813726",
        }

        provider.enrich_rows_with_tracking([row])

        self.assertEqual(
            row["carrier_tracking_no"],
            "1Z0E784C0400813726\n1Z0E784C0409262136",
        )

    def test_enrich_failure_marks_row_for_tracking_protection(self) -> None:
        provider = LfgjwlProvider(PROVIDERS["angtai"], token="test-token")
        provider.get_shipment_detail = Mock(side_effect=RuntimeError("boom"))
        row = {"raw_id": "raw-1", "carrier_tracking_no": "10003208"}

        provider.enrich_rows_with_tracking([row])

        self.assertTrue(row["_tracking_enrich_failed"])
        self.assertEqual(row["carrier_tracking_no"], "10003208")

    def test_enrich_success_does_not_mark_failed(self) -> None:
        provider = LfgjwlProvider(PROVIDERS["angtai"], token="test-token")
        provider.get_shipment_detail = Mock(
            return_value={
                "data": {
                    "packages": [
                        {"outer_carrier_code": "UPS<br>1Z0E784C0400813726"},
                    ]
                }
            }
        )
        row = {"raw_id": "raw-1", "carrier_tracking_no": "10003208"}

        provider.enrich_rows_with_tracking([row])

        self.assertNotIn("_tracking_enrich_failed", row)
        self.assertEqual(row["carrier_tracking_no"], "1Z0E784C0400813726")


class NormalizeTrackingNumberTests(unittest.TestCase):
    def _normalize(self, outer_carrier: str) -> dict[str, str]:
        provider = LfgjwlProvider(PROVIDERS["angtai"], token="test-token")
        return provider.normalize_row(
            {
                "id": "raw-1",
                "shipment_number": "10003208",
                "shipment_id": "<div>FBA19V054NYW</div>",
                "outer_carrier": outer_carrier,
                "last_tracking": "2026/10/30 11:50:13 已报关放行",
            }
        )

    def test_uses_system_number_when_carrier_tracking_missing(self) -> None:
        for outer_carrier in ("--", "", "<span><br></span>"):
            with self.subTest(outer_carrier=outer_carrier):
                normalized = self._normalize(outer_carrier)
                self.assertEqual(normalized["carrier_tracking_no"], "10003208")

    def test_prefers_real_carrier_tracking_over_system_number(self) -> None:
        normalized = self._normalize(
            "<span>UPS<br>1Z0E784C0400813726</span>"
        )
        self.assertEqual(
            normalized["carrier_tracking_no"],
            "1Z0E784C0400813726",
        )

    def test_detail_tracking_replaces_system_number_fallback(self) -> None:
        provider = LfgjwlProvider(PROVIDERS["angtai"], token="test-token")
        provider.get_shipment_detail = Mock(
            return_value={
                "data": {
                    "packages": [
                        {
                            "outer_carrier_code": (
                                "UPS<br>1Z0E784C0400813726"
                            )
                        },
                    ]
                }
            }
        )
        row = {
            "raw_id": "raw-1",
            "carrier_tracking_no": "10003208",
        }

        provider.enrich_rows_with_tracking([row])

        self.assertEqual(
            row["carrier_tracking_no"],
            "1Z0E784C0400813726",
        )


if __name__ == "__main__":
    unittest.main()
