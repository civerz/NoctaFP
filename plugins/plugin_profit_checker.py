"""Плагин калькулятора прибыли и проверки межрегиональных гифтов Steam."""

from __future__ import annotations

from typing import TYPE_CHECKING

from rich.table import Table

from core.core_brain import normalize_steam_region
from core.ui import console, create_progress, print_panel, print_status, spinner_status, typewriter
from plugins.plugin_repricer import ensure_csv_exists, load_game_rows

if TYPE_CHECKING:
    from core.core_brain import CoreBrain

PLUGIN_NAME = "Калькулятор прибыли и проверка гифта"
PLUGIN_ORDER = 10


def register(brain: CoreBrain) -> None:
    brain.add_menu_item("Калькулятор прибыли и проверка гифта (межрегион)", open_checker)


def open_checker(brain: CoreBrain) -> None:
    console.print()
    console.print("  [bold #4A89F3]1.[/] Проверить одну игру (расчёт прибыли + гифт между регионами)")
    console.print("  [bold #4A89F3]2.[/] Массовый аудит всех KZ-лотов из games.csv на отправку в РФ (KZ ➔ RU)")
    console.print("  [bold #64748B]0.[/] Назад")
    choice = console.input("  [bold #4A89F3]›[/] Выбор: ").strip()

    if choice == "2":
        _audit_kz_lots(brain)
        return
    if choice != "1":
        return

    raw_query = console.input("  [bold #4A89F3]›[/] Название игры, ссылка Steam или app:ID: ").strip()
    if not raw_query:
        return

    from_reg = _ask_region("Регион аккаунта-отправителя (ru/kz/ua/us) [kz]: ", "kz")
    to_reg = _ask_region("Регион аккаунта-получателя (ru/kz/ua/us) [ru]: ", "ru")
    raw_markup = console.input("  [bold #4A89F3]›[/] Желаемая наценка, %: ").strip().replace(",", ".")
    markup = float(raw_markup) if raw_markup else 10.0

    with spinner_status("Запрос цен в Steam и курсов ЦБ РФ..."):
        target = raw_query
        title = raw_query
        if not (raw_query.lower().startswith(("app:", "sub:", "bundle:")) or "https://steampowered.com" in raw_query.lower() or raw_query.isdigit()):
            found = brain.find_steam_game(raw_query)
            if found is None:
                print_status("Игра не найдена в поиске Steam.", "err")
                return
            target, title = found
        elif raw_query.isdigit():
            target = f"app:{raw_query}"

        rates = brain._get_cbr_rates()
        src_data = brain.get_steam_price(target, from_reg, allow_fallback=False)
        dst_data = brain.get_steam_price(target, to_reg, allow_fallback=False)

    if src_data is None:
        print_status(f"Игра недоступна или не имеет цены в регионе отправителя ({from_reg.upper()}).", "err")
        return

    src_price, src_curr = src_data
    src_rub = brain.convert_to_rub(src_price, src_curr, rates)
    sell_price = brain.calculate_final_price(src_rub, markup)

    topup_fee = float(brain.config.get("topup_fee_percent", 3.0))
    withdraw_fee = float(brain.config.get("withdraw_fee_percent", 3.0))
    real_cost = src_rub * (1.0 + topup_fee / 100.0)
    net_income = sell_price * (1.0 - withdraw_fee / 100.0)
    profit = net_income - real_cost

    table = Table(box=None, show_header=False, padding=(0, 2))
    table.add_column(style="#94A3B8")
    table.add_column(style="#DCEBFF")
    table.add_row("Игра / цель:", f"[bold #CFE4FF]{title}[/] [#64748B]({target})[/]")
    table.add_row(f"Цена в {from_reg.upper()}:", f"{src_price:.2f} {src_curr} ({src_rub:.2f} ₽)")
    table.add_row("Себестоимость (с пополнением):", f"{real_cost:.2f} ₽")
    table.add_row(f"Цена на FunPay (+{markup:g}%):", f"[bold #7FB3FF]{sell_price:.2f} ₽[/]")
    table.add_row("Чистая прибыль (после вывода):", f"[bold #DCEBFF]+{profit:.2f} ₽[/]" if profit >= 0 else f"[bold #F87171]{profit:.2f} ₽[/]")

    verdict_text = ""
    verdict_style = "bold #7FB3FF"
    if from_reg == to_reg:
        verdict_text = f"✔ Внутри одного региона ({from_reg.upper()}) подарок отправляется без ограничений."
    elif dst_data is None:
        verdict_text = f"⚠ В регионе получателя ({to_reg.upper()}) нет витринной цены (игра скрыта или заблокирована издателем)."
        verdict_style = "bold #FBBF24"
    else:
        dst_price, dst_curr = dst_data
        dst_rub = brain.convert_to_rub(dst_price, dst_curr, rates)
        table.add_row(f"Цена в {to_reg.upper()}:", f"{dst_price:.2f} {dst_curr} ({dst_rub:.2f} ₽)")
        diff_pct = ((dst_rub - src_rub) / dst_rub) * 100.0 if dst_rub > 0 else 0.0
        if src_rub >= dst_rub or diff_pct <= 10.0:
            verdict_text = f"✔ ОТПРАВКА РАЗРЕШЕНА: {from_reg.upper()} ➔ {to_reg.upper()} проходит по правилам Steam."
        else:
            verdict_text = f"✖ ЗАПРЕТ STEAM: в {from_reg.upper()} дешевле на {diff_pct:.1f}% (лимит разницы 10%)."
            verdict_style = "bold #F87171"

    console.print()
    print_panel(table, title="☾ РАСЧЁТ ПРИБЫЛИ И МЕЖРЕГИОНАЛЬНОГО ГИФТА", border_style="#0D2E87")
    console.print("  ", end="")
    typewriter(verdict_text, style=verdict_style, delay=0.01)


