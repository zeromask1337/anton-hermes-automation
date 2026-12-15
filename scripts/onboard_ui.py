"""Два режима мастера Hermes — экранный и построчный."""

from __future__ import annotations

from contextlib import suppress
import getpass
import os
import re
import sys
import textwrap
from typing import Callable, TypeVar

try:
    import curses
except ImportError:
    HAS_CURSES = False
else:
    HAS_CURSES = True

MIN_ROWS, MIN_COLS = 10, 52
STEPS = ("Доступ", "Сервисы", "Проверка", "Запуск")
YES = {"да", "д", "yes", "y"}
T = TypeVar("T")


def valid(value: str, pattern: str) -> bool:
    return value.isprintable() and re.fullmatch(pattern, value) is not None


class Wizard:
    """Построчный режим для простых терминалов и программ чтения с экрана."""

    step = 1

    def ask(self, label: str, pattern: str, hint: str, default: str = "", *,
            secret: bool = False, detail: str = "", choices: tuple[str, ...] = ()) -> str:
        if detail:
            print(detail)
        if choices:
            for index, option in enumerate(choices, 1):
                print(f"  {index} — {option}")
            label += " [Enter — 1]"
        elif default:
            label += " [Enter — оставить как есть]" if secret else f" [Enter — оставить {default}]"
        while True:
            prompt = label + " > "
            value = (getpass.getpass(prompt) if secret else input(prompt)).strip() or default
            if valid(value, pattern):
                return value
            print(hint)

    def yes(self, label: str, detail: str, options: tuple[str, str]) -> bool:
        answer = self.ask(label + " [да/нет, Enter — нет]", r"(?i)да?|н(ет)?|y(es)?|no?",
                          "Введите «да» или «нет».", "нет", detail=detail)
        return answer.casefold() in YES


