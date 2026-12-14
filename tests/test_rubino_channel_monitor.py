from __future__ import annotations

import asyncio
import importlib.util
import threading
from pathlib import Path
from types import SimpleNamespace

from src import rubino_channel_monitor as monitor


def test_entry_record_preserves_identity_and_link():
    record = monitor._entry_record(
        {"id": "yt123", "title": "عنوان", "upload_date": "20261214"},
        "account-1",
        "UC-channel",
    )
    assert record["id"] == "yt123"
    assert record["url"] == "https://www.youtube.com/watch?v=yt123"
    assert record["job_id"]
    assert record["title"] == "عنوان"


def test_channel_key_matches_pipeline_identity():
    pipeline = SimpleNamespace(_safe_slug=lambda value, default: value or default)
    key = monitor._channel_key(
        {"id": "account-x"},
        {"channel_id": "UC123", "slug": "creator"},
        pipeline,
    )
    assert key == "account-x:UC123"


def _fake_youtube_module(channel_id: str, entries: list[dict]):
    return SimpleNamespace(
        _parse_channel_reference=lambda ref: (channel_id, None),
        _KNOWN_HANDLE_CHANNEL_IDS={},
        _channel_id_from_page=lambda handle: channel_id,
        _run_ytdlp=lambda url, **kwargs: {
            "channel": "creator",
            "entries": entries,
        },
        _rss_channel_entries=lambda *args, **kwargs: [],
        _extract_channel=lambda *args, **kwargs: {},
    )


def test_full_extractor_uses_playlist_and_returns_all_entries():
    channel_id = "UC" + "a" * 22
    calls = {}
    module = _fake_youtube_module(channel_id, [{"id": "new1"}, {"id": "old1"}])
    original_run = module._run_ytdlp

    def capture(url, **kwargs):
        calls["url"] = url
        calls["options"] = kwargs["extra_options"]
        return original_run(url, **kwargs)

    module._run_ytdlp = capture
    monitor._install_full_channel_extractor(module)
    result = module._extract_channel(channel_id, limit=10)

    assert result["channel_id"] == channel_id
    assert [x["id"] for x in result["entries"]] == ["new1", "old1"]
    assert calls["options"]["playlistend"] == 5000
    assert "list=UU" + channel_id[2:] in calls["url"]


def test_full_extractor_falls_back_to_rss():
    channel_id = "UC" + "b" * 22
    module = _fake_youtube_module(channel_id, [])
    module._rss_channel_entries = lambda *args, **kwargs: [{"id": "rss1"}]
    monitor._install_full_channel_extractor(module)
    result = module._extract_channel(channel_id, limit=10)
    assert [x["id"] for x in result["entries"]] == ["rss1"]


def test_capture_wrapper_persists_recent_channel_videos():
    channel = {"channel_id": "UC" + "c" * 22, "slug": "creator", "seed_video_id": "seed"}
    account = {"id": "account-1", "enabled": True, "channels": [channel]}
    control = {"accounts": [account], "jobs": []}
    state = {"channels": {}}
    saved = []

    def raw(_channel):
        return [
            {"id": "newest", "title": "جدید"},
            {"id": "seed", "title": "مبنا"},
        ]

    async def prepare(_bot, _control):
        pipeline._raw_channel_entries(channel)
        return False

    pipeline = SimpleNamespace(
        _raw_channel_entries=raw,
        _prepare_next_channel_job=prepare,
        _safe_slug=lambda value, default: value or default,
        _read_dispatch_state=lambda: state,
        _save_dispatch_state=lambda current: saved.append(current.copy()) or (True, "ok"),
        _atomic_json=lambda path, value: None,
        DISPATCH_STATE_FILE=Path("dispatch_state.json"),
    )
    monitor._install_capture(pipeline)
    asyncio.run(pipeline._prepare_next_channel_job(None, control))

    key = "account-1:" + channel["channel_id"]
    assert key in state["channels"]
    assert [x["id"] for x in state["channels"][key]["recent_videos"]] == ["newest", "seed"]
    assert state["channels"][key]["recent_videos"][0]["url"].endswith("v=newest")
    assert saved


