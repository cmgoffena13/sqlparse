from src.db import ProjectDB
from src.sqlparse_mcp.format_utils import bullet, omit_default_catalog
from src.sqlparse_mcp.model import _normalize_file_path
from src.sqlparse_mcp.model_utils import default_catalog

_SIGNAL_SQL = """
SELECT
    signals.line_start,
    signals.line_end,
    models.qualified_name
FROM signals
INNER JOIN files
    ON files.id = signals.file_id
LEFT JOIN model_signals
    ON model_signals.signal_name = signals.name
LEFT JOIN models
    ON models.id = model_signals.model_id
WHERE files.path = ?
  AND signals.name = ?
ORDER BY models.qualified_name
"""


def get_signal(
    db: ProjectDB, file_path: str, signal_name: str, include_call_sites: bool = False
) -> str:
    path_key = file_path.strip()
    name = signal_name.strip()
    result = "No file path given; pass a signal file path."
    if path_key and not name:
        result = "No signal name given; pass a signal name."
    if path_key and name:
        path = _normalize_file_path(path_key, db.root)
        rows = list(db.connection.execute(_SIGNAL_SQL, (path, name)))
        result = "No signal found."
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
            if include_call_sites:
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
