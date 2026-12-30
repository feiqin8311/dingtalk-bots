from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "apps" / "track_notify"

from apps.track_notify.dedup_store import TrackStateStore  # noqa: E402
from apps.track_notify.dingtalk_table import CST, TableRow, _split_codes, _ts_to_date  # noqa: E402


class DingTalkRequestRetryTests(unittest.TestCase):
    def test_request_retries_urlerror_then_ok(self):
        import urllib.error
        from unittest.mock import MagicMock, patch

        from apps.track_notify.dingtalk_table import DingTalkNotableClient

        client = DingTalkNotableClient(
            "k",
            "s",
            operator_union_id="op",
            max_retries=3,
            timeout_sec=1,
        )
        ok_resp = MagicMock()
        ok_resp.read.return_value = b'{"records":[]}'
        ok_resp.__enter__.return_value = ok_resp
        ok_resp.__exit__.return_value = False
        side_effects = [
            urllib.error.URLError("ssl timeout"),
            ok_resp,
        ]
        with patch("apps.track_notify.dingtalk_table.urllib.request.urlopen", side_effect=side_effects) as m:
            with patch("apps.track_notify.dingtalk_table.time.sleep"):
                data = client._request("POST", "https://example.test/x", {}, auth=False)
        self.assertEqual(data, {"records": []})
        self.assertEqual(m.call_count, 2)

    def test_request_exhausts_retries(self):
        import urllib.error
        from unittest.mock import patch

        from apps.track_notify.dingtalk_table import DingTalkNotableClient

        client = DingTalkNotableClient(
            "k",
            "s",
            operator_union_id="op",
            max_retries=2,
            timeout_sec=1,
        )
        with patch(
            "apps.track_notify.dingtalk_table.urllib.request.urlopen",
            side_effect=urllib.error.URLError("ssl timeout"),
        ):
            with patch("apps.track_notify.dingtalk_table.time.sleep"):
                with self.assertRaises(RuntimeError) as ctx:
                    client._request("POST", "https://example.test/x", {}, auth=False)
        self.assertIn("after 2 tries", str(ctx.exception))

    def test_request_retries_403_qps_limit_then_ok(self):
        import io
        import urllib.error
        from unittest.mock import MagicMock, patch

        from apps.track_notify.dingtalk_table import DingTalkNotableClient

        client = DingTalkNotableClient(
            "k",
            "s",
            operator_union_id="op",
            max_retries=3,
            timeout_sec=1,
        )
        qps_err = urllib.error.HTTPError(
            "https://example.test/x",
            403,
            "Forbidden",
            {},
            io.BytesIO(
                b'{"code":"Forbidden.AccessDenied.QpsLimitForApi","message":"too many requests"}'
            ),
        )
        ok_resp = MagicMock()
        ok_resp.read.return_value = b'{"records":[]}'
        ok_resp.__enter__.return_value = ok_resp
        ok_resp.__exit__.return_value = False

        with patch("apps.track_notify.dingtalk_table.urllib.request.urlopen", side_effect=[qps_err, ok_resp]) as m:
            with patch("apps.track_notify.dingtalk_table.time.sleep") as mock_sleep:
                data = client._request("POST", "https://example.test/x", {}, auth=False)
        self.assertEqual(data, {"records": []})
        self.assertEqual(m.call_count, 2)
        mock_sleep.assert_called_once()

    def test_request_does_not_retry_non_qps_403(self):
        import io
        import urllib.error
        from unittest.mock import patch

        from apps.track_notify.dingtalk_table import DingTalkNotableClient

        client = DingTalkNotableClient(
            "k",
            "s",
            operator_union_id="op",
            max_retries=3,
            timeout_sec=1,
        )
        perm_err = urllib.error.HTTPError(
            "https://example.test/x",
            403,
            "Forbidden",
            {},
            io.BytesIO(b'{"code":"Forbidden.AccessDenied.NoPermission","message":"denied"}'),
        )
        with patch("apps.track_notify.dingtalk_table.urllib.request.urlopen", side_effect=perm_err) as m:
            with patch("apps.track_notify.dingtalk_table.time.sleep") as mock_sleep:
                with self.assertRaises(RuntimeError) as ctx:
                    client._request("POST", "https://example.test/x", {}, auth=False)
        self.assertIn("403", str(ctx.exception))
        self.assertEqual(m.call_count, 1)
        mock_sleep.assert_not_called()


