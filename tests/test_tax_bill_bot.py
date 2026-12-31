from __future__ import annotations

import asyncio
import base64
import io
import json
import time
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from apps.tax_bill_bot.baosen_client import BaosenClient, _encode_url
from apps.tax_bill_bot.handler import TaxBillBotHandler
from apps.tax_bill_bot.service import DownloadedFile, OrderTaxResult, TaxBillService, parse_order_numbers
from apps.track_notify.meitong_client import MeitongClient


def _make_jwt(exp: int) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"HS256"}').rstrip(b"=").decode("ascii")
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode("utf-8")).rstrip(b"=").decode("ascii")
    return f"{header}.{payload}.sig"


def _make_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("1798708619974-订单附件信息/", b"")
        for name, content in entries.items():
            zf.writestr(f"1798708619974-订单附件信息/{name}", content)
    return buf.getvalue()


class FakeResp:
    def __init__(self, status_code: int, payload: object = None, content: bytes | None = None):
        self.status_code = status_code
        if content is not None:
            self.content = content
            self.text = ""
        else:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.content = raw
            self.text = raw.decode("utf-8")


class BaosenClientTests(unittest.TestCase):
    def test_encode_url_escapes_non_ascii_path(self):
        url = _encode_url("https://www.baosencloud.com/profile/download/123-订单附件信息.zip")
        self.assertEqual(
            url,
            "https://www.baosencloud.com/profile/download/123-%E8%AE%A2%E5%8D%95%E9%99%84%E4%BB%B6%E4%BF%A1%E6%81%AF.zip",
        )

    def test_find_order_exact_match_and_missing(self):
        client = BaosenClient("518104", "secret")
        client._token = _make_jwt(int(time.time()) + 3600)
        client._token_expire_at = time.time() + 3600

        with patch.object(
            client,
            "_request_bytes",
            return_value=json.dumps(
                {"code": 200, "rows": [{"orderSn": "HZNL26012926", "cusOrderNumber": "26LT041"}]}
            ).encode("utf-8"),
        ):
            row = client.find_order("hznl26012926")
            self.assertIsNotNone(row)
            self.assertEqual(row["orderSn"], "HZNL26012926")

        with patch.object(
            client,
            "_request_bytes",
            return_value=json.dumps({"code": 200, "rows": []}).encode("utf-8"),
        ):
            self.assertIsNone(client.find_order("MISSING"))

    def test_download_order_attachments_unpacks_and_caches(self):
        client = BaosenClient("518104", "secret", cache_ttl_sec=35.0)
        client._token = _make_jwt(int(time.time()) + 3600)
        client._token_expire_at = time.time() + 3600
        zip_bytes = _make_zip({"税单.pdf": b"%PDF-1.4", "POD.png": b"PNGDATA"})

        calls: list[tuple[str, str]] = []

        def fake_request(method, url, *, json_body=None, headers=None):
            calls.append((method, url))
            if url.endswith("/batchDownLoad"):
                return json.dumps(
                    {
                        "code": 200,
                        "msg": "下载成功",
                        "data": {"url": "https://www.baosencloud.com/profile/download/1-订单附件信息.zip"},
                    }
                ).encode("utf-8")
            return zip_bytes

        with patch.object(client, "_request_bytes", side_effect=fake_request):
            files1 = client.download_order_attachments("HZNL26012926")
            files2 = client.download_order_attachments("HZNL26012926")

        self.assertEqual(len(calls), 2)
        self.assertEqual(files1, [("税单.pdf", b"%PDF-1.4"), ("POD.png", b"PNGDATA")])
        self.assertEqual(files2, files1)

    def test_download_no_attachments_returns_empty_list(self):
        client = BaosenClient("518104", "secret")
        client._token = _make_jwt(int(time.time()) + 3600)
        client._token_expire_at = time.time() + 3600

        with patch.object(
            client,
            "_request_bytes",
            return_value=json.dumps({"code": 500, "msg": "无附件信息！"}).encode("utf-8"),
        ):
            self.assertEqual(client.download_order_attachments("HZNL26012926"), [])


