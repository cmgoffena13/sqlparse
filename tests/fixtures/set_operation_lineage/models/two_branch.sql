MODEL (
  name shop.two_branch,
  kind FULL
);

SELECT
  order_id
FROM shop.orders_a
UNION ALL
SELECT
  order_id
FROM shop.orders_b
