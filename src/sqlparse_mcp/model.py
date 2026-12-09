from pathlib import Path

from src.db import ProjectDB
from src.sqlparse_mcp.format_utils import (
    bullet,
    kind_counts_label,
    line_span,
    omit_default_catalog,
    tree_glyphs,
    with_reads_models_count,
)
from src.sqlparse_mcp.model_utils import (
    ambiguous_model_path_message,
    default_catalog,
    empty_model_message,
    is_model_file_path,
    model_not_found_message,
    normalize_file_path,
    resolve_model_qualified_name,
)

_MODELS_BY_NAME_SQL = """
SELECT
    models.id,
    models.qualified_name,
    models.kind,
    models.time_column,
    models.grain,
    models.direct_dependencies_count,
    models.direct_dependents_count,
    files.path AS file_path
FROM models
INNER JOIN files
    ON files.id = models.file_id
WHERE models.qualified_name = ?
ORDER BY models.qualified_name
"""

_MODELS_BY_FILE_SQL = """
SELECT
    models.id,
    models.qualified_name,
    models.kind,
    models.time_column,
    models.grain,
    models.direct_dependencies_count,
    models.direct_dependents_count,
    files.path AS file_path
FROM models
INNER JOIN files
    ON files.id = models.file_id
WHERE files.path = ?
ORDER BY models.qualified_name
"""

_QUERIES_SQL = """
SELECT
    name,
    depth,
    line_start,
    line_end,
    select_col_count,
    select_expr_count,
    select_alias_count,
    join_statement_count,
    where_condition_count,
    group_by_col_count,
    having_condition_count,
    qualify_condition_count,
    order_by_col_count,
    models_read_count
FROM queries
WHERE model_id = ?
  AND name != '$CONFIG'
"""


def _parent_indexes(nodes: list[tuple[int, int]]) -> list[int | None]:
    parents: list[int | None] = []
    for depth, line_start in nodes:
        parent: int | None = None
        if depth > 0:
            fallback: int | None = None
            fallback_line = -1
            best_line = -1
            for earlier, (earlier_depth, earlier_line) in enumerate(nodes):
                shallower = earlier_depth == depth - 1
                if shallower and (fallback is None or earlier_line < fallback_line):
                    fallback = earlier
                    fallback_line = earlier_line
                if shallower and earlier_line <= line_start and earlier_line >= best_line:
                    best_line = earlier_line
                    parent = earlier
            if parent is None:
                parent = fallback
        parents.append(parent)
    return parents


def _query_lines(
    children: dict[int | None, list[int]],
    labels: list[str],
    spans: list[str],
    node: int,
    prefix: str,
    *,
    attached: bool,
    is_last: bool,
) -> list[str]:
    lines: list[str] = []
    kids = children.get(node, [])
    for index, child in enumerate(kids):
        lines.extend(
            _query_lines(
                children,
                labels,
                spans,
                child,
                prefix,
                attached=index > 0,
                is_last=False,
            )
        )
    connector = ""
    if kids:
        connector = tree_glyphs(True, wide=True)[0]
    elif attached:
        connector = tree_glyphs(is_last, wide=True)[0]
    lines.append(f"{spans[node]} {prefix}{connector}{labels[node]}")
    return lines


def _normalize_file_path(path: str, root: Path) -> str:
    return normalize_file_path(path, root)


_MACROS_SQL = """
SELECT DISTINCT
    model_macros.macro_name,
    files.path AS file_path,
    CASE
        WHEN queries.name = '$CONFIG' THEN queries.name
        ELSE ''
    END AS origin
FROM model_macros
INNER JOIN macros
    ON macros.name = model_macros.macro_name
INNER JOIN files
    ON files.id = macros.file_id
INNER JOIN queries
    ON queries.id = model_macros.query_id
WHERE model_macros.model_id = ?
ORDER BY files.path, model_macros.macro_name, origin
"""

_AUDITS_SQL = """
SELECT
    model_audits.audit_name,
    files.path AS file_path
FROM model_audits
INNER JOIN audits
    ON audits.name = model_audits.audit_name
INNER JOIN files
    ON files.id = audits.file_id
WHERE model_audits.model_id = ?
ORDER BY files.path, model_audits.audit_name
"""

_SIGNALS_SQL = """
SELECT
    model_signals.signal_name,
    files.path AS file_path
FROM model_signals
INNER JOIN signals
    ON signals.name = model_signals.signal_name
INNER JOIN files
    ON files.id = signals.file_id
WHERE model_signals.model_id = ?
ORDER BY files.path, model_signals.signal_name
"""

_MATERIALIZATIONS_SQL = """
SELECT
    model_materializations.materialization_name,
    files.path AS file_path
FROM model_materializations
INNER JOIN materializations
    ON materializations.name = model_materializations.materialization_name
INNER JOIN files
    ON files.id = materializations.file_id
WHERE model_materializations.model_id = ?
ORDER BY files.path, model_materializations.materialization_name
"""

_TESTS_SQL = """
SELECT
    tests.name AS test_name,
    files.path AS file_path
FROM tests
INNER JOIN files
    ON files.id = tests.file_id
WHERE tests.model_id = ?
ORDER BY files.path, tests.line_start, tests.name
"""


