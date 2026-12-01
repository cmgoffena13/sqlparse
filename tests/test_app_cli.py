import os
import shutil
import sys
from pathlib import Path

import pytest

from src.app import main
from src.cli.commands import help_banner
from src.utils import get_version
from tests.conftest import FIXTURE_PROJECT


def test_bare_sqlparse_prints_help(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["sqlparse"])
    assert main() == 0
    out = capsys.readouterr().out
    assert help_banner() in out
    assert "usage:" in out
    assert (
        out.index("install")
        < out.index("uninstall")
        < out.index("update")
        < out.index("init")
        < out.index("mcp")
    )
    assert "cleanup" not in out
    assert "reload" not in out
    assert "profile" not in out
    assert "sync" not in out


def test_profile_indexes_and_prints_phase_timings(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    out_path = tmp_path / "sqlparse-profile.txt"
    monkeypatch.setattr(
        sys,
        "argv",
        ["sqlparse", "profile", "--cwd", str(FIXTURE_PROJECT), "--out", str(out_path)],
    )
    assert main() == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("\n")
    assert "Wall time:" in captured.out
    assert "Mode: full" in captured.out
    assert "parser.sync" in captured.out
    assert "parser._sync_models" in captured.out
    assert "parser._load_query_column_state" in captured.out
    assert "parser._sync_extract_bodies" in captured.out
    assert "parser._rewrite_model_links" in captured.out
    assert "parser._rewrite_column_lineage" in captured.out
    assert "parser._finalize_sync" in captured.out
    assert "column_lineage.build_column_name_index" in captured.out
    assert "parser._extract_models" in captured.out
    assert "context_update.update_context" in captured.out
    assert "sqlmesh.Context.load" in captured.out
    assert "column_lineage.prepare_model_query" in captured.out
    assert "column_lineage.extract_model_column_references" in captured.out
    assert "model_utils.model_config_lines" in captured.out
    assert "ProjectProcessor.__init__" in captured.out
    assert "%wall" in captured.out
    assert "Work units (summed across calls):" in captured.out
    assert "models_extracted" in captured.out
    assert "Index totals (after process):" in captured.out
    assert "ms_per_extract_model_bundle" in captured.out
    assert out_path.is_file()
    assert "parser.sync" in out_path.read_text(encoding="utf-8")


def test_profile_incremental_times_process_after_a_file_change(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    import time

    from src.db import ProjectDB
    from src.processor import ProjectProcessor

    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
    finally:
        processor.close()
        db.close()
    customers = root / "models" / "customers.sql"
    text = customers.read_text(encoding="utf-8")
    marker = "customer_id, -- Customer identifier"
    replacement = "customer_id AS customer_id, -- Customer identifier"
    customers.write_text(
        text.replace(marker, replacement, 1)
        if replacement not in text
        else text.replace(replacement, marker, 1),
        encoding="utf-8",
    )
    time.sleep(0.01)
    out_path = tmp_path / "sqlparse-profile-incremental.txt"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "sqlparse",
            "profile",
            "--incremental",
            "--cwd",
            str(root),
            "--out",
            str(out_path),
        ],
    )
    assert main() == 0
    captured = capsys.readouterr()
    assert "Mode: incremental" in captured.out
    assert "parser.sync" in captured.out
    assert "db.recreate_schema" not in captured.out
    assert "Work units (summed across calls):" in captured.out
    assert "query_scope_model_ids" in captured.out
    assert "columns_id_index_rows" in captured.out
    assert "Index totals (after process):" in captured.out
    assert out_path.is_file()
    report = out_path.read_text(encoding="utf-8")
    assert "Mode: incremental" in report
    assert "models_extracted" in report


def test_version_flag_prints_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["sqlparse", "--version"])
    assert main() == 0
    out = capsys.readouterr().out
    assert "sqlparse version:" in out
    assert get_version() in out


