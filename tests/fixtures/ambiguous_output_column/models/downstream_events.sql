MODEL (
  name app.downstream_events,
  kind FULL
);

WITH downstream_events AS (
  SELECT
    id AS event_fingerprint,
    anonymous_id AS visitor_id
  FROM app.events
)
SELECT
  event_fingerprint,
  visitor_id
FROM downstream_events
