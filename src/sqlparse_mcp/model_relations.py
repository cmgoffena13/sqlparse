from typing import Literal

from src.db import ProjectDB
from src.sqlparse_mcp.format_utils import (
    model_display_label,
    page_window,
    tree_glyphs,
    with_page_footer,
)
from src.sqlparse_mcp.model_utils import (
    ambiguous_model_path_message,
    default_catalog,
    empty_model_message,
    model_not_found_message,
    resolve_models_for_input,
)

_PAGE_SIZE = 100
_NO_EXTERNAL_DEPENDENCIES = "External models have no dependencies, they are the first layer"

_MODEL_TESTS_SQL = """
SELECT
    models.qualified_name,
    files.path AS file_path,
    tests.name AS test_name,
    tests.line_start,
    tests.line_end
FROM tests
INNER JOIN files
    ON files.id = tests.file_id
INNER JOIN models
    ON models.id = tests.model_id
ORDER BY models.qualified_name, file_path, tests.line_start, test_name
"""

_EDGES_SQL = """
SELECT DISTINCT
    ref_models.qualified_name AS dependent_name,
    source_models.qualified_name AS dependency_name
FROM column_lineage AS lineage
INNER JOIN models AS ref_models
    ON ref_models.id = lineage.ref_column_model_id
INNER JOIN models AS source_models
    ON source_models.id = lineage.source_models_id
WHERE lineage.ref_column_model_id != lineage.source_models_id
"""

_MODEL_META_SQL = """
SELECT qualified_name, kind, is_blueprint FROM models
"""


def _load_graph(
    db: ProjectDB,
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    dependencies: dict[str, list[str]] = {}
    dependents: dict[str, list[str]] = {}
    for row in db.connection.execute(_EDGES_SQL):
        dependent_name = str(row["dependent_name"])
        dependency_name = str(row["dependency_name"])
        deps = dependencies.setdefault(dependent_name, [])
        if dependency_name not in deps:
            deps.append(dependency_name)
        kids = dependents.setdefault(dependency_name, [])
        if dependent_name not in kids:
            kids.append(dependent_name)
    for names in dependencies.values():
        names.sort()
    for names in dependents.values():
        names.sort()
    return dependencies, dependents


def _model_meta(db: ProjectDB) -> dict[str, tuple[str, bool]]:
    return {
        str(row["qualified_name"]): (str(row["kind"]), bool(row["is_blueprint"]))
        for row in db.connection.execute(_MODEL_META_SQL)
    }


def _labeled_model(
    name: str,
    meta: dict[str, tuple[str, bool]],
    mark_external: bool,
    catalog: str | None,
) -> str:
    kind, is_blueprint = meta.get(name, ("", False))
    return model_display_label(
        name,
        kind=kind,
        is_blueprint=is_blueprint,
        mark_external=mark_external,
        default_catalog=catalog,
    )


def _relation_lines(
    children: dict[str, list[str]],
    parent: str,
    branch_prefix: str,
    *,
    seen: set[str],
    expanded: set[str],
    meta: dict[str, tuple[str, bool]],
    mark_external: bool,
    nested: bool,
    tests: dict[str, dict[str, list[str]]],
    catalog: str | None,
) -> list[str]:
    lines: list[str] = []
    files = list(tests.get(parent, {}).items()) if nested else []
    siblings = [child for child in children.get(parent, ()) if child not in seen]
    last_index = len(files) + len(siblings) - 1
    index = 0
    for file_path, names in files:
        prefix, continuation = tree_glyphs(index == last_index, wide=True)
        lines.append(f"{branch_prefix}{prefix}{file_path}")
        lines.extend(f"{branch_prefix}{continuation}• {name}" for name in names)
        index += 1
    for child in siblings:
        seen.add(child)
        label = _labeled_model(child, meta, mark_external, catalog)
        prefix = ""
        continuation = ""
        if nested:
            prefix, continuation = tree_glyphs(index == last_index, wide=True)
        elif lines:
            lines.append("")
        has_nested = bool(children.get(child)) or bool(tests.get(child))
        if child in expanded:
            if has_nested:
                label = f"{label} (shown above)"
            lines.append(f"{branch_prefix}{prefix}{label}")
        else:
            expanded.add(child)
            lines.append(f"{branch_prefix}{prefix}{label}")
            lines.extend(
                _relation_lines(
                    children,
                    child,
                    branch_prefix + continuation,
                    seen=seen,
                    expanded=expanded,
                    meta=meta,
                    mark_external=mark_external,
                    nested=True,
                    tests=tests,
                    catalog=catalog,
                )
            )
        seen.remove(child)
        index += 1
    return lines


def _model_tests(db: ProjectDB) -> dict[str, dict[str, list[str]]]:
    tests: dict[str, dict[str, list[str]]] = {}
    for row in db.connection.execute(_MODEL_TESTS_SQL):
        files = tests.setdefault(str(row["qualified_name"]), {})
        item = str(row["test_name"])
        files.setdefault(str(row["file_path"]), []).append(item)
    return tests


def get_model_relations(
    db: ProjectDB,
    model: str,
    relation: Literal["dependents", "dependencies"],
    include_tests: bool = False,
    page: int = 1,
) -> str:
    key = model.strip()
    models = resolve_models_for_input(db, key) if key else []
    result = empty_model_message()
    if key:
        result = model_not_found_message()
        if len(models) > 1:
            result = ambiguous_model_path_message()
        elif len(models) == 1:
            resolved, kind = models[0]
            dependencies, dependents = _load_graph(db)
            children = dependents if relation == "dependents" else dependencies
            siblings = [child for child in children.get(resolved, ()) if child != resolved]
            result = "No relations."
            if relation == "dependencies" and kind == "EXTERNAL":
                result = _NO_EXTERNAL_DEPENDENCIES
            elif siblings:
                window = page_window(len(siblings), page, _PAGE_SIZE, label=relation)
                if isinstance(window, str):
                    result = window
                else:
                    start, stop, page_count = window
                    children[resolved] = siblings[start:stop]
                    meta = _model_meta(db)
                    mark_external = relation == "dependencies"
                    tests = _model_tests(db) if include_tests and relation == "dependents" else {}
                    catalog = default_catalog(db)
                    lines = _relation_lines(
                        children,
                        resolved,
                        "",
                        seen={resolved},
                        expanded=set(),
                        meta=meta,
                        mark_external=mark_external,
                        nested=False,
                        tests=tests,
                        catalog=catalog,
                    )
                    result = with_page_footer(
                        "\n".join(lines) + "\n",
                        page,
                        page_count,
                        stop - start,
                        len(siblings),
                        relation,
                    )
    return result
