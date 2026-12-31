-- Store per-attempt provider response summaries for admin video task details.
-- Safe to re-run: the column is added only when it is still missing.

SET @exist := (
  SELECT COUNT(*)
  FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = DATABASE()
    AND TABLE_NAME = 'video_task_api_attempts'
    AND COLUMN_NAME = 'response_preview'
);
SET @sql := IF(
  @exist = 0,
  'ALTER TABLE video_task_api_attempts ADD COLUMN response_preview TEXT NULL',
  'SELECT 1'
);
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;
