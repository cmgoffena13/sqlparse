from pathlib import Path

from sqlmesh.core.context import Context

from src.parse.parse_utils import project_cwd
from src.parse.signal_utils import signal_locations
from src.parse.sqlmesh_utils import install_parse_only_engine_support
from tests.conftest import FIXTURE_PROJECT


def test_signal_locations_keeps_project_signals_and_drops_builtins() -> None:
    install_parse_only_engine_support()
    with project_cwd(FIXTURE_PROJECT):
        context = Context(paths=FIXTURE_PROJECT, load=False)
        context.load(update_schemas=True)
        locations = signal_locations(context)
    assert set(locations) == {"always_ready"}
    assert (
        locations["always_ready"]["path"]
        == (Path(FIXTURE_PROJECT) / "signals" / "always_ready.py").resolve()
    )
    assert locations["always_ready"]["line_start"] >= 1
    assert locations["always_ready"]["line_end"] >= locations["always_ready"]["line_start"]
