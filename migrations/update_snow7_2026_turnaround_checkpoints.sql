-- Snow Seven 2026, 7 km: two timing points at the far turnaround.
-- Run only after separately confirming the production row and authorizing the DB change.
UPDATE krasmarafon.events
SET checkpoint_distances = JSON_ARRAY(0, 1.75, 5.25, 7)
WHERE id = 119
  AND event_name = 'Снежная семерка'
  AND event_distance = 7.0
  AND event_year = 2026
  AND event_date = '2026-12-06'
  AND checkpoint_distances = JSON_ARRAY(0, 7);

-- Expect ROW_COUNT() = 1, then verify the row and 2025/2 km distances.
