from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from apps.track_notify.appointment_notify import (
    CST,
    AppointmentStore,
    build_appointment_markdown_batches,
    extract_appointment_events,
    filter_appointment_fbas,
    format_appointment_message,
    is_appointment_delivery_desc,
    next_appointment_run_at,
    run_appointment_once,
)
from apps.track_notify.dingtalk_table import TableRow
from apps.track_notify.owners import (
    JIAODANDAN_UNION_ID,
    KEPENGXIANG_USER_ID,
    YUANHAORAN_USER_ID,
)
from apps.track_notify.pingyi_client import TrackEvent, TrackShipment
from apps.track_notify.settings import TrackNotifyConfig


def _row(
    *,
    rid: str = "r1",
    country: str = "美国",
    carrier: str = "平谊",
    fba_codes: list[str] | None = None,
    owners: list[dict[str, str]] | None = None,
    actual_arrived_at: date | None = date(2026, 11, 17),
    has_actual_arrived: bool = True,
    delivered_at: date | None = None,
    has_delivered: bool = False,
    shipped_at: date | None = date(2025, 10, 1),
    eta_date: date | None = date(2027, 1, 10),
) -> TableRow:
    return TableRow(
        record_id=rid,
        invoice_no=f"INV-{rid}",
        brand="YPLUS",
        country=country,
        carrier=carrier,
        fba_codes=fba_codes if fba_codes is not None else ["FBA19TX9C2K9"],
        logistics_nos=[],
        eta_date=eta_date,
        delivered_at=delivered_at,
        shipped_at=shipped_at,
        actual_arrived_at=actual_arrived_at,
        owners=owners
        if owners is not None
        else [{"unionId": JIAODANDAN_UNION_ID, "name": "乔丹-Joyce"}],
        has_actual_arrived=has_actual_arrived,
        has_delivered=has_delivered,
    )


def _ev(occur_date: str, desc: str, code: str = "") -> TrackEvent:
    return TrackEvent(
        occur_date=occur_date,
        location="USCRC",
        description=desc,
        track_code=code,
        track_status="",
        track_status_name="",
    )


def _cfg(state_dir: Path) -> TrackNotifyConfig:
    return TrackNotifyConfig(
        pingyi_base_url="http://hzpy.rtb56.com",
        pingyi_app_token="tok",
        pingyi_app_key="key",
        pingyi_timeout_sec=30.0,
        pingyi_retries=1,
        meitong_base_url="",
        meitong_username="",
        meitong_password="",
        meitong_timeout_sec=30.0,
        meitong_retries=1,
        gateway_base_url="",
        gateway_api_key="",
        gateway_timeout_sec=60.0,
        gateway_max_concurrent=1,
        gateway_min_interval_sec=0.0,
        dingtalk_doc_key="doc",
        dingtalk_sheet_id="sheet",
        dingtalk_view_id="view",
        operator_union_id="op",
        ding_client_id="cid",
        ding_client_secret="csec",
        ding_robot_code="rcode",
        carrier_keywords=("平谊",),
        ship_year=2026,
        state_dir=state_dir,
        query_workers=2,
        send_excel=False,
    )


class FilterAppointmentFbasTests(unittest.TestCase):
    def test_strict_six_conditions_only(self):
        rows = [
            # 符合（即使 2025 年发货、未来船期，也不受其他规则限制）
            _row(rid="ok1", fba_codes=["FBA19TX9C2K9", "STAR-1", "FBA19QNYSY52"]),
            # 名字写 乔丹丹 也匹配
            _row(
                rid="ok2",
                fba_codes=["FBA19DUP", "FBA19TX9C2K9"],  # 重复 FBA 去重
                owners=[{"unionId": "", "name": "乔丹丹"}],
            ),
            # 国家非美国
            _row(rid="bad_country", country="英国", fba_codes=["FBA1"]),
            # 货代非平谊
            _row(rid="bad_carrier", carrier="龙舟", fba_codes=["FBA2"]),
            # 负责人非乔丹丹
            _row(
                rid="bad_owner",
                owners=[{"unionId": "UQrqqgBXryxyFbP7kGAfdAiEiE", "name": "芋圆"}],
                fba_codes=["FBA3"],
            ),
            # 无实际到港时间
            _row(
                rid="bad_no_arr",
                actual_arrived_at=None,
                has_actual_arrived=False,
                fba_codes=["FBA4"],
            ),
            # 已有实际送仓时间
            _row(
                rid="bad_delivered",
                delivered_at=date(2026, 12, 1),
                has_delivered=True,
                fba_codes=["FBA5"],
            ),
            # 编码非 FBA 开头
            _row(rid="bad_prefix", fba_codes=["IB082260618RS", "STAR-ABC"]),
        ]
        self.assertEqual(
            filter_appointment_fbas(rows),
            ["FBA19TX9C2K9", "FBA19QNYSY52", "FBA19DUP"],
        )


