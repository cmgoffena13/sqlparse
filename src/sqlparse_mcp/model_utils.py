import sqlite3
from pathlib import Path

from src.db import ProjectDB
from src.parse.column_lineage import FINAL_QUERY
from src.parse.sqlmesh_utils import normalized_column_name, normalized_model_name

_MODEL_BY_QN_SQL = "SELECT qualified_name, kind FROM models WHERE qualified_name = ?"

_MODEL_QNS_BY_FILE_SQL = """
SELECT models.qualified_name, models.kind
FROM models
INNER JOIN files
    ON files.id = models.file_id
WHERE files.path = ?
ORDER BY models.qualified_name
"""

_DEFAULT_CATALOG_SQL = """
SELECT project_gateways.catalog_name
FROM project_gateways
WHERE project_gateways.is_default
"""

_GATEWAYS_SQL = """
SELECT DISTINCT
    project_gateways.catalog_name,
    project_gateways.dialect
FROM project_gateways
"""

_COLUMN_RESOLVE_SQL = """
SELECT
    columns.id,
    columns.name,
    columns.column_name,
    columns.from_table_alias,
    project_gateways.catalog_name,
    project_gateways.dialect
FROM columns
INNER JOIN queries
    ON queries.id = columns.query_id
INNER JOIN models
    ON models.id = columns.model_id
INNER JOIN project_gateways
    ON project_gateways.id = models.gateway_id
WHERE models.qualified_name = ?
  AND queries.name = ?
"""

_NOT_FOUND = (
    "No model found; pass catalog.schema.table unquoted "
    "(schema.table uses the gateway default catalog)."
)

_AMBIGUOUS_PATH = "File contains more than one model; pass a model name."

_EMPTY_MODEL = "No model given; pass a model name or file path."

_FILE_SUFFIXES = frozenset({".sql", ".py", ".yaml", ".yml"})


def model_not_found_message() -> str:
    return _NOT_FOUND


def ambiguous_model_path_message() -> str:
    return _AMBIGUOUS_PATH


def empty_model_message() -> str:
    return _EMPTY_MODEL


def is_model_file_path(value: str) -> bool:
    key = value.strip().replace("\\", "/")
    path = Path(key)
    return path.is_absolute() or "/" in key or path.suffix.lower() in _FILE_SUFFIXES


def normalize_file_path(path: str, root: Path) -> str:
    value = Path(path.strip())
    normalized = value.as_posix()
    if value.is_absolute():
        normalized = value.resolve().relative_to(root.resolve()).as_posix()
    elif normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def default_catalog(db: ProjectDB) -> str | None:
    row = db.connection.execute(_DEFAULT_CATALOG_SQL).fetchone()
    return None if row is None else str(row["catalog_name"])


def resolve_model_qualified_name_on(
    connection: sqlite3.Connection, name: str
) -> tuple[str, str] | None:
    key = name.strip()
    resolved: tuple[str, str] | None = None
    row = connection.execute(_MODEL_BY_QN_SQL, (key,)).fetchone()
    if row is not None:
        resolved = (str(row["qualified_name"]), str(row["kind"]))
    if resolved is None:
        for gateway in connection.execute(_GATEWAYS_SQL):
            candidate = normalized_model_name(key, gateway["catalog_name"], gateway["dialect"])
            if candidate != key:
                hit = connection.execute(_MODEL_BY_QN_SQL, (candidate,)).fetchone()
                if hit is not None:
                    resolved = (str(hit["qualified_name"]), str(hit["kind"]))
                    break
    return resolved


def resolve_model_qualified_name(db: ProjectDB, name: str) -> str | None:
    found = resolve_model_qualified_name_on(db.connection, name)
    return None if found is None else found[0]


def resolve_models_for_input(db: ProjectDB, model: str) -> list[tuple[str, str]]:
    key = model.strip()
    models: list[tuple[str, str]] = []
    if key and is_model_file_path(key):
        path = normalize_file_path(key, db.root)
        models = [
            (str(row["qualified_name"]), str(row["kind"]))
            for row in db.connection.execute(_MODEL_QNS_BY_FILE_SQL, (path,))
        ]
    elif key:
        found = resolve_model_qualified_name_on(db.connection, key)
        if found is not None:
            models = [found]
    return models


def resolve_column_ids(
    db: ProjectDB,
    model_qualified_name: str,
    query_relative: str,
    column_input: str,
) -> list[int]:
    key = column_input.strip()
    rows = list(db.connection.execute(_COLUMN_RESOLVE_SQL, (model_qualified_name, query_relative)))
    labels = {key}
    names = {key}
    aliases: set[tuple[str, str]] = set()
    if rows:
        catalog = rows[0]["catalog_name"]
        dialect = rows[0]["dialect"]
        normalized = normalized_column_name(key, catalog, dialect)
        labels.add(normalized)
        for candidate in {key, normalized}:
            if "." not in candidate:
                continue
            left, _, right = candidate.rpartition(".")
            if "." not in left and not left.startswith(FINAL_QUERY):
                labels.add(normalized_column_name(f"{FINAL_QUERY}{left}.{right}", catalog, dialect))
                aliases.add((left, right))
            table = left
            if left and not left.startswith("$"):
                table = normalized_model_name(left, catalog, dialect)
            if table == model_qualified_name:
                names.add(right)
                names.add(normalized_column_name(right, catalog, dialect))
    return [
        int(row["id"])
        for row in rows
        if str(row["column_name"]) in labels
        or str(row["name"]) in names
        or (
            row["from_table_alias"] is not None
            and (str(row["from_table_alias"]), str(row["name"])) in aliases
        )
    ]
