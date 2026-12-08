from collections import OrderedDict
from typing import Literal

from src.db import ProjectDB
from src.parse.column_lineage import FINAL_QUERY, final_query_name, model_query_name
from src.sqlparse_mcp.format_utils import (
    from_table_reads_models,
    kind_label,
    omit_default_catalog,
    page_window,
    path_label,
    tree_glyphs,
    with_page_footer,
    with_reads_models_flag,
)
from src.sqlparse_mcp.model_relations import _load_graph
from src.sqlparse_mcp.model_utils import (
    ambiguous_model_path_message,
    default_catalog,
    empty_model_message,
    model_not_found_message,
    resolve_column_ids,
    resolve_models_for_input,
)

_PAGE_SIZE = 100
_NO_EXTERNAL_DEPENDENCIES = "External model columns have no dependencies, they are the first layer"

_DEPENDENCIES_SQL = """
SELECT
    lineage.ref_column_id,
    ref_models.qualified_name AS ref_model_name,
    ref_models.kind AS ref_model_kind,
    lineage.ref_column_query_name AS ref_query_name,
    lineage.ref_column_qualified_name AS ref_column_qualified_name,
    lineage.ref_kind,
    lineage.source_column_id,
    source_models.qualified_name AS source_model_name,
    source_models.kind AS source_model_kind,
    lineage.source_column_qualified_name AS source_column_qualified_name
FROM column_lineage AS lineage
INNER JOIN models AS ref_models
    ON ref_models.id = lineage.ref_column_model_id
INNER JOIN models AS source_models
    ON source_models.id = lineage.source_models_id
WHERE lineage.ref_column_id IN ({placeholders})
ORDER BY
    ref_model_name,
    ref_query_name,
    ref_column_qualified_name,
    lineage.ref_kind
"""

_DEPENDENTS_SQL = """
SELECT
    models.qualified_name AS model_name,
    models.kind AS model_kind,
    models.is_blueprint AS model_is_blueprint,
    lineage.ref_column_query_name AS query_name,
    lineage.ref_column_qualified_name AS ref_column_qualified_name,
    lineage.ref_kind AS ref_kind
FROM column_lineage AS lineage
INNER JOIN models
    ON models.id = lineage.ref_column_model_id
WHERE lineage.source_column_id IN ({placeholders})
ORDER BY model_name, query_name, ref_column_qualified_name, ref_kind
"""

_TEST_DEPENDENTS_SQL = """
SELECT DISTINCT
    models.qualified_name,
    files.path AS file_path,
    tests.name AS test_name,
    tests.line_start,
    tests.line_end
FROM test_references
INNER JOIN tests
    ON tests.id = test_references.test_id
INNER JOIN files
    ON files.id = tests.file_id
INNER JOIN models
    ON models.id = tests.model_id
WHERE test_references.column_id IN ({placeholders})
ORDER BY models.qualified_name, file_path, tests.line_start, test_name
"""


def _resolve_query_name(model_name: str, query_name: str | None) -> str:
    relative = (query_name or "").strip() or FINAL_QUERY
    resolved = model_query_name(model_name, relative)
    if relative == FINAL_QUERY:
        resolved = final_query_name(model_name)
    elif relative.startswith(f"{model_name}/"):
        resolved = relative
    return resolved


def _relative_query(model_name: str, query_name: str) -> str:
    relative = query_name
    if query_name.startswith(f"{model_name}/"):
        relative = query_name[len(model_name) + 1 :]
    return relative


def _column_parts_from_qn(qualified_name: str) -> tuple[str | None, str]:
    label = qualified_name.rsplit("/", 1)[-1]
    from_table: str | None = None
    name = label
    if "." in label:
        from_table, _, name = label.rpartition(".")
    return from_table, name


def _column_label(from_table: str | None, column_name: str, catalog: str | None = None) -> str:
    label = column_name
    if from_table is not None:
        shown = omit_default_catalog(from_table, catalog)
        label = f"{shown}.{column_name}"
    return label


