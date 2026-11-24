"""Hand-written local shapes; no real credentials, console or network."""

import stat
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from deploy import set_options_keys, update_release


def test_hidden_helper_atomic_replaces_both_and_preserves_unrelated_file(tmp_path):
    path = tmp_path / ".env"
    path.write_bytes(b'# preserve\nOTHER="value with spaces"\nORATS_API_TOKEN=old\nexport ORATS_API_TOKEN=duplicate\n')
    path.chmod(0o644)
    uw = "-".join(("12345678", "1234", "4234", "9234", "123456789abc"))
    keys = {"ORATS_API_TOKEN": "fixture-token", "UNUSUAL_WHALES_API_KEY": uw}
    set_options_keys.install(path, keys)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text().splitlines() == [
        "# preserve", 'OTHER="value with spaces"',
        f"ORATS_API_TOKEN={keys['ORATS_API_TOKEN']}", f"UNUSUAL_WHALES_API_KEY={uw}",
    ]
    assert list(tmp_path.iterdir()) == [path]


def test_helper_rejects_unsafe_inputs_without_editing_existing_env(tmp_path):
    path = tmp_path / ".env"
    path.write_text("ORATS_API_TOKEN=old\n")
    with pytest.raises(ValueError):
        set_options_keys.install(path, {"ORATS_API_TOKEN": "bad\nX=new", "UNUSUAL_WHALES_API_KEY": "bad"})
    with pytest.raises(ValueError):
        set_options_keys.replacement(b'OTHER="multiline\nORATS_API_TOKEN=not-an-assignment\n"\n', {})
    assert "old" in path.read_text()
    assert not set_options_keys.valid("UNUSUAL_WHALES_API_KEY", "00000000-0000-0000-0000-000000000000")


@pytest.mark.parametrize(("rows", "quiet"), [
    ([], True),
    ([{"order_class": "simple", "asset_class": "us_equity"}], True),
    ([{"order_class": "mleg", "legs": [{"asset_class": "us_option"}]}], False),
    ([{"order_class": "future_unrecognized"}], False),
    ([{"order_class": "simple", "asset_class": "us_option"}], False),
    ([{"order_class": "simple", "legs": "unverified"}], False),
    ([{"legs": []}], False),
    ({"bad_response": True}, False),
    ([{"order_class": "simple"}] * 500, False),
])
def test_broker_check_is_read_only_and_fails_closed(monkeypatch, rows, quiet):
    monkeypatch.setattr(update_release, "broker_environment", lambda: ("https://paper.example", {}))

    def read(url, headers):
        assert url == "https://paper.example/v2/orders?status=open&nested=true&limit=500"
        return rows

    monkeypatch.setattr(update_release, "request_json", read)
    assert update_release.broker_desk_quiet() is quiet


def test_desktop_flag_requires_a_new_matching_process_freeze_and_broker_read(tmp_path, monkeypatch):
    updater = update_release.Updater(tmp_path)
    updater.data.mkdir()
    (tmp_path / ".env").write_text("OPTIONS_DESK_ENABLED=true\n")
    monkeypatch.setattr(updater, "pid", lambda: 7)
    called = []

    def run(*args, **kw):
        called.append(args)
        return SimpleNamespace(stdout="true")

    monkeypatch.setattr(updater, "run", run)
    with pytest.raises(update_release.Deferred, match="freeze is not set"):
        updater.desk_quiet()

    marker = updater.data / update_release.FREEZE_NAME
    marker.touch()
    with pytest.raises(update_release.Deferred, match="has not acknowledged"):
        updater.desk_quiet()
    snapshot = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "options_desk_enabled": True, "options_deploy_quiet": False, "pid": 7,
        "ready": True, "reconciled": True,
    }
    update_release.save_json(updater.heartbeat, snapshot)
    with pytest.raises(update_release.Deferred, match="has not acknowledged"):
        updater.desk_quiet()
    assert not called
    update_release.save_json(updater.heartbeat, {**snapshot, "options_deploy_quiet": True})
    updater.desk_quiet()
    assert called[-1][-1] == "--desk-quiet"
    monkeypatch.setattr(updater, "run", lambda *args, **kw: SimpleNamespace(stdout="false"))
    with pytest.raises(update_release.Deferred, match="working or unverified"):
        updater.desk_quiet()
