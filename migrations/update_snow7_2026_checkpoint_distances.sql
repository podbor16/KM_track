-- Снежная семерка 2026, 7 км: по сообщению пользователя
-- промежуточной отметки 3,5 км в этом году не будет.
-- Меняем только event_id=119; архив 2025 и дистанцию 2 км не трогаем.
-- Применять отдельно после подтверждения изменения production БД.

UPDATE krasmarafon.events
SET checkpoint_distances = JSON_ARRAY(0, 7)
WHERE id = 119
  AND event_name = 'Снежная семерка'
  AND event_distance = 7.0
  AND event_year = 2026
  AND event_date = '2026-12-06'
  AND checkpoint_distances = JSON_ARRAY(0, 3.5, 7);

-- Ожидается ROW_COUNT() = 1; затем проверить:
-- SELECT id, checkpoint_distances FROM krasmarafon.events WHERE id = 119;
