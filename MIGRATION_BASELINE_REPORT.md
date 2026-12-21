# PostgreSQL migration baseline evidence

This is a read-only baseline record for the existing `Social media` database.
Migrations 001–015 were not replayed and no migration ledger was created.

Verified against the live schema through SQLAlchemy/PostgreSQL introspection:

- 20 expected application tables are present.
- No expected table is missing.
- Model-to-database column-name comparison found no missing or extra columns.
- 56 indexes are present across the application tables.
- PostgreSQL reports timezone `America/Los_Angeles`; application code stores and
  serializes timezone-aware timestamps in UTC.
- Existing records were preserved; no write was performed during verification.

The schema contains objects introduced through the reviewed migration chain,
including backend sessions, internal identities, publishing groups and
destinations, Instagram business/account/video objects, Facebook video/Reel
objects, retry recoveries, media assets and Auto Sync objects.

This report is evidence, not a migration ledger. Before future deployments,
take a verified backup, compare the deployment migration manifest against this
baseline, record the baseline in the chosen migration tool without replaying
historical migrations, and apply only migrations newer than the baseline.

`migrations/postgres/000_synthetic_baseline.sql` is strictly for disposable
integration-test databases. Never execute it against the original `Social media`
database or any production database.
