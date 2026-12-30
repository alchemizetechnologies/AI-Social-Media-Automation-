-- A Reel is a provider publication mode; retain the stored asset classification.
ALTER TABLE media_assets ADD CONSTRAINT uq_media_assets_id_owner UNIQUE (id, owner_user_id);
ALTER TABLE posts DROP CONSTRAINT IF EXISTS fk_posts_owner_media_asset_type;
ALTER TABLE posts ADD CONSTRAINT fk_posts_owner_media_asset FOREIGN KEY (media_asset_id, owner_user_id) REFERENCES media_assets(id, owner_user_id) ON UPDATE RESTRICT ON DELETE RESTRICT;
ALTER TABLE publishing_groups DROP CONSTRAINT IF EXISTS fk_publishing_group_asset;
ALTER TABLE publishing_groups ADD CONSTRAINT fk_publishing_group_asset FOREIGN KEY (media_asset_id, owner_user_id) REFERENCES media_assets(id, owner_user_id) ON UPDATE RESTRICT ON DELETE RESTRICT;
ALTER TABLE facebook_reel_jobs DROP CONSTRAINT IF EXISTS fk_fb_reel_asset;
ALTER TABLE facebook_reel_jobs ADD CONSTRAINT fk_fb_reel_asset FOREIGN KEY (media_asset_id, owner_user_id) REFERENCES media_assets(id, owner_user_id) ON UPDATE RESTRICT ON DELETE RESTRICT;
ALTER TABLE instagram_video_jobs DROP CONSTRAINT IF EXISTS fk_instagram_video_asset;
ALTER TABLE instagram_video_jobs ADD CONSTRAINT fk_instagram_video_asset FOREIGN KEY (asset_id, owner_user_id) REFERENCES media_assets(id, owner_user_id) ON UPDATE RESTRICT ON DELETE RESTRICT;
