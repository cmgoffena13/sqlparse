MODEL (
  name sushi.email_attribution,
  kind FULL
);

WITH first_beehiiv_attribution AS (
  SELECT
    customer_id AS email,
    customer_id AS attribution_date_et
  FROM raw.customers
), first_iterable_users_attribution AS (
  SELECT
    customer_id AS email,
    customer_id AS attribution_date
  FROM raw.orders
), union_attribution AS (
  SELECT
    email,
    attribution_date_et
  FROM first_beehiiv_attribution
  UNION ALL
  SELECT
    email,
    attribution_date
  FROM first_iterable_users_attribution
)
SELECT
  email,
  attribution_date_et
FROM union_attribution
