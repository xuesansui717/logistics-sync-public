from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from sync_logistics_all import sync_all
from sync_logistics_to_feishu import FeishuSyncResult, sync_rows_to_feishu


class FeishuRowsSyncTests(unittest.TestCase):
    @patch("sync_logistics_to_feishu._ensure_date_column_formats")
    @patch("sync_logistics_to_feishu._now_shanghai_text", return_value="2026/08/07 11:50:00")
    @patch("sync_logistics_to_feishu.batch_append", return_value=1)
    @patch("sync_logistics_to_feishu.flush_updates", return_value=(2, 0))
    @patch("sync_logistics_to_feishu.get_existing_records")
    @patch("sync_logistics_to_feishu.dedup_sheet", return_value=0)
    def test_data_updated_at_changes_only_with_tracking(
        self,
        _dedup,
        get_existing,
        flush_updates,
        batch_append,
        _now,
        _ensure_date_formats,
    ) -> None:
        def existing_side_effect(*, remarks, trackings):
            remarks.update({
                "FBA19SAME111": "人工备注",
                "FBA19NEW222": "",
            })
            trackings.update({
                "FBA19SAME111": "2026/08/01 10:00:00 运输中",
                "FBA19NEW222": "2026/08/01 10:00:00 运输中",
            })
            return {"FBA19SAME111": 8, "FBA19NEW222": 9}

        get_existing.side_effect = existing_side_effect
        rows = [
            {
                "provider": "lfgjwl",
                "provider_name": "聆风",
                "fba_no": "FBA19SAME111",
                "latest_tracking": "2026/08/01 10:00:00 运输中",
            },
            {
                "provider": "lfgjwl",
                "provider_name": "聆风",
                "fba_no": "FBA19NEW222",
                "latest_tracking": "2026/08/07 11:00:00 已到港",
            },
            {
                "provider": "lfgjwl",
                "provider_name": "聆风",
                "fba_no": "FBA19CREATE333",
                "latest_tracking": "2026/08/07 11:30:00 已发出",
            },
        ]

        sync_rows_to_feishu(rows)

        updates = {
            rec["FBA单号"]: rec
            for _, rec in flush_updates.call_args.args[0]
        }
        self.assertTrue(updates["FBA19SAME111"]["_preserve_data_updated_at"])
        self.assertNotIn("数据更新时间", updates["FBA19SAME111"])
        self.assertEqual(
            updates["FBA19NEW222"]["数据更新时间"],
            "2026/08/07 11:50:00",
        )
        created = batch_append.call_args.args[0]
        self.assertEqual(created[0]["数据更新时间"], "2026/08/07 11:50:00")

    @patch("sync_logistics_to_feishu._ensure_date_column_formats")
    @patch("sync_logistics_to_feishu.batch_append", return_value=1)
    @patch("sync_logistics_to_feishu.flush_updates", return_value=(1, 0))
    @patch(
        "sync_logistics_to_feishu.get_existing_records",
        return_value={"FBA19AAA111": 8},
    )
    @patch("sync_logistics_to_feishu.dedup_sheet", return_value=0)
    def test_sync_pre_fetched_rows_without_fetching_again(
        self,
        _dedup,
        _existing,
        flush_updates,
        batch_append,
        _ensure_date_formats,
    ) -> None:
        rows = [
            {
                "provider": "lfgjwl",
                "provider_name": "聆风",
                "raw_id": "1",
                "fba_no": "FBA19AAA111",
                "latest_tracking": "2026-07-29 10:00:00 已发出",
            },
            {
                "provider": "chhto",
                "provider_name": "长河",
                "raw_id": "2",
                "fba_no": "FBA19BBB222",
                "latest_tracking": "已收货",
            },
        ]

        result = sync_rows_to_feishu(rows)

        self.assertEqual(
            result,
            FeishuSyncResult(2, 0, 1, 1, 0),
        )
        self.assertEqual(flush_updates.call_count, 1)
        self.assertEqual(batch_append.call_count, 1)


