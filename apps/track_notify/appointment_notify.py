#!/usr/bin/env python
from __future__ import annotations

import argparse
import fcntl
import logging
import os
import random
import re
import sqlite3
import threading
import time
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from apps.track_notify.dingtalk_table import DingTalkNotableClient, TableRow
from apps.track_notify.owners import (
    JIAODANDAN_UNION_ID,
    KEPENGXIANG_USER_ID,
    YUANHAORAN_USER_ID,
    display_name,
)
from apps.track_notify.pingyi_client import PingyiClient, TrackShipment
from apps.track_notify.settings import TrackNotifyConfig, load_config_from_env
from shared.logging import setup_logger

CST = timezone(timedelta(hours=8))
APPOINTMENT_HOUR = 17
APPOINTMENT_MINUTE = 30
_APPOINTMENT_RE = re.compile(r"预约.*送仓")
_HIGHLIGHT_RE = re.compile(r"(跳约|预约[^,，。;；\n]{0,20}?送仓)")
_MAX_MARKDOWN_CHARS = 3500


def normalize_appointment_desc(desc: str) -> str:
    """规范化轨迹文本空白，避免双空格影响展示与去重。"""
    return " ".join((desc or "").split())


def is_appointment_delivery_desc(desc: str) -> bool:
    """匹配「预约...送仓」，排除「预约...提柜」等无关节点。"""
    return bool(_APPOINTMENT_RE.search(normalize_appointment_desc(desc)))


def extract_appointment_events(shipment: TrackShipment) -> list[tuple[str, str]]:
    """按时间正序提取命中「预约...送仓」的 (发生时间, 规范化内容)，单内同文案去重。"""
    out: list[tuple[str, str]] = []
    seen_desc: set[str] = set()
    for event in shipment.events:
        norm = normalize_appointment_desc(event.description)
        if not norm or not _APPOINTMENT_RE.search(norm):
            continue
        if norm in seen_desc:
            continue
        seen_desc.add(norm)
        out.append(((event.occur_date or "").strip(), norm))
    return out


def format_appointment_message(fba_code: str, norm_desc: str) -> str:
    code = (fba_code or "").strip()
    text = normalize_appointment_desc(norm_desc)
    return f"{code} {text}".strip()


def _highlight_appointment_desc(norm_desc: str) -> str:
    return _HIGHLIGHT_RE.sub(r"**\1**", normalize_appointment_desc(norm_desc))


def _format_occur_time(occur_date: str) -> str:
    text = (occur_date or "").strip()
    return text[:16] if len(text) >= 16 else text


def build_appointment_markdown_batches(
    items: list[tuple[str, str, str, str]],
    *,
    max_chars: int = _MAX_MARKDOWN_CHARS,
) -> list[tuple[str, str, list[tuple[str, str, str, str]]]]:
    """
    将待发送记录按 FBA 分组拼成钉钉 Markdown 卡片；超长时按 FBA 组切批。
    返回 [(title, markdown_text, chunk_items), ...]。
    """
    if not items:
        return []
    grouped: OrderedDict[str, list[tuple[str, str, str, str]]] = OrderedDict()
    for item in items:
        grouped.setdefault(item[0], []).append(item)

    sections: list[tuple[str, list[tuple[str, str, str, str]]]] = []
    for idx, (fba_code, group_items) in enumerate(grouped.items(), start=1):
        count_tag = f"（{len(group_items)}条）" if len(group_items) > 1 else ""
        lines = [f"**{idx}. {fba_code}**{count_tag}"]
        for _code, occur_date, norm_desc, _msg in group_items:
            ts = _format_occur_time(occur_date)
            desc_md = _highlight_appointment_desc(norm_desc)
            lines.append(f"- {ts} {desc_md}" if ts else f"- {desc_md}")
        sections.append(("\n".join(lines), group_items))

    chunks: list[list[tuple[str, list[tuple[str, str, str, str]]]]] = []
    current: list[tuple[str, list[tuple[str, str, str, str]]]] = []
    current_len = 0
    for sec_text, sec_items in sections:
        added = len(sec_text) + (7 if current else 60)
        if current and current_len + added > max_chars:
            chunks.append(current)
            current = [(sec_text, sec_items)]
            current_len = len(sec_text) + 60
        else:
            current.append((sec_text, sec_items))
            current_len += added
    if current:
        chunks.append(current)

    total_batches = len(chunks)
    out: list[tuple[str, str, list[tuple[str, str, str, str]]]] = []
    for batch_idx, chunk in enumerate(chunks, start=1):
        chunk_items = [it for _sec, sec_items in chunk for it in sec_items]
        fba_cnt = len(chunk)
        msg_cnt = len(chunk_items)
        suffix = f" [{batch_idx}/{total_batches}]" if total_batches > 1 else ""
        title = f"平谊美国预约送仓通知（{fba_cnt}票/{msg_cnt}条）{suffix}"
        header = f"### 📦 {title}"
        body = "\n\n---\n\n".join(sec_text for sec_text, _sec_items in chunk)
        out.append((title, f"{header}\n\n{body}", chunk_items))
    return out


