from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import requests

from apps.track_notify.meitong_client import DEFAULT_BASE_URL as MEITONG_DEFAULT_URL
from apps.track_notify.meitong_client import MeitongClient

from .baosen_client import DEFAULT_BASE_URL as BAOSEN_DEFAULT_URL
from .baosen_client import BaosenClient

_SPLIT_RE = re.compile(r"[\s,，;；、]+")


@dataclass(frozen=True)
class DownloadedFile:
    file_name: str
    content: bytes


@dataclass(frozen=True)
class OrderTaxResult:
    order_no: str
    carrier: str
    status: Literal["ok", "no_tax_bill", "no_attachments", "not_found", "error"]
    files: tuple[DownloadedFile, ...] = ()
    message: str = ""


def parse_order_numbers(text: str) -> list[str]:
    """从用户输入文本中提取去重后的物流单号列表。"""
    seen: set[str] = set()
    out: list[str] = []
    for token in _SPLIT_RE.split((text or "").strip()):
        cleaned = token.strip()
        if not cleaned:
            continue
        key = cleaned.upper()
        if key in seen:
            continue
        seen.add(key)
        out.append(cleaned)
    return out


def _is_meitong_tax_file(item: dict) -> bool:
    bus_type = str(item.get("busChildType") or "").strip().lower()
    type_name = str(item.get("fileTypeName") or "").strip()
    return bus_type == "tax_bill" or "税" in type_name


def _safe_file_name(raw_name: str, fallback: str) -> str:
    name = Path(str(raw_name or "").strip()).name
    if not name or name in {".", ".."}:
        return fallback
    return name


def _download_direct(url: str, *, timeout_sec: float = 60.0) -> bytes:
    with requests.Session() as session:
        session.trust_env = False
        resp = session.get(url, timeout=timeout_sec)
        resp.raise_for_status()
        return resp.content


class TaxBillService:
    """统一查询美通（税金单附件）与堡森（全部订单附件）。"""

    def __init__(
        self,
        *,
        meitong: MeitongClient | None = None,
        baosen: BaosenClient | None = None,
        download_timeout_sec: float = 60.0,
    ) -> None:
        self.meitong = meitong
        self.baosen = baosen
        self.download_timeout_sec = max(5.0, float(download_timeout_sec))

    @classmethod
    def from_env(cls) -> "TaxBillService":
        mt_user = os.getenv("MEITONG_USERNAME", "").strip()
        mt_pass = os.getenv("MEITONG_PASSWORD", "").strip()
        mt_url = (os.getenv("MEITONG_BASE_URL") or MEITONG_DEFAULT_URL).strip()
        mt_timeout = float((os.getenv("MEITONG_TIMEOUT_SEC") or "30").strip())
        mt_retries = int((os.getenv("MEITONG_RETRIES") or "2").strip())
        meitong = (
            MeitongClient(
                mt_user,
                mt_pass,
                base_url=mt_url,
                timeout_sec=mt_timeout,
                retries=mt_retries,
            )
            if mt_user and mt_pass
            else None
        )

        bs_id = os.getenv("BAOSEN_APP_ID", "").strip()
        bs_secret = os.getenv("BAOSEN_APP_SECRET", "").strip()
        bs_url = (os.getenv("BAOSEN_BASE_URL") or BAOSEN_DEFAULT_URL).strip()
        bs_timeout = float((os.getenv("BAOSEN_TIMEOUT_SEC") or "30").strip())
        bs_retries = int((os.getenv("BAOSEN_RETRIES") or "2").strip())
        baosen = (
            BaosenClient(
                bs_id,
                bs_secret,
                base_url=bs_url,
                timeout_sec=bs_timeout,
                retries=bs_retries,
            )
            if bs_id and bs_secret
            else None
        )
        return cls(meitong=meitong, baosen=baosen)

    @property
    def is_configured(self) -> bool:
        return self.meitong is not None or self.baosen is not None

    def fetch_for_order(self, order_no: str) -> OrderTaxResult:
        order_no = (order_no or "").strip()
        if not order_no:
            return OrderTaxResult(order_no="", carrier="", status="not_found", message="单号为空")
        if not self.is_configured:
            return OrderTaxResult(
                order_no=order_no,
                carrier="",
                status="error",
                message="未配置美通或堡森 API 账号，请检查环境变量",
            )

        errors: list[str] = []

        if self.meitong is not None:
            try:
                mt_result = self._fetch_meitong(order_no)
            except Exception as exc:
                errors.append(f"美通：{exc}")
            else:
                if mt_result is not None:
                    return mt_result

        if self.baosen is not None:
            try:
                bs_result = self._fetch_baosen(order_no)
            except Exception as exc:
                errors.append(f"堡森：{exc}")
            else:
                if bs_result is not None:
                    return bs_result

        if errors:
            return OrderTaxResult(
                order_no=order_no,
                carrier="",
                status="error",
                message=f"{order_no} 查询失败：{'；'.join(errors)}",
            )
        return OrderTaxResult(
            order_no=order_no,
            carrier="",
            status="not_found",
            message=f"{order_no}：美通和堡森均未查到该订单",
        )

    def _fetch_meitong(self, order_no: str) -> OrderTaxResult | None:
        assert self.meitong is not None
        info = self.meitong.get_order_info(order_no)
        if info is None:
            return None
        file_list = [item for item in (info.get("fileList") or []) if isinstance(item, dict)]
        tax_items = [item for item in file_list if _is_meitong_tax_file(item) and item.get("fileUrl")]
        if not tax_items:
            if not file_list:
                return OrderTaxResult(
                    order_no=order_no,
                    carrier="美通",
                    status="no_attachments",
                    message=f"{order_no}（美通）：订单暂无附件",
                )
            existing = "、".join(
                dict.fromkeys(
                    str(item.get("fileTypeName") or item.get("fileName") or "未知附件").strip()
                    for item in file_list
                )
            )
            return OrderTaxResult(
                order_no=order_no,
                carrier="美通",
                status="no_tax_bill",
                message=f"{order_no}（美通）：暂未上传税金单（当前附件：{existing}）",
            )

        downloaded: list[DownloadedFile] = []
        for idx, item in enumerate(tax_items, start=1):
            url = str(item.get("fileUrl") or "").strip()
            name = _safe_file_name(str(item.get("fileName") or ""), f"{order_no}_税单_{idx}.pdf")
            content = _download_direct(url, timeout_sec=self.download_timeout_sec)
            downloaded.append(DownloadedFile(file_name=name, content=content))
        return OrderTaxResult(
            order_no=order_no,
            carrier="美通",
            status="ok",
            files=tuple(downloaded),
        )

    def _fetch_baosen(self, order_no: str) -> OrderTaxResult | None:
        assert self.baosen is not None
        order = self.baosen.find_order(order_no)
        if order is None:
            return None
        canonical_sn = str(order.get("orderSn") or order_no).strip()
        raw_files = self.baosen.download_order_attachments(canonical_sn)
        if not raw_files:
            return OrderTaxResult(
                order_no=order_no,
                carrier="堡森",
                status="no_attachments",
                message=f"{order_no}（堡森）：订单暂无附件",
            )
        downloaded = tuple(
            DownloadedFile(
                file_name=_safe_file_name(name, f"{canonical_sn}_附件_{idx}"),
                content=content,
            )
            for idx, (name, content) in enumerate(raw_files, start=1)
        )
        return OrderTaxResult(
            order_no=order_no,
            carrier="堡森",
            status="ok",
            files=downloaded,
        )
