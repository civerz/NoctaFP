"""Мини-бот №1: мастер онбординга.

Спрашивает golden_key в консоли, проверяет его живым запросом к FunPay
и записывает локальный config.json. Ключ в исходниках не хранится.
"""

from __future__ import annotations

import json
from pathlib import Path

DEFAULT_CONFIG = {
    "golden_key": "",
    "title_separator": "🌌💙",
    "topup_fee_percent": 3.0,
    "withdraw_fee_percent": 3.0,
    "min_safe_price_rub": 100,
    "check_interval_min": 30,
    "dry_run": False,
    "discord_webhook_url": "",
}


def config_path(root: Path) -> Path:
    return root / "config.json"


def load_config(root: Path) -> dict:
    """Читает config.json и дополняет его значениями по умолчанию."""
    path = config_path(root)
    data = DEFAULT_CONFIG.copy()
    if path.exists():
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            raise ValueError("config.json должен быть объектом JSON")
        data.update(raw)
    return data


def save_config(root: Path, data: dict) -> Path:
    """Атомарно сохраняет конфиг, чтобы оборванная запись не портила ключ."""
    path = config_path(root)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(payload, encoding="utf-8")
    temporary.replace(path)
    return path


def needs_setup(root: Path) -> bool:
    """Мастер нужен, если файла нет, он битый или golden_key пустой."""
    path = config_path(root)
    if not path.exists():
        return True
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return True
    if not isinstance(data, dict):
        return True
    return not str(data.get("golden_key", "")).strip()


def _mask_secret(secret: str, text: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "***")
    return text


def _prompt(text: str) -> str:
    return input(text).strip()


def _prompt_float(text: str, default: float, minimum: float, maximum: float) -> float:
    while True:
        raw = _prompt(f"{text} [{default:g}]: ").replace(",", ".")
        if not raw:
            return float(default)
        try:
            value = float(raw)
        except ValueError:
            print("  Нужно число. Попробуйте ещё раз.")
            continue
        if value < minimum or value > maximum:
            print(f"  Допустимо от {minimum:g} до {maximum:g}.")
            continue
        return value


def _validate_golden_key(golden_key: str) -> str:
    """Возвращает ник аккаунта или бросает исключение с понятным текстом."""
    try:
        from FunPayAPI import Account
    except ImportError as exc:
        raise RuntimeError(
            "Пакет FunPayAPI не установлен. Выполните: pip install -r requirements.txt"
        ) from exc

    try:
        account = Account(golden_key).get()
    except Exception as exc:
        message = _mask_secret(golden_key, str(exc)).strip() or exc.__class__.__name__
        raise RuntimeError(message) from exc

    username = (getattr(account, "username", None) or "").strip()
    if not username:
        raise RuntimeError("FunPay не вернул ник. Ключ не принят.")
    return username


def run_setup(root: Path) -> dict:
    """Пошаговый опрос. Пустой ввод у разделителя и комиссий оставляет текущее значение."""
    current = DEFAULT_CONFIG.copy()
    path = config_path(root)
    if path.exists():
        try:
            current = load_config(root)
        except (OSError, json.JSONDecodeError, ValueError):
            print("Текущий config.json повреждён. Соберу новый на значениях по умолчанию.")
            current = DEFAULT_CONFIG.copy()

    print()
    print("Мастер настройки NoctaFP")
    print("Ключ берётся из куки golden_key в браузере, где вы уже вошли на funpay.com.")
    print("В код он не записывается — только в локальный config.json.")
    print()

    username = ""
    golden_key = ""
    while not username:
        golden_key = _prompt("golden_key: ")
        if not golden_key:
            print("  Ключ пустой. Вставьте значение куки и нажмите Enter.")
            continue
        try:
            username = _validate_golden_key(golden_key)
        except RuntimeError as exc:
            print(f"  Ключ не принят: {exc}")
            print("  Введите другой golden_key.")
            continue
        print(f"  Аккаунт подтверждён: {username}")

    default_separator = str(current.get("title_separator") or DEFAULT_CONFIG["title_separator"])
    separator = _prompt(f"Разделитель в названии лота [{default_separator}]: ")
    if not separator:
        separator = default_separator

    topup = _prompt_float(
        "Комиссия пополнения, %",
        float(current.get("topup_fee_percent", DEFAULT_CONFIG["topup_fee_percent"])),
        0,
        100,
    )
    withdraw = _prompt_float(
        "Комиссия вывода, %",
        float(current.get("withdraw_fee_percent", DEFAULT_CONFIG["withdraw_fee_percent"])),
        0,
        99,
    )

    current["golden_key"] = golden_key
    current["title_separator"] = separator
    current["topup_fee_percent"] = topup
    current["withdraw_fee_percent"] = withdraw
    # На всякий случай дописываем поля, которых не было в старом файле.
    for key, value in DEFAULT_CONFIG.items():
        current.setdefault(key, value)

    save_config(root, current)
    print(f"Сохранено: {path}")
    print(f"Продавец: {username}. Разделитель: {separator}.")
    print(f"Комиссии: пополнение {topup:g}%, вывод {withdraw:g}%.")
    return current
