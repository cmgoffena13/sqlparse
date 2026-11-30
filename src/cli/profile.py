import sys
import time
from collections.abc import Callable, Sized
from pathlib import Path
from typing import cast

from src.db import ProjectDB
from src.utils import get_version, is_compiled


def _wrap_accumulate(
    target: object,
    name: str,
    label: str,
    totals: dict[str, float],
    counts: dict[str, int],
) -> tuple[object, str, Callable[..., object]]:
    original: Callable[..., object] = getattr(target, name)

    def wrapped(*args: object, **kwargs: object) -> object:
        started = time.perf_counter()
        result = original(*args, **kwargs)
        totals[label] = totals.get(label, 0.0) + (time.perf_counter() - started)
        counts[label] = counts.get(label, 0) + 1
        return result

    setattr(target, name, wrapped)
    return target, name, original


def _add_work(work: dict[str, int], key: str, amount: int) -> None:
    work[key] = work.get(key, 0) + amount


def _wrap_work_result_len(
    target: object,
    name: str,
    label: str,
    totals: dict[str, float],
    counts: dict[str, int],
    work: dict[str, int],
    work_key: str,
) -> tuple[object, str, Callable[..., object]]:
    original: Callable[..., object] = getattr(target, name)

    def wrapped(*args: object, **kwargs: object) -> object:
        started = time.perf_counter()
        result = original(*args, **kwargs)
        totals[label] = totals.get(label, 0.0) + (time.perf_counter() - started)
        counts[label] = counts.get(label, 0) + 1
        _add_work(work, work_key, len(cast(Sized, result)))
        return result

    setattr(target, name, wrapped)
    return target, name, original


def _wrap_work_arg_and_result_len(
    target: object,
    name: str,
    label: str,
    totals: dict[str, float],
    counts: dict[str, int],
    work: dict[str, int],
    *,
    arg_index: int,
    arg_work_key: str,
    result_work_key: str,
) -> tuple[object, str, Callable[..., object]]:
    original: Callable[..., object] = getattr(target, name)

    def wrapped(*args: object, **kwargs: object) -> object:
        started = time.perf_counter()
        scope = args[arg_index]
        if scope is None:
            _add_work(work, f"{arg_work_key}_all", 1)
        else:
            _add_work(work, arg_work_key, len(cast(Sized, scope)))
        result = original(*args, **kwargs)
        totals[label] = totals.get(label, 0.0) + (time.perf_counter() - started)
        counts[label] = counts.get(label, 0) + 1
        if result is not None and hasattr(result, "__len__"):
            _add_work(work, result_work_key, len(cast(Sized, result)))
        return result

    setattr(target, name, wrapped)
    return target, name, original


def _wrap_work_arg_len(
    target: object,
    name: str,
    label: str,
    totals: dict[str, float],
    counts: dict[str, int],
    work: dict[str, int],
    *,
    arg_index: int,
    arg_work_key: str,
) -> tuple[object, str, Callable[..., object]]:
    original: Callable[..., object] = getattr(target, name)

    def wrapped(*args: object, **kwargs: object) -> object:
        started = time.perf_counter()
        scope = args[arg_index]
        if scope is None:
            _add_work(work, f"{arg_work_key}_all", 1)
        else:
            _add_work(work, arg_work_key, len(cast(Sized, scope)))
        result = original(*args, **kwargs)
        totals[label] = totals.get(label, 0.0) + (time.perf_counter() - started)
        counts[label] = counts.get(label, 0) + 1
        return result

    setattr(target, name, wrapped)
    return target, name, original


