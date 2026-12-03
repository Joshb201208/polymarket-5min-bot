"""Security S3: opening-only pause markers fail CLOSED.

Only a clean "no such file" means not paused. A dangling symlink, a symlink to a file, a
directory or FIFO at the marker path, and an unreadable parent (any OSError but
FileNotFoundError) all mean PAUSED. Exits and protection are unaffected."""
from __future__ import annotations

import asyncio
import errno
import os
from datetime import datetime
from pathlib import Path

import pytest

from stock_agent import config as cfg
from stock_agent.config import load_settings, pause_marker_present


def _make(kind: str, path: Path, tmp_path: Path) -> None:
    if kind == "regular":
        path.write_text("")
    elif kind == "dangling_symlink":
        path.symlink_to(tmp_path / "no-such-target")
    elif kind == "symlink_to_file":
        (tmp_path / "target").write_text("")
        path.symlink_to(tmp_path / "target")
    elif kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        raise AssertionError(kind)


KINDS = ["regular", "dangling_symlink", "symlink_to_file", "directory", "fifo"]


@pytest.mark.parametrize("kind", KINDS)
def test_any_entry_at_a_marker_path_is_paused(tmp_path, kind):
    p = tmp_path / "PAUSED"
    assert pause_marker_present(p) is False
    _make(kind, p, tmp_path)
    assert pause_marker_present(p) is True


@pytest.mark.parametrize("err", [errno.EACCES, errno.EIO, errno.ELOOP, errno.ENAMETOOLONG, errno.ENOTDIR])
def test_any_os_error_but_not_found_is_paused(tmp_path, monkeypatch, err):
    real = os.lstat

    def boom(path, *a, **k):
        if str(path).endswith("PAUSED"):
            raise OSError(err, os.strerror(err))
        return real(path, *a, **k)

    monkeypatch.setattr(cfg.os, "lstat", boom)
    assert pause_marker_present(tmp_path / "PAUSED") is True


@pytest.mark.parametrize("kind", KINDS)
def test_stock_and_option_pause_read_the_marker_fail_closed(tmp_path, kind):
    bot = tmp_path / "data" / "stock_agent"
    bot.mkdir(parents=True)
    s = load_settings({"STOCK_DATA_DIR": str(bot)})
    assert s.is_trading_paused() is False
    _make(kind, bot / "PAUSED", tmp_path)
    assert s.is_trading_paused() is True
    assert "file:PAUSED" in s.options_pause_reasons()


@pytest.mark.parametrize("kind", KINDS)
def test_option_only_markers_fail_closed(tmp_path, kind):
    bot = tmp_path / "bot"
    bot.mkdir()
    s = load_settings({"STOCK_DATA_DIR": str(bot)})
    _make(kind, bot / "options-deploy-freeze", tmp_path)
    assert "file:options-deploy-freeze" in s.options_pause_reasons()


@pytest.mark.parametrize("kind", KINDS)
def test_the_scheduler_pause_file_blocks_entries_only(tmp_path, monkeypatch, kind):
    from tests.test_scheduler_lifecycle import ET, build

    async def check():
        sched, _ = build(tmp_path, monkeypatch, datetime(2026, 11, 27, 10, tzinfo=ET))
        sched.store.open()
        sched._normalised = sched._reconciled = True
        assert (await sched.market_gate("entry")).allowed
        _make(kind, sched.pause_file, tmp_path)
        assert not (await sched.market_gate("entry")).allowed
        assert sched._risk_controls().pause_new_buys is True
        assert (await sched.market_gate("exit")).allowed                 # exits unaffected
        assert (await sched.market_gate("protection")).allowed

    asyncio.run(check())
