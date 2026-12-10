"""
В данном модуле написаны инструменты, которыми пользуется Telegram бот.
"""

from __future__ import annotations

import math
from io import BytesIO
from typing import TYPE_CHECKING, BinaryIO

if TYPE_CHECKING:
    from cardinal import Cardinal

from telebot.types import InlineKeyboardMarkup as K, InlineKeyboardButton as B, InputFile
import configparser
import datetime
import os.path
import json
import time
import unicodedata
import Utils.cardinal_tools
from tg_bot import CBT

DEFAULT_WATERMARK = "𝐏𝐥𝐚𝐲𝐞𝐫𝐨𝐤 𝐂𝐚𝐫𝐝𝐢𝐧𝐚𝐥"


def resolve_deal_context(cardinal: "Cardinal", deal_id: str) -> tuple[str, str, str]:
    """Возвращает (deal_id, chat_id, username) по ID сделки."""
    deal = cardinal.account.get_deal(deal_id)
    chat_id = str(deal.chat.id) if deal.chat and getattr(deal.chat, "id", None) else ""
    username = ""
    if deal.user and getattr(deal.user, "username", None):
        username = deal.user.username
    return deal_id, chat_id, username


def humanize_system_message(text: str, _) -> str | None:
    if not text:
        return None
    t = text.strip()
    labels = {
        "{{ITEM_PAID}}": _("sys_msg_item_paid"),
        "{{ITEM_SENT}}": _("sys_msg_item_sent"),
        "{{DEAL_ROLLED_BACK}}": _("sys_msg_deal_rolled_back"),
        "{{DEAL_HAS_PROBLEM}}": _("sys_msg_deal_has_problem"),
        "{{DEAL_PROBLEM_RESOLVED}}": _("sys_msg_deal_problem_resolved"),
        "{{DEAL_CONFIRMED}}": _("sys_msg_deal_confirmed"),
        "{{DEAL_CONFIRMED_AUTOMATICALLY}}": _("sys_msg_deal_confirmed_auto"),
    }
    if t in labels:
        return labels[t]
    if t.startswith("{{DEAL_CONFIRMED") and t.endswith("}}"):
        return _("sys_msg_deal_confirmed")
    return None


def format_chat_message_line(message, account_id: str, blacklist: list, _) -> str:
    text_raw = getattr(message, "text", None) or ""
    human = humanize_system_message(text_raw, _)

    if hasattr(message, "user") and message.user:
        author_id = str(message.user.id)
        author_username = message.user.username if hasattr(message.user, "username") else author_id
    else:
        author_id = ""
        author_username = _("sys_playerok") if human else "Unknown"

    if author_id == account_id:
        author = f"<i><b>🫵 {_('you')}:</b></i> "
    elif human and not author_id:
        author = f"<i><b>👤 {_('sys_playerok')}:</b></i> "
    elif author_username in blacklist:
        author = f"<i><b>🚷 {author_username}: </b></i>"
    else:
        author = f"<i><b>👤 {author_username}: </b></i>"

    if human:
        msg_text = escape(human)
    elif text_raw:
        msg_text = f"<code>{escape(text_raw)}</code>"
    elif hasattr(message, "file") and message.file:
        url = message.file.url if hasattr(message.file, "url") else "#"
        msg_text = f'<a href="{url}">{_("photo")}</a>'
    else:
        msg_text = "[Медиа]"

    return f"{author}{msg_text}\n\n"


