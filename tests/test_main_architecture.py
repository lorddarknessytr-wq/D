"""Guard the requested Telegram/Actions vs Runflare responsibility split."""
from pathlib import Path
import ast


def test_main_starts_telegram_and_github_workers_without_rubika_polling():
    source = Path(__file__).resolve().parents[1].joinpath("main.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported_modules = set()
    imported_names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported_modules.add(node.module or "")
            imported_names.update(alias.asname or alias.name for alias in node.names)

    assert "src.rubika" not in imported_modules
    assert "start_rubika_bot" not in imported_names
    assert "rubino_admin_router" in imported_names
    assert "rubino_router" in imported_names
    assert "watcher_loop" in imported_names
    assert "rubino_dispatch_loop" in imported_names


def test_workflow_patch_enforces_telegram_only_and_full_git_history():
    patch = Path(__file__).resolve().parents[1].joinpath("telegram-bot-workflow.patch").read_text(encoding="utf-8")
    assert "+      BOT_MODE: 'telegram'" in patch
    assert "+          fetch-depth: 0" in patch
    assert "-      RUBIKA_TOKEN:" in patch
    assert "-      RUBIKA_OWNER_USERNAME:" in patch
