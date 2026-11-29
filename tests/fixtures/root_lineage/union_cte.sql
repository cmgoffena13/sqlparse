WITH base AS (
  SELECT customer_id FROM customers
),
combined AS (
  SELECT customer_id AS id FROM base
  UNION ALL
  SELECT customer_id AS id FROM base
)
SELECT c.id AS id
FROM combined AS c
