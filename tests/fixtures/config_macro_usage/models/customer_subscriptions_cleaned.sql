MODEL (
  name shop.customer_subscriptions_cleaned,
  kind FULL
);

SELECT
  1 AS subscription_id,
  1 AS customer_id,
  'active' AS status
