MODEL (
  name sushi.custom_demo,
  kind CUSTOM (
    materialization pass_through
  ),
  description 'CUSTOM kind demo for materialization indexing'
);

SELECT
  1 AS id
