from __future__ import annotations

import unittest
import urllib.parse
from unittest.mock import Mock, patch

from logistics.config import PROVIDERS
from logistics.errors import LogisticsApiError
from logistics.providers.zebra import (
    ZebraProvider,
    parse_unit_details,
)


def _east_panel_xml(content: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?><partial-response>'
        f'<changes><update id="eastPanel"><![CDATA[{content}]]></update>'
        '<update id="j_id__v_0:javax.faces.ViewState:1"><![CDATA[vs-2]]></update>'
        '</changes></partial-response>'
    )


def _unit_panel_html(customer_no: str, rows: list[tuple[str, str]]) -> str:
    headers = (
        "<tr>"
        + "".join(
            f"<th>{name}</th>"
            for name in [
                "",
                "Serial number",
                "Net weight",
                "Actual weight",
                "Length",
                "Width",
                "Height",
                "Perimeter",
                "Volume weight",
                "Convert to volume weight",
                "Cubic Meters",
                "Billing Weight",
                "Single piece transfer order number",
                "Tracking number created by system",
                "Unit inbound reference Number",
                "Box Nos",
            ]
        )
        + "</tr>"
    )
    body = "".join(
        "<tr>"
        + "".join(
            f"<td>{cell}</td>"
            for cell in [
                "",
                str(i + 1),
                "10.0",
                "10.0",
                "1",
                "1",
                "1",
                "4",
                "1",
                "1",
                "0.1",
                "10",
                real_no,
                system_no,
                customer_no,
                f"{customer_no}U{i + 1:06d}",
            ]
        )
        + "</tr>"
        for i, (real_no, system_no) in enumerate(rows)
    )
    summary = (
        "<table><tr><td>"
        '<label>Customer order number：</label>'
        f"{customer_no}</td></tr></table>"
    )
    return f'<div id="eastPanel"><table>{headers}{body}</table>{summary}</div>'


class ZebraEnrichFailureTests(unittest.TestCase):
    def test_failed_detail_marks_row_for_existing_value_protection(self) -> None:
        provider = ZebraProvider(PROVIDERS["zebra"], token="test-token")
        provider.get_full_detail = Mock(
            side_effect=[
                RuntimeError("temporary failure"),
                RuntimeError("still unavailable"),
            ]
        )
        provider._refresh_vs = Mock()
        row = {
            "raw_id": "row-1",
            "fba_no": "FBA19TEST001",
            "latest_tracking": "已签收",
            "carrier_tracking_no": "",
        }

        with patch("builtins.print"):
            provider.enrich_rows_with_tracking([row])

        self.assertTrue(row["_tracking_enrich_failed"])
        self.assertEqual(
            row["_tracking_enrich_error"],
            "RuntimeError: still unavailable",
        )
        self.assertEqual(provider.get_full_detail.call_count, 2)
        provider._refresh_vs.assert_called_once_with()

    def test_successful_retry_does_not_mark_row_failed(self) -> None:
        provider = ZebraProvider(PROVIDERS["zebra"], token="test-token")
        provider.get_full_detail = Mock(
            side_effect=[
                RuntimeError("expired"),
                {
                    "entries": [("2026/07/30 10:00:00", "已签收")],
                    "piece_tracking_nos": ["TRACK-1"],
                },
            ]
        )
        provider._refresh_vs = Mock()
        row = {
            "raw_id": "row-1",
            "fba_no": "FBA19TEST001",
            "latest_tracking": "已签收",
            "carrier_tracking_no": "",
        }

        with patch("builtins.print"):
            provider.enrich_rows_with_tracking([row])

        self.assertNotIn("_tracking_enrich_failed", row)
        self.assertEqual(
            row["latest_tracking"],
            "2026/07/30 10:00:00  已签收",
        )
        self.assertEqual(row["carrier_tracking_no"], "TRACK-1")

    def test_pending_delivery_schedule_does_not_precede_real_receipt(self) -> None:
        provider = ZebraProvider(PROVIDERS["zebra"], token="test-token")
        provider.get_full_detail = Mock(
            return_value={
                "entries": [
                    ("2026/08/10 12:00:00", "收件人已确认收到此货件。"),
                    (
                        "2026/07/31 09:00:00",
                        "您的包裹在运输途中。我们正在更新计划，"
                        "以安排您的递送日程。",
                    ),
                ],
                "piece_tracking_nos": ["TRACK-1"],
            }
        )
        row = {
            "raw_id": "row-1",
            "fba_no": "FBA19HRBM64S",
            "latest_tracking": "运输中",
            "carrier_tracking_no": "",
            "delivered_at": "",
        }

        with patch("builtins.print"):
            provider.enrich_rows_with_tracking([row])

        self.assertEqual(row["delivered_at"], "2026/08/10 12:00:00")