def _use_label(kinds: list[str], *, reads_models: bool = False) -> str:
    label = with_reads_models_flag(kind_label(kinds), reads_models)
    return f" ({label})" if label else ""


def _relation_kinds(ref_kind: str, kinds: list[str]) -> list[str]:
    if ref_kind and ref_kind not in kinds:
        kinds.append(ref_kind)
    return kinds


def _relation_text(
    model_name: str,
    kind: str,
    query_name: str,
    column: str,
    ref_kinds: list[str],
    *,
    reads_models: bool = False,
    catalog: str | None = None,
) -> str:
    shown = omit_default_catalog(model_name, catalog)
    text = (
        f"{path_label(shown, _relative_query(model_name, query_name), column)}"
        f"{_use_label(ref_kinds, reads_models=reads_models)}"
    )
    if kind == "EXTERNAL":
        text = f"{text} (EXTERNAL)"
    return text


def _reference_line(
    model_name: str,
    kind: str,
    query_name: str,
    from_table: str | None,
    column_name: str,
    kinds: list[str],
    *,
    catalog: str | None,
) -> str:
    column = column_name
    reads_models = False
    if kind != "EXTERNAL":
        column = _column_label(from_table, column_name, catalog)
        reads_models = from_table_reads_models(from_table)
    return _relation_text(
        model_name,
        kind,
        query_name,
        column,
        kinds if kind != "EXTERNAL" else [],
        reads_models=reads_models,
        catalog=catalog,
    )


def _descendants(start: str, dependents: dict[str, list[str]]) -> set[str]:
    found: set[str] = set()
    pending = list(dependents.get(start, ()))
    while pending:
        name = pending.pop(0)
        if name not in found:
            found.add(name)
            pending.extend(dependents.get(name, ()))
    return found


def _included_models(
    hits: list[str], dependents: dict[str, list[str]]
) -> tuple[list[str], dict[str, list[str]]]:
    roots: list[str] = []
    for name in hits:
        nested = any(name in _descendants(other, dependents) for other in hits if other != name)
        if not nested:
            roots.append(name)
    included: list[str] = []
    pending = list(roots)
    while pending:
        name = pending.pop(0)
        if name not in included:
            included.append(name)
            pending.extend(dependents.get(name, ()))
    children = {
        name: [child for child in dependents.get(name, ()) if child in included]
        for name in included
    }
    return roots, children


def _model_block(
    name: str,
    labels: dict[str, list[str]],
    children: dict[str, list[str]],
    tests: OrderedDict[str, OrderedDict[str, list[str]]],
    seen: set[str],
    expanded: set[str],
    catalog: str | None,
) -> list[str]:
    seen.add(name)
    entries = labels.get(name) or [omit_default_catalog(name, catalog)]
    kids = [kid for kid in children.get(name, []) if kid not in seen]
    files = list(tests.get(name, {}).items())
    lines: list[str] = []
    has_nested = bool(kids) or bool(files)
    if name in expanded:
        lines = [f"{text} (shown above)" for text in entries] if has_nested else list(entries)
    else:
        expanded.add(name)
        last = len(entries) - 1
        for index, text in enumerate(entries):
            lines.append(text)
            branches: list[tuple[str, list[str]]] = []
            if index == 0:
                branches.extend(
                    (file_path, [f"• {item}" for item in names]) for file_path, names in files
                )
            if index == last:
                for kid in kids:
                    nested = _model_block(kid, labels, children, tests, seen, expanded, catalog)
                    branches.append((nested[0], nested[1:]))
            for branch_index, (head, rest) in enumerate(branches):
                connector, continuation = tree_glyphs(branch_index == len(branches) - 1, wide=True)
                lines.append(f"{connector}{head}")
                lines.extend(f"{continuation}{line}" for line in rest)
    return lines


