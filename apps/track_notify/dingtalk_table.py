from __future__ import annotations

import json
import logging
import random
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from shared.dingtalk_token import get_access_token as shared_get_access_token


CST = timezone(timedelta(hours=8))
_log = logging.getLogger("track_notify")

# 瞬态网络/SSL：重试后仍失败再抛
_RETRYABLE = (
    TimeoutError,
    socket.timeout,
    ssl.SSLError,
    ConnectionError,
    urllib.error.URLError,
)


@dataclass
class TableRow:
    record_id: str
    invoice_no: str
    brand: str
    country: str
    carrier: str
    fba_codes: list[str]
    logistics_nos: list[str]
    eta_date: date | None
    delivered_at: date | None
    shipped_at: date | None = None  # 发货时间：钉钉毫秒时间戳 → date
    actual_sail_at: date | None = None  # 实际开船：钉钉毫秒时间戳 → date
    actual_arrived_at: date | None = None  # 实际到港时间：钉钉毫秒时间戳 → date
    owners: list[dict[str, str]] = field(default_factory=list)
    channel: str = ""
    site: str = ""
    has_actual_arrived: bool = False  # 兼容非时间戳文本填写的实际到港时间
    has_delivered: bool = False  # 兼容非时间戳文本填写的实际送仓时间

    @property
    def owner_names(self) -> str:
        return ",".join(o.get("name") or o.get("unionId") or "" for o in self.owners)


def _field_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        return str(value.get("name") or value.get("id") or "").strip()
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict):
                parts.append(str(item.get("name") or item.get("unionId") or item.get("id") or ""))
            else:
                parts.append(str(item))
        return "\n".join(p for p in parts if p).strip()
    return str(value).strip()


def _split_codes(raw: Any) -> list[str]:
    text = _field_text(raw)
    if not text:
        return []
    out: list[str] = []
    for line in text.replace(",", "\n").replace("，", "\n").replace(";", "\n").splitlines():
        code = line.strip()
        if code and code not in out:
            out.append(code)
    return out


def _ts_to_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    try:
        n = int(value)
        if n > 10_000_000_000:
            n //= 1000
        return datetime.fromtimestamp(n, tz=CST).date()
    except (TypeError, ValueError, OSError):
        return None


def _owners(value: Any) -> list[dict[str, str]]:
    if not value:
        return []
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        return []
    result = []
    for item in value:
        if not isinstance(item, dict):
            continue
        union_id = str(item.get("unionId") or item.get("unionid") or "").strip()
        name = str(item.get("name") or "").strip()
        if union_id or name:
            result.append({"unionId": union_id, "name": name})
    return result


