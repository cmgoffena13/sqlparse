MODEL (
  name shop.union_distinct,
  kind FULL
);

SELECT
  order_id
FROM shop.orders_a
UNION DISTINCT
SELECT
  order_id
FROM shop.orders_b
