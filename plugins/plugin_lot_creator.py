"""Плагин авто-создания лотов Steam Gift на FunPay с фильтрами, автопереводом RU->EN и КД."""

from __future__ import annotations

import csv
import json
import random
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from rich.table import Table

from core.ui import console, print_panel, print_status, spinner_status
from plugins.plugin_repricer import CSV_FILENAME, ensure_csv_exists, load_game_rows

if TYPE_CHECKING:
    from core.core_brain import CoreBrain

PLUGIN_NAME = "Авто-создатель лотов (Steam Gift)"
PLUGIN_ORDER = 30

STATE_FILENAME = "lot_creator_state.json"
DEFAULT_TEMPLATE = {
    "title_ru": "{game_name} - STEAM GIFT - {region}",
    "desc_ru": (
        "🎮 Официальная игра {game_name} подарком (Steam Gift) для аккаунтов региона {region_ru} ({region}).\n"
        "⚡ Быстрая отправка после оплаты, 100% гарантия активации."
    ),
    "payment_msg_ru": "Спасибо за покупку {game_name} ({region})! Отправьте ссылку на ваш профиль Steam в чат заказа.",
    "create_regions": ["ru", "kz"],
    "target_platform": "steam",
    "target_platform": "steam",
    "min_steam_game_price_rub": 500.0,
    "create_cooldown_sec": 60,
    "max_lots_per_run": 15,
    "run_cooldown_min": 90,
    "default_markup_percent": 10.0,
}

REGION_NAMES_RU = {"ru": "Россия", "kz": "Казахстан", "ua": "Украина", "us": "США"}


def register(brain: CoreBrain) -> None:
    brain.add_menu_item("Авто-создание лотов Steam Gift (сканер каталога FunPay)", open_creator_menu)


def open_creator_menu(brain: CoreBrain) -> None:
    brain.reload_config()
    _ensure_creator_defaults(brain)

    while True:
        cfg = brain.config
        console.print()
        console.print("  [bold #4A89F3]1.[/] Запустить сканер каталога FunPay и создать новые лоты")
        console.print("  [bold #4A89F3]2.[/] Настроить фильтры (регионы, мин. цена Steam, КД и лимиты)")
        console.print("  [bold #4A89F3]3.[/] Настроить шаблон заголовка, описания и сообщения после покупки")
        console.print("  [bold #64748B]0.[/] Назад")
        choice = console.input("  [bold #4A89F3]›[/] Выбор: ").strip()

        if choice == "0":
            return
        if choice == "1":
            _run_catalog_creator(brain)
        elif choice == "2":
            _configure_limits(brain)
        elif choice == "3":
            _configure_templates(brain)
        else:
            print_status("Такого пункта нет.", "warn")


def _ensure_creator_defaults(brain: CoreBrain) -> None:
    changed = False
    for k, v in DEFAULT_TEMPLATE.items():
        if k not in brain.config:
            brain.config[k] = v
            changed = True
    if changed:
        brain.save_config()


def _configure_limits(brain: CoreBrain) -> None:
    cfg = brain.config
    console.print()
    plat = console.input(f"  [bold #4A89F3]›[/] Платформа (steam/pc/ps/xbox/epic/any) [{cfg.get('target_platform','steam')}]: ").strip().lower()
    if plat:
        cfg["target_platform"] = plat
    regs = console.input(f"  [bold #4A89F3]›[/] Регионы через запятую [{','.join(cfg['create_regions'])}]: ").strip()
    if regs:
        parsed = [r.strip().lower() for r in regs.split(",") if r.strip().lower() in ("ru", "kz", "ua", "us")]
        if parsed:
            cfg["create_regions"] = parsed

    min_p = console.input(f"  [bold #4A89F3]›[/] Мин. цена игры в Steam, ₽ [{cfg['min_steam_game_price_rub']:g}]: ").strip().replace(",", ".")
    if min_p:
        cfg["min_steam_game_price_rub"] = max(1.0, float(min_p))

    cd = console.input(f"  [bold #4A89F3]›[/] КД между лотами, сек [{cfg['create_cooldown_sec']}]: ").strip()
    if cd.isdigit():
        cfg["create_cooldown_sec"] = max(15, int(cd))

    limit = console.input(f"  [bold #4A89F3]›[/] Макс. лотов за один запуск [{cfg['max_lots_per_run']}]: ").strip()
    if limit.isdigit():
        cfg["max_lots_per_run"] = max(1, int(limit))

    run_cd = console.input(f"  [bold #4A89F3]›[/] КД между запусками, мин [{cfg['run_cooldown_min']}]: ").strip()
    if run_cd.isdigit():
        cfg["run_cooldown_min"] = max(0, int(run_cd))

    mk = console.input(f"  [bold #4A89F3]›[/] Наценка по умолчанию, % [{cfg['default_markup_percent']:g}]: ").strip().replace(",", ".")
    if mk:
        cfg["default_markup_percent"] = float(mk)

    brain.save_config()
    print_status("Параметры авто-создателя сохранены.", "ok")


