from __future__ import annotations

from datetime import datetime, timezone
import logging
import math
import os
import re
import tempfile
import json
import html
import time

from PlayerokAPI.enums import ItemDealDirections, ItemDealStatuses, ItemStatuses, PriorityTypes
from PlayerokAPI.exceptions import (
    BotCheckDetectedException,
    RequestFailedError,
    RequestPlayerokError,
    RequestSendingError,
    UnauthorizedError,
)
import Utils.cardinal_tools as ct
from Utils import auto_restore_exclusions as excl

logger = logging.getLogger("POC.scheduled")
BUMP_CONFIG = "configs/auto_bump.json"
BUMP_STATE = "storage/cache/auto_bump_state.json"
CONFIRM_STATE = "storage/cache/phrase_confirm_state.json"
DEFAULT_BUMP = {"enabled": False, "day_start": "08:00", "night_start": "00:00", "day_minutes": 120,
                "night_minutes": 240, "max_price": 0, "daily_limit": 0}


def _notify_uncertain(c, text):
    telegram = getattr(c, "telegram", None)
    if telegram:
        try:
            telegram.send_notification(text)
        except Exception:
            logger.exception("Не удалось отправить уведомление об операции")


def _read(path, default):
    if not os.path.exists(path):
        return default.copy()
    with open(path, encoding="utf-8") as file:
        value = json.load(file)
    if not isinstance(value, dict):
        raise ValueError("Invalid automation state")
    return value


