"""Плагин авто-репрайсера FunPay с живым прогрессом и защитой от обвала цены."""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from rich.table import Table

from core.core_brain import normalize_steam_region

def split_title_parts(title: str, separator: str = " - ") -> list[str]:
    return [p.strip() for p in title.split(separator) if p.strip()]

def infer_region_from_lot(title: str, desc: str, separator: str = " - ") -> str | None:
    tokens = split_title_parts(title, separator) + split_title_parts(desc, separator)
    for tok in reversed(tokens):
        clean = tok.strip().lower()
        if clean in ("ru", "kz", "ua", "us"):
            return clean
    return None
from core.ui import console, create_progress, print_panel, print_status, spinner_status

if TYPE_CHECKING:
    from core.core_brain import CoreBrain

PLUGIN_NAME = "Репрайсер"
PLUGIN_ORDER = 20
SUPPORTED_REGIONS = {"ru", "kz", "ua", "us"}

CSV_FILENAME = "games.csv"
CACHE_FILENAME = "prices_cache.json"
CSV_HEADER = ["lot_id", "game_name", "steam_target", "region", "markup_percent"]


@dataclass
class GameRow:
    lot_id: str
    game_name: str
    steam_target: str
    region: str
    markup_percent: float


def register(brain: CoreBrain) -> None:
    brain.add_menu_item("Проверить и обновить цены (один раз)", run_once)
    brain.add_menu_item("Запустить фоновый авто-цикл (каждые 30 мин)", toggle_background_loop)
    brain.add_menu_item("Добавить только новые лоты с витрины в games.csv", sync_missing_lots)
    brain.add_menu_item("Массово изменить наценку (%) в games.csv", bulk_update_markup)


def run_once(brain: CoreBrain) -> None:
    brain.reload_config()
    ensure_csv_exists(brain.root)

    rows = load_game_rows(brain.root)
    if not rows:
        print_status(f"В {CSV_FILENAME} нет активных строк. Добавь лоты через пункт меню или вручную.", "warn")
        return

    with spinner_status("Загрузка курсов ЦБ РФ и подготовка кэша..."):
        rates = brain._get_cbr_rates()
        cache = load_cache(brain.root)

    min_price = float(brain.config.get("min_safe_price_rub", 100.0))
    drop_limit = float(brain.config.get("max_price_drop_percent", 40.0))
    dry_run = bool(brain.config.get("dry_run"))

    stats = {"saved": 0, "dry": 0, "cached": 0, "guard": 0, "skip": 0, "err": 0}
    console.print()

    with create_progress() as progress:
        task = progress.add_task(f"Проверка {len(rows)} лотов...", total=len(rows))
        for row in rows:
            progress.update(task, description=f"[{row.region.upper()}] {row.game_name[:28]}")
            try:
                status = _process_single_row(brain, row, rates, cache, min_price, drop_limit, dry_run, progress)
                stats[status] = stats.get(status, 0) + 1
            except Exception as exc:
                stats["err"] += 1
                progress.console.print(f"  [bold #F87171]✖[/] {row.lot_id} ({row.game_name}): {brain._clean_error(exc)}")
            progress.advance(task)

    save_cache(brain.root, cache)
    _print_run_summary(stats, dry_run)

    if stats["saved"] > 0 or stats["guard"] > 0:
        brain.send_discord(
            f"NoctaFP v1.2 • Прогон завершён: обновлено {stats['saved']}, без изменений {stats['cached']}, "
            f"защита сработала {stats['guard']}, ошибок {stats['err']}."
        )


