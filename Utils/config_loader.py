import configparser
from configparser import ConfigParser, SectionProxy
import codecs
import io
import logging
import os
import shutil
import tempfile
import threading

logger = logging.getLogger("POC.config_loader")
_CONFIG_LOCK = threading.RLock()


def is_playerok_api_key(value: str | None) -> bool:
    return bool(value) and str(value).strip().startswith("plk_")


def parse_playerok_auth(value: str | None) -> tuple[str, str]:
    raw = str(value or "").strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    if is_playerok_api_key(raw):
        return "api_key", raw
    return "token", raw


def atomic_write_config(config: ConfigParser, config_path: str) -> None:
    """Потокобезопасно и атомарно сохраняет ConfigParser в файл с .bak-копией."""
    buf = io.StringIO()
    config.write(buf)
    content = buf.getvalue()
    directory = os.path.dirname(config_path) or "."
    os.makedirs(directory, exist_ok=True)
    with _CONFIG_LOCK:
        if os.path.exists(config_path) and os.path.getsize(config_path) > 0:
            try:
                shutil.copy2(config_path, f"{config_path}.bak")
            except Exception as exc:
                logger.debug("Не удалось обновить .bak для %s: %s", config_path, exc)
        fd, temp_path = tempfile.mkstemp(dir=directory, prefix=".cfg_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_path, config_path)
        finally:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

from Utils.exceptions import (ParamNotFoundError, EmptyValueError, ValueNotValidError, SectionNotFoundError,
                              ConfigParseError, ProductsFileNotFoundError, NoProductVarError,
                              SubCommandAlreadyExists, DuplicateSectionErrorWrapper)
from Utils.cardinal_tools import hash_password, OPTIONAL_MAIN_SECTIONS

def check_param(param_name: str, section: SectionProxy, valid_values: list[str | None] | None = None,
                raise_if_not_exists: bool = True) -> str | None:
    if param_name not in list(section.keys()):
        if raise_if_not_exists:
            raise ParamNotFoundError(param_name)
        return None

    value = section[param_name].strip()

    if not value:
        if valid_values and None in valid_values:
            return value
        raise EmptyValueError(param_name)

    if valid_values and valid_values != [None] and value not in valid_values:
        raise ValueNotValidError(param_name, value, valid_values)
    return value

def create_config_obj(config_path: str) -> ConfigParser:
    config = ConfigParser(delimiters=(":",), interpolation=None)
    config.optionxform = str
    config.read_file(codecs.open(config_path, "r", "utf8"))
    return config

def _parse_main_config_file(config_path: str):
    config = create_config_obj(config_path)
    values = {
        "Playerok": {
            "token": "any+empty",
            "api_key": "any+empty",
            "auth_mode": ["token", "api_key"],
            "ddg5": "any+empty",
            "cookies": "any+empty",
            "user_agent": "any+empty",
            "autoResponse": ["0", "1"],
            "autoDelivery": ["0", "1"],
            "autoRestore": ["0", "1"],
            "multiDelivery": ["0", "1"],
            "autoDisable": ["0", "1"],
            "autoCompleteDeals": ["0", "1"],
            "autoWithdrawal": ["0", "1"],
            "restorePriorityMode": ["free", "premium"],
            "oldMsgGetMode": ["0", "1"],
            "keepSentMessagesUnread": ["0", "1"]
        },
        "Telegram": {
            "enabled": ["0", "1"],
            "token": "any+empty",
            "secretKeyHash": "any",
            "proxy": "any+empty",
            "blockLogin": ["0", "1"]
        },
        "Proxy": {
            "enable": ["0", "1"],
            "ip": "any+empty",
            "port": "any+empty",
            "login": "any+empty",
            "password": "any+empty",
            "check": ["0", "1"]
        },
        "Other": {
            "watermark": "any+empty",
            "requestsDelay": [str(i) for i in range(1, 101)],
            "language": ["ru", "en", "uk"]
        }
    }

    result = {}
    dirty = False
    for section_name in values:
        if section_name not in config.sections():
            raise ConfigParseError(config_path, section_name, SectionNotFoundError())
        result[section_name] = {}
        section = config[section_name]

        for key in values[section_name]:
            valid_values = values[section_name][key]

            if section_name == "Playerok" and key == "oldMsgGetMode" and key not in section:
                config.set("Playerok", "oldMsgGetMode", "0")
                dirty = True
            elif section_name == "Playerok" and key == "keepSentMessagesUnread" and key not in section:
                config.set("Playerok", "keepSentMessagesUnread", "0")
                dirty = True
            elif section_name == "Playerok" and key == "restorePriorityMode" and key not in section:
                config.set("Playerok", "restorePriorityMode", "free")
                dirty = True
            elif section_name == "Playerok" and key in (
                "multiDelivery", "autoDisable", "autoCompleteDeals", "autoWithdrawal"
            ) and key not in section:
                config.set("Playerok", key, "0")
                dirty = True
            elif section_name == "Other" and key == "language" and key not in section:
                config.set("Other", "language", "ru")
                dirty = True
            elif section_name == "Telegram" and key == "proxy" and key not in section:
                config.set("Telegram", "proxy", "")
                dirty = True
            elif section_name == "Playerok" and key in ("ddg5", "cookies", "api_key") and key not in section:
                config.set("Playerok", key, "")
                dirty = True
            elif section_name == "Playerok" and key == "auth_mode" and key not in section:
                raw_token = section.get("token", "").strip()
                raw_api_key = section.get("api_key", "").strip()
                mode = "api_key" if (raw_api_key or is_playerok_api_key(raw_token)) else "token"
                config.set("Playerok", "auth_mode", mode)
                dirty = True

            try:
                if valid_values == "any":
                    result[section_name][key] = check_param(key, section, None)
                elif valid_values == "any+empty":
                    result[section_name][key] = check_param(key, section, [None])
                else:
                    result[section_name][key] = check_param(key, section, valid_values)
            except (ParamNotFoundError, EmptyValueError, ValueNotValidError) as e:
                raise ConfigParseError(config_path, section_name, e)

    pk_res = result["Playerok"]
    if not pk_res.get("token") and not pk_res.get("api_key"):
        raise ConfigParseError(config_path, "Playerok", EmptyValueError("token / api_key"))
    if is_playerok_api_key(pk_res.get("token")) and not pk_res.get("api_key"):
        pk_res["api_key"] = pk_res["token"]
        pk_res["token"] = ""
        pk_res["auth_mode"] = "api_key"
        config.set("Playerok", "api_key", pk_res["api_key"])
        config.set("Playerok", "token", "")
        config.set("Playerok", "auth_mode", "api_key")
        dirty = True

    if dirty:
        atomic_write_config(config, config_path)

    for section_name, defaults in OPTIONAL_MAIN_SECTIONS.items():
        if section_name not in config.sections():
            continue
        result[section_name] = {}
        section = config[section_name]
        for key, default in defaults.items():
            if key in section:
                result[section_name][key] = section[key].strip()
            else:
                result[section_name][key] = default

    return result


def load_main_config(config_path: str):
    bak_path = f"{config_path}.bak"
    try:
        return _parse_main_config_file(config_path)
    except Exception as primary_err:
        if os.path.exists(bak_path) and os.path.getsize(bak_path) > 0:
            try:
                data = _parse_main_config_file(bak_path)
                with _CONFIG_LOCK:
                    shutil.copy2(bak_path, config_path)
                logger.warning("Конфиг %s был повреждён (%s) и автоматически восстановлен из %s", config_path, primary_err, bak_path)
                return data
            except Exception:
                pass
        raise primary_err

def load_auto_response_config(config_path: str):
    """
    Секция = команда или набор через | (например [!help] или [!help|!seller]).
    Обязателен только response. telegramNotification / notificationText — опционально.
    """
    result = {}
    try:
        config = create_config_obj(config_path)
    except FileNotFoundError:
        return result
    except Exception:
        raise

    for section_name in config.sections():
        # Документация: [#! ...] — не команда
        if section_name.lstrip().startswith("#!"):
            continue
        section = config[section_name]
        try:
            response = check_param("response", section)
        except (ParamNotFoundError, EmptyValueError) as e:
            logger.warning(
                "Пропускаю секцию %r в %s: %s. Нужен response:.",
                section_name,
                config_path,
                e,
            )
            continue

        entry = {"response": response}
        for opt in ("telegramNotification", "notificationText"):
            val = check_param(opt, section, raise_if_not_exists=False)
            if val is not None:
                entry[opt] = val

        commands = [i.strip().lower() for i in section_name.split("|") if i.strip()]
        for cmd in commands:
            if cmd in result:
                logger.warning(
                    "Дубликат команды %r в %s (секция %r) — пропускаю.",
                    cmd, config_path, section_name,
                )
                continue
            result[cmd] = dict(entry)
    return result

def load_raw_auto_response_config(config_path: str):
    try:
        config = create_config_obj(config_path)
        return config
    except FileNotFoundError:
        config = ConfigParser(delimiters=(":",), interpolation=None)
        config.optionxform = str
        return config

def load_raw_auto_delivery_config(config_path: str):
    try:
        config = create_config_obj(config_path)
        return config
    except FileNotFoundError:
        config = ConfigParser(delimiters=(":",), interpolation=None)
        config.optionxform = str
        return config


def _resolve_goods_file(section) -> str | None:
    raw = section.get("goods_file") or section.get("productsFileName")
    if not raw or not raw.strip():
        return None
    raw = raw.strip()
    if raw.startswith("storage/"):
        return raw
    return f"storage/products/{raw}"


def load_auto_delivery_config(config_path: str):
    result = []
    try:
        config = create_config_obj(config_path)
    except FileNotFoundError:
        return result
    except Exception:
        raise

    for section_name in config.sections():
        if section_name.startswith("!"):
            continue
        section = config[section_name]
        lot_id = section.get("lot_id", "").strip()
        if not lot_id:
            logger.warning(
                "Пропускаю секцию %r в %s: не указан lot_id.",
                section_name, config_path,
            )
            continue

        try:
            response = check_param("response", section)
        except (ParamNotFoundError, EmptyValueError) as e:
            logger.warning("Пропускаю секцию %r в %s: %s.", section_name, config_path, e)
            continue

        goods_file = _resolve_goods_file(section)
        # Без файла — обычная (бесконечная) выдача одного текста.
        # С файлом — лимитированная: по одному товару/ключу с каждой строки.
        if goods_file:
            if not os.path.exists(goods_file):
                logger.warning(
                    "Пропускаю секцию %r в %s: файл %r не найден.",
                    section_name, config_path, goods_file,
                )
                continue
            if "$product" not in response:
                logger.warning(
                    "Пропускаю секцию %r в %s: в response нет $product (нужен для лимитированной выдачи).",
                    section_name, config_path,
                )
                continue

        entry = {
            "name": section_name,
            "lot_id": lot_id,
            "goods_file": goods_file,
            "response": response,
        }
        for opt in ("disable", "disableMultiDelivery", "disableAutoDisable", "disableAutoRestore"):
            val = check_param(opt, section, valid_values=["0", "1"], raise_if_not_exists=False)
            if val is not None:
                entry[opt] = val
        result.append(entry)
    return result