def _write(path, value):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(value, file, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


def _pages(fetch, field):
    cursor = None
    seen = set()
    while True:
        page = fetch(cursor)
        yield from getattr(page, field, None) or []
        info = getattr(page, "page_info", None)
        if info is None:
            raise ValueError("Missing pagination metadata")
        if not getattr(info, "has_next_page", False):
            return
        cursor = getattr(info, "end_cursor", None)
        if not cursor or cursor in seen:
            raise ValueError("Invalid pagination cursor")
        seen.add(cursor)


def _timestamp(value):
    date = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if date.tzinfo is None:
        raise ValueError("Timestamp lacks timezone")
    return date.astimezone(timezone.utc)


def _normalize_phrase(value: str) -> str:
    cleaned = str(value or "").replace("\ufe0f", "").replace("\u200d", "")
    return re.sub(r"\s+", " ", cleaned).strip().casefold()


def _is_definite_rejection(exc: Exception) -> bool:
    if isinstance(exc, (RequestPlayerokError, UnauthorizedError, BotCheckDetectedException, ValueError)):
        return True
    if isinstance(exc, RequestFailedError) and 400 <= getattr(exc, "status_code", 0) < 500:
        return True
    return False


def confirm_once(c):
    cfg = c.auto_complete_cfg or {}
    phrase = _normalize_phrase(cfg.get("phrase") or "")
    if not c.autocomplete_enabled or cfg.get("mode") != "phrase" or not phrase:
        return
    deals = list(_pages(lambda cursor: c.account.get_deals(statuses=[ItemDealStatuses.PAID, ItemDealStatuses.PENDING],
                          direction=ItemDealDirections.OUT, count=24, after_cursor=cursor), "deals"))
    by_chat = {}
    for deal in deals:
        chat_id = getattr(getattr(deal, "chat", None), "id", None)
        if chat_id and getattr(deal, "direction", None) == ItemDealDirections.OUT:
            by_chat.setdefault(str(chat_id), []).append(deal)
    state = _read(CONFIRM_STATE, {})
    for chat_id, chat_deals in by_chat.items():
        messages = list(_pages(lambda cursor: c.account.get_chat_messages(chat_id, count=24, after_cursor=cursor), "messages"))
        # Сортируем сделки по дате создания (свежие первыми), чтобы ручное сообщение без linked
        # без неоднозначности сопоставлялось с самой свежей активной сделкой до момента отправки сообщения.
        dated_deals = []
        for deal in chat_deals:
            try:
                dated_deals.append((_timestamp(deal.created_at), deal))
            except (TypeError, ValueError):
                continue
        dated_deals.sort(key=lambda pair: pair[0], reverse=True)
        for created, deal in dated_deals:
            deal_id = str(deal.id)
            if state.get(deal_id):
                continue
            item = getattr(deal, "item", None)
            name = getattr(item, "name", None) or ""
            if (name and not ct.item_matches_filter(name, cfg)) or (not name and not cfg.get("all", True)):
                continue
            matched = False
            for message in messages:
                author = getattr(message, "user", None)
                if not author or str(getattr(author, "id", "")) != str(c.account.id) or getattr(message, "deleted_at", None):
                    continue
                if phrase not in _normalize_phrase(getattr(message, "text", "") or ""):
                    continue
                try:
                    msg_time = _timestamp(message.created_at)
                    if msg_time < created:
                        continue
                except (TypeError, ValueError):
                    continue
                linked = getattr(getattr(message, "deal", None), "id", None)
                if linked:
                    if str(linked) != deal_id:
                        continue
                else:
                    # Если сообщение без привязки к сделке — выбираем самую свежую активную сделку,
                    # созданную до этого сообщения (dated_deals уже отсортированы по убыванию created).
                    eligible = [str(d.id) for c_ts, d in dated_deals if c_ts <= msg_time]
                    if not eligible or eligible[0] != deal_id:
                        continue
                matched = True
                break
            if not matched:
                continue
            current = c.account.get_deal(deal_id)
            if not current or current.direction != ItemDealDirections.OUT or current.status not in (ItemDealStatuses.PAID, ItemDealStatuses.PENDING):
                continue
            latest = c.auto_complete_cfg or {}
            if not c.autocomplete_enabled or latest.get("mode") != "phrase" or _normalize_phrase(latest.get("phrase") or "") != phrase:
                return
            state[deal_id] = "attempted"
            _write(CONFIRM_STATE, state)
            try:
                result = c.account.update_deal(deal_id, ItemDealStatuses.SENT)
                if not result or str(getattr(result, "id", "")) != deal_id or getattr(result, "status", None) != ItemDealStatuses.SENT:
                    raise RuntimeError("Playerok не подтвердил состояние сделки")
                logger.info("Сделка %s отмечена отправленной по фразе", deal_id)
            except Exception as exc:
                if _is_definite_rejection(exc):
                    logger.warning("Автоподтверждение сделки %s отклонено Playerok: %s", deal_id, exc)
                else:
                    logger.exception("Результат подтверждения сделки %s неизвестен; требуется проверка", deal_id)
                    _notify_uncertain(c, f"⚠️ Результат автоподтверждения сделки <code>{html.escape(deal_id)}</code> неизвестен. Проверьте её на Playerok; повтор остановлен.")


def confirm_loop(c):
    while True:
        try:
            confirm_once(c)
        except RequestSendingError as exc:
            logger.warning("Проверка фразы подтверждения: сетевой таймаут/ошибка (%s)", exc)
        except Exception:
            logger.exception("Ошибка проверки фразы подтверждения")
        time.sleep(30)


def _is_rate_limit(exc: Exception) -> bool:
    low = str(exc or "").lower()
    return any(k in low for k in ("слишком много", "too many", "rate limit", "повторить", "позже"))


def _item_freshest_ts(item, item_bumped_at: str | None):
    candidates = []
    if item_bumped_at:
        try:
            candidates.append(_timestamp(item_bumped_at))
        except (TypeError, ValueError):
            pass
    for attr in ("approval_date", "updated_at", "created_at"):
        val = getattr(item, attr, None)
        if val:
            try:
                candidates.append(_timestamp(val))
            except (TypeError, ValueError):
                pass
    return max(candidates) if candidates else None


def bump_once(c, now=None):
    cfg = _read(BUMP_CONFIG, DEFAULT_BUMP)
    if not cfg.get("enabled"):
        return
    now = now or datetime.now().astimezone()
    day = datetime.strptime(cfg["day_start"], "%H:%M").time()
    night = datetime.strptime(cfg["night_start"], "%H:%M").time()
    if day == night:
        raise ValueError("Day and night start times must differ")
    current_time = now.time().replace(tzinfo=None)
    is_day = day <= current_time < night if day < night else current_time >= day or current_time < night
    minutes = int(cfg["day_minutes"] if is_day else cfg["night_minutes"])
    max_price, daily_limit = float(cfg["max_price"]), float(cfg["daily_limit"])
    if minutes < 1 or not all(math.isfinite(x) and x >= 0 for x in (max_price, daily_limit)):
        raise ValueError("Invalid bump settings")
    state = _read(BUMP_STATE, {})
    last = state.get("last_run")
    if last and (now - _timestamp(last)).total_seconds() < 60:
        return
    today = now.date().isoformat()
    if state.get("date") != today:
        state["date"], state["spent"] = today, 0
    item_bumped_at = state.setdefault("item_bumped_at", {})
    if not isinstance(item_bumped_at, dict):
        item_bumped_at = {}
        state["item_bumped_at"] = item_bumped_at
    state["last_run"] = now.isoformat()
    _write(BUMP_STATE, state)
    bump_excl = excl.load_exclusions(excl.BUMP_CONFIG_PATH)
    items = list(_pages(lambda cursor: c.account.get_my_items(statuses=[ItemStatuses.APPROVED], count=24, after_cursor=cursor), "items"))
    rejected_errors = []
    uncertain_ids = []
    bumped_in_pass = 0
    for item in items:
        current_cfg = _read(BUMP_CONFIG, DEFAULT_BUMP)
        if not current_cfg.get("enabled"):
            return
        current_max = float(current_cfg["max_price"])
        current_daily = float(current_cfg["daily_limit"])
        if not all(math.isfinite(x) and x >= 0 for x in (current_max, current_daily)):
            return
        max_price = min(max_price, current_max)
        daily_limit = min(daily_limit, current_daily)
        item_id = str(item.id)
        if item_id in state.get("uncertain", []):
            continue
        if excl.is_lot_excluded(item_id, bump_excl) or excl.is_category_excluded(item, bump_excl):
            continue
        if getattr(item, "priority", None) != PriorityTypes.PREMIUM:
            continue
        freshest = _item_freshest_ts(item, item_bumped_at.get(item_id))
        if freshest is not None and (now - freshest).total_seconds() < minutes * 60:
            continue
        try:
            item_price = float(getattr(item, "price", 0) or 0)
            if not math.isfinite(item_price) or item_price <= 0:
                continue
            tiers = c.account.get_item_priority_statuses(item_id, int(item_price)) or []
        except Exception:
            logger.exception("Не удалось получить стоимость поднятия товара %s", item_id)
            continue
        tiers = [tier for tier in tiers if getattr(tier, "type", None) == PriorityTypes.PREMIUM and getattr(tier, "price", None) is not None]
        if not tiers:
            continue
        tier = min(tiers, key=lambda x: float(x.price))
        price = float(tier.price)
        if not math.isfinite(price) or price < 0 or price > max_price or state["spent"] + price > daily_limit:
            continue
        if bumped_in_pass > 0:
            time.sleep(6)
        state["spent"] += price
        state.setdefault("uncertain", []).append(item_id)
        _write(BUMP_STATE, state)
        try:
            result = None
            for rl_attempt in range(3):
                try:
                    result = c.account.increase_item_priority_status(str(item.id), str(tier.id))
                    break
                except Exception as rl_exc:
                    if _is_definite_rejection(rl_exc) and _is_rate_limit(rl_exc) and rl_attempt < 2:
                        wait_s = 15 * (rl_attempt + 1)
                        logger.warning("Rate limit при автоподнятии %s, жду %sс...", item_id, wait_s)
                        time.sleep(wait_s)
                        continue
                    raise
            if not result or str(getattr(result, "id", "")) != item_id:
                raise RuntimeError("Playerok не подтвердил поднятие товара")
            state["uncertain"].remove(item_id)
            item_bumped_at[item_id] = datetime.now().astimezone().isoformat()
            _write(BUMP_STATE, state)
            bumped_in_pass += 1
            logger.info("Поднят товар %s, стоимость %s ₽", item.id, price)
        except Exception as exc:
            if _is_definite_rejection(exc):
                # Playerok явно отклонил запрос (недостаточно средств, кулдаун и т.д.) —
                # откатываем резерв и НЕ блокируем лот навсегда.
                state["spent"] = max(0.0, float(state.get("spent", 0)) - price)
                if item_id in state.get("uncertain", []):
                    state["uncertain"].remove(item_id)
                _write(BUMP_STATE, state)
                reason = str(exc).strip() or type(exc).__name__
                logger.warning("Автоподнятие товара %s отклонено Playerok: %s", item_id, reason)
                rejected_errors.append(reason)
                low = reason.lower()
                if isinstance(exc, (UnauthorizedError, BotCheckDetectedException)) or _is_rate_limit(exc) or any(
                    k in low for k in ("недостаточно", "баланс", "balance", "funds", "money")
                ):
                    break
            else:
                logger.exception("Результат поднятия товара %s неизвестен; резерв расходов сохранён", item.id)
                uncertain_ids.append(item_id)

    if uncertain_ids:
        sample = ", ".join(f"<code>{html.escape(i)}</code>" for i in uncertain_ids[:5])
        extra = f" и ещё {len(uncertain_ids) - 5}" if len(uncertain_ids) > 5 else ""
        _notify_uncertain(
            c,
            f"⚠️ Результат автоподнятия неизвестен для {len(uncertain_ids)} лот(ов): {sample}{extra}. "
            "Проверьте их на Playerok; повтор для них остановлен.",
        )
    elif rejected_errors:
        unique_reasons = list(dict.fromkeys(rejected_errors))
        reason_text = html.escape("; ".join(unique_reasons[:2]))
        _notify_uncertain(
            c,
            f"⚠️ Автоподнятие отклонено Playerok ({len(rejected_errors)} лот(ов)): {reason_text}",
        )


def bump_loop(c):
    while True:
        try:
            bump_once(c)
        except Exception:
            logger.exception("Ошибка автоподнятия")
        time.sleep(30)