def _audit_kz_lots(brain: CoreBrain) -> None:
    ensure_csv_exists(brain.root)
    rows = [r for r in load_game_rows(brain.root) if r.region == "kz"]
    if not rows:
        print_status("В games.csv нет активных лотов с регионом KZ.", "warn")
        return

    with spinner_status("Загрузка курсов ЦБ РФ..."):
        rates = brain._get_cbr_rates()

    table = Table(box=None, padding=(0, 1), expand=True)
    table.add_column("Лот ID", style="#64748B", width=10)
    table.add_column("Игра", style="#DCEBFF")
    table.add_column("KZ ➔ RU Статус", style="#94A3B8")

    with create_progress() as progress:
        task = progress.add_task("Аудит KZ-лотов...", total=len(rows))
        for row in rows:
            progress.update(task, description=f"Проверка: {row.game_name[:28]}")
            kz = brain.get_steam_price(row.steam_target, "kz", allow_fallback=False)
            ru = brain.get_steam_price(row.steam_target, "ru", allow_fallback=False)
            if kz is None:
                status = "[#64748B]нет цены в KZ[/]"
            elif ru is None:
                status = "[bold #FBBF24]⚠ нет витрины в RU (нужна проверка пакета)[/]"
            else:
                kz_rub = brain.convert_to_rub(kz[0], kz[1], rates)
                ru_rub = brain.convert_to_rub(ru[0], ru[1], rates)
                diff = ((ru_rub - kz_rub) / ru_rub) * 100.0 if ru_rub > 0 else 0.0
                if kz_rub >= ru_rub or diff <= 10.0:
                    status = "[bold #7FB3FF]✔ Можно дарить в RU[/]"
                else:
                    status = f"[bold #F87171]✖ Запрет (-{diff:.1f}% дешевле в KZ)[/]"
            table.add_row(row.lot_id, row.game_name[:34], status)
            progress.advance(task)

    console.print()
    print_panel(table, title="☾ АУДИТ СОВМЕСТИМОСТИ KZ ➔ RU ПО GAMES.CSV", border_style="#0D2E87")


def _ask_region(prompt: str, default: str) -> str:
    while True:
        raw = console.input(f"  [bold #4A89F3]›[/] {prompt}").strip()
        if not raw:
            return default
        try:
            return normalize_steam_region(raw)
        except ValueError as exc:
            print_status(str(exc), "err")