def _load_clean_template(path: Path) -> str:
    if not path.exists(): return ""
    return "\n".join(l for l in path.read_text(encoding="utf-8").splitlines() if not l.strip().startswith("#")).strip()

def _configure_templates(brain: CoreBrain) -> None:
    import os
    cfg = brain.config
    t_ru = console.input(f"  [bold #4A89F3]›[/] Заголовок RU [{cfg['title_ru']}]: ").strip()
    if t_ru: cfg["title_ru"] = t_ru
    d_path, p_path = brain.root / "lot_template.txt", brain.root / "payment_msg_template.txt"
    note = "# ПАМЯТКА: пишите текст ниже. Переменные: {game_name}, {region}, {region_ru}, {price_rub}. Строки с # игнорируются.\n\n"
    d_path.write_text(note + (_load_clean_template(d_path) or cfg["desc_ru"]) + "\n", encoding="utf-8")
    p_path.write_text(note + (_load_clean_template(p_path) or cfg["payment_msg_ru"]) + "\n", encoding="utf-8")
    os.startfile(str(d_path)); os.startfile(str(p_path))
    console.input("  [bold #4A89F3]›[/] Сохраните файлы в Блокноте (Ctrl+S) и нажмите Enter... ")
    if _load_clean_template(d_path): cfg["desc_ru"] = _load_clean_template(d_path)
    if _load_clean_template(p_path): cfg["payment_msg_ru"] = _load_clean_template(p_path)
    brain.save_config(); print_status("Шаблоны обновлены!", "ok")

def _translate_ru_to_en(text: str) -> str:
    t = text.replace("{region_ru}", "{region}")
    tk, mk = {}, t
    for i, v in enumerate(("{game_name}", "{lot_name}", "{region}", "{price_rub}")):
        if v in mk: m = f"__V{i}__"; tk[m] = v; mk = mk.replace(v, m)
    res = ""
    try:
        r = requests.get("https:"+chr(47)*2+"https://googleapis.com"+chr(47)+"translate_a"+chr(47)+"single", params={"client":"gtx","sl":"ru","tl":"en","dt":"t","q":mk}, timeout=8)
        if r.status_code == 200: res = "".join(x[0] for x in r.json()[0] if x and x[0])
    except Exception: pass
    if not res or re.search(r"[А-Яа-яЁё]", res):
        try:
            r2 = requests.get("https:"+chr(47)*2+"api.mymemory.translated.net"+chr(47)+"get", params={"q":mk[:450],"langpair":"ru"+chr(124)+"en"}, timeout=8)
            if r2.status_code == 200: res = r2.json().get("responseData",{}).get("translatedText","")
        except Exception: pass
    for m, v in tk.items(): res = res.replace(m, v)
    res = re.sub(r"[А-Яа-яЁё]+", "", res).strip()
    return res or "{lot_name} - STEAM GIFT - {region}"

def _check_run_cooldown(root: Path, cooldown_min: int) -> tuple[bool, int]:
    if cooldown_min <= 0:
        return True, 0
    state_path = root / STATE_FILENAME
    if not state_path.exists():
        return True, 0
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        last_ts = float(data.get("last_run_ts", 0))
    except Exception:
        return True, 0
    elapsed = time.time() - last_ts
    need = cooldown_min * 60
    if elapsed < need:
        return False, int(need - elapsed)
    return True, 0


def _save_run_timestamp(root: Path, created_count: int) -> None:
    state_path = root / STATE_FILENAME
    state_path.write_text(
        json.dumps({"last_run_ts": time.time(), "last_created": created_count}, indent=2) + "\n",
        encoding="utf-8",
    )


