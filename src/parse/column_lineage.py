from collections.abc import Mapping
from typing import TypedDict, cast

from pydantic import BaseModel, ConfigDict
from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError
from sqlglot.lineage import Node
from sqlglot.optimizer.annotate_types import annotate_types
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, ScopeType, find_all_in_scope, traverse_scope
from sqlmesh.core.model import Model

from src.parse.model_utils import model_qualified_name
from src.parse.query_spans import _expression_for_scope_walk, model_query_line_spans
from src.parse.sqlmesh_utils import column_label, normalized_model_name

FINAL_QUERY = "$"

ColumnNameIndex = dict[str, dict[str, list[str]]]


class PreparedModelQuery(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    model: Model
    model_name: str
    dialect: str
    default_catalog: str | None
    kind: str
    mapping_schema: dict | None
    rendered: exp.Query | None
    qualified: exp.Query | None
    sql_by_name: dict[str, str]


def _qualify_query(query: exp.Query, dialect: str, schema: dict | None) -> exp.Query:
    return qualify(
        _expression_for_scope_walk(query),
        dialect=dialect,
        schema=schema,
        validate_qualify_columns=False,
        allow_partial_qualification=True,
    )


def _ast_missing_types(query: exp.Query) -> bool:
    return any(column.type is None for column in query.find_all(exp.Column)) or any(
        expression.type is None
        for scope in traverse_scope(_expression_for_scope_walk(query))
        if scope.is_cte or scope.is_root
        for expression in _select_projections(cast(exp.Expression, scope.expression))
    )


def prepare_model_query(model: Model) -> PreparedModelQuery:
    rendered: exp.Query | None
    try:
        rendered = model.render_query()
    except Exception:  # noqa: BLE001
        rendered = None
    dialect = str(model.dialect)
    mapping_schema = model.mapping_schema
    sql_by_name: dict[str, str] = {}
    qualified: exp.Query | None = None
    if rendered is not None:
        external = model.kind.name == "EXTERNAL"
        sql_by_name = {} if external else _rendered_query_sql(rendered, dialect)
        qualified = _qualify_query(rendered, dialect, mapping_schema)
        if _ast_missing_types(qualified):
            annotate_types(qualified, schema=mapping_schema, dialect=model.dialect)
    return PreparedModelQuery(
        model=model,
        model_name=model_qualified_name(model),
        dialect=dialect,
        default_catalog=model.default_catalog,
        kind=model.kind.name,
        mapping_schema=mapping_schema,
        rendered=rendered,
        qualified=qualified,
        sql_by_name=sql_by_name,
    )


def build_column_name_index(
    qualified_names: Mapping[str, object],
    select_names: set[str] | None = None,
) -> ColumnNameIndex:
    index: ColumnNameIndex = {}
    for qualified_name in qualified_names:
        model, sep, rest = qualified_name.partition("/")
        query, sep2, column = rest.partition("/") if sep else ("", "", "")
        if sep and sep2:
            query_name = f"{model}/{query}"
            bare = column.rsplit(".", 1)[-1]
            names = index.setdefault(query_name, {}).setdefault(bare, [])
            names.append(qualified_name)
            selected = (
                [name for name in names if name in select_names] if select_names is not None else []
            )
            if len(names) > 1 and len(selected) == 1:
                names[:] = selected
    return index


def stored_query_name(name: str) -> str:
    stored = name
    if not name.startswith(FINAL_QUERY):
        stored = f"{FINAL_QUERY}{name}"
    return stored


def model_query_name(model_name: str, name: str) -> str:
    return f"{model_name}/{stored_query_name(name)}"


def final_query_name(model_name: str) -> str:
    return model_query_name(model_name, FINAL_QUERY)


class ExtractedColumn(TypedDict):
    query_name: str
    from_table: str | None
    from_table_alias: str | None
    name: str
    qualified_name: str
    data_type: str
    line_start: int
    line_end: int
    context: str
    is_select: bool


class ExtractedColumnReference(TypedDict):
    ref_column_query_name: str
    ref_column_qualified_name: str
    source_query_name: str
    source_column_qualified_name: str
    source_line: int
    ref_line: int
    ref_kind: str
    ref_context: str


class ExtractedQuery(TypedDict):
    name: str
    query_name: str
    line_start: int | None
    line_end: int | None
    line_count: int | None
    depth: int
    select_col_count: int
    select_expr_count: int
    select_alias_count: int
    where_condition_count: int
    join_statement_count: int
    group_by_col_count: int
    having_condition_count: int
    qualify_condition_count: int
    order_by_col_count: int
    rendered_sql: str | None
    models_read_count: int


class ModelExtractBundle(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    model_name: str
    prepared: PreparedModelQuery
    queries: list[ExtractedQuery]
    columns: list[ExtractedColumn]
    references: list[ExtractedColumnReference]


def extract_model_bundle(model: Model) -> ModelExtractBundle:
    prepared = prepare_model_query(model)
    scopes = list(traverse_scope(prepared.qualified)) if prepared.qualified is not None else []
    return ModelExtractBundle(
        model_name=prepared.model_name,
        prepared=prepared,
        queries=extract_model_queries(model, prepared, scopes=scopes),
        columns=extract_model_columns(model, prepared, scopes=scopes),
        references=extract_model_column_references(model, prepared, scopes=scopes),
    )


def _line_span(expression: exp.Expression) -> tuple[int, int]:
    line_start = 0
    line_end = 0
    for node in expression.walk():
        if "line" in node.meta:
            line = int(node.meta["line"])
            if line_start == 0 or line < line_start:
                line_start = line
            line_end = max(line_end, line)
    return line_start, line_end


def _source_line(expression: exp.Expression) -> int:
    source_line = 0
    for node in expression.walk():
        if "line" in node.meta:
            source_line = int(node.meta["line"])
            break
    return source_line


def _column_table_alias(expression: exp.Expression) -> str | None:
    column = expression.this if isinstance(expression, exp.Alias) else expression
    return column.table if isinstance(column, exp.Column) and column.table else None


def _projection_alias(expression: exp.Expression) -> str | None:
    alias = _column_table_alias(expression)
    if alias is None:
        tables = {column.table for column in expression.find_all(exp.Column) if column.table}
        alias = tables.pop() if len(tables) == 1 else None
    return alias


def _projection_from_table(
    scope: Scope,
    expression: exp.Expression,
    *,
    default_catalog: str | None,
    dialect: str,
) -> str | None:
    return _resolved_source(
        scope,
        _projection_alias(expression),
        default_catalog=default_catalog,
        dialect=dialect,
    )


def _table_source_name(table: exp.Table, *, default_catalog: str | None, dialect: str) -> str:
    return normalized_model_name(table, default_catalog, dialect)


def _cte_source_name(scope: Scope, alias: str) -> str:
    parent = scope.expression.parent
    name = alias
    if isinstance(parent, exp.CTE):
        name = parent.alias_or_name
    return name


def _resolved_source(
    scope: Scope,
    table_alias: str | None,
    *,
    default_catalog: str | None,
    dialect: str,
) -> str | None:
    source = None if table_alias is None else scope.sources.get(table_alias)
    source_name = None
    if isinstance(source, exp.Table):
        source_name = _table_source_name(source, default_catalog=default_catalog, dialect=dialect)
    if table_alias is not None and isinstance(source, Scope) and source.is_cte:
        source_name = stored_query_name(_cte_source_name(source, table_alias))
    return source_name


def _strip_jinja(text: str) -> str:
    stripped = text
    for opener, closer in (("{{", "}}"), ("{%", "%}")):
        while opener in stripped:
            start = stripped.index(opener)
            end = stripped.index(closer, start)
            stripped = f"{stripped[:start]}jinja_expr{stripped[end + len(closer) :]}"
    return stripped


def _author_query(model: Model) -> exp.Query | None:
    query = model.query if hasattr(model, "query") else None
    author = query if isinstance(query, exp.Query) else None
    literal = query.this if author is None and isinstance(query, exp.Expression) else None
    if isinstance(literal, exp.Literal) and isinstance(literal.this, str):
        parsed = parse_one(_strip_jinja(literal.this), dialect=model.dialect)
        author = parsed if isinstance(parsed, exp.Query) else None
    return author


def _source_alias(node: exp.Expression) -> tuple[str, str | None] | None:
    alias = node.args.get("alias")
    pair = None
    if isinstance(node, exp.Table):
        pair = (
            alias.name if alias is not None else node.name,
            alias.name if alias is not None else None,
        )
    elif alias is not None:
        pair = (alias.name, alias.name)
    return pair


def _explicit_source_aliases(query: exp.Query | None) -> dict[tuple[str, str], str | None]:
    aliases: dict[tuple[str, str], str | None] = {}
    walked = _expression_for_scope_walk(query) if query is not None else None
    for scope in traverse_scope(walked) if walked is not None else []:
        if not (scope.is_cte or scope.is_root):
            continue
        parent = scope.expression.parent
        scope_name = parent.alias_or_name if scope.is_cte and parent is not None else FINAL_QUERY
        select = scope.expression if isinstance(scope.expression, exp.Select) else None
        nodes: list[exp.Expression] = []
        if select is not None and select.args.get("from_") is not None:
            nodes.append(select.args["from_"].this)
        if select is not None:
            nodes.extend(join.this for join in select.args.get("joins") or [])
        for node in nodes:
            pair = _source_alias(node)
            if pair is not None:
                aliases[(scope_name, pair[0])] = pair[1]
    return aliases


def _stored_table_alias(
    scope: Scope,
    qualifier: str | None,
    explicit: dict[tuple[str, str], str | None],
) -> str | None:
    parent = scope.expression.parent
    scope_name = parent.alias_or_name if scope.is_cte and parent is not None else FINAL_QUERY
    key = (scope_name, qualifier or "")
    source = None if qualifier is None else scope.sources.get(qualifier)
    name = None
    if isinstance(source, exp.Table):
        name = source.name
    if qualifier is not None and isinstance(source, Scope) and source.is_cte:
        name = _cte_source_name(source, qualifier)
    alias = None if qualifier is None else qualifier
    if qualifier is not None and key in explicit:
        alias = explicit[key]
    elif name is not None and qualifier == name:
        alias = None
    return alias


def _qualified_name(query_name: str, from_table: str | None, name: str, dialect: str) -> str:
    model, _, query = query_name.rpartition("/")
    return f"{model}/{query}/{column_label(from_table, name, dialect)}"


def _stored_qualified_name(
    query_name: str,
    proposed: str,
    qualified_names: Mapping[str, object],
    name_index: ColumnNameIndex,
) -> str:
    stored = proposed
    if proposed not in qualified_names:
        column_name = proposed.rsplit("/", 1)[-1].rsplit(".", 1)[-1]
        names = _columns_named(query_name, column_name, qualified_names, name_index)
        if len(names) == 1:
            stored = names[0]
    return stored


def _columns_named(
    query_name: str,
    column_name: str,
    qualified_names: Mapping[str, object],
    name_index: ColumnNameIndex,
) -> list[str]:
    exact = f"{query_name}/{column_name}"
    matched = [exact] if exact in qualified_names else []
    if not matched:
        matched = list(name_index.get(query_name, {}).get(column_name, []))
    return matched


def _unwrap(expression: exp.Expression) -> exp.Expression:
    return expression.this if isinstance(expression, exp.Alias) else expression


def _ref_kind(expression: exp.Expr) -> str:
    inner = _unwrap(cast(exp.Expression, expression))
    renamed = isinstance(expression, exp.Alias) and expression.alias != inner.name
    kind = "expression"
    if isinstance(inner, exp.Column):
        kind = "alias" if renamed else "select"
    return kind


def _columns_from_types(model: Model) -> list[ExtractedColumn]:
    model_name = model_qualified_name(model)
    query_name = final_query_name(model_name)
    dialect = model.dialect
    columns: list[ExtractedColumn] = []
    for name, dtype in (model.columns_to_types or {}).items():
        type_sql = dtype.sql(dialect=dialect)
        columns.append(
            {
                "query_name": query_name,
                "from_table": None,
                "from_table_alias": None,
                "name": name,
                "qualified_name": _qualified_name(query_name, None, name, dialect),
                "data_type": type_sql,
                "line_start": 0,
                "line_end": 0,
                "context": type_sql,
                "is_select": True,
            }
        )
    return columns


def _columns_from_query(
    model_name: str,
    qualified: exp.Query,
    dialect: str,
    *,
    default_catalog: str | None,
    source_query: exp.Query | None = None,
    scopes: list[Scope] | None = None,
) -> list[ExtractedColumn]:
    explicit = _explicit_source_aliases(source_query)
    columns: list[ExtractedColumn] = []
    for scope in scopes if scopes is not None else traverse_scope(qualified):
        if not (scope.is_cte or scope.is_root):
            continue
        parent = scope.expression.parent
        query_name = (
            model_query_name(model_name, parent.alias_or_name)
            if scope.is_cte and parent is not None
            else final_query_name(model_name)
        )
        for expression in _select_projections(cast(exp.Expression, scope.expression)):
            name = expression.alias_or_name
            qualifier = _projection_alias(expression)
            from_table_alias = _stored_table_alias(scope, qualifier, explicit)
            from_table = _resolved_source(
                scope,
                qualifier,
                default_catalog=default_catalog,
                dialect=dialect,
            )
            line_start, line_end = _line_span(expression)
            columns.append(
                {
                    "query_name": query_name,
                    "from_table": from_table,
                    "from_table_alias": from_table_alias,
                    "name": name,
                    "qualified_name": _qualified_name(query_name, from_table, name, dialect),
                    "data_type": cast(exp.DataType, expression.type).sql(dialect=dialect),
                    "line_start": line_start,
                    "line_end": line_end,
                    "context": expression.sql(dialect=dialect),
                    "is_select": True,
                }
            )
        seen = {column["qualified_name"] for column in columns}
        for branch in _select_scopes(scope):
            for clause_column in _columns_from_clauses(
                query_name,
                branch,
                dialect,
                model_name=model_name,
                default_catalog=default_catalog,
                explicit=explicit,
            ):
                if clause_column["qualified_name"] not in seen:
                    columns.append(clause_column)
                    seen.add(clause_column["qualified_name"])
    return columns


def _query_line_span(expression: exp.Expr) -> tuple[int, int]:
    line_start = 0
    line_end = 0
    pending = [expression]
    while pending:
        node = pending.pop()
        if "line" in node.meta:
            line = int(node.meta["line"])
            if line_start == 0 or line < line_start:
                line_start = line
            line_end = max(line_end, line)
        pending.extend(
            child for child in node.iter_expressions() if not isinstance(child, exp.With)
        )
    return line_start, line_end


def _query_depth(scope: Scope) -> int:
    depth = 0
    parent = scope.parent
    while parent is not None:
        depth += 1
        parent = parent.parent
    return depth


def _query_models_read_count(scope: Scope, *, default_catalog: str | None, dialect: str) -> int:
    tables: set[str] = set()
    for source in scope.sources.values():
        if isinstance(source, exp.Table):
            tables.add(_table_source_name(source, default_catalog=default_catalog, dialect=dialect))
    return len(tables)


def _set_operation_models_read_count(
    expression: exp.Expression,
    scope_by_expression: dict[int, Scope],
    *,
    default_catalog: str | None,
    dialect: str,
) -> int:
    tables: set[str] = set()
    for leaf in _set_operation_leaf_selects(expression):
        leaf_scope = scope_by_expression.get(id(leaf))
        if leaf_scope is not None:
            for source in leaf_scope.sources.values():
                if isinstance(source, exp.Table):
                    tables.add(
                        _table_source_name(source, default_catalog=default_catalog, dialect=dialect)
                    )
    return len(tables)


def _rendered_query_sql(expression: exp.Query, dialect: str) -> dict[str, str]:
    sql_by_name: dict[str, str] = {}
    for scope in traverse_scope(_expression_for_scope_walk(expression)):
        parent = scope.expression.parent
        included = scope.is_cte or scope.is_root
        name = FINAL_QUERY
        if included and scope.is_cte and parent is not None:
            name = parent.alias_or_name
        name = stored_query_name(name)
        if included and name not in sql_by_name:
            rendered = scope.expression
            if scope.is_root:
                rendered = scope.expression.copy()
                rendered.set("with_", None)
            sql_by_name[name] = rendered.sql(dialect=dialect, pretty=False)
    return sql_by_name


def extract_model_queries(
    model: Model,
    prepared: PreparedModelQuery | None = None,
    *,
    scopes: list[Scope] | None = None,
) -> list[ExtractedQuery]:
    prepared_query = prepared if prepared is not None else prepare_model_query(model)
    queries: list[ExtractedQuery] = []
    if prepared_query.qualified is not None:
        external = prepared_query.kind == "EXTERNAL"
        seen: set[str] = set()
        source_spans = model_query_line_spans(prepared_query.model, prepared_query.dialect)
        scopes = scopes if scopes is not None else list(traverse_scope(prepared_query.qualified))
        scope_by_expression = {id(scope.expression): scope for scope in scopes}
        for scope in scopes:
            parent = scope.expression.parent
            included = scope.is_cte or scope.is_root
            name = FINAL_QUERY
            if included and scope.is_cte and parent is not None:
                name = parent.alias_or_name
            name = stored_query_name(name)
            query_name = model_query_name(prepared_query.model_name, name)
            if included and query_name not in seen:
                seen.add(query_name)
                line_start, line_end = source_spans.get(name, (None, None))
                if name not in source_spans:
                    start, end = _query_line_span(scope.expression)
                    line_start, line_end = (start, end) if start else (None, None)
                (
                    select_col_count,
                    select_expr_count,
                    select_alias_count,
                    where_condition_count,
                    join_statement_count,
                    group_by_col_count,
                    having_condition_count,
                    qualify_condition_count,
                    order_by_col_count,
                ) = _query_counts(scope.expression)
                models_read_count = _query_models_read_count(
                    scope,
                    default_catalog=prepared_query.default_catalog,
                    dialect=prepared_query.dialect,
                )
                if isinstance(scope.expression, _SET_OPERATIONS):
                    models_read_count = _set_operation_models_read_count(
                        scope.expression,
                        scope_by_expression,
                        default_catalog=prepared_query.default_catalog,
                        dialect=prepared_query.dialect,
                    )
                line_count = (
                    None if line_start is None or line_end is None else line_end - line_start + 1
                )
                queries.append(
                    {
                        "name": name,
                        "query_name": query_name,
                        "line_start": line_start,
                        "line_end": line_end,
                        "line_count": line_count,
                        "depth": _query_depth(scope),
                        "select_col_count": select_col_count,
                        "select_expr_count": select_expr_count,
                        "select_alias_count": select_alias_count,
                        "where_condition_count": where_condition_count,
                        "join_statement_count": join_statement_count,
                        "group_by_col_count": group_by_col_count,
                        "having_condition_count": having_condition_count,
                        "qualify_condition_count": qualify_condition_count,
                        "order_by_col_count": order_by_col_count,
                        "rendered_sql": None if external else prepared_query.sql_by_name[name],
                        "models_read_count": models_read_count,
                    }
                )
    return queries


def extract_model_columns(
    model: Model,
    prepared: PreparedModelQuery | None = None,
    *,
    scopes: list[Scope] | None = None,
) -> list[ExtractedColumn]:
    prepared_query = prepared if prepared is not None else prepare_model_query(model)
    return (
        _columns_from_types(prepared_query.model)
        if prepared_query.qualified is None
        else _columns_from_query(
            prepared_query.model_name,
            prepared_query.qualified,
            prepared_query.dialect,
            default_catalog=prepared_query.default_catalog,
            source_query=_author_query(prepared_query.model),
            scopes=scopes,
        )
    )


def _append_reference(
    refs: list[ExtractedColumnReference],
    *,
    ref_query_name: str,
    ref_qn: str,
    source_query_name: str,
    source_qn: str,
    ref_expression: exp.Expression,
    source_expression: exp.Expression,
    dialect: str,
    ref_kind: str,
) -> None:
    refs.append(
        {
            "ref_column_query_name": ref_query_name,
            "ref_column_qualified_name": ref_qn,
            "source_query_name": source_query_name,
            "source_column_qualified_name": source_qn,
            "source_line": _source_line(source_expression),
            "ref_line": _source_line(ref_expression),
            "ref_kind": ref_kind,
            "ref_context": ref_expression.sql(dialect=dialect),
        }
    )


def _cte_projection_qn(
    model_name: str,
    cte_name: str,
    scope: Scope,
    expression: exp.Expression,
    *,
    default_catalog: str | None,
    dialect: str,
) -> str:
    name = expression.alias_or_name
    from_table = _projection_from_table(
        scope, expression, default_catalog=default_catalog, dialect=dialect
    )
    return _qualified_name(model_query_name(model_name, cte_name), from_table, name, dialect)


def _select_projections(expression: exp.Expression) -> list[exp.Expression]:
    current = expression
    while isinstance(current, exp.SetOperation):
        current = current.this.unnest()
    projections: list[exp.Expression] = []
    if isinstance(current, exp.Select):
        projections = list(current.expressions)
    return projections


def _table_column_qn(
    scope: Scope,
    column: exp.Column,
    *,
    model_name: str,
    default_catalog: str | None,
    dialect: str,
) -> tuple[str, str, str] | None:
    resolved: tuple[str, str, str] | None = None
    source = scope.sources.get(column.table) if column.table else None
    if isinstance(source, exp.Table):
        from_table = _table_source_name(source, default_catalog=default_catalog, dialect=dialect)
        source_query_name = final_query_name(from_table)
        resolved = (
            from_table,
            source_query_name,
            _qualified_name(source_query_name, None, column.name, dialect),
        )
    if isinstance(source, Scope) and source.is_cte:
        cte_name = _cte_source_name(source, column.table)
        query_name = model_query_name(model_name, cte_name)
        expression = next(
            (
                e
                for e in _select_projections(cast(exp.Expression, source.expression))
                if e.alias_or_name == column.name
            ),
            None,
        )
        if expression is not None:
            resolved = (
                stored_query_name(cte_name),
                query_name,
                _cte_projection_qn(
                    model_name,
                    cte_name,
                    source,
                    expression,
                    default_catalog=default_catalog,
                    dialect=dialect,
                ),
            )
    return resolved


_SET_OPERATIONS = (exp.Union, exp.Intersect, exp.Except)


def _set_operation_leaf_selects(expression: exp.Expression) -> list[exp.Select]:
    leaves: list[exp.Select] = []
    if isinstance(expression, exp.Select):
        leaves = [expression]
    elif isinstance(expression, _SET_OPERATIONS):
        leaves = _set_operation_leaf_selects(expression.this) + _set_operation_leaf_selects(
            expression.expression
        )
    return leaves


def _select_scopes(scope: Scope) -> list[Scope]:
    scopes = [scope]
    if isinstance(scope.expression, exp.SetOperation):
        scopes = [leaf for branch in scope.union_scopes for leaf in _select_scopes(branch)]
    return scopes


def _query_counts(expression: exp.Expr) -> tuple[int, int, int, int, int, int, int, int, int]:
    select_col_count = 0
    select_expr_count = 0
    select_alias_count = 0
    where_condition_count = 0
    join_statement_count = 0
    group_by_col_count = 0
    having_condition_count = 0
    qualify_condition_count = 0
    order_by_col_count = 0
    if isinstance(expression, exp.Select):
        select_col_count = len(expression.expressions)
        for projection in expression.expressions:
            kind = _ref_kind(cast(exp.Expression, projection))
            if kind == "expression":
                select_expr_count += 1
            if kind == "alias":
                select_alias_count += 1
        join_statement_count = len(expression.args.get("joins") or [])
        where = expression.args.get("where")
        if where is not None:
            where_condition_count = len(_and_predicates(where.this))
        group = expression.args.get("group")
        if group is not None:
            group_by_col_count = len(group.expressions)
        having = expression.args.get("having")
        if having is not None:
            having_condition_count = len(_and_predicates(having.this))
        qualify = expression.args.get("qualify")
        if qualify is not None:
            qualify_condition_count = len(_and_predicates(qualify.this))
        order = expression.args.get("order")
        if order is not None:
            order_by_col_count = len(order.expressions)
    elif isinstance(expression, _SET_OPERATIONS):
        leaves = _set_operation_leaf_selects(expression)
        if leaves:
            (
                select_col_count,
                select_expr_count,
                select_alias_count,
                _where,
                _join,
                _group,
                _having,
                _qualify,
                _order,
            ) = _query_counts(leaves[0])
            for leaf in leaves:
                (
                    _select,
                    _expr,
                    _alias,
                    where_count,
                    join_count,
                    group_count,
                    having_count,
                    qualify_count,
                    order_count,
                ) = _query_counts(leaf)
                where_condition_count += where_count
                join_statement_count += join_count
                group_by_col_count += group_count
                having_condition_count += having_count
                qualify_condition_count += qualify_count
                order_by_col_count += order_count
    return (
        select_col_count,
        select_expr_count,
        select_alias_count,
        where_condition_count,
        join_statement_count,
        group_by_col_count,
        having_condition_count,
        qualify_condition_count,
        order_by_col_count,
    )


def _and_predicates(expression: exp.Expression) -> list[exp.Expression]:
    predicates = [expression]
    if isinstance(expression, exp.And):
        predicates = _and_predicates(expression.this) + _and_predicates(expression.expression)
    return predicates


def _clause_nodes(select: exp.Select) -> list[tuple[str, exp.Expression]]:
    nodes: list[tuple[str, exp.Expression]] = []
    for join in select.args.get("joins") or []:
        on = join.args.get("on")
        if on is not None:
            nodes.append(("join", on))
    where = select.args.get("where")
    if where is not None:
        for predicate in _and_predicates(where.this):
            nodes.append(("where", predicate))
    for kind in ("group", "having", "qualify", "order"):
        node = select.args.get(kind)
        if node is not None:
            nodes.append((kind, node))
    return nodes


def _columns_from_clauses(
    query_base: str,
    scope: Scope,
    dialect: str,
    *,
    model_name: str,
    default_catalog: str | None,
    explicit: dict[tuple[str, str], str | None],
) -> list[ExtractedColumn]:
    columns: list[ExtractedColumn] = []
    for _kind, node in _clause_nodes(cast(exp.Select, scope.expression)):
        for column in node.find_all(exp.Column):
            source = _table_column_qn(
                scope,
                column,
                model_name=model_name,
                default_catalog=default_catalog,
                dialect=dialect,
            )
            if source is not None:
                from_table, _source_query_name, _source_qn = source
                line_start, line_end = _line_span(column)
                columns.append(
                    {
                        "query_name": query_base,
                        "from_table": from_table,
                        "from_table_alias": _stored_table_alias(
                            scope, column.table or None, explicit
                        ),
                        "name": column.name,
                        "qualified_name": _qualified_name(
                            query_base, from_table, column.name, dialect
                        ),
                        "data_type": cast(exp.DataType, column.type).sql(dialect=dialect),
                        "line_start": line_start,
                        "line_end": line_end,
                        "context": column.sql(dialect=dialect),
                        "is_select": False,
                    }
                )
    return columns


def _emit_clause_refs(
    refs: list[ExtractedColumnReference],
    *,
    query_base: str,
    scope: Scope,
    dialect: str,
    model_name: str,
    default_catalog: str | None,
) -> None:
    for kind, node in _clause_nodes(cast(exp.Select, scope.expression)):
        for column in node.find_all(exp.Column):
            source = _table_column_qn(
                scope,
                column,
                model_name=model_name,
                default_catalog=default_catalog,
                dialect=dialect,
            )
            if source is not None:
                from_table, source_query_name, source_qn = source
                _append_reference(
                    refs,
                    ref_query_name=query_base,
                    ref_qn=_qualified_name(query_base, from_table, column.name, dialect),
                    source_query_name=source_query_name,
                    source_qn=source_qn,
                    ref_expression=node,
                    source_expression=column,
                    dialect=dialect,
                    ref_kind=kind,
                )


def _emit_cte_projection_refs(
    refs: list[ExtractedColumnReference],
    *,
    model_name: str,
    scope: Scope,
    cte_name: str,
    dialect: str,
    default_catalog: str | None,
) -> None:
    ref_query_name = model_query_name(model_name, cte_name)
    output_projections = _select_projections(cast(exp.Expression, scope.expression))
    for branch in _select_scopes(scope):
        for index, expression in enumerate(
            _select_projections(cast(exp.Expression, branch.expression))
        ):
            ref_qn = _cte_projection_qn(
                model_name,
                cte_name,
                scope,
                output_projections[index],
                default_catalog=default_catalog,
                dialect=dialect,
            )
            inner = _unwrap(expression)
            if isinstance(inner, exp.Column):
                source = _table_column_qn(
                    branch,
                    inner,
                    model_name=model_name,
                    default_catalog=default_catalog,
                    dialect=dialect,
                )
                if source is not None:
                    _from_table, source_query_name, source_qn = source
                    _append_reference(
                        refs,
                        ref_query_name=ref_query_name,
                        ref_qn=ref_qn,
                        source_query_name=source_query_name,
                        source_qn=source_qn,
                        ref_expression=expression,
                        source_expression=expression,
                        dialect=dialect,
                        ref_kind=_ref_kind(expression),
                    )
                continue
            for column in inner.find_all(exp.Column):
                source = _table_column_qn(
                    branch,
                    column,
                    model_name=model_name,
                    default_catalog=default_catalog,
                    dialect=dialect,
                )
                if source is not None:
                    _from_table, source_query_name, source_qn = source
                    _append_reference(
                        refs,
                        ref_query_name=ref_query_name,
                        ref_qn=ref_qn,
                        source_query_name=source_query_name,
                        source_qn=source_qn,
                        ref_expression=expression,
                        source_expression=column,
                        dialect=dialect,
                        ref_kind="expression",
                    )


def _lineage_node_qn(
    model_name: str,
    root_scope: Scope,
    node: Node,
    *,
    default_catalog: str | None,
    dialect: str,
) -> tuple[str, str] | None:
    expression = cast(exp.Expression, node.expression)
    resolved: tuple[str, str] | None = None
    if isinstance(expression, exp.Placeholder):
        resolved = None
    elif isinstance(expression, exp.Table):
        column_name = node.name.split(".")[-1].strip('"')
        query_name = final_query_name(
            _table_source_name(expression, default_catalog=default_catalog, dialect=dialect)
        )
        resolved = (query_name, _qualified_name(query_name, None, column_name, dialect))
    elif node.reference_node_name:
        cte_scope = root_scope.sources.get(node.reference_node_name)
        if isinstance(cte_scope, Scope):
            resolved = (
                model_query_name(model_name, node.reference_node_name),
                _cte_projection_qn(
                    model_name,
                    node.reference_node_name,
                    cte_scope,
                    expression,
                    default_catalog=default_catalog,
                    dialect=dialect,
                ),
            )
    elif isinstance(_unwrap(expression), exp.Column):
        query_name = final_query_name(model_name)
        resolved = (
            query_name,
            _qualified_name(query_name, None, expression.alias_or_name, dialect),
        )
    return resolved


def _lineage_select(
    column: str | int,
    selectable: exp.Selectable,
    scope: Scope,
    scope_meta: dict[int, tuple[bool, dict[str, exp.Expr]]],
    dialect: str,
) -> exp.Expr:
    if isinstance(column, int) and column >= len(selectable.selects):
        raise SqlglotError(
            "Cannot find column's source with index "
            f"{column} in query: {selectable.sql(dialect=dialect)}"
        )
    return (
        selectable.selects[column]
        if isinstance(column, int)
        else _named_lineage_select(column, selectable, scope, scope_meta)
    )


def _named_lineage_select(
    column: str,
    selectable: exp.Selectable,
    scope: Scope,
    scope_meta: dict[int, tuple[bool, dict[str, exp.Expr]]],
) -> exp.Expr:
    scope_id = id(scope)
    meta = scope_meta.get(scope_id)
    if meta is None:
        select_by_name: dict[str, exp.Expr] = {}
        for projection in selectable.selects:
            select_by_name.setdefault(projection.alias_or_name, projection)
        meta = (bool(selectable.is_star), select_by_name)
        scope_meta[scope_id] = meta
    is_star, select_by_name = meta
    select = select_by_name.get(column)
    if select is None:
        select = exp.Star() if is_star else scope.expression
    return select


def _setop_column_index(column: str | int, selectable: exp.Selectable) -> int:
    index = column if isinstance(column, int) else -1
    if not isinstance(column, int):
        for position, projection in enumerate(selectable.selects):
            if projection.alias_or_name == column or projection.is_star:
                index = position
                break
    if index == -1:
        raise ValueError(f"Could not find {column} in {selectable}")
    return index


def _lineage_source_columns(
    select: exp.Expr,
    source_expression: exp.Expr,
    scope: Scope,
) -> tuple[set[exp.Column], dict[str, str]]:
    source_columns = set(find_all_in_scope(select, exp.Column))
    derived_tables: list[exp.Expr] = []
    if isinstance(source_expression, exp.UDTF):
        source_columns |= set(source_expression.find_all(exp.Column))
        for source in scope.sources.values():
            parent = source.expression.parent if isinstance(source, Scope) else None
            if isinstance(source, Scope) and source.is_derived_table and parent is not None:
                derived_tables.append(parent)
    else:
        derived_tables = list(scope.derived_tables)
    source_names = {
        table.alias: table.comments[0].split()[1]
        for table in derived_tables
        if table.comments and table.comments[0].startswith("source: ")
    }
    return source_columns, source_names


def _lineage_pivot(scope: Scope) -> exp.Pivot | None:
    pivots = scope.pivots
    return pivots[0] if len(pivots) == 1 and not pivots[0].unpivot else None


def _pivot_column_mapping(
    pivot: exp.Pivot | None,
) -> tuple[list[exp.Expr], dict[str, list[exp.Column]]]:
    columns = list(pivot.args["columns"]) if pivot is not None else []
    mapping: dict[str, list[exp.Column]] = {}
    if pivot is not None:
        agg_count = len(pivot.expressions)
        for index, agg in enumerate(pivot.expressions):
            agg_columns = list(agg.find_all(exp.Column))
            for column_index in range(index, len(columns), agg_count):
                mapping[columns[column_index].name] = agg_columns
    return columns, mapping


def _reference_node_name(
    scope: Scope,
    column_source: Scope,
    table: str,
    source_names: dict[str, str],
) -> str | None:
    reference = None
    if column_source.scope_type == ScopeType.DERIVED_TABLE and table not in source_names:
        reference = table
    elif column_source.scope_type == ScopeType.CTE:
        selected = scope.selected_sources.get(table)
        selected_node = selected[0] if selected is not None else None
        reference = selected_node.name if selected_node is not None else None
    return reference


def _root_lineage_nodes(scope: Scope, dialect: str) -> dict[str, Node]:
    cache: dict[tuple[str | int, int, str | None, str | None, str | None], Node] = {}
    scope_meta: dict[int, tuple[bool, dict[str, exp.Expr]]] = {}
    selectable = cast(exp.Selectable, scope.expression)
    nodes: dict[str, Node] = {}
    for projection in selectable.selects:
        name = projection.alias_or_name
        if not name:
            raise SqlglotError(
                f"Cannot fetch lineage for unnamed projection: {projection.sql(dialect=dialect)}."
            )
        nodes[name] = _first_hop_node(
            name,
            scope,
            dialect,
            cache,
            scope_meta,
            scope_name=None,
            upstream=None,
            source_name=None,
            reference_node_name=None,
            expand=True,
        )
    return nodes


def _first_hop_node(
    column: str | int,
    scope: Scope,
    dialect: str,
    cache: dict[tuple[str | int, int, str | None, str | None, str | None], Node],
    scope_meta: dict[int, tuple[bool, dict[str, exp.Expr]]],
    *,
    scope_name: str | None,
    upstream: Node | None,
    source_name: str | None,
    reference_node_name: str | None,
    expand: bool,
) -> Node:
    cache_key = (column, id(scope), scope_name, source_name, reference_node_name)
    cached = cache.get(cache_key)
    if cached is not None:
        if upstream is not None:
            upstream.downstream.append(cached)
        result = cached
    else:
        selectable = cast(exp.Selectable, scope.expression)
        select = _lineage_select(column, selectable, scope, scope_meta, dialect)
        inner_scopes = list(scope.subquery_scopes)
        if isinstance(scope.expression, exp.Subquery) and inner_scopes:
            result = _first_hop_node(
                column,
                inner_scopes[0],
                dialect,
                cache,
                scope_meta,
                scope_name=scope_name,
                upstream=upstream,
                source_name=source_name,
                reference_node_name=reference_node_name,
                expand=expand,
            )
            if result is not upstream:
                cache[cache_key] = result
        elif isinstance(scope.expression, exp.SetOperation):
            created = upstream is None
            setop = (
                upstream
                if upstream is not None
                else Node(
                    name=type(scope.expression).__name__.upper(),
                    source=scope.expression,
                    expression=select,
                )
            )
            index = _setop_column_index(column, selectable)
            for branch in scope.union_scopes:
                _first_hop_node(
                    index,
                    branch,
                    dialect,
                    cache,
                    scope_meta,
                    scope_name=scope_name,
                    upstream=setop,
                    source_name=source_name,
                    reference_node_name=reference_node_name,
                    expand=True,
                )
            if created:
                cache[cache_key] = setop
            result = setop
        else:
            result = Node(
                name=f"{scope_name}.{column}" if scope_name else str(column),
                source=scope.expression,
                expression=select,
                source_name=source_name or "",
                reference_node_name=reference_node_name or "",
            )
            if upstream is not None:
                upstream.downstream.append(result)
            if expand:
                _expand_lineage_node(
                    result,
                    select,
                    scope,
                    dialect,
                    cache,
                    scope_meta,
                    source_name,
                    reference_node_name,
                )
            cache[cache_key] = result
    return result


def _expand_lineage_node(
    node: Node,
    select: exp.Expr,
    scope: Scope,
    dialect: str,
    cache: dict[tuple[str | int, int, str | None, str | None, str | None], Node],
    scope_meta: dict[int, tuple[bool, dict[str, exp.Expr]]],
    source_name: str | None,
    reference_node_name: str | None,
) -> None:
    link_name = reference_node_name
    subquery_scopes = {
        id(subquery_scope.expression): subquery_scope for subquery_scope in scope.subquery_scopes
    }
    for subquery in find_all_in_scope(select, *exp.UNWRAPPED_QUERIES):
        subquery_scope = subquery_scopes.get(id(subquery))
        if subquery_scope is not None:
            for name in subquery.named_selects:
                _first_hop_node(
                    name,
                    subquery_scope,
                    dialect,
                    cache,
                    scope_meta,
                    scope_name=None,
                    upstream=node,
                    source_name=None,
                    reference_node_name=None,
                    expand=False,
                )
    if isinstance(select, exp.Star):
        for source in scope.sources.values():
            source_expr = source.expression if isinstance(source, Scope) else source
            node.downstream.append(
                Node(name=select.sql(comments=False), source=source_expr, expression=source_expr)
            )
    source_columns, source_names = _lineage_source_columns(select, scope.expression, scope)
    pivot = _lineage_pivot(scope)
    pivot_columns, pivot_column_mapping = _pivot_column_mapping(pivot)
    for column in source_columns:
        table = column.table
        column_source = scope.sources.get(table)
        if isinstance(column_source, Scope):
            link_name = _reference_node_name(scope, column_source, table, source_names)
            _first_hop_node(
                column.name,
                column_source,
                dialect,
                cache,
                scope_meta,
                scope_name=table,
                upstream=node,
                source_name=source_names.get(table) or source_name,
                reference_node_name=link_name,
                expand=False,
            )
        elif pivot is not None and pivot.alias_or_name == column.table:
            _append_pivot_lineage(
                node,
                column,
                pivot,
                pivot_columns,
                pivot_column_mapping,
                scope,
                dialect,
                cache,
                scope_meta,
                source_name,
                source_names,
                link_name,
            )
        else:
            column_expr = column_source or exp.Placeholder()
            node.downstream.append(
                Node(
                    name=column.sql(comments=False),
                    source=column_expr,
                    expression=column_expr,
                )
            )


def _append_pivot_lineage(
    node: Node,
    column: exp.Column,
    pivot: exp.Pivot,
    pivot_columns: list[exp.Expr],
    pivot_column_mapping: dict[str, list[exp.Column]],
    scope: Scope,
    dialect: str,
    cache: dict[tuple[str | int, int, str | None, str | None, str | None], Node],
    scope_meta: dict[int, tuple[bool, dict[str, exp.Expr]]],
    source_name: str | None,
    source_names: dict[str, str],
    link_name: str | None,
) -> None:
    downstream_columns: list[exp.Column] = []
    if any(column.name == pivot_column.name for pivot_column in pivot_columns):
        downstream_columns.extend(pivot_column_mapping[column.name])
    else:
        pivot_parent = pivot.parent
        downstream_columns.append(
            exp.column(column.this, table=pivot_parent.alias_or_name if pivot_parent else "")
        )
    for downstream_column in downstream_columns:
        table = downstream_column.table
        column_source = scope.sources.get(table)
        if isinstance(column_source, Scope):
            _first_hop_node(
                downstream_column.name,
                column_source,
                dialect,
                cache,
                scope_meta,
                scope_name=table,
                upstream=node,
                source_name=source_names.get(table) or source_name,
                reference_node_name=link_name,
                expand=False,
            )
        else:
            column_expr = column_source or exp.Placeholder()
            node.downstream.append(
                Node(
                    name=downstream_column.sql(comments=False),
                    source=column_expr,
                    expression=column_expr,
                )
            )


def _lineage_source_nodes(node: Node) -> list[Node]:
    label = node.name.rsplit(".", 1)[-1]
    nodes = [node]
    if node.downstream and label.isdigit():
        nodes = [source for child in node.downstream for source in _lineage_source_nodes(child)]
    return nodes


def _emit_root_lineage_refs(
    refs: list[ExtractedColumnReference],
    *,
    model_name: str,
    query: exp.Query,
    dialect: str,
    default_catalog: str | None,
    scopes: list[Scope] | None = None,
) -> None:
    walked = scopes if scopes is not None else list(traverse_scope(query))
    root_scope = next(scope for scope in walked if scope.is_root)
    query_name = final_query_name(model_name)
    nodes = _root_lineage_nodes(root_scope, dialect)
    for expression in _select_projections(cast(exp.Expression, root_scope.expression)):
        name = expression.alias_or_name
        node = nodes[name]
        ref_qn = _qualified_name(
            query_name,
            _projection_from_table(
                root_scope, expression, default_catalog=default_catalog, dialect=dialect
            ),
            name,
            dialect,
        )
        kind = _ref_kind(cast(exp.Expression, node.expression))
        for child in node.downstream:
            for source_node in _lineage_source_nodes(child):
                source = _lineage_node_qn(
                    model_name,
                    root_scope,
                    source_node,
                    default_catalog=default_catalog,
                    dialect=dialect,
                )
                if source is not None:
                    source_query_name, source_qn = source
                    _append_reference(
                        refs,
                        ref_query_name=query_name,
                        ref_qn=ref_qn,
                        source_query_name=source_query_name,
                        source_qn=source_qn,
                        ref_expression=cast(exp.Expression, node.expression),
                        source_expression=cast(exp.Expression, source_node.expression),
                        dialect=dialect,
                        ref_kind=kind,
                    )


def extract_model_column_references(
    model: Model,
    prepared: PreparedModelQuery | None = None,
    *,
    scopes: list[Scope] | None = None,
) -> list[ExtractedColumnReference]:
    prepared_query = prepared if prepared is not None else prepare_model_query(model)
    refs: list[ExtractedColumnReference] = []
    if prepared_query.qualified is not None:
        model_name = prepared_query.model_name
        dialect = prepared_query.dialect
        default_catalog = prepared_query.default_catalog
        walked = scopes if scopes is not None else list(traverse_scope(prepared_query.qualified))
        for scope in walked:
            if not (scope.is_cte or scope.is_root):
                continue
            parent = scope.expression.parent
            query_base = (
                model_query_name(model_name, parent.alias_or_name)
                if scope.is_cte and parent is not None
                else final_query_name(model_name)
            )
            if scope.is_cte and parent is not None:
                _emit_cte_projection_refs(
                    refs,
                    model_name=model_name,
                    scope=scope,
                    cte_name=parent.alias_or_name,
                    dialect=dialect,
                    default_catalog=default_catalog,
                )
            for branch in _select_scopes(scope):
                _emit_clause_refs(
                    refs,
                    query_base=query_base,
                    scope=branch,
                    dialect=dialect,
                    model_name=model_name,
                    default_catalog=default_catalog,
                )
        _emit_root_lineage_refs(
            refs,
            model_name=model_name,
            query=prepared_query.qualified,
            dialect=dialect,
            default_catalog=default_catalog,
            scopes=walked,
        )
    return refs
