MODEL (
  name app.events,
  kind FULL
);

WITH missing_accounts AS (
  SELECT
    a.anonymous_id,
    m.account_id
  FROM ext_src.events AS a
  LEFT JOIN users.id_lookup AS s
    ON s.anonymous_id = a.anonymous_id
  LEFT JOIN users.accounts AS m
    ON s.canonical_id = m.canonical_id
  WHERE
    a.user_id IS NULL
)
SELECT
  id,
  a.anonymous_id,
  COALESCE(user_id, mi.account_id) AS account_id
FROM ext_src.events AS a
LEFT JOIN missing_accounts AS mi
  ON a.anonymous_id = mi.anonymous_id