def _index_totals(db: ProjectDB) -> dict[str, int]:
    tables = (
        "projects",
        "models",
        "queries",
        "columns",
        "column_lineage",
        "macros",
        "model_macros",
        "audits",
        "model_audits",
        "signals",
        "model_signals",
        "materializations",
        "model_materializations",
        "tests",
        "test_references",
        "search_docs",
        "files",
    )
    totals: dict[str, int] = {}
    for table in tables:
        totals[table] = int(db.fetch(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"])  # noqa: S608
    return totals


def format_profile_report(
    root: Path,
    wall_s: float,
    totals: dict[str, float],
    counts: dict[str, int],
    *,
    incremental: bool = False,
    work: dict[str, int] | None = None,
    index: dict[str, int] | None = None,
) -> str:
    lines = [
        f"sqlparse profile  version={get_version()}  compiled={is_compiled()}",
        f"Root: {root}",
        f"Mode: {'incremental' if incremental else 'full'}",
        f"Wall time: {wall_s * 1000:.1f}ms",
        "",
        f"{'phase':<40} {'calls':>7} {'ms':>10} {'%wall':>7}",
        "-" * 68,
    ]
    ranked = sorted(totals.items(), key=lambda item: item[1], reverse=True)
    for label, seconds in ranked:
        pct = (seconds / wall_s * 100.0) if wall_s > 0 else 0.0
        lines.append(f"{label:<40} {counts.get(label, 0):>7} {seconds * 1000:>10.1f} {pct:>6.1f}%")
    lines.append("")
    lines.append("Phase times are inclusive of nested work; child phases can sum above a parent.")
    if work:
        lines.append("")
        lines.append("Work units (summed across calls):")
        lines.append(f"{'unit':<40} {'count':>7}")
        lines.append("-" * 48)
        for key, amount in sorted(work.items(), key=lambda item: (-item[1], item[0])):
            lines.append(f"{key:<40} {amount:>7}")
        extract_calls = counts.get("column_lineage.extract_model_bundle", 0)
        extract_s = totals.get("column_lineage.extract_model_bundle", 0.0)
        if extract_calls > 0:
            lines.append(
                f"{'ms_per_extract_model_bundle':<40} {extract_s * 1000 / extract_calls:>7.1f}"
            )
        sync_model_calls = counts.get("parser._sync_model", 0)
        sync_model_s = totals.get("parser._sync_model", 0.0)
        if sync_model_calls > 0:
            per_sync = sync_model_s * 1000 / sync_model_calls
            lines.append(f"{'ms_per_sync_model':<40} {per_sync:>7.1f}")
    if index:
        lines.append("")
        lines.append("Index totals (after process):")
        lines.append(f"{'table':<40} {'rows':>7}")
        lines.append("-" * 48)
        for key, amount in index.items():
            lines.append(f"{key:<40} {amount:>7}")
    lines.append("")
    return "\n".join(lines)


def run_profile(root: Path, out: Path | None, *, incremental: bool = False) -> int:
    from sqlmesh.core.context import Context

    from src.parse import column_lineage, context_update, sqlmesh_parser
    from src.processor import ProjectProcessor

    totals: dict[str, float] = {}
    counts: dict[str, int] = {}
    work: dict[str, int] = {}
    restores = [
        _wrap_accumulate(ProjectDB, "recreate_schema", "db.recreate_schema", totals, counts),
        _wrap_accumulate(ProjectDB, "bulk_insert", "db.bulk_insert", totals, counts),
        _wrap_work_result_len(
            ProjectDB,
            "get_models_snapshot",
            "db.get_models_snapshot",
            totals,
            counts,
            work,
            "models_snapshot_rows",
        ),
        _wrap_work_arg_and_result_len(
            ProjectDB,
            "get_queries_snapshot_for_models",
            "db.get_queries_snapshot",
            totals,
            counts,
            work,
            arg_index=1,
            arg_work_key="query_scope_model_ids",
            result_work_key="query_snapshot_rows",
        ),
        _wrap_work_arg_and_result_len(
            ProjectDB,
            "get_columns_snapshot_for_models",
            "db.get_columns_snapshot",
            totals,
            counts,
            work,
            arg_index=1,
            arg_work_key="column_scope_model_ids",
            result_work_key="column_snapshot_rows",
        ),
        _wrap_work_result_len(
            ProjectDB,
            "get_columns_id_index",
            "db.get_columns_id_index",
            totals,
            counts,
            work,
            "columns_id_index_rows",
        ),
        _wrap_work_arg_len(
            ProjectDB,
            "delete_model_macros_for_models",
            "db.delete_model_macros",
            totals,
            counts,
            work,
            arg_index=1,
            arg_work_key="macro_link_delete_model_ids",
        ),
        _wrap_work_arg_len(
            ProjectDB,
            "delete_model_audits_for_models",
            "db.delete_model_audits",
            totals,
            counts,
            work,
            arg_index=1,
            arg_work_key="audit_link_delete_model_ids",
        ),
        _wrap_work_arg_len(
            ProjectDB,
            "delete_model_signals_for_models",
            "db.delete_model_signals",
            totals,
            counts,
            work,
            arg_index=1,
            arg_work_key="signal_link_delete_model_ids",
        ),
        _wrap_work_arg_len(
            ProjectDB,
            "delete_model_materializations_for_models",
            "db.delete_model_materializations",
            totals,
            counts,
            work,
            arg_index=1,
            arg_work_key="materialization_link_delete_model_ids",
        ),
        _wrap_work_arg_len(
            ProjectDB,
            "delete_column_lineage_for_models",
            "db.delete_column_lineage",
            totals,
            counts,
            work,
            arg_index=1,
            arg_work_key="lineage_delete_model_ids",
        ),
        _wrap_work_arg_len(
            ProjectDB,
            "update_model_relation_counts",
            "db.update_model_relation_counts",
            totals,
            counts,
            work,
            arg_index=1,
            arg_work_key="relation_count_model_ids",
        ),
        _wrap_work_result_len(
            ProjectDB,
            "list_macro_names",
            "db.list_macro_names",
            totals,
            counts,
            work,
            "known_macro_names",
        ),
        _wrap_work_result_len(
            ProjectDB,
            "list_audit_names",
            "db.list_audit_names",
            totals,
            counts,
            work,
            "known_audit_names",
        ),
        _wrap_work_result_len(
            ProjectDB,
            "list_signal_names",
            "db.list_signal_names",
            totals,
            counts,
            work,
            "known_signal_names",
        ),
        _wrap_work_result_len(
            ProjectDB,
            "list_materialization_names",
            "db.list_materialization_names",
            totals,
            counts,
            work,
            "known_materialization_names",
        ),
        _wrap_accumulate(Context, "load", "sqlmesh.Context.load", totals, counts),
        _wrap_accumulate(ProjectProcessor, "__init__", "ProjectProcessor.__init__", totals, counts),
        _wrap_accumulate(ProjectProcessor, "process", "ProjectProcessor.process", totals, counts),
        _wrap_accumulate(
            context_update,
            "update_context",
            "context_update.update_context",
            totals,
            counts,
        ),
        _wrap_accumulate(
            context_update,
            "incremental_model_update",
            "context_update.incremental_model",
            totals,
            counts,
        ),
        _wrap_accumulate(
            context_update,
            "_update_signals",
            "context_update._update_signals",
            totals,
            counts,
        ),
        _wrap_accumulate(
            context_update,
            "_update_materializations",
            "context_update._update_materializations",
            totals,
            counts,
        ),
        _wrap_accumulate(sqlmesh_parser.SQLMeshParser, "sync", "parser.sync", totals, counts),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_prepare_macros",
            "parser._prepare_macros",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_prepare_audits",
            "parser._prepare_audits",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_prepare_signals",
            "parser._prepare_signals",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_prepare_materializations",
            "parser._prepare_materializations",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_sync_models",
            "parser._sync_models",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_load_query_column_state",
            "parser._load_query_column_state",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_sync_extract_bodies",
            "parser._sync_extract_bodies",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_rewrite_model_links",
            "parser._rewrite_model_links",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_sync_test_rows",
            "parser._sync_test_rows",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_rewrite_column_lineage",
            "parser._rewrite_column_lineage",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_finalize_sync",
            "parser._finalize_sync",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser,
            "build_column_name_index",
            "column_lineage.build_column_name_index",
            totals,
            counts,
        ),
        _wrap_accumulate(
            ProjectDB,
            "get_projects_snapshot",
            "db.get_projects_snapshot",
            totals,
            counts,
        ),
        _wrap_accumulate(
            ProjectDB,
            "get_project_gateways_snapshot",
            "db.get_project_gateways_snapshot",
            totals,
            counts,
        ),
        _wrap_accumulate(
            ProjectDB,
            "delete_search_docs_for_models",
            "db.delete_search_docs",
            totals,
            counts,
        ),
        _wrap_accumulate(
            ProjectDB,
            "lineage_neighbor_model_ids",
            "db.lineage_neighbor_model_ids",
            totals,
            counts,
        ),
        _wrap_work_arg_len(
            sqlmesh_parser.SQLMeshParser,
            "_extract_models",
            "parser._extract_models",
            totals,
            counts,
            work,
            arg_index=1,
            arg_work_key="models_extracted",
        ),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_sync_projects",
            "parser._sync_projects",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_sync_macros",
            "parser._sync_macros",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_sync_audits",
            "parser._sync_audits",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_sync_signals",
            "parser._sync_signals",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_sync_materializations",
            "parser._sync_materializations",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_sync_model",
            "parser._sync_model",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_sync_queries",
            "parser._sync_queries",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_sync_columns",
            "parser._sync_columns",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_sync_model_macros",
            "parser._sync_model_macros",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_sync_column_lineage",
            "parser._sync_column_lineage",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser.SQLMeshParser,
            "_rescan_tests",
            "parser._rescan_tests",
            totals,
            counts,
        ),
        _wrap_accumulate(sqlmesh_parser.SQLMeshParser, "_flush", "parser._flush", totals, counts),
        _wrap_accumulate(
            sqlmesh_parser,
            "extract_model_bundle",
            "column_lineage.extract_model_bundle",
            totals,
            counts,
        ),
        _wrap_accumulate(
            sqlmesh_parser,
            "model_config_lines",
            "model_utils.model_config_lines",
            totals,
            counts,
        ),
        _wrap_accumulate(
            column_lineage,
            "prepare_model_query",
            "column_lineage.prepare_model_query",
            totals,
            counts,
        ),
        _wrap_accumulate(
            column_lineage,
            "_rendered_query_sql",
            "column_lineage._rendered_query_sql",
            totals,
            counts,
        ),
        _wrap_accumulate(
            column_lineage,
            "_qualify_query",
            "column_lineage._qualify_query",
            totals,
            counts,
        ),
        _wrap_accumulate(
            column_lineage,
            "_ast_missing_types",
            "column_lineage._ast_missing_types",
            totals,
            counts,
        ),
        _wrap_accumulate(
            column_lineage,
            "annotate_types",
            "column_lineage.annotate_types",
            totals,
            counts,
        ),
        _wrap_accumulate(
            column_lineage,
            "extract_model_queries",
            "column_lineage.extract_model_queries",
            totals,
            counts,
        ),
        _wrap_accumulate(
            column_lineage,
            "extract_model_columns",
            "column_lineage.extract_model_columns",
            totals,
            counts,
        ),
        _wrap_accumulate(
            column_lineage,
            "extract_model_column_references",
            "column_lineage.extract_model_column_references",
            totals,
            counts,
        ),
        _wrap_accumulate(
            column_lineage,
            "_emit_root_lineage_refs",
            "column_lineage._emit_root_lineage_refs",
            totals,
            counts,
        ),
        _wrap_accumulate(
            column_lineage,
            "model_query_line_spans",
            "query_spans.model_query_line_spans",
            totals,
            counts,
        ),
    ]

    db = ProjectDB(root)
    processor: ProjectProcessor | None = None
    wall_s = 0.0
    index: dict[str, int] = {}
    try:
        started = time.perf_counter()
        processor = ProjectProcessor(db, root)
        processor.process(full=not incremental)
        wall_s = time.perf_counter() - started
        index = _index_totals(db)
        _add_work(work, "context_models", len(processor.parser.context.models))
        _add_work(work, "files_indexed", processor.files_indexed)
    finally:
        if processor is not None:
            processor.close()
        db.close()
        for target, name, original in restores:
            setattr(target, name, original)

    report = format_profile_report(
        root,
        wall_s,
        totals,
        counts,
        incremental=incremental,
        work=work,
        index=index,
    )
    print(f"\n{report}", end="")
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(report, encoding="utf-8")
        print(f"Wrote report: {out}", file=sys.stderr)
    return 0
