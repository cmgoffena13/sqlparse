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
    ModelAuditSnapshot,
    ModelMacroSnapshot,
    ModelMaterializationSnapshot,
    ModelSignalSnapshot,
    ModelSnapshot,
    ProjectDB,
    ProjectGatewaySnapshot,
    ProjectSnapshot,
    QuerySnapshot,
    SearchDocSnapshot,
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
        self._config_roots = [
            (Path(config_path).resolve(), config.project or Path(config_path).name)
            for config_path, config in self.context.configs.items()
        ]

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
        sync_tests: bool = True,
        sync_macros: bool = True,
        sync_audits: bool = True,
        sync_signals: bool = True,
    ) -> int:
        projects_snapshot = self.db.get_projects_snapshot()
        gateways_snapshot = self.db.get_project_gateways_snapshot()
        self._sync_projects(projects_snapshot, gateways_snapshot)

        macros_snapshot: dict[str, MacroSnapshot] = {}
        model_macros_snapshot: dict[str, ModelMacroSnapshot] = {}
        known_macros: set[str]
        if sync_macros:
            macros_snapshot = self.db.get_macros_snapshot()
            self._sync_macros(files_snapshot, macros_snapshot)
            known_macros = set(macros_snapshot)
            model_macros_snapshot = self.db.get_model_macros_snapshot()
        else:
            known_macros = self.db.list_macro_names()

        audits_snapshot: dict[str, AuditSnapshot] = {}
        model_audits_snapshot: dict[str, ModelAuditSnapshot] = {}
        known_audits: set[str]
        if sync_audits:
            audits_snapshot = self.db.get_audits_snapshot()
            self._sync_audits(files_snapshot, audits_snapshot)
            known_audits = set(audits_snapshot)
            model_audits_snapshot = self.db.get_model_audits_snapshot()
        else:
            known_audits = self.db.list_audit_names()

        signals_snapshot: dict[str, SignalSnapshot] = {}
        model_signals_snapshot: dict[str, ModelSignalSnapshot] = {}
        known_signals: set[str]
        if sync_signals:
            signals_snapshot = self.db.get_signals_snapshot()
            self._sync_signals(files_snapshot, signals_snapshot)
            known_signals = set(signals_snapshot)
            model_signals_snapshot = self.db.get_model_signals_snapshot()
        else:
            known_signals = self.db.list_signal_names()

        materializations_snapshot = self.db.get_materializations_snapshot()
        self._sync_materializations(files_snapshot, materializations_snapshot)

        models_snapshot = self.db.get_models_snapshot()
        model_materializations_snapshot = self.db.get_model_materializations_snapshot()
        columns_snapshot = self.db.get_columns_snapshot()
        search_docs_snapshot = self.db.get_search_docs_snapshot()
        queries_snapshot = self.db.get_queries_snapshot()
        queries_by_model: dict[int, list[QuerySnapshot]] = {}
        columns_by_model: dict[int, list[ColumnSnapshot]] = {}
        docs_by_model: dict[str, list[SearchDocSnapshot]] = {}
        for prior_query in queries_snapshot.values():
            self._query_ids[prior_query["qualified_name"]] = prior_query["id"]
            queries_by_model.setdefault(prior_query["model_id"], []).append(prior_query)
        for prior_column in columns_snapshot.values():
            columns_by_model.setdefault(prior_column["model_id"], []).append(prior_column)
        for prior_doc in search_docs_snapshot.values():
            docs_by_model.setdefault(prior_doc["model_name"], []).append(prior_doc)
        model_macros_by_model: dict[int, list[ModelMacroSnapshot]] = {}
        for prior_macro in model_macros_snapshot.values():
            model_macros_by_model.setdefault(prior_macro["model_id"], []).append(prior_macro)
        extract_models: list[Model] = []
        extract_names: set[str] = set()
        for model in self.context.models.values():
            need_extract = self._sync_model(model, files_snapshot, models_snapshot)
            if sync_audits:
                self._sync_model_audits(model, models_snapshot, known_audits, model_audits_snapshot)
            if sync_signals:
                self._sync_model_signals(
                    model, models_snapshot, known_signals, model_signals_snapshot
                )
            self._sync_model_materializations(
                model,
                models_snapshot,
                materializations_snapshot,
                model_materializations_snapshot,
            )
            if need_extract:
                extract_models.append(model)
                extract_names.add(model_qualified_name(model))
            else:
                model_key = model_qualified_name(model)
                model_id = models_snapshot[model_key]["id"]
                self._retain_model_extracts(
                    queries_by_model.get(model_id, []),
                    columns_by_model.get(model_id, []),
                    docs_by_model.get(model_key, []),
                )

        bundles = (
            self._extract_models(extract_models, show_progress=show_progress)
            if extract_models
            else {}
        )
        lineage_refs: dict[str, list[ExtractedColumnReference]] = {}
        for model in extract_models:
            bundle = bundles[model_qualified_name(model)]
            lineage_refs[model_qualified_name(model)] = bundle.references
            self._sync_queries(
                model, files_snapshot, models_snapshot, queries_snapshot, bundle.queries
            )
            self._sync_columns(
                model,
                files_snapshot,
                models_snapshot,
                columns_snapshot,
                search_docs_snapshot,
                bundle.columns,
            )

        link_model_ids = [
            models_snapshot[model_qualified_name(model)]["id"] for model in extract_models
        ]
        link_model_ids.extend(row["id"] for row in models_snapshot.values() if not row["seen"])

        if sync_macros:
            for model in self.context.models.values():
                model_key = model_qualified_name(model)
                model_id = models_snapshot[model_key]["id"]
                query_spans = self._model_query_spans(
                    bundles.get(model_key), queries_by_model.get(model_id, [])
                )
                self._sync_model_macros(
                    model,
                    models_snapshot,
                    known_macros,
                    model_macros_snapshot,
                    query_spans,
                    rescan=model_key in extract_names,
                    retained=model_macros_by_model.get(model_id, []),
                )
            self.db.delete_model_macros(model_macros_snapshot)
            self.db.delete_macros(macros_snapshot)
        else:
            if link_model_ids:
                self.db.delete_model_macros_for_models(link_model_ids)
            rewritten_macros: dict[str, ModelMacroSnapshot] = {}
            for model in extract_models:
                model_key = model_qualified_name(model)
                model_id = models_snapshot[model_key]["id"]
                query_spans = self._model_query_spans(
                    bundles.get(model_key), queries_by_model.get(model_id, [])
                )
                self._sync_model_macros(
                    model,
                    models_snapshot,
                    known_macros,
                    rewritten_macros,
                    query_spans,
                    rescan=True,
                    retained=[],
                )

        if sync_audits:
            self.db.delete_model_audits(model_audits_snapshot)
            self.db.delete_audits(audits_snapshot)
        else:
            if link_model_ids:
                self.db.delete_model_audits_for_models(link_model_ids)
            rewritten_audits: dict[str, ModelAuditSnapshot] = {}
            for model in extract_models:
                self._sync_model_audits(model, models_snapshot, known_audits, rewritten_audits)

        if sync_signals:
            self.db.delete_model_signals(model_signals_snapshot)
            self.db.delete_signals(signals_snapshot)
        else:
            if link_model_ids:
                self.db.delete_model_signals_for_models(link_model_ids)
            rewritten_signals: dict[str, ModelSignalSnapshot] = {}
            for model in extract_models:
                self._sync_model_signals(model, models_snapshot, known_signals, rewritten_signals)

        self.db.delete_model_materializations(model_materializations_snapshot)
        self.db.delete_materializations(materializations_snapshot)

        tests_snapshot = self.db.get_tests_snapshot()
        test_references_snapshot = self.db.get_test_references_snapshot()
        self._sync_tests(
            files_snapshot,
            models_snapshot,
            columns_snapshot,
            tests_snapshot,
            test_references_snapshot,
            rescan=sync_tests,
        )

        self.db.delete_test_references(test_references_snapshot)
        self.db.delete_tests(tests_snapshot)

        stale_lineage_model_ids = [
            models_snapshot[model_qualified_name(model)]["id"] for model in extract_models
        ]
        stale_lineage_model_ids.extend(
            row["id"] for row in models_snapshot.values() if not row["seen"]
        )
        if stale_lineage_model_ids:
            self.db.delete_column_lineage_for_models(stale_lineage_model_ids)
        column_lineage_snapshot: dict[str, ColumnLineageSnapshot] = {}
        column_name_index = build_column_name_index(columns_snapshot)
        model_name_to_id = {
            model_qualified_name(synced): models_snapshot[model_qualified_name(synced)]["id"]
            for synced in self.context.models.values()
            if model_qualified_name(synced) in models_snapshot
        }
        for model in extract_models:
            self._sync_column_lineage(
                model,
                models_snapshot,
                columns_snapshot,
                column_lineage_snapshot,
                lineage_refs[model_qualified_name(model)],
                column_name_index,
                model_name_to_id,
            )

        self.db.delete_search_docs(search_docs_snapshot)
        self.db.delete_columns(columns_snapshot)
        self.db.delete_queries(queries_snapshot)
        self.db.delete_models(models_snapshot)
        self.db.delete_project_gateways(gateways_snapshot)
        self.db.delete_projects(projects_snapshot)
        self._flush()
        self.db.update_model_relation_counts(
            [models_snapshot[model_qualified_name(model)]["id"] for model in extract_models]
        )
        return len(extract_models)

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
        need_extract = (
            prior is None
            or prior["data_hash"] != data_hash
            or prior["metadata_hash"] != metadata_hash
        )
        if prior is not None and not need_extract:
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
        return need_extract

    def _retain_model_extracts(
        self,
        queries: list[QuerySnapshot],
        columns: list[ColumnSnapshot],
        search_docs: list[SearchDocSnapshot],
    ) -> None:
        for prior in queries:
            prior["seen"] = True
        for prior in columns:
            prior["seen"] = True
        for prior in search_docs:
            prior["seen"] = True

    def _model_query_spans(
        self,
        bundle: ModelExtractBundle | None,
        queries: list[QuerySnapshot],
    ) -> list[tuple[str, int, int]]:
        spans: list[tuple[str, int, int]] = []
        if bundle is not None:
            for query in bundle.queries:
                if query["line_start"] is not None and query["line_end"] is not None:
                    spans.append((query["name"], query["line_start"], query["line_end"]))
        else:
            for query in queries:
                if query["line_start"] is not None and query["line_end"] is not None:
                    spans.append((query["name"], query["line_start"], query["line_end"]))
        return spans

    def _sync_model_macros(
        self,
        model: Model,
        models_snapshot: dict[str, ModelSnapshot],
        known_macros: set[str],
        model_macros_snapshot: dict[str, ModelMacroSnapshot],
        query_spans: list[tuple[str, int, int]],
        *,
        rescan: bool,
        retained: list[ModelMacroSnapshot],
    ) -> None:
        model_name = model_qualified_name(model)
        model_id = models_snapshot[model_name]["id"]
        if not rescan:
            for prior in retained:
                prior["seen"] = True
        else:
            macro_names = set(model.jinja_macros.root_macros)
            for name in model.python_env or {}:
                if name in known_macros:
                    macro_names.add(name)
            text = ""
            path = model._path
            if path is not None:
                text = read_model_file(str(path))
            linked: set[tuple[str, int]] = set()
            for macro_name in macro_names:
                for line in macro_call_lines(text, macro_name):
                    query_name = query_name_for_line(query_spans, line)
                    if query_name is not None:
                        query_id = self._query_ids[model_query_name(model_name, query_name)]
                        linked.add((macro_name, query_id))
            for macro_name, query_id in linked:
                key = f"{macro_name}:{model_id}:{query_id}"
                prior = model_macros_snapshot.get(key)
                if prior is None:
                    self._queue(
                        "model_macros",
                        {"macro_name": macro_name, "model_id": model_id, "query_id": query_id},
                    )
                    model_macros_snapshot[key] = {
                        "macro_name": macro_name,
                        "model_id": model_id,
                        "query_id": query_id,
                        "seen": True,
                    }
                    continue
                model_macros_snapshot[key] = {
                    "macro_name": macro_name,
                    "model_id": model_id,
                    "query_id": query_id,
                    "seen": True,
                }

    def _sync_model_audits(
        self,
        model: Model,
        models_snapshot: dict[str, ModelSnapshot],
        known_audits: set[str],
        model_audits_snapshot: dict[str, ModelAuditSnapshot],
    ) -> None:
        model_id = models_snapshot[model_qualified_name(model)]["id"]
        audit_names = {audit_name for audit_name, _ in model.audits}
        audit_names |= set(model.audit_definitions)
        for audit_name in audit_names:
            if audit_name not in known_audits:
                continue
            key = f"{audit_name}:{model_id}"
            prior = model_audits_snapshot.get(key)
            if prior is None:
                self._queue("model_audits", {"audit_name": audit_name, "model_id": model_id})
                model_audits_snapshot[key] = {
                    "audit_name": audit_name,
                    "model_id": model_id,
                    "seen": True,
                }
                continue
            model_audits_snapshot[key] = {
                "audit_name": audit_name,
                "model_id": model_id,
                "seen": True,
            }

    def _sync_model_signals(
        self,
        model: Model,
        models_snapshot: dict[str, ModelSnapshot],
        known_signals: set[str],
        model_signals_snapshot: dict[str, ModelSignalSnapshot],
    ) -> None:
        model_id = models_snapshot[model_qualified_name(model)]["id"]
        signal_names = {signal_name for signal_name, _ in model.signals}
        for signal_name in signal_names:
            if signal_name not in known_signals:
                continue
            key = f"{signal_name}:{model_id}"
            prior = model_signals_snapshot.get(key)
            if prior is None:
                self._queue("model_signals", {"signal_name": signal_name, "model_id": model_id})
                model_signals_snapshot[key] = {
                    "signal_name": signal_name,
                    "model_id": model_id,
                    "seen": True,
                }
                continue
            model_signals_snapshot[key] = {
                "signal_name": signal_name,
                "model_id": model_id,
                "seen": True,
            }

    def _sync_model_materializations(
        self,
        model: Model,
        models_snapshot: dict[str, ModelSnapshot],
        materializations_snapshot: dict[str, MaterializationSnapshot],
        model_materializations_snapshot: dict[str, ModelMaterializationSnapshot],
    ) -> None:
        model_id = models_snapshot[model_qualified_name(model)]["id"]
        materialization_names = (
            {model.kind.materialization.lower()} if isinstance(model.kind, CustomKind) else set()
        )
        for materialization_name in materialization_names:
            if materialization_name not in materializations_snapshot:
                continue
            key = f"{materialization_name}:{model_id}"
            prior = model_materializations_snapshot.get(key)
            if prior is None:
                self._queue(
                    "model_materializations",
                    {"materialization_name": materialization_name, "model_id": model_id},
                )
                model_materializations_snapshot[key] = {
                    "materialization_name": materialization_name,
                    "model_id": model_id,
                    "seen": True,
                }
                continue
            model_materializations_snapshot[key] = {
                "materialization_name": materialization_name,
                "model_id": model_id,
                "seen": True,
            }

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
        search_docs_snapshot: dict[str, SearchDocSnapshot],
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
            name = column["name"]
            column_name = column_label(from_table, name, model.dialect)
            qualified_name = column["qualified_name"]
            line_start = column["line_start"]
            line_end = column["line_end"]
            context = column["context"]
            is_select = column["is_select"]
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
            doc_prior = search_docs_snapshot.get(str(column_id))
            if doc_prior is None or doc_prior["snapshot_hash"] != doc_digest:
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
            search_docs_snapshot[str(column_id)] = {
                "id": column_id,
                "model_name": model_name,
                "snapshot_hash": doc_digest,
                "seen": True,
            }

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

    def _sync_tests(
        self,
        files_snapshot: dict[str, FileSnapshot],
        models_snapshot: dict[str, ModelSnapshot],
        columns_snapshot: dict[str, ColumnSnapshot],
        tests_snapshot: dict[str, TestSnapshot],
        test_references_snapshot: dict[str, TestReferenceSnapshot],
        *,
        rescan: bool,
    ) -> None:
        if not rescan:
            for prior in tests_snapshot.values():
                prior["seen"] = True
            for prior in test_references_snapshot.values():
                prior["seen"] = True
        else:
            self._rescan_tests(
                files_snapshot,
                models_snapshot,
                columns_snapshot,
                tests_snapshot,
                test_references_snapshot,
            )

    def _rescan_tests(
        self,
        files_snapshot: dict[str, FileSnapshot],
        models_snapshot: dict[str, ModelSnapshot],
        columns_snapshot: dict[str, ColumnSnapshot],
        tests_snapshot: dict[str, TestSnapshot],
        test_references_snapshot: dict[str, TestReferenceSnapshot],
    ) -> None:
        column_name_index = build_column_name_index(columns_snapshot)
        for metadata in self.context._model_test_metadata:
            path = Path(str(metadata.path))
            file_id = self._file_id(path, files_snapshot)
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

    def _file_id(self, path: Path, files_snapshot: dict[str, FileSnapshot]) -> int:
        relative = path.resolve().relative_to(self.root).as_posix()
        return files_snapshot[relative]["id"]