def test_info_flag_prints_paths_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "sqlparse-config"
    monkeypatch.setattr(sys, "argv", ["sqlparse", "--info"])
    assert main() == 0
    out = capsys.readouterr().out
    assert "Binary path:" in out
    assert "Config directory:" in out
    assert str(config_dir) in out


def test_hidden_sync_writes_the_skill(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    skills = tmp_path / ".cursor" / "skills"
    skills.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(sys, "argv", ["sqlparse", "sync"])
    assert main() == 0
    skill = skills / "sqlparse" / "SKILL.md"
    assert skill.is_file()
    assert "stats://sqlparse/sessions" in skill.read_text(encoding="utf-8")
    assert f"Synced skill → {skill.parent}" in capsys.readouterr().out


def test_init_indexes_the_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.db import ProjectDB

    monkeypatch.setattr(sys, "argv", ["sqlparse", "init", "--cwd", str(FIXTURE_PROJECT)])
    assert main() == 0
    db = ProjectDB(FIXTURE_PROJECT)
    try:
        count = db.fetch("SELECT COUNT(*) AS file_count FROM files")[0]["file_count"]
    finally:
        db.close()
        assert count == 17


def test_reload_alias_indexes_the_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.db import ProjectDB

    monkeypatch.setattr(sys, "argv", ["sqlparse", "reload", "--cwd", str(FIXTURE_PROJECT)])
    assert main() == 0
    db = ProjectDB(FIXTURE_PROJECT)
    try:
        count = db.fetch("SELECT COUNT(*) AS file_count FROM files")[0]["file_count"]
    finally:
        db.close()
        assert count == 17


def test_init_missing_directory_exits_one(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    missing = tmp_path / "no-such-dir"
    monkeypatch.setattr(sys, "argv", ["sqlparse", "init", "--cwd", str(missing)])
    assert main() == 1
    assert "Not a directory" in capsys.readouterr().err


def test_init_outside_git_repo_exits_one(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    shutil.rmtree(tmp_path / ".git")
    monkeypatch.setattr(sys, "argv", ["sqlparse", "init", "--cwd", str(tmp_path)])
    assert main() == 1
    assert "not a git repository" in capsys.readouterr().err


def test_mcp_starts_against_the_fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, str] = {}

    def fake_run(**kwargs: object) -> None:
        del kwargs
        seen["workspace"] = os.environ["SQLPARSE_WORKSPACE"]
        seen["cwd"] = str(Path.cwd())

    monkeypatch.setattr("src.sqlparse_mcp.server.mcp.run", fake_run)
    monkeypatch.setattr(sys, "argv", ["sqlparse", "mcp", "--cwd", str(FIXTURE_PROJECT)])
    origin = Path.cwd()
    try:
        assert main() == 0
        assert seen["workspace"] == str(FIXTURE_PROJECT.resolve())
        assert seen["cwd"] == str(FIXTURE_PROJECT.resolve())
    finally:
        os.chdir(origin)


def test_mcp_startup_removes_an_orphan_index(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    import asyncio

    from src.sqlparse_mcp.server import _lifespan, mcp
    from src.utils import db_path_for_index_root

    project = tmp_path / "proj"
    shutil.copytree(FIXTURE_PROJECT, project)
    monkeypatch.setattr(sys, "argv", ["sqlparse", "init", "--cwd", str(project)])
    assert main() == 0
    index_path = db_path_for_index_root(project.resolve())
    assert index_path.is_file()
    shutil.rmtree(project)
    capsys.readouterr()
    monkeypatch.setenv("SQLPARSE_WORKSPACE", str(tmp_path / "empty"))
    (tmp_path / "empty").mkdir()

    async def run() -> None:
        async with _lifespan(mcp):
            pass

    asyncio.run(run())
    captured = capsys.readouterr()
    assert "Removing index" in captured.err
    assert not index_path.is_file()
    asyncio.run(run())
    assert "Removing index" not in capsys.readouterr().err