class NotificationTypes:
    """
    Класс с типами Telegram уведомлений.
    """
    bot_start = "1"
    """Уведомление о старте бота."""
    new_message = "2"
    """Уведомление о новом сообщении."""
    command = "3"
    """Уведомление о введенной команде."""
    new_order = "4"
    """Уведомление о новом заказе."""
    order_confirmed = "5"
    """Уведомление о подтверждении заказа."""
    review = "5r"
    """Уведомление об отзыве."""
    lots_restore = "6"
    """Уведомление о восстановлении товара."""
    relist = "6"
    """Уведомление о восстановлении товара (алиас для lots_restore)."""
    delivery = "8"
    """Уведомление о выдаче товара."""
    other = "10"
    """Прочие уведомления (плагины)."""
    announcement = "11"
    """Новости / объявления."""
    ad = "12"
    """Реклама."""
    critical = "13"
    """Не отключаемые критически важные уведомления (только авторизованные юзеры и чаты)."""
    deal_problem = "14"
    """Уведомление о проблеме в сделке."""
    important_announcement = "14"
    """Не отключаемые новости/объявления (все возможные чаты)."""


def load_authorized_users() -> dict[int, dict[str, bool | None | str]]:
    """
    Загружает авторизированных пользователей из кэша.

    :return: список из id авторизированных пользователей.
    """
    if not os.path.exists("storage/cache/tg_authorized_users.json"):
        return dict()
    with open("storage/cache/tg_authorized_users.json", "r", encoding="utf-8") as f:
        data = f.read()
    data = json.loads(data)
    result = {}
    if isinstance(data, list):
        for i in data:
            result[i] = {}
        save_authorized_users(result)
    else:
        for k, v in data.items():
            result[int(k)] = v
    return result


def load_notification_settings() -> dict:
    """
    Загружает настройки Telegram уведомлений из кэша.

    :return: настройки Telegram уведомлений.
    """
    if not os.path.exists("storage/cache/notifications.json"):
        return {}
    with open("storage/cache/notifications.json", "r", encoding="utf-8") as f:
        return json.loads(f.read())


def load_answer_templates() -> list[str]:
    """
    Загружает шаблоны ответов из кэша.

    :return: шаблоны ответов из кэша.
    """
    if not os.path.exists("storage/cache/answer_templates.json"):
        return []
    with open("storage/cache/answer_templates.json", "r", encoding="utf-8") as f:
        return json.loads(f.read())


def save_authorized_users(users: dict[int, dict]) -> None:
    """
    Сохраняет ID авторизированных пользователей.

    :param users: список id авторизированных пользователей.
    """
    if not os.path.exists("storage/cache/"):
        os.makedirs("storage/cache/")
    with open("storage/cache/tg_authorized_users.json", "w", encoding="utf-8") as f:
        f.write(json.dumps(users))


def save_notification_settings(settings: dict) -> None:
    """
    Сохраняет настройки Telegram-уведомлений.

    :param settings: настройки Telegram-уведомлений.
    """
    if not os.path.exists("storage/cache/"):
        os.makedirs("storage/cache/")
    with open("storage/cache/notifications.json", "w", encoding="utf-8") as f:
        f.write(json.dumps(settings))


def save_answer_templates(templates: list[str]) -> None:
    """
    Сохраняет шаблоны ответов.

    :param templates: список шаблонов.
    """
    if not os.path.exists("storage/cache/"):
        os.makedirs("storage/cache")
    with open("storage/cache/answer_templates.json", "w", encoding="utf-8") as f:
        f.write(json.dumps(templates))


def escape(text: str) -> str:
    """
    Форматирует текст под HTML разметку.

    :param text: текст.
    :return: форматированный текст.
    """
    escape_characters = {
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
    }
    for char in escape_characters:
        text = text.replace(char, escape_characters[char])
    return text


def has_brand_mark(watermark: str) -> bool:
    """
    Проверяет, содержит ли watermark какую-нибудь форму названия
    """
    simplified = (unicodedata.normalize("NFKD", watermark)
                  .encode("ascii", "ignore").decode("ascii").lower())
    ascii_hits = any(kw in simplified for kw in ("cardinal", "playerok", "poc"))
    raw_hits = any(kw in watermark.lower() for kw in ("кардинал", "плейерок", "🎮", "ᴄᴀʀᴅɪɴᴀʟ", "ᴘʟᴀʏᴇʀᴏᴋ"))

    return ascii_hits or raw_hits or "ᑕᗩᖇᗪIᑎᗩᒪ" in watermark or "ᑭᒪᗩYᗴᖇOᖴ" in watermark


