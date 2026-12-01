from pathlib import Path

from sqlglot import exp

from src.db import ProjectDB
from src.parse.column_lineage import _ref_kind
from src.parse.sqlmesh_utils import column_label
from src.processor import ProjectProcessor
from src.sqlparse_mcp.column_relations import (
    _column_parts_from_qn,
    get_column_relations,
)
from tests.conftest import FIXTURE_PROJECT, memory_fqn

CUSTOMERS_FQN = memory_fqn("sushi.customers")
RAW_CUSTOMERS_FQN = memory_fqn("raw.customers")
CUSTOMERS = "sushi.customers"
CUSTOMER_ORDERS = "sushi.customer_orders"
ORDERS = "sushi.orders"
RAW_CUSTOMERS = "raw.customers"
RAW_ORDERS = "raw.orders"
CUSTOMER_STATUS = "sushi.customer_status"

SHOP_COLUMN_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "shop_column_project"
EXT_ORDERS = "ext_shop.orders"
ORDERS_CLEAN = "shop.orders_clean"
DAILY = "shop.daily"
AMBIGUOUS_OUTPUT_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ambiguous_output_column"


def test_column_parts_from_qn_splits_label_tail() -> None:
    assert _column_parts_from_qn(
        f"{CUSTOMERS_FQN}/$cte/{column_label(RAW_CUSTOMERS_FQN, 'customer_id', 'duckdb')}"
    ) == (
        "memory.raw.customers",
        "customer_id",
    )
    assert _column_parts_from_qn(
        f"{RAW_CUSTOMERS_FQN}/$/{column_label(None, 'customer_id', 'duckdb')}"
    ) == (None, "customer_id")


def test_ref_kind_reserves_alias_for_a_renamed_column() -> None:
    column = exp.column("customer_id", table="s")
    calculated = exp.alias_(exp.Literal.number(1), "amount")
    assert _ref_kind(column) == "select"
    assert _ref_kind(exp.alias_(column, "customer_id")) == "select"
    assert _ref_kind(exp.alias_(column.copy(), "id")) == "alias"
    assert _ref_kind(calculated) == "expression"


def test_column_relations_external_model_has_no_dependencies() -> None:
    db = ProjectDB(FIXTURE_PROJECT)
    try:
        ProjectProcessor(db, FIXTURE_PROJECT).process(full=True)
        dependencies = get_column_relations(db, "raw.customers", "$", "customer_id", "dependencies")
        missing = get_column_relations(db, "raw.customers", "$", "missing", "dependencies")
        dependents = get_column_relations(db, "raw.customers", "$", "customer_id", "dependents")
    finally:
        db.close()
    assert dependencies == ("External model columns have no dependencies, they are the first layer")
    assert missing == "No column found."
    assert "sushi.customers" in dependents


def test_column_relations_dependencies_groups_by_model_and_query() -> None:
    db = ProjectDB(FIXTURE_PROJECT)
    try:
        ProjectProcessor(db, FIXTURE_PROJECT).process(full=True)
        out = get_column_relations(
            db,
            "memory.sushi.customers",
            None,
            "$cte.customer_id",
            "dependencies",
        )
    finally:
        db.close()
    assert out == (
        f"{CUSTOMERS}/$cte/{RAW_CUSTOMERS}.customer_id (J, S, M)\n"
        f"└── {RAW_CUSTOMERS}/$/customer_id (EXTERNAL)\n"
    )


def test_column_relations_marks_external_source_models() -> None:
    db = ProjectDB(FIXTURE_PROJECT)
    try:
        ProjectProcessor(db, FIXTURE_PROJECT).process(full=True)
        out = get_column_relations(
            db,
            "memory.sushi.customers",
            "cte",
            "memory.raw.orders.amount_cents",
            "dependencies",
        )
        final = get_column_relations(db, "raw.customers", "$", "customer_id", "dependents")
        omitted = get_column_relations(db, "raw.customers", None, "customer_id", "dependents")
        named = get_column_relations(db, "raw.customers", "$EXTERNAL", "customer_id", "dependents")
    finally:
        db.close()
    assert final == omitted
    assert named == "No column found."
    assert f"{RAW_ORDERS}/$/amount_cents (EXTERNAL)" in out
    assert f"{RAW_ORDERS}\n" not in out


def test_column_relations_dependents_leave_external_models_unmarked() -> None:
    db = ProjectDB(FIXTURE_PROJECT)
    try:
        ProjectProcessor(db, FIXTURE_PROJECT).process(full=True)
        out = get_column_relations(
            db,
            "memory.raw.orders",
            "$",
            "amount_cents",
            "dependents",
        )
    finally:
        db.close()
    assert CUSTOMERS in out
    assert "(EXTERNAL)" not in out


