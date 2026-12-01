from src.db import ProjectDB
from src.processor import ProjectProcessor
from src.sqlparse_mcp.model import get_model
from src.sqlparse_mcp.model_relations import get_model_relations
from src.sqlparse_mcp.model_utils import (
    ambiguous_model_path_message,
    resolve_models_for_input,
)
from tests.conftest import FIXTURE_PROJECT, memory_fqn

CUSTOMERS_FQN = memory_fqn("sushi.customers")
RAW_CUSTOMERS_FQN = memory_fqn("raw.customers")
RAW_ORDERS_FQN = memory_fqn("raw.orders")


def test_resolve_models_for_input_accepts_name_and_path() -> None:
    db = ProjectDB(FIXTURE_PROJECT)
    try:
        ProjectProcessor(db, FIXTURE_PROJECT).process(full=True)
        by_name = resolve_models_for_input(db, "sushi.customers")
        by_path = resolve_models_for_input(db, "models/customers.sql")
        ambiguous = resolve_models_for_input(db, "external_models.yaml")
        missing_path = resolve_models_for_input(db, "models/missing.sql")
        missing_name = resolve_models_for_input(db, "sushi.missing")
    finally:
        db.close()
    assert by_name == [(CUSTOMERS_FQN, "FULL")]
    assert by_path == [(CUSTOMERS_FQN, "FULL")]
    assert set(ambiguous) == {
        (RAW_CUSTOMERS_FQN, "EXTERNAL"),
        (RAW_ORDERS_FQN, "EXTERNAL"),
    }
    assert missing_path == []
    assert missing_name == []


def test_get_model_relations_resolves_a_model_file_path() -> None:
    db = ProjectDB(FIXTURE_PROJECT)
    try:
        ProjectProcessor(db, FIXTURE_PROJECT).process(full=True)
        by_name = get_model_relations(db, "sushi.customers", "dependents")
        by_path = get_model_relations(db, "models/customers.sql", "dependents")
        ambiguous = get_model_relations(db, "external_models.yaml", "dependents")
    finally:
        db.close()
    assert by_path == by_name
    assert ambiguous == ambiguous_model_path_message()


def test_get_model_rejects_ambiguous_model_paths() -> None:
    db = ProjectDB(FIXTURE_PROJECT)
    try:
        ProjectProcessor(db, FIXTURE_PROJECT).process(full=True)
        out = get_model(db, "external_models.yaml")
    finally:
        db.close()
    assert out == ambiguous_model_path_message()
