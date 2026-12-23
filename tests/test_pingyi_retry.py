from __future__ import annotations

import logging
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "apps" / "track_notify"

from apps.track_notify.dedup_store import TrackStateStore  # noqa: E402
from apps.track_notify.dingtalk_table import TableRow  # noqa: E402
from apps.track_notify.excel_export import ReportItem  # noqa: E402
from apps.track_notify.pingyi_client import TrackEvent, TrackShipment  # noqa: E402
from apps.track_notify.runner import (  # noqa: E402
    _drop_transient_issues,
    _retry_pingyi_query_errors,
    run_once,
)
from apps.track_notify.settings import TrackNotifyConfig  # noqa: E402


def _row(*, fba: str) -> TableRow:
    return TableRow(
        record_id="r1",
        invoice_no="26PM012",
        brand="EZARC",
        country="加拿大",
        carrier="平谊",
        fba_codes=[fba],
        logistics_nos=[],
        eta_date=None,
        delivered_at=None,
        owners=[{"unionId": "u1", "name": "柯鹏翔"}],
    )


class PingyiRetryTests(unittest.TestCase):
    def test_drop_transient_issues(self):
        bucket = [
            ReportItem(
                shipment_key="FBA1",
                event_key="query_error",
                message="fail",
                user_ids=["x"],
            ),
            ReportItem(
                shipment_key="FBA1",
                event_key="py:KC",
                message="ok node",
                user_ids=["x"],
            ),
            ReportItem(
                shipment_key="FBA2",
                event_key="query_error",
                message="other",
                user_ids=["x"],
            ),
        ]
        n = _drop_transient_issues(bucket, "FBA1")
        self.assertEqual(n, 1)
        self.assertEqual([it.event_key for it in bucket], ["py:KC", "query_error"])

    def test_retry_recovers_query_error(self):
        log = logging.getLogger("test_pingyi_retry")
        code = "FBA19FDLLNCM"
        row = _row(fba=code)
        bucket = [
            ReportItem(
                shipment_key=code,
                event_key="query_error",
                message=f"{code} 查询失败",
                user_ids=["17331048354297047"],
                fba_code=code,
                carrier="平谊",
                detail=f"{code} 查询失败：timed out",
            )
        ]
        shipment = TrackShipment(
            reference_no=code,
            tracking_no=code,
            destination_country="",
            track_status="",
            track_status_name="转运中",
            events=[
                TrackEvent(
                    occur_date="2026-07-16",
                    location="",
                    description="船只从始发港离港",
                    track_code="KC",
                    track_status="",
                    track_status_name="",
                )
            ],
        )
        client = MagicMock()
        client.get_track.return_value = shipment

        with tempfile.TemporaryDirectory() as td:
            store = TrackStateStore(Path(td) / "t.sqlite3")
            try:
                stats = _retry_pingyi_query_errors(
                    bucket,
                    [row],
                    pingyi=client,
                    store=store,
                    logger=log,
                    pause_sec=0,
                )
            finally:
                store.close()

        self.assertEqual(stats["pingyi_retry"], 1)
        self.assertEqual(stats["pingyi_recovered"], 1)
        self.assertFalse(any(it.event_key == "query_error" for it in bucket))
        self.assertTrue(any(it.event_key == "py:KC" or "py:KC" in (it.event_keys or []) for it in bucket))
        client.get_track.assert_called_once_with(code)