def test_archive_checkpoint_patch_keeps_old_baseline_when_missing():
    tool_path = Path(__file__).resolve().parents[1] / "tools" / "apply_rubino_channel_monitor_fix.py"
    spec = importlib.util.spec_from_file_location("monitor_installer_test", tool_path)
    assert spec and spec.loader
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)

    source = (
        "            if not found_baseline and len(fresh) == len(entries):\n"
        "                old branch body\n"
        "                continue\n"
        "            # Oldest first. A permanently unavailable item is checkpointed and\n"
        "            # skipped individually, so it cannot block later uploads forever.\n"
    )
    patched, changed = installer.patch_archive_checkpoint(source)
    assert changed is True
    assert "TLP_KEEP_ARCHIVE_BASELINE_V1" in patched
    assert "item[\"last_video_id\"]" not in patched
    assert "keeping the previous baseline" in patched
    patched_again, changed_again = installer.patch_archive_checkpoint(patched)
    assert changed_again is False
    assert patched_again == patched


def test_install_script_is_safe_idempotent_on_minimal_fixture(tmp_path, monkeypatch):
    tool_path = Path(__file__).resolve().parents[1] / "tools" / "apply_rubino_channel_monitor_fix.py"
    spec = importlib.util.spec_from_file_location("monitor_installer_fixture", tool_path)
    assert spec and spec.loader
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)

    root = tmp_path
    (root / "src").mkdir()
    (root / "tools").mkdir()
    (root / ".github" / "workflows").mkdir(parents=True)
    # The installer accepts a minimal but valid monitor module in this isolated fixture.
    # Real deployments use the full src/rubino_channel_monitor.py implementation.
    (root / "src" / "rubino_channel_monitor.py").write_text(
        "# patch module\n"
        "def install_channel_monitor(pipeline):\n"
        "    return None\n",
        encoding="utf-8",
    )
    (root / "src" / "rubino_runtime.py").write_text(
        "def install_runtime_patches():\n"
        "    _install_channel_seed_cursor_fix(pipeline)\n",
        encoding="utf-8",
    )
    (root / "src" / "youtube_channels.py").write_text(
        "            if not found_baseline and len(fresh) == len(entries):\n"
        "                old branch body\n"
        "                continue\n"
        "            # Oldest first. A permanently unavailable item is checkpointed and\n"
        "            # skipped individually, so it cannot block later uploads forever.\n",
        encoding="utf-8",
    )
    (root / "src" / "telegram.py").write_text(
        "پایش کانال‌ها هر ۱۰ دقیقه انجام می‌شود؛ فقط ویدیوهای جدید\n",
        encoding="utf-8",
    )
    workflow = root / ".github" / "workflows" / "telegram-bot.yml"
    workflow_original = "env:\n  YOUTUBE_CHANNEL_POLL_SECONDS: '600'\n"
    workflow.write_text(workflow_original, encoding="utf-8")
    monkeypatch.setattr(installer, "ROOT", root)

    assert installer.main() == 0
    runtime_after = (root / "src" / "rubino_runtime.py").read_text(encoding="utf-8")
    assert "install_channel_monitor(pipeline)" in runtime_after
    assert 'YOUTUBE_CHANNEL_POLL_SECONDS"] = "300"' in runtime_after
    assert "TLP_KEEP_ARCHIVE_BASELINE_V1" in (root / "src" / "youtube_channels.py").read_text(encoding="utf-8")
    # Workflow YAML is deliberately immutable: changing it causes the GitHub App
    # to reject the commit when it lacks the separate workflows permission.
    assert workflow.read_text(encoding="utf-8") == workflow_original
    assert "هر ۵ دقیقه" in (root / "src" / "telegram.py").read_text(encoding="utf-8")
    backup_names = {p.name for p in (root / "src").glob("*.pre_tlp_channel_monitor_v1.3.5.bak")}
    assert {
        "rubino_runtime.py.pre_tlp_channel_monitor_v1.3.5.bak",
        "youtube_channels.py.pre_tlp_channel_monitor_v1.3.5.bak",
        "telegram.py.pre_tlp_channel_monitor_v1.3.5.bak",
    }.issubset(backup_names)
    assert not list((root / ".github" / "workflows").glob("*.bak"))

    # Second installation must not create additional backups or rewrite files.
    backups_before = sorted(str(p) for p in root.rglob("*.bak"))
    assert installer.main() == 0
    backups_after = sorted(str(p) for p in root.rglob("*.bak"))
    assert backups_after == backups_before