def split_by_limit(list_of_str: list[str], limit: int = 4096):
    result = []
    start = 0
    end = 0
    temp_len = 0
    for i, s in enumerate(list_of_str):
        if temp_len + len(s) > limit or i == len(list_of_str) - 1:
            result.append("".join(list_of_str[start:end + 1]))
            start = i
            temp_len = len(s)
        else:
            temp_len += len(s)
        end = i
    return result


def bool_to_text(value: bool | int | str | None, on: str = "🟢", off: str = "🔴"):
    if value is not None and int(value):
        return on
    return off


def get_offset(element_index: int, max_elements_on_page: int) -> int:
    """
    Возвращает смещение списка элементов таким образом, чтобы элемент с индексом element_index оказался в конце списка.

    :param element_index: индекс элемента, который должен оказаться в конце.
    :param max_elements_on_page: максимальное кол-во элементов на 1 странице.
    """
    elements_amount = element_index + 1
    elements_on_page = elements_amount % max_elements_on_page
    elements_on_page = elements_on_page if elements_on_page else max_elements_on_page
    if not elements_amount - elements_on_page:  # если это первая группа команд:
        return 0
    else:
        return element_index - elements_on_page + 1


def add_navigation_buttons(keyboard_obj: K, curr_offset: int,
                           max_elements_on_page: int,
                           elements_on_page: int, elements_amount: int,
                           callback_text: str,
                           extra: list | None = None) -> K:
    """
    Добавляет к переданной клавиатуре кнопки след. / пред. страница.

    :param keyboard_obj: экземпляр клавиатуры.
    :param curr_offset: текущее смещение списка.
    :param max_elements_on_page: максимальное кол-во кнопок на 1 странице.
    :param elements_on_page: текущее кол-во элементов на странице.
    :param elements_amount: общее кол-во элементов.
    :param callback_text: текст callback'а.
    :param extra: доп. данные (будут перечислены через ":")
    """
    extra = (":" + ":".join(str(i) for i in extra)) if extra else ""
    back, forward = True, True

    if curr_offset > 0:
        back_offset = curr_offset - max_elements_on_page if curr_offset > max_elements_on_page else 0
        back_cb = f"{callback_text}:{back_offset}{extra}"
        first_cb = f"{callback_text}:0{extra}"
    else:
        back, back_cb, first_cb = False, CBT.EMPTY, CBT.EMPTY

    if curr_offset + elements_on_page < elements_amount:
        forward_offset = curr_offset + elements_on_page
        last_page_offset = get_offset(elements_amount - 1, max_elements_on_page)
        forward_cb = f"{callback_text}:{forward_offset}{extra}"
        last_cb = f"{callback_text}:{last_page_offset}{extra}"
    else:
        forward, forward_cb, last_cb = False, CBT.EMPTY, CBT.EMPTY

    if back or forward:
        center_text = f"{(curr_offset // max_elements_on_page) + 1}/{math.ceil(elements_amount / max_elements_on_page)}"
        keyboard_obj.row(B("◀️◀️", callback_data=first_cb), B("◀️", callback_data=back_cb),
                         B(center_text, callback_data=CBT.EMPTY),
                         B("▶️", callback_data=forward_cb), B("▶️▶️", callback_data=last_cb))
    return keyboard_obj