def _format_groups(
    db: ProjectDB,
    rows: list[tuple[str, str, bool, str, str | None, str, str]],
    test_rows: list[tuple[str, str, str, int, int]],
    page: int,
) -> str:
    catalog = default_catalog(db)
    grouped: OrderedDict[tuple[str, str, str, str | None, str], list[str]] = OrderedDict()
    hit_order: list[str] = []
    for model_name, kind, _is_blueprint, query_name, from_table, column_name, ref_kind in rows:
        relative = _relative_query(model_name, query_name)
        key = (model_name, kind, relative, from_table, column_name)
        kinds = grouped.setdefault(key, [])
        if ref_kind not in kinds:
            kinds.append(ref_kind)
        if model_name not in hit_order:
            hit_order.append(model_name)
    labels: dict[str, list[str]] = {}
    for (model_name, kind, relative, from_table, column_name), kinds in grouped.items():
        text = _reference_line(
            model_name, kind, relative, from_table, column_name, kinds, catalog=catalog
        )
        labels.setdefault(model_name, []).append(text)
    _dependencies, dependents = _load_graph(db)
    roots, children = _included_models(hit_order, dependents)
    tests: OrderedDict[str, OrderedDict[str, list[str]]] = OrderedDict()
    for model_name, file_path, test_name, _line_start, _line_end in test_rows:
        files = tests.setdefault(model_name, OrderedDict())
        names = files.setdefault(file_path, [])
        if test_name not in names:
            names.append(test_name)
    result = "No relations."
    if roots:
        window = page_window(len(roots), page, _PAGE_SIZE, label="dependents")
        if isinstance(window, str):
            result = window
        else:
            start, stop, page_count = window
            lines: list[str] = []
            expanded: set[str] = set()
            for name in roots[start:stop]:
                if lines:
                    lines.append("")
                lines.extend(_model_block(name, labels, children, tests, set(), expanded, catalog))
            result = with_page_footer(
                "\n".join(lines) + "\n",
                page,
                page_count,
                stop - start,
                len(roots),
                "dependents",
            )
    return result


def _fetch_dependencies(
    db: ProjectDB, column_ids: list[int]
) -> list[tuple[int, str, str, str, str | None, str, str, int, str, str, str]]:
    placeholders = ", ".join("?" for _ in column_ids)
    rows: list[tuple[int, str, str, str, str | None, str, str, int, str, str, str]] = []
    for row in db.connection.execute(
        _DEPENDENCIES_SQL.format(placeholders=placeholders),
        column_ids,
    ):
        ref_from_table, ref_output_name = _column_parts_from_qn(
            str(row["ref_column_qualified_name"])
        )
        _, source_output_name = _column_parts_from_qn(str(row["source_column_qualified_name"]))
        rows.append(
            (
                int(row["ref_column_id"]),
                str(row["ref_model_name"]),
                str(row["ref_model_kind"]),
                str(row["ref_query_name"]),
                ref_from_table,
                ref_output_name,
                str(row["ref_kind"]),
                int(row["source_column_id"]),
                str(row["source_model_name"]),
                str(row["source_model_kind"]),
                source_output_name,
            )
        )
    return rows