def _ms(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=CST).timestamp() * 1000)


class CandidateFilterTests(unittest.TestCase):
    def test_blank_eta_included_future_eta_excluded(self):
        from unittest.mock import patch

        from apps.track_notify.dingtalk_table import DingTalkNotableClient

        today = date(2026, 8, 24)
        shipped = _ms(date(2026, 5, 18))

        def rec(rid: str, eta, delivered=None):
            fields = {
                "货代公司": "平谊",
                "发票号": rid,
                "发货时间": shipped,
                "实际送仓时间": delivered,
            }
            if eta is not None:
                fields["预计船期"] = eta
            return {"id": rid, "fields": fields}

        records = [
            rec("past", _ms(date(2026, 7, 1))),
            rec("today", _ms(today)),
            rec("blank", None),
            rec("empty_str", ""),
            rec("future", _ms(date(2026, 9, 1))),
            rec("delivered", None, delivered=_ms(date(2026, 8, 1))),
        ]
        client = DingTalkNotableClient("k", "s", operator_union_id="op")
        with patch.object(client, "list_all_records", return_value=records):
            rows = client.iter_candidate_rows("doc", "sheet", today=today)
        invoices = [r.invoice_no for r in rows]
        self.assertEqual(invoices, ["past", "today", "blank", "empty_str"])


class HelpersTests(unittest.TestCase):
    def test_split_codes(self):
        self.assertEqual(
            _split_codes("FBA1\nFBA2\nFBA1"),
            ["FBA1", "FBA2"],
        )

    def test_ts_to_date(self):
        # 2026-07-01 00:00:00 +08
        self.assertEqual(_ts_to_date(1782864000000), date(2026, 7, 1))
        # 表内「发货时间」样例：2026-05-18
        self.assertEqual(_ts_to_date(1779033600000), date(2026, 5, 18))
        # 2025-02-10
        self.assertEqual(_ts_to_date(1739116800000), date(2025, 2, 10))
        self.assertEqual(_ts_to_date(1739116800000).year, 2025)


class StoreTests(unittest.TestCase):
    def test_checked_record_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TrackStateStore(Path(tmp) / "t.sqlite3")
            self.assertFalse(store.is_checked("r1"))
            self.assertTrue(store.mark_checked("r1", carrier="平谊", invoice_no="1"))
            self.assertTrue(store.is_checked("r1"))
            self.assertFalse(store.mark_checked("r1"))
            store.close()


class CarrierKindTests(unittest.TestCase):
    def test_carrier_kind(self):
        from apps.track_notify.runner import _carrier_kind, _missing_key_line

        self.assertEqual(_carrier_kind("平谊物流"), "pingyi")
        self.assertEqual(_carrier_kind("龙舟AGL"), "longzhou")
        self.assertEqual(_carrier_kind("堡森"), "baosen")
        self.assertEqual(_carrier_kind("美通"), "meitong")
        self.assertEqual(_carrier_kind("盈和"), "yinghe")
        self.assertEqual(_carrier_kind("其他"), "unknown")

    def test_missing_fba_line(self):
        from apps.track_notify.runner import _missing_key_line, _no_track_line, _query_fail_line

        row = TableRow(
            record_id="r1",
            invoice_no="26LBA22",
            brand="",
            country="",
            carrier="平谊",
            fba_codes=[],
            logistics_nos=[],
            eta_date=None,
            delivered_at=None,
        )
        self.assertEqual(
            _missing_key_line(row, kind="pingyi"),
            "26LBA22 无FBA编码，无法查询平谊轨迹",
        )
        self.assertEqual(
            _missing_key_line(row, kind="meitong"),
            "26LBA22 无物流编号，无法查询美通轨迹",
        )
        self.assertEqual(
            _missing_key_line(row, kind="yinghe"),
            "26LBA22 无物流编号，无法查询盈和轨迹",
        )
        row.carrier = "堡森"
        self.assertEqual(
            _missing_key_line(row, kind="baosen"),
            "26LBA22 无FBA编码，无法查询堡森轨迹",
        )
        self.assertEqual(
            _no_track_line(row, "FBA19ABC"),
            "26LBA22 FBA19ABC 未查到轨迹",
        )
        self.assertEqual(
            _query_fail_line(row, "FBA19ABC", "timeout"),
            "26LBA22 FBA19ABC 查询失败：timeout",
        )


