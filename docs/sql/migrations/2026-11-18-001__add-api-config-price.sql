-- Add an optional display price to image, video, and chat API configs.
-- Execute once after 2026-11-16-001__add-image-scene-fallback-api.sql.
-- Startup also adds these columns when they are missing.

ALTER TABLE external_api_configs
  ADD COLUMN price VARCHAR(64) NOT NULL DEFAULT '' AFTER description;

ALTER TABLE video_external_api_configs
  ADD COLUMN price VARCHAR(64) NOT NULL DEFAULT '' AFTER description;

ALTER TABLE chat_external_api_configs
  ADD COLUMN price VARCHAR(64) NOT NULL DEFAULT '' AFTER description;