def generate_profile_text(cardinal: Cardinal) -> str:
    account = cardinal.account
    balance = cardinal.balance
    if balance is None:
        balance = cardinal.get_balance()

    active_deals = 0
    rating = 0.0
    reviews_count = 0
    active_lots = "недоступно"

    try:
        if not hasattr(account, "profile") or not account.profile:
            account.get()
        profile = account.profile
        if profile:
            rating = float(getattr(profile, "rating", 0) or 0)
            reviews_count = int(getattr(profile, "reviews_count", 0) or 0)
    except Exception:
        pass

    try:
        from PlayerokAPI.enums import ItemStatuses
        items = account.get_my_items(statuses=[ItemStatuses.APPROVED], count=24)
        total = getattr(items, "total_count", None)
        if total is not None:
            active_lots = int(total)
        else:
            count = len(getattr(items, "items", []) or [])
            info = getattr(items, "page_info", None)
            seen = set()
            while info and getattr(info, "has_next_page", False):
                cursor = getattr(info, "end_cursor", None)
                if not cursor or cursor in seen:
                    raise ValueError("Не удалось получить все страницы товаров")
                seen.add(cursor)
                items = account.get_my_items(statuses=[ItemStatuses.APPROVED], count=24, after_cursor=cursor)
                count += len(getattr(items, "items", []) or [])
                info = getattr(items, "page_info", None)
            active_lots = count
    except Exception:
        pass

    try:
        from PlayerokAPI.enums import ItemDealStatuses, ItemDealDirections
        deals = account.get_deals(
            count=24,
            statuses=[ItemDealStatuses.PAID, ItemDealStatuses.PENDING],
            direction=ItemDealDirections.OUT,
        )
        if deals:
            active_deals = getattr(deals, "total_count", None) or len(getattr(deals, "deals", []) or [])
    except Exception:
        pass

    from Utils.playerok_money import balance_display_rub
    balance_rub, balance_available, balance_frozen = balance_display_rub(balance)

    return f"""Статистика аккаунта <b><i>{account.username}</i></b>

<b>ID:</b> <code>{account.id}</code>
<b>Рейтинг:</b> <code>{rating:.1f}</code> ({reviews_count} отз.)
<b>Товаров:</b> <code>{active_lots}</code>
<b>Сделок в работе:</b> <code>{active_deals}</code>
<b>Баланс:</b>
    <b>Общий:</b> <code>{balance_rub:.2f}₽</code>
    <b>Доступно:</b> <code>{balance_available:.2f}₽</code>
    <b>Заморожено:</b> <code>{balance_frozen:.2f}₽</code>

<i>Обновлено:</i>  <code>{time.strftime('%H:%M:%S')}</code>"""


def generate_lot_info_text(lot_obj: configparser.SectionProxy) -> str:
    from Utils import ad_config as adc
    from locales.localizer import Localizer
    _ = Localizer().translate

    gf_path = adc.goods_file_path(lot_obj)
    lot_id = lot_obj.get("lot_id", "—")
    if not gf_path:
        mode = _("ad_mode_regular")
        file_path = "—"
        products_amount = "∞"
        hint = _("ad_lot_hint_regular")
    else:
        mode = _("ad_mode_limited")
        file_path = f"<code>{escape(gf_path)}</code>"
        if not os.path.exists(gf_path):
            os.makedirs(os.path.dirname(gf_path), exist_ok=True)
            with open(gf_path, "w", encoding="utf-8"):
                pass
        products_amount = f"<code>{Utils.cardinal_tools.count_products(gf_path)}</code>"
        hint = _("ad_lot_hint_limited")

    return f"""<b>{escape(lot_obj.name)}</b>
<b><i>ID:</i></b> <code>{escape(lot_id)}</code>
<b><i>Режим:</i></b> {mode}
<b><i>Текст выдачи:</i></b>
<code>{escape(lot_obj.get('response', ''))}</code>
<b><i>Товаров в файле:</i></b> {products_amount}
<b><i>Файл:</i></b> {file_path}

{hint}

<i>{datetime.datetime.now().strftime('%H:%M:%S')}</i>"""


def send_document_named(bot, chat_id: int | str, file_data: bytes | BinaryIO | str,
                        filename: str, **kwargs) -> None:
    """
    Отправляет документ с заданным именем файла (pyTelegramBotAPI 4.x: visible_file_name).
    """
    if isinstance(file_data, (bytes, bytearray)):
        file_data = BytesIO(file_data)
    bot.send_document(chat_id, InputFile(file_data), visible_file_name=filename, **kwargs)
