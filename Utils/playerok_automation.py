"""
Фоновая автоматизация Playerok (вывод, деактивация) и обработчики сделок.
"""
from __future__ import annotations

from typing import TYPE_CHECKING
from threading import Thread
from datetime import datetime
import logging
import time
import math
import re
import hashlib
import os
import tempfile
import json
from threading import RLock
from functools import wraps

if TYPE_CHECKING:
    from cardinal import Cardinal

from PlayerokAPI.enums import ItemDealStatuses, TransactionProviderIds, TransactionProviderDirections, TransactionStatuses
from PlayerokAPI.listener.events import NewDealEvent
import Utils.cardinal_tools as ct

logger = logging.getLogger("POC.automation")
WITHDRAWAL_MUTEX = RLock()


def synchronized_withdrawal(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        if function.__name__ == "switch_param" and len(args) > 1:
            parts = str(getattr(args[1], "data", "")).split(":")
            if parts[1:3] != ["Playerok", "autoWithdrawal"]:
                return function(*args, **kwargs)
        with WITHDRAWAL_MUTEX:
            lock_path = "storage/cache/auto_withdrawal.lock"
            os.makedirs(os.path.dirname(lock_path), exist_ok=True)
            fd = None
            wait_deadline = time.monotonic() + (5.0 if function.__name__ != "request_withdrawal" else 0.0)
            while True:
                try:
                    fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    break
                except FileExistsError:
                    if time.monotonic() < wait_deadline:
                        time.sleep(0.2)
                        continue
                    logger.error("Автовывод заблокирован: уже идёт операция или осталась блокировка после сбоя")
                    if len(args) > 1 and hasattr(args[0], "bot"):
                        event = args[1]
                        try:
                            if hasattr(event, "data"):
                                args[0].bot.answer_callback_query(event.id, "Операция вывода занята или заблокирована.", show_alert=True)
                            else:
                                args[0].bot.reply_to(event, "Операция вывода занята или заблокирована.")
                        except Exception:
                            logger.exception("Не удалось сообщить о блокировке автовывода")
                    return False
            try:
                if args and hasattr(args[0], "cardinal"):
                    cfg_path = "configs/auto_withdrawal.json"
                    if os.path.exists(cfg_path):
                        with open(cfg_path, "r", encoding="utf-8") as file:
                            disk_cfg = json.load(file)
                        if not isinstance(disk_cfg, dict):
                            raise ValueError("Invalid withdrawal config")
                        args[0].cardinal.auto_withdrawal_cfg = disk_cfg
                    elif not isinstance(args[0].cardinal.auto_withdrawal_cfg, dict):
                        args[0].cardinal.auto_withdrawal_cfg = dict(ct.DEFAULT_AUTO_WITHDRAWAL)
                return function(*args, **kwargs)
            finally:
                if fd is not None:
                    os.close(fd)
                try:
                    os.remove(lock_path)
                except OSError:
                    logger.exception("Не удалось удалить блокировку автовывода")
    return wrapped


def _save_withdrawal(cfg):
    path = "configs/auto_withdrawal.json"
    os.makedirs("configs", exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir="configs", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(cfg, file, ensure_ascii=False, indent=4)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)


def is_valid_tron_address(address: str) -> bool:
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    if not isinstance(address, str) or len(address) != 34 or not address.startswith("T"):
        return False
    number = 0
    for char in address:
        if char not in alphabet:
            return False
        number = number * 58 + alphabet.index(char)
    raw = number.to_bytes((number.bit_length() + 7) // 8, "big")
    raw = b"\x00" * (len(address) - len(address.lstrip("1"))) + raw
    return len(raw) == 25 and raw[0] == 0x41 and hashlib.sha256(hashlib.sha256(raw[:21]).digest()).digest()[:4] == raw[21:]


def _verified_card_exists(account, card_id):
    cursor = None
    seen = set()
    while True:
        page = account.get_verified_cards(count=24, after_cursor=cursor)
        if any(str(getattr(card, "id", "")) == str(card_id) for card in (page.bank_cards or [])):
            return True
        info = page.page_info
        if info is None:
            raise ValueError("Не удалось проверить список карт")
        if not info.has_next_page:
            return False
        cursor = info.end_cursor
        if not cursor or cursor in seen:
            raise ValueError("Не удалось проверить все карты")
        seen.add(cursor)


def _cfg_bool(section: dict, key: str) -> bool:
    return section.get(key) == "1"


def _should_run_interval(last_time: str, interval_sec: int) -> bool:
    if not last_time:
        return True
    try:
        last_dt = datetime.fromisoformat(last_time)
    except ValueError:
        return True
    return (datetime.now() - last_dt).total_seconds() >= interval_sec


def try_auto_complete_deal(c: "Cardinal", event: NewDealEvent) -> None:
    if not c.autocomplete_enabled:
        return
    deal = event.deal
    if not deal or not getattr(deal, "id", None):
        return

    item = getattr(deal, "item", None)
    name = (getattr(item, "name", None) or "") if item else ""
    if not name and item and getattr(item, "id", None):
        try:
            item = c.account.get_item(item.id)
            name = getattr(item, "name", None) or ""
        except Exception:
            name = ""

    cfg = c.auto_complete_cfg or {}
    if cfg.get("mode", "immediate") == "phrase":
        return
    if name:
        if not ct.item_matches_filter(name, cfg):
            return
    elif not cfg.get("all", True):
        return

    try:
        time.sleep(0.3)
        c.account.update_deal(str(deal.id), ItemDealStatuses.SENT)
        logger.info(f"Сделка {deal.id} автоматически отмечена как отправленная")
    except Exception as e:
        logger.error(f"auto_complete deal {deal.id}: {e}")


@synchronized_withdrawal
def request_withdrawal(c: "Cardinal") -> bool:
    try:
        with open("configs/auto_withdrawal.json", "r", encoding="utf-8") as file:
            disk_cfg = json.load(file)
        if not isinstance(disk_cfg, dict) or disk_cfg.get("enabled") is not True or disk_cfg.get("in_flight"):
            return False
        interval = int(disk_cfg.get("interval") or 300)
        last_time = disk_cfg.get("last_time")
        if interval <= 0:
            return False
        if last_time:
            last = datetime.fromisoformat(last_time)
            if last.tzinfo is not None or (datetime.now() - last).total_seconds() < interval:
                return False
        c.auto_withdrawal_cfg = disk_cfg
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        logger.error("Автовывод остановлен: настройки не удалось безопасно проверить")
        return False
    return _request_withdrawal_once(c)


def _request_withdrawal_once(c: "Cardinal") -> bool:
    cfg = c.auto_withdrawal_cfg
    withdrawal_requested = False
    try:
        if cfg.get("in_flight"):
            logger.error("Автовывод остановлен: проверьте историю транзакций и снимите блокировку")
            return False
        threshold = cfg.get("min_amount")
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not math.isfinite(threshold) or not 501 <= threshold <= 1000000000:
            logger.error("Автовывод остановлен: задайте корректный порог")
            return False
        fresh_balance = c.account.fetch_viewer_balance()
        balance = getattr(fresh_balance, "withdrawable", None)
        if isinstance(balance, bool) or not isinstance(balance, (int, float)) or not math.isfinite(balance):
            raise ValueError("Не удалось получить актуальный доступный баланс")
        if balance <= 500:
            logger.debug(f"Автовывод: баланс {balance}₽ слишком мал (мин. 500₽)")
            return False
        if balance < threshold:
            return False

        cred_type = (cfg.get("credentials_type") or "").lower()
        sbp_bank_member_id = None
        if cred_type == "card":
            provider = TransactionProviderIds.BANK_CARD_RU
            account = cfg.get("card_id", "")
        elif cred_type == "sbp":
            provider = TransactionProviderIds.SBP
            account = cfg.get("sbp_phone_number", "")
            sbp_bank_member_id = cfg.get("sbp_bank_id") or None
        elif cred_type == "usdt":
            provider = TransactionProviderIds.USDT
            account = cfg.get("usdt_address", "")
        else:
            logger.warning("Автовывод: не задан credentials_type в configs/auto_withdrawal.json")
            return False

        if not account:
            logger.warning("Автовывод: не указаны реквизиты")
            return False

        if cred_type == "card" and not _verified_card_exists(c.account, account):
            raise ValueError("Выбранная карта не найдена среди подтверждённых")
        if cred_type == "sbp" and (not re.fullmatch(r"\+[1-9]\d{9,14}", str(account)) or not sbp_bank_member_id or not any(str(bank.id) == str(sbp_bank_member_id) for bank in c.account.get_sbp_bank_members())):
            raise ValueError("Не удалось проверить телефон или банк СБП")
        if cred_type == "usdt" and not is_valid_tron_address(account):
            raise ValueError("Адрес USDT TRC20 некорректен")
        providers = c.account.get_transaction_providers(direction=TransactionProviderDirections.OUT)
        provider_info = next((entry for entry in providers if entry.id == provider), None)
        limits = getattr(getattr(provider_info, "limits", None), "outgoing", None)
        minimum, maximum = getattr(limits, "min", None), getattr(limits, "max", None)
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in (minimum, maximum)) or minimum < 0 or maximum < minimum:
            raise RuntimeError("Не удалось подтвердить лимиты вывода для выбранного способа")
        if balance < minimum:
            logger.info(f"Автовывод: баланс {balance}₽ меньше минимума провайдера ({minimum}₽)")
            return False
        if balance > maximum:
            balance = maximum

        if not c.autowithdrawal_enabled or cfg.get("enabled") is not True:
            return False
        cfg["in_flight"] = True
        _save_withdrawal(cfg)
        withdrawal_requested = True
        trans = c.account.request_withdrawal(
            provider=provider,
            account=account,
            value=balance,
            sbp_bank_member_id=sbp_bank_member_id,
        )
        if trans is None or not getattr(trans, "id", None) or getattr(trans, "status", None) not in (TransactionStatuses.PENDING, TransactionStatuses.PROCESSING, TransactionStatuses.CONFIRMED):
            raise RuntimeError("Playerok не подтвердил создание активной транзакции")
        cfg["last_time"] = datetime.now().isoformat()
        cfg["in_flight"] = False
        _save_withdrawal(cfg)
        c.auto_withdrawal_cfg = cfg
        logger.info(f"Создана транзакция на вывод {balance}₽")
        if c.telegram:
            text = f"💳 Транзакция на вывод <b>{balance}₽</b> создана."
            if trans and hasattr(trans, "id"):
                text += f"\nID: <code>{trans.id}</code>"
            Thread(target=c.telegram.send_notification, args=(text, None), daemon=True).start()
        return True
    except Exception as e:
        # Выключаем автовывод только если запрос уже ушёл в Playerok (риск дубля)
        # или сломаны сами реквизиты (ValueError). Временные сбои сети/API до отправки не должны ломать автовывод.
        should_disable = withdrawal_requested or isinstance(e, ValueError)
        if should_disable:
            cfg["enabled"] = False
            try:
                _save_withdrawal(cfg)
            except Exception:
                logger.exception("Не удалось сохранить остановку автовывода")
            try:
                c.MAIN_CFG["Playerok"]["autoWithdrawal"] = "0"
                c.save_config(c.MAIN_CFG, "configs/_main.cfg")
            except Exception:
                logger.exception("Не удалось обновить переключатель автовывода")
        if withdrawal_requested:
            logger.error("Автовывод остановлен: проверьте историю транзакций перед повторным включением")
        logger.error("Ошибка автовывода (%s): %s", type(e).__name__, e)
        if c.telegram and should_disable:
            Thread(
                target=c.telegram.send_notification,
                args=(("❌ Ошибка автовывода. Проверьте историю транзакций перед повторным включением." if withdrawal_requested else f"❌ Автовывод остановлен: {e}. Проверьте настройки перед повторным включением."), None),
                daemon=True,
            ).start()
        return False


def withdrawal_loop(c: "Cardinal") -> None:
    last_check = 0.0
    while True:
        try:
            if c.autowithdrawal_enabled and c.auto_withdrawal_cfg.get("enabled") and time.monotonic() - last_check >= 60:
                interval = int(c.auto_withdrawal_cfg.get("interval") or 300)
                if _should_run_interval(c.auto_withdrawal_cfg.get("last_time", ""), interval):
                    last_check = time.monotonic()
                    request_withdrawal(c)
        except Exception as e:
            logger.debug(f"withdrawal_loop: {e}")
        time.sleep(3)


def check_products_amount(delivery_config: dict) -> bool:
    goods_file = delivery_config.get("goods_file")
    if not goods_file:
        return False
    return ct.count_products(goods_file) > 0


def process_auto_disable_for_lot(c: "Cardinal", lot_id: str, delivery_config: dict) -> None:
    if not c.autodisable_enabled:
        return
    if delivery_config.get("disableAutoDisable") in ("1", True):
        return
    if check_products_amount(delivery_config):
        return
    try:
        c.account.remove_item(lot_id)
        lot_name = delivery_config.get("lot_id", lot_id)
        logger.info(f"Лот {lot_id} деактивирован (нет товаров)")
        if c.telegram:
            text = f"🔴 <b>Деактивирован лот</b> (нет товаров)\n<code>{lot_name}</code>"
            Thread(target=c.telegram.send_notification, args=(text, None), daemon=True).start()
    except Exception as e:
        logger.error(f"auto_disable {lot_id}: {e}")


def auto_disable_loop(c: "Cardinal") -> None:
    while True:
        try:
            if c.autodisable_enabled and c.AD_CFG:
                for cfg in c.AD_CFG:
                    lot_id = cfg.get("lot_id")
                    if lot_id:
                        process_auto_disable_for_lot(c, str(lot_id), cfg)
                    time.sleep(0.3)
        except Exception as e:
            logger.debug(f"auto_disable_loop: {e}")
        time.sleep(60)

