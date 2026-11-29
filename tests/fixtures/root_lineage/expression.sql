SELECT t.id + u.id AS both_id
FROM t
INNER JOIN u
  ON t.id = u.id
