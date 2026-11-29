import sys
import time
from collections.abc import Callable
from pathlib import Path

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


def format_profile_report(
    root: Path,
    wall_s: float,
    totals: dict[str, float],
    counts: dict[str, int],
    *,
    incremental: bool = False,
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
    lines.append("")
    return "\n".join(lines)


def run_profile(root: Path, out: Path | None, *, incremental: bool = False) -> int:
    from sqlmesh.core.context import Context

    from src.db import ProjectDB
    from src.parse import column_lineage, context_update, sqlmesh_parser
    from src.processor import ProjectProcessor

    totals: dict[str, float] = {}
    counts: dict[str, int] = {}
    restores = [
        _wrap_accumulate(ProjectDB, "recreate_schema", "db.recreate_schema", totals, counts),
        _wrap_accumulate(ProjectDB, "bulk_insert", "db.bulk_insert", totals, counts),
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
            "_extract_models",
            "parser._extract_models",
            totals,
            counts,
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
    try:
        started = time.perf_counter()
        processor = ProjectProcessor(db, root)
        processor.process(full=not incremental)
        wall_s = time.perf_counter() - started
    finally:
        if processor is not None:
            processor.close()
        db.close()
        for target, name, original in restores:
            setattr(target, name, original)

    report = format_profile_report(root, wall_s, totals, counts, incremental=incremental)
    print(f"\n{report}", end="")
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(report, encoding="utf-8")
        print(f"Wrote report: {out}", file=sys.stderr)
    return 0
