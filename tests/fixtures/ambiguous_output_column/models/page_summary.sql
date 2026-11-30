MODEL (
  name app.page_summary,
  kind FULL
);

WITH event_counts AS (
  SELECT
    COUNT(d.id) AS total_events,
    COUNT(DISTINCT d.anonymous_id) AS total_users
  FROM app.events AS d
)
SELECT
  total_events,
  total_users
FROM event_counts
