"""Guard the Telegram/GitHub preparation vs Runflare publisher split."""
from pathlib import Path
import ast

ROOT = Path(__file__).resolve().parents[1]


def test_main_starts_telegram_and_github_workers_without_rubika_polling():
    source = ROOT.joinpath("main.py").read_text(encoding="utf-8")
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


def test_active_telegram_workflow_is_telegram_only_and_checks_out_full_git_history():
    workflow = ROOT.joinpath(".github/workflows/telegram-bot.yml").read_text(encoding="utf-8")
    assert "fetch-depth: 0" in workflow
    assert "persist-credentials: true" in workflow
    assert "Run Telegram bot and GitHub Rubino preparation" in workflow
    assert "RUBIKA_TOKEN" not in workflow
    assert "RUBIKA_OWNER_USERNAME" not in workflow
    assert "MAXRubika" not in workflow
    assert "OpenModerate" not in workflow
    assert "BOT_MODE" not in workflow
    assert "requirements-rubika.txt" not in workflow
    assert 'library/venv-bot/bin/python" main.py' in workflow


def test_base_requirements_do_not_install_the_legacy_maxrubika_bot():
    requirements = ROOT.joinpath("requirements.txt").read_text(encoding="utf-8")
    assert "maxrubika" not in requirements.casefold()


def test_only_runtime_workflows_remain_active():
    names = {path.name for path in ROOT.joinpath(".github/workflows").glob("*.yml")}
    assert names == {"telegram-bot.yml", "youtube-download.yml"}
    archive = ROOT.joinpath("tools/archived_workflows")
    assert len(list(archive.glob("*.yml"))) == 7

def test_actions_runtime_does_not_initialize_the_legacy_maxrubika_bot():
    runtime = ast.parse(ROOT.joinpath("src/rubino_runtime.py").read_text(encoding="utf-8"))
    installer = next(
        node for node in runtime.body
        if isinstance(node, ast.FunctionDef) and node.name == "install_runtime_patches"
    )
    called = {
        node.func.id if isinstance(node.func, ast.Name) else node.func.attr
        for node in ast.walk(installer) if isinstance(node, ast.Call)
    }
    assert "_patch_rubino_id_resolver" not in called
    assert "_patch_maxrubika_poll_loop" not in called


def test_both_pipeline_loops_guard_pending_runflare_jobs():
    pipeline = ast.parse(ROOT.joinpath("src/rubino_pipeline.py").read_text(encoding="utf-8"))
    runtime = ast.parse(ROOT.joinpath("src/rubino_runtime.py").read_text(encoding="utf-8"))
    pipeline_loop = next(
        node for node in pipeline.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "rubino_dispatch_loop"
    )
    runtime_loop = next(
        node for node in runtime.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_resilient_rubino_dispatch_loop"
    )
    assert any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id == "_has_pending_runflare_upload"
        for node in ast.walk(pipeline_loop)
    )
    assert any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "_has_pending_runflare_upload"
        for node in ast.walk(runtime_loop)
    )

