MODEL (
  name shop.subquery_union,
  kind FULL
);

SELECT
  order_id
FROM (
  SELECT
    order_id
  FROM shop.orders_a
  UNION ALL
  SELECT
    order_id
  FROM shop.orders_b
) AS combined
