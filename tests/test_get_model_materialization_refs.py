from src.db import ProjectDB
from src.processor import ProjectProcessor
from src.sqlparse_mcp.model import get_model
from tests.conftest import FIXTURE_PROJECT


def test_get_model_lists_materialization_refs_for_custom_kind() -> None:
    db = ProjectDB(FIXTURE_PROJECT)
    try:
        ProjectProcessor(db, FIXTURE_PROJECT).process(full=True)
        out = get_model(db, "sushi.custom_demo")
    finally:
        db.close()
    assert "## Materialization Refs\n" in out
    assert "materializations/pass_through.py\n" in out
    assert "  • pass_through\n" in out