def test_column_relations_dependents_include_downstream_models() -> None:
    db = ProjectDB(FIXTURE_PROJECT)
    try:
        ProjectProcessor(db, FIXTURE_PROJECT).process(full=True)
        out = get_column_relations(
            db,
            "memory.sushi.customers",
            "$",
            "$cte.customer_id",
            "dependents",
        )
    finally:
        db.close()
    assert out == (
        f"{ORDERS}/$/{CUSTOMERS}.customer_id (J, M)\n"
        f"└── {CUSTOMER_ORDERS}/$/{CUSTOMERS}.customer_id (J, G, S, M)\n"
    )


def test_column_relations_dependents_include_tests_when_requested() -> None:
    db = ProjectDB(FIXTURE_PROJECT)
    try:
        ProjectProcessor(db, FIXTURE_PROJECT).process(full=True)
        out = get_column_relations(
            db,
            "memory.sushi.customers",
            "$",
            "$cte.customer_id",
            "dependents",
            include_tests=True,
        )
    finally:
        db.close()
    assert out == (
        f"{ORDERS}/$/{CUSTOMERS}.customer_id (J, M)\n"
        "├── tests/test_orders.yaml\n"
        "│   • test_orders_exist\n"
        "│   • test_orders_csv\n"
        "│   • test_orders_query\n"
        f"└── {CUSTOMER_ORDERS}/$/{CUSTOMERS}.customer_id (J, G, S, M)\n"
    )
    assert "## Tests" not in out


def test_column_relations_missing_column() -> None:
    db = ProjectDB(FIXTURE_PROJECT)
    try:
        ProjectProcessor(db, FIXTURE_PROJECT).process(full=True)
        out = get_column_relations(
            db,
            "memory.sushi.customers",
            "$",
            "missing_col",
            "dependencies",
        )
    finally:
        db.close()
    assert out == "No column found."


def test_column_relations_customer_status_walks_each_query() -> None:
    db = ProjectDB(FIXTURE_PROJECT)
    try:
        ProjectProcessor(db, FIXTURE_PROJECT).process(full=True)
        final = get_column_relations(
            db,
            "memory.sushi.customer_status",
            "$",
            "$filtered.customer_id",
            "dependencies",
        )
        filtered = get_column_relations(
            db,
            "memory.sushi.customer_status",
            "filtered",
            "$base.customer_id",
            "dependencies",
        )
        base = get_column_relations(
            db,
            "memory.sushi.customer_status",
            "base",
            "memory.raw.customers.id",
            "dependencies",
        )
    finally:
        db.close()
    assert final == (
        f"{CUSTOMER_STATUS}/$filtered/$base.customer_id (A)\n"
        f"└── {CUSTOMER_STATUS}/$base/{RAW_CUSTOMERS}.id (A, M)\n"
        f"    └── {RAW_CUSTOMERS}/$/customer_id (EXTERNAL)\n"
    )
    assert filtered == (
        f"{CUSTOMER_STATUS}/$base/{RAW_CUSTOMERS}.id (A, M)\n"
        f"└── {RAW_CUSTOMERS}/$/customer_id (EXTERNAL)\n"
    )
    assert base == (f"{RAW_CUSTOMERS}/$/customer_id (EXTERNAL)\n")


def test_column_relations_join_column_uses_table_qualified_label() -> None:
    db = ProjectDB(FIXTURE_PROJECT)
    try:
        ProjectProcessor(db, FIXTURE_PROJECT).process(full=True)
        bare = get_column_relations(
            db,
            "sushi.customer_orders",
            "$",
            "customer_id",
            "dependencies",
        )
        unquoted = get_column_relations(
            db,
            "sushi.customer_orders",
            "$",
            "sushi.customers.customer_id",
            "dependencies",
        )
        join_col = get_column_relations(
            db,
            "memory.sushi.customer_orders",
            "$",
            "memory.sushi.customers.customer_id",
            "dependencies",
        )
    finally:
        db.close()
    assert bare == (
        "customer_id matches more than one column. Pass one of:\n"
        f"{CUSTOMERS}.customer_id (J, G, S)\n"
        f"{ORDERS}.customer_id (J)\n"
    )
    assert unquoted == join_col
    assert f"{CUSTOMERS}/$/$cte.customer_id (S)" in join_col
    assert f"{CUSTOMERS}/$cte/{RAW_CUSTOMERS}.customer_id (J, S, M)" in join_col


