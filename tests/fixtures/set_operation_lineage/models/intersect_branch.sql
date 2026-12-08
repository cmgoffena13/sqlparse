MODEL (
  name shop.intersect_branch,
  kind FULL
);

SELECT
  order_id
FROM shop.orders_a
INTERSECT DISTINCT
SELECT
  order_id
FROM shop.orders_b
