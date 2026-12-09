"""In ``relay``, every ``.status`` read comes after the last ``lock_thread`` call.

msg-029 Obj-1-1: the rows fetched before the lock are for existence only;
a-e are decided from state read after ``lock_thread`` (whose refresh reloads
the attributes). This walks the AST of ``api/relay.py::relay`` and compares
line numbers, so a later edit that reads ``origin.status`` before locking --
or adds a ``lock_thread`` call after a status read -- turns it red.
"""

from __future__ import annotations

import ast
import inspect
import textwrap

from spirrow_conclair.api import relay as relay_mod


def _relay_fn() -> ast.AsyncFunctionDef:
    tree = ast.parse(textwrap.dedent(inspect.getsource(relay_mod)))
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "relay":
            return node
    raise AssertionError("relay() not found in api/relay.py")


def _lock_call_lines(fn: ast.AST) -> list[int]:
    lines = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
            if name == "lock_thread":
                lines.append(node.lineno)
    return lines


def _status_read_lines(fn: ast.AST) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(fn)
        if isinstance(node, ast.Attribute)
        and node.attr == "status"
        and isinstance(node.ctx, ast.Load)
    ]


def test_relay_locks_before_reading_status() -> None:
    fn = _relay_fn()
    locks = _lock_call_lines(fn)
    reads = _status_read_lines(fn)
    assert locks, "relay() no longer calls lock_thread"
    assert reads, "relay() no longer reads .status; update this test with the new a-check"
    early = [line for line in reads if line <= max(locks)]
    assert not early, (
        f".status read at line(s) {early} is not after the last lock_thread "
        f"call (line {max(locks)})"
    )


def test_relay_checks_origin_writability_after_lock() -> None:
    """The a-check goes through assert_thread_writable, after the lock too."""
    fn = _relay_fn()
    last_lock = max(_lock_call_lines(fn))
    calls = [
        node.lineno
        for node in ast.walk(fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "assert_thread_writable"
    ]
    assert calls and min(calls) > last_lock
