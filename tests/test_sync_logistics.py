from __future__ import annotations

import unittest
from unittest.mock import call, patch

import sync_logistics_to_feishu as sync


class SheetReadingTests(unittest.TestCase):
    def test_record_values_write_date_columns_as_serial_numbers(self) -> None:
        values = sync._record_values({
            "FBA单号": "FBA19ZZ9999",
            "发货时间": "2026/08/25",
            "到港时间": "2026-09-01",
            "签收时间": "",
        })

        self.assertEqual(values[1], 46259)
        self.assertEqual(values[6], 46266)
        self.assertEqual(values[7], "")

    def test_unparseable_date_is_preserved_for_visibility(self) -> None:
        self.assertEqual(sync._sheet_value("到港时间", "待定"), "待定")

    def test_write_values_uses_raw_input_mode(self) -> None:
        with patch.object(sync, "_feishu_write") as write:
            sync._write_values("B2:B2", [["2026/08/25"]])

        self.assertEqual(
            write.call_args.kwargs["params"],
            {"valueInputOption": "RAW"},
        )

    def test_batch_write_uses_raw_input_mode(self) -> None:
        with patch.object(sync, "_feishu_write") as write:
            sync._batch_write([("B2:B2", [["2026/08/25"]])])

        self.assertEqual(
            write.call_args.kwargs["params"],
            {"valueInputOption": "RAW"},
        )
        self.assertEqual(
            write.call_args.args[2]["valueRanges"][0]["values"],
            [[46259]],
        )

    def test_date_column_formats_are_reapplied_without_changing_values(self) -> None:
        with patch.object(sync, "_feishu_write") as write:
            sync._ensure_date_column_formats(7114)

        self.assertEqual(write.call_count, 6)
        ranges = [call_args.args[2]["appendStyle"]["range"] for call_args in write.call_args_list]
        self.assertEqual(ranges, [
            f"{sync.SHEET_ID}!B2:B4001",
            f"{sync.SHEET_ID}!B4002:B7114",
            f"{sync.SHEET_ID}!G2:G4001",
            f"{sync.SHEET_ID}!G4002:G7114",
            f"{sync.SHEET_ID}!H2:H4001",
            f"{sync.SHEET_ID}!H4002:H7114",
        ])
        for call_args in write.call_args_list:
            self.assertEqual(call_args.args[0], "PUT")
            self.assertEqual(
                call_args.args[2]["appendStyle"]["style"]["formatter"],
                "yyyy/MM/dd",
            )

    def test_date_column_formats_ignore_empty_grid_rows(self) -> None:
        with patch.object(sync, "_feishu_write") as write:
            sync._ensure_date_column_formats(4752)

        ranges = [call_args.args[2]["appendStyle"]["range"] for call_args in write.call_args_list]
        self.assertEqual(ranges[-1], f"{sync.SHEET_ID}!H4002:H4752")
        self.assertFalse(any("7114" in cell_range for cell_range in ranges))

    def test_http_boundary_normalizes_dates_in_wide_ranges(self) -> None:
        row = ["FBA19ZZ9999", "2026/08/25", "", "", "", "", "2026/09/01", "2026/09/02", "", ""]

        normalized = sync._normalize_date_value_ranges([("A2:J2", [row])])

        values = normalized[0][1][0]
        self.assertEqual(values[1], 46259)
        self.assertEqual(values[6], 46266)
        self.assertEqual(values[7], 46267)

    def test_existing_records_continue_after_empty_first_chunk(self) -> None:
        with patch.object(sync, "_sheet_row_count", return_value=5002), \
                patch.object(
                    sync,
                    "_read_values",
                    side_effect=[[], [["FBA19ZZ9999"]]],
                ) as read_values:
            records = sync.get_existing_records()

        self.assertEqual(records, {"FBA19ZZ9999": 5002})
        self.assertEqual(
            read_values.call_args_list,
            [call("A2:A5001"), call("A5002:A5002")],
        )

    def test_existing_records_can_collect_remarks(self) -> None:
        remarks: dict[str, str] = {}
        with patch.object(sync, "_sheet_row_count", return_value=2), \
                patch.object(
                    sync,
                    "_read_values",
                    return_value=[["FBA19ZZ9999"] + [""] * 8 + ["人工备注"]],
                ) as read_values:
            records = sync.get_existing_records(remarks=remarks)

        self.assertEqual(records, {"FBA19ZZ9999": 2})
        self.assertEqual(remarks, {"FBA19ZZ9999": "人工备注"})
        read_values.assert_called_once_with("A2:N2")

    def test_read_all_rows_preserves_real_row_number_across_chunks(self) -> None:
        with patch.object(sync, "_sheet_row_count", return_value=5002), \
                patch.object(
                    sync,
                    "_read_values",
                    side_effect=[[], [["FBA19YY8888", "2026/07/28"]]],
                ):
            rows = sync._read_all_rows()

        self.assertEqual(rows[0][0], 5002)
        self.assertEqual(rows[0][1][0], "FBA19YY8888")
        self.assertEqual(len(rows[0][1]), len(sync.COLUMNS) + 1)


