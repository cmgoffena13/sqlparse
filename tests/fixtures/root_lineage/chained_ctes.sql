WITH a AS (
  SELECT id, name FROM src
),
b AS (
  SELECT id, name FROM a
),
c AS (
  SELECT id, name FROM b
)
SELECT c.id AS id, c.name AS name
FROM c
