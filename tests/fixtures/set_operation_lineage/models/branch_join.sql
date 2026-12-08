MODEL (
  name shop.branch_join,
  kind FULL
);

SELECT
  orders_a.order_id
FROM shop.orders_a
INNER JOIN shop.orders_c
  ON orders_a.order_id = orders_c.order_id
UNION ALL
SELECT
  order_id
FROM shop.orders_b
