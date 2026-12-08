MODEL (
  name shop.three_branch,
  kind FULL
);

SELECT
  order_id
FROM shop.orders_a
UNION ALL
SELECT
  order_id
FROM shop.orders_b
UNION ALL
SELECT
  order_id
FROM shop.orders_c
