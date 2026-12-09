import sqlite3
from pathlib import Path
from typing import cast

from sqlmesh.core.context import Context
from sqlmesh.core.model import Model, SeedModel
from sqlmesh.core.model.kind import CustomKind, ModelKindName

from src.assigner import GlobalIDAssigner
from src.cli.progress import ProgressBar
from src.db import (
    BATCH_TABLES,
    AuditSnapshot,
    ColumnLineageSnapshot,
    ColumnSnapshot,
    FileSnapshot,
    MacroSnapshot,
    MaterializationSnapshot,
    ModelSnapshot,
    ProjectDB,
    ProjectGatewaySnapshot,
    ProjectSnapshot,
    QuerySnapshot,
    SignalSnapshot,
    TestReferenceSnapshot,
    TestSnapshot,
)
from src.parse.audit_utils import (
    audit_line_span,
    not_null_column_names,
    unique_values_column_names,
)
from src.parse.column_lineage import (
    ExtractedColumn,
    ExtractedColumnReference,
    ExtractedQuery,
    ModelExtractBundle,
    _columns_named,
    _stored_qualified_name,
    build_column_name_index,
    extract_model_bundle,
    final_query_name,
    model_query_name,
)
from src.parse.macro_utils import macro_call_lines, macro_locations, query_name_for_line
from src.parse.materialization_utils import materialization_locations
from src.parse.model_utils import (
    model_config_lines,
    model_grain,
    model_is_blueprint,
    model_qualified_name,
    model_time_column,
    read_model_file,
)
from src.parse.parse_utils import project_cwd, use_project_venv
from src.parse.signal_utils import signal_locations
from src.parse.sqlmesh_utils import (
    catalog_for_connection,
    column_label,
    install_parse_only_engine_support,
)
from src.parse.test_utils import fixture_column_names, test_line_span
from src.utils import snapshot_hash

FLUSH_BATCH_SIZE = 1000


def resolve_source_models_id(
    source_qn: str, model_name_to_id: dict[str, int], default_id: int
) -> int:
    return model_name_to_id.get(source_qn.partition("/")[0], default_id)


