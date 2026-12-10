from __future__ import annotations

from datetime import datetime, timezone
import logging
import math
import os
import tempfile
import json
import html
import time

from PlayerokAPI.enums import ItemDealDirections, ItemDealStatuses, ItemStatuses, PriorityTypes
import Utils.cardinal_tools as ct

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


def confirm_once(c):
    cfg = c.auto_complete_cfg or {}
    phrase = str(cfg.get("phrase") or "").strip().casefold()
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
        for deal in chat_deals:
            deal_id = str(deal.id)
            if state.get(deal_id):
                continue
            item = getattr(deal, "item", None)
            name = getattr(item, "name", None) or ""
            if (name and not ct.item_matches_filter(name, cfg)) or (not name and not cfg.get("all", True)):
                continue
            try:
                created = _timestamp(deal.created_at)
            except (TypeError, ValueError):
                continue
            matched = False
            for message in messages:
                author = getattr(message, "user", None)
                if not author or str(getattr(author, "id", "")) != str(c.account.id) or getattr(message, "deleted_at", None):
                    continue
                if phrase not in str(getattr(message, "text", "") or "").casefold():
                    continue
                try:
                    if _timestamp(message.created_at) < created:
                        continue
                except (TypeError, ValueError):
                    continue
                linked = getattr(getattr(message, "deal", None), "id", None)
                if (linked and str(linked) != deal_id) or (not linked and len(chat_deals) != 1):
                    continue
                matched = True
                break
            if not matched:
                continue
            current = c.account.get_deal(deal_id)
            if not current or current.direction != ItemDealDirections.OUT or current.status not in (ItemDealStatuses.PAID, ItemDealStatuses.PENDING):
                continue
            latest = c.auto_complete_cfg or {}
            if not c.autocomplete_enabled or latest.get("mode") != "phrase" or str(latest.get("phrase") or "").strip().casefold() != phrase:
                return
            state[deal_id] = "attempted"
            _write(CONFIRM_STATE, state)
            try:
                result = c.account.update_deal(deal_id, ItemDealStatuses.SENT)
                if not result or str(getattr(result, "id", "")) != deal_id or getattr(result, "status", None) != ItemDealStatuses.SENT:
                    raise ValueError("Playerok не подтвердил состояние сделки")
                logger.info("Сделка %s отмечена отправленной по фразе", deal_id)
            except Exception:
                logger.exception("Результат подтверждения сделки %s неизвестен; требуется проверка", deal_id)
                _notify_uncertain(c, f"⚠️ Результат автоподтверждения сделки <code>{html.escape(deal_id)}</code> неизвестен. Проверьте её на Playerok; повтор остановлен.")


def confirm_loop(c):
    while True:
        try:
            confirm_once(c)
        except Exception:
            logger.exception("Ошибка проверки фразы подтверждения")
        time.sleep(30)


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
    if last and (now - _timestamp(last)).total_seconds() < minutes * 60:
        return
    today = now.date().isoformat()
    if state.get("date") != today:
        state["date"], state["spent"] = today, 0
    state["last_run"] = now.isoformat()
    _write(BUMP_STATE, state)
    items = list(_pages(lambda cursor: c.account.get_my_items(statuses=[ItemStatuses.APPROVED], count=24, after_cursor=cursor), "items"))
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
        if getattr(item, "priority", None) != PriorityTypes.PREMIUM:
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
        state["spent"] += price
        state.setdefault("uncertain", []).append(item_id)
        _write(BUMP_STATE, state)
        try:
            result = c.account.increase_item_priority_status(str(item.id), str(tier.id))
            if not result or str(getattr(result, "id", "")) != item_id:
                raise ValueError("Playerok не подтвердил поднятие товара")
            state["uncertain"].remove(item_id)
            _write(BUMP_STATE, state)
            logger.info("Поднят товар %s, стоимость %s ₽", item.id, price)
        except Exception:
            logger.exception("Результат поднятия товара %s неизвестен; резерв расходов сохранён", item.id)
            _notify_uncertain(c, f"⚠️ Результат автоподнятия товара <code>{html.escape(item_id)}</code> неизвестен. Проверьте его на Playerok; повтор остановлен.")


def bump_loop(c):
    while True:
        try:
            bump_once(c)
        except Exception:
            logger.exception("Ошибка автоподнятия")
        time.sleep(30)
