import shutil
from pathlib import Path
from typing import cast

import pytest
from sqlmesh.core.audit import ModelAudit
from sqlmesh.core.context import Context
from sqlmesh.core.loader import CacheBase, SqlMeshLoader
from sqlmesh.core.macros import MacroRegistry
from sqlmesh.core.model import Model
from sqlmesh.core.model.schema import update_model_schemas
from sqlmesh.utils import UniqueKeyDict
from sqlmesh.utils.dag import DAG
from sqlmesh.utils.jinja import JinjaMacroRegistry

import src.parse.context_update as context_update_mod
from src.db import ProjectDB
from src.parse.context_update import _classify_paths, incremental_model_update, update_context
from src.parse.parse_utils import project_cwd
from src.parse.sqlmesh_utils import install_parse_only_engine_support
from src.processor import ProjectProcessor
from tests.conftest import FIXTURE_PROJECT


def test_classify_paths_uses_config_roots(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (root / "models").mkdir()
    (nested / "models").mkdir()
    (nested / "macros").mkdir()
    (root / "docs" / "models").mkdir(parents=True)
    roots = [nested.resolve(), root.resolve()]
    assert (
        _classify_paths(
            {"models/customers.sql"},
            set(),
            root=root,
            config_roots=roots,
        )[0]
        == "incremental"
    )
    assert (
        _classify_paths(
            {"models/waiters.py"},
            set(),
            root=root,
            config_roots=roots,
        )[0]
        == "incremental"
    )
    assert (
        _classify_paths(
            {"nested/macros/identity.py"},
            set(),
            root=root,
            config_roots=roots,
        )[0]
        == "incremental"
    )
    assert (
        _classify_paths(
            {"audits/not_null_customer_id.sql"},
            set(),
            root=root,
            config_roots=roots,
        )[0]
        == "incremental"
    )
    assert (
        _classify_paths(
            {"signals/always_ready.py"},
            set(),
            root=root,
            config_roots=roots,
        )[0]
        == "incremental"
    )
    assert (
        _classify_paths(
            {"materializations/pass_through.py"},
            set(),
            root=root,
            config_roots=roots,
        )[0]
        == "incremental"
    )
    (root / "seeds").mkdir()
    seed_mode, _, _, seed_paths, _, _, _, _ = _classify_paths(
        {"seeds/raw_seed.csv"},
        set(),
        root=root,
        config_roots=roots,
    )
    assert seed_mode == "incremental"
    assert seed_paths == ["seeds/raw_seed.csv"]
    non_csv_mode, _, _, non_csv_seed_paths, _, _, _, _ = _classify_paths(
        {"seeds/values.txt"},
        set(),
        root=root,
        config_roots=roots,
    )
    assert non_csv_mode == "incremental"
    assert non_csv_seed_paths == ["seeds/values.txt"]
    external_mode, _, _, _, _, _, _, update_externals = _classify_paths(
        {"external_models.yaml"},
        set(),
        root=root,
        config_roots=roots,
    )
    assert external_mode == "incremental"
    assert update_externals is True
    nested_external_mode, _, _, _, _, _, _, nested_update_externals = _classify_paths(
        {"external_models/foo.yaml"},
        set(),
        root=root,
        config_roots=roots,
    )
    assert nested_external_mode == "incremental"
    assert nested_update_externals is True
    assert (
        _classify_paths(
            {"docs/models/notes.sql"},
            set(),
            root=root,
            config_roots=roots,
        )[0]
        == "none"
    )
    assert (
        _classify_paths(
            {"config.yaml"},
            set(),
            root=root,
            config_roots=roots,
        )[0]
        == "full"
    )
    assert (
        _classify_paths(
            {"nested/config.py"},
            set(),
            root=root,
            config_roots=roots,
        )[0]
        == "full"
    )
    assert (
        _classify_paths(
            {"nested/tests/test_orders.yaml"},
            set(),
            root=root,
            config_roots=roots,
        )[0]
        == "none"
    )


def test_update_context_model_sql_skips_full_load(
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
    db = ProjectDB(root)
    try:
        with project_cwd(root):
            assert update_context(context, root, {"models/customers.sql"}, set(), db) is True
        assert load_calls["count"] == 0
        assert len(context.models) >= 1
    finally:
        db.close()


def test_update_context_python_model_skips_full_load(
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
    db = ProjectDB(root)
    try:
        with project_cwd(root):
            assert update_context(context, root, {"models/waiters.py"}, set(), db) is True
        assert load_calls["count"] == 0
        assert any("waiters" in name for name in context.models)
    finally:
        db.close()


def test_update_context_audit_skips_full_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    install_parse_only_engine_support()
    with project_cwd(root):
        context = Context(paths=root, load=False)
        context.load(update_schemas=True)
    audit = root / "audits" / "not_null_customer_id.sql"
    audit.write_text(audit.read_text(encoding="utf-8") + "\n-- touch\n", encoding="utf-8")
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
    audit_loads = {"count": 0}
    real_load_audits = SqlMeshLoader._load_audits

    def tracking_load_audits(
        self: SqlMeshLoader, macros: MacroRegistry, jinja_macros: JinjaMacroRegistry
    ) -> object:
        audit_loads["count"] += 1
        return real_load_audits(self, macros, jinja_macros)

    monkeypatch.setattr(SqlMeshLoader, "_load_audits", tracking_load_audits)
    db = ProjectDB(root)
    try:
        with project_cwd(root):
            assert (
                update_context(context, root, {"audits/not_null_customer_id.sql"}, set(), db)
                is True
            )
        assert load_calls["count"] == 0
        assert audit_loads["count"] >= 1
        assert "not_null_customer_id" in context._audits
    finally:
        db.close()


def test_update_context_external_models_skips_full_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    try:
        ProjectProcessor(db, root).process(full=True)
        install_parse_only_engine_support()
        with project_cwd(root):
            context = Context(paths=root, load=False)
            context.load(update_schemas=True)
        external = root / "external_models.yaml"
        external.write_text(
            external.read_text(encoding="utf-8").replace(
                "amount_cents: int", "amount_cents: bigint"
            ),
            encoding="utf-8",
        )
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
        external_loads = {"count": 0}
        real_load_externals = SqlMeshLoader._load_external_models

        def tracking_load_externals(
            self: SqlMeshLoader,
            audits: UniqueKeyDict[str, ModelAudit],
            cache: CacheBase,
            gateway: str | None = None,
        ) -> object:
            external_loads["count"] += 1
            return real_load_externals(self, audits, cache, gateway)

        monkeypatch.setattr(SqlMeshLoader, "_load_external_models", tracking_load_externals)
        updated_paths: list[str] = []
        real_incremental = incremental_model_update

        def tracking_incremental(
            context: Context, project_root: Path, relative_paths: list[str]
        ) -> None:
            updated_paths.extend(relative_paths)
            real_incremental(context, project_root, relative_paths)

        monkeypatch.setattr(
            "src.parse.context_update.incremental_model_update", tracking_incremental
        )
        with project_cwd(root):
            assert update_context(context, root, {"external_models.yaml"}, set(), db) is True
        assert load_calls["count"] == 0
        assert external_loads["count"] >= 1
        assert "models/customers.sql" in updated_paths
    finally:
        db.close()


def test_update_context_seed_skips_full_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    try:
        ProjectProcessor(db, root).process(full=True)
        install_parse_only_engine_support()
        with project_cwd(root):
            context = Context(paths=root, load=False)
            context.load(update_schemas=True)
        assert db.model_paths_for_seed_files(["seeds/raw_seed.csv"]) == ["models/raw_seed.sql"]
        seed_file = root / "seeds" / "raw_seed.csv"
        seed_file.write_text(
            seed_file.read_text(encoding="utf-8") + "\n# touch\n", encoding="utf-8"
        )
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
        updated_paths: list[str] = []
        real_incremental = incremental_model_update

        def tracking_incremental(
            context: Context, project_root: Path, relative_paths: list[str]
        ) -> None:
            updated_paths.extend(relative_paths)
            real_incremental(context, project_root, relative_paths)

        monkeypatch.setattr(
            "src.parse.context_update.incremental_model_update", tracking_incremental
        )
        with project_cwd(root):
            assert update_context(context, root, {"seeds/raw_seed.csv"}, set(), db) is True
        assert load_calls["count"] == 0
        assert updated_paths == ["models/raw_seed.sql"]
    finally:
        db.close()


def test_update_context_signal_skips_full_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    install_parse_only_engine_support()
    with project_cwd(root):
        context = Context(paths=root, load=False)
        context.load(update_schemas=True)
    signal_file = root / "signals" / "always_ready.py"
    signal_file.write_text(
        signal_file.read_text(encoding="utf-8") + "\n# touch\n", encoding="utf-8"
    )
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
    signal_loads = {"count": 0}
    real_load_signals = SqlMeshLoader._load_signals

    def tracking_load_signals(self: SqlMeshLoader) -> object:
        signal_loads["count"] += 1
        return real_load_signals(self)

    monkeypatch.setattr(SqlMeshLoader, "_load_signals", tracking_load_signals)
    db = ProjectDB(root)
    try:
        with project_cwd(root):
            assert update_context(context, root, {"signals/always_ready.py"}, set(), db) is True
        assert load_calls["count"] == 0
        assert signal_loads["count"] >= 1
    finally:
        db.close()


def test_update_context_materialization_skips_full_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    install_parse_only_engine_support()
    with project_cwd(root):
        context = Context(paths=root, load=False)
        context.load(update_schemas=True)
    materialization_file = root / "materializations" / "pass_through.py"
    materialization_file.write_text(
        materialization_file.read_text(encoding="utf-8") + "\n# touch\n", encoding="utf-8"
    )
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
    materialization_loads = {"count": 0}
    real_load_materializations = SqlMeshLoader._load_materializations

    def tracking_load_materializations(self: SqlMeshLoader) -> None:
        materialization_loads["count"] += 1
        real_load_materializations(self)

    monkeypatch.setattr(SqlMeshLoader, "_load_materializations", tracking_load_materializations)
    db = ProjectDB(root)
    try:
        with project_cwd(root):
            assert (
                update_context(context, root, {"materializations/pass_through.py"}, set(), db)
                is True
            )
        assert load_calls["count"] == 0
        assert materialization_loads["count"] >= 1
    finally:
        db.close()


def test_update_context_macro_skips_full_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    install_parse_only_engine_support()
    with project_cwd(root):
        context = Context(paths=root, load=False)
        context.load(update_schemas=True)
    macro = root / "macros" / "identity.py"
    macro.write_text(macro.read_text(encoding="utf-8") + "\n# touch\n", encoding="utf-8")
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
    db = ProjectDB(root)
    try:
        with project_cwd(root):
            assert update_context(context, root, {"macros/identity.py"}, set(), db) is True
        assert load_calls["count"] == 0
        assert "identity" in context._macros
    finally:
        db.close()


def test_update_context_tests_only_skips_context(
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
    db = ProjectDB(root)
    try:
        with project_cwd(root):
            assert update_context(context, root, {"tests/test_orders.yaml"}, set(), db) is False
        assert load_calls["count"] == 0
        assert set(context.models) == before
    finally:
        db.close()


def test_update_context_macro_and_model_rebuilds_schemas_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    install_parse_only_engine_support()
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        context = processor.parser.context
        schema_calls = {"count": 0}
        real_update = update_model_schemas

        def tracking_update(
            dag: DAG[str], models: UniqueKeyDict[str, Model], cache_dir: Path
        ) -> None:
            schema_calls["count"] += 1
            real_update(dag, models, cache_dir)

        monkeypatch.setattr(
            "src.parse.context_update.update_model_schemas",
            tracking_update,
        )
        customers = root / "models" / "customers.sql"
        customers.write_text(
            customers.read_text(encoding="utf-8") + "\n-- touch\n", encoding="utf-8"
        )
        macro = root / "macros" / "cents_to_dollars.sql"
        macro.write_text(
            macro.read_text(encoding="utf-8").replace("/ 100", "/ 100.0", 1),
            encoding="utf-8",
        )
        with project_cwd(root):
            assert (
                update_context(
                    context,
                    root,
                    {"models/customers.sql", "macros/cents_to_dollars.sql"},
                    set(),
                    db,
                )
                is True
            )
        assert schema_calls["count"] == 1
    finally:
        processor.close()
        db.close()


def test_update_context_model_loads_signals_once_per_loader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    install_parse_only_engine_support()
    with project_cwd(root):
        context = Context(paths=root, load=False)
        context.load(update_schemas=True)
    signal_calls = {"count": 0}
    real_load_signals = SqlMeshLoader._load_signals

    def tracking_load_signals(self: SqlMeshLoader) -> object:
        signal_calls["count"] += 1
        return real_load_signals(self)

    monkeypatch.setattr(SqlMeshLoader, "_load_signals", tracking_load_signals)
    customers = root / "models" / "customers.sql"
    waiters = root / "models" / "waiters.py"
    customers.write_text(customers.read_text(encoding="utf-8") + "\n-- touch\n", encoding="utf-8")
    db = ProjectDB(root)
    try:
        with project_cwd(root):
            update_context(context, root, {"models/customers.sql"}, set(), db)
            after_first = signal_calls["count"]
            waiters.write_text(
                waiters.read_text(encoding="utf-8") + "\n# touch\n", encoding="utf-8"
            )
            update_context(context, root, {"models/waiters.py"}, set(), db)
        loaders = len([loader for loader in context._loaders if isinstance(loader, SqlMeshLoader)])
        assert after_first == loaders
        assert signal_calls["count"] == loaders
    finally:
        db.close()


def test_update_context_refreshes_audits_before_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    install_parse_only_engine_support()
    with project_cwd(root):
        context = Context(paths=root, load=False)
        context.load(update_schemas=True)
    order: list[str] = []
    real_update_audits = context_update_mod._update_audits
    real_incremental = incremental_model_update

    def tracking_audits(ctx: Context) -> None:
        order.append("audits")
        real_update_audits(ctx)

    def tracking_incremental(ctx: Context, project_root: Path, relative_paths: list[str]) -> None:
        order.append("models")
        real_incremental(ctx, project_root, relative_paths)

    monkeypatch.setattr(context_update_mod, "_update_audits", tracking_audits)
    monkeypatch.setattr("src.parse.context_update.incremental_model_update", tracking_incremental)
    customers = root / "models" / "customers.sql"
    audit = root / "audits" / "not_null_customer_id.sql"
    customers.write_text(customers.read_text(encoding="utf-8") + "\n-- touch\n", encoding="utf-8")
    audit.write_text(audit.read_text(encoding="utf-8") + "\n-- touch\n", encoding="utf-8")
    db = ProjectDB(root)
    try:
        with project_cwd(root):
            assert (
                update_context(
                    context,
                    root,
                    {"models/customers.sql", "audits/not_null_customer_id.sql"},
                    set(),
                    db,
                )
                is True
            )
        assert order == ["audits", "models"]
    finally:
        db.close()


def test_update_context_signal_change_refreshes_cache_for_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    install_parse_only_engine_support()
    with project_cwd(root):
        context = Context(paths=root, load=False)
        context.load(update_schemas=True)
    signal_calls = {"count": 0}
    real_load_signals = SqlMeshLoader._load_signals

    def tracking_load_signals(self: SqlMeshLoader) -> object:
        signal_calls["count"] += 1
        return real_load_signals(self)

    monkeypatch.setattr(SqlMeshLoader, "_load_signals", tracking_load_signals)
    signal_file = root / "signals" / "always_ready.py"
    customers = root / "models" / "customers.sql"
    signal_file.write_text(
        signal_file.read_text(encoding="utf-8") + "\n# touch\n", encoding="utf-8"
    )
    db = ProjectDB(root)
    try:
        with project_cwd(root):
            update_context(context, root, {"signals/always_ready.py"}, set(), db)
            after_signal = signal_calls["count"]
            customers.write_text(
                customers.read_text(encoding="utf-8") + "\n-- touch\n", encoding="utf-8"
            )
            update_context(context, root, {"models/customers.sql"}, set(), db)
        loaders = len([loader for loader in context._loaders if isinstance(loader, SqlMeshLoader)])
        assert after_signal == loaders
        assert signal_calls["count"] == loaders
    finally:
        db.close()


def test_rebuild_schemas_skips_when_data_and_metadata_hashes_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    install_parse_only_engine_support()
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        context = processor.parser.context
        customers = next(
            model
            for model in context.models.values()
            if model._path is not None and Path(str(model._path)).name == "customers.sql"
        )
        prior_schema = dict(customers.mapping_schema)
        processed: list[set[str]] = []
        real_update = update_model_schemas

        def tracking_update(
            dag: DAG[str], models: UniqueKeyDict[str, Model], cache_dir: Path
        ) -> None:
            processed.append({fqn for fqn in dag.graph if fqn in models})
            real_update(dag, models, cache_dir)

        monkeypatch.setattr(
            "src.parse.context_update.update_model_schemas",
            tracking_update,
        )
        dag_before = context.dag
        with project_cwd(root):
            incremental_model_update(context, root, ["models/customers.sql"])
        customers_after = next(
            model
            for model in context.models.values()
            if model._path is not None and Path(str(model._path)).name == "customers.sql"
        )
    finally:
        processor.close()
        db.close()
    assert processed == []
    assert customers_after.mapping_schema == prior_schema
    assert context.dag is dag_before


def test_rebuild_schemas_skips_downstream_when_columns_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    install_parse_only_engine_support()
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        context = processor.parser.context
        processed: list[set[str]] = []
        real_update = update_model_schemas

        def tracking_update(
            dag: DAG[str], models: UniqueKeyDict[str, Model], cache_dir: Path
        ) -> None:
            processed.append({fqn for fqn in dag.graph if fqn in models})
            real_update(dag, models, cache_dir)

        monkeypatch.setattr(
            "src.parse.context_update.update_model_schemas",
            tracking_update,
        )
        customers = root / "models" / "customers.sql"
        customers.write_text(
            customers.read_text(encoding="utf-8").replace(
                "status -- Customer status",
                "status -- Customer status touched",
            ),
            encoding="utf-8",
        )
        with project_cwd(root):
            assert update_context(context, root, {"models/customers.sql"}, set(), db) is True
        assert len(processed) == 1
        customers_fqn = next(
            model.fqn
            for model in context.models.values()
            if model._path is not None and Path(str(model._path)).name == "customers.sql"
        )
        orders_fqn = next(
            model.fqn
            for model in context.models.values()
            if model._path is not None and Path(str(model._path)).name == "orders.sql"
        )
        customer_orders_fqn = next(
            model.fqn
            for model in context.models.values()
            if model._path is not None and Path(str(model._path)).name == "customer_orders.sql"
        )
        assert processed[0] == {customers_fqn}
        assert orders_fqn not in processed[0]
        assert customer_orders_fqn not in processed[0]
    finally:
        processor.close()
        db.close()


def test_rebuild_schemas_only_touches_refreshed_and_dependents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    install_parse_only_engine_support()
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        context = processor.parser.context
        processed: list[set[str]] = []
        real_update = update_model_schemas

        def tracking_update(
            dag: DAG[str], models: UniqueKeyDict[str, Model], cache_dir: Path
        ) -> None:
            processed.append({fqn for fqn in dag.graph if fqn in models})
            real_update(dag, models, cache_dir)

        monkeypatch.setattr(
            "src.parse.context_update.update_model_schemas",
            tracking_update,
        )
        waiters = root / "models" / "waiters.py"
        waiters.write_text(
            waiters.read_text(encoding="utf-8").replace(
                '"waiter_id": "int"',
                '"waiter_id": "bigint"',
            ),
            encoding="utf-8",
        )
        with project_cwd(root):
            assert update_context(context, root, {"models/waiters.py"}, set(), db) is True
        assert len(processed) == 1
        waiters_fqn = next(
            model.fqn
            for model in context.models.values()
            if model._path is not None and Path(str(model._path)).name == "waiters.py"
        )
        assert processed[0] == {waiters_fqn}
        assert all("customers" not in fqn for fqn in processed[0])
    finally:
        processor.close()
        db.close()


def test_rebuild_schemas_includes_dependents_of_refreshed_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    install_parse_only_engine_support()
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        context = processor.parser.context
        processed: list[set[str]] = []
        real_update = update_model_schemas

        def tracking_update(
            dag: DAG[str], models: UniqueKeyDict[str, Model], cache_dir: Path
        ) -> None:
            processed.append({fqn for fqn in dag.graph if fqn in models})
            real_update(dag, models, cache_dir)

        monkeypatch.setattr(
            "src.parse.context_update.update_model_schemas",
            tracking_update,
        )
        customers = root / "models" / "customers.sql"
        customers.write_text(
            customers.read_text(encoding="utf-8").replace(
                "AS amount,",
                "AS amount_usd,",
            ),
            encoding="utf-8",
        )
        with project_cwd(root):
            assert update_context(context, root, {"models/customers.sql"}, set(), db) is True
        assert len(processed) == 1
        customers_fqn = next(
            model.fqn
            for model in context.models.values()
            if model._path is not None and Path(str(model._path)).name == "customers.sql"
        )
        orders_fqn = next(
            model.fqn
            for model in context.models.values()
            if model._path is not None and Path(str(model._path)).name == "orders.sql"
        )
        customer_orders_fqn = next(
            model.fqn
            for model in context.models.values()
            if model._path is not None and Path(str(model._path)).name == "customer_orders.sql"
        )
        waiters_fqn = next(
            model.fqn
            for model in context.models.values()
            if model._path is not None and Path(str(model._path)).name == "waiters.py"
        )
        assert customers_fqn in processed[0]
        assert orders_fqn in processed[0]
        assert customer_orders_fqn in processed[0]
        assert waiters_fqn not in processed[0]
    finally:
        processor.close()
        db.close()