class SQLMeshParser:
    def __init__(self, db: ProjectDB, assigner: GlobalIDAssigner, root: Path) -> None:
        self.db = db
        self.assigner = assigner
        self.root = root
        use_project_venv(self.root)
        install_parse_only_engine_support()
        with project_cwd(self.root):
            self.context = Context(paths=self.root, load=False)
            self.context.load(update_schemas=True)
        self.batches = self._new_batches()
        self._gateway_ids: dict[tuple[str, str], int] = {}
        self._project_defaults: dict[str, str] = {}
        self._query_ids: dict[str, int] = {}
        self._config_spans: dict[str, tuple[int, int]] = {}
        self._config_roots = [
            (Path(config_path).resolve(), config.project or Path(config_path).name)
            for config_path, config in self.context.configs.items()
        ]
        self._select_column_names: set[str] = set()
        self._touched_column_names: set[str] = set()

    def _new_batches(self) -> dict[str, list[dict[str, object]]]:
        return {table: [] for table in BATCH_TABLES}

    def _pending_rows(self) -> int:
        return sum(len(rows) for rows in self.batches.values())

    def _queue(self, table: str, row: dict[str, object]) -> None:
        self.batches[table].append(row)
        if self._pending_rows() >= FLUSH_BATCH_SIZE:
            self._flush()

    def _flush(self) -> None:
        self.db.bulk_insert(self.batches)
        self.batches = self._new_batches()

    def reset_index_state(self) -> None:
        self.batches = self._new_batches()
        self._gateway_ids = {}
        self._project_defaults = {}
        self._query_ids = {}
        self._config_spans = {}

    def _extract_models(
        self, models: list[Model], *, show_progress: bool = False
    ) -> dict[str, ModelExtractBundle]:
        bundles: dict[str, ModelExtractBundle] = {}
        progress = ProgressBar(
            len(models),
            label="Indexing",
            enabled=False if not show_progress else None,
        )
        progress.update(0)
        for index, model in enumerate(models, start=1):
            bundle = extract_model_bundle(model)
            bundles[bundle.model_name] = bundle
            progress.update(index)
        progress.finish()
        return bundles

    def sync(
        self,
        files_snapshot: dict[str, FileSnapshot],
        *,
        show_progress: bool = False,
        full: bool = False,
        sync_tests: bool = True,
        test_file_ids: list[int] | None = None,
        sync_macros: bool = True,
        sync_audits: bool = True,
        sync_signals: bool = True,
        sync_materializations: bool = True,
        refreshed_model_paths: set[str] | None = None,
    ) -> int:
        self._select_column_names = set()
        self._touched_column_names = set()
        projects_snapshot = self.db.get_projects_snapshot()
        gateways_snapshot = self.db.get_project_gateways_snapshot()
        self._sync_projects(projects_snapshot, gateways_snapshot)
        macros_snapshot, known_macros = self._prepare_macros(files_snapshot, sync_macros)
        audits_snapshot, known_audits = self._prepare_audits(files_snapshot, sync_audits)
        signals_snapshot, known_signals = self._prepare_signals(files_snapshot, sync_signals)
        materializations_snapshot, known_materializations = self._prepare_materializations(
            files_snapshot, sync_materializations
        )
        models_snapshot, extracted_models, metadata_models = self._sync_models(
            files_snapshot, refreshed_model_paths
        )
        extracted_ids = [
            models_snapshot[model_qualified_name(model)]["id"] for model in extracted_models
        ]
        deleted_ids = [row["id"] for row in models_snapshot.values() if not row["seen"]]
        link_model_ids = [*extracted_ids, *deleted_ids]
        doc_model_names = [
            *[model_qualified_name(model) for model in extracted_models],
            *[name for name, row in models_snapshot.items() if not row["seen"]],
        ]
        if doc_model_names and not full:
            self.db.delete_search_docs_for_models(doc_model_names)
        queries_snapshot, columns_snapshot, columns_index = self._load_query_column_state(
            full=full,
            extracted_ids=extracted_ids,
            sync_tests=sync_tests,
        )
        bundles, lineage_refs = self._sync_extract_bodies(
            extracted_models,
            files_snapshot,
            models_snapshot,
            queries_snapshot,
            columns_snapshot,
            columns_index,
            show_progress=show_progress,
        )
        self._rewrite_model_links(
            extracted_models,
            models_snapshot,
            bundles,
            [] if full else link_model_ids,
            known_macros,
            known_audits,
            known_signals,
            known_materializations,
            macros_snapshot,
            audits_snapshot,
            signals_snapshot,
            materializations_snapshot,
            files_snapshot=files_snapshot,
            queries_snapshot=queries_snapshot,
            sync_macros=sync_macros,
            sync_audits=sync_audits,
            sync_signals=sync_signals,
            sync_materializations=sync_materializations,
        )
        if metadata_models:
            self._sync_metadata_models(
                metadata_models,
                models_snapshot,
                known_audits,
                known_signals,
                known_materializations,
            )
        if sync_tests:
            self._sync_test_rows(
                files_snapshot,
                models_snapshot,
                columns_index,
                test_file_ids,
            )
        relation_count_ids = self._rewrite_column_lineage(
            extracted_models,
            models_snapshot,
            columns_index,
            lineage_refs,
            extracted_ids,
            [] if full else link_model_ids,
            full=full,
        )
        self._finalize_sync(
            projects_snapshot,
            gateways_snapshot,
            models_snapshot,
            queries_snapshot,
            columns_snapshot,
            deleted_ids,
            extracted_ids,
            relation_count_ids,
            full=full,
        )
        return len(extracted_models)

    def _prepare_macros(
        self, files_snapshot: dict[str, FileSnapshot], sync_macros: bool
    ) -> tuple[dict[str, MacroSnapshot], set[str]]:
        macros_snapshot: dict[str, MacroSnapshot] = {}
        if sync_macros:
            macros_snapshot = self.db.get_macros_snapshot()
            self._sync_macros(files_snapshot, macros_snapshot)
            known_macros = set(macros_snapshot)
        else:
            known_macros = self.db.list_macro_names()
        return macros_snapshot, known_macros

    def _prepare_audits(
        self, files_snapshot: dict[str, FileSnapshot], sync_audits: bool
    ) -> tuple[dict[str, AuditSnapshot], set[str]]:
        audits_snapshot: dict[str, AuditSnapshot] = {}
        if sync_audits:
            audits_snapshot = self.db.get_audits_snapshot()
            self._sync_audits(files_snapshot, audits_snapshot)
            known_audits = set(audits_snapshot)
        else:
            known_audits = self.db.list_audit_names()
        return audits_snapshot, known_audits

    def _prepare_signals(
        self, files_snapshot: dict[str, FileSnapshot], sync_signals: bool
    ) -> tuple[dict[str, SignalSnapshot], set[str]]:
        signals_snapshot: dict[str, SignalSnapshot] = {}
        if sync_signals:
            signals_snapshot = self.db.get_signals_snapshot()
            self._sync_signals(files_snapshot, signals_snapshot)
            known_signals = set(signals_snapshot)
        else:
            known_signals = self.db.list_signal_names()
        return signals_snapshot, known_signals

    def _prepare_materializations(
        self, files_snapshot: dict[str, FileSnapshot], sync_materializations: bool
    ) -> tuple[dict[str, MaterializationSnapshot], set[str]]:
        materializations_snapshot: dict[str, MaterializationSnapshot] = {}
        if sync_materializations:
            materializations_snapshot = self.db.get_materializations_snapshot()
            self._sync_materializations(files_snapshot, materializations_snapshot)
            known_materializations = set(materializations_snapshot)
        else:
            known_materializations = self.db.list_materialization_names()
        return materializations_snapshot, known_materializations

    def _sync_models(
        self,
        files_snapshot: dict[str, FileSnapshot],
        refreshed_paths: set[str] | None,
    ) -> tuple[dict[str, ModelSnapshot], list[Model], list[Model]]:
        models_snapshot = self.db.get_models_snapshot()
        extracted_models: list[Model] = []
        metadata_models: list[Model] = []
        pending = list(self.context.models.values())
        if refreshed_paths is not None:
            live_names = {model_qualified_name(model) for model in pending}
            pending = [
                model for model in pending if self._model_relative_path(model) in refreshed_paths
            ]
            for name, row in models_snapshot.items():
                if name in live_names:
                    row["seen"] = True
        for model in pending:
            qualified_name = model_qualified_name(model)
            prior = models_snapshot.get(qualified_name)
            metadata_only = (
                prior is not None
                and prior["data_hash"] == model.data_hash
                and prior["metadata_hash"] != model.metadata_hash
            )
            if self._sync_model(model, files_snapshot, models_snapshot):
                extracted_models.append(model)
            elif metadata_only:
                metadata_models.append(model)
        return models_snapshot, extracted_models, metadata_models

    def _load_query_column_state(
        self,
        *,
        full: bool,
        extracted_ids: list[int],
        sync_tests: bool,
    ) -> tuple[dict[str, QuerySnapshot], dict[str, ColumnSnapshot], dict[str, ColumnSnapshot]]:
        queries_snapshot: dict[str, QuerySnapshot] = {}
        columns_snapshot: dict[str, ColumnSnapshot] = {}
        columns_index: dict[str, ColumnSnapshot] = {}
        if not full and extracted_ids:
            queries_snapshot = self.db.get_queries_snapshot_for_models(extracted_ids)
            for prior_query in queries_snapshot.values():
                self._query_ids[prior_query["qualified_name"]] = prior_query["id"]
            columns_snapshot = self.db.get_columns_snapshot_for_models(extracted_ids)
            columns_index = self.db.get_columns_id_index()
        elif not full and sync_tests:
            columns_index = self.db.get_columns_id_index()
        return queries_snapshot, columns_snapshot, columns_index

    def _sync_extract_bodies(
        self,
        extracted_models: list[Model],
        files_snapshot: dict[str, FileSnapshot],
        models_snapshot: dict[str, ModelSnapshot],
        queries_snapshot: dict[str, QuerySnapshot],
        columns_snapshot: dict[str, ColumnSnapshot],
        columns_index: dict[str, ColumnSnapshot],
        *,
        show_progress: bool,
    ) -> tuple[dict[str, ModelExtractBundle], dict[str, list[ExtractedColumnReference]]]:
        bundles = (
            self._extract_models(extracted_models, show_progress=show_progress)
            if extracted_models
            else {}
        )
        lineage_refs: dict[str, list[ExtractedColumnReference]] = {}
        for model in extracted_models:
            model_key = model_qualified_name(model)
            bundle = bundles[model_key]
            lineage_refs[model_key] = bundle.references
            self._sync_queries(
                model, files_snapshot, models_snapshot, queries_snapshot, bundle.queries
            )
            self._sync_columns(
                model,
                files_snapshot,
                models_snapshot,
                columns_snapshot,
                bundle.columns,
            )
        for qualified_name, row in columns_snapshot.items():
            if row["seen"]:
                columns_index[qualified_name] = row
            else:
                columns_index.pop(qualified_name, None)
        return bundles, lineage_refs

    def _rewrite_model_links(
        self,
        extracted_models: list[Model],
        models_snapshot: dict[str, ModelSnapshot],
        bundles: dict[str, ModelExtractBundle],
        link_model_ids: list[int],
        known_macros: set[str],
        known_audits: set[str],
        known_signals: set[str],
        known_materializations: set[str],
        macros_snapshot: dict[str, MacroSnapshot],
        audits_snapshot: dict[str, AuditSnapshot],
        signals_snapshot: dict[str, SignalSnapshot],
        materializations_snapshot: dict[str, MaterializationSnapshot],
        *,
        files_snapshot: dict[str, FileSnapshot],
        queries_snapshot: dict[str, QuerySnapshot],
        sync_macros: bool,
        sync_audits: bool,
        sync_signals: bool,
        sync_materializations: bool,
    ) -> None:
        if link_model_ids:
            self.db.delete_model_macros_for_models(link_model_ids)
        for model in extracted_models:
            model_key = model_qualified_name(model)
            query_spans = self._model_query_spans(bundles[model_key])
            self._sync_model_macros(
                model,
                models_snapshot,
                known_macros,
                query_spans,
                files_snapshot,
                queries_snapshot,
            )
        if sync_macros:
            self.db.delete_macros(macros_snapshot)
        if link_model_ids:
            self.db.delete_model_audits_for_models(link_model_ids)
            self.db.delete_model_signals_for_models(link_model_ids)
            self.db.delete_model_materializations_for_models(link_model_ids)
        for model in extracted_models:
            self._sync_model_audits(model, models_snapshot, known_audits)
            self._sync_model_signals(model, models_snapshot, known_signals)
            self._sync_model_materializations(model, models_snapshot, known_materializations)
        if sync_audits:
            self.db.delete_audits(audits_snapshot)
        if sync_signals:
            self.db.delete_signals(signals_snapshot)
        if sync_materializations:
            self.db.delete_materializations(materializations_snapshot)

    def _sync_test_rows(
        self,
        files_snapshot: dict[str, FileSnapshot],
        models_snapshot: dict[str, ModelSnapshot],
        columns_index: dict[str, ColumnSnapshot],
        test_file_ids: list[int] | None,
    ) -> None:
        if test_file_ids is None:
            tests_snapshot: dict[str, TestSnapshot] = {}
            test_references_snapshot: dict[str, TestReferenceSnapshot] = {}
            file_ids = None
        else:
            tests_snapshot = self.db.get_tests_snapshot_for_files(test_file_ids)
            scoped_test_ids = [row["id"] for row in tests_snapshot.values()]
            test_references_snapshot = (
                self.db.get_test_references_snapshot_for_tests(scoped_test_ids)
                if scoped_test_ids
                else {}
            )
            file_ids = set(test_file_ids)
        self._rescan_tests(
            files_snapshot,
            models_snapshot,
            columns_index,
            tests_snapshot,
            test_references_snapshot,
            file_ids=file_ids,
        )
        self.db.delete_test_references(test_references_snapshot)
        self.db.delete_tests(tests_snapshot)

    def _indexed_select_names(self, columns_index: dict[str, ColumnSnapshot]) -> set[str]:
        names = {name for name in self._select_column_names if name in columns_index}
        pending = [name for name in columns_index if name not in self._touched_column_names]
        if pending:
            stored = self.db.get_select_column_qualified_names()
            names.update(name for name in pending if name in stored)
        return names

    def _rewrite_column_lineage(
        self,
        extracted_models: list[Model],
        models_snapshot: dict[str, ModelSnapshot],
        columns_index: dict[str, ColumnSnapshot],
        lineage_refs: dict[str, list[ExtractedColumnReference]],
        extracted_ids: list[int],
        link_model_ids: list[int],
        *,
        full: bool,
    ) -> set[int]:
        relation_count_ids = set(extracted_ids)
        if link_model_ids:
            if not full:
                relation_count_ids.update(self.db.lineage_neighbor_model_ids(link_model_ids))
            self.db.delete_column_lineage_for_models(link_model_ids)
        column_lineage_snapshot: dict[str, ColumnLineageSnapshot] = {}
        column_name_index = build_column_name_index(
            columns_index,
            self._indexed_select_names(columns_index),
        )
        model_name_to_id = {
            model_qualified_name(synced): models_snapshot[model_qualified_name(synced)]["id"]
            for synced in self.context.models.values()
            if model_qualified_name(synced) in models_snapshot
        }
        for model in extracted_models:
            self._sync_column_lineage(
                model,
                models_snapshot,
                columns_index,
                column_lineage_snapshot,
                lineage_refs[model_qualified_name(model)],
                column_name_index,
                model_name_to_id,
            )
        return relation_count_ids

    def _finalize_sync(
        self,
        projects_snapshot: dict[str, ProjectSnapshot],
        gateways_snapshot: dict[str, ProjectGatewaySnapshot],
        models_snapshot: dict[str, ModelSnapshot],
        queries_snapshot: dict[str, QuerySnapshot],
        columns_snapshot: dict[str, ColumnSnapshot],
        deleted_ids: list[int],
        extracted_ids: list[int],
        relation_count_ids: set[int],
        *,
        full: bool,
    ) -> None:
        self.db.delete_columns(columns_snapshot)
        if deleted_ids and not full:
            self.db.delete_columns_for_models(deleted_ids)
        self.db.delete_queries(queries_snapshot)
        if deleted_ids and not full:
            self.db.delete_queries_for_models(deleted_ids)
        self.db.delete_models(models_snapshot)
        self.db.delete_project_gateways(gateways_snapshot)
        self.db.delete_projects(projects_snapshot)
        self._flush()
        if full:
            self.db.update_model_relation_counts(None)
        else:
            if extracted_ids:
                relation_count_ids.update(self.db.lineage_source_model_ids(extracted_ids))
            relation_count_ids.difference_update(deleted_ids)
            self.db.update_model_relation_counts(list(relation_count_ids))

    def _sync_macros(
        self,
        files_snapshot: dict[str, FileSnapshot],
        macros_snapshot: dict[str, MacroSnapshot],
    ) -> None:
        for name, location in macro_locations(self.context).items():
            file_id = self._file_id(location["path"], files_snapshot)
            kind = location["kind"]
            line_start = location["line_start"]
            line_end = location["line_end"]
            digest = snapshot_hash([file_id, name, kind, line_start, line_end])
            prior = macros_snapshot.get(name)
            if prior is None:
                macro_id = self.assigner.reserve("macros", 1)[0]
                self._queue(
                    "macros",
                    {
                        "id": macro_id,
                        "file_id": file_id,
                        "name": name,
                        "kind": kind,
                        "line_start": line_start,
                        "line_end": line_end,
                        "snapshot_hash": digest,
                    },
                )
                macros_snapshot[name] = {"id": macro_id, "snapshot_hash": digest, "seen": True}
                continue
            macro_id = prior["id"]
            if prior["snapshot_hash"] != digest:
                self._queue(
                    "macros",
                    {
                        "id": macro_id,
                        "file_id": file_id,
                        "name": name,
                        "kind": kind,
                        "line_start": line_start,
                        "line_end": line_end,
                        "snapshot_hash": digest,
                    },
                )
            macros_snapshot[name] = {"id": macro_id, "snapshot_hash": digest, "seen": True}

    def _sync_audits(
        self,
        files_snapshot: dict[str, FileSnapshot],
        audits_snapshot: dict[str, AuditSnapshot],
    ) -> None:
        audits = {
            **dict(self.context._audits.items()),
            **dict(self.context.standalone_audits.items()),
        }
        for name, audit in audits.items():
            path = Path(str(audit._path))
            file_id = self._file_id(path, files_snapshot)
            line_start, line_end = audit_line_span(path, audit.dialect, name)
            digest = snapshot_hash([file_id, name, line_start, line_end])
            prior = audits_snapshot.get(name)
            if prior is None:
                audit_id = self.assigner.reserve("audits", 1)[0]
                self._queue(
                    "audits",
                    {
                        "id": audit_id,
                        "file_id": file_id,
                        "name": name,
                        "line_start": line_start,
                        "line_end": line_end,
                        "snapshot_hash": digest,
                    },
                )
                audits_snapshot[name] = {"id": audit_id, "snapshot_hash": digest, "seen": True}
                continue
            audit_id = prior["id"]
            if prior["snapshot_hash"] != digest:
                self._queue(
                    "audits",
                    {
                        "id": audit_id,
                        "file_id": file_id,
                        "name": name,
                        "line_start": line_start,
                        "line_end": line_end,
                        "snapshot_hash": digest,
                    },
                )
            audits_snapshot[name] = {"id": audit_id, "snapshot_hash": digest, "seen": True}

    def _sync_signals(
        self,
        files_snapshot: dict[str, FileSnapshot],
        signals_snapshot: dict[str, SignalSnapshot],
    ) -> None:
        for name, location in signal_locations(self.context).items():
            file_id = self._file_id(location["path"], files_snapshot)
            line_start = location["line_start"]
            line_end = location["line_end"]
            digest = snapshot_hash([file_id, name, line_start, line_end])
            prior = signals_snapshot.get(name)
            if prior is None:
                signal_id = self.assigner.reserve("signals", 1)[0]
                self._queue(
                    "signals",
                    {
                        "id": signal_id,
                        "file_id": file_id,
                        "name": name,
                        "line_start": line_start,
                        "line_end": line_end,
                        "snapshot_hash": digest,
                    },
                )
                signals_snapshot[name] = {"id": signal_id, "snapshot_hash": digest, "seen": True}
                continue
            signal_id = prior["id"]
            if prior["snapshot_hash"] != digest:
                self._queue(
                    "signals",
                    {
                        "id": signal_id,
                        "file_id": file_id,
                        "name": name,
                        "line_start": line_start,
                        "line_end": line_end,
                        "snapshot_hash": digest,
                    },
                )
            signals_snapshot[name] = {"id": signal_id, "snapshot_hash": digest, "seen": True}

    def _sync_materializations(
        self,
        files_snapshot: dict[str, FileSnapshot],
        materializations_snapshot: dict[str, MaterializationSnapshot],
    ) -> None:
        for name, location in materialization_locations(self.context).items():
            file_id = self._file_id(location["path"], files_snapshot)
            line_start = location["line_start"]
            line_end = location["line_end"]
            digest = snapshot_hash([file_id, name, line_start, line_end])
            prior = materializations_snapshot.get(name)
            if prior is None:
                materialization_id = self.assigner.reserve("materializations", 1)[0]
                self._queue(
                    "materializations",
                    {
                        "id": materialization_id,
                        "file_id": file_id,
                        "name": name,
                        "line_start": line_start,
                        "line_end": line_end,
                        "snapshot_hash": digest,
                    },
                )
                materializations_snapshot[name] = {
                    "id": materialization_id,
                    "snapshot_hash": digest,
                    "seen": True,
                }
                continue
            materialization_id = prior["id"]
            if prior["snapshot_hash"] != digest:
                self._queue(
                    "materializations",
                    {
                        "id": materialization_id,
                        "file_id": file_id,
                        "name": name,
                        "line_start": line_start,
                        "line_end": line_end,
                        "snapshot_hash": digest,
                    },
                )
            materializations_snapshot[name] = {
                "id": materialization_id,
                "snapshot_hash": digest,
                "seen": True,
            }

    def _sync_projects(
        self,
        projects_snapshot: dict[str, ProjectSnapshot],
        gateways_snapshot: dict[str, ProjectGatewaySnapshot],
    ) -> None:
        self._gateway_ids = {}
        self._project_defaults = {}
        for config_path, config in self.context.configs.items():
            project_name = config.project or Path(config_path).name
            default_gateway = config.default_gateway
            self._project_defaults[project_name] = default_gateway
            prior_project = projects_snapshot.get(project_name)
            if prior_project is None:
                project_id = self.assigner.reserve("projects", 1)[0]
                self._queue("projects", {"id": project_id, "name": project_name})
            else:
                project_id = prior_project["id"]
                if prior_project["name"] != project_name:
                    self._queue("projects", {"id": project_id, "name": project_name})
            projects_snapshot[project_name] = {
                "id": project_id,
                "name": project_name,
                "seen": True,
            }
            for gateway_name, gateway in config.gateways.items():
                gateway_dialect = None
                if gateway.model_defaults is not None and gateway.model_defaults.dialect:
                    gateway_dialect = gateway.model_defaults.dialect
                if gateway_dialect is None and config.model_defaults is not None:
                    gateway_dialect = config.model_defaults.dialect
                if gateway_dialect is None:
                    gateway_dialect = self.context.default_dialect
                connection = gateway.connection
                if connection is None:
                    connection = config.get_connection(gateway_name)
                catalog_name = catalog_for_connection(connection)
                is_default = gateway_name == default_gateway
                digest = snapshot_hash(
                    [project_id, gateway_name, catalog_name, gateway_dialect, is_default]
                )
                key = f"{project_id}:{gateway_name}"
                prior_gateway = gateways_snapshot.get(key)
                row = {
                    "project_id": project_id,
                    "name": gateway_name,
                    "catalog_name": catalog_name,
                    "dialect": gateway_dialect,
                    "is_default": is_default,
                    "snapshot_hash": digest,
                }
                if prior_gateway is None:
                    gateway_id = self.assigner.reserve("project_gateways", 1)[0]
                    self._queue("project_gateways", {"id": gateway_id, **row})
                else:
                    gateway_id = prior_gateway["id"]
                    if prior_gateway["snapshot_hash"] != digest:
                        self._queue("project_gateways", {"id": gateway_id, **row})
                gateways_snapshot[key] = {
                    "id": gateway_id,
                    "snapshot_hash": digest,
                    "seen": True,
                }
                self._gateway_ids[(project_name, gateway_name)] = gateway_id

    def _project_name_for_model(self, model: Model) -> str:
        project_name = model.project
        if not project_name:
            model_path = Path(str(model._path)).resolve()
            project_name = next(
                name for root, name in self._config_roots if model_path.is_relative_to(root)
            )
        return project_name

    def _sync_model(
        self,
        model: Model,
        files_snapshot: dict[str, FileSnapshot],
        models_snapshot: dict[str, ModelSnapshot],
    ) -> bool:
        qualified_name = model_qualified_name(model)
        data_hash = model.data_hash
        metadata_hash = model.metadata_hash
        prior = models_snapshot.get(qualified_name)
        data_changed = prior is None or prior["data_hash"] != data_hash
        metadata_changed = prior is None or prior["metadata_hash"] != metadata_hash
        if prior is not None and not data_changed and not metadata_changed:
            models_snapshot[qualified_name] = {
                "id": prior["id"],
                "snapshot_hash": prior["snapshot_hash"],
                "data_hash": data_hash,
                "metadata_hash": metadata_hash,
                "direct_dependencies_count": prior["direct_dependencies_count"],
                "direct_dependents_count": prior["direct_dependents_count"],
                "seen": True,
            }
        else:
            schema_name = model.schema_name
            kind = model.kind.name
            time_column = model_time_column(model)
            grain = model_grain(model)
            file_id = self._file_id(Path(str(model._path)), files_snapshot)
            seed_file_id = (
                self._file_id(cast(SeedModel, model).seed_path, files_snapshot)
                if model.kind.name == ModelKindName.SEED
                else None
            )
            project_name = self._project_name_for_model(model)
            gateway_name = model.gateway or self._project_defaults[project_name]
            gateway_id = self._gateway_ids[(project_name, gateway_name)]
            dialect = model.dialect
            config_start_line, config_end_line = model_config_lines(model)
            self._config_spans[qualified_name] = (config_start_line, config_end_line)
            description = model.description
            is_blueprint = model_is_blueprint(model)
            digest = snapshot_hash(
                [
                    file_id,
                    gateway_id,
                    dialect,
                    schema_name,
                    qualified_name,
                    kind,
                    is_blueprint,
                    time_column,
                    grain,
                    config_start_line,
                    config_end_line,
                    description,
                    seed_file_id,
                    data_hash,
                    metadata_hash,
                ]
            )
            dependencies_count = 0
            dependents_count = 0
            if prior is not None:
                dependencies_count = prior["direct_dependencies_count"]
                dependents_count = prior["direct_dependents_count"]
            row = {
                "file_id": file_id,
                "gateway_id": gateway_id,
                "dialect": dialect,
                "schema_name": schema_name,
                "qualified_name": qualified_name,
                "kind": kind,
                "is_blueprint": is_blueprint,
                "time_column": time_column,
                "grain": grain,
                "config_start_line": config_start_line,
                "config_end_line": config_end_line,
                "description": description,
                "seed_file_id": seed_file_id,
                "snapshot_hash": digest,
                "data_hash": data_hash,
                "metadata_hash": metadata_hash,
                "direct_dependencies_count": dependencies_count,
                "direct_dependents_count": dependents_count,
            }
            if prior is None:
                model_id = self.assigner.reserve("models", 1)[0]
                self._queue("models", {"id": model_id, **row})
            else:
                model_id = prior["id"]
                if prior["snapshot_hash"] != digest:
                    self._queue("models", {"id": model_id, **row})
            models_snapshot[qualified_name] = {
                "id": model_id,
                "snapshot_hash": digest,
                "data_hash": data_hash,
                "metadata_hash": metadata_hash,
                "direct_dependencies_count": dependencies_count,
                "direct_dependents_count": dependents_count,
                "seen": True,
            }
        return data_changed

    def _model_query_spans(self, bundle: ModelExtractBundle) -> list[tuple[str, int, int]]:
        spans: list[tuple[str, int, int]] = []
        for query in bundle.queries:
            if query["line_start"] is not None and query["line_end"] is not None:
                spans.append((query["name"], query["line_start"], query["line_end"]))
        return spans

    def _config_query(self, model_name: str, line_start: int, line_end: int) -> ExtractedQuery:
        name = "$CONFIG"
        return {
            "name": name,
            "query_name": model_query_name(model_name, name),
            "line_start": line_start,
            "line_end": line_end,
            "line_count": line_end - line_start + 1,
            "depth": 0,
            "select_col_count": 0,
            "select_expr_count": 0,
            "select_alias_count": 0,
            "where_condition_count": 0,
            "join_statement_count": 0,
            "group_by_col_count": 0,
            "having_condition_count": 0,
            "qualify_condition_count": 0,
            "order_by_col_count": 0,
            "rendered_sql": None,
            "models_read_count": 0,
        }

    def _sync_model_macros(
        self,
        model: Model,
        models_snapshot: dict[str, ModelSnapshot],
        known_macros: set[str],
        query_spans: list[tuple[str, int, int]],
        files_snapshot: dict[str, FileSnapshot],
        queries_snapshot: dict[str, QuerySnapshot],
    ) -> None:
        model_name = model_qualified_name(model)
        model_id = models_snapshot[model_name]["id"]
        macro_names = set(model.jinja_macros.root_macros)
        for name in model.python_env or {}:
            if name in known_macros:
                macro_names.add(name)
        text = ""
        path = model._path
        if path is not None:
            text = read_model_file(str(path))
        config_start, config_end = self._config_spans[model_name]
        linked: set[tuple[str, int]] = set()
        for macro_name in macro_names:
            for line in macro_call_lines(text, macro_name):
                query_name = query_name_for_line(query_spans, line)
                if query_name is not None:
                    query_id = self._query_ids[model_query_name(model_name, query_name)]
                    linked.add((macro_name, query_id))
        config_names: set[str] = set()
        for macro_name in known_macros:
            for line in macro_call_lines(text, macro_name):
                if config_start <= line <= config_end:
                    config_names.add(macro_name)
        if config_names:
            self._sync_queries(
                model,
                files_snapshot,
                models_snapshot,
                queries_snapshot,
                [self._config_query(model_name, config_start, config_end)],
            )
            config_query_id = self._query_ids[model_query_name(model_name, "$CONFIG")]
            for macro_name in config_names:
                linked.add((macro_name, config_query_id))
        for macro_name, query_id in linked:
            self._queue(
                "model_macros",
                {"macro_name": macro_name, "model_id": model_id, "query_id": query_id},
            )

    def _sync_metadata_models(
        self,
        models: list[Model],
        models_snapshot: dict[str, ModelSnapshot],
        known_audits: set[str],
        known_signals: set[str],
        known_materializations: set[str],
    ) -> None:
        model_ids = [models_snapshot[model_qualified_name(model)]["id"] for model in models]
        self.db.delete_model_audits_for_models(model_ids)
        self.db.delete_model_signals_for_models(model_ids)
        self.db.delete_model_materializations_for_models(model_ids)
        for model in models:
            self._sync_model_audits(model, models_snapshot, known_audits)
            self._sync_model_signals(model, models_snapshot, known_signals)
            self._sync_model_materializations(model, models_snapshot, known_materializations)
        self._sync_column_metadata(models, models_snapshot)

    def _sync_column_metadata(
        self,
        models: list[Model],
        models_snapshot: dict[str, ModelSnapshot],
    ) -> None:
        model_ids = [models_snapshot[model_qualified_name(model)]["id"] for model in models]
        grouped: dict[int, list[sqlite3.Row]] = {model_id: [] for model_id in model_ids}
        for row in self.db.get_column_rows_for_models(model_ids):
            grouped[int(row["model_id"])].append(row)
        for model in models:
            model_name = model_qualified_name(model)
            model_id = models_snapshot[model_name]["id"]
            descriptions = model.column_descriptions
            not_null_columns = not_null_column_names(model, self.context._audits)
            unique_columns = unique_values_column_names(model)
            final_query = final_query_name(model_name)
            for row in grouped[model_id]:
                name = str(row["name"])
                is_final = row["query_name"] == final_query
                description = descriptions.get(name) if is_final else None
                nullable = None if not is_final else name not in not_null_columns
                unique_constraint = None if not is_final else name in unique_columns
                stored_nullable = None if row["nullable"] is None else bool(row["nullable"])
                stored_unique = (
                    None if row["unique_constraint"] is None else bool(row["unique_constraint"])
                )
                changed = (
                    row["description"] != description
                    or stored_nullable != nullable
                    or stored_unique != unique_constraint
                )
                if changed:
                    is_select = bool(row["is_select"])
                    digest = snapshot_hash(
                        [
                            model_id,
                            row["file_id"],
                            row["query_id"],
                            row["query_name"],
                            row["from_table"],
                            row["from_table_alias"],
                            name,
                            row["column_name"],
                            row["qualified_name"],
                            row["data_type"],
                            nullable,
                            unique_constraint,
                            row["line_start"],
                            row["line_end"],
                            row["context"],
                            description,
                            is_select,
                        ]
                    )
                    self._queue(
                        "columns",
                        {
                            "id": row["id"],
                            "file_id": row["file_id"],
                            "query_id": row["query_id"],
                            "model_id": model_id,
                            "from_table": row["from_table"],
                            "from_table_alias": row["from_table_alias"],
                            "name": name,
                            "column_name": row["column_name"],
                            "qualified_name": row["qualified_name"],
                            "data_type": row["data_type"],
                            "nullable": nullable,
                            "unique_constraint": unique_constraint,
                            "line_start": row["line_start"],
                            "line_end": row["line_end"],
                            "context": row["context"],
                            "description": description,
                            "is_select": is_select,
                            "snapshot_hash": digest,
                        },
                    )

    def _sync_model_audits(
        self,
        model: Model,
        models_snapshot: dict[str, ModelSnapshot],
        known_audits: set[str],
    ) -> None:
        model_id = models_snapshot[model_qualified_name(model)]["id"]
        audit_names = {audit_name for audit_name, _ in model.audits}
        audit_names |= set(model.audit_definitions)
        for audit_name in audit_names:
            if audit_name in known_audits:
                self._queue("model_audits", {"audit_name": audit_name, "model_id": model_id})

    def _sync_model_signals(
        self,
        model: Model,
        models_snapshot: dict[str, ModelSnapshot],
        known_signals: set[str],
    ) -> None:
        model_id = models_snapshot[model_qualified_name(model)]["id"]
        for signal_name, _ in model.signals:
            if signal_name in known_signals:
                self._queue("model_signals", {"signal_name": signal_name, "model_id": model_id})

    def _sync_model_materializations(
        self,
        model: Model,
        models_snapshot: dict[str, ModelSnapshot],
        known_materializations: set[str],
    ) -> None:
        model_id = models_snapshot[model_qualified_name(model)]["id"]
        materialization_names = (
            {model.kind.materialization.lower()} if isinstance(model.kind, CustomKind) else set()
        )
        for materialization_name in materialization_names:
            if materialization_name in known_materializations:
                self._queue(
                    "model_materializations",
                    {"materialization_name": materialization_name, "model_id": model_id},
                )

    def _sync_queries(
        self,
        model: Model,
        files_snapshot: dict[str, FileSnapshot],
        models_snapshot: dict[str, ModelSnapshot],
        queries_snapshot: dict[str, QuerySnapshot],
        queries: list[ExtractedQuery],
    ) -> None:
        model_id = models_snapshot[model_qualified_name(model)]["id"]
        file_id = self._file_id(Path(str(model._path)), files_snapshot)
        for query in queries:
            name = query["name"]
            qualified_name = query["query_name"]
            line_start = query["line_start"]
            line_end = query["line_end"]
            line_count = query["line_count"]
            depth = query["depth"]
            select_col_count = query["select_col_count"]
            select_expr_count = query["select_expr_count"]
            select_alias_count = query["select_alias_count"]
            where_condition_count = query["where_condition_count"]
            join_statement_count = query["join_statement_count"]
            group_by_col_count = query["group_by_col_count"]
            having_condition_count = query["having_condition_count"]
            qualify_condition_count = query["qualify_condition_count"]
            order_by_col_count = query["order_by_col_count"]
            rendered_sql = query["rendered_sql"]
            models_read_count = query["models_read_count"]
            digest = snapshot_hash(
                [
                    model_id,
                    file_id,
                    qualified_name,
                    name,
                    line_start,
                    line_end,
                    line_count,
                    depth,
                    select_col_count,
                    select_expr_count,
                    select_alias_count,
                    where_condition_count,
                    join_statement_count,
                    group_by_col_count,
                    having_condition_count,
                    qualify_condition_count,
                    order_by_col_count,
                    rendered_sql,
                    models_read_count,
                ]
            )
            key = f"{model_id}:{name}"
            prior = queries_snapshot.get(key)
            row: dict[str, object] = {
                "model_id": model_id,
                "qualified_name": qualified_name,
                "name": name,
                "line_start": line_start,
                "line_end": line_end,
                "line_count": line_count,
                "depth": depth,
                "file_id": file_id,
                "select_col_count": select_col_count,
                "select_expr_count": select_expr_count,
                "select_alias_count": select_alias_count,
                "where_condition_count": where_condition_count,
                "join_statement_count": join_statement_count,
                "group_by_col_count": group_by_col_count,
                "having_condition_count": having_condition_count,
                "qualify_condition_count": qualify_condition_count,
                "order_by_col_count": order_by_col_count,
                "rendered_sql": rendered_sql,
                "models_read_count": models_read_count,
                "snapshot_hash": digest,
            }
            if prior is None:
                query_id = self.assigner.reserve("queries", 1)[0]
                row["id"] = query_id
                self._queue("queries", row)
            else:
                query_id = prior["id"]
                row["id"] = query_id
                if prior["snapshot_hash"] != digest:
                    self._queue("queries", row)
            queries_snapshot[key] = {
                "id": query_id,
                "model_id": model_id,
                "name": query["name"],
                "qualified_name": qualified_name,
                "line_start": line_start,
                "line_end": line_end,
                "snapshot_hash": digest,
                "seen": True,
            }
            self._query_ids[qualified_name] = query_id

    def _sync_columns(
        self,
        model: Model,
        files_snapshot: dict[str, FileSnapshot],
        models_snapshot: dict[str, ModelSnapshot],
        columns_snapshot: dict[str, ColumnSnapshot],
        columns: list[ExtractedColumn],
    ) -> None:
        model_id = models_snapshot[model_qualified_name(model)]["id"]
        model_name = model_qualified_name(model)
        file_id = self._file_id(Path(str(model._path)), files_snapshot)
        column_descriptions = model.column_descriptions
        final_query = final_query_name(model_name)
        not_null_columns = not_null_column_names(model, self.context._audits)
        unique_columns = unique_values_column_names(model)
        for column in columns:
            query_name = column["query_name"]
            from_table = column["from_table"]
            from_table_alias = column["from_table_alias"]
            name = column["name"]
            column_name = column_label(from_table, name, model.dialect)
            qualified_name = column["qualified_name"]
            line_start = column["line_start"]
            line_end = column["line_end"]
            context = column["context"]
            is_select = column["is_select"]
            self._touched_column_names.add(qualified_name)
            if is_select:
                self._select_column_names.add(qualified_name)
            else:
                self._select_column_names.discard(qualified_name)
            is_final = query_name == final_query
            description = column_descriptions.get(name) if is_final else None
            nullable = None if not is_final else name not in not_null_columns
            unique_constraint = None if not is_final else name in unique_columns
            data_type = column["data_type"]
            query_id = self._query_ids[query_name]
            digest = snapshot_hash(
                [
                    model_id,
                    file_id,
                    query_id,
                    query_name,
                    from_table,
                    from_table_alias,
                    name,
                    column_name,
                    qualified_name,
                    data_type,
                    nullable,
                    unique_constraint,
                    line_start,
                    line_end,
                    context,
                    description,
                    is_select,
                ]
            )
            prior = columns_snapshot.get(qualified_name)
            if prior is None:
                column_id = self.assigner.reserve("columns", 1)[0]
                self._queue(
                    "columns",
                    {
                        "id": column_id,
                        "file_id": file_id,
                        "query_id": query_id,
                        "model_id": model_id,
                        "from_table": from_table,
                        "from_table_alias": from_table_alias,
                        "name": name,
                        "column_name": column_name,
                        "qualified_name": qualified_name,
                        "data_type": data_type,
                        "nullable": nullable,
                        "unique_constraint": unique_constraint,
                        "line_start": line_start,
                        "line_end": line_end,
                        "context": context,
                        "description": description,
                        "is_select": is_select,
                        "snapshot_hash": digest,
                    },
                )
            else:
                column_id = prior["id"]
                if prior["snapshot_hash"] != digest:
                    self._queue(
                        "columns",
                        {
                            "id": column_id,
                            "file_id": file_id,
                            "query_id": query_id,
                            "model_id": model_id,
                            "from_table": from_table,
                            "from_table_alias": from_table_alias,
                            "name": name,
                            "column_name": column_name,
                            "qualified_name": qualified_name,
                            "data_type": data_type,
                            "nullable": nullable,
                            "unique_constraint": unique_constraint,
                            "line_start": line_start,
                            "line_end": line_end,
                            "context": context,
                            "description": description,
                            "is_select": is_select,
                            "snapshot_hash": digest,
                        },
                    )
            columns_snapshot[qualified_name] = {
                "id": column_id,
                "model_id": model_id,
                "snapshot_hash": digest,
                "seen": True,
            }
            relative = (
                query_name[len(model_name) + 1 :]
                if query_name.startswith(f"{model_name}/")
                else query_name
            )
            model_kind = model.kind.name
            doc_digest = snapshot_hash([model_name, model_kind, relative, column_name])
            self._queue(
                "search_docs",
                {
                    "id": column_id,
                    "model_name": model_name,
                    "model_kind": model_kind,
                    "query_name": relative,
                    "column_name": column_name,
                    "snapshot_hash": doc_digest,
                },
            )

    def _sync_column_lineage(
        self,
        model: Model,
        models_snapshot: dict[str, ModelSnapshot],
        columns_snapshot: dict[str, ColumnSnapshot],
        column_lineage_snapshot: dict[str, ColumnLineageSnapshot],
        references: list[ExtractedColumnReference],
        name_index: dict[str, dict[str, list[str]]],
        model_name_to_id: dict[str, int],
    ) -> None:
        model_id = models_snapshot[model_qualified_name(model)]["id"]
        for reference in references:
            ref_query_name = reference["ref_column_query_name"]
            ref_qn = _stored_qualified_name(
                ref_query_name,
                reference["ref_column_qualified_name"],
                columns_snapshot,
                name_index,
            )
            source_query_name = reference["source_query_name"]
            source_qn = _stored_qualified_name(
                source_query_name,
                reference["source_column_qualified_name"],
                columns_snapshot,
                name_index,
            )
            source_line = reference["source_line"]
            ref_line = reference["ref_line"]
            ref_kind = reference["ref_kind"]
            ref_context = reference["ref_context"]
            if source_qn not in columns_snapshot:
                continue
            ref_column_id = columns_snapshot[ref_qn]["id"]
            source_column_id = columns_snapshot[source_qn]["id"]
            source_models_id = resolve_source_models_id(source_qn, model_name_to_id, model_id)
            digest = snapshot_hash(
                [
                    ref_column_id,
                    model_id,
                    ref_query_name,
                    ref_qn,
                    source_column_id,
                    source_models_id,
                    source_query_name,
                    source_qn,
                    source_line,
                    ref_line,
                    ref_kind,
                    ref_context,
                ]
            )
            key = self.db._column_lineage_key(ref_qn, source_qn, source_line, ref_line, ref_kind)
            prior = column_lineage_snapshot.get(key)
            if prior is None:
                lineage_id = self.assigner.reserve("column_lineage", 1)[0]
                self._queue(
                    "column_lineage",
                    {
                        "id": lineage_id,
                        "ref_column_id": ref_column_id,
                        "ref_column_model_id": model_id,
                        "ref_column_query_name": ref_query_name,
                        "ref_column_qualified_name": ref_qn,
                        "source_column_id": source_column_id,
                        "source_models_id": source_models_id,
                        "source_query_name": source_query_name,
                        "source_column_qualified_name": source_qn,
                        "source_line": source_line,
                        "ref_line": ref_line,
                        "ref_kind": ref_kind,
                        "ref_context": ref_context,
                        "snapshot_hash": digest,
                    },
                )
                column_lineage_snapshot[key] = {
                    "id": lineage_id,
                    "ref_column_model_id": model_id,
                    "snapshot_hash": digest,
                    "seen": True,
                }
                continue
            lineage_id = prior["id"]
            if prior["snapshot_hash"] != digest:
                self._queue(
                    "column_lineage",
                    {
                        "id": lineage_id,
                        "ref_column_id": ref_column_id,
                        "ref_column_model_id": model_id,
                        "ref_column_query_name": ref_query_name,
                        "ref_column_qualified_name": ref_qn,
                        "source_column_id": source_column_id,
                        "source_models_id": source_models_id,
                        "source_query_name": source_query_name,
                        "source_column_qualified_name": source_qn,
                        "source_line": source_line,
                        "ref_line": ref_line,
                        "ref_kind": ref_kind,
                        "ref_context": ref_context,
                        "snapshot_hash": digest,
                    },
                )
            column_lineage_snapshot[key] = {
                "id": lineage_id,
                "ref_column_model_id": model_id,
                "snapshot_hash": digest,
                "seen": True,
            }

    def _rescan_tests(
        self,
        files_snapshot: dict[str, FileSnapshot],
        models_snapshot: dict[str, ModelSnapshot],
        columns_snapshot: dict[str, ColumnSnapshot],
        tests_snapshot: dict[str, TestSnapshot],
        test_references_snapshot: dict[str, TestReferenceSnapshot],
        *,
        file_ids: set[int] | None,
    ) -> None:
        column_name_index = build_column_name_index(
            columns_snapshot,
            self._indexed_select_names(columns_snapshot),
        )
        for metadata in self.context._model_test_metadata:
            path = Path(str(metadata.path))
            relative = path.resolve().relative_to(self.root).as_posix()
            if relative not in files_snapshot:
                continue
            file_id = files_snapshot[relative]["id"]
            if file_ids is not None and file_id not in file_ids:
                continue
            model = self.context.get_model(metadata.model_name)
            if model is None or model_qualified_name(model) not in models_snapshot:
                continue
            model_id = models_snapshot[model_qualified_name(model)]["id"]
            name = metadata.test_name
            line_start, line_end = test_line_span(path, name)
            digest = snapshot_hash([file_id, model_id, name, line_start, line_end])
            key = f"{file_id}:{name}"
            prior = tests_snapshot.get(key)
            if prior is None:
                test_id = self.assigner.reserve("tests", 1)[0]
                self._queue(
                    "tests",
                    {
                        "id": test_id,
                        "file_id": file_id,
                        "model_id": model_id,
                        "name": name,
                        "line_start": line_start,
                        "line_end": line_end,
                        "snapshot_hash": digest,
                    },
                )
            else:
                test_id = prior["id"]
                if prior["snapshot_hash"] != digest:
                    self._queue(
                        "tests",
                        {
                            "id": test_id,
                            "file_id": file_id,
                            "model_id": model_id,
                            "name": name,
                            "line_start": line_start,
                            "line_end": line_end,
                            "snapshot_hash": digest,
                        },
                    )
            tests_snapshot[key] = {"id": test_id, "snapshot_hash": digest, "seen": True}
            body = metadata.body if isinstance(metadata.body, dict) else {}
            column_qns: list[str] = []
            fixture_base = path.parent
            for input_name, values in (body.get("inputs") or {}).items():
                input_model = self.context.get_model(input_name)
                if input_model is None:
                    continue
                for column_name in fixture_column_names(
                    values,
                    dialect=input_model.dialect,
                    base_path=fixture_base,
                ):
                    column_qns.extend(
                        _columns_named(
                            final_query_name(model_qualified_name(input_model)),
                            column_name,
                            columns_snapshot,
                            column_name_index,
                        )
                    )
            outputs = body.get("outputs") or {}
            for column_name in fixture_column_names(
                outputs.get("query"),
                dialect=model.dialect,
                base_path=fixture_base,
            ):
                column_qns.extend(
                    _columns_named(
                        final_query_name(model_qualified_name(model)),
                        column_name,
                        columns_snapshot,
                        column_name_index,
                    )
                )
            for cte_name, values in (outputs.get("ctes") or {}).items():
                for column_name in fixture_column_names(
                    values,
                    dialect=model.dialect,
                    base_path=fixture_base,
                ):
                    column_qns.extend(
                        _columns_named(
                            model_query_name(model_qualified_name(model), cte_name),
                            column_name,
                            columns_snapshot,
                            column_name_index,
                        )
                    )
            for column_qn in column_qns:
                if column_qn not in columns_snapshot:
                    continue
                column_id = columns_snapshot[column_qn]["id"]
                ref_key = f"{test_id}:{column_id}"
                prior_ref = test_references_snapshot.get(ref_key)
                if prior_ref is None:
                    self._queue("test_references", {"test_id": test_id, "column_id": column_id})
                    test_references_snapshot[ref_key] = {
                        "test_id": test_id,
                        "column_id": column_id,
                        "seen": True,
                    }
                    continue
                test_references_snapshot[ref_key] = {
                    "test_id": test_id,
                    "column_id": column_id,
                    "seen": True,
                }

    def _model_relative_path(self, model: Model) -> str | None:
        model_path = model._path
        relative = None
        if model_path is not None:
            resolved = Path(str(model_path)).resolve()
            if resolved.is_relative_to(self.root):
                relative = resolved.relative_to(self.root).as_posix()
        return relative

    def _file_id(self, path: Path, files_snapshot: dict[str, FileSnapshot]) -> int:
        relative = path.resolve().relative_to(self.root).as_posix()
        return files_snapshot[relative]["id"]