class NotifyRoutingTests(unittest.TestCase):
    def test_issue_only_kepengxiang(self):
        from apps.track_notify.owners import KEPENGXIANG_USER_ID, notify_user_ids

        owners = [{"unionId": "iiCcejLysla6iiFFOiPD53DFwiEiE", "name": "乔丹丹"}]
        self.assertEqual(
            notify_user_ids(owners, issue=True),
            [KEPENGXIANG_USER_ID],
        )

    def test_ok_owners_plus_kepengxiang(self):
        from apps.track_notify.owners import KEPENGXIANG_USER_ID, notify_user_ids

        owners = [{"unionId": "iiCcejLysla6iiFFOiPD53DFwiEiE", "name": "乔丹丹"}]
        uids = notify_user_ids(owners, issue=False)
        self.assertEqual(uids[0], "17409662804279906")  # 乔丹丹
        self.assertIn(KEPENGXIANG_USER_ID, uids)
        self.assertEqual(len(uids), 2)

    def test_ok_no_owner_still_kepengxiang(self):
        from apps.track_notify.owners import KEPENGXIANG_USER_ID, notify_user_ids

        self.assertEqual(
            notify_user_ids([], issue=False),
            [KEPENGXIANG_USER_ID],
        )


class ActualSailAndUpdateTests(unittest.TestCase):
    def test_iter_candidate_rows_reads_actual_sail_at(self):
        from unittest.mock import patch

        from apps.track_notify.dingtalk_table import DingTalkNotableClient

        today = date(2026, 8, 24)
        shipped = _ms(date(2026, 5, 18))
        sailed = _ms(date(2026, 6, 1))
        records = [
            {
                "id": "r1",
                "fields": {
                    "货代公司": "平谊",
                    "发票号": "INV1",
                    "发货时间": shipped,
                    "实际开船": sailed,
                },
            },
            {
                "id": "r2",
                "fields": {
                    "货代公司": "平谊",
                    "发票号": "INV2",
                    "发货时间": shipped,
                },
            },
        ]
        client = DingTalkNotableClient("k", "s", operator_union_id="op")
        with patch.object(client, "list_all_records", return_value=records):
            rows = client.iter_candidate_rows("doc", "sheet", today=today)
        self.assertEqual(rows[0].actual_sail_at, date(2026, 6, 1))
        self.assertIsNone(rows[1].actual_sail_at)

    def test_update_records_batches_and_calls_put(self):
        from unittest.mock import patch

        from apps.track_notify.dingtalk_table import DingTalkNotableClient

        client = DingTalkNotableClient("k", "s", operator_union_id="op+1")
        calls = []

        def fake_request(method, url, body=None, *, auth=True):
            calls.append((method, url, body))
            return {"success": True, "recordIds": [r["id"] for r in body["records"]]}

        with patch.object(client, "_request", side_effect=fake_request):
            ids = client.update_records(
                "doc1",
                "sheet1",
                [
                    ("r1", {"物流编号": "A"}),
                    ("", {"物流编号": "SKIP"}),
                    ("r2", {}),
                    ("r3", {"物流编号": "B"}),
                ],
                batch_size=1,
            )
        self.assertEqual(ids, ["r1", "r3"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], "PUT")
        self.assertIn("/v1.0/notable/bases/doc1/sheets/sheet1/records?operatorId=op%2B1", calls[0][1])
        self.assertEqual(calls[0][2], {"records": [{"id": "r1", "fields": {"物流编号": "A"}}]})
        self.assertEqual(calls[1][2], {"records": [{"id": "r3", "fields": {"物流编号": "B"}}]})


if __name__ == "__main__":
    unittest.main()

