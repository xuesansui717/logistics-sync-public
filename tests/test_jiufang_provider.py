from __future__ import annotations

import unittest
from typing import Any

from logistics.config import PROVIDERS
from logistics.providers.jiufang import JiufangProvider


def _row(**overrides: Any) -> dict[str, Any]:
    row = {
        "provider": "jiufang",
        "raw_id": "4423171",
        "shipment_no": "ZX2612CB66",
        "customer_no": "",
        "fba_no": "",
        "reference_no": "",
        "carrier_tracking_no": "",
        "latest_tracking": "",
        "delivered_at": "",
    }
    row.update(overrides)
    return row


class JiufangEnrichFbaFromBoxNoTest(unittest.TestCase):
    """2026-12-09：运单参考号为空时，箱号仍带 FBA，不能整票丢弃。"""

    def _provider(self, sub_rows: list[dict[str, Any]]) -> JiufangProvider:
        provider = JiufangProvider(PROVIDERS["jiufang"], token="token")

        def fake_post(path: str, body: dict[str, Any], *, auth: bool, query=None):
            if path == provider._SUB_WAYBILL_PATH:
                return {"code": 0, "data": sub_rows}
            if path == provider._WAYBILL_STATE_PATH:
                return {"code": 0, "data": []}
            return {
                "code": 0,
                "data": {
                    "waybill": {
                        "id": "4423171",
                        "waybillNo": "ZX2612CB66",
                        "referenceNo": "",
                        "statusName": "已出库",
                    }
                },
            }

        provider._post = fake_post  # type: ignore[method-assign]
        return provider

    def test_recovers_fba_from_box_numbers_when_reference_is_empty(self) -> None:
        provider = self._provider(
            [
                {"trackNumber": "386229793303", "boxNo": "FBA19ZPG1H91U000001"},
                {"trackNumber": "386229793314", "boxNo": "FBA19ZPG1H91U000002"},
                {"trackNumber": "386229793325", "boxNo": "FBA19ZPG1H91U000003"},
            ]
        )
        row = _row()

        provider.enrich_rows_with_tracking([row])

        self.assertEqual(row["fba_no"], "FBA19ZPG1H91")
        self.assertEqual(row["customer_no"], "FBA19ZPG1H91")
        self.assertEqual(row["reference_no"], "FBA19ZPG1H91")
        self.assertEqual(
            row["carrier_tracking_no"],
            "386229793303\n386229793314\n386229793325",
        )

    def test_does_not_overwrite_existing_reference_fba(self) -> None:
        provider = self._provider(
            [{"trackNumber": "386229793303", "boxNo": "FBA19ZPG1H91U000001"}]
        )
        row = _row(fba_no="FBA19ZNXGZ2K", customer_no="FBA19ZNXGZ2K", reference_no="FBA19ZNXGZ2K")

        provider.enrich_rows_with_tracking([row])

        self.assertEqual(row["fba_no"], "FBA19ZNXGZ2K")

    def test_does_not_guess_when_boxes_span_multiple_fbas(self) -> None:
        provider = self._provider(
            [
                {"trackNumber": "386229793303", "boxNo": "FBA19ZPG1H91U000001"},
                {"trackNumber": "386229793314", "boxNo": "FBA19ZNXGZ2KU000002"},
            ]
        )
        row = _row()

        provider.enrich_rows_with_tracking([row])

        self.assertEqual(row["fba_no"], "")


class JiufangNormalizeRowTest(unittest.TestCase):
    def test_prefers_reference_no_for_fba(self) -> None:
        provider = JiufangProvider(PROVIDERS["jiufang"], token="token")

        normalized = provider.normalize_row(
            {"id": 1, "waybillNo": "ZX1", "referenceNo": "FBA19ZNXGZ2K"}
        )

        self.assertEqual(normalized["fba_no"], "FBA19ZNXGZ2K")
        self.assertEqual(normalized["customer_no"], "FBA19ZNXGZ2K")


if __name__ == "__main__":
    unittest.main()
