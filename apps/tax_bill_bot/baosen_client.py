from __future__ import annotations

import base64
import io
import json
import threading
import time
import urllib.parse
import zipfile
from pathlib import Path
from typing import Any

import requests


DEFAULT_BASE_URL = "https://api.baosencloud.com/prod-api"
TOKEN_PATH = "/gettoken"
ORDER_EC_LIST_PATH = "/customer/api/orderEc/list"
BATCH_DOWNLOAD_PATH = "/customer/api/order/file/batchDownLoad"
DEFAULT_ORDER_TYPE = 4  # 电商头程订单
DEFAULT_TIMEOUT_SEC = 30.0
DEFAULT_RETRIES = 2
_DEFAULT_CACHE_TTL_SEC = 35.0
_MAX_CACHE_ENTRIES = 32
_NO_ATTACHMENTS_MARKERS = ("无附件信息",)
_RATE_LIMIT_MARKERS = ("请勿重复请求",)


def _jwt_exp(token: str) -> float | None:
    parts = token.split(".")
    if len(parts) < 2:
        return None
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        exp = payload.get("exp")
        return float(exp) if exp is not None else None
    except Exception:
        return None


def _encode_url(raw_url: str) -> str:
    parts = urllib.parse.urlsplit(raw_url.strip())
    return urllib.parse.urlunsplit(
        (
            parts.scheme,
            parts.netloc,
            urllib.parse.quote(parts.path, safe="/%"),
            parts.query,
            parts.fragment,
        )
    )


