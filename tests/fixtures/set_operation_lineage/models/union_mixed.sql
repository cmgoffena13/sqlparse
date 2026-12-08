MODEL (
  name shop.union_mixed,
  kind FULL
);

WITH a AS (
  SELECT
    order_id
  FROM shop.orders_a
)
SELECT
  order_id
FROM a
UNION ALL
SELECT
  order_id
FROM shop.orders_b
