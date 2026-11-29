SELECT s.id AS id, s.name AS name
FROM (SELECT id, name FROM t) AS s