class TaxBillServiceTests(unittest.TestCase):
    def test_parse_order_numbers(self):
        self.assertEqual(
            parse_order_numbers(" SHZK2608079178, hznl26012926\nSHZK2608079178；FBA123、456 "),
            ["SHZK2608079178", "hznl26012926", "FBA123", "456"],
        )

    def test_meitong_filters_tax_bill_only(self):
        mt = MagicMock(spec=MeitongClient)
        mt.get_order_info.return_value = {
            "orderNo": "SHZK2608079178",
            "fileList": [
                {"fileName": "POD.pdf", "fileUrl": "https://oss/pod.pdf", "fileTypeName": "POD", "busChildType": "pod"},
                {"fileName": "SHZK2608079178.pdf", "fileUrl": "https://oss/tax.pdf", "fileTypeName": "税金单", "busChildType": "tax_bill"},
            ],
        }
        bs = MagicMock(spec=BaosenClient)
        svc = TaxBillService(meitong=mt, baosen=bs)

        with patch("apps.tax_bill_bot.service._download_direct", return_value=b"%PDF-TAX") as dl:
            res = svc.fetch_for_order("SHZK2608079178")

        dl.assert_called_once_with("https://oss/tax.pdf", timeout_sec=60.0)
        bs.find_order.assert_not_called()
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.carrier, "美通")
        self.assertEqual(res.files, (DownloadedFile("SHZK2608079178.pdf", b"%PDF-TAX"),))

    def test_meitong_without_tax_bill_reports_existing_types(self):
        mt = MagicMock(spec=MeitongClient)
        mt.get_order_info.return_value = {
            "orderNo": "SHZK001",
            "fileList": [
                {"fileName": "a.pdf", "fileUrl": "https://oss/a.pdf", "fileTypeName": "POD", "busChildType": "pod"},
            ],
        }
        bs = MagicMock(spec=BaosenClient)
        svc = TaxBillService(meitong=mt, baosen=bs)

        res = svc.fetch_for_order("SHZK001")
        self.assertEqual(res.status, "no_tax_bill")
        self.assertIn("POD", res.message)
        bs.find_order.assert_not_called()

    def test_falls_back_to_baosen_and_returns_all_attachments(self):
        mt = MagicMock(spec=MeitongClient)
        mt.get_order_info.return_value = None
        bs = MagicMock(spec=BaosenClient)
        bs.find_order.return_value = {"orderSn": "HZNL26012926"}
        bs.download_order_attachments.return_value = [
            ("1客户报关资料.pdf", b"%PDF-1"),
            ("2税单.pdf", b"%PDF-2"),
        ]
        svc = TaxBillService(meitong=mt, baosen=bs)

        res = svc.fetch_for_order("HZNL26012926")
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.carrier, "堡森")
        self.assertEqual(len(res.files), 2)

    def test_error_on_one_carrier_not_masked_as_not_found(self):
        mt = MagicMock(spec=MeitongClient)
        mt.get_order_info.side_effect = RuntimeError("timeout")
        bs = MagicMock(spec=BaosenClient)
        bs.find_order.return_value = None
        svc = TaxBillService(meitong=mt, baosen=bs)

        res = svc.fetch_for_order("SHZK001")
        self.assertEqual(res.status, "error")
        self.assertIn("timeout", res.message)


class TaxBillHandlerTests(unittest.TestCase):
    def test_handler_sends_files_and_summarizes_missing(self):
        svc = MagicMock(spec=TaxBillService)
        svc.fetch_for_order.side_effect = [
            OrderTaxResult(
                order_no="SHZK2608079178",
                carrier="美通",
                status="ok",
                files=(DownloadedFile("SHZK2608079178.pdf", b"%PDF"),),
            ),
            OrderTaxResult(
                order_no="MISSING1",
                carrier="",
                status="not_found",
                message="MISSING1：美通和堡森均未查到该订单",
            ),
        ]
        handler = TaxBillBotHandler(service=svc, config=SimpleNamespace(robot_code="rc"))
        handler._send_file = AsyncMock()
        handler._send_text = AsyncMock()

        cb = SimpleNamespace(
            data={
                "senderStaffId": "u1",
                "msgId": "m1",
                "text": {"content": "SHZK2608079178\nMISSING1"},
            }
        )
        asyncio.run(handler.process(cb))

        handler._send_file.assert_awaited_once_with("u1", "SHZK2608079178.pdf", b"%PDF")
        handler._send_text.assert_awaited_once()
        summary = handler._send_text.call_args.args[1]
        self.assertIn("已发送 1 个文件", summary)
        self.assertIn("MISSING1", summary)

        # 重复消息去重
        asyncio.run(handler.process(cb))
        self.assertEqual(svc.fetch_for_order.call_count, 2)


if __name__ == "__main__":
    unittest.main()
