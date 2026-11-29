from src.db import ProjectDB
from src.processor import ProjectProcessor
from tests.conftest import FIXTURE_PROJECT, memory_fqn

CUSTOM_DEMO_FQN = memory_fqn("sushi.custom_demo")


def test_sync_indexes_materializations_and_model_links() -> None:
    db = ProjectDB(FIXTURE_PROJECT)
    try:
        ProjectProcessor(db, FIXTURE_PROJECT).process(full=True)
        materializations = {
            str(row["name"]): dict(row)
            for row in db.fetch(
                "SELECT id, file_id, name, line_start, line_end, snapshot_hash "
                "FROM materializations"
            )
        }
        materialization_file = db.fetch(
            "SELECT id FROM files WHERE path = ?",
            ("materializations/pass_through.py",),
        )[0]
        model_id = db.fetch(
            "SELECT id FROM models WHERE qualified_name = ?",
            (CUSTOM_DEMO_FQN,),
        )[0]["id"]
        model_materializations = {
            (str(row["materialization_name"]), int(row["model_id"]))
            for row in db.fetch("SELECT materialization_name, model_id FROM model_materializations")
        }
    finally:
        db.close()
    assert set(materializations) == {"pass_through"}
    assert materializations["pass_through"]["file_id"] == materialization_file["id"]
    assert materializations["pass_through"]["line_start"] == 4
    assert materializations["pass_through"]["line_end"] == 16
    assert materializations["pass_through"]["snapshot_hash"]
    assert model_materializations == {("pass_through", model_id)}