class Screen(Wizard):
    def __init__(self, window: curses.window):
        self.window = window
        curses.set_escdelay(60)
        with suppress(curses.error):
            curses.curs_set(0)
        self.accent = self.title = curses.A_BOLD
        self.muted = curses.A_NORMAL
        self.success = curses.A_BOLD
        self.warning = curses.A_REVERSE
        if curses.has_colors() and not os.getenv("NO_COLOR"):
            curses.use_default_colors()
            palette = (213, 109, 79, 209) if curses.COLORS >= 256 else (5, 6, 2, 1)
            for pair, color in enumerate(palette, 1):
                curses.init_pair(pair, color, -1)
            self.accent, self.muted, self.success, self.warning = map(curses.color_pair, range(1, 5))

    def yes(self, label: str, detail: str, options: tuple[str, str]) -> bool:
        return self.ask(label, "[12]", "", detail=detail, choices=options, binary=True) == "2"

    def ask(self, label: str, pattern: str, hint: str, default: str = "", *,
            secret: bool = False, detail: str = "", choices: tuple[str, ...] = (),
            binary: bool = False) -> str:
        value = default if not secret and not choices else ""
        error = ""
        cursor = len(value)
        selected = 0
        while True:
            self.draw(label, detail, choices, selected, error, default, secret, value, cursor)
            key = self.window.get_wch()
            if key in ("\x1b", "\x04"):
                raise EOFError
            height, width = self.window.getmaxyx()
            if key == curses.KEY_RESIZE or width < MIN_COLS or height < MIN_ROWS:
                continue
            if key in ("\r", "\n", curses.KEY_ENTER):
                if choices:
                    return str(selected + 1)
                answer = value.strip() or default
                if valid(answer, pattern):
                    return answer
                error = hint
                if secret:
                    value, cursor = "", 0
                continue
            error = ""
            if choices:
                if key in (curses.KEY_UP, curses.KEY_LEFT, curses.KEY_BTAB):
                    selected = (selected - 1) % len(choices)
                elif key in (curses.KEY_DOWN, curses.KEY_RIGHT, "\t", " "):
                    selected = (selected + 1) % len(choices)
                elif isinstance(key, str):
                    if binary and key.lower() in ("д", "y", "н", "n"):
                        selected = int(key.lower() in YES)
                    elif key in "123" and int(key) <= len(choices):
                        selected = int(key) - 1
                continue
            if key in (curses.KEY_BACKSPACE, "\x7f", "\b") and cursor:
                value = value[:cursor - 1] + value[cursor:]
                cursor -= 1
            elif key == curses.KEY_DC:
                value = value[:cursor] + value[cursor + 1:]
            elif key == curses.KEY_LEFT:
                cursor = max(0, cursor - 1)
            elif key == curses.KEY_RIGHT:
                cursor = min(len(value), cursor + 1)
            elif key in (curses.KEY_HOME, "\x01"):
                cursor = 0
            elif key in (curses.KEY_END, "\x05"):
                cursor = len(value)
            elif key == "\x15":
                value, cursor = "", 0
            elif isinstance(key, str) and key.isprintable():
                value = value[:cursor] + key + value[cursor:]
                cursor += 1

    def draw(self, label: str, detail: str, choices: tuple[str, ...], selected: int,
             error: str, default: str, secret: bool, value: str, cursor: int) -> None:
        win = self.window
        height, columns = win.getmaxyx()
        win.erase()
        if columns < MIN_COLS or height < MIN_ROWS:
            message = f"Увеличьте окно до {MIN_COLS} × {MIN_ROWS} или нажмите Esc"
            win.addnstr(0, 0, message, max(0, columns - 1))
            win.refresh()
            return

        width = min(74, columns - 4)
        left = (columns - width) // 2
        rows = min(19, height)
        top = (height - rows) // 2

        def put(row: int, col: int, text: str, style: int = 0) -> None:
            win.addnstr(top + row, left + col, text, width - col, style)

        # В низких панелях сначала убираем отступы, затем подписи этапов.
        tabs = rows >= 12
        gap = int(rows >= 16)
        bar = 1 + int(tabs) + gap
        heading = bar + 1 + int(rows >= 14)
        footer = rows - 1
        controls = footer - int(tabs) - (len(choices) or 3) - int(rows >= 14) - int(rows >= 18)

        put(0, 0, " AH ", self.accent | curses.A_REVERSE | self.title)
        put(0, 6, "Hermes", self.title)
        put(0, 15, "Настройка" if tabs else STEPS[self.step - 1], self.muted)
        put(0, width - 10, f"Шаг {self.step} из {len(STEPS)}", self.muted)
        for i, step in enumerate(STEPS, 1):
            start = (i - 1) * width // len(STEPS)
            style = self.success if i < self.step else self.accent if i == self.step else self.muted
            if tabs:
                prefix = "✓ " if i < self.step else f"{i} "
                put(bar - 1, start, prefix + step, style | (self.title if i == self.step else 0))
            put(bar, start, ("━" if i <= self.step else "─") * (i * width // len(STEPS) - start - 1), style)

        put(heading, 0, label, self.title)
        lines = [part for line in detail.splitlines() for part in textwrap.wrap(line, width)]
        available = controls - heading - 1
        if error:
            lines = textwrap.wrap("! " + error, width)
        elif len(lines) > available:
            lines = lines[:available]
            lines[-1] = lines[-1][:width - 1] + "…"
        first = heading + 1 + (gap if len(lines) < available else 0)
        for row, line in enumerate(lines):
            put(first + row, 0, line, self.warning if error else self.muted if self.step != 3 else 0)
        if choices:
            for i, option in enumerate(choices):
                active = i == selected
                put(controls + i, 0, (" ❯ " if active else "   ") + option,
                    self.accent | self.title if active else 0)
            keys = "↑ ↓  Выбор    Enter  Подтвердить"
        else:
            put(controls, 0, "╭" + "─" * (width - 2) + "╮", self.accent)
            put(controls + 1, 0, "│", self.accent)
            put(controls + 1, width - 1, "│", self.accent)
            put(controls + 2, 0, "╰" + "─" * (width - 2) + "╯", self.accent)
            shown = "•" * len(value) if secret else value
            offset = max(0, cursor - width + 6)
            if not shown:
                placeholder = "Вставьте значение · ввод скрыт" if secret else "Введите значение"
                if default:
                    placeholder = "Enter — оставить сохранённое значение"
                put(controls + 1, 3, placeholder[:width - 5], self.muted)
            else:
                put(controls + 1, 2, shown[offset:offset + width - 4])
            put(controls + 1, 2 + cursor - offset, shown[cursor:cursor + 1] or " ", self.accent | curses.A_REVERSE)
            keys = "Enter  Далее    Ctrl+U  Очистить"
        if tabs:
            put(footer - 1, 0, "─" * width, self.muted)
        put(footer, 0, keys, self.muted)
        put(footer, width - 11, "Esc  Выход", self.muted)
        win.refresh()


def run(wizard: Callable[[Wizard], T], *, plain: bool) -> T:
    if HAS_CURSES and not plain and sys.stdout.isatty() and os.environ.get("TERM", "") not in ("", "dumb"):
        size = os.get_terminal_size()
        if size.columns >= MIN_COLS and size.lines >= MIN_ROWS:
            try:
                curses.setupterm()
            except curses.error:
                pass
            else:
                return curses.wrapper(lambda window: wizard(Screen(window)))
        else:
            print(f"Для экранного меню увеличьте окно до {MIN_COLS} × {MIN_ROWS} и перезапустите мастер.")
    print("Настройка Hermes  •  Где взять ключи и ID, читайте в docs/onboarding.md.")
    print("Ключи и пароли при вводе не видны. Чтобы отменить настройку до сохранения, нажмите Ctrl+C.\n")
    return wizard(Wizard())
