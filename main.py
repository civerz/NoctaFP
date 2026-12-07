"""Точка входа NoctaFP (Core Brain) v1.2."""

from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from rich import box
from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from core.bot_setup import needs_setup, run_setup
from core.core_brain import CoreBrain
from core.ui import (
    build_logo_group,
    console,
    print_panel,
    print_status,
    prompt_with_live_header,
    spinner_status,
)


def main() -> None:
    _enable_utf8()

    if needs_setup(ROOT):
        run_setup(ROOT)

    brain = CoreBrain(ROOT)
    try:
        with spinner_status("Подключение к FunPay и проверка сессии..."):
            account = brain.ensure_account()
    except RuntimeError as exc:
        print_status(f"Сессия FunPay не открылась: {exc}", "err")
        print_status("Запускаю мастер настройки ещё раз.", "warn")
        run_setup(ROOT)
        brain.reload_config()
        with spinner_status("Повторное подключение к FunPay..."):
            account = brain.ensure_account()

    username = account.username
    while True:
        brain.load_plugins()
        entries = list(brain.menu_items)
        settings_at = len(entries)
        entries.append(("Настройки: мастер онбординга", _open_setup))
        entries.append(("Настройки: переключить пробный режим dry_run", _toggle_dry_run))
        entries.append(("Настройки: предохранитель падения цены (%)", _set_drop_guard))
        entries.append(("Настройки: показать сводку", _show_summary))

        console.clear()
        raw = prompt_with_live_header(
            lambda shift: build_logo_group(shift, "NoctaFP • v1.2 • Steam Gift Engine"),
            lambda: _build_panels(brain, username, entries),
        )
        if raw == "0":
            brain.stop_all_jobs()
            print_status("Выход. Фоновые циклы остановлены.", "info")
            return
        if not raw.isdigit() or not 1 <= int(raw) <= len(entries):
            print_status("Такого пункта нет. Введите номер из меню.", "warn")
            console.input("  [#64748B]Нажмите Enter, чтобы продолжить...[/]")
            continue

        _title, callback = entries[int(raw) - 1]
        try:
            callback(brain)
            if int(raw) == settings_at + 1:
                username = _refresh_username(brain, username)
        except KeyboardInterrupt:
            console.print()
            print_status("Действие прервано.", "warn")
        except Exception:
            traceback.print_exc()

        console.input("\n  [#64748B]Нажмите Enter, чтобы вернуться в меню...[/]")


def _build_panels(brain: CoreBrain, username: str, entries: list) -> Group:
    plugins = ", ".join(brain.plugin_names) if brain.plugin_names else "нет"
    is_dry = bool(brain.config.get("dry_run"))
    mode_badge = "[bold #FBBF24]ПРОБНЫЙ (DRY-RUN)[/]" if is_dry else "[bold #4A89F3]БОЕВОЙ[/]"
    cycle_alive = brain.job_alive("repricer")
    cycle_badge = "[bold #7FB3FF]АКТИВЕН[/]" if cycle_alive else "[#64748B]выключен[/]"
    drop_limit = float(brain.config.get("max_price_drop_percent", 40.0))
    rates_str = _format_cbr_line(brain)

    info = Table.grid(expand=True, padding=(0, 2))
    info.add_column(style="#94A3B8", width=16)
    info.add_column(style="#E2E8F0")
    info.add_row("Аккаунт:", f"[bold #7FB3FF]{username}[/]")
    info.add_row("Плагины:", f"[#CBD5E1]{plugins}[/]")
    info.add_row("Режим работы:", f"{mode_badge}   [#334155]•[/]   Авто-цикл: {cycle_badge}")
    info.add_row(
        "Защита цены:",
        f"[#CBD5E1]мин. {brain.config.get('min_safe_price_rub', 100)} ₽[/]   [#334155]•[/]   [#94A3B8]стоп-падение > {drop_limit:g}%[/]",
    )
    info.add_row("Курсы ЦБ РФ:", rates_str)

    status_panel = Panel(
        info,
        title="[bold #CFE4FF]☾ ПАНЕЛЬ УПРАВЛЕНИЯ[/]",
        box=box.ROUNDED,
        border_style="#0D2E87",
        padding=(0, 1),
    )

    menu_table = Table(box=None, show_header=False, padding=(0, 1), expand=True)
    menu_table.add_column(width=4, justify="right")
    menu_table.add_column()
    for index, (title, _callback) in enumerate(entries, start=1):
        is_setting = title.startswith("Настройки:")
        num_style = "bold #64748B" if is_setting else "bold #4A89F3"
        text_style = "#94A3B8" if is_setting else "#DCEBFF"
        menu_table.add_row(f"[{num_style}]{index:>2}.[/]", f"[{text_style}]{title}[/]")
    menu_table.add_row("[bold #F87171] 0.[/]", "[#94A3B8]Выход[/]")

    menu_panel = Panel(
        menu_table,
        title="[bold #DCEBFF]МЕНЮ ДЕЙСТВИЙ[/]",
        box=box.ROUNDED,
        border_style="#1E293B",
        padding=(0, 1),
    )

    parts = [status_panel, menu_panel]
    for error in brain.plugin_errors:
        parts.append(Text.from_markup(f"  [bold #F87171]✖ Плагин не подключён: {error}[/]"))
    return Group(*parts)