class ZebraUnitDetailsTests(unittest.TestCase):
    def test_parse_uses_real_piece_tracking_numbers(self) -> None:
        xml = _east_panel_xml(
            _unit_panel_html(
                "FBA19TEST001",
                [
                    ("1ZREAL0001", "2130000001"),
                    ("1ZREAL0002", "2130000003"),
                ],
            )
        )
        detail = parse_unit_details(xml)
        self.assertEqual(detail["customer_no"], "FBA19TEST001")
        self.assertEqual(detail["piece_tracking_nos"], ["1ZREAL0001", "1ZREAL0002"])

    def test_parse_falls_back_to_system_numbers_when_real_empty(self) -> None:
        xml = _east_panel_xml(
            _unit_panel_html(
                "FBA1B12X1TRB",
                [
                    ("", "2132800178506260481"),
                    ("", "2132800178506260483"),
                ],
            )
        )
        detail = parse_unit_details(xml)
        self.assertEqual(detail["customer_no"], "FBA1B12X1TRB")
        self.assertEqual(
            detail["piece_tracking_nos"],
            ["2132800178506260481", "2132800178506260483"],
        )


class ZebraRowSelectionTests(unittest.TestCase):
    def test_row_select_body_carries_hidden_selection_value(self) -> None:
        provider = ZebraProvider(PROVIDERS["zebra"], token="test-token")
        body = provider._row_select_body("ROW-123")
        self.assertEqual(body["centerForm:centerTable_selection"], "ROW-123")
        self.assertEqual(
            body["centerForm:centerTable_instantSelectedRowKey"],
            "ROW-123",
        )
        self.assertNotIn("centerForm:centerTable_selectedRowKeys", body)
        self.assertNotIn("javax.faces.partial.render", body)

    def test_get_full_detail_rejects_mismatched_customer_no(self) -> None:
        provider = ZebraProvider(PROVIDERS["zebra"], token="test-token")
        provider._view_state = "vs-1"
        provider._ajax_headers = {"X-Test": "1"}
        unit_xml = _east_panel_xml(
            _unit_panel_html("FBA1B0GVP1T3", [("1ZREAL0001", "2130000001")])
        )
        provider.http.open_with_retries = Mock(
            side_effect=[
                b"<partial-response></partial-response>",
                unit_xml.encode("utf-8"),
            ]
        )
        with self.assertRaisesRegex(LogisticsApiError, "行不匹配"):
            provider.get_full_detail(
                "ROW-1",
                expected_customer_no="FBA1B06WG9RP",
            )
        first_payload = provider.http.open_with_retries.call_args_list[0].args[2]
        params = urllib.parse.parse_qs(first_payload.decode("utf-8"))
        self.assertEqual(params["centerForm:centerTable_selection"], ["ROW-1"])

    def test_get_full_detail_returns_verified_piece_and_trajectory(self) -> None:
        provider = ZebraProvider(PROVIDERS["zebra"], token="test-token")
        provider._view_state = "vs-1"
        provider._ajax_headers = {"X-Test": "1"}
        unit_xml = _east_panel_xml(
            _unit_panel_html(
                "FBA1B0GVP1T3",
                [("1ZREAL0001", "2130000001"), ("1ZREAL0002", "2130000003")],
            )
        )
        traj_xml = _east_panel_xml(
            "<div id=\"tracks\"><table><tr><td></td><td>1</td>"
            "<td>2026-12-15 20:46:29</td><td>抵达设施</td></tr></table>"
            "<div id=\"files\"></div></div>"
        )
        provider.http.open_with_retries = Mock(
            side_effect=[
                b"<partial-response></partial-response>",
                unit_xml.encode("utf-8"),
                b"<partial-response></partial-response>",
                traj_xml.encode("utf-8"),
            ]
        )
        detail = provider.get_full_detail(
            "ROW-1",
            expected_customer_no="FBA1B0GVP1T3",
        )
        self.assertEqual(detail["customer_no"], "FBA1B0GVP1T3")
        self.assertEqual(detail["piece_tracking_nos"], ["1ZREAL0001", "1ZREAL0002"])
        self.assertEqual(
            detail["entries"],
            [("2026/12/15 20:46:29", "抵达设施")],
        )

    def test_enrich_marks_row_failed_on_row_mismatch(self) -> None:
        provider = ZebraProvider(PROVIDERS["zebra"], token="test-token")
        provider.get_full_detail = Mock(
            side_effect=[
                LogisticsApiError("斑马详情行不匹配: 期望 FBA19TEST001, 实际 FBA19OTHER"),
                LogisticsApiError("斑马详情行不匹配: 期望 FBA19TEST001, 实际 FBA19OTHER"),
            ]
        )
        provider._refresh_vs = Mock()
        row = {
            "raw_id": "row-1",
            "fba_no": "FBA19TEST001",
            "customer_no": "FBA19TEST001",
            "latest_tracking": "2026/12/14 20:00:00  旧轨迹",
            "carrier_tracking_no": "1ZOLD",
        }
        with patch("builtins.print"):
            provider.enrich_rows_with_tracking([row])
        self.assertTrue(row["_tracking_enrich_failed"])
        self.assertEqual(row["latest_tracking"], "2026/12/14 20:00:00  旧轨迹")
        self.assertEqual(row["carrier_tracking_no"], "1ZOLD")


if __name__ == "__main__":
    unittest.main()