def _run_catalog_creator(brain: CoreBrain) -> None:
    brain.reload_config()
    cfg = brain.config
    allowed, wait_sec = _check_run_cooldown(brain.root, int(cfg.get("run_cooldown_min", 90)))
    if not allowed:
        mins, secs = divmod(wait_sec, 60)
        print_status(f"Защитный КД между запусками активен. Осталось подождать: {mins} мин {secs} сек.", "warn")
        return

    ensure_csv_exists(brain.root)
    existing_games = {r.game_name.lower() for r in load_game_rows(brain.root)}
    regions = [r.lower() for r in cfg.get("create_regions", ["ru", "kz"])]
    min_steam_rub = float(cfg.get("min_steam_game_price_rub", 500.0))
    base_cd = int(cfg.get("create_cooldown_sec", 60))
    max_lots = int(cfg.get("max_lots_per_run", 15))
    markup = float(cfg.get("default_markup_percent", 10.0))
    dry_run = bool(cfg.get("dry_run"))

    tpl_file = brain.root / "lot_template.txt"
    if tpl_file.exists() and _load_clean_template(tpl_file):
        cfg["desc_ru"] = _load_clean_template(tpl_file)
    with spinner_status("Подготовка шаблонов (автоперевод RU ➔ EN) и загрузка курсов ЦБ..."):
        rates = brain._get_cbr_rates()
        tpl_en = {
            "title_en": _translate_ru_to_en(cfg["title_ru"]),
            "desc_en": _translate_ru_to_en(cfg["desc_ru"]),
            "payment_msg_en": _translate_ru_to_en(cfg["payment_msg_ru"]),
        }
        session = brain._get_fp_session()
        home = session.get("https://funpay.com/", timeout=20)
        home.raise_for_status()
        soup = BeautifulSoup(home.text, "html.parser")

    key_nodes: list[tuple[str, str]] = []
    seen_nodes: set[str] = set()
    for ul in soup.select("ul.list-inline"):
        title_el = ul.find_previous_sibling(class_="game-title")
        if not title_el:
            continue
        game_title = title_el.get_text(strip=True)
        for link in ul.select("a"):
            if "ключи" not in link.get_text(strip=True).lower():
                continue
            m = re.search(r"/lots/(\d+)/?", link.get("href", ""))
            if m and m.group(1) not in seen_nodes:
                seen_nodes.add(m.group(1))
                key_nodes.append((m.group(1), game_title))

    if not key_nodes:
        print_status("Не удалось получить список разделов «Ключи» с главной страницы FunPay.", "err")
        return

    print_status(f"Найдено разделов «Ключи» в каталоге: {len(key_nodes)}. Начинаю умный отбор (лимит {max_lots} лотов)...", "info")
    created_total = 0

    for node_id, catalog_game in key_nodes:
        if created_total + len(regions) > max_lots and created_total > 0:
            break
        if catalog_game.lower() in existing_games:
            continue

        time.sleep(random.uniform(2.0, 4.0))
        form_info = _inspect_offer_form(session, node_id, catalog_game, cfg.get("target_platform", "steam"))
        if form_info is None:
            continue

        found = brain.find_steam_game(catalog_game)
        if found is None:
            continue
        steam_target, steam_title = found
        if steam_title.lower() in existing_games:
            continue

        base_check = brain.get_steam_price(steam_target, "kz", allow_fallback=True)
        if base_check is None:
            continue
        base_rub = brain.convert_to_rub(base_check[0], base_check[1], rates)
        if base_rub < min_steam_rub:
            console.print(f"  [#64748B]• Пропуск {steam_title}: цена в Steam {base_rub:.0f} ₽ < {min_steam_rub:.0f} ₽[/]")
            continue

        for reg in regions:
            if created_total >= max_lots:
                break
            price_data = brain.get_steam_price(steam_target, reg, allow_fallback=(reg == "ru"))
            if price_data is None:
                continue
            cost_rub = brain.convert_to_rub(price_data[0], price_data[1], rates)
            sell_price = brain.calculate_final_price(cost_rub, markup)

            if dry_run:
                console.print(
                    f"  [bold #38BDF8][◈ DRY-RUN][/] Создал бы лот: [bold #DCEBFF]{steam_title}[/] [{reg.upper()}] ➔ {sell_price:.2f} ₽"
                )
                created_total += 1
                continue

            time.sleep(random.uniform(6.0, 11.0))
            new_offer_id = _submit_new_offer(session, brain, form_info, cfg, tpl_en, steam_title, reg, sell_price)
            if new_offer_id:
                _append_lot_to_csv(brain.root, new_offer_id, steam_title, steam_target, reg, markup)
                existing_games.add(steam_title.lower())
                created_total += 1
                console.print(
                    f"  [bold #22C55E][✔ СОЗДАНО][/] Лот #{new_offer_id} • {steam_title} [{reg.upper()}] ➔ [bold #7FB3FF]{sell_price:.2f} ₽[/]"
                )
                if created_total < max_lots:
                    wait = random.uniform(max(15, base_cd - 15), base_cd + 15)
                    console.print(f"  [#64748B]⏳ Защитный КД перед следующим лотом: {wait:.0f} сек...[/]")
                    time.sleep(wait)

    if created_total > 0 and not dry_run:
        _save_run_timestamp(brain.root, created_total)
    print_status(f"Завершено. Создано новых лотов: {created_total}.", "ok")


