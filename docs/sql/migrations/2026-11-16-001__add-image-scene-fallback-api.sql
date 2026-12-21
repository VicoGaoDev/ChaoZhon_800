-- Add a third image generation API binding as the final fallback after backup.

ALTER TABLE external_api_scene_bindings
  ADD COLUMN fallback_api_config_id INT NULL AFTER backup_api_config_id;
