"""物流菜单 6：税单下载。发送物流单号（支持多个）→ 查询美通/堡森 → 逐个回传文件。"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
from typing import Optional, Tuple

import dingtalk_stream
from dingtalk_stream import AckMessage

from apps.split_bot.Bot.runtime import MessageDeduplicator
from apps.split_bot.Utils.dingtalk_api import (
    get_token,
    send_robot_private_file_message,
    send_robot_private_text_message,
)

from .service import TaxBillService, parse_order_numbers


def _guess_mime_type(file_name: str) -> str:
    guessed, _ = mimetypes.guess_type(file_name)
    return guessed or "application/octet-stream"


class TaxBillBotHandler(dingtalk_stream.ChatbotHandler):
    def __init__(
        self,
        logger: Optional[logging.Logger] = None,
        config: Optional[object] = None,
        service: Optional[TaxBillService] = None,
    ):
        super().__init__()
        self.logger = logger or logging.getLogger(__name__)
        self.config = config
        self._service = service
        self._deduplicator = MessageDeduplicator()
        self._job_semaphore = asyncio.Semaphore(1)

    @property
    def service(self) -> TaxBillService:
        if self._service is None:
            self._service = TaxBillService.from_env()
        return self._service

    async def process(self, callback: dingtalk_stream.CallbackMessage) -> Tuple[str, str]:
        incoming_message = dingtalk_stream.ChatbotMessage.from_dict(callback.data)
        user_id = incoming_message.sender_staff_id
        message_key = incoming_message.message_id or f"{user_id}:{incoming_message.create_at}"
        if self._deduplicator.seen(message_key):
            self.logger.info("tax bill: skip duplicate message %s", message_key)
            return AckMessage.STATUS_OK, "OK"
        try:
            await self._handle_message(user_id, incoming_message, callback.data)
        except Exception as exc:
            self.logger.exception("tax bill task failed")
            await self._send_text(user_id, f"税单下载失败：{exc}")
        return AckMessage.STATUS_OK, "OK"

    async def _handle_message(
        self,
        user_id: str,
        incoming_message: dingtalk_stream.ChatbotMessage,
        raw_payload: dict,
    ) -> None:
        text = self._extract_text(incoming_message, raw_payload)
        order_numbers = parse_order_numbers(text)
        if not order_numbers:
            await self._send_text(
                user_id,
                "请发送要下载税单的物流单号（支持美通、堡森），多个单号可用空格或换行分隔。",
            )
            return

        loop = asyncio.get_running_loop()
        sent_files = 0
        issues: list[str] = []

        async with self._job_semaphore:
            for order_no in order_numbers:
                try:
                    result = await loop.run_in_executor(None, self.service.fetch_for_order, order_no)
                except Exception as exc:
                    self.logger.exception("tax bill fetch failed order=%s", order_no)
                    issues.append(f"{order_no}：查询异常（{exc}）")
                    continue

                if result.status != "ok":
                    issues.append(result.message or f"{order_no}：未获取到税单")
                    continue

                for item in result.files:
                    try:
                        await self._send_file(user_id, item.file_name, item.content)
                        sent_files += 1
                        self.logger.info(
                            "tax bill sent user=%s carrier=%s order=%s file=%s",
                            user_id,
                            result.carrier,
                            order_no,
                            item.file_name,
                        )
                    except Exception as exc:
                        self.logger.exception(
                            "tax bill send failed order=%s file=%s", order_no, item.file_name
                        )
                        issues.append(f"{order_no}（{item.file_name}）：发送失败（{exc}）")

        if issues:
            header = f"已发送 {sent_files} 个文件；" if sent_files else ""
            await self._send_text(
                user_id,
                f"{header}以下单号未完成或未找到税单：\n" + "\n".join(f"- {line}" for line in issues),
            )

    def _extract_text(
        self,
        incoming_message: dingtalk_stream.ChatbotMessage,
        raw_payload: dict,
    ) -> str:
        try:
            parts = self.extract_text_from_incoming_message(incoming_message) or []
            joined = "\n".join(str(p).strip() for p in parts if str(p).strip()).strip()
            if joined:
                return joined
        except Exception:
            pass
        text_obj = raw_payload.get("text")
        if isinstance(text_obj, dict):
            return str(text_obj.get("content") or "").strip()
        if isinstance(text_obj, str):
            return text_obj.strip()
        return ""

    async def _send_text(self, user_id: str, message: str) -> None:
        token = await get_token(self.config)
        if token:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None, send_robot_private_text_message, token, self.config, [user_id], message
            )

    async def _send_file(self, user_id: str, file_name: str, content: bytes) -> None:
        token = await get_token(self.config)
        if not token:
            raise RuntimeError("无法获取钉钉 access token")
        mime_type = _guess_mime_type(file_name)
        loop = asyncio.get_running_loop()
        media_id = await loop.run_in_executor(
            None, self.dingtalk_client.upload_to_dingtalk, content, "file", file_name, mime_type
        )
        if not media_id:
            raise RuntimeError("文件上传到钉钉失败")
        result = await loop.run_in_executor(
            None, send_robot_private_file_message, token, self.config, [user_id], media_id, file_name
        )
        if not result:
            raise RuntimeError("文件消息发送失败")