def _is_jiaodandan(owners: list[dict[str, str]]) -> bool:
    for owner in owners:
        uid = (owner.get("unionId") or "").strip()
        name = (owner.get("name") or "").strip()
        if uid == JIAODANDAN_UNION_ID or "乔丹" in name:
            return True
    return False


def filter_appointment_fbas(rows: Iterable[TableRow]) -> list[str]:
    """
    严格按需求筛选多维表记录并提取 FBA* 编码（去重保序）：
    1. 国家 = 美国
    2. FBA编码以 FBA 开头
    3. 货代公司含 平谊
    4. 负责人 = 乔丹丹
    5. 实际到港时间：有
    6. 实际送仓时间：无
    """
    fbas: list[str] = []
    seen: set[str] = set()
    for row in rows:
        if (row.country or "").strip() != "美国":
            continue
        if "平谊" not in (row.carrier or ""):
            continue
        if not _is_jiaodandan(row.owners):
            continue
        if not (row.has_actual_arrived or row.actual_arrived_at is not None):
            continue
        if row.has_delivered or row.delivered_at is not None:
            continue
        for code in row.fba_codes:
            clean = (code or "").strip()
            if not clean.upper().startswith("FBA"):
                continue
            if clean not in seen:
                seen.add(clean)
                fbas.append(clean)
    return fbas


def appointment_user_ids() -> list[str]:
    raw = (os.getenv("PINGYI_APPOINTMENT_USER_IDS") or "").strip()
    if not raw:
        return [YUANHAORAN_USER_ID, KEPENGXIANG_USER_ID]
    ids = [p.strip() for p in raw.replace("，", ",").split(",") if p.strip()]
    return ids or [YUANHAORAN_USER_ID, KEPENGXIANG_USER_ID]


def appointment_enabled() -> bool:
    raw = (os.getenv("PINGYI_APPOINTMENT_ENABLED") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off", "n"}


class AppointmentStore:
    """平谊预约送仓推送去重库：按 (fba_code, norm_desc, user_id) 保证同信息对同一人只推一次。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS notified_appointments (
                fba_code TEXT NOT NULL,
                norm_desc TEXT NOT NULL,
                user_id TEXT NOT NULL,
                occur_date TEXT NOT NULL DEFAULT '',
                message TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (fba_code, norm_desc, user_id)
            )
            """
        )
        self._conn.commit()

    def has_notified(self, fba_code: str, norm_desc: str, user_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT 1 FROM notified_appointments
                WHERE fba_code=? AND norm_desc=? AND user_id=? LIMIT 1
                """,
                (fba_code, norm_desc, user_id),
            ).fetchone()
            return row is not None

    def mark_notified(
        self,
        fba_code: str,
        norm_desc: str,
        user_id: str,
        occur_date: str,
        message: str,
    ) -> bool:
        with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO notified_appointments (
                        fba_code, norm_desc, user_id, occur_date, message
                    )
                    VALUES (?,?,?,?,?)
                    """,
                    (fba_code, norm_desc, user_id, occur_date, message),
                )
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _create_notifier(config: TrackNotifyConfig, logger: logging.Logger):
    if not config.ding_client_id or not config.ding_client_secret or not config.ding_robot_code:
        logger.error("missing ding credentials/robot_code, cannot send appointment notifications")
        return None
    from apps.cp_bot.api.dingtalk_client import DingTalkNotifier

    return DingTalkNotifier(
        app_key=config.ding_client_id,
        app_secret=config.ding_client_secret,
        robot_code=config.ding_robot_code,
    )