class RowMergeTests(unittest.TestCase):
    def test_pending_delivery_wording_is_not_treated_as_delivered(self) -> None:
        row = {
            "latest_tracking": (
                "2026/08/08 10:12:44  "
                "预约美时8/10送仓，签收后回传POD"
            ),
        }

        self.assertEqual(sync._delivered_time(row), "")
        self.assertFalse(
            sync._is_confirmed_delivery_tracking("正在派送，等待签收")
        )
        self.assertTrue(
            sync._is_confirmed_delivery_tracking(
                "2026/08/11 22:05:46  已派送"
            )
        )

    def test_carrier_handoff_delivered_at_is_not_trusted(self) -> None:
        # 聆风在“交付 UPS/FEDEX”阶段回填了 delivered_time，但那只是交接
        # 时间，不是签收。当前轨迹明确是交接语义时不得采信该 delivered_at。
        row = {
            "provider": "lfgjwl",
            "latest_tracking": (
                "2026/06/17 11:23:18  已交付UPS/FEDEX 请留意官网更新信息"
            ),
            "delivered_at": "2026/06/17 10:26:00",
        }

        self.assertEqual(sync._delivered_time(row), "")
        self.assertFalse(sync._row_has_explicit_delivery(row))

    def test_carrier_handoff_in_transit_is_not_delivered(self) -> None:
        row = {
            "provider": "angtai",
            "latest_tracking": (
                "2026/08/11 09:00:00  Your package is in transit."
            ),
            "delivered_at": "2026/08/10 00:00:00",
        }

        self.assertEqual(sync._delivered_time(row), "")

    def test_planned_delivery_delivered_at_is_not_trusted(self) -> None:
        # 斑马/长河在“预计/计划送仓”阶段也会带上一个日期，那是预计时间
        # 不是签收，货代回填的 delivered_at 不得采信。
        for provider, tracking, dat in (
            ("zebra", "2026/07/27 11:57:01  预计美时7/28送仓", "2026/07/27"),
            ("chhto", "2026/07/01 20:47:19  计划送仓时间2026-07-4", "2026/06/30"),
            ("lfgjwl", "2026/03/06 18:49:07 | 预计美时3-5送仓", "2026/03/10"),
        ):
            row = {
                "provider": provider,
                "latest_tracking": tracking,
                "delivered_at": dat,
            }
            self.assertEqual(sync._delivered_time(row), "", provider)
            self.assertFalse(sync._row_has_explicit_delivery(row), provider)

    def test_provider_delivered_with_pod_upload_is_still_trusted(self) -> None:
        # “POD已上传/上架齐”是真实签收后的动作，delivered_time 可信，不受
        # 交接闸影响，必须继续采信。
        row = {
            "provider": "lfgjwl",
            "latest_tracking": "2026/07/31 21:40:06  POD已上传",
            "delivered_at": "2026/07/31 21:40:06",
        }

        self.assertEqual(sync._delivered_time(row), "2026/07/31")
        self.assertTrue(sync._row_has_explicit_delivery(row))
        self.assertTrue(
            sync._is_confirmed_delivery_tracking(
                "2026/10/09 16:30:51  已回传POD，预约号10000000000"
            )
        )
        self.assertTrue(
            sync._is_confirmed_delivery_tracking(
                "2026/10/06 11:03:56  已上架"
            )
        )

    def test_actual_delivery_date_in_late_note_wins(self) -> None:
        row = {
            "latest_tracking": (
                "2026/08/08 23:23:10  实际6-30货物已签收"
            ),
        }

        self.assertEqual(sync._delivered_time(row), "2026/06/30")

    def test_receiver_acknowledgement_is_confirmed_delivery(self) -> None:
        row = {
            "latest_tracking": (
                "2026/08/10 12:00:00  收件人已确认收到此货件。"
            ),
        }

        self.assertEqual(sync._delivered_time(row), "2026/08/10")

    def test_false_terminal_cache_is_ignored(self) -> None:
        row = {
            "provider": "hengyuan",
            "raw_id": "73121",
            "fba_no": "FBA19J9BD4SJ",
            "latest_tracking": "2026/08/11 22:05:46  已派送",
            "carrier_tracking_no": "SHW260715244",
            "delivered_at": "",
        }

        applied = sync.apply_delivered_shipment_cache(
            [row],
            {
                ("hengyuan", "73121", "FBA19J9BD4SJ"): {
                    "latest_tracking": (
                        "2026/08/08 10:12:44  "
                        "预约美时8/10送仓，签收后回传POD"
                    ),
                    "latest_tracking_source": "provider",
                    "carrier_tracking_no": "SHW260715244",
                    "delivered_at": "2026/08/08",
                }
            },
        )

        self.assertEqual(applied, 0)
        self.assertNotIn("_tracking_terminal_cached", row)
        self.assertEqual(
            row["latest_tracking"],
            "2026/08/11 22:05:46  已派送",
        )
        self.assertEqual(row["delivered_at"], "")

    def test_nonterminal_delivery_word_cache_is_ignored(self) -> None:
        row = {
            "provider": "chhto",
            "raw_id": "source-1",
            "fba_no": "FBA19XX7777",
            "status": "数据待确认",
            "latest_tracking": (
                "2026/06/09 14:57:04  "
                "已移交快递服务商，请留意官网递送情况"
            ),
            "carrier_tracking_no": "TRACK-1",
            "delivered_at": "",
        }

        applied = sync.apply_delivered_shipment_cache(
            [row],
            {
                ("chhto", "source-1", "FBA19XX7777"): {
                    "latest_tracking": row["latest_tracking"],
                    "latest_tracking_source": "provider",
                    "carrier_tracking_no": "TRACK-1",
                    "delivered_at": "2026/06/09",
                }
            },
        )

        self.assertEqual(applied, 0)
        self.assertNotIn("_tracking_terminal_cached", row)
        self.assertEqual(row["delivered_at"], "")

    def test_explicit_provider_delivery_allows_nonstandard_terminal_note(self) -> None:
        row = {
            "provider": "lfgjwl",
            "raw_id": "source-1",
            "fba_no": "FBA19XX7777",
            "latest_tracking": "2026/07/31 21:40:06  POD已上传",
            "carrier_tracking_no": "TRACK-1",
            "delivered_at": "2026/07/31 21:40:06",
        }

        applied = sync.apply_delivered_shipment_cache(
            [row],
            {
                ("lfgjwl", "source-1", "FBA19XX7777"): {
                    "latest_tracking": row["latest_tracking"],
                    "latest_tracking_source": "provider",
                    "carrier_tracking_no": "TRACK-1",
                    "delivered_at": "2026/07/31 21:40:06",
                }
            },
        )

        self.assertEqual(applied, 1)
        self.assertTrue(row["_tracking_terminal_cached"])

    def test_newer_provider_list_tracking_wins_over_valid_terminal_cache(self) -> None:
        row = {
            "provider": "hengyuan",
            "raw_id": "source-1",
            "fba_no": "FBA19XX7777",
            "latest_tracking": "2026/08/11 22:05:46  已派送",
            "carrier_tracking_no": "",
            "delivered_at": "",
        }

        applied = sync.apply_delivered_shipment_cache(
            [row],
            {
                ("hengyuan", "source-1", "FBA19XX7777"): {
                    "latest_tracking": "2026/08/08 10:12:44  已签收",
                    "latest_tracking_source": "provider",
                    "carrier_tracking_no": "TRACK-1",
                    "delivered_at": "2026/08/08",
                }
            },
        )

        self.assertEqual(applied, 1)
        self.assertTrue(row["_tracking_terminal_cached"])
        self.assertEqual(
            row["latest_tracking"],
            "2026/08/11 22:05:46  已派送",
        )
        self.assertEqual(row["delivered_at"], "2026/08/11 22:05:46")
        self.assertEqual(row["carrier_tracking_no"], "TRACK-1")

    def test_delivered_cache_restores_terminal_tracking(self) -> None:
        row = {
            "provider": "zebra",
            "raw_id": "source-1",
            "fba_no": "fba19xx7777",
            "latest_tracking": "列表粗粒度状态",
            "carrier_tracking_no": "",
            "delivered_at": "",
        }

        applied = sync.apply_delivered_shipment_cache(
            [row],
            {
                ("zebra", "source-1", "FBA19XX7777"): {
                    "latest_tracking": "2026/08/01 10:00:00  已签收",
                    "carrier_tracking_no": "1ZAAA\n1ZBBB",
                    "delivered_at": "2026/08/01 10:00:00",
                }
            },
        )

        self.assertEqual(applied, 1)
        self.assertTrue(row["_tracking_terminal_cached"])
        self.assertEqual(row["carrier_tracking_no"], "1ZAAA\n1ZBBB")
        self.assertEqual(row["latest_tracking"], "2026/08/01 10:00:00  已签收")

    def test_hengyuan_cache_drops_internal_waybill_when_child_numbers_exist(self) -> None:
        row = {
            "provider": "hengyuan",
            "raw_id": "73374",
            "fba_no": "FBA19LVXBQJP",
            "shipment_no": "SHW260815998",
            "latest_tracking": "2026/08/18 14:05:30  已派送",
            "carrier_tracking_no": "1ZJ449820409860118",
            "delivered_at": "",
        }

        applied = sync.apply_delivered_shipment_cache(
            [row],
            {
                ("hengyuan", "73374", "FBA19LVXBQJP"): {
                    "latest_tracking": row["latest_tracking"],
                    "latest_tracking_source": "provider",
                    "carrier_tracking_no": (
                        "1ZJ449820409567721\n"
                        "1ZJ449820409860118\n"
                        "SHW260815998"
                    ),
                    "delivered_at": "2026/08/18",
                }
            },
        )

        self.assertEqual(applied, 1)
        self.assertEqual(
            row["carrier_tracking_no"],
            "1ZJ449820409567721\n1ZJ449820409860118",
        )

    def test_hengyuan_cache_only_waybill_falls_back_to_current_tracking(self) -> None:
        row = {
            "provider": "hengyuan",
            "raw_id": "73374",
            "fba_no": "FBA19LVXBQJP",
            "shipment_no": "SHW260815998",
            "latest_tracking": "2026/08/18 14:05:30  已派送",
            "carrier_tracking_no": "1ZJ449820409860118",
            "delivered_at": "",
        }

        sync.apply_delivered_shipment_cache(
            [row],
            {
                ("hengyuan", "73374", "FBA19LVXBQJP"): {
                    "latest_tracking": row["latest_tracking"],
                    "latest_tracking_source": "provider",
                    "carrier_tracking_no": "SHW260815998",
                    "delivered_at": "2026/08/18",
                }
            },
        )

        self.assertEqual(row["carrier_tracking_no"], "1ZJ449820409860118")

    def test_delivered_cache_does_not_disguise_ups_tracking_as_provider(self) -> None:
        row = {
            "provider": "zebra",
            "raw_id": "source-1",
            "fba_no": "FBA19XX7777",
            "latest_tracking": "货代列表状态",
            "carrier_tracking_no": "",
            "delivered_at": "",
        }

        sync.apply_delivered_shipment_cache(
            [row],
            {
                ("zebra", "source-1", "FBA19XX7777"): {
                    "latest_tracking": "2026/08/01 10:00:00  UPS 已递送",
                    "latest_tracking_source": "ups_tail_windows",
                    "carrier_tracking_no": "1ZAAA",
                    "delivered_at": "2026/08/01 10:00:00",
                }
            },
        )

        self.assertEqual(row["latest_tracking"], "货代列表状态")
        self.assertEqual(row["carrier_tracking_no"], "1ZAAA")
        grouped, _ = sync.group_by_fba([row])
        self.assertEqual(
            grouped[0]["轨迹信息"],
            "2026/08/01 10:00:00  UPS 已递送",
        )
        self.assertTrue(grouped[0]["_tail_tracking_switched"])
        self.assertEqual(grouped[0]["备注"], "轨迹来源：UPS尾程（Windows）")

    def test_time_columns_keep_latest_value(self) -> None:
        older = [
            "FBA19XX7777", "2026/07/01", "渠道", "2026/07/20 10:00:00  运输中",
            "货代", "TRACK1", "2026/07/25", "", "自动录入",
        ]
        newer = [
            "FBA19XX7777", "", "", "2026/07/28 09:00:00  已签收",
            "", "", "2026/07/27", "2026/07/28", "",
        ]

        merged = sync._merge_row_values([older, newer])

        self.assertEqual(merged[3], newer[3])
        self.assertEqual(merged[6], newer[6])
        self.assertEqual(merged[7], newer[7])
        self.assertEqual(merged[5], "TRACK1")

    def test_duplicate_merge_keeps_short_delivered_text_over_newer_timestamp(self) -> None:
        # 手工抄的“6/15已签收”没有年份，_parse_ts 解析不了；去重时不能
        # 被另一行带完整时间戳的非终态文案覆盖。
        stale = [
            "FBA19XX7777", "", "", "2026/05/22 17:57:08  已下单",
            "聆风", "LF001", "", "", "自动录入",
        ]
        delivered = [
            "FBA19XX7777", "", "", "6/15已签收",
            "方拓", "1ZAAA", "", "", "自动录入",
        ]

        merged = sync._merge_row_values([stale, delivered])

        self.assertEqual(merged[3], "6/15已签收")

    def test_duplicate_merge_keeps_manual_remarks_and_matching_source(self) -> None:
        older = [
            "FBA19XX7777", "", "", "2026/07/20 10:00:00  运输中",
            "", "", "", "", "", "旧备注\n轨迹来源：货代轨迹",
        ]
        newer = [
            "FBA19XX7777", "", "", "2026/07/28 09:00:00  UPS 已递送",
            "", "", "", "", "", "新备注\n轨迹来源：UPS尾程（Windows）",
        ]

        merged = sync._merge_row_values([older, newer])

        self.assertEqual(
            merged[9],
            "旧备注\n新备注\n轨迹来源：UPS尾程（Windows）",
        )

    def test_group_marks_tracking_enrich_failure(self) -> None:
        rows = [
            {
                "provider": "zebra",
                "provider_name": "斑马",
                "fba_no": "FBA19XX7777",
                "latest_tracking": "已签收",
                "_tracking_enrich_failed": True,
            },
        ]

        grouped, dropped = sync.group_by_fba(rows)

        self.assertEqual(dropped, 0)
        self.assertTrue(grouped[0]["_tracking_enrich_failed"])
        self.assertEqual(grouped[0]["备注"], "轨迹来源：货代轨迹")

    def test_tracking_source_remark_preserves_manual_text(self) -> None:
        existing = "人工备注：需核对\n轨迹来源：货代轨迹"

        merged = sync._merge_tracking_source_remark(
            existing,
            "轨迹来源：UPS尾程（Windows）",
        )

        self.assertEqual(
            merged,
            "人工备注：需核对\n轨迹来源：UPS尾程（Windows）",
        )

    def test_partial_tail_box_summary_is_not_confirmed_delivery(self) -> None:
        self.assertFalse(
            sync._is_confirmed_delivery_tracking(
                "2026/11/12 23:34  UPS尾程：0/3箱已签收；"
                "最新箱：1ZG07Y510403938321；状态：运输中；"
                "地点：Shenzhen, China"
            )
        )
        self.assertFalse(
            sync._is_confirmed_delivery_tracking(
                "2026/11/12 23:34  UPS尾程：1/2箱已签收；"
                "最新箱：1ZAAA；状态：运输中"
            )
        )
        self.assertTrue(
            sync._is_confirmed_delivery_tracking(
                "2026/11/12 23:34  UPS尾程：2/2箱已签收；"
                "最后签收箱：1ZBBB；地点：Austin, TX, US"
            )
        )
        self.assertTrue(
            sync._is_confirmed_delivery_tracking(
                "2026/10/02 10:25  UPS尾程：4/4箱已签收"
            )
        )

    def test_partial_tail_summary_can_be_replaced_by_newer_snapshot(self) -> None:
        selected, preserved = sync._select_sheet_tracking(
            "2026/11/12 23:34  UPS尾程：0/3箱已签收；"
            "最新箱：1ZG07Y510403938321；状态：运输中；地点：Shenzhen, China",
            "2026/11/13 02:10  UPS尾程：0/7箱已签收；"
            "最新箱：1ZA6D8020422829480；状态：运输中；地点：Shenzhen, China",
        )

        self.assertFalse(preserved)
        self.assertTrue(selected.startswith("2026/11/13 02:10"))

    def test_sheet_tracking_terminal_can_correct_older_in_transit(self) -> None:
        selected, preserved = sync._select_sheet_tracking(
            "2026/08/26 10:17:30  美时8-26已提柜",
            "2026/08/21 00:00:00  已签收",
        )

        self.assertEqual(selected, "2026/08/21 00:00:00  已签收")
        self.assertFalse(preserved)

    def test_sheet_tracking_does_not_erase_terminal_with_in_transit_snapshot(self) -> None:
        selected, preserved = sync._select_sheet_tracking(
            "2026/08/21 00:00:00  已签收",
            "2026/08/26 10:17:30  美时8-26已提柜",
        )

        self.assertEqual(selected, "2026/08/21 00:00:00  已签收")
        self.assertTrue(preserved)

    def test_completed_tail_does_not_replace_newer_provider_tracking(self) -> None:
        self.assertFalse(
            sync._should_use_tail_tracking(
                "2026/10/02 10:25 UPS尾程：4/4箱已签收",
                "2026/09/28 22:25:00  DELIVERED[NEW STANTON, PA, US]",
                tail_available=True,
                tail_delivered="2026/09/28",
                tail_refresh_failed=False,
            )
        )

    def test_completed_tail_can_replace_same_time_provider_tracking(self) -> None:
        self.assertTrue(
            sync._should_use_tail_tracking(
                "2026/10/02 10:25:00  货物已签收",
                "2026/10/02 10:25 UPS尾程：4/4箱已签收",
                tail_available=True,
                tail_delivered="2026/10/02",
                tail_refresh_failed=False,
            )
        )