def _dependency_nodes(
    db: ProjectDB,
    column_ids: list[int],
    seen: set[int],
) -> list[tuple[str, list]]:
    catalog = default_catalog(db)
    pending = list(column_ids)
    owned: dict[int, list[tuple[str, list]]] = {}
    leaf_labels: dict[int, str] = {}
    result: list[tuple[str, list]] = []
    first = True
    while pending:
        fetched = _fetch_dependencies(db, pending)
        if not first:
            referenced = {row[0] for row in fetched}
            for source_id in pending:
                if source_id not in referenced:
                    owned[source_id].append((leaf_labels[source_id], []))
        grouped: OrderedDict[tuple[int, str, str, str, str, int], tuple[list[str], bool]] = (
            OrderedDict()
        )
        sources: dict[int, tuple[str, str, str]] = {}
        for (
            ref_column_id,
            model_name,
            kind,
            query_name,
            from_table,
            name,
            ref_kind,
            source_id,
            source_model_name,
            source_model_kind,
            source_name,
        ) in fetched:
            column = name
            reads_models = False
            if kind != "EXTERNAL":
                column = _column_label(from_table, name, catalog)
                reads_models = from_table_reads_models(from_table)
            if kind == "EXTERNAL":
                ref_kind = ""
            key = (ref_column_id, model_name, kind, query_name, column, source_id)
            prior_kinds, _prior_reads = grouped.get(key, ([], False))
            grouped[key] = (_relation_kinds(ref_kind, prior_kinds), reads_models)
            sources[source_id] = (source_model_name, source_model_kind, source_name)
        level_children: dict[int, list[tuple[str, list]]] = {}
        next_ids: list[int] = []
        for (
            ref_column_id,
            model_name,
            kind,
            query_name,
            column,
            source_id,
        ), (ref_kinds, reads_models) in grouped.items():
            if source_id not in level_children and source_id not in seen:
                seen.add(source_id)
                source_model_name, source_model_kind, source_name = sources[source_id]
                if source_model_kind == "EXTERNAL":
                    level_children[source_id] = [
                        (
                            _relation_text(
                                source_model_name,
                                source_model_kind,
                                FINAL_QUERY,
                                source_name,
                                [],
                                catalog=catalog,
                            ),
                            [],
                        )
                    ]
                else:
                    level_children[source_id] = []
                    owned[source_id] = level_children[source_id]
                    leaf_labels[source_id] = _relation_text(
                        source_model_name,
                        source_model_kind,
                        FINAL_QUERY,
                        source_name,
                        [],
                        catalog=catalog,
                    )
                    next_ids.append(source_id)
            node = (
                _relation_text(
                    model_name,
                    kind,
                    query_name,
                    column,
                    ref_kinds,
                    reads_models=reads_models,
                    catalog=catalog,
                ),
                level_children.get(source_id, []),
            )
            if first:
                result.append(node)
            else:
                owned[ref_column_id].append(node)
        pending = next_ids
        first = False
    return result


def _render_dependency_nodes(
    nodes: list[tuple[str, list]], nested: bool, expanded: set[str]
) -> list[str]:
    lines: list[str] = []
    last = len(nodes) - 1
    for index, (text, children) in enumerate(nodes):
        connector, continuation = tree_glyphs(index == last, wide=True)
        shown = text
        if text in expanded:
            if children:
                shown = f"{text} (shown above)"
            if nested:
                lines.append(f"{connector}{shown}")
            else:
                if lines:
                    lines.append("")
                lines.append(shown)
        else:
            expanded.add(text)
            if nested:
                lines.append(f"{connector}{text}")
                for line in _render_dependency_nodes(children, True, expanded):
                    lines.append(f"{continuation}{line}" if line else "")
            else:
                if lines:
                    lines.append("")
                lines.append(text)
                lines.extend(_render_dependency_nodes(children, True, expanded))
    return lines


def _format_dependency_tree(db: ProjectDB, column_ids: list[int], page: int) -> str:
    nodes = _dependency_nodes(db, column_ids, set(column_ids))
    roots: list[tuple[str, list]] = []
    seen_children: set[int] = set()
    for _text, children in nodes:
        if id(children) not in seen_children:
            seen_children.add(id(children))
            roots.extend(children)
    result = "No relations."
    if roots:
        window = page_window(len(roots), page, _PAGE_SIZE, label="dependencies")
        if isinstance(window, str):
            result = window
        else:
            start, stop, page_count = window
            lines = _render_dependency_nodes(roots[start:stop], False, set())
            result = with_page_footer(
                "\n".join(lines) + "\n",
                page,
                page_count,
                stop - start,
                len(roots),
                "dependencies",
            )
    return result


