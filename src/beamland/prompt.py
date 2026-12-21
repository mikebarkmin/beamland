"""Ask the user for missing input: a zenity popup if available, else the terminal."""
from __future__ import annotations

import html
import os
import shutil
import subprocess
import sys


class Cancelled(Exception):
    pass


def _gui() -> bool:
    return bool(shutil.which("zenity")) and bool(
        os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"))


def _zenity(args: list[str]) -> str:
    r = subprocess.run(["zenity", "--title=Beamland", *args],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise Cancelled()
    return r.stdout.strip()


def ask_pin(board: str, error: str | None = None) -> str:
    text = f"PIN shown on {board}:"
    if error:
        text = f"{error}\n\n{text}"
    if _gui():
        pin = _zenity(["--entry", f"--text={html.escape(text)}"])
    elif sys.stdin.isatty():
        try:
            pin = input(text + " ")
        except EOFError:
            raise Cancelled() from None
    else:
        raise Cancelled()
    pin = pin.strip()
    if not pin:
        raise Cancelled()
    return pin


def choose_board(boards: dict[str, list[str]]) -> str:
    """boards: {name: [ips]}; returns the chosen name (asks again until one is picked)."""
    names = sorted(boards)
    if _gui():
        rows: list[str] = []
        for n in names:
            rows += [n, ", ".join(boards[n])]
        while True:
            choice = _zenity(["--list", "--text=Share the screen to which board?",
                              "--column=Board", "--column=Address", "--height=400",
                              "--width=450", *rows])
            # zenity may repeat the value with a separator on double-click
            choice = choice.split("|")[0].strip()
            if choice in boards:
                return choice
    if not sys.stdin.isatty():
        raise Cancelled()
    for i, n in enumerate(names, 1):
        print(f"{i:3}  {n}  ({', '.join(boards[n])})")
    while True:
        try:
            choice = input(f"board number (1-{len(names)}, empty to cancel): ").strip()
        except EOFError:
            raise Cancelled() from None
        if not choice:
            raise Cancelled()
        if choice.isdigit() and 1 <= int(choice) <= len(names):
            return names[int(choice) - 1]


def choose(text: str, options: list[tuple[str, str]]) -> str:
    """options: [(key, label)]; returns the chosen key."""
    if _gui():
        rows: list[str] = []
        for key, label in options:
            rows += [key, label]
        keys = {k for k, _ in options}
        while True:
            choice = _zenity(["--list", f"--text={html.escape(text)}", "--column=key",
                              "--column=Share", "--hide-column=1", "--print-column=1",
                              "--hide-header", "--height=420", "--width=520", *rows])
            choice = choice.split("|")[0].strip()
            if choice in keys:
                return choice
    if not sys.stdin.isatty():
        raise Cancelled()
    print(text)
    for i, (_, label) in enumerate(options, 1):
        print(f"{i:3}  {label}")
    while True:
        try:
            choice = input(f"number (1-{len(options)}, empty to cancel): ").strip()
        except EOFError:
            raise Cancelled() from None
        if not choice:
            raise Cancelled()
        if choice.isdigit() and 1 <= int(choice) <= len(options):
            return options[int(choice) - 1][0]


def ask_board() -> str:
    """No board found on the network: ask for a name, IP address or PIN instead."""
    text = "No boards found on the network.\nThe PIN shown on the board, or its name or IP address:"
    if _gui():
        board = _zenity(["--entry", f"--text={html.escape(text)}"])
    elif sys.stdin.isatty():
        try:
            board = input(text.replace("\n", " ") + " ")
        except EOFError:
            raise Cancelled() from None
    else:
        raise Cancelled()
    board = board.strip()
    if not board:
        raise Cancelled()
    return board


def error(text: str) -> None:
    """Show an error that would otherwise only be in a terminal nobody sees."""
    if _gui() and not sys.stderr.isatty():
        subprocess.run(["zenity", "--error", "--title=Beamland",
                        f"--text={html.escape(text)}"],
                       capture_output=True)