class RowRangeTests(unittest.TestCase):
    def _record(self) -> dict[str, str]:
        record = {column: f"value-{column}" for column in sync.COLUMNS}
        record[sync.DATA_UPDATED_FIELD] = "2026/08/07 11:50:00"
        return record

    def test_empty_eta_keeps_existing_behavior(self) -> None:
        record = self._record()
        record["到港时间"] = ""

        ranges = sync._row_ranges(8, record)

        self.assertEqual(
            ranges,
            [
                (
                    "A8:F8",
                    [[record[column] for column in sync.COLUMNS[:6]]],
                ),
                (
                    "H8:J8",
                    [[record[column] for column in sync.COLUMNS[7:]]],
                ),
                ("N8:N8", [[record[sync.DATA_UPDATED_FIELD]]]),
            ],
        )

    def test_enrich_failure_preserves_tracking_columns(self) -> None:
        record = self._record()
        record["到港时间"] = ""
        record["_tracking_enrich_failed"] = True

        ranges = sync._row_ranges(8, record)

        self.assertEqual(
            ranges,
            [
                ("A8:C8", [[record[column] for column in sync.COLUMNS[:3]]]),
                ("E8:E8", [[record["货代"]]]),
                (
                    "I8:J8",
                    [[record["录入方式"], record["备注"]]],
                ),
            ],
        )

    def test_empty_shipping_time_preserves_existing_value(self) -> None:
        record = self._record()
        record["发货时间"] = ""
        record["到港时间"] = ""

        ranges = sync._row_ranges(8, record)

        self.assertEqual(
            ranges,
            [
                ("A8:A8", [[record["FBA单号"]]]),
                (
                    "C8:F8",
                    [[record[column] for column in sync.COLUMNS[2:6]]],
                ),
                (
                    "H8:J8",
                    [[record[column] for column in sync.COLUMNS[7:]]],
                ),
                ("N8:N8", [[record[sync.DATA_UPDATED_FIELD]]]),
            ],
        )

    def test_nonempty_shipping_time_still_written(self) -> None:
        record = self._record()
        record["发货时间"] = "2026/05/12"
        values = sync._record_values(record)

        ranges = sync._row_ranges(8, record)

        self.assertEqual(
            ranges,
            [
                ("A8:J8", [values]),
                ("N8:N8", [[record[sync.DATA_UPDATED_FIELD]]]),
            ],
        )

    def test_tail_failure_preserves_only_existing_tracking_text(self) -> None:
        record = self._record()
        record["到港时间"] = ""
        record["_tail_tracking_lookup_failed"] = True

        ranges = sync._row_ranges(8, record)

        self.assertEqual(
            ranges,
            [
                (
                    "A8:F8",
                    [[record[column] for column in sync.COLUMNS[:6]]],
                ),
                (
                    "H8:J8",
                    [[record[column] for column in sync.COLUMNS[7:]]],
                ),
                ("N8:N8", [[record[sync.DATA_UPDATED_FIELD]]]),
            ],
        )

    def test_tail_success_can_update_tracking_when_provider_detail_failed(self) -> None:
        record = self._record()
        record["到港时间"] = ""
        record["_tracking_enrich_failed"] = True
        record["_tail_tracking_switched"] = True

        ranges = sync._row_ranges(8, record)

        self.assertEqual(
            ranges,
            [
                ("A8:E8", [[record[column] for column in sync.COLUMNS[:5]]]),
                (
                    "H8:J8",
                    [[record[column] for column in sync.COLUMNS[7:]]],
                ),
                ("N8:N8", [[record[sync.DATA_UPDATED_FIELD]]]),
            ],
        )


if __name__ == "__main__":
    unittest.main()