class MatchAndFormatTests(unittest.TestCase):
    def test_match_appointment_delivery_only(self):
        self.assertTrue(
            is_appointment_delivery_desc(
                "预计送仓窗口期为11.22-11.28 麻烦更新后台DW时间  预约11.28送仓"
            )
        )
        self.assertTrue(is_appointment_delivery_desc("预约11.4送仓"))
        self.assertTrue(is_appointment_delivery_desc("跳约  预约11.7送仓"))
        self.assertFalse(is_appointment_delivery_desc("预约11.23提柜"))
        self.assertFalse(is_appointment_delivery_desc("没装下,顺延下一车"))

    def test_extract_examples_1_to_4(self):
        s1 = TrackShipment(
            reference_no="FBA19TX9C2K9",
            tracking_no="PY1196350800",
            destination_country="US",
            track_status="",
            track_status_name="",
            events=[
                _ev("2026-11-21 10:59:20", "预约11.23提柜", "TG"),
                _ev(
                    "2026-11-25 10:23:08",
                    "预计送仓窗口期为11.22-11.28 麻烦更新后台DW时间  预约11.28送仓",
                    "YY",
                ),
                _ev(
                    "2026-11-26 17:49:47",
                    "预计送仓窗口期为11.29-12.5 麻烦更新后台DW时间  预约12.2送仓",
                    "",
                ),
                _ev("2026-12-03 18:19:20", "货件已被完整配送至亚马逊仓库", "SC"),
            ],
        )
        evs1 = extract_appointment_events(s1)
        self.assertEqual(
            evs1,
            [
                (
                    "2026-11-25 10:23:08",
                    "预计送仓窗口期为11.22-11.28 麻烦更新后台DW时间 预约11.28送仓",
                ),
                (
                    "2026-11-26 17:49:47",
                    "预计送仓窗口期为11.29-12.5 麻烦更新后台DW时间 预约12.2送仓",
                ),
            ],
        )
        self.assertEqual(
            format_appointment_message("FBA19TX9C2K9", evs1[0][1]),
            "FBA19TX9C2K9 预计送仓窗口期为11.22-11.28 麻烦更新后台DW时间 预约11.28送仓",
        )

        s4 = TrackShipment(
            reference_no="FBA19QNYSY52",
            tracking_no="PY1196349650",
            destination_country="US",
            track_status="",
            track_status_name="",
            events=[
                _ev("2026-10-20 10:38:19", "预约10.19提柜", "TG"),
                _ev("2026-10-22 17:35:08", "预约10.26送仓", "YY"),
                _ev("2026-10-24 15:15:33", "没装下,顺延下一车", ""),
                _ev("2026-10-27 09:42:15", "预约10.31送仓", ""),
                _ev("2026-11-03 17:08:09", "跳约  预约11.7送仓", ""),
            ],
        )
        evs4 = extract_appointment_events(s4)
        self.assertEqual(
            evs4,
            [
                ("2026-10-22 17:35:08", "预约10.26送仓"),
                ("2026-10-27 09:42:15", "预约10.31送仓"),
                ("2026-11-03 17:08:09", "跳约 预约11.7送仓"),
            ],
        )

    def test_build_markdown_batches_grouped_and_chunked(self):
        items = [
            ("FBA1", "2026-12-22 15:00:11", "预计送仓窗口期为1.3-1.9 预约1.6送仓", "m1"),
            ("FBA2", "2026-12-19 10:05:11", "预约12.20送仓", "m2"),
            ("FBA2", "2026-12-21 10:52:56", "跳约 预约1.3送仓", "m3"),
        ]
        batches = build_appointment_markdown_batches(items)
        self.assertEqual(len(batches), 1)
        title, text, chunk = batches[0]
        self.assertEqual(title, "平谊美国预约送仓通知（2票/3条）")
        self.assertEqual(len(chunk), 3)
        self.assertIn("**1. FBA1**", text)
        self.assertIn("**2. FBA2**（2条）", text)
        self.assertIn("- 2026-12-22 15:00 预计送仓窗口期为1.3-1.9 **预约1.6送仓**", text)
        self.assertIn("- 2026-12-21 10:52 **跳约** **预约1.3送仓**", text)

        # 超长自动按 FBA 切批
        split_batches = build_appointment_markdown_batches(items, max_chars=140)
        self.assertEqual(len(split_batches), 2)
        self.assertIn("[1/2]", split_batches[0][0])
        self.assertIn("[2/2]", split_batches[1][0])