def test_column_relations_page_past_the_end() -> None:
    db = ProjectDB(FIXTURE_PROJECT)
    try:
        ProjectProcessor(db, FIXTURE_PROJECT).process(full=True)
        missing = get_column_relations(
            db,
            "memory.sushi.customers",
            None,
            "$cte.customer_id",
            "dependents",
            page=2,
        )
    finally:
        db.close()
    assert missing.startswith("No more dependents")


def test_column_relations_accepts_get_query_model_qualified_names() -> None:
    db = ProjectDB(SHOP_COLUMN_FIXTURE)
    try:
        ProjectProcessor(db, SHOP_COLUMN_FIXTURE).process(full=True)
        bare = get_column_relations(db, ORDERS_CLEAN, "$", "event_date_et", "dependencies")
        model_qualified = get_column_relations(
            db, ORDERS_CLEAN, "$", f"{ORDERS_CLEAN}.event_date_et", "dependencies"
        )
        source_original = get_column_relations(
            db, ORDERS_CLEAN, "$", f"{EXT_ORDERS}.event_date", "dependencies"
        )
        source_aliased = get_column_relations(
            db, ORDERS_CLEAN, "$", f"{EXT_ORDERS}.event_date_et", "dependencies"
        )
        customer_id = get_column_relations(db, ORDERS_CLEAN, "$", "customer_id", "dependencies")
        order_id = get_column_relations(db, ORDERS_CLEAN, "$", "id", "dependencies")
        article = get_column_relations(db, ORDERS_CLEAN, "$", "article_section", "dependencies")
        external_bare = get_column_relations(db, EXT_ORDERS, "$", "event_date", "dependents")
        external_qualified = get_column_relations(
            db, EXT_ORDERS, "$", f"{EXT_ORDERS}.event_date", "dependents"
        )
        daily = get_column_relations(db, DAILY, "$", "event_date_et", "dependencies")
    finally:
        db.close()
    expected_event_date = f"{EXT_ORDERS}/$/event_date (EXTERNAL)\n"
    assert bare == expected_event_date
    assert model_qualified == expected_event_date
    assert source_original == expected_event_date
    assert source_aliased == expected_event_date
    assert customer_id == f"{EXT_ORDERS}/$/user_id (EXTERNAL)\n"
    assert order_id == f"{EXT_ORDERS}/$/id (EXTERNAL)\n"
    assert f"{EXT_ORDERS}/$/event_data_article_section (EXTERNAL)" in article
    assert f"{EXT_ORDERS}/$/event (EXTERNAL)" in article
    assert external_bare == external_qualified
    assert external_bare == (
        f"{ORDERS_CLEAN}/$/{EXT_ORDERS}.event_date (W, M)\n"
        f"{ORDERS_CLEAN}/$/{EXT_ORDERS}.event_date_et (A, M)\n"
        f"└── {DAILY}\n"
    )
    assert daily == (
        f"{ORDERS_CLEAN}/$/{EXT_ORDERS}.event_date_et (A, M)\n"
        f"└── {EXT_ORDERS}/$/event_date (EXTERNAL)\n"
    )


def test_column_relations_dependents_keep_selected_anonymous_id() -> None:
    db = ProjectDB(AMBIGUOUS_OUTPUT_FIXTURE)
    try:
        ProjectProcessor(db, AMBIGUOUS_OUTPUT_FIXTURE).process(full=True)
        anonymous_id = get_column_relations(
            db,
            "app.events",
            "$",
            "ext_src.events.anonymous_id",
            "dependents",
        )
        bare = get_column_relations(db, "app.events", "$", "anonymous_id", "dependents")
        bare_dependencies = get_column_relations(
            db, "app.events", "$", "anonymous_id", "dependencies"
        )
        event_id = get_column_relations(db, "app.events", "$", "id", "dependents")
    finally:
        db.close()
    assert anonymous_id == (
        "app.downstream_events/$downstream_events/app.events.visitor_id (A, M)\n"
        "\n"
        "app.page_summary/$event_counts/app.events.total_users (E, M)\n"
    )
    assert bare == anonymous_id
    assert bare_dependencies == (
        "anonymous_id matches more than one column. Pass one of:\n"
        "$missing_accounts.anonymous_id (J)\n"
        "ext_src.events.anonymous_id (J, S)\n"
    )
    assert event_id == (
        "app.downstream_events/$downstream_events/app.events.event_fingerprint (A, M)\n"
        "\n"
        "app.page_summary/$event_counts/app.events.total_events (E, M)\n"
    )


