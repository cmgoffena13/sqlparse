MODEL (
  name shop.plain,
  kind FULL
);

SELECT
  order_id,
  order_date
FROM shop.orders_a
