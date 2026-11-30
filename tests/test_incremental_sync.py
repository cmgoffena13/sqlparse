import shutil
import time
from pathlib import Path

import pytest
from sqlmesh.core.model import Model

from src.db import FileSnapshot, ModelSnapshot, ProjectDB
from src.parse import model_utils
from src.parse import test_utils as parse_test_utils
from src.parse.model_utils import clear_model_file_cache, model_config_lines, read_model_file
from src.parse.sqlmesh_parser import SQLMeshParser
from src.processor import ProjectProcessor
from tests.conftest import FIXTURE_PROJECT, memory_fqn

CUSTOMERS_FQN = memory_fqn("sushi.customers")
ORDERS_FQN = memory_fqn("sushi.orders")


def _mutate_customers_query(customers: Path) -> None:
    text = customers.read_text(encoding="utf-8")
    marker = "customer_id, -- Customer identifier"
    replacement = "customer_id AS customer_id, -- Customer identifier"
    customers.write_text(
        text.replace(marker, replacement, 1)
        if replacement not in text
        else text.replace(replacement, marker, 1),
        encoding="utf-8",
    )


def _track_sync_model(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    calls = {"n": 0}
    real_sync_model = SQLMeshParser._sync_model

    def tracking_sync_model(
        self: SQLMeshParser,
        model: Model,
        files_snapshot: dict[str, FileSnapshot],
        models_snapshot: dict[str, ModelSnapshot],
    ) -> bool:
        calls["n"] += 1
        return real_sync_model(self, model, files_snapshot, models_snapshot)

    monkeypatch.setattr(SQLMeshParser, "_sync_model", tracking_sync_model)
    return calls


def test_incremental_model_edit_syncs_changed_model_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        calls = _track_sync_model(monkeypatch)
        _mutate_customers_query(root / "models" / "customers.sql")
        time.sleep(0.01)
        processor.process()
        names = {
            str(row["qualified_name"]) for row in db.fetch("SELECT qualified_name FROM models")
        }
        assert calls["n"] == 1
        assert CUSTOMERS_FQN in names
        assert ORDERS_FQN in names
    finally:
        processor.close()
        db.close()


def test_incremental_model_delete_drops_model_without_syncing_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        calls = _track_sync_model(monkeypatch)
        (root / "models" / "orders.sql").unlink()
        time.sleep(0.01)
        processor.process()
        names = {
            str(row["qualified_name"]) for row in db.fetch("SELECT qualified_name FROM models")
        }
        assert calls["n"] == 0
        assert ORDERS_FQN not in names
        assert CUSTOMERS_FQN in names
    finally:
        processor.close()
        db.close()


def test_incremental_model_edit_extracts_one_model_without_config_lines_on_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        config_paths: list[str] = []
        real_config_lines = model_utils.model_config_lines

        def tracking_config_lines(model: Model) -> tuple[int, int]:
            config_paths.append(str(model._path))
            return real_config_lines(model)

        monkeypatch.setattr(model_utils, "model_config_lines", tracking_config_lines)
        monkeypatch.setattr(
            "src.parse.sqlmesh_parser.model_config_lines",
            tracking_config_lines,
        )
        customers = root / "models" / "customers.sql"
        _mutate_customers_query(customers)
        time.sleep(0.01)
        processor.process()
        assert processor.files_indexed == 1
        assert config_paths == [str(customers)]
        rows = db.fetch(
            "SELECT qualified_name FROM models WHERE qualified_name = ?",
            (CUSTOMERS_FQN,),
        )
        assert rows[0]["qualified_name"] == CUSTOMERS_FQN
    finally:
        processor.close()
        db.close()


def test_incremental_model_edit_skips_macro_file_reads_for_unchanged_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        read_paths: list[str] = []
        real_read = Path.read_text

        def tracking_read(
            self: Path,
            encoding: str | None = None,
            errors: str | None = None,
        ) -> str:
            read_paths.append(str(self))
            return real_read(self, encoding=encoding, errors=errors)

        monkeypatch.setattr(Path, "read_text", tracking_read)
        customers = root / "models" / "customers.sql"
        _mutate_customers_query(customers)
        time.sleep(0.01)
        read_paths.clear()
        processor.process()
        model_sql_reads = {
            path
            for path in read_paths
            if "/models/" in path.replace("\\", "/") and path.endswith(".sql")
        }
        assert str(customers) in model_sql_reads
        assert {Path(path).name for path in model_sql_reads} == {"customers.sql"}
    finally:
        processor.close()
        db.close()


def test_incremental_model_edit_scopes_columns_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        customers_id = db.connection.execute(
            "SELECT id FROM models WHERE qualified_name = ?",
            (CUSTOMERS_FQN,),
        ).fetchone()["id"]
        column_loads: list[list[int]] = []
        id_index_loads = {"count": 0}
        real_columns = ProjectDB.get_columns_snapshot_for_models
        real_id_index = ProjectDB.get_columns_id_index

        def tracking_columns(self: ProjectDB, model_ids: list[int]) -> object:
            column_loads.append(list(model_ids))
            return real_columns(self, model_ids)

        def tracking_id_index(self: ProjectDB) -> object:
            id_index_loads["count"] += 1
            return real_id_index(self)

        monkeypatch.setattr(ProjectDB, "get_columns_snapshot_for_models", tracking_columns)
        monkeypatch.setattr(ProjectDB, "get_columns_id_index", tracking_id_index)
        customers = root / "models" / "customers.sql"
        _mutate_customers_query(customers)
        time.sleep(0.01)
        processor.process()
        assert processor.files_indexed == 1
        assert column_loads == [[customers_id]]
        assert id_index_loads["count"] == 1
        assert (
            db.connection.execute(
                "SELECT COUNT(*) AS n FROM columns WHERE model_id = ?",
                (customers_id,),
            ).fetchone()["n"]
            > 0
        )
    finally:
        processor.close()
        db.close()


def test_incremental_audit_edit_skips_columns_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        loads = {"columns": 0, "id_index": 0}

        def tracking_columns(_self: ProjectDB, _model_ids: list[int]) -> object:
            loads["columns"] += 1
            raise AssertionError("get_columns_snapshot_for_models should not run")

        def tracking_id_index(_self: ProjectDB) -> object:
            loads["id_index"] += 1
            raise AssertionError("get_columns_id_index should not run")

        monkeypatch.setattr(ProjectDB, "get_columns_snapshot_for_models", tracking_columns)
        monkeypatch.setattr(ProjectDB, "get_columns_id_index", tracking_id_index)
        audit = root / "audits" / "not_null_customer_id.sql"
        audit.write_text(audit.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        time.sleep(0.01)
        processor.process()
        assert loads == {"columns": 0, "id_index": 0}
    finally:
        processor.close()
        db.close()


def test_incremental_model_edit_skips_macro_audit_signal_materialization_definition_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        calls = {"macros": 0, "audits": 0, "signals": 0, "materializations": 0}
        real_macros = ProjectDB.get_macros_snapshot
        real_audits = ProjectDB.get_audits_snapshot
        real_signals = ProjectDB.get_signals_snapshot
        real_mats = ProjectDB.get_materializations_snapshot

        def tracking_macros(self: ProjectDB) -> object:
            calls["macros"] += 1
            return real_macros(self)

        def tracking_audits(self: ProjectDB) -> object:
            calls["audits"] += 1
            return real_audits(self)

        def tracking_signals(self: ProjectDB) -> object:
            calls["signals"] += 1
            return real_signals(self)

        def tracking_mats(self: ProjectDB) -> object:
            calls["materializations"] += 1
            return real_mats(self)

        monkeypatch.setattr(ProjectDB, "get_macros_snapshot", tracking_macros)
        monkeypatch.setattr(ProjectDB, "get_audits_snapshot", tracking_audits)
        monkeypatch.setattr(ProjectDB, "get_signals_snapshot", tracking_signals)
        monkeypatch.setattr(ProjectDB, "get_materializations_snapshot", tracking_mats)
        customers = root / "models" / "customers.sql"
        _mutate_customers_query(customers)
        time.sleep(0.01)
        processor.process()
        assert processor.files_indexed == 1
        assert calls == {"macros": 0, "audits": 0, "signals": 0, "materializations": 0}
        customers_id = db.connection.execute(
            "SELECT id FROM models WHERE qualified_name = ?",
            (CUSTOMERS_FQN,),
        ).fetchone()["id"]
        assert (
            db.connection.execute(
                "SELECT COUNT(*) AS n FROM model_macros WHERE model_id = ?",
                (customers_id,),
            ).fetchone()["n"]
            > 0
        )
    finally:
        processor.close()
        db.close()


def test_incremental_materialization_edit_syncs_defs_without_model_link_rewrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        calls = {"materializations": 0, "delete_for_models": 0}
        real_mats = ProjectDB.get_materializations_snapshot
        real_delete = ProjectDB.delete_model_materializations_for_models

        def tracking_mats(self: ProjectDB) -> object:
            calls["materializations"] += 1
            return real_mats(self)

        def tracking_delete(self: ProjectDB, model_ids: list[int]) -> None:
            calls["delete_for_models"] += 1
            real_delete(self, model_ids)

        monkeypatch.setattr(ProjectDB, "get_materializations_snapshot", tracking_mats)
        monkeypatch.setattr(ProjectDB, "delete_model_materializations_for_models", tracking_delete)
        mat = root / "materializations" / "pass_through.py"
        mat.write_text(mat.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        time.sleep(0.01)
        processor.process()
        assert calls == {"materializations": 1, "delete_for_models": 0}
    finally:
        processor.close()
        db.close()


def test_incremental_audit_edit_syncs_defs_without_model_audit_rewrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        calls = {"audits": 0, "delete_for_models": 0}
        real_audits = ProjectDB.get_audits_snapshot
        real_delete = ProjectDB.delete_model_audits_for_models

        def tracking_audits(self: ProjectDB) -> object:
            calls["audits"] += 1
            return real_audits(self)

        def tracking_delete(self: ProjectDB, model_ids: list[int]) -> None:
            calls["delete_for_models"] += 1
            real_delete(self, model_ids)

        monkeypatch.setattr(ProjectDB, "get_audits_snapshot", tracking_audits)
        monkeypatch.setattr(ProjectDB, "delete_model_audits_for_models", tracking_delete)
        audit = root / "audits" / "not_null_customer_id.sql"
        audit.write_text(
            audit.read_text(encoding="utf-8") + "\n",
            encoding="utf-8",
        )
        time.sleep(0.01)
        processor.process()
        assert calls == {"audits": 1, "delete_for_models": 0}
    finally:
        processor.close()
        db.close()


def test_incremental_macro_edit_still_loads_macros_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        calls = {"macros": 0, "delete_for_models": 0}
        real_macros = ProjectDB.get_macros_snapshot
        real_delete = ProjectDB.delete_model_macros_for_models

        def tracking_macros(self: ProjectDB) -> object:
            calls["macros"] += 1
            return real_macros(self)

        def tracking_delete(self: ProjectDB, model_ids: list[int]) -> None:
            calls["delete_for_models"] += 1
            real_delete(self, model_ids)

        monkeypatch.setattr(ProjectDB, "get_macros_snapshot", tracking_macros)
        monkeypatch.setattr(ProjectDB, "delete_model_macros_for_models", tracking_delete)
        macro = root / "macros" / "cents_to_dollars.sql"
        macro.write_text(
            macro.read_text(encoding="utf-8").replace("/ 100", "/ 100.0", 1),
            encoding="utf-8",
        )
        time.sleep(0.01)
        processor.process()
        assert calls == {"macros": 1, "delete_for_models": 1}
    finally:
        processor.close()
        db.close()


def test_incremental_model_edit_refreshes_upstream_relation_counts(
    tmp_path: Path,
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        expected = db.connection.execute(
            "SELECT direct_dependents_count FROM models WHERE qualified_name = ?",
            (ORDERS_FQN,),
        ).fetchone()["direct_dependents_count"]
        db.connection.execute(
            "UPDATE models SET direct_dependents_count = 999 WHERE qualified_name = ?",
            (ORDERS_FQN,),
        )
        db.connection.commit()
        customers = root / "models" / "customers.sql"
        _mutate_customers_query(customers)
        time.sleep(0.01)
        processor.process()
        assert processor.files_indexed == 1
        assert (
            db.connection.execute(
                "SELECT direct_dependents_count FROM models WHERE qualified_name = ?",
                (ORDERS_FQN,),
            ).fetchone()["direct_dependents_count"]
            == expected
        )
    finally:
        processor.close()
        db.close()


def test_full_sync_skips_prior_query_loads_and_updates_all_relation_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    query_scopes: list[list[int]] = []
    relation_scopes: list[list[int] | None] = []
    lineage_deletes: list[list[int]] = []
    doc_deletes: list[list[str]] = []
    real_queries = ProjectDB.get_queries_snapshot_for_models
    real_relations = ProjectDB.update_model_relation_counts
    real_lineage_delete = ProjectDB.delete_column_lineage_for_models
    real_doc_delete = ProjectDB.delete_search_docs_for_models

    def tracking_queries(self: ProjectDB, model_ids: list[int]) -> object:
        query_scopes.append(list(model_ids))
        return real_queries(self, model_ids)

    def tracking_relations(self: ProjectDB, model_ids: list[int] | None) -> None:
        relation_scopes.append(model_ids)
        real_relations(self, model_ids)

    def tracking_lineage_delete(self: ProjectDB, model_ids: list[int]) -> None:
        lineage_deletes.append(list(model_ids))
        real_lineage_delete(self, model_ids)

    def tracking_doc_delete(self: ProjectDB, model_names: list[str]) -> None:
        doc_deletes.append(list(model_names))
        real_doc_delete(self, model_names)

    monkeypatch.setattr(ProjectDB, "get_queries_snapshot_for_models", tracking_queries)
    monkeypatch.setattr(ProjectDB, "update_model_relation_counts", tracking_relations)
    monkeypatch.setattr(ProjectDB, "delete_column_lineage_for_models", tracking_lineage_delete)
    monkeypatch.setattr(ProjectDB, "delete_search_docs_for_models", tracking_doc_delete)
    try:
        processor.process(full=True)
    finally:
        processor.close()
        db.close()
    assert query_scopes == []
    assert None in relation_scopes
    assert lineage_deletes == []
    assert doc_deletes == []


def test_incremental_model_edit_scopes_queries_and_wipes_search_docs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        customers_id = db.connection.execute(
            "SELECT id FROM models WHERE qualified_name = ?",
            (CUSTOMERS_FQN,),
        ).fetchone()["id"]
        query_loads: list[list[int]] = []
        doc_deletes: list[list[str]] = []
        real_queries_for_models = ProjectDB.get_queries_snapshot_for_models
        real_delete_docs = ProjectDB.delete_search_docs_for_models

        def tracking_queries(self: ProjectDB, model_ids: list[int]) -> object:
            query_loads.append(list(model_ids))
            return real_queries_for_models(self, model_ids)

        def tracking_delete_docs(self: ProjectDB, model_names: list[str]) -> None:
            doc_deletes.append(list(model_names))
            real_delete_docs(self, model_names)

        monkeypatch.setattr(ProjectDB, "get_queries_snapshot_for_models", tracking_queries)
        monkeypatch.setattr(ProjectDB, "delete_search_docs_for_models", tracking_delete_docs)
        customers = root / "models" / "customers.sql"
        _mutate_customers_query(customers)
        time.sleep(0.01)
        processor.process()
        assert processor.files_indexed == 1
        assert query_loads == [[customers_id]]
        assert doc_deletes == [[CUSTOMERS_FQN]]
        assert (
            db.connection.execute(
                "SELECT COUNT(*) AS n FROM queries WHERE model_id = ?",
                (customers_id,),
            ).fetchone()["n"]
            > 0
        )
        assert (
            db.connection.execute(
                "SELECT COUNT(*) AS n FROM search_docs WHERE model_name = ?",
                (CUSTOMERS_FQN,),
            ).fetchone()["n"]
            > 0
        )
    finally:
        processor.close()
        db.close()


def test_incremental_model_edit_rewrites_lineage_by_model_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        deleted_ids: list[list[int]] = []
        real_delete = ProjectDB.delete_column_lineage_for_models

        def tracking_delete(self: ProjectDB, model_ids: list[int]) -> None:
            deleted_ids.append(list(model_ids))
            real_delete(self, model_ids)

        monkeypatch.setattr(ProjectDB, "delete_column_lineage_for_models", tracking_delete)
        customers = root / "models" / "customers.sql"
        _mutate_customers_query(customers)
        time.sleep(0.01)
        processor.process()
        assert processor.files_indexed == 1
        customers_id = db.connection.execute(
            "SELECT id FROM models WHERE qualified_name = ?",
            (CUSTOMERS_FQN,),
        ).fetchone()["id"]
        assert deleted_ids == [[customers_id]]
        assert (
            db.connection.execute(
                "SELECT COUNT(*) AS n FROM column_lineage WHERE ref_column_model_id = ?",
                (customers_id,),
            ).fetchone()["n"]
            > 0
        )
    finally:
        processor.close()
        db.close()


def test_incremental_test_edit_scopes_tests_and_refs_to_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        test_file_id = db.connection.execute(
            "SELECT id FROM files WHERE path = ?",
            ("tests/test_orders.yaml",),
        ).fetchone()["id"]
        test_ids = [
            int(row["id"])
            for row in db.fetch("SELECT id FROM tests WHERE file_id = ?", (test_file_id,))
        ]
        file_loads: list[list[int]] = []
        ref_loads: list[list[int]] = []
        real_tests = ProjectDB.get_tests_snapshot_for_files
        real_refs = ProjectDB.get_test_references_snapshot_for_tests

        def tracking_tests(self: ProjectDB, file_ids: list[int]) -> object:
            file_loads.append(list(file_ids))
            return real_tests(self, file_ids)

        def tracking_refs(self: ProjectDB, ids: list[int]) -> object:
            ref_loads.append(list(ids))
            return real_refs(self, ids)

        monkeypatch.setattr(ProjectDB, "get_tests_snapshot_for_files", tracking_tests)
        monkeypatch.setattr(ProjectDB, "get_test_references_snapshot_for_tests", tracking_refs)
        test_file = root / "tests" / "test_orders.yaml"
        test_file.write_text(test_file.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        time.sleep(0.01)
        processor.process()
        assert file_loads == [[test_file_id]]
        assert len(ref_loads) == 1
        assert set(ref_loads[0]) == set(test_ids)
    finally:
        processor.close()
        db.close()


def test_incremental_process_skips_test_snapshots_when_tests_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        loads = {"tests": 0, "refs": 0, "spans": 0}
        real_tests = ProjectDB.get_tests_snapshot_for_files
        real_refs = ProjectDB.get_test_references_snapshot_for_tests
        real_span = parse_test_utils.test_line_span

        def tracking_tests(self: ProjectDB, file_ids: list[int]) -> object:
            loads["tests"] += 1
            return real_tests(self, file_ids)

        def tracking_refs(self: ProjectDB, test_ids: list[int]) -> object:
            loads["refs"] += 1
            return real_refs(self, test_ids)

        def tracking_span(path: Path, test_name: str) -> tuple[int, int]:
            loads["spans"] += 1
            return real_span(path, test_name)

        monkeypatch.setattr(ProjectDB, "get_tests_snapshot_for_files", tracking_tests)
        monkeypatch.setattr(ProjectDB, "get_test_references_snapshot_for_tests", tracking_refs)
        monkeypatch.setattr("src.parse.sqlmesh_parser.test_line_span", tracking_span)
        customers = root / "models" / "customers.sql"
        _mutate_customers_query(customers)
        time.sleep(0.01)
        processor.process()
        assert loads == {"tests": 0, "refs": 0, "spans": 0}
        customers.unlink()
        time.sleep(0.01)
        processor.process()
        assert loads == {"tests": 0, "refs": 0, "spans": 0}
    finally:
        processor.close()
        db.close()


def test_unchanged_model_hashes_skip_model_config_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.parse.sqlmesh_parser import SQLMeshParser

    db = ProjectDB(FIXTURE_PROJECT)
    processor = ProjectProcessor(db, FIXTURE_PROJECT)
    try:
        processor.process(full=True)
        config_calls = {"count": 0}
        real_config_lines = model_config_lines

        def tracking_config_lines(model: Model) -> tuple[int, int]:
            config_calls["count"] += 1
            return real_config_lines(model)

        monkeypatch.setattr("src.parse.sqlmesh_parser.model_config_lines", tracking_config_lines)
        parser = processor.parser
        assert isinstance(parser, SQLMeshParser)
        models_snapshot = db.get_models_snapshot()
        files_snapshot = processor.files_snapshot
        config_calls["count"] = 0
        for model in parser.context.models.values():
            need_extract = parser._sync_model(model, files_snapshot, models_snapshot)
            assert need_extract is False
        assert config_calls["count"] == 0
    finally:
        processor.close()
        db.close()


def test_read_model_file_cache_clears_between_process_passes(tmp_path: Path) -> None:
    path = tmp_path / "model.sql"
    path.write_text("first\n", encoding="utf-8")
    clear_model_file_cache()
    assert read_model_file(str(path)) == "first\n"
    path.write_text("second\n", encoding="utf-8")
    assert read_model_file(str(path)) == "first\n"
    clear_model_file_cache()
    assert read_model_file(str(path)) == "second\n"


def test_incremental_macro_edit_extracts_dependent_models_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        config_paths: list[str] = []
        real_config_lines = model_utils.model_config_lines

        def tracking_config_lines(model: Model) -> tuple[int, int]:
            config_paths.append(str(model._path))
            return real_config_lines(model)

        monkeypatch.setattr(model_utils, "model_config_lines", tracking_config_lines)
        monkeypatch.setattr(
            "src.parse.sqlmesh_parser.model_config_lines",
            tracking_config_lines,
        )
        macro = root / "macros" / "cents_to_dollars.sql"
        text = macro.read_text(encoding="utf-8")
        macro.write_text(
            text.replace("/ 100", "/ 100.0", 1)
            if "/ 100.0" not in text
            else text.replace("/ 100.0", "/ 100", 1),
            encoding="utf-8",
        )
        time.sleep(0.01)
        config_paths.clear()
        processor.process()
        assert processor.files_indexed == 1
        customers = root / "models" / "customers.sql"
        assert config_paths == [str(customers)]
    finally:
        processor.close()
        db.close()


def test_processor_clears_file_cache_each_process(tmp_path: Path) -> None:
    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        customers = root / "models" / "customers.sql"
        first = read_model_file(str(customers))
        customers.write_text(first + "\n-- cache clear\n", encoding="utf-8")
        time.sleep(0.01)
        processor.process()
        assert "-- cache clear" in read_model_file(str(customers))
    finally:
        processor.close()
        db.close()


def test_incremental_metadata_edit_skips_column_extract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlmesh.core.model import Model

    from src.parse.column_lineage import ModelExtractBundle, extract_model_bundle

    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        customers_id = db.connection.execute(
            "SELECT id, data_hash, metadata_hash, description FROM models WHERE qualified_name = ?",
            (CUSTOMERS_FQN,),
        ).fetchone()
        prior_lineage = db.connection.execute(
            "SELECT COUNT(*) AS n FROM column_lineage WHERE ref_column_model_id = ?",
            (customers_id["id"],),
        ).fetchone()["n"]
        prior_columns = db.connection.execute(
            "SELECT COUNT(*) AS n FROM columns WHERE model_id = ?",
            (customers_id["id"],),
        ).fetchone()["n"]
        prior_audits = {
            str(item["audit_name"])
            for item in db.fetch(
                "SELECT audit_name FROM model_audits WHERE model_id = ?",
                (customers_id["id"],),
            )
        }
        prior_signals = {
            str(item["signal_name"])
            for item in db.fetch(
                "SELECT signal_name FROM model_signals WHERE model_id = ?",
                (customers_id["id"],),
            )
        }
        bundle_calls = {"count": 0}
        id_index_loads = {"count": 0}
        column_loads = {"count": 0}
        query_loads = {"count": 0}
        lineage_deletes: list[list[int]] = []
        real_bundle = extract_model_bundle
        real_id_index = ProjectDB.get_columns_id_index
        real_columns = ProjectDB.get_columns_snapshot_for_models
        real_queries = ProjectDB.get_queries_snapshot_for_models
        real_delete = ProjectDB.delete_column_lineage_for_models

        def tracking_bundle(model: Model) -> ModelExtractBundle:
            bundle_calls["count"] += 1
            return real_bundle(model)

        def tracking_id_index(self: ProjectDB) -> object:
            id_index_loads["count"] += 1
            return real_id_index(self)

        def tracking_columns(self: ProjectDB, model_ids: list[int]) -> object:
            column_loads["count"] += 1
            return real_columns(self, model_ids)

        def tracking_queries(self: ProjectDB, model_ids: list[int]) -> object:
            query_loads["count"] += 1
            return real_queries(self, model_ids)

        def tracking_delete(self: ProjectDB, model_ids: list[int]) -> None:
            lineage_deletes.append(list(model_ids))
            real_delete(self, model_ids)

        monkeypatch.setattr("src.parse.sqlmesh_parser.extract_model_bundle", tracking_bundle)
        monkeypatch.setattr(ProjectDB, "get_columns_id_index", tracking_id_index)
        monkeypatch.setattr(ProjectDB, "get_columns_snapshot_for_models", tracking_columns)
        monkeypatch.setattr(ProjectDB, "get_queries_snapshot_for_models", tracking_queries)
        monkeypatch.setattr(ProjectDB, "delete_column_lineage_for_models", tracking_delete)
        customers = root / "models" / "customers.sql"
        text = customers.read_text(encoding="utf-8")
        customers.write_text(
            text.replace(
                "description 'Customer grain with order amounts'",
                "description 'Customer grain updated'",
                1,
            ),
            encoding="utf-8",
        )
        time.sleep(0.01)
        processor.process()
        row = db.connection.execute(
            "SELECT data_hash, metadata_hash, description FROM models WHERE id = ?",
            (customers_id["id"],),
        ).fetchone()
        audits = {
            str(item["audit_name"])
            for item in db.fetch(
                "SELECT audit_name FROM model_audits WHERE model_id = ?",
                (customers_id["id"],),
            )
        }
        assert processor.files_indexed == 1
        assert bundle_calls["count"] == 0
        assert id_index_loads["count"] == 0
        assert column_loads["count"] == 0
        assert query_loads["count"] == 0
        assert lineage_deletes == []
        assert row["description"] == "Customer grain updated"
        assert row["data_hash"] == customers_id["data_hash"]
        assert row["metadata_hash"] != customers_id["metadata_hash"]
        assert (
            db.connection.execute(
                "SELECT COUNT(*) AS n FROM column_lineage WHERE ref_column_model_id = ?",
                (customers_id["id"],),
            ).fetchone()["n"]
            == prior_lineage
        )
        assert (
            db.connection.execute(
                "SELECT COUNT(*) AS n FROM columns WHERE model_id = ?",
                (customers_id["id"],),
            ).fetchone()["n"]
            == prior_columns
        )
        signals = {
            str(item["signal_name"])
            for item in db.fetch(
                "SELECT signal_name FROM model_signals WHERE model_id = ?",
                (customers_id["id"],),
            )
        }
        assert audits == prior_audits
        assert audits == {"not_null_customer_id"}
        assert signals == prior_signals
        assert signals == {"always_ready"}
    finally:
        processor.close()
        db.close()


def test_incremental_metadata_audit_edit_updates_unique_without_column_extract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlmesh.core.model import Model

    from src.parse.column_lineage import ModelExtractBundle, extract_model_bundle

    root = tmp_path / "sushi"
    shutil.copytree(FIXTURE_PROJECT, root)
    db = ProjectDB(root)
    processor = ProjectProcessor(db, root)
    try:
        processor.process(full=True)
        customers_id = db.connection.execute(
            "SELECT id, data_hash FROM models WHERE qualified_name = ?",
            (CUSTOMERS_FQN,),
        ).fetchone()
        unique_column = db.connection.execute(
            """
            SELECT id FROM columns
            WHERE model_id = ? AND name = 'customer_id' AND unique_constraint = 1
            """,
            (customers_id["id"],),
        ).fetchone()
        prior_lineage = db.connection.execute(
            "SELECT COUNT(*) AS n FROM column_lineage WHERE ref_column_model_id = ?",
            (customers_id["id"],),
        ).fetchone()["n"]
        bundle_calls = {"count": 0}
        real_bundle = extract_model_bundle

        def tracking_bundle(model: Model) -> ModelExtractBundle:
            bundle_calls["count"] += 1
            return real_bundle(model)

        monkeypatch.setattr("src.parse.sqlmesh_parser.extract_model_bundle", tracking_bundle)
        customers = root / "models" / "customers.sql"
        text = customers.read_text(encoding="utf-8")
        customers.write_text(
            text.replace("    unique_values(columns := (customer_id)),\n", "", 1),
            encoding="utf-8",
        )
        time.sleep(0.01)
        processor.process()
        row = db.connection.execute(
            """
            SELECT models.data_hash, columns.unique_constraint
            FROM models
            INNER JOIN columns ON columns.model_id = models.id
            WHERE columns.id = ?
            """,
            (unique_column["id"],),
        ).fetchone()
        audits = {
            str(item["audit_name"])
            for item in db.fetch(
                "SELECT audit_name FROM model_audits WHERE model_id = ?",
                (customers_id["id"],),
            )
        }
        assert bundle_calls["count"] == 0
        assert row["data_hash"] == customers_id["data_hash"]
        assert row["unique_constraint"] == 0
        assert "unique_values" not in audits
        assert "not_null_customer_id" in audits
        assert (
            db.connection.execute(
                "SELECT COUNT(*) AS n FROM column_lineage WHERE ref_column_model_id = ?",
                (customers_id["id"],),
            ).fetchone()["n"]
            == prior_lineage
        )
    finally:
        processor.close()
        db.close()
