MODEL (
  name shop.union_in_cte,
  kind FULL
);

WITH combined AS (
  SELECT
    order_id
  FROM shop.orders_a
  UNION ALL
  SELECT
    order_id
  FROM shop.orders_b
)
SELECT
  order_id
FROM combined