def _model_facts(
    kind: str,
    time_column: str | None,
    grain: str | None,
    dependents: int,
    dependencies: int,
) -> list[str]:
    lines = [f"Kind: {kind}"]
    if time_column is not None:
        lines.append(f"Time Column: {time_column}")
    if grain is not None:
        lines.append(f"Grain: {grain}")
    lines.append(f"Direct Model Dependents: {dependents}")
    lines.append(f"Direct Model Dependencies: {dependencies}")
    return lines


def _named_section(title: str, rows: list[tuple[str, str]]) -> list[str]:
    grouped: dict[str, list[str]] = {}
    for file_path, name in rows:
        grouped.setdefault(file_path, []).append(name)
    lines: list[str] = []
    if grouped:
        lines = [f"## {title}", ""]
        for file_path, names in grouped.items():
            lines.append(file_path)
            lines.extend(bullet(name) for name in names)
    return lines


def get_model(db: ProjectDB, model: str) -> str:
    key = model.strip()
    result = empty_model_message()
    if key:
        from_file = is_model_file_path(key)
        models = (
            list(db.connection.execute(_MODELS_BY_FILE_SQL, (normalize_file_path(key, db.root),)))
            if from_file
            else []
        )
        if not from_file:
            resolved = resolve_model_qualified_name(db, key)
            models = (
                list(db.connection.execute(_MODELS_BY_NAME_SQL, (resolved,)))
                if resolved is not None
                else []
            )
        if not models:
            result = model_not_found_message()
        elif len(models) > 1:
            result = ambiguous_model_path_message()
        else:
            entry = models[0]
            model_id = int(entry["id"])
            fetched = list(db.connection.execute(_QUERIES_SQL, (model_id,)))
            fetched.sort(
                key=lambda row: (
                    int(row["depth"]),
                    0 if row["line_start"] is None else int(row["line_start"]),
                    str(row["name"]),
                )
            )
            labels: list[str] = []
            span_labels: list[str] = []
            nodes: list[tuple[int, int]] = []
            for row in fetched:
                relative = str(row["name"])
                label = with_reads_models_count(
                    kind_counts_label(
                        {
                            "select": int(row["select_col_count"]),
                            "alias": int(row["select_alias_count"]),
                            "expression": int(row["select_expr_count"]),
                            "join": int(row["join_statement_count"]),
                            "where": int(row["where_condition_count"]),
                            "group": int(row["group_by_col_count"]),
                            "having": int(row["having_condition_count"]),
                            "qualify": int(row["qualify_condition_count"]),
                            "order": int(row["order_by_col_count"]),
                        },
                        always=frozenset({"select"}),
                    ),
                    int(row["models_read_count"]),
                )
                labels.append(f"{relative} ({label})")
                stored_start = row["line_start"]
                stored_end = row["line_end"]
                line_start = 0 if stored_start is None else int(stored_start)
                line_end = 0 if stored_end is None else int(stored_end)
                span = line_span(line_start, line_end) if line_end else ""
                span_labels.append(span)
                nodes.append((int(row["depth"]), line_start))
            span_width = max((len(span) for span in span_labels), default=0)
            spans = [f"{span:<{span_width}}" for span in span_labels]
            children: dict[int | None, list[int]] = {}
            for index, parent in enumerate(_parent_indexes(nodes)):
                children.setdefault(parent, []).append(index)
            shown = omit_default_catalog(str(entry["qualified_name"]), default_catalog(db))
            header = f"Model: {shown}" if from_file else f"File: {entry['file_path']}"
            time_column = entry["time_column"]
            grain = entry["grain"]
            facts = _model_facts(
                str(entry["kind"]),
                None if time_column is None else str(time_column),
                None if grain is None else str(grain),
                int(entry["direct_dependents_count"]),
                int(entry["direct_dependencies_count"]),
            )
            sections: list[list[str]] = [[header, *facts]]
            tree_lines: list[str] = []
            for root in children.get(None, []):
                tree_lines.extend(
                    _query_lines(
                        children,
                        labels,
                        spans,
                        root,
                        "",
                        attached=False,
                        is_last=True,
                    )
                )
            sections.append(["## SQL Tree", "", *tree_lines])
            macros = [
                (
                    str(row["file_path"]),
                    (
                        f"{row['macro_name']} ($CONFIG)"
                        if row["origin"] == "$CONFIG"
                        else str(row["macro_name"])
                    ),
                )
                for row in db.connection.execute(_MACROS_SQL, (model_id,))
            ]
            audits = [
                (str(row["file_path"]), str(row["audit_name"]))
                for row in db.connection.execute(_AUDITS_SQL, (model_id,))
            ]
            signals = [
                (str(row["file_path"]), str(row["signal_name"]))
                for row in db.connection.execute(_SIGNALS_SQL, (model_id,))
            ]
            materializations = [
                (str(row["file_path"]), str(row["materialization_name"]))
                for row in db.connection.execute(_MATERIALIZATIONS_SQL, (model_id,))
            ]
            tests = [
                (str(row["file_path"]), str(row["test_name"]))
                for row in db.connection.execute(_TESTS_SQL, (model_id,))
            ]
            sections.append(_named_section("Macro Refs", macros))
            sections.append(_named_section("Audit Refs", audits))
            sections.append(_named_section("Signal Refs", signals))
            sections.append(_named_section("Materialization Refs", materializations))
            sections.append(_named_section("Test Refs", tests))
            lines: list[str] = []
            for section in sections:
                if section and lines:
                    lines.append("")
                lines.extend(section)
            result = "\n".join(lines) + "\n"
    return result
