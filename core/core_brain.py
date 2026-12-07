"""Главный мозг NoctaFP.

Держит одну сессию FunPay, общий config.json, паузу между запросами
и горячую загрузку плагинов из папки plugins.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Callable

import requests
from bs4 import BeautifulSoup

from core.bot_setup import load_config, save_config

# Пауза между обращениями к FunPay, чтобы не ловить HTTP 429.
REQUEST_PAUSE_SEC = 1.5
SESSION_REFRESH_SEC = 40 * 60
RATE_CACHE_SEC = 30 * 60  # совместимость со старым интерфейсом курса
STEAM_SEARCH_PAUSE_SEC = 1.2
STEAM_REGIONS = {
    "ru": {"cc": "ru", "currency": "RUB"},
    "kz": {"cc": "kz", "currency": "KZT"},
    "ua": {"cc": "ua", "currency": "UAH"},
    "us": {"cc": "us", "currency": "USD"},
}
CBR_CURRENCIES = {"KZT", "UAH", "USD"}

MenuCallback = Callable[["CoreBrain"], None]


class CoreBrain:
    """Единая точка доступа плагинов к аккаунту, ценам Steam и меню."""

    def __init__(self, root: Path):
        self.root = root
        self.plugins_dir = root / "plugins"
        self.config = load_config(root)
        self.account = None
        self._session_at = 0.0
        self._next_request_at = 0.0
        self._net_lock = threading.Lock()
        self._job_lock = threading.Lock()
        self.menu_items: list[tuple[str, MenuCallback]] = []
        self.plugin_names: list[str] = []
        self.plugin_errors: list[str] = []
        self.jobs: dict[str, threading.Thread] = {}
        self.job_stops: dict[str, threading.Event] = {}
        # Курс ЦБ загружается одним XML-запросом и кешируется на всё время жизни
        # объекта CoreBrain (то есть одного запуска приложения).
        self._cbr_rates: dict[str, float] | None = None
        self._cbr_load_error: str | None = None
        self._cbr_lock = threading.Lock()
        self._fx_rates: dict[str, tuple[float, float]] = {}
        self._steam_search_lock = threading.Lock()
        self._last_steam_search_at = 0.0

    def reload_config(self) -> dict:
        """Перечитывает диск. Если ключ сменился — сессию FunPay открываем заново."""
        previous = str(self.config.get("golden_key", "")).strip()
        self.config = load_config(self.root)
        if str(self.config.get("golden_key", "")).strip() != previous:
            self.account = None
            self._session_at = 0.0
        return self.config

    def save_config(self) -> None:
        save_config(self.root, self.config)

    def add_menu_item(self, title: str, callback: MenuCallback) -> None:
        self.menu_items.append((title, callback))

    def job_alive(self, name: str) -> bool:
        thread = self.jobs.get(name)
        return bool(thread and thread.is_alive())

    def stop_all_jobs(self) -> None:
        for event in self.job_stops.values():
            event.set()

    def try_lock_job(self) -> bool:
        """Один проход репрайсера, импорт или правка CSV за раз."""
        return self._job_lock.acquire(blocking=False)

    def unlock_job(self) -> None:
        if self._job_lock.locked():
            self._job_lock.release()

    def load_plugins(self) -> list[str]:
        """Сканирует plugins/plugin_*.py и заново собирает пункты меню.

        Файл удалили — его пунктов больше нет. Файл появился — register()
        добавит пункты на следующем показе меню. Ошибка в одном плагине
        не роняет остальные.
        """
        self.plugins_dir.mkdir(exist_ok=True)
        self.menu_items.clear()
        self.plugin_names.clear()
        self.plugin_errors.clear()

        for path in sorted(self.plugins_dir.glob("plugin_*.py")):
            before = len(self.menu_items)
            module_name = f"noctafp_plugin_{path.stem}"
            try:
                spec = importlib.util.spec_from_file_location(module_name, path)
                if spec is None or spec.loader is None:
                    raise ImportError(f"не удалось прочитать {path.name}")
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                spec.loader.exec_module(module)
                register = getattr(module, "register", None)
                if not callable(register):
                    raise RuntimeError("нет функции register(brain)")
                register(self)
                self.plugin_names.append(str(getattr(module, "PLUGIN_NAME", path.stem)))
            except Exception as exc:
                del self.menu_items[before:]
                self.plugin_errors.append(f"{path.name}: {exc}")
        return list(self.plugin_names)

    def ensure_account(self):
        """Открывает или обновляет единственную сессию Account."""
        try:
            from FunPayAPI import Account
        except ImportError as exc:
            raise RuntimeError(
                "Пакет FunPayAPI не установлен. Выполните: pip install -r requirements.txt"
            ) from exc

        golden_key = str(self.config.get("golden_key", "")).strip()
        if not golden_key:
            raise RuntimeError("golden_key пуст. Запустите мастер настройки.")

        with self._net_lock:
            stale = (
                self.account is None
                or getattr(self.account, "golden_key", None) != golden_key
                or time.time() - self._session_at > SESSION_REFRESH_SEC
            )
            if stale:
                self._sleep_until_slot()
                account = Account(golden_key, requests_timeout=30)
                try:
                    account.get()
                except Exception as exc:
                    self.account = None
                    raise RuntimeError(self._clean_error(exc)) from exc
                if not (getattr(account, "username", None) or "").strip():
                    self.account = None
                    raise RuntimeError("FunPay не вернул ник. Проверьте golden_key.")
                self.account = account
                self._session_at = time.time()
                self._stamp_slot()
            return self.account

    def funpay_call(self, action: Callable):
        """Выполняет один сетевой вызов FunPay, выдержав паузу очереди."""
        self.ensure_account()
        with self._net_lock:
            self._sleep_until_slot()
            try:
                return action()
            finally:
                self._stamp_slot()

    def _sleep_until_slot(self) -> None:
        delay = self._next_request_at - time.monotonic()
        if delay > 0:
            time.sleep(delay)

    def _stamp_slot(self) -> None:
        self._next_request_at = time.monotonic() + REQUEST_PAUSE_SEC

    def _clean_error(self, exc: Exception) -> str:
        secret = str(self.config.get("golden_key", "")).strip()
        text = str(exc).strip() or exc.__class__.__name__
        if secret and secret in text:
            text = text.replace(secret, "***")
        return text

    def _send(self, http_method: str, api_method: str, headers: dict, payload: dict):
        """Запрос к FunPay через сессию аккаунта. На 429 — одна повторная попытка."""
        account = self.ensure_account()

        def do_request():
            return account.method(http_method, api_method, headers, payload, raise_not_200=False)

        response = self.funpay_call(do_request)
        if response.status_code == 429:
            print("FunPay вернул HTTP 429. Жду 20 секунд и повторяю запрос один раз.")
            time.sleep(20)
            response = self.funpay_call(do_request)
        return response

    def _get_fp_session(self):
        import requests
        gk = str(self.config.get("golden_key", "")).strip()
        ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        sess = requests.Session()
        sess.cookies.set("golden_key", gk, domain="funpay.com", path="/")
        sess.headers.update({"User-Agent": ua, "Accept-Language": "ru,en;q=0.9"})
        return sess

    def update_lot_price(self, lot_id, new_price):
        import requests
        offer_id = str(lot_id).strip()
        if not offer_id.isdigit():
            return "failed"
        gk = str(self.config.get("golden_key", "")).strip()
        ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        sess = requests.Session()
        sess.cookies.set("golden_key", gk, domain="funpay.com", path="/")
        sess.headers.update({"User-Agent": ua, "Accept-Language": "ru,en;q=0.9"})
        edit_url = f"https://funpay.com/lots/offerEdit?offer={offer_id}"
        try:
            self._sleep_until_slot()
            r_get = sess.get(edit_url, headers={"Accept": "*/*", "X-Requested-With": "XMLHttpRequest"}, timeout=30)
        except Exception as exc:
            print(f"Лот {offer_id}: сетевая ошибка offerEdit ({self._clean_error(exc)}).")
            return "failed"
        self._stamp_slot()
        if r_get.status_code != 200:
            print(f"Лот {offer_id}: offerEdit HTTP {r_get.status_code}")
            return "failed"
        html = _html_from_offer_response(r_get)
        fields = parse_offer_form(html)
        if "price" not in fields:
            print(f"Мор {offer_id}: нет price")
            return "failed"
        fields["price"] = _format_price(new_price, fields.get("price", ""))
        fields["location"] = "trade"
        payload = {k: "" if v is None else str(v) for k, v in fields.items()}
        if bool(self.config.get("dry_run")):
            print(f"[dry-run] лот {offer_id}: {payload['price']} иуб.")
            return "dry-run"
        hdr = {"Accept": "application/json, text/javascript, */*; q=0.01", "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8", "X-Requested-With": "XMLHttpRequest", "Origin": "https://funpay.com", "Referer": edit_url}
        try:
            self._sleep_until_slot()
            r_post = sess.post("https://funpay.com/lots/offerSave", data=payload, headers=hdr, timeout=30)
        except Exception as exc:
            print(f"Лот {offer_id}: сетевая ошибка offerSave ({self._clean_error(exc)}).")
            return "failed"
        self._stamp_slot()
        if r_post.status_code != 200:
            print(f"Лот {offer_id}: offerSave HTTP {r_post.status_code}")
            return "failed"
        body = r_post.json()
        if isinstance(body, dict) and body.get("error"):
            print(f"Лот {offer_id}: отклонено {body}")
            return "failed"
        print(f"Лот {offer_id}: цена сохранена ({payload['price']} руб.).")
        return "saved"
    def _get_cbr_rates(self) -> dict[str, float]:
        """Возвращает снимок курсов KZT/UAH/USD к RUB из ЦБ РФ.

        XML ЦБ запрашивается не чаще одного раза за запуск. Даже при сетевой
        ошибке результат попытки кешируется, чтобы не засыпать API повторами.
        """
        with self._cbr_lock:
            if self._cbr_load_error:
                raise RuntimeError(self._cbr_load_error)
            if self._cbr_rates is not None:
                return self._cbr_rates
            rates = _rates_from_cbr(CBR_CURRENCIES)
            if not rates:
                self._cbr_load_error = (
                    "Не удалось получить курсы ЦБ РФ (XML_daily.asp). "
                    "Проверьте соединение и перезапустите NoctaFP для новой попытки."
                )
                self._cbr_rates = {}
                raise RuntimeError(self._cbr_load_error)
            missing = CBR_CURRENCIES - rates.keys()
            self._cbr_rates = rates
            if missing:
                # Частичный ответ кешируем, но отсутствие нужной валюты сообщим
                # именно при запросе этой валюты.
                print("ЦБ РФ не вернул курсы: " + ", ".join(sorted(missing)) + ".")
            return self._cbr_rates

    def get_kzt_rate(self) -> float:
        """Сколько рублей стоит 1 KZT по курсу ЦБ РФ."""
        return self.get_fx_to_rub("KZT")

    def get_fx_to_rub(self, currency: str) -> float:
        """Курс: сколько рублей стоит 1 единица валюты Steam.

        RUB не конвертируется. KZT, UAH и USD берутся из ЦБ РФ и используют
        общий кешированный XML-снимок в пределах текущего запуска.
        """
        code = (currency or "").upper().strip()
        if code in {"RUB", "RUR"}:
            return 1.0
        if code in CBR_CURRENCIES:
            rates = self._get_cbr_rates()
            rate = rates.get(code)
            if rate is None or rate <= 0:
                raise RuntimeError(f"ЦБ РФ не вернул корректный курс {code} к рублю.")
            return rate

        cached = self._fx_rates.get(code)
        if cached and time.time() - cached[1] < RATE_CACHE_SEC:
            return cached[0]

        # Для нецелевых валют сохраняется прежний запасной механизм.
        rate = _rate_from_erapi(code)
        if rate is None or rate <= 0:
            raise RuntimeError(f"Не удалось получить курс {code} к рублю.")
        self._fx_rates[code] = (rate, time.time())
        return rate

    def search_steam_app(self, clean_title: str) -> tuple[str, str] | None:
        """Ищет игру в Steam и возвращает (app:ID, официальное название).

        Совпадение считается уверенным только при равенстве нормализованных
        названий. Между началами запросов выдерживается пауза не менее 1.2 с.
        """
        title = _normalize_game_title(clean_title)
        if not title:
            return None

        with self._steam_search_lock:
            wait = STEAM_SEARCH_PAUSE_SEC - (time.monotonic() - self._last_steam_search_at)
            if self._last_steam_search_at and wait > 0:
                time.sleep(wait)
            url = "https://store.steampowered.com/api/storesearch/"
            try:
                self._last_steam_search_at = time.monotonic()
                response = requests.get(
                    url,
                    params={"term": clean_title, "l": "english", "cc": "kz"},
                    headers={"User-Agent": "Mozilla/5.0 NoctaFP/1.1", "Accept": "application/json"},
                    timeout=20,
                )
                response.raise_for_status()
                payload = response.json()
            except (requests.RequestException, ValueError) as exc:
                print(f"[Steam поиск] не удалось найти «{clean_title}»: {self._clean_error(exc)}")
                return None

        items = payload.get("items", []) if isinstance(payload, dict) else []
        if not isinstance(items, list):
            return None
        exact = []
        for item in items:
            if not isinstance(item, dict) or item.get("id") is None or not item.get("name"):
                continue
            if _normalize_game_title(str(item["name"])) == title:
                exact.append(item)
        # Если точных совпадений несколько — ID неоднозначен, отправляем на проверку.
        if len(exact) != 1:
            return None
        item = exact[0]
        return f"app:{item['id']}", str(item["name"])

    def get_steam_price(self, target: str, region: str, allow_fallback: bool = True) -> tuple[float, str] | None:
        """Цена Steam в валюте региона. target: app/ID, app:ID, sub/ID или ссылка.

        Возвращает (сумма, код валюты) либо None, если Steam не отдал платную цену.
        Региональные cc поддерживаются для ru, kz, ua и us.
        """
        kind, raw_id = parse_steam_target(target)
        country = normalize_steam_region(region)
        if country == "ru" and allow_fallback: 
            res = self.get_steam_price(target, "ru", allow_fallback=False)
            if res is not None:
                return res
            print(f"[fallback ru -> kz] {target}: using KZ price")
            return self.get_steam_price(target, "kz", allow_fallback=False)
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) NoctaFP/1.1",
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
        }
        try:
            if kind == "app":
                url = (
                    "https://store.steampowered.com/api/appdetails"
                    f"?appids={raw_id}&cc={country}"
                )
                response = requests.get(url, headers=headers, timeout=25)
                response.raise_for_status()
                payload = response.json()
                node = payload.get(str(raw_id), {})
                if not node.get("success"):
                    return None
                overview = (node.get("data") or {}).get("price_overview")
                if not isinstance(overview, dict) or overview.get("final") is None:
                    return None
                return float(overview["final"]) / 100, str(overview.get("currency") or "")

            url = (
                "https://store.steampowered.com/api/packagedetails"
                f"?packageids={raw_id}&cc={country}"
            )
            response = requests.get(url, headers=headers, timeout=25)
            response.raise_for_status()
            payload = response.json()
            node = payload.get(str(raw_id), {})
            if not node.get("success"):
                return None
            price = (node.get("data") or {}).get("price")
            if not isinstance(price, dict) or price.get("final") is None:
                return None
            return float(price["final"]) / 100, str(price.get("currency") or "")
        except (requests.RequestException, ValueError, TypeError) as exc:
            raise RuntimeError(f"Ошибка запроса цены Steam ({country.upper()}): {self._clean_error(exc)}") from exc

    def calculate_fp_price(self, steam_amount: float, currency: str, markup_percent: float) -> float:
        """Цена лота в рублях, чтобы после комиссий осталась себестоимость и наценка.

        Себестоимость = цена Steam в ₽ × (1 + комиссия пополнения).
        Цена FunPay = себестоимость × (1 + наценка) / (1 − комиссия вывода).
        """
        if steam_amount <= 0:
            raise ValueError("Цена Steam должна быть больше нуля.")
        if markup_percent <= -100:
            raise ValueError("Наценка не может быть −100% и ниже.")

        rub = steam_amount * self.get_fx_to_rub(currency)
        topup = float(self.config["topup_fee_percent"]) / 100
        withdraw = float(self.config["withdraw_fee_percent"]) / 100
        if withdraw >= 1:
            raise ValueError("Комиссия вывода должна быть меньше 100%.")

        cost = rub * (1 + topup)
        price = cost * (1 + markup_percent / 100) / (1 - withdraw)
        return round(price, 2)

    def convert_to_rub(self, amount: float, currency: str, rates=None) -> float:
        return float(amount) * self.get_fx_to_rub(currency)

    def calculate_final_price(self, cost_rub: float, markup_percent: float) -> float:
        return self.calculate_fp_price(cost_rub, "RUB", markup_percent)

    def find_steam_game(self, clean_title: str):
        return self.search_steam_app(clean_title)

    def send_discord(self, text: str) -> None:
        """Шлёт короткий отчёт, если в конфиге указан webhook Discord."""
        url = str(self.config.get("discord_webhook_url", "")).strip()
        if not url:
            return
        allowed = ("https://discord.com/api/webhooks/", "https://discordapp.com/api/webhooks/")
        if not url.startswith(allowed):
            print("Discord webhook пропущен: в конфиге не адрес webhook Discord.")
            return
        try:
            response = requests.post(url, json={"content": text[:1900]}, timeout=15)
        except requests.RequestException as exc:
            print(f"Discord webhook не доставлен: {exc}")
            return
        if response.status_code >= 300:
            print(f"Discord webhook ответил HTTP {response.status_code}.")


def parse_steam_target(target: str) -> tuple[str, str]:
    """Разбирает app/sub id или ссылку вида /app/1245620/."""
    import re

    text = (target or "").strip()
    link = re.search(r"/(app|sub)/(\d+)", text, flags=re.IGNORECASE)
    if link:
        return link.group(1).lower(), link.group(2)
    colon = re.fullmatch(r"\s*(app|appid|sub|package|pkg)\s*:\s*(\d+)\s*", text, flags=re.IGNORECASE)
    if colon:
        kind = colon.group(1).lower()
        return ("app" if kind in {"app", "appid"} else "sub"), colon.group(2)
    if "/" in text:
        kind, raw_id = text.split("/", 1)
        kind = kind.strip().lower()
        raw_id = raw_id.strip()
        if kind in {"app", "appid"} and raw_id.isdigit():
            return "app", raw_id
        if kind in {"sub", "package", "pkg"} and raw_id.isdigit():
            return "sub", raw_id
    if text.isdigit():
        return "app", text
    raise ValueError(f"не понял steam_target «{text}»")


def parse_offer_form(html: str) -> dict[str, str]:
    """Собирает поля формы лота.

    Пропускает disabled-поля и кнопки. У select без selected берёт первый
    активный option. Снятая галочка уходит пустой строкой, чтобы FunPay
    не потерял признак active.
    """
    soup = BeautifulSoup(html, "html.parser")
    form = soup.find("form") or soup
    fields: dict[str, str] = {}

    for tag in form.find_all("input"):
        if tag.has_attr("disabled"):
            continue
        name = tag.get("name")
        if not name:
            continue
        input_type = (tag.get("type") or "text").lower()
        if input_type in {"button", "submit", "reset", "image", "file"}:
            continue
        if input_type == "checkbox":
            fields[name] = (tag.get("value") or "on") if tag.has_attr("checked") else ""
            continue
        if input_type == "radio":
            if tag.has_attr("checked"):
                fields[name] = tag.get("value") or ""
            continue
        fields[name] = tag.get("value") or ""

    for tag in form.find_all("textarea"):
        if tag.has_attr("disabled"):
            continue
        name = tag.get("name")
        if not name:
            continue
        fields[name] = tag.get_text() or ""

    for tag in form.find_all("select"):
        if tag.has_attr("disabled"):
            continue
        name = tag.get("name")
        if not name:
            continue
        chosen = None
        for option in tag.find_all("option"):
            if option.has_attr("selected"):
                chosen = option
                break
        if chosen is None:
            for option in tag.find_all("option"):
                if not option.has_attr("disabled"):
                    chosen = option
                    break
        if chosen is not None:
            fields[name] = chosen.get("value") if chosen.get("value") is not None else (chosen.get_text() or "")

    # Кнопки <button> в сохранение не попадают.
    return fields


def _html_from_offer_response(response) -> str:
    text = response.text or ""
    stripped = text.lstrip()
    if "json" in response.headers.get("content-type", "") or stripped.startswith(("{", "[")):
        try:
            payload = response.json()
        except ValueError:
            return text
        if isinstance(payload, dict):
            html = payload.get("html")
            if isinstance(html, str):
                return html
        return ""
    return text


def _format_price(new_price: float, previous: str) -> str:
    rendered = f"{new_price:.2f}"
    if "," in previous and "." not in previous:
        return rendered.replace(".", ",")
    return rendered


def normalize_steam_region(region: str | None) -> str:
    """Нормализует код региона к одному из поддерживаемых Steam cc."""
    code = (region or "kz").strip().lower()
    if code not in STEAM_REGIONS:
        raise ValueError(f"Неизвестный регион Steam «{region}». Допустимо: ru, kz, ua, us.")
    return str(STEAM_REGIONS[code]["cc"])


def _normalize_game_title(value: str) -> str:
    """Оставляет только буквенно-цифровые Unicode-символы в нижнем регистре."""
    return "".join(char.lower() for char in (value or "") if char.isalnum())


def _rates_from_cbr(currencies: set[str]) -> dict[str, float]:
    """Загружает один снимок ежедневных курсов XML ЦБ РФ для заданных валют."""
    try:
        response = requests.get("https://www.cbr.ru/scripts/XML_daily.asp", timeout=20)
        response.raise_for_status()
        root = ET.fromstring(response.content)
    except (requests.RequestException, ET.ParseError):
        return {}

    rates: dict[str, float] = {}
    for node in root.findall("Valute"):
        code = (node.findtext("CharCode") or "").upper()
        if code not in currencies:
            continue
        nominal = _xml_float(node.findtext("Nominal"))
        value = _xml_float(node.findtext("Value"))
        if nominal and value and nominal > 0:
            rates[code] = value / nominal
    return rates


def _kzt_rate_from_cbr() -> float | None:
    """Оставлено для совместимости со старым кодом и тестами."""
    return _rates_from_cbr({"KZT"}).get("KZT")


def _rate_from_erapi(currency: str) -> float | None:
    url = f"https://open.er-api.com/v6/latest/{currency.upper()}"
    try:
        response = requests.get(url, timeout=20)
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError):
        return None
    if payload.get("result") != "success":
        return None
    rub = (payload.get("rates") or {}).get("RUB")
    try:
        return float(rub)
    except (TypeError, ValueError):
        return None


def _xml_float(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return float(value.replace(",", ".").strip())
    except ValueError:
        return None
