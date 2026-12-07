"""Дизайн-модуль NoctaFP v1.2 (Палитра: Полночный кобальт / Лунный свет / Грифель)."""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager

from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.text import Text

console = Console(highlight=False)

LOGO_LINES = [
    "  ███╗   ██╗                                      ███████╗██████╗ ",
    "  ████╗  ██║   ▄███▄    ▄████▄ ████████╗ ▄█████╗  ██╔════╝██╔══██╗",
    "  ██╔██╗ ██║  ██╔══██╗ ██╔═══▀ ╚══██╔══╝██╔══██║  █████╗  ██████╔╝",
    "  ██║╚██╗██║  ██║  ██║ ██║  ✦     ██║   ███████║  ██╔══╝  ██╔═══╝ ",
    "  ██║ ╚████║  ╚█████╔╝ ╚█████▄    ██║   ██╔══██║  ██║     ██║     ",
    "  ╚═╝  ╚═══╝   ╚════╝    ▀▀▀▀     ╚═╝   ╚═╝  ╚═╝  ╚═╝     ╚═╝     ",
]

# Чистый ночной синий с референсов (без фиолетового): бездна -> сапфир -> кобальт -> лунный свет
WAVE_PATTERN = [
    "#040C2E", "#06123D", "#08194F", "#0B2266", "#0E2C80", "#12389E",
    "#1746BF", "#1E56E0", "#1746BF", "#12389E", "#0E2C80", "#08194F",
]
STAR_GLOW = ["#7FB3FF", "#CFE4FF", "#FFFFFF", "#4A89F3"]


def build_logo_group(shift: int = 0, subtitle: str = "NoctaFP • v1.2 • Steam Gift Engine") -> Group:
    out = Text()
    for r_idx, line in enumerate(LOGO_LINES):
        t = Text(line)
        for c_idx, ch in enumerate(line):
            if ch == " ":
                continue
            if ch == "✦":
                star_color = STAR_GLOW[shift % len(STAR_GLOW)]
                t.stylize(f"bold {star_color}", c_idx, c_idx + 1)
                continue
            idx = (c_idx // 4 + r_idx + shift) % len(WAVE_PATTERN)
            t.stylize(f"bold {WAVE_PATTERN[idx]}", c_idx, c_idx + 1)
        out.append(t)
        if r_idx < len(LOGO_LINES) - 1:
            out.append("\n")
    sub = Text.from_markup(f"              [bold #CFE4FF]{subtitle}[/] [#64748B]• by nocta.team[/]")
    return Group(out, sub)


def render_logo(subtitle: str = "NoctaFP • v1.2 • Steam Gift Engine") -> None:
    console.print()
    console.print(build_logo_group(3, subtitle))
    console.print()


def prompt_with_live_header(
    logo_fn,
    panels_fn,
    prompt_text: str = "  [bold #4A89F3]›[/] Пункт [#184EC9]▸[/] ",
) -> str:
    import sys

    stop = threading.Event()
    io_lock = threading.Lock()

    console.print()
    console.print(logo_fn(0))
    console.print()
    console.print(panels_fn())

    def worker() -> None:
        shift = 1
        while not stop.wait(0.22):
            with io_lock:
                if stop.is_set():
                    break
                # Сохраняем позицию курсора в строке ввода, прыгаем в самый верх (строка 2),
                # обновляем ТОЛЬКО 7 строк логотипа и возвращаем курсор обратно в ввод!
                sys.stdout.write("\033[s\033[2;1H")
                sys.stdout.flush()
                console.print(logo_fn(shift))
                sys.stdout.write("\033[u")
                sys.stdout.flush()
            shift = (shift + 1) % 48

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    try:
        return console.input(prompt_text).strip()
    finally:
        with io_lock:
            stop.set()
        t.join(timeout=0.4)


def print_panel(body, title: str = "", border_style: str = "#123CA8") -> None:
    console.print(
        Panel(
            body,
            title=f"[bold #DCEBFF]{title}[/]" if title else None,
            box=box.ROUNDED,
            border_style=border_style,
            padding=(0, 1),
        )
    )


def print_status(msg: str, kind: str = "info") -> None:
    palette = {
        "info": "[#4A89F3]ℹ[/]",
        "ok": "[bold #7FB3FF]✔[/]",
        "warn": "[bold #FBBF24]⚠[/]",
        "err": "[bold #F87171]✖[/]",
    }
    prefix = palette.get(kind, palette["info"])
    console.print(f"  {prefix} {msg}")


def typewriter(text: str, style: str = "bold #DCEBFF", delay: float = 0.01) -> None:
    for ch in text:
        console.print(ch, style=style, end="", soft_wrap=True)
        time.sleep(delay)
    console.print()


@contextmanager
def spinner_status(message: str):
    with console.status(f"[#4A89F3] {message}[/]", spinner="dots", spinner_style="#184EC9") as st:
        yield st


def create_progress() -> Progress:
    return Progress(
        SpinnerColumn("dots", style="#4A89F3"),
        TextColumn("[bold #DCEBFF]{task.description}[/]"),
        BarColumn(bar_width=28, style="#0F172A", complete_style="#184EC9", finished_style="#7FB3FF"),
        TaskProgressColumn(style="#94A3B8"),
        TimeElapsedColumn(),
        console=console,
        transient=True,
    )
