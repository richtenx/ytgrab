"""Small helpers for numbered menus and validated input."""

from __future__ import annotations

from typing import Callable, Sequence, TypeVar

T = TypeVar("T")
InputFn = Callable[[str], str]


def choose(
    title: str,
    options: Sequence[tuple[T, str]],
    default: T | None = None,
    input_fn: InputFn | None = None,
    print_fn: Callable[[str], None] = print,
) -> T:
    """Show a numbered menu and return the chosen value. Enter picks ``default``."""
    input_fn = input_fn or input
    values = [value for value, _ in options]
    if default not in values:
        default = None
    while True:
        print_fn("")
        print_fn(title)
        for number, (value, label) in enumerate(options, start=1):
            marker = "  (default)" if value == default else ""
            print_fn(f"  {number}) {label}{marker}")
        hint = f" [Enter = {values.index(default) + 1}]" if default is not None else ""
        answer = input_fn(f"Choose 1-{len(options)}{hint}: ").strip()
        if not answer and default is not None:
            return default
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return values[int(answer) - 1]
        print_fn(f"  Please enter a number from 1 to {len(options)}.")


def ask_text(
    prompt: str,
    validate: Callable[[str], T],
    default: str | None = None,
    input_fn: InputFn | None = None,
    print_fn: Callable[[str], None] = print,
) -> T:
    """Ask until ``validate`` accepts the answer. ``validate`` raises ValueError to reject."""
    input_fn = input_fn or input
    while True:
        hint = f" [Enter = {default}]" if default else ""
        answer = input_fn(f"{prompt}{hint}: ").strip()
        if not answer and default:
            answer = default
        try:
            return validate(answer)
        except ValueError as exc:
            print_fn(f"  {exc}")


def confirm(
    prompt: str,
    default: bool = False,
    input_fn: InputFn | None = None,
    print_fn: Callable[[str], None] = print,
) -> bool:
    input_fn = input_fn or input
    suffix = " [Y/n]: " if default else " [y/N]: "
    while True:
        answer = input_fn(prompt + suffix).strip().lower()
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        print_fn("  Please answer y or n.")
