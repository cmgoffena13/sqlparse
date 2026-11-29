from pathlib import Path

from sqlmesh.core.context import Context

from src.parse.materialization_utils import materialization_locations
from src.parse.parse_utils import project_cwd
from src.parse.sqlmesh_utils import install_parse_only_engine_support
from tests.conftest import FIXTURE_PROJECT


def test_materialization_locations_keeps_project_classes_and_drops_builtins() -> None:
    install_parse_only_engine_support()
    with project_cwd(FIXTURE_PROJECT):
        context = Context(paths=FIXTURE_PROJECT, load=False)
        context.load(update_schemas=True)
        locations = materialization_locations(context)
    assert set(locations) == {"pass_through"}
    assert (
        locations["pass_through"]["path"]
        == (Path(FIXTURE_PROJECT) / "materializations" / "pass_through.py").resolve()
    )
    assert locations["pass_through"]["line_start"] >= 1
    assert locations["pass_through"]["line_end"] >= locations["pass_through"]["line_start"]
