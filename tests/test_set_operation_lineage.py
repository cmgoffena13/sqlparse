import shutil
from pathlib import Path

from sqlmesh.core.context import Context

from src.db import ProjectDB
from src.parse.model_utils import model_qualified_name
from src.parse.sqlmesh_utils import install_parse_only_engine_support, normalized_model_name
from src.processor import ProjectProcessor
from src.sqlparse_mcp.column_relations import get_column_relations
from src.sqlparse_mcp.model import get_model
from src.sqlparse_mcp.model_relations import get_model_relations

SET_OPERATION_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "set_operation_lineage"


def _sqlmesh_dependencies(context: Context) -> dict[str, set[str]]:
    return {
        model_qualified_name(model): {
            normalized_model_name(dependency, model.default_catalog, model.dialect)
            for dependency in model.depends_on
        }
        for model in context.models.values()
    }


def _indexed_dependencies(db: ProjectDB) -> dict[str, set[str]]:
    dependencies: dict[str, set[str]] = {}
    for row in db.fetch(
        """
        SELECT
            ref_models.qualified_name AS model_name,
            source_models.qualified_name AS dependency_name
        FROM column_lineage AS lineage
        INNER JOIN models AS ref_models
            ON ref_models.id = lineage.ref_column_model_id
        INNER JOIN models AS source_models
            ON source_models.id = lineage.source_models_id
        WHERE lineage.ref_column_model_id != lineage.source_models_id
        """
    ):
        dependencies.setdefault(str(row["model_name"]), set()).add(str(row["dependency_name"]))
    return dependencies


def test_set_operation_dependencies_match_sqlmesh_depends_on(tmp_path: Path) -> None:
    root = tmp_path / "set_operation_lineage"
    shutil.copytree(SET_OPERATION_FIXTURE, root)
    install_parse_only_engine_support()
    context = Context(paths=root)
    expected = _sqlmesh_dependencies(context)
    db = ProjectDB(root)
    try:
        ProjectProcessor(db, root).process(full=True)
        actual = _indexed_dependencies(db)
        two_branch = get_column_relations(db, "shop.two_branch", None, "order_id", "dependencies")
        union_in_cte = get_column_relations(
            db, "shop.union_in_cte", None, "order_id", "dependencies"
        )
        header = get_model(db, "shop.two_branch")
        dependents = get_model_relations(db, "shop.orders_b", "dependents")
    finally:
        db.close()
    diff = {
        name: (
            sorted(expected[name] - actual.get(name, set())),
            sorted(actual.get(name, set()) - expected[name]),
        )
        for name in expected
        if expected[name] != actual.get(name, set())
    }
    assert diff == {}
    assert "shop.orders_a" in two_branch
    assert "shop.orders_b" in two_branch
    assert "shop.orders_a" in union_in_cte
    assert "shop.orders_b" in union_in_cte
    assert "Direct Model Dependencies: 2" in header
    assert "(1S, 2M)" in header
    assert "shop.two_branch" in dependents
    assert "shop.union_in_cte" in dependents
    assert "shop.union_mixed" in dependents
    assert "shop.all_orders_cte" in dependents
