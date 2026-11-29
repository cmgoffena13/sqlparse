from src.db import ProjectDB
from src.sqlparse_mcp.format_utils import bullet, omit_default_catalog
from src.sqlparse_mcp.model import _normalize_file_path
from src.sqlparse_mcp.model_utils import default_catalog

_MATERIALIZATION_SQL = """
SELECT
    materializations.line_start,
    materializations.line_end,
    models.qualified_name
FROM materializations
INNER JOIN files
    ON files.id = materializations.file_id
LEFT JOIN model_materializations
    ON model_materializations.materialization_name = materializations.name
LEFT JOIN models
    ON models.id = model_materializations.model_id
WHERE files.path = ?
  AND materializations.name = ?
ORDER BY models.qualified_name
"""


def get_materialization(
    db: ProjectDB, file_path: str, materialization_name: str, include_model_refs: bool = False
) -> str:
    path_key = file_path.strip()
    name = materialization_name.strip()
    result = "No file path given; pass a materialization file path."
    if path_key and not name:
        result = "No materialization name given; pass a materialization name."
    if path_key and name:
        path = _normalize_file_path(path_key, db.root)
        rows = list(db.connection.execute(_MATERIALIZATION_SQL, (path, name)))
        result = "No materialization found."
        if rows:
            text = (db.root / path).read_text(encoding="utf-8")
            start = int(rows[0]["line_start"])
            end = int(rows[0]["line_end"])
            gutter = len(str(end))
            body = [
                f"L{lineno:<{gutter}} | {line}"
                for lineno, line in enumerate(text.splitlines()[start - 1 : end], start)
            ]
            lines = list(body)
            if include_model_refs:
                catalog = default_catalog(db)
                models = [
                    omit_default_catalog(str(row["qualified_name"]), catalog)
                    for row in rows
                    if row["qualified_name"] is not None
                ]
                if models:
                    lines.extend(["", "## Models", "", *[bullet(model) for model in models]])
            result = "\n".join(lines) + "\n"
    return result
