import shutil
from pathlib import Path

from src.db import ProjectDB
from src.processor import ProjectProcessor
from src.sqlparse_mcp.macro import get_macro
from src.sqlparse_mcp.model import get_model

CONFIG_MACRO_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "config_macro_usage"


def test_config_block_macros_are_usages(tmp_path: Path) -> None:
    root = tmp_path / "config_macro_usage"
    shutil.copytree(CONFIG_MACRO_FIXTURE, root)
    db = ProjectDB(root)
    try:
        ProjectProcessor(db, root).process(full=True)
        cron = get_macro(db, "macros/schedules.py", "get_cron", include_query_refs=True)
        started = get_macro(db, "macros/schedules.py", "get_start_date", include_query_refs=True)
        cleaned = get_macro(db, "macros/schedules.py", "clean_text", include_query_refs=True)
        model = get_model(db, "shop.subscription_summary")
    finally:
        db.close()
    tree, _, refs = model.partition("## Macro Refs")
    assert "subscription_summary/$CONFIG" in cron
    assert "subscription_summary/$subs" not in cron
    assert "subscription_summary/$CONFIG" in started
    assert "subscription_summary/$subs" in cleaned
    assert "subscription_summary/$CONFIG" not in cleaned
    assert "$CONFIG" not in tree
    assert "  • clean_text\n" in refs
    assert "  • get_cron ($CONFIG)\n" in refs
    assert "  • get_start_date ($CONFIG)\n" in refs