class UnifiedSyncTests(unittest.TestCase):
    @patch("sync_logistics_all.load_delivered_shipment_cache", return_value={})
    @patch("sync_logistics_all.sync_database_rows")
    @patch("sync_logistics_all.sync_rows_to_feishu")
    @patch("sync_logistics_all.fetch_all")
    def test_fetches_once_then_writes_feishu_before_database(
        self,
        fetch_all,
        sync_feishu,
        sync_database,
        _cache,
    ) -> None:
        calls: list[str] = []

        def fetch_side_effect(
            _providers, _days, *, captured_rows, failures, delivered_shipments
        ):
            self.assertEqual(delivered_shipments, {})
            self.assertEqual(failures, [])
            captured_rows.append({"raw_id": "raw-1"})
            calls.append("fetch")
            return [{"raw_id": "active-1"}]

        fetch_all.side_effect = fetch_side_effect
        sync_feishu.side_effect = lambda *_args, **_kwargs: (
            calls.append("feishu")
            or FeishuSyncResult(1, 0, 0, 1, 0)
        )
        sync_database.side_effect = lambda *_args, **_kwargs: calls.append(
            "database"
        )

        sync_all(["lfgjwl"], 1)

        self.assertEqual(calls, ["fetch", "feishu", "database"])
        _cache.assert_called_once_with(providers=["lfgjwl"], days=90)
        self.assertEqual(fetch_all.call_count, 1)
        database_rows = sync_database.call_args.args[0]
        self.assertEqual(database_rows, [{"raw_id": "raw-1"}])

    @patch("sync_logistics_all.load_delivered_shipment_cache", return_value={})
    @patch("sync_logistics_all.sync_database_rows")
    @patch("sync_logistics_all.sync_rows_to_feishu")
    @patch("sync_logistics_all.fetch_all")
    def test_database_still_receives_raw_rows_when_feishu_fails(
        self,
        fetch_all,
        sync_feishu,
        sync_database,
        _cache,
    ) -> None:
        def fetch_side_effect(
            _providers, _days, *, captured_rows, failures, delivered_shipments
        ):
            captured_rows.append({"raw_id": "raw-1"})
            return [{"raw_id": "active-1"}]

        fetch_all.side_effect = fetch_side_effect
        sync_feishu.side_effect = RuntimeError("sheet unavailable")

        with self.assertRaisesRegex(RuntimeError, "飞书同步失败"):
            sync_all(["lfgjwl"], 1)

        self.assertEqual(sync_database.call_count, 1)

    @patch.dict(os.environ, {"TRACK17_TAIL_ENABLED": "true"})
    @patch("sync_logistics_all.load_delivered_shipment_cache", return_value={})
    @patch(
        "sync_logistics_all.enrich_rows_with_tail_tracking",
        side_effect=RuntimeError("frontend changed"),
    )
    @patch("sync_logistics_all.sync_database_rows")
    @patch("sync_logistics_all.sync_rows_to_feishu")
    @patch("sync_logistics_all.fetch_all")
    def test_tail_failure_does_not_block_existing_targets(
        self,
        fetch_all,
        sync_feishu,
        sync_database,
        _tail,
        _cache,
    ) -> None:
        row = {
            "carrier_tracking_no": "1Z035B4X0303476325",
            "latest_tracking": "目的港清关完成",
        }

        def fetch_side_effect(
            _providers, _days, *, captured_rows, failures, delivered_shipments
        ):
            captured_rows.append(row)
            return [row]

        fetch_all.side_effect = fetch_side_effect
        sync_feishu.return_value = FeishuSyncResult(1, 0, 0, 1, 0)

        sync_all(["zebra"], 1)

        self.assertTrue(row["_tail_tracking_lookup_failed"])
        sync_feishu.assert_called_once()
        sync_database.assert_called_once()

    @patch("sync_logistics_all.load_delivered_shipment_cache", return_value={})
    @patch("sync_logistics_all.sync_database_rows")
    @patch("sync_logistics_all.sync_rows_to_feishu")
    @patch("sync_logistics_all.fetch_all")
    def test_provider_failure_is_reported_after_both_targets_run(
        self,
        fetch_all,
        sync_feishu,
        sync_database,
        _cache,
    ) -> None:
        def fetch_side_effect(
            _providers, _days, *, captured_rows, failures, delivered_shipments
        ):
            failures.append("hengyuan: 请先完成图形验证")
            return []

        fetch_all.side_effect = fetch_side_effect
        sync_feishu.return_value = FeishuSyncResult(0, 0, 0, 0, 0)

        with self.assertRaisesRegex(RuntimeError, "hengyuan"):
            sync_all(["hengyuan"], 1)

        sync_feishu.assert_called_once()
        sync_database.assert_called_once()


if __name__ == "__main__":
    unittest.main()