class RunAndDedupTests(unittest.TestCase):
    def test_run_once_sends_both_users_and_retries_only_failed_recipient(self):
        rows = [_row(rid="r1", fba_codes=["FBA19TX9C2K9"])]
        shipment = TrackShipment(
            reference_no="FBA19TX9C2K9",
            tracking_no="PY1196350800",
            destination_country="US",
            track_status="",
            track_status_name="",
            events=[
                _ev(
                    "2026-11-25 10:23:08",
                    "预计送仓窗口期为11.22-11.28 麻烦更新后台DW时间  预约11.28送仓",
                ),
                _ev(
                    "2026-11-26 17:49:47",
                    "预计送仓窗口期为11.29-12.5 麻烦更新后台DW时间  预约12.2送仓",
                ),
            ],
        )
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            table_mock = MagicMock()
            table_mock.iter_all_rows.return_value = rows
            py_mock = MagicMock()
            py_mock.get_track.return_value = shipment

            # 袁皓冉汇总成功，柯鹏翔汇总失败 -> 柯收到报错汇总
            notifier_first = MagicMock()
            notifier_first.send_user_markdown.side_effect = [
                {"ok": 1},  # 袁皓冉 汇总卡片
                RuntimeError("network error"),  # 柯鹏翔 汇总卡片失败
                {"ok": 2},  # 报错汇总 -> 柯鹏翔
            ]

            with (
                patch("apps.track_notify.appointment_notify.DingTalkNotableClient", return_value=table_mock),
                patch("apps.track_notify.appointment_notify.PingyiClient", return_value=py_mock),
                patch("apps.cp_bot.api.dingtalk_client.DingTalkNotifier", return_value=notifier_first),
            ):
                stats1 = run_appointment_once(cfg, dry_run=False)

            self.assertEqual(stats1["candidates"], 1)
            self.assertEqual(stats1["new_messages"], 2)
            self.assertEqual(stats1["sent"], 2)
            self.assertEqual(stats1["send_failed"], 2)
            self.assertEqual(stats1["error_alerts"], 1)
            calls1 = [c.args for c in notifier_first.send_user_markdown.call_args_list]
            self.assertEqual(calls1[0][0], YUANHAORAN_USER_ID)
            self.assertEqual(calls1[0][1], "平谊美国预约送仓通知（1票/2条）")
            self.assertIn("**1. FBA19TX9C2K9**（2条）", calls1[0][2])
            self.assertEqual(calls1[1][0], KEPENGXIANG_USER_ID)
            self.assertEqual(calls1[2][0], KEPENGXIANG_USER_ID)
            self.assertIn("平谊预约送仓报错", calls1[2][1])
            self.assertIn("柯鹏翔", calls1[2][2])

            # 第二轮：袁皓冉两条均已去重；仅补发给柯鹏翔（即使换了 occur_date 同文案仍只推一次）
            shipment_later = TrackShipment(
                reference_no="FBA19TX9C2K9",
                tracking_no="PY1196350800",
                destination_country="US",
                track_status="",
                track_status_name="",
                events=[
                    _ev(
                        "2026-11-25 18:00:00",
                        "预计送仓窗口期为11.22-11.28 麻烦更新后台DW时间 预约11.28送仓",
                    ),
                    _ev(
                        "2026-11-26 17:49:47",
                        "预计送仓窗口期为11.29-12.5 麻烦更新后台DW时间 预约12.2送仓",
                    ),
                ],
            )
            py_mock.get_track.return_value = shipment_later
            notifier_ok = MagicMock()
            with (
                patch("apps.track_notify.appointment_notify.DingTalkNotableClient", return_value=table_mock),
                patch("apps.track_notify.appointment_notify.PingyiClient", return_value=py_mock),
                patch("apps.cp_bot.api.dingtalk_client.DingTalkNotifier", return_value=notifier_ok),
            ):
                stats2 = run_appointment_once(cfg, dry_run=False)

            self.assertEqual(stats2["new_messages"], 2)
            self.assertEqual(stats2["sent"], 2)
            self.assertEqual(stats2["send_failed"], 0)
            self.assertEqual(stats2["error_alerts"], 0)
            notifier_ok.send_user_markdown.assert_called_once()
            uid2, title2, text2 = notifier_ok.send_user_markdown.call_args.args
            self.assertEqual(uid2, KEPENGXIANG_USER_ID)
            self.assertEqual(title2, "平谊美国预约送仓通知（1票/2条）")
            self.assertIn("**预约11.28送仓**", text2)
            self.assertIn("**预约12.2送仓**", text2)

            # 第三轮：两人两条都已推过，不再推送
            notifier_none = MagicMock()
            with (
                patch("apps.track_notify.appointment_notify.DingTalkNotableClient", return_value=table_mock),
                patch("apps.track_notify.appointment_notify.PingyiClient", return_value=py_mock),
                patch("apps.cp_bot.api.dingtalk_client.DingTalkNotifier", return_value=notifier_none),
            ):
                stats3 = run_appointment_once(cfg, dry_run=False)

            self.assertEqual(stats3["new_messages"], 0)
            self.assertEqual(stats3["sent"], 0)
            notifier_none.send_user_markdown.assert_not_called()

    def test_query_and_table_errors_sent_only_to_kepengxiang(self):
        rows = [
            _row(rid="r1", fba_codes=["FBA19ERR"]),
            _row(rid="r2", fba_codes=["FBA19NONE"]),
        ]
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            table_mock = MagicMock()
            table_mock.iter_all_rows.return_value = rows
            py_mock = MagicMock()
            py_mock.get_track.side_effect = lambda code: (
                (_ for _ in ()).throw(TimeoutError("pingyi timeout"))
                if code == "FBA19ERR"
                else None
            )
            notifier_err = MagicMock()
            with (
                patch("apps.track_notify.appointment_notify.DingTalkNotableClient", return_value=table_mock),
                patch("apps.track_notify.appointment_notify.PingyiClient", return_value=py_mock),
                patch("apps.cp_bot.api.dingtalk_client.DingTalkNotifier", return_value=notifier_err),
            ):
                stats = run_appointment_once(cfg, dry_run=False)

            self.assertEqual(stats["query_errors"], 1)
            self.assertEqual(stats["no_track"], 1)
            self.assertEqual(stats["error_alerts"], 1)
            notifier_err.send_user_markdown.assert_called_once()
            uid, title, text = notifier_err.send_user_markdown.call_args.args
            self.assertEqual(uid, KEPENGXIANG_USER_ID)
            self.assertIn("平谊预约送仓报错", title)
            self.assertIn("FBA19ERR 平谊轨迹查询失败：pingyi timeout", text)
            self.assertIn("FBA19NONE 平谊未查到轨迹", text)

            # 读多维表直接异常也推给柯鹏翔
            table_mock.iter_all_rows.side_effect = RuntimeError("notable down")
            notifier_fatal = MagicMock()
            with (
                patch("apps.track_notify.appointment_notify.DingTalkNotableClient", return_value=table_mock),
                patch("apps.track_notify.appointment_notify.PingyiClient", return_value=py_mock),
                patch("apps.cp_bot.api.dingtalk_client.DingTalkNotifier", return_value=notifier_fatal),
            ):
                with self.assertRaises(RuntimeError):
                    run_appointment_once(cfg, dry_run=False)

            notifier_fatal.send_user_markdown.assert_called_once()
            uid2, title2, text2 = notifier_fatal.send_user_markdown.call_args.args
            self.assertEqual(uid2, KEPENGXIANG_USER_ID)
            self.assertIn("平谊预约送仓报错", title2)
            self.assertIn("任务执行异常：notable down", text2)

    def test_dry_run_does_not_mark_state(self):
        rows = [_row(rid="r1", fba_codes=["FBA19QNYSY52"])]
        shipment = TrackShipment(
            reference_no="FBA19QNYSY52",
            tracking_no="PY1",
            destination_country="US",
            track_status="",
            track_status_name="",
            events=[_ev("2026-10-22 17:35:08", "预约10.26送仓")],
        )
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            table_mock = MagicMock()
            table_mock.iter_all_rows.return_value = rows
            py_mock = MagicMock()
            py_mock.get_track.return_value = shipment
            with (
                patch("apps.track_notify.appointment_notify.DingTalkNotableClient", return_value=table_mock),
                patch("apps.track_notify.appointment_notify.PingyiClient", return_value=py_mock),
            ):
                stats = run_appointment_once(cfg, dry_run=True)
            self.assertEqual(stats["new_messages"], 1)
            self.assertEqual(stats["sent"], 0)
            store = AppointmentStore(cfg.state_dir / "pingyi_appointment.sqlite3")
            self.assertFalse(
                store.has_notified("FBA19QNYSY52", "预约10.26送仓", YUANHAORAN_USER_ID)
            )
            self.assertFalse(
                store.has_notified("FBA19QNYSY52", "预约10.26送仓", KEPENGXIANG_USER_ID)
            )
            store.close()


class ScheduleTests(unittest.TestCase):
    def test_next_appointment_run_at_daily_1730(self):
        before = datetime(2026, 12, 30, 17, 29, 0, tzinfo=CST)
        self.assertEqual(
            next_appointment_run_at(before, last_run_ymd=None),
            datetime(2026, 12, 30, 17, 30, 0, tzinfo=CST),
        )
        late_unrun = datetime(2026, 12, 30, 17, 35, 0, tzinfo=CST)
        self.assertEqual(next_appointment_run_at(late_unrun, last_run_ymd=None), late_unrun)
        self.assertEqual(
            next_appointment_run_at(late_unrun, last_run_ymd="2026-12-30"),
            datetime(2026, 12, 31, 17, 30, 0, tzinfo=CST),
        )


if __name__ == "__main__":
    unittest.main()