def _matched_columns(
    db: ProjectDB, column_ids: list[int]
) -> tuple[list[tuple[str, list[str]]], list[int]]:
    places: OrderedDict[str, list[str]] = OrderedDict()
    selected: list[int] = []
    if column_ids:
        placeholders = ", ".join("?" for _ in column_ids)
        rows = db.connection.execute(
            f"""
            SELECT
                columns.id,
                columns.column_name,
                columns.is_select,
                lineage.ref_kind
            FROM columns
            LEFT JOIN column_lineage AS lineage
                ON lineage.ref_column_id = columns.id
            WHERE columns.id IN ({placeholders})
            ORDER BY columns.column_name, lineage.ref_kind
            """,  # noqa: S608
            column_ids,
        )
        for row in rows:
            column_id = int(row["id"])
            kinds = places.setdefault(str(row["column_name"]), [])
            ref_kind = row["ref_kind"]
            if ref_kind and ref_kind not in kinds:
                kinds.append(str(ref_kind))
            if row["is_select"] and column_id not in selected:
                selected.append(column_id)
    return list(places.items()), selected


def _ambiguous_column_message(
    column: str,
    places: list[tuple[str, list[str]]],
    catalog: str | None,
) -> str:
    lines = [f"{omit_default_catalog(name, catalog)}{_use_label(kinds)}" for name, kinds in places]
    shown = "\n".join(lines)
    return f"{column} matches more than one column. Pass one of:\n{shown}\n"


def get_column_relations(
    db: ProjectDB,
    model: str,
    query: str | None,
    column: str,
    relation: Literal["dependents", "dependencies"],
    include_tests: bool = False,
    page: int = 1,
) -> str:
    model_key = model.strip()
    column_key = column.strip()
    models = resolve_models_for_input(db, model_key) if model_key else []
    result = empty_model_message()
    if model_key and not column_key:
        result = "No column name given; pass a non-empty column name."
    if model_key and column_key:
        result = model_not_found_message()
        if len(models) > 1:
            result = ambiguous_model_path_message()
        elif len(models) == 1:
            model_resolved, kind = models[0]
            resolved = _resolve_query_name(model_resolved, query)
            relative = _relative_query(model_resolved, resolved)
            column_ids = resolve_column_ids(db, model_resolved, relative, column_key)
            places, selected_ids = _matched_columns(db, column_ids)
            if not column_ids:
                result = "No column found."
            elif relation == "dependencies" and len(places) > 1:
                result = _ambiguous_column_message(column_key, places, default_catalog(db))
            elif relation == "dependencies":
                result = _format_dependency_tree(db, column_ids, page)
                if result == "No relations." and kind == "EXTERNAL":
                    result = _NO_EXTERNAL_DEPENDENCIES
            elif len(places) > 1 and len(selected_ids) != 1:
                result = (
                    _ambiguous_column_message(column_key, places, default_catalog(db))
                    if selected_ids
                    else "No relations."
                )
            else:
                if len(places) > 1:
                    column_ids = selected_ids
                placeholders = ", ".join("?" for _ in column_ids)
                rows = []
                for row in db.connection.execute(
                    _DEPENDENTS_SQL.format(placeholders=placeholders),
                    column_ids,
                ):
                    from_table, column_name = _column_parts_from_qn(
                        str(row["ref_column_qualified_name"])
                    )
                    rows.append(
                        (
                            str(row["model_name"]),
                            str(row["model_kind"]),
                            bool(row["model_is_blueprint"]),
                            str(row["query_name"]),
                            from_table,
                            column_name,
                            str(row["ref_kind"]),
                        )
                    )
                test_rows: list[tuple[str, str, str, int, int]] = []
                if include_tests:
                    test_rows = [
                        (
                            str(row["qualified_name"]),
                            str(row["file_path"]),
                            str(row["test_name"]),
                            int(row["line_start"]),
                            int(row["line_end"]),
                        )
                        for row in db.connection.execute(
                            _TEST_DEPENDENTS_SQL.format(placeholders=placeholders),
                            column_ids,
                        )
                    ]
                result = _format_groups(db, rows, test_rows, page)
    return result