class DingTalkNotableClient:
    def __init__(
        self,
        app_key: str,
        app_secret: str,
        *,
        operator_union_id: str,
        api_base_url: str = "https://api.dingtalk.com",
        timeout_sec: float = 60,
        max_retries: int = 4,
    ) -> None:
        if not app_key or not app_secret:
            raise ValueError("dingtalk app key/secret required")
        if not operator_union_id:
            raise ValueError("operator_union_id required")
        self.app_key = app_key
        self.app_secret = app_secret
        self.operator_union_id = operator_union_id
        self.api_base_url = api_base_url.rstrip("/")
        self.timeout_sec = timeout_sec
        self.max_retries = max(1, max_retries)

    def get_access_token(self) -> str:
        return shared_get_access_token(
            self.app_key,
            self.app_secret,
            api_base_url=self.api_base_url,
        )

    def _request(
        self,
        method: str,
        url: str,
        body: dict[str, Any] | None = None,
        *,
        auth: bool = True,
    ) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["x-acs-dingtalk-access-token"] = self.get_access_token()
        raw = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        last_exc: BaseException | None = None
        for attempt in range(1, self.max_retries + 1):
            req = urllib.request.Request(url, data=raw, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                    text = resp.read().decode("utf-8", errors="replace")
                if not text:
                    return {}
                data = json.loads(text)
                if not isinstance(data, dict):
                    raise RuntimeError(f"unexpected response: {type(data)}")
                return data
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")
                # 5xx / 429 与钉钉 QPS 限流（HTTP 403 QpsLimitForApi）可退避重试；其余 4xx 直接失败
                is_qps_limit = exc.code == 403 and "QpsLimit" in detail
                if (exc.code in (429, 500, 502, 503, 504) or is_qps_limit) and attempt < self.max_retries:
                    sleep_sec = min(30.0, 2.0 ** attempt) + random.uniform(0.2, 1.0)
                    _log.warning(
                        "dingtalk HTTP %s retry %s/%s sleep=%.1fs: %s",
                        exc.code,
                        attempt,
                        self.max_retries,
                        sleep_sec,
                        detail[:200],
                    )
                    time.sleep(sleep_sec)
                    last_exc = exc
                    continue
                raise RuntimeError(f"dingtalk HTTP {exc.code}: {detail}") from exc
            except _RETRYABLE as exc:
                last_exc = exc
                if attempt >= self.max_retries:
                    break
                sleep_sec = min(30.0, 2.0 ** attempt)
                _log.warning(
                    "dingtalk network retry %s/%s sleep=%.0fs: %s",
                    attempt,
                    self.max_retries,
                    sleep_sec,
                    exc,
                )
                time.sleep(sleep_sec)
        raise RuntimeError(f"dingtalk request failed after {self.max_retries} tries: {last_exc}") from last_exc

    def list_all_records(self, doc_key: str, sheet_id: str, view_id: str = "") -> list[dict[str, Any]]:
        op = urllib.parse.quote(self.operator_union_id)
        url = f"{self.api_base_url}/v1.0/notable/bases/{doc_key}/sheets/{sheet_id}/records/list?operatorId={op}"
        records: list[dict[str, Any]] = []
        next_token: str | None = None
        while True:
            body: dict[str, Any] = {"maxResults": 100}
            if view_id:
                body["viewId"] = view_id
            if next_token:
                body["nextToken"] = next_token
            data = self._request("POST", url, body)
            batch = data.get("records") or data.get("value") or []
            records.extend(batch)
            next_token = data.get("nextToken") or data.get("next_token")
            if not next_token or not batch:
                break
            time.sleep(0.15)
        return records

    def update_records(
        self,
        doc_key: str,
        sheet_id: str,
        updates: list[tuple[str, dict[str, Any]]],
        *,
        batch_size: int = 50,
    ) -> list[str]:
        """批量更新多维表记录字段；仅传需要修改的列名和值。"""
        clean = [
            (str(rid).strip(), dict(fields))
            for rid, fields in updates
            if str(rid).strip() and fields
        ]
        if not clean:
            return []
        op = urllib.parse.quote(self.operator_union_id)
        url = f"{self.api_base_url}/v1.0/notable/bases/{doc_key}/sheets/{sheet_id}/records?operatorId={op}"
        updated_ids: list[str] = []
        step = max(1, int(batch_size))
        for start in range(0, len(clean), step):
            chunk = clean[start : start + step]
            body = {
                "records": [
                    {"id": rid, "fields": fields}
                    for rid, fields in chunk
                ]
            }
            data = self._request("PUT", url, body)
            ids = data.get("recordIds") or [rid for rid, _ in chunk]
            updated_ids.extend(str(i) for i in ids)
        return updated_ids

    def _raw_to_row(self, raw: dict[str, Any]) -> TableRow:
        fields = raw.get("fields") or {}
        eta = _ts_to_date(fields.get("预计船期"))
        delivered_raw = fields.get("实际送仓时间")
        delivered = _ts_to_date(delivered_raw)
        arrived_raw = fields.get("实际到港时间")
        arrived = _ts_to_date(arrived_raw)
        return TableRow(
            record_id=str(raw.get("id") or ""),
            invoice_no=_field_text(fields.get("发票号")),
            brand=_field_text(fields.get("品牌")),
            country=_field_text(fields.get("国家")),
            carrier=_field_text(fields.get("货代公司")),
            fba_codes=_split_codes(fields.get("FBA编码")),
            logistics_nos=_split_codes(fields.get("物流编号")),
            eta_date=eta,
            delivered_at=delivered,
            shipped_at=_ts_to_date(fields.get("发货时间")),
            actual_sail_at=_ts_to_date(fields.get("实际开船")),
            actual_arrived_at=arrived,
            owners=_owners(fields.get("负责人")),
            channel=_field_text(fields.get("出运渠道")),
            site=_field_text(fields.get("站点")),
            has_actual_arrived=arrived is not None or bool(_field_text(arrived_raw)),
            has_delivered=delivered is not None or bool(_field_text(delivered_raw)),
        )

    def iter_all_rows(
        self,
        doc_key: str,
        sheet_id: str,
        view_id: str = "",
    ) -> list[TableRow]:
        """读取全部记录并转为 TableRow，不做业务筛选。"""
        return [
            self._raw_to_row(raw)
            for raw in self.list_all_records(doc_key, sheet_id, view_id)
        ]

    def iter_candidate_rows(
        self,
        doc_key: str,
        sheet_id: str,
        view_id: str = "",
        *,
        carrier_keyword: str = "",
        carrier_keywords: tuple[str, ...] | list[str] | None = None,
        ship_year: int | None = 2026,
        today: date | None = None,
    ) -> list[TableRow]:
        """
        筛选：
        - 发货时间年份 = ship_year（列「发货时间」为毫秒时间戳 int；None 表示不限年）
        - 预计船期≤今天或空白，且实际送仓时间为空
        - 货代命中 keywords 任一
        """
        today = today or datetime.now(tz=CST).date()
        if carrier_keywords is None:
            keywords = (carrier_keyword,) if carrier_keyword else ("平谊", "龙舟", "美通", "堡森", "盈和")
        else:
            keywords = tuple(k for k in carrier_keywords if k)
            if not keywords and carrier_keyword:
                keywords = (carrier_keyword,)
        rows: list[TableRow] = []
        for row in self.iter_all_rows(doc_key, sheet_id, view_id):
            if keywords and not any(k in row.carrier for k in keywords):
                continue
            if ship_year is not None:
                if row.shipped_at is None or row.shipped_at.year != ship_year:
                    continue
            if row.delivered_at is not None:
                continue
            if row.eta_date is not None and row.eta_date > today:
                continue
            rows.append(row)
        return rows
