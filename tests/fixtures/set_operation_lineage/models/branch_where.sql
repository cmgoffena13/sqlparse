MODEL (
  name shop.branch_where,
  kind FULL
);

SELECT
  order_id
FROM shop.orders_a
UNION ALL
SELECT
  1 AS order_id
FROM shop.orders_b
WHERE
  order_id IS NOT NULL
