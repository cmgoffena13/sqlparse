import sqlite3
from collections import OrderedDict

from src.db import ProjectDB
from src.sqlparse_mcp.format_utils import bullet, gutter_width, omit_default_catalog, path_label
from src.sqlparse_mcp.model_utils import default_catalog

_SEARCH_SQL = """
SELECT
    model_name,
    model_kind,
    query_name,
    column_name,
    bm25(search_fts, 10.0, 0.0, 10.0, 10.0) AS rank
FROM search_fts
WHERE search_fts MATCH ?
ORDER BY rank
LIMIT ?
"""


def _fts_term(token: str) -> str:
    term = f'"{token.replace(chr(34), chr(34) * 2)}"'
    if token.isidentifier():
        term = token
    return term


def _word_clause(word: str) -> str:
    term = _fts_term(word)
    return f"(model_name: {term} OR query_name: {term} OR column_name: {term})"


def build_fts_query(user_input: str) -> str:
    clauses = [_word_clause(word) for word in user_input.split() if word]
    query = ""
    if clauses:
        query = " OR ".join(clauses)
    return query


def search(
    db: ProjectDB,
    query: str,
    limit: int,
    search_models: bool = True,
    search_queries: bool = True,
    search_columns: bool = True,
) -> str:
    stripped = query.strip().replace("-", " ")
    words = [word for word in stripped.split() if word]
    result = "No search text given; pass a non-empty query."
    if words == ["$"]:
        result = "`$` is too broad; be more specific."
    elif words:
        fts_query = build_fts_query(stripped)
        try:
            rows = db.connection.execute(_SEARCH_SQL, (fts_query, limit)).fetchall()
            catalog = default_catalog(db)
            hits: OrderedDict[str, str] = OrderedDict()
            for row in rows:
                model_name = omit_default_catalog(str(row["model_name"]), catalog)
                query_name = str(row["query_name"])
                column_name = omit_default_catalog(str(row["column_name"]), catalog)
                external = " (EXTERNAL)" if str(row["model_kind"]) == "EXTERNAL" else ""
                candidates = (
                    ("models", search_models, f"{path_label(model_name)}{external}"),
                    ("queries", search_queries, f"{path_label(model_name, query_name)}{external}"),
                    (
                        "columns",
                        search_columns,
                        f"{path_label(model_name, query_name, column_name)}{external}",
                    ),
                )
                for section, included, label in candidates:
                    if included and label not in hits:
                        hits[label] = section
                    if len(hits) >= limit:
                        break
                if len(hits) >= limit:
                    break
            models: OrderedDict[str, int] = OrderedDict()
            queries: OrderedDict[str, int] = OrderedDict()
            columns: OrderedDict[str, int] = OrderedDict()
            for rank, (label, section) in enumerate(hits.items(), start=1):
                if section == "models":
                    models[label] = rank
                elif section == "queries":
                    queries[label] = rank
                else:
                    columns[label] = rank
            width = gutter_width([*models.values(), *queries.values(), *columns.values()])
            lines: list[str] = []
            if models:
                lines.extend(["## Models", ""])
                for label, rank in models.items():
                    lines.append(bullet(label, f"#{rank:<{width}} "))
            if queries:
                if lines:
                    lines.append("")
                lines.extend(["## Queries", ""])
                for label, rank in queries.items():
                    lines.append(bullet(label, f"#{rank:<{width}} "))
            if columns:
                if lines:
                    lines.append("")
                lines.extend(["## Columns", ""])
                for label, rank in columns.items():
                    lines.append(bullet(label, f"#{rank:<{width}} "))
            result = "No matches."
            if lines:
                result = "\n".join(lines)
        except sqlite3.OperationalError as e:
            result = f"Search failed for {query!r} ({fts_query!r}): {e}"
    return result