def _send_notifications(
    pending: list[tuple[str, str, str, str, list[str]]],
    *,
    config: TrackNotifyConfig,
    store: AppointmentStore,
    dry_run: bool,
    logger: logging.Logger,
    errors: list[str],
) -> tuple[int, int]:
    if not pending:
        return 0, 0

    by_user: dict[str, list[tuple[str, str, str, str]]] = defaultdict(list)
    for fba_code, occur_date, norm_desc, message, uids in pending:
        for uid in uids:
            by_user[uid].append((fba_code, occur_date, norm_desc, message))

    if dry_run or not appointment_enabled():
        tag = "[dry-run]" if dry_run else "[disabled]"
        for uid, user_items in by_user.items():
            for title, md_text, chunk_items in build_appointment_markdown_batches(user_items):
                logger.info(
                    "%s appointment markdown to=%s items=%s title=%s\n%s",
                    tag,
                    uid,
                    len(chunk_items),
                    title,
                    md_text,
                )
        return 0, 0

    notifier = _create_notifier(config, logger)
    if notifier is None:
        errors.append("缺少钉钉机器人凭证（ding_client_id/secret/robot_code），无法推送预约送仓消息")
        return 0, sum(len(items) for items in by_user.values())

    sent = 0
    failed = 0
    for uid, user_items in by_user.items():
        for title, md_text, chunk_items in build_appointment_markdown_batches(user_items):
            try:
                notifier.send_user_markdown(uid, title, md_text)
            except Exception as exc:
                failed += len(chunk_items)
                fbas_str = ",".join(dict.fromkeys(it[0] for it in chunk_items))
                err = f"{fbas_str} 推送给 {display_name(uid)} 失败：{exc}"
                errors.append(err)
                logger.exception(
                    "appointment markdown send failed uid=%s fbas=%s: %s",
                    uid,
                    fbas_str,
                    exc,
                )
            else:
                for fba_code, occur_date, norm_desc, message in chunk_items:
                    store.mark_notified(fba_code, norm_desc, uid, occur_date, message)
                sent += len(chunk_items)
                logger.info(
                    "appointment markdown sent to=%s items=%s title=%s",
                    uid,
                    len(chunk_items),
                    title,
                )
    return sent, failed


def _send_error_summary(
    errors: list[str],
    *,
    config: TrackNotifyConfig,
    dry_run: bool,
    logger: logging.Logger,
) -> bool:
    if not errors:
        return False
    title = f"平谊预约送仓报错（{len(errors)}条）"
    text = f"### ⚠️ {title}\n\n" + "\n".join(f"- {e}" for e in errors)
    if dry_run or not appointment_enabled():
        tag = "[dry-run]" if dry_run else "[disabled]"
        logger.warning(
            "%s appointment error notify to=%s:\n%s",
            tag,
            KEPENGXIANG_USER_ID,
            text,
        )
        return False
    notifier = _create_notifier(config, logger)
    if notifier is None:
        return False
    try:
        notifier.send_user_markdown(KEPENGXIANG_USER_ID, title, text)
        logger.info("appointment error summary sent to=%s count=%s", KEPENGXIANG_USER_ID, len(errors))
        return True
    except Exception as exc:
        logger.exception("appointment error summary send failed: %s", exc)
        return False


