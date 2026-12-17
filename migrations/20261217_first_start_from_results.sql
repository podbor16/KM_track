-- Draft for review. Do not run on production before an approved backup and copy test.
-- A start is a result other than 'Not started'. Manual choices for same-day
-- starts are stored separately from the calculated first event.
-- Apply while imports and edits are paused, so the one-time rebuild has a stable input.

ALTER TABLE clients
    ADD COLUMN first_event_override_id INT UNSIGNED NULL,
    ADD CONSTRAINT fk_clients_first_event_override
        FOREIGN KEY (first_event_override_id) REFERENCES events(id) ON DELETE SET NULL;

-- Operator decisions for list positions 2-9, 11-36. Positions 1 and 10
-- remain unresolved until two merged people can be separated safely.
UPDATE clients SET first_event_override_id = 187
WHERE id IN (18737, 20025, 26287, 26447, 27717, 27775, 28679,
             42339, 42345, 42374, 42393, 42428, 42495, 42538, 42545, 42635,
             44416, 44454, 44463, 44489, 44513, 44515, 44517, 44547,
             44553, 44554, 44569, 44648, 48025);
UPDATE clients SET first_event_override_id = 185 WHERE id = 26543;
UPDATE clients SET first_event_override_id = 186 WHERE id IN (44287, 44342);
UPDATE clients SET first_event_override_id = 158 WHERE id IN (55142, 55153);

DELIMITER $$

DROP PROCEDURE IF EXISTS sp_recompute_client_first_start$$
CREATE PROCEDURE sp_recompute_client_first_start(IN p_client_id INT UNSIGNED)
BEGIN
    DECLARE v_first_date DATE;
    DECLARE v_event_id INT UNSIGNED;
    DECLARE v_override_id INT UNSIGNED;

    IF p_client_id IS NOT NULL THEN
        SET v_override_id = (SELECT first_event_override_id FROM clients WHERE id = p_client_id);
        SELECT MIN(e.event_date) INTO v_first_date
        FROM results r JOIN events e ON e.id = r.event_id
        WHERE r.client_id = p_client_id AND r.race_status <> 'Not started';

        SET v_event_id = NULL;
        IF v_first_date IS NOT NULL THEN
            SELECT IF(COUNT(DISTINCT r.event_id) = 1, MIN(r.event_id),
                      MAX(IF(r.event_id = v_override_id, r.event_id, NULL)))
              INTO v_event_id
            FROM results r JOIN events e ON e.id = r.event_id
            WHERE r.client_id = p_client_id AND r.race_status <> 'Not started'
              AND e.event_date = v_first_date;
        END IF;

        UPDATE clients c LEFT JOIN events e ON e.id = v_event_id
        SET c.first_event_id = v_event_id, c.first_event_name = e.event_name
        WHERE c.id = p_client_id
          AND (NOT (c.first_event_id <=> v_event_id)
               OR NOT (c.first_event_name <=> e.event_name));
    END IF;
END$$

DROP PROCEDURE IF EXISTS sp_assert_first_start_overrides$$
CREATE PROCEDURE sp_assert_first_start_overrides()
BEGIN
    DECLARE v_valid INT;
    SELECT COUNT(*) INTO v_valid
    FROM clients c JOIN tmp_first_starts f ON f.client_id = c.id
    WHERE c.first_event_override_id IS NOT NULL
      AND f.candidate_count > 1 AND f.event_id = c.first_event_override_id;
    IF v_valid <> 34 THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'Expected 34 valid first-start overrides';
    END IF;
END$$

-- The existing BEFORE INSERT lead trigger writes a registration into first_event.
-- Clear that value after insertion; result triggers below own the field thereafter.
DROP TRIGGER IF EXISTS trg_leads_first_start_ai$$
CREATE TRIGGER trg_leads_first_start_ai AFTER INSERT ON leads
FOR EACH ROW FOLLOWS trg_leads_after_insert
BEGIN
    IF NEW.is_new = 1 THEN
        UPDATE clients SET first_event_id = NULL, first_event_name = NULL
        WHERE id = NEW.client_id;
    END IF;
END$$

DROP TRIGGER IF EXISTS trg_results_first_start_ai$$
CREATE TRIGGER trg_results_first_start_ai AFTER INSERT ON results
FOR EACH ROW FOLLOWS trg_results_after_insert
BEGIN
    CALL sp_recompute_client_first_start(NEW.client_id);
END$$

