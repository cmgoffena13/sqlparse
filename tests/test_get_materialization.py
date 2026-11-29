from src.db import ProjectDB
from src.processor import ProjectProcessor
from src.sqlparse_mcp.materialization import get_materialization
from tests.conftest import FIXTURE_PROJECT

_MATERIALIZATION = (
    "L4  | class PassThroughMaterialization(CustomMaterialization):\n"
    'L5  |     NAME = "pass_through"\n'
    "L6  | \n"
    "L7  |     def insert(\n"
    "L8  |         self,\n"
    "L9  |         table_name,\n"
    "L10 |         query_or_df,\n"
    "L11 |         model,\n"
    "L12 |         is_first_insert,\n"
    "L13 |         render_kwargs,\n"
    "L14 |         **kwargs,\n"
    "L15 |     ):\n"
    "L16 |         return None\n"
)

_MATERIALIZATION_WITH_SITES = (
    "L4  | class PassThroughMaterialization(CustomMaterialization):\n"
    'L5  |     NAME = "pass_through"\n'
    "L6  | \n"
    "L7  |     def insert(\n"
    "L8  |         self,\n"
    "L9  |         table_name,\n"
    "L10 |         query_or_df,\n"
    "L11 |         model,\n"
    "L12 |         is_first_insert,\n"
    "L13 |         render_kwargs,\n"
    "L14 |         **kwargs,\n"
    "L15 |     ):\n"
    "L16 |         return None\n"
    "\n"
    "## Models\n"
    "\n"
    "  • sushi.custom_demo\n"
)


def test_get_materialization_returns_the_named_materialization_with_line_numbers() -> None:
    db = ProjectDB(FIXTURE_PROJECT)
    try:
        ProjectProcessor(db, FIXTURE_PROJECT).process(full=True)
        out = get_materialization(db, "materializations/pass_through.py", "pass_through")
        with_sites = get_materialization(
            db,
            "materializations/pass_through.py",
            "pass_through",
            include_call_sites=True,
        )
        missing = get_materialization(db, "materializations/pass_through.py", "missing")
    finally:
        db.close()
    assert out == _MATERIALIZATION
    assert with_sites == _MATERIALIZATION_WITH_SITES
    assert missing == "No materialization found."
