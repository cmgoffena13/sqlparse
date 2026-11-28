import shutil
from pathlib import Path
from typing import cast

import pytest
from sqlmesh.core.context import Context

from src.parse.context_reload import classify_reload_mode, reload_context
from src.parse.parse_utils import project_cwd
from src.parse.sqlmesh_utils import install_parse_only_engine_support
from tests.conftest import FIXTURE_PROJECT


def test_classify_reload_mode_uses_config_roots(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (root / "models").mkdir()
    (nested / "models").mkdir()
    (nested / "macros").mkdir()
    (root / "docs" / "models").mkdir(parents=True)
    roots = [nested.resolve(), root.resolve()]
    assert (
        classify_reload_mode(
            {"models/customers.sql"},
            set(),
            root=root,
            config_roots=roots,
        )
        == "incremental"
    )
    assert (
        classify_reload_mode(
            {"models/waiters.py"},
            set(),
            root=root,
            config_roots=roots,
        )
        == "incremental"
    )
    assert (
        classify_reload_mode(
            {"nested/macros/identity.py"},
            set(),
            root=root,
            config_roots=roots,
        )
        == "full"
    )
    assert (
        classify_reload_mode(
            {"docs/models/notes.sql"},
            set(),
            root=root,
            config_roots=roots,
        )
        == "full"
    )
    assert (
        classify_reload_mode(
            {"nested/tests/test_orders.yaml"},
            set(),
            root=root,
            config_roots=roots,
        )
        == "none"
    )


def test_reload_context_model_sql_skips_full_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    install_parse_only_engine_support()
    with project_cwd(root):
        context = Context(paths=root, load=False)
        context.load(update_schemas=True)
    customers = root / "models" / "customers.sql"
    customers.write_text(customers.read_text(encoding="utf-8") + "\n-- touch\n", encoding="utf-8")
    load_calls = {"count": 0}
    real_load = Context.load

    def tracking_load(
        self: Context,
        update_schemas: bool = True,
        model_fqns: set[str] | None = None,
        use_project_index: bool = False,
    ) -> Context:
        load_calls["count"] += 1
        return cast(
            Context,
            real_load(
                self,
                update_schemas=update_schemas,
                model_fqns=model_fqns,
                use_project_index=use_project_index,
            ),
        )

    monkeypatch.setattr(Context, "load", tracking_load)
    with project_cwd(root):
        assert reload_context(context, root, {"models/customers.sql"}, set()) is True
    assert load_calls["count"] == 0
    assert len(context.models) >= 1


def test_reload_context_python_model_skips_full_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    install_parse_only_engine_support()
    with project_cwd(root):
        context = Context(paths=root, load=False)
        context.load(update_schemas=True)
    waiters = root / "models" / "waiters.py"
    waiters.write_text(waiters.read_text(encoding="utf-8") + "\n# touch\n", encoding="utf-8")
    load_calls = {"count": 0}
    real_load = Context.load

    def tracking_load(
        self: Context,
        update_schemas: bool = True,
        model_fqns: set[str] | None = None,
        use_project_index: bool = False,
    ) -> Context:
        load_calls["count"] += 1
        return cast(
            Context,
            real_load(
                self,
                update_schemas=update_schemas,
                model_fqns=model_fqns,
                use_project_index=use_project_index,
            ),
        )

    monkeypatch.setattr(Context, "load", tracking_load)
    with project_cwd(root):
        assert reload_context(context, root, {"models/waiters.py"}, set()) is True
    assert load_calls["count"] == 0
    assert any("waiters" in name for name in context.models)


def test_reload_context_macro_change_uses_full_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    install_parse_only_engine_support()
    with project_cwd(root):
        context = Context(paths=root, load=False)
        context.load(update_schemas=True)
    load_calls = {"count": 0}
    real_load = Context.load

    def tracking_load(
        self: Context,
        update_schemas: bool = True,
        model_fqns: set[str] | None = None,
        use_project_index: bool = False,
    ) -> Context:
        load_calls["count"] += 1
        return cast(
            Context,
            real_load(
                self,
                update_schemas=update_schemas,
                model_fqns=model_fqns,
                use_project_index=use_project_index,
            ),
        )

    monkeypatch.setattr(Context, "load", tracking_load)
    with project_cwd(root):
        assert reload_context(context, root, {"macros/identity.py"}, set()) is True
    assert load_calls["count"] == 1


def test_reload_context_tests_only_skips_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    install_parse_only_engine_support()
    with project_cwd(root):
        context = Context(paths=root, load=False)
        context.load(update_schemas=True)
    load_calls = {"count": 0}
    real_load = Context.load

    def tracking_load(
        self: Context,
        update_schemas: bool = True,
        model_fqns: set[str] | None = None,
        use_project_index: bool = False,
    ) -> Context:
        load_calls["count"] += 1
        return cast(
            Context,
            real_load(
                self,
                update_schemas=update_schemas,
                model_fqns=model_fqns,
                use_project_index=use_project_index,
            ),
        )

    monkeypatch.setattr(Context, "load", tracking_load)
    before = set(context.models)
    with project_cwd(root):
        assert reload_context(context, root, {"tests/test_orders.yaml"}, set()) is False
    assert load_calls["count"] == 0
    assert set(context.models) == before
