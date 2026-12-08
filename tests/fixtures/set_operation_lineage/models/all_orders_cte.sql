MODEL (
  name shop.all_orders_cte,
  kind FULL
);

WITH a AS (
  SELECT
    order_id,
    order_date
  FROM shop.orders_a
),
b AS (
  SELECT
    order_id,
    order_date
  FROM shop.orders_b
),
c AS (
  SELECT
    order_id,
    order_date
  FROM shop.orders_c
)
SELECT
  *
FROM a
UNION ALL
SELECT
  *
FROM b
UNION ALL
SELECT
  *
FROM c