def test_install_registers_manual_commands_and_five_minute_scan(monkeypatch):
    import sys
    import types

    registrations = []

    class FakeRouterMessage:
        def register(self, handler, command):
            registrations.append((handler.__name__, command.command))

    fake_router = SimpleNamespace(message=FakeRouterMessage())
    fake_admin = types.ModuleType("src.rubino_admin")
    fake_admin.router = fake_router
    fake_admin._is_owner_private = lambda message: True
    fake_filters = types.ModuleType("aiogram.filters")

    class FakeCommand:
        def __init__(self, command):
            self.command = command

    fake_filters.Command = FakeCommand
    fake_youtube = SimpleNamespace(
        POLL_SECONDS=600,
        _rss_channel_entries=lambda channel_id, limit=10: [],
        _extract_channel=lambda reference, limit=10: {},
        _parse_channel_reference=lambda reference: ("UC" + "d" * 22, None),
        _KNOWN_HANDLE_CHANNEL_IDS={},
        _channel_id_from_page=lambda handle: "UC" + "d" * 22,
        _run_ytdlp=lambda url, **kwargs: {"entries": []},
    )
    fake_pipeline = SimpleNamespace(
        CHANNEL_SCAN_SECONDS=120,
        _raw_channel_entries=lambda channel: [],
        _prepare_next_channel_job=lambda bot, control: asyncio.sleep(0, result=False),
        _safe_slug=lambda value, default: value or default,
        _read_dispatch_state=lambda: {"channels": {}},
        _save_dispatch_state=lambda state: (True, "ok"),
        _read_runflare_state=lambda: {},
        _CONTROL_LOCK=asyncio.Lock(),
        load_control=lambda: {"accounts": [], "jobs": []},
        _sync_completed_and_find_work=lambda bot: asyncio.sleep(0, result=({}, {"paused": False}, None)),
        _has_pending_runflare_upload=lambda control, remote: False,
    )
    monkeypatch.setitem(sys.modules, "src.youtube_channels", fake_youtube)
    monkeypatch.setitem(sys.modules, "src.rubino_admin", fake_admin)
    monkeypatch.setitem(sys.modules, "aiogram.filters", fake_filters)
    monkeypatch.setattr(monitor, "_INSTALLED", False)

    monitor.install_channel_monitor(fake_pipeline)
    assert fake_pipeline.CHANNEL_SCAN_SECONDS == 300
    assert fake_youtube.POLL_SECONDS == 300
    assert {name for name, command in registrations} == {"rubino_check_command", "rubino_watch_command"}

    monitor.install_channel_monitor(fake_pipeline)
    assert len(registrations) == 2


def test_scan_continues_while_runflare_pending_but_not_when_paused():
    scans = []

    async def original_sync(_bot):
        return ({"accounts": [], "jobs": []}, {"paused": False}, None)

    async def scan(_bot, _control):
        scans.append("scan")
        return True

    pipeline = SimpleNamespace(
        _sync_completed_and_find_work=original_sync,
        _has_pending_runflare_upload=lambda control, remote: True,
        _prepare_next_channel_job=scan,
    )
    monitor._install_scan_while_pending(pipeline)
    asyncio.run(pipeline._sync_completed_and_find_work(None))
    assert scans == ["scan"]

    scans.clear()

    async def paused_sync(_bot):
        return ({"accounts": [], "jobs": []}, {"paused": True}, None)

    pipeline = SimpleNamespace(
        _sync_completed_and_find_work=paused_sync,
        _has_pending_runflare_upload=lambda control, remote: True,
        _prepare_next_channel_job=scan,
    )
    monitor._install_scan_while_pending(pipeline)
    asyncio.run(pipeline._sync_completed_and_find_work(None))
    assert scans == []
