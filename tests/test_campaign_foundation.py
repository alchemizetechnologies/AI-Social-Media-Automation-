import unittest
from pathlib import Path

from campaign_schemas import CampaignCreate
from database import Base
import models
from models import Campaign, CampaignPost


class CampaignFoundationTests(unittest.TestCase):
    def test_schema_accepts_aware_range_and_strips_name(self):
        value = CampaignCreate(name="  Launch  ", start_date="2027-01-01T00:00:00Z", end_date="2027-01-02T00:00:00Z")
        self.assertEqual(value.name, "Launch")
        self.assertIsNotNone(value.start_date.tzinfo)

    def test_schema_rejects_invalid_range_and_empty_name(self):
        with self.assertRaises(ValueError):
            CampaignCreate(name="x", start_date="2027-01-02T00:00:00Z", end_date="2027-01-01T00:00:00Z")
        with self.assertRaises(ValueError):
            CampaignCreate(name="   ", start_date="2027-01-01T00:00:00Z", end_date="2027-01-02T00:00:00Z")

    def test_models_have_owner_aware_constraints(self):
        campaign_constraints = {c.name for c in Campaign.__table__.constraints}
        post_constraints = {c.name for c in CampaignPost.__table__.constraints}
        group_constraints = {c.name for c in models.PublishingGroup.__table__.constraints}
        self.assertIn("ck_campaigns_date_range", campaign_constraints)
        self.assertIn("uq_campaign_posts_campaign_group", post_constraints)
        self.assertIn("fk_campaign_posts_campaign_owner", post_constraints)
        self.assertIn("fk_campaign_posts_post_owner", post_constraints)
        self.assertIn("fk_campaign_posts_group_owner", post_constraints)
        self.assertIn("uq_publishing_id_owner", group_constraints)
        self.assertFalse(CampaignPost.__table__.c.publishing_group_id.nullable)

    def test_migration_is_offline_and_contains_required_contract(self):
        sql = Path(__file__).parents[1].joinpath("migrations/postgres/018_add_campaign_management.sql").read_text()
        self.assertIn("CREATE TABLE public.campaigns", sql)
        self.assertIn("CREATE TABLE public.campaign_posts", sql)
        self.assertIn("FOREIGN KEY (campaign_id, owner_user_id)", sql)
        self.assertIn("FOREIGN KEY (post_id, owner_user_id)", sql)
        self.assertIn("FOREIGN KEY (publishing_group_id, owner_user_id)", sql)
        self.assertNotIn("scheduled_at", sql.split("CREATE TABLE public.campaign_posts", 1)[1].split("CREATE INDEX", 1)[0])

    def test_migration_precondition_columns_are_qualified(self):
        sql = Path(__file__).parents[1].joinpath("migrations/postgres/018_add_campaign_management.sql").read_text()
        preconditions = sql.split("DO $$", 1)[1].split("END $$", 1)[0]
        self.assertIn("v_table_name text", preconditions)
        self.assertNotIn("FOREACH table_name", preconditions)
        self.assertIn("information_schema.columns AS c", preconditions)
        for reference in ("c.table_schema", "c.table_name", "c.column_name", "c.data_type"):
            self.assertIn(reference, preconditions)