def test_column_relations_alias_resolves_to_source_column() -> None:
    db = ProjectDB(AMBIGUOUS_OUTPUT_FIXTURE)
    try:
        ProjectProcessor(db, AMBIGUOUS_OUTPUT_FIXTURE).process(full=True)
        alias = get_column_relations(db, "app.events", "$", "mi.anonymous_id", "dependents")
        alias_dependencies = get_column_relations(
            db, "app.events", "$", "mi.anonymous_id", "dependencies"
        )
        cte = get_column_relations(
            db, "app.events", "$", "missing_accounts.anonymous_id", "dependents"
        )
        cte_dependencies = get_column_relations(
            db, "app.events", "$", "missing_accounts.anonymous_id", "dependencies"
        )
        table_alias = get_column_relations(db, "app.events", "$", "a.anonymous_id", "dependents")
        selected = get_column_relations(
            db, "app.events", "$", "ext_src.events.anonymous_id", "dependents"
        )
        lookup = get_column_relations(
            db, "app.events", "$missing_accounts", "s.anonymous_id", "dependencies"
        )
        lookup_source = get_column_relations(
            db, "app.events", "$missing_accounts", "users.id_lookup.anonymous_id", "dependencies"
        )
        account = get_column_relations(db, "app.events", "$", "account_id", "dependents")
    finally:
        db.close()
    assert alias == cte == "No relations."
    assert alias_dependencies == cte_dependencies
    assert "ext_src.events/$/anonymous_id (EXTERNAL)" in alias_dependencies
    assert table_alias == selected
    assert lookup == lookup_source
    assert account == "No relations."


def test_column_from_table_alias_is_stored() -> None:
    db = ProjectDB(AMBIGUOUS_OUTPUT_FIXTURE)
    try:
        ProjectProcessor(db, AMBIGUOUS_OUTPUT_FIXTURE).process(full=True)
        rows = db.connection.execute(
            """
            SELECT
                queries.name AS query_name,
                columns.name,
                columns.column_name,
                columns.from_table_alias,
                columns.is_select
            FROM columns
            INNER JOIN models ON models.id = columns.model_id
            INNER JOIN queries ON queries.id = columns.query_id
            WHERE models.qualified_name LIKE '%app.events'
            """
        ).fetchall()
    finally:
        db.close()
    stored = {
        (row["query_name"], row["column_name"], row["is_select"]): row["from_table_alias"]
        for row in rows
    }
    assert stored[("$", "$missing_accounts.anonymous_id", 0)] == "mi"
    assert stored[("$", "memory.ext_src.events.anonymous_id", 1)] == "a"
    assert stored[("$missing_accounts", "memory.users.id_lookup.anonymous_id", 0)] == "s"
    assert stored[("$", "account_id", 1)] is None


def test_column_from_table_alias_skips_source_names() -> None:
    db = ProjectDB(FIXTURE_PROJECT)
    try:
        ProjectProcessor(db, FIXTURE_PROJECT).process(full=True)
        rows = db.connection.execute(
            """
            SELECT
                models.qualified_name AS model_name,
                queries.name AS query_name,
                columns.from_table,
                columns.from_table_alias
            FROM columns
            INNER JOIN models ON models.id = columns.model_id
            INNER JOIN queries ON queries.id = columns.query_id
            """
        ).fetchall()
    finally:
        db.close()
    grouped: dict[tuple[str, str, str | None], set[str | None]] = {}
    for row in rows:
        key = (str(row["model_name"]), str(row["query_name"]), row["from_table"])
        grouped.setdefault(key, set()).add(row["from_table_alias"])
    customers = CUSTOMERS_FQN
    orders = memory_fqn("sushi.orders")
    raw_orders = memory_fqn("raw.orders")
    status = memory_fqn("sushi.customer_status")
    customer_orders = memory_fqn("sushi.customer_orders")
    assert grouped[(customers, "$cte", RAW_CUSTOMERS_FQN)] == {"s"}
    assert grouped[(customers, "$cte", raw_orders)] == {"o"}
    assert grouped[(customers, "$", "$cte")] == {None}
    assert grouped[(orders, "$", raw_orders)] == {"orders"}
    assert grouped[(orders, "$", customers)] == {"customers"}
    assert grouped[(customer_orders, "$", orders)] == {"orders"}
    assert grouped[(status, "$base", RAW_CUSTOMERS_FQN)] == {None}
    assert grouped[(status, "$", "$filtered")] == {None}