def _process_single_row(
    brain: CoreBrain,
    row: GameRow,
    rates: dict[str, float],
    cache: dict,
    min_price: float,
    drop_limit: float,
    dry_run: bool,
    progress,
) -> str:
    steam_data = brain.get_steam_price(row.steam_target, row.region)
    if steam_data is None:
        progress.console.print(f"  [#64748B]•[/] {row.lot_id} ({row.game_name}): нет цены в Steam, пропуск.")
        return "skip"

    steam_price, currency = steam_data
    cost_rub = brain.convert_to_rub(steam_price, currency, rates)
    final_price = brain.calculate_final_price(cost_rub, row.markup_percent)

    if final_price < min_price:
        progress.console.print(
            f"  [bold #FBBF24]⚠[/] {row.lot_id} ({row.game_name}): расчёт {final_price:.2f} ₽ < порога {min_price:.0f} ₽, пропуск."
        )
        return "guard"

    prev_entry = cache.get(row.lot_id) if isinstance(cache.get(row.lot_id), dict) else None
    prev_price = float(prev_entry["final_price"]) if prev_entry and "final_price" in prev_entry else 0.0

    if prev_price > 0 and drop_limit > 0:
        drop_pct = ((prev_price - final_price) / prev_price) * 100.0
        if drop_pct > drop_limit:
            progress.console.print(
                f"  [bold #FBBF24]🛡[/] {row.lot_id} ({row.game_name}): падение -{drop_pct:.1f}% "
                f"({prev_price:.2f} → {final_price:.2f} ₽) > лимита {drop_limit:g}%, заблокировано."
            )
            return "guard"

    if prev_price > 0 and abs(prev_price - final_price) < 0.01 and not dry_run:
        progress.console.print(f"  [#64748B][● АКТУАЛЬНО][/] {row.lot_id} • {row.game_name} ([bold #94A3B8]{final_price:.2f} ₁[/])")
        return "cached"

    res = brain.update_lot_price(row.lot_id, final_price)
    if res == "saved":
        cache[row.lot_id] = {
            "game_name": row.game_name,
            "region": row.region,
            "steam_price": steam_price,
            "currency": currency,
            "final_price": round(final_price, 2),
        }
        progress.console.print(f"  [bold #22C55E][✔ СОХРАНЕНО][/] [row.lot_id] • {row.game_name} [#64748B]➞[/] [bold #7FB3FF]{final_price:.2f} ₭[/]")
        return "saved"
    if res == "dry-run":
        progress.console.print(f"  [bold #38BDF8][◈ DRY-RUN][/] {row.lot_id} • {row.game_name} [#64748B]➞[/] [bold #DCEBFF]{final_price:.2f} ₭[/]")
        return "dry"
    return "err"
def _print_run_summary(stats: dict[str, int], dry_run: bool) -> None:
    table = Table(box=None, show_header=False, padding=(0, 2))
    table.add_column(style="#94A3B8")
    table.add_column(style="bold #DCEBFF", justify="right")
    if dry_run:
        table.add_row("Проверено (dry_run):", str(stats["dry"]))
    else:
        table.add_row("Обновлено на витрине:", f"[bold #7FB3FF]{stats['saved']}[/]")
    table.add_row("Без изменений (кэш):", str(stats["cached"]))
    table.add_row("Остановлено защитой:", f"[bold #FBBF24]{stats['guard']}[/]" if stats["guard"] else "0")
    table.add_row("Пропущено (нет цены):", str(stats["skip"]))
    table.add_row("Ошибки сети/сохранения:", f"[bold #F87171]{stats['err']}[/]" if stats["err"] else "0")
    console.print()
    print_panel(table, title="☾ ИТОГИ ПРОГОНА РЕПРАЙСЕРА", border_style="#0D2E87")


def toggle_background_loop(brain: CoreBrain) -> None:
    if brain.job_alive("repricer"):
        brain.stop_job("repricer")
        print_status("Фоновый авто-цикл остановлен.", "info")
        return

    brain.reload_config()
    interval = max(1, int(brain.config.get("check_interval_min", 30)))

    def worker(stop_event) -> None:
        while not stop_event.is_set():
            try:
                run_once(brain)
            except Exception as exc:
                print_status(f"Ошибка фонового цикла: {brain._clean_error(exc)}", "err")
            if stop_event.wait(interval * 60):
                break

    brain.start_job("repricer", worker)
    print_status(f"Фоновый авто-цикл запущен (интервал: каждые {interval} мин).", "ok")


def _fetch_profile_lots(brain: CoreBrain) -> list[dict[str, str]]:
    import re
    from bs4 import BeautifulSoup
    acc = brain.ensure_account()
    uid = acc.get("user_id") if isinstance(acc, dict) else getattr(acc, "id", None)
    if not uid:
        return []
    sess = brain._get_fp_session()
    resp = sess.get("https:"+chr(47)*2+"funpay.com"+chr(47)+"users"+chr(47)+f"{uid}"+""+chr(47), timeout=20)
    if resp.status_code != 200:
        return []
    soup = BeautifulSoup(resp.text, "html.parser")
    out = []
    for a in soup.select("a.tc-item[href*=offer]"):
        m = re.search(r"offer=([0-9]+)", a.get("href", ""))
        if not m:
            continue
        t_el = a.select_one(".tc-desc-text")
        out.append({"lot_id": m.group(1), "title": t_el.get_text(strip=True) if t_el else "", "description": ""})
    return out