def _format_cbr_line(brain: CoreBrain) -> str:
    try:
        rates = brain._get_cbr_rates()
    except Exception:
        return "[#64748B]загрузятся при расчёте[/]"
    chunks = []
    for code in ("KZT", "UAH", "USD"):
        val = rates.get(code)
        if val:
            chunks.append(f"[#4A89F3]{code}[/] [bold #DCEBFF]{val:.4f} ₽[/]")
    return "   [#334155]•[/]   ".join(chunks) if chunks else "[#64748B]нет данных[/]"


def _open_setup(brain: CoreBrain) -> None:
    run_setup(brain.root)
    brain.reload_config()
    print_status("Настройки перечитаны. Сессия обновится на следующем запросе к FunPay.", "ok")


def _toggle_dry_run(brain: CoreBrain) -> None:
    brain.reload_config()
    brain.config["dry_run"] = not bool(brain.config.get("dry_run"))
    brain.save_config()
    state = "включён" if brain.config["dry_run"] else "выключен"
    print_status(f"Пробный режим dry_run {state}. В этом режиме цена на FunPay не отправляется.", "ok")


def _set_drop_guard(brain: CoreBrain) -> None:
    brain.reload_config()
    current = float(brain.config.get("max_price_drop_percent", 40.0))
    console.print(f"\n  [#94A3B8]Текущий порог защиты от резкого падения цены:[/] [bold #DCEBFF]{current:g}%[/]")
    console.print("  [#64748B]Если игра в Steam подешевеет сильнее этого порога (например, скидка -85%), бот заблокирует снижение. 0 = выкл.[/]")
    raw = console.input("  [bold #4A89F3]›[/] Новый порог падения, %: ").strip().replace(",", ".")
    if not raw:
        value = 40.0
    else:
        try:
            value = float(raw)
        except ValueError:
            print_status("Нужно ввести число. Настройка не изменена.", "err")
            return
    if value < 0 or value >= 100:
        print_status("Порог должен быть от 0 до 99%.", "err")
        return
    brain.config["max_price_drop_percent"] = value
    brain.save_config()
    print_status(f"Предохранитель падения цены установлен на {value:g}%.", "ok")


def _show_summary(brain: CoreBrain) -> None:
    brain.reload_config()
    config = brain.config
    key = str(config.get("golden_key", "")).strip()
    key_state = f"[bold #7FB3FF]задан[/] ({len(key)} симв.)" if key else "[bold #F87171]пусто[/]"
    webhook = "[bold #7FB3FF]указан[/]" if str(config.get("discord_webhook_url", "")).strip() else "[#64748B]пусто[/]"

    table = Table(box=None, show_header=False, padding=(0, 2))
    table.add_column(style="#94A3B8")
    table.add_column(style="#DCEBFF")
    table.add_row("golden_key:", key_state)
    table.add_row("title_separator:", str(config.get("title_separator")))
    table.add_row("topup_fee_percent:", f"{config.get('topup_fee_percent')}%")
    table.add_row("withdraw_fee_percent:", f"{config.get('withdraw_fee_percent')}%")
    table.add_row("min_safe_price_rub:", f"{config.get('min_safe_price_rub')} ₽")
    table.add_row("max_price_drop_percent:", f"{config.get('max_price_drop_percent', 40.0)}%")
    table.add_row("check_interval_min:", f"{config.get('check_interval_min')} мин")
    table.add_row("dry_run:", str(bool(config.get("dry_run"))))
    table.add_row("discord_webhook_url:", webhook)
    console.print()
    print_panel(table, title="☾ СВОДКА КОНФИГУРАЦИИ NOCTAFP v1.2", border_style="#123CA8")


def _refresh_username(brain: CoreBrain, previous: str) -> str:
    try:
        return brain.ensure_account().username or previous
    except RuntimeError as exc:
        print_status(f"Ник пока не обновился: {exc}", "warn")
        return previous


def _enable_utf8() -> None:
    os.system("")
    for stream in (sys.stdout, sys.stdin):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8")
        except Exception:
            pass


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        console.print("\n  [#94A3B8]Выход.[/]")