DROP TRIGGER IF EXISTS trg_results_first_start_au$$
CREATE TRIGGER trg_results_first_start_au AFTER UPDATE ON results
FOR EACH ROW
BEGIN
    IF NOT (OLD.client_id <=> NEW.client_id) THEN
        CALL sp_recompute_client_first_start(OLD.client_id);
        CALL sp_recompute_client_first_start(NEW.client_id);
    ELSEIF NOT (OLD.event_id <=> NEW.event_id)
        OR NOT (OLD.race_status <=> NEW.race_status) THEN
        CALL sp_recompute_client_first_start(NEW.client_id);
    END IF;
END$$

DROP TRIGGER IF EXISTS trg_results_first_start_ad$$
CREATE TRIGGER trg_results_first_start_ad AFTER DELETE ON results
FOR EACH ROW FOLLOWS trg_results_after_delete
BEGIN
    CALL sp_recompute_client_first_start(OLD.client_id);
END$$

DROP TRIGGER IF EXISTS trg_events_first_start_au$$
CREATE TRIGGER trg_events_first_start_au AFTER UPDATE ON events
FOR EACH ROW
BEGIN
    DECLARE v_done BOOL DEFAULT FALSE;
    DECLARE v_client_id INT UNSIGNED;
    DECLARE v_event_id INT UNSIGNED;
    DECLARE clients_for_event CURSOR FOR
        SELECT DISTINCT client_id FROM results WHERE event_id = v_event_id;
    DECLARE CONTINUE HANDLER FOR NOT FOUND SET v_done = TRUE;

    IF NOT (OLD.event_date <=> NEW.event_date)
        OR NOT (OLD.event_name <=> NEW.event_name) THEN
        SET v_event_id = NEW.id;
        OPEN clients_for_event;
        read_clients: LOOP
            FETCH clients_for_event INTO v_client_id;
            IF v_done THEN LEAVE read_clients; END IF;
            CALL sp_recompute_client_first_start(v_client_id);
        END LOOP;
        CLOSE clients_for_event;
    END IF;
END$$

DELIMITER ;

-- Rebuild the cache once. Without a confirmed start, or with an unresolved
-- same-day tie, both fields become NULL.
CREATE TEMPORARY TABLE tmp_first_start_dates AS
SELECT r.client_id, MIN(e.event_date) first_date
FROM results r JOIN events e ON e.id = r.event_id
WHERE r.race_status <> 'Not started'
GROUP BY r.client_id;

ALTER TABLE tmp_first_start_dates ADD PRIMARY KEY (client_id);

CREATE TEMPORARY TABLE tmp_first_starts AS
SELECT d.client_id, COUNT(DISTINCT r.event_id) candidate_count,
       IF(COUNT(DISTINCT r.event_id) = 1, MIN(r.event_id),
          MAX(IF(r.event_id = c.first_event_override_id, r.event_id, NULL))) event_id
FROM tmp_first_start_dates d
JOIN clients c ON c.id = d.client_id
JOIN results r ON r.client_id = d.client_id AND r.race_status <> 'Not started'
JOIN events e ON e.id = r.event_id AND e.event_date = d.first_date
GROUP BY d.client_id;

ALTER TABLE tmp_first_starts ADD PRIMARY KEY (client_id);

CALL sp_assert_first_start_overrides();
DROP PROCEDURE sp_assert_first_start_overrides;

SELECT SUM(candidate_count > 1) AS first_day_ties,
       SUM(candidate_count > 1 AND event_id IS NULL) AS unresolved_ties
FROM tmp_first_starts;

SELECT COUNT(*) AS rows_to_change
FROM clients c
LEFT JOIN tmp_first_starts f ON f.client_id = c.id
LEFT JOIN events e ON e.id = f.event_id
WHERE NOT (c.first_event_id <=> f.event_id)
   OR NOT (c.first_event_name <=> e.event_name);

UPDATE clients c
LEFT JOIN tmp_first_starts f ON f.client_id = c.id
LEFT JOIN events e ON e.id = f.event_id
SET c.first_event_id = f.event_id, c.first_event_name = e.event_name
WHERE NOT (c.first_event_id <=> f.event_id)
   OR NOT (c.first_event_name <=> e.event_name);

SELECT COUNT(*) AS remaining_mismatches
FROM clients c
LEFT JOIN tmp_first_starts f ON f.client_id = c.id
LEFT JOIN events e ON e.id = f.event_id
WHERE NOT (c.first_event_id <=> f.event_id)
   OR NOT (c.first_event_name <=> e.event_name);

DROP TEMPORARY TABLE tmp_first_starts;
DROP TEMPORARY TABLE tmp_first_start_dates;