class BaosenClient:
    """堡森云开放平台客户端：gettoken + orderEc/list + order/file/batchDownLoad。"""

    def __init__(
        self,
        app_id: str,
        secret: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        user_type: str = "01",
        timeout_sec: float = DEFAULT_TIMEOUT_SEC,
        retries: int = DEFAULT_RETRIES,
        cache_ttl_sec: float = _DEFAULT_CACHE_TTL_SEC,
    ) -> None:
        if not app_id or not secret:
            raise ValueError("baosen app_id/secret required")
        self.app_id = app_id.strip()
        self.secret = secret.strip()
        self.base_url = base_url.rstrip("/")
        self.user_type = user_type.strip() or "01"
        self.timeout_sec = max(5.0, float(timeout_sec))
        self.retries = max(0, int(retries))
        self.cache_ttl_sec = max(0.0, float(cache_ttl_sec))
        self._lock = threading.Lock()
        self._token = ""
        self._token_expire_at = 0.0
        # 堡森 batchDownLoad 对同一参数 30s 内限流，短时缓存避免重复查询报错
        self._batch_cache: dict[tuple[str, int], tuple[float, list[tuple[str, bytes]]]] = {}

    def find_order(self, order_sn: str) -> dict[str, Any] | None:
        """按堡森系统单号（orderSn）查询头程订单，不存在返回 None。"""
        order_sn = (order_sn or "").strip()
        if not order_sn:
            raise ValueError("order_sn required")
        body = self._post_json(
            ORDER_EC_LIST_PATH,
            {"pageNum": 1, "pageSize": 5, "orderSn": order_sn},
        )
        code = int(body.get("code") or 200)
        if code != 200:
            raise RuntimeError(f"baosen orderEc/list failed: {body.get('msg') or body}")
        rows = body.get("rows") or []
        if not isinstance(rows, list):
            return None
        target = order_sn.upper()
        for row in rows:
            if isinstance(row, dict) and str(row.get("orderSn") or "").strip().upper() == target:
                return row
        return None

    def download_order_attachments(
        self,
        order_sn: str,
        *,
        order_type: int = DEFAULT_ORDER_TYPE,
    ) -> list[tuple[str, bytes]]:
        """批量下载并解压堡森订单附件，返回 [(文件名, 字节内容), ...]。"""
        order_sn = (order_sn or "").strip()
        if not order_sn:
            raise ValueError("order_sn required")
        cache_key = (order_sn.upper(), int(order_type))
        cached = self._get_cached_batch(cache_key)
        if cached is not None:
            return cached

        body = self._post_json(
            BATCH_DOWNLOAD_PATH,
            {"orderSn": order_sn, "orderType": int(order_type)},
        )
        code = int(body.get("code") or 0)
        msg = str(body.get("msg") or body)
        if code != 200:
            if any(marker in msg for marker in _NO_ATTACHMENTS_MARKERS):
                self._put_cached_batch(cache_key, [])
                return []
            if any(marker in msg for marker in _RATE_LIMIT_MARKERS):
                raise RuntimeError("堡森接口限流（同一单号 30 秒内请勿重复请求），请稍后再试")
            raise RuntimeError(f"baosen batchDownLoad failed: {msg}")

        data = body.get("data") or {}
        url = str(data.get("url") or "").strip() if isinstance(data, dict) else ""
        if not url:
            self._put_cached_batch(cache_key, [])
            return []

        zip_bytes = self._download_bytes(_encode_url(url))
        files = self._extract_zip_files(zip_bytes)
        self._put_cached_batch(cache_key, files)
        return files

    @staticmethod
    def _extract_zip_files(zip_bytes: bytes) -> list[tuple[str, bytes]]:
        out: list[tuple[str, bytes]] = []
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                name = Path(info.filename).name.strip()
                if not name or name in {".", ".."}:
                    continue
                out.append((name, zf.read(info.filename)))
        return out

    def _get_cached_batch(self, key: tuple[str, int]) -> list[tuple[str, bytes]] | None:
        if self.cache_ttl_sec <= 0:
            return None
        now = time.monotonic()
        with self._lock:
            entry = self._batch_cache.get(key)
            if not entry:
                return None
            expires_at, files = entry
            if now >= expires_at:
                self._batch_cache.pop(key, None)
                return None
            return list(files)

    def _put_cached_batch(self, key: tuple[str, int], files: list[tuple[str, bytes]]) -> None:
        if self.cache_ttl_sec <= 0:
            return
        now = time.monotonic()
        with self._lock:
            expired = [k for k, (exp, _) in self._batch_cache.items() if now >= exp]
            for k in expired:
                self._batch_cache.pop(k, None)
            while len(self._batch_cache) >= _MAX_CACHE_ENTRIES:
                oldest = next(iter(self._batch_cache))
                self._batch_cache.pop(oldest, None)
            self._batch_cache[key] = (now + self.cache_ttl_sec, list(files))

    def _ensure_token(self) -> str:
        with self._lock:
            if self._token and time.time() < self._token_expire_at - 60:
                return self._token
            data = self._request_json(
                "POST",
                f"{self.base_url}{TOKEN_PATH}",
                json_body={
                    "appId": self.app_id,
                    "secret": self.secret,
                    "userType": self.user_type,
                },
                headers={"Accept": "application/json"},
            )
            token = str(data.get("token") or "").strip()
            if not token or int(data.get("code") or 0) != 200:
                raise RuntimeError(f"baosen gettoken failed: {data.get('msg') or data}")
            self._token = token
            exp = _jwt_exp(token)
            self._token_expire_at = exp if exp else time.time() + 3600.0
            return token

    def _invalidate_token(self) -> None:
        with self._lock:
            self._token = ""
            self._token_expire_at = 0.0

    def _post_json(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        allow_refresh: bool = True,
    ) -> dict[str, Any]:
        token = self._ensure_token()
        try:
            data = self._request_json(
                "POST",
                f"{self.base_url}{path}",
                json_body=payload,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                },
            )
        except RuntimeError as exc:
            if allow_refresh and "HTTP 401" in str(exc):
                self._invalidate_token()
                return self._post_json(path, payload, allow_refresh=False)
            raise
        if allow_refresh and int(data.get("code") or 0) == 401:
            self._invalidate_token()
            return self._post_json(path, payload, allow_refresh=False)
        return data

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        json_body: dict[str, Any],
        headers: dict[str, str],
    ) -> dict[str, Any]:
        raw = self._request_bytes(method, url, json_body=json_body, headers=headers)
        if not raw:
            return {}
        data = json.loads(raw.decode("utf-8", errors="replace"))
        if not isinstance(data, dict):
            raise RuntimeError(f"baosen unexpected response type: {type(data)}")
        return data

    def _download_bytes(self, url: str) -> bytes:
        return self._request_bytes("GET", url, json_body=None, headers={})

    def _request_bytes(
        self,
        method: str,
        url: str,
        *,
        json_body: dict[str, Any] | None,
        headers: dict[str, str],
    ) -> bytes:
        attempts = self.retries + 1
        last_exc: BaseException | None = None
        for attempt in range(attempts):
            try:
                with requests.Session() as session:
                    session.trust_env = False
                    resp = session.request(
                        method,
                        url,
                        json=json_body,
                        headers=headers,
                        timeout=self.timeout_sec,
                    )
                if resp.status_code == 401:
                    raise RuntimeError(f"baosen HTTP 401: {resp.text[:300]}")
                if resp.status_code in {429, 500, 502, 503, 504} and attempt + 1 < attempts:
                    last_exc = RuntimeError(f"baosen HTTP {resp.status_code}: {resp.text[:300]}")
                    time.sleep(min(2.0 * (attempt + 1), 5.0))
                    continue
                if resp.status_code >= 400:
                    raise RuntimeError(f"baosen HTTP {resp.status_code}: {resp.text[:300]}")
                return resp.content
            except RuntimeError:
                raise
            except requests.RequestException as exc:
                last_exc = exc
                if attempt + 1 >= attempts:
                    raise RuntimeError(f"baosen request failed: {exc}") from exc
                time.sleep(min(2.0 * (attempt + 1), 5.0))
        assert last_exc is not None
        raise RuntimeError(f"baosen request failed: {last_exc}") from last_exc
