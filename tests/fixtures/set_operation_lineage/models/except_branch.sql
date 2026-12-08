MODEL (
  name shop.except_branch,
  kind FULL
);

SELECT
  order_id
FROM shop.orders_a
EXCEPT DISTINCT
SELECT
  order_id
FROM shop.orders_b