class PingyiBackfillTests(unittest.TestCase):
    def _cfg(self, state_dir: Path) -> TrackNotifyConfig:
        return TrackNotifyConfig(
            pingyi_base_url="http://hzpy.rtb56.com",
            pingyi_app_token="tok",
            pingyi_app_key="key",
            pingyi_timeout_sec=60.0,
            pingyi_retries=0,
            meitong_base_url="",
            meitong_username="",
            meitong_password="",
            meitong_timeout_sec=30.0,
            meitong_retries=0,
            gateway_base_url="",
            gateway_api_key="",
            gateway_timeout_sec=60.0,
            gateway_max_concurrent=1,
            gateway_min_interval_sec=0.0,
            dingtalk_doc_key="doc1",
            dingtalk_sheet_id="sheet1",
            dingtalk_view_id="view1",
            operator_union_id="op1",
            ding_client_id="cid",
            ding_client_secret="csec",
            ding_robot_code="",
            carrier_keywords=("平谊",),
            ship_year=2026,
            state_dir=state_dir,
            query_workers=2,
            send_excel=False,
        )

    def _shipment(self, fba: str, *, tracking: str, channel: str = "") -> TrackShipment:
        return TrackShipment(
            reference_no=fba,
            tracking_no=tracking,
            destination_country="US",
            track_status="KC",
            track_status_name="已开船",
            events=[
                TrackEvent(
                    occur_date="2026-12-10 10:00:00",
                    location="",
                    description="船只从始发港离港",
                    track_code="KC",
                    track_status="KC",
                    track_status_name="已开船",
                )
            ],
            channel_tracking_no=channel,
        )

    def test_backfill_rules_priority_and_retry(self):
        sailed = date(2026, 12, 10)
        rows = [
            TableRow(
                record_id="r_channel",
                invoice_no="INV1",
                brand="B",
                country="美国",
                carrier="平谊",
                fba_codes=["FBA_CH"],
                logistics_nos=[],
                eta_date=sailed,
                delivered_at=None,
                actual_sail_at=sailed,
            ),
            TableRow(
                record_id="r_tracking",
                invoice_no="INV2",
                brand="B",
                country="美国",
                carrier="平谊",
                fba_codes=["FBA_TR"],
                logistics_nos=[],
                eta_date=sailed,
                delivered_at=None,
                actual_sail_at=sailed,
            ),
            TableRow(
                record_id="r_existing",
                invoice_no="INV3",
                brand="B",
                country="美国",
                carrier="平谊",
                fba_codes=["FBA_EX"],
                logistics_nos=["ALREADY_THERE"],
                eta_date=sailed,
                delivered_at=None,
                actual_sail_at=sailed,
            ),
            TableRow(
                record_id="r_unsailed",
                invoice_no="INV4",
                brand="B",
                country="美国",
                carrier="平谊",
                fba_codes=["FBA_UN"],
                logistics_nos=[],
                eta_date=sailed,
                delivered_at=None,
                actual_sail_at=None,
            ),
            TableRow(
                record_id="r_multi_retry",
                invoice_no="INV5",
                brand="B",
                country="美国",
                carrier="平谊",
                fba_codes=["FBA_M1", "FBA_M2"],
                logistics_nos=[],
                eta_date=sailed,
                delivered_at=None,
                actual_sail_at=sailed,
            ),
        ]

        m2_calls = {"n": 0}

        def fake_get_track(code: str):
            if code == "FBA_CH":
                return self._shipment(code, tracking="PY_CH", channel="1Z_CH")
            if code == "FBA_TR":
                return self._shipment(code, tracking="PY_TR", channel="")
            if code == "FBA_EX":
                return self._shipment(code, tracking="PY_EX", channel="1Z_EX")
            if code == "FBA_UN":
                return self._shipment(code, tracking="PY_UN", channel="1Z_UN")
            if code == "FBA_M1":
                return self._shipment(code, tracking="PY_M1", channel="1Z_M1")
            if code == "FBA_M2":
                m2_calls["n"] += 1
                if m2_calls["n"] == 1:
                    raise TimeoutError("transient")
                return self._shipment(code, tracking="PY_M2", channel="")
            return None

        table_mock = MagicMock()
        table_mock.iter_candidate_rows.return_value = rows
        updated: dict[str, str] = {}

        def fake_update_records(doc_key, sheet_id, updates):
            for rid, fields in updates:
                updated[rid] = fields["物流编号"]
            return [rid for rid, _ in updates]

        table_mock.update_records.side_effect = fake_update_records
        py_mock = MagicMock()
        py_mock.get_track.side_effect = fake_get_track

        with tempfile.TemporaryDirectory() as td:
            cfg = self._cfg(Path(td))
            with (
                patch("apps.track_notify.runner.DingTalkNotableClient", return_value=table_mock),
                patch("apps.track_notify.runner.PingyiClient", return_value=py_mock),
                patch("apps.track_notify.runner.time.sleep", return_value=None),
            ):
                stats = run_once(cfg, dry_run=False)

        self.assertEqual(stats["pingyi_backfilled"], 3)
        self.assertEqual(stats["pingyi_backfill_failed"], 0)
        self.assertEqual(
            updated,
            {
                "r_channel": "1Z_CH",
                "r_tracking": "PY_TR",
                "r_multi_retry": "1Z_M1\nPY_M2",
            },
        )
        self.assertNotIn("r_existing", updated)
        self.assertNotIn("r_unsailed", updated)

    def test_dry_run_skips_update_and_write_error_does_not_crash(self):
        sailed = date(2026, 12, 10)
        row = TableRow(
            record_id="r1",
            invoice_no="INV1",
            brand="B",
            country="美国",
            carrier="平谊",
            fba_codes=["FBA1"],
            logistics_nos=[],
            eta_date=sailed,
            delivered_at=None,
            actual_sail_at=sailed,
        )
        table_mock = MagicMock()
        table_mock.iter_candidate_rows.return_value = [row]
        table_mock.update_records.side_effect = RuntimeError("HTTP 403")
        py_mock = MagicMock()
        py_mock.get_track.return_value = self._shipment("FBA1", tracking="PY1", channel="1Z1")

        with tempfile.TemporaryDirectory() as td:
            cfg = self._cfg(Path(td))
            with (
                patch("apps.track_notify.runner.DingTalkNotableClient", return_value=table_mock),
                patch("apps.track_notify.runner.PingyiClient", return_value=py_mock),
            ):
                dry_stats = run_once(cfg, dry_run=True)
                self.assertEqual(dry_stats["pingyi_backfilled"], 0)
                table_mock.update_records.assert_not_called()

                fail_stats = run_once(cfg, dry_run=False)
                self.assertEqual(fail_stats["pingyi_backfilled"], 0)
                self.assertEqual(fail_stats["pingyi_backfill_failed"], 1)
                table_mock.update_records.assert_called_once()


if __name__ == "__main__":
    unittest.main()
