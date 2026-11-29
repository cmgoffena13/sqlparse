SELECT cat_a, cat_b
FROM src
PIVOT (
  SUM(value) FOR category IN ('a' AS cat_a, 'b' AS cat_b)
)
