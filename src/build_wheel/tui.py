from __future__ import annotations

import curses
import time
from pathlib import Path

from .activity import RunStore


def _draw(screen: curses.window, root: Path) -> None:
    screen.erase()
    store = RunStore(root)
    state = store.load()
    screen.addstr(0, 0, f"build_wheel  status={state.get('status', 'draft')}  q=quit")
    for index, record in enumerate(store.activity.tail(25), start=2):
        detail = record.get("detail", "")
        line = f"{time.strftime('%H:%M:%S', time.localtime(record.get('time', 0)))} {record.get('event')}"
        if record.get("role"):
            line += f" role={record['role']}"
        if record.get("task"):
            line += f" task={record['task']}"
        if detail:
            line += f" {detail}"
        screen.addnstr(index, 0, line, max(1, curses.COLS - 1))
    screen.refresh()


def run_tui(root: Path) -> None:
    def loop(screen: curses.window) -> None:
        screen.nodelay(True)
        while True:
            _draw(screen, root)
            try:
                key = screen.getch()
            except curses.error:
                key = -1
            if key in (ord("q"), ord("Q")):
                return
            time.sleep(0.5)

    curses.wrapper(loop)
