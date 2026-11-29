from src.db import ProjectDB
from src.processor import ProjectProcessor
from src.sqlparse_mcp.signal import get_signal
from tests.conftest import FIXTURE_PROJECT

_SIGNAL = (
    "L5 | @signal()\n"
    "L6 | def always_ready(batch: DatetimeRanges, snapshot, context) -> bool:\n"
    "L7 |     return True\n"
)

_SIGNAL_WITH_SITES = (
    "L5 | @signal()\n"
    "L6 | def always_ready(batch: DatetimeRanges, snapshot, context) -> bool:\n"
    "L7 |     return True\n"
    "\n"
    "## Models\n"
    "\n"
    "  • sushi.customers\n"
)


def test_get_signal_returns_the_named_signal_with_line_numbers() -> None:
    db = ProjectDB(FIXTURE_PROJECT)
    try:
        ProjectProcessor(db, FIXTURE_PROJECT).process(full=True)
        out = get_signal(db, "signals/always_ready.py", "always_ready")
        with_sites = get_signal(
            db,
            "signals/always_ready.py",
            "always_ready",
            include_model_refs=True,
        )
        missing = get_signal(db, "signals/always_ready.py", "missing")
    finally:
        db.close()
    assert out == _SIGNAL
    assert with_sites == _SIGNAL_WITH_SITES
    assert missing == "No signal found."
