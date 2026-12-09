MODEL (
  name shop.subscription_summary,
  kind FULL,
  cron @get_cron('summary'),
  start @get_start_date()
);

WITH subs AS (
  SELECT
    subscription_id,
    customer_id,
    @clean_text(status) AS status
  FROM shop.customer_subscriptions_cleaned
)
SELECT
  subs.subscription_id,
  subs.status
FROM subs