def _inspect_offer_form(session, node_id: str, game_name: str, target_platform: str = "steam") -> dict | None:
    console.print(f"  [#64748B]• Проверка #{node_id} ({game_name})...[/]")
    want = {"steam":("steam","pc"),"pc":("pc","steam"),"ps":("ps4","ps5","playstation","ps"),"xbox":("xbox",),"epic":("epic",)}.get(target_platform, (target_platform,))
    try: resp = session.get("https:"+chr(47)*2+"funpay.com"+chr(47)+"lots"+chr(47)+"offerEdit", params={"node": node_id}, timeout=20)
    except Exception: return None
    if resp.status_code != 200: return None
    soup = BeautifulSoup(resp.text, "html.parser")
    form = soup.select_one("form.form-offer-editor, form[action*=offerSave]")
    if not form: return None
    hidden = {i.get("name"): i.get("value", "") for i in form.select("input[type=hidden][name]") if i.get("name")}
    selects, reg_opts, has_gift, has_plat, ok_plat = {}, {}, False, False, (target_platform == "any")
    for sel in form.select("select[name]"):
        name = sel.get("name", "")
        opts = [(o.get("value", ""), o.get_text(strip=True)) for o in sel.select("option") if o.get("value")]
        if not opts: continue
        if "region" in name.lower(): reg_opts[name] = opts; continue
        if any(w in t.lower() for _, t in opts for w in ("pc","steam","ps","ps4","ps5","xbox","epic","ubisoft")): has_plat = True
        chosen = ""
        for v, t in opts:
            low = t.lower()
            if "подарк" in low or "gift" in low: chosen, has_gift = v, True
            elif target_platform != "any" and any(k == low or k in low for k in want): chosen, ok_plat = v, True
            elif "standard" in low and not chosen: chosen = v
            elif low in ("игра", "game") and not chosen: chosen = v
        selects[name] = chosen or opts[0][0]
    if not has_gift or (has_plat and not ok_plat): return None
    return {"node_id": node_id, "hidden": hidden, "selects": selects, "region_options": reg_opts}

def _submit_new_offer(session, brain, form_info, cfg, tpl_en, game_name, region, price_rub):
    vm = {"game_name": game_name, "lot_name": game_name, "region": region.upper(), "region_ru": REGION_NAMES_RU.get(region, region.upper()), "price_rub": f"{price_rub:.2f}"}
    pl = dict(form_info["hidden"]); pl.update(form_info["selects"])
    tr = REGION_NAMES_RU.get(region, "СНГ").lower()
    for rn, ro in form_info.get("region_options", {}).items():
        pk = next((v for v, t in ro if tr in t.lower()), "") or next((v for v, t in ro if "снг" in t.lower() or "global" in t.lower()), "")
        pl[rn] = pk or ro[0][0]
    pl.update({"offer_id": "0", "node_id": form_info["node_id"], "fields[summary][ru]": cfg["title_ru"].format(**vm), "fields[summary][en]": tpl_en["title_en"].format(**vm), "fields[desc][ru]": cfg["desc_ru"].format(**vm), "fields[desc][en]": tpl_en["desc_en"].format(**vm), "fields[payment_msg][ru]": cfg["payment_msg_ru"].format(**vm), "fields[payment_msg][en]": tpl_en["payment_msg_en"].format(**vm), "price": f"{price_rub:.2f}", "amount": "999", "active": "on"})
    u_base = "https:"+chr(47)*2+"funpay.com"+chr(47)+"lots"+chr(47)
    res = session.post(u_base+"offerSave", data=pl, headers={"X-Requested-With": "XMLHttpRequest", "golden_seal-v1": "1", "Referer": u_base+f"offerEdit?node={pl["node_id"]}"}, timeout=20)
    if res.status_code != 200: print_status(f"HTTP {res.status_code} ({game_name})", "warn"); return None
    try: data = res.json()
    except Exception: return None
    if not data.get("done") or data.get("error"):
        print_status(f"FunPay отклонил ({game_name}): {data.get(chr(39)+"error"+chr(39))} {data.get(chr(39)+"errors"+chr(39))}", "warn")
        return None
    oid = str(data.get("offer_id") or data.get("id") or "").strip()
    if not oid.isdigit() or oid == "0":
        m = re.search(r"([0-9]{6,10})", str(data.get("url", "")))
        oid = m.group(1) if m else ""
    if (not oid.isdigit() or oid == "0") and data.get("done") and data.get("url"):
        tr = session.get(data["url"], timeout=15)
        ids = re.findall(r"offer=([0-9]{6,10})", tr.text)
        oid = str(max(map(int, ids))) if ids else ""
    if not oid.isdigit() or oid == "0": return None
    return oid

def _append_lot_to_csv(root: Path, lot_id: str, game_name: str, steam_target: str, region: str, markup: float) -> None:
    path = root / CSV_FILENAME
    with path.open("a", encoding="utf-8", newline="") as handle:
        csv.writer(handle, delimiter=";").writerow([lot_id, game_name, steam_target, region, f"{markup:g}"])