def run_appointment_once(
    config: TrackNotifyConfig,
    *,
    dry_run: bool = False,
) -> dict[str, int]:
    logger = logging.getLogger("track_notify.appointment")
    errors: list[str] = []
    stats = {
        "table_rows": 0,
        "candidates": 0,
        "queried": 0,
        "query_errors": 0,
        "no_track": 0,
        "matched_events": 0,
        "new_messages": 0,
        "sent": 0,
        "send_failed": 0,
        "error_alerts": 0,
    }
    store: AppointmentStore | None = None
    try:
        if not config.pingyi_app_token or not config.pingyi_app_key:
            raise RuntimeError("Need PINGYI_APP_TOKEN and PINGYI_APP_KEY for appointment notify")

        table = DingTalkNotableClient(
            config.ding_client_id,
            config.ding_client_secret,
            operator_union_id=config.operator_union_id,
        )
        pingyi = PingyiClient(
            config.pingyi_app_token,
            config.pingyi_app_key,
            base_url=config.pingyi_base_url,
            timeout_sec=config.pingyi_timeout_sec,
            retries=config.pingyi_retries,
        )
        store = AppointmentStore(config.state_dir / "pingyi_appointment.sqlite3")

        rows = table.iter_all_rows(
            config.dingtalk_doc_key,
            config.dingtalk_sheet_id,
            config.dingtalk_view_id,
        )
        stats["table_rows"] = len(rows)
        fbas = filter_appointment_fbas(rows)
        stats["candidates"] = len(fbas)
        logger.info(
            "appointment candidates=%s (from table_rows=%s)",
            len(fbas),
            len(rows),
        )
        if not fbas:
            return stats

        shipments: dict[str, TrackShipment | None] = {}
        workers = max(1, min(config.query_workers, len(fbas)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {pool.submit(pingyi.get_track, code): code for code in fbas}
            for fut in as_completed(future_map):
                code = future_map[fut]
                stats["queried"] += 1
                try:
                    shipments[code] = fut.result()
                except Exception as exc:
                    stats["query_errors"] += 1
                    errors.append(f"{code} 平谊轨迹查询失败：{exc}")
                    logger.warning("appointment getTrack failed fba=%s: %s", code, exc)

        recipient_ids = appointment_user_ids()
        pending: list[tuple[str, str, str, str, list[str]]] = []
        for code in fbas:
            if code not in shipments:
                continue
            shipment = shipments[code]
            if shipment is None:
                stats["no_track"] += 1
                errors.append(f"{code} 平谊未查到轨迹")
                logger.warning("appointment no track fba=%s", code)
                continue
            events = extract_appointment_events(shipment)
            stats["matched_events"] += len(events)
            for occur_date, norm_desc in events:
                missing_uids = [
                    uid for uid in recipient_ids if not store.has_notified(code, norm_desc, uid)
                ]
                if not missing_uids:
                    continue
                msg = format_appointment_message(code, norm_desc)
                pending.append((code, occur_date, norm_desc, msg, missing_uids))

        stats["new_messages"] = len(pending)
        sent, failed = _send_notifications(
            pending,
            config=config,
            store=store,
            dry_run=dry_run,
            logger=logger,
            errors=errors,
        )
        stats["sent"] = sent
        stats["send_failed"] = failed
        if _send_error_summary(errors, config=config, dry_run=dry_run, logger=logger):
            stats["error_alerts"] = 1
        logger.info("appointment run done %s", stats)
        return stats
    except Exception as exc:
        errors.append(f"任务执行异常：{exc}")
        _send_error_summary(errors, config=config, dry_run=dry_run, logger=logger)
        raise
    finally:
        if store is not None:
            store.close()


def _acquire_lock(state_dir: Path):
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "appointment_notify.lock"
    fh = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    fh.seek(0)
    fh.truncate()
    fh.write(f"pid={os.getpid()} at={datetime.now(tz=CST).isoformat()}\n")
    fh.flush()
    return fh


def _release_lock(lock_fh) -> None:
    if lock_fh is None:
        return
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
    finally:
        lock_fh.close()


def _load_last_run_ymd(state_dir: Path) -> str | None:
    path = state_dir / "last_appointment_run.ymd"
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8").strip()[:10]
    return text or None


def _save_last_run_ymd(state_dir: Path, ymd: str) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "last_appointment_run.ymd").write_text(f"{ymd}\n", encoding="utf-8")


def next_appointment_run_at(
    now: datetime | None = None,
    *,
    last_run_ymd: str | None = None,
) -> datetime:
    """每天 17:30 Asia/Shanghai；若当日已过 17:30 且当日未成功跑过则立即补跑。"""
    now = now or datetime.now(tz=CST)
    today_ymd = now.strftime("%Y-%m-%d")
    today_slot = now.replace(
        hour=APPOINTMENT_HOUR,
        minute=APPOINTMENT_MINUTE,
        second=0,
        microsecond=0,
    )
    if now >= today_slot and last_run_ymd != today_ymd:
        return now
    if today_slot > now:
        return today_slot
    return today_slot + timedelta(days=1)


def run_appointment_daemon(*, dry_run: bool = False) -> None:
    logger = logging.getLogger("track_notify.appointment")
    logger.info(
        "pingyi appointment daemon started; schedule daily %02d:%02d Asia/Shanghai dry_run=%s",
        APPOINTMENT_HOUR,
        APPOINTMENT_MINUTE,
        dry_run,
    )
    boot_config = load_config_from_env()
    last_run_ymd = None if dry_run else _load_last_run_ymd(boot_config.state_dir)
    while True:
        now = datetime.now(tz=CST)
        target = next_appointment_run_at(now, last_run_ymd=last_run_ymd)
        sleep_sec = max(1.0, (target - now).total_seconds())
        if target > now:
            # 错开 17:30:00 整半点全局 API 洪峰，减少触发钉钉 QpsLimitForApi
            sleep_sec += random.uniform(12.0, 25.0)
        logger.info(
            "next appointment run at %s (sleep %.0fs) last_ok=%s",
            target.isoformat(timespec="seconds"),
            sleep_sec,
            last_run_ymd or "-",
        )
        deadline = time.monotonic() + sleep_sec
        while time.monotonic() < deadline:
            time.sleep(min(60.0, deadline - time.monotonic()))
        config = load_config_from_env()
        lock_fh = None if dry_run else _acquire_lock(config.state_dir)
        if not dry_run and lock_fh is None:
            logger.warning(
                "skip scheduled appointment run: another run holds lock %s",
                config.state_dir / "appointment_notify.lock",
            )
            time.sleep(61)
            continue
        try:
            stats = run_appointment_once(config, dry_run=dry_run)
            last_run_ymd = datetime.now(tz=CST).strftime("%Y-%m-%d")
            if not dry_run:
                _save_last_run_ymd(config.state_dir, last_run_ymd)
            logger.info("scheduled appointment run done %s", stats)
        except Exception:
            logger.exception("scheduled appointment run failed")
        finally:
            _release_lock(lock_fh)
        time.sleep(61)


def _query_numbers(numbers: list[str]) -> None:
    logger = logging.getLogger("track_notify.appointment")
    config = load_config_from_env()
    pingyi = PingyiClient(
        config.pingyi_app_token,
        config.pingyi_app_key,
        base_url=config.pingyi_base_url,
        timeout_sec=config.pingyi_timeout_sec,
        retries=config.pingyi_retries,
    )
    for raw in numbers:
        code = raw.strip()
        if not code:
            continue
        shipment = pingyi.get_track(code)
        if shipment is None:
            logger.warning("no track for %s", code)
            continue
        events = extract_appointment_events(shipment)
        logger.info("fba=%s matched=%s", code, len(events))
        for occur_date, norm_desc in events:
            print(f"{occur_date} | {format_appointment_message(code, norm_desc)}")


def main(argv: list[str] | None = None) -> int:
    setup_logger("%(asctime)s %(name)s %(levelname)-8s %(message)s", "INFO")
    parser = argparse.ArgumentParser(
        description="Pingyi US appointment delivery notify (daily 17:30)"
    )
    parser.add_argument("numbers", nargs="*", help="optional manual FBA numbers")
    parser.add_argument("--once", action="store_true", help="run once now")
    parser.add_argument("--daemon", action="store_true", help="run daily at 17:30")
    parser.add_argument("--dry-run", action="store_true", help="do not send or write state")
    args = parser.parse_args(argv)

    if args.daemon:
        run_appointment_daemon(dry_run=args.dry_run)
        return 0
    if args.once:
        config = load_config_from_env()
        lock_fh = None if args.dry_run else _acquire_lock(config.state_dir)
        if not args.dry_run and lock_fh is None:
            logging.getLogger("track_notify.appointment").error(
                "another appointment run is already running"
            )
            return 2
        try:
            stats = run_appointment_once(config, dry_run=args.dry_run)
            print(stats)
            return 0
        finally:
            _release_lock(lock_fh)
    if not args.numbers:
        parser.error("provide --daemon, --once, or at least one FBA number")
    _query_numbers(args.numbers)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