def sync_missing_lots(brain: CoreBrain) -> None:
    brain.reload_config()
    ensure_csv_exists(brain.root)
    existing_ids = load_existing_lot_ids(brain.root)
    separator = str(brain.config.get("title_separator", " - "))

    with spinner_status("Получение списка ваших лотов с витрины FunPay..."):
        lots = _fetch_profile_lots(brain)

    new_lots = [lot for lot in lots if str(lot.get("lot_id", "")).strip() not in existing_ids]
    if not new_lots:
        print_status("Новых лотов на витрине не найдено — все уже есть в games.csv.", "ok")
        return

    raw_markup = console.input("  [bold #4A89F3]›[/] Наценка для новых лотов, %: ").strip().replace(",", ".")
    markup = float(raw_markup) if raw_markup else 10.0

    added_ok = 0
    added_check = 0
    path = brain.root / CSV_FILENAME

    with create_progress() as progress:
        task = progress.add_task("Поиск игр в Steam...", total=len(new_lots))
        with path.open("a", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, delimiter=";")
            for lot in new_lots:
                lot_id = str(lot["lot_id"]).strip()
                title = str(lot.get("title", "")).strip()
                desc = str(lot.get("description", "")).strip()
                parts = split_title_parts(title, separator)
                game_name = parts[0] if parts else title
                region = infer_region_from_lot(title, desc, separator) or "ru"
                progress.update(task, description=f"Поиск: {game_name[:30]}")

                found = brain.find_steam_game(game_name)
                if found is not None:
                    target, matched_title = found
                    writer.writerow([lot_id, matched_title, target, region, f"{markup:g}"])
                    added_ok += 1
                else:
                    handle.write(f"# [ПРОВЕРИТЬ] {lot_id};{game_name};;{region};{markup:g}\n")
                    added_check += 1
                progress.advance(task)

    print_status(f"Добавлено автоматически: {added_ok} • Требуют ручной проверки: {added_check}.", "ok")


def bulk_update_markup(brain: CoreBrain) -> None:
    ensure_csv_exists(brain.root)
    raw = console.input("  [bold #4A89F3]›[/] Новая наценка (%) для всех активных строк games.csv: ").strip().replace(",", ".")
    try:
        new_markup = float(raw)
    except ValueError:
        print_status("Нужно ввести число.", "err")
        return

    path = brain.root / CSV_FILENAME
    lines = path.read_text(encoding="utf-8").splitlines()
    updated = []
    count = 0
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.lower().startswith("lot_id;"):
            updated.append(line)
            continue
        parts = line.split(";")
        if len(parts) >= 5:
            parts[4] = f"{new_markup:g}"
            updated.append(";".join(parts))
            count += 1
        else:
            updated.append(line)

    path.write_text("\n".join(updated) + "\n", encoding="utf-8")
    print_status(f"Наценка обновлена на {new_markup:g}% в {count} строках {CSV_FILENAME}.", "ok")


def ensure_csv_exists(root: Path) -> Path:
    path = root / CSV_FILENAME
    if not path.exists():
        with path.open("w", encoding="utf-8", newline="") as handle:
            csv.writer(handle, delimiter=";").writerow(CSV_HEADER)
    return path


def load_existing_lot_ids(root: Path) -> set[str]:
    path = root / CSV_FILENAME
    if not path.exists():
        return set()
    ids: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        clean = line.strip()
        if clean.startswith("# [ПРОВЕРИТЬ]"):
            clean = clean.replace("# [ПРОВЕРИТЬ]", "", 1).strip()
        if not clean or clean.startswith("#") or clean.lower().startswith("lot_id;"):
            continue
        lot_id = clean.split(";", 1)[0].strip()
        if lot_id.isdigit():
            ids.add(lot_id)
    return ids


def load_game_rows(root: Path) -> list[GameRow]:
    path = root / CSV_FILENAME
    if not path.exists():
        return []
    rows: list[GameRow] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.lower().startswith("lot_id;"):
            continue
        parts = [p.strip() for p in stripped.split(";")]
        if len(parts) < 5:
            continue
        lot_id, game_name, steam_target, region, markup_raw = parts[:5]
        if not lot_id.isdigit() or not steam_target:
            continue
        try:
            reg = normalize_steam_region(region)
            markup = float(markup_raw.replace(",", "."))
        except ValueError:
            continue
        if reg in SUPPORTED_REGIONS:
            rows.append(GameRow(lot_id, game_name, steam_target, reg, markup))
    return rows


def load_cache(root: Path) -> dict:
    path = root / CACHE_FILENAME
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_cache(root: Path, cache: dict) -> None:
    path = root / CACHE_FILENAME
    path.write_text(json.dumps(cache, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
