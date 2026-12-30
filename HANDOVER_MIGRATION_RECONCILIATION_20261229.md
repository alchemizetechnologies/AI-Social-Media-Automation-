# Production migration reconciliation manifest

Read-only preparation; no production schema or migration-history mutation was performed.

| Migration | Intended effect | Subsequent effect considered | Observed production state | Classification | Proposed correction |
|---|---|---|---|---|---|
| 019 | Campaign budget, allocation, expenditure tables, owner-scoped composite foreign keys, checks, and indexes | No later migration supersedes its budget schema | `campaign_budgets` exists; related budget objects must be verified against the complete 019 definition before history repair | Applied but unrecorded, provisionally | Evidence package must include exact object/constraint/index comparison, then insert one history row transactionally only after DBA approval |
| 030 | Facebook Story confirmed-post acknowledgement constraint | 031 changes acknowledgement metadata; 035 supersedes the confirmed-story status allowance | Constraint family exists and 035 is the effective later definition | Applied but unrecorded; superseded by 035 for the status rule | Record 030 and 035 only after validating both definitions and preserving 035 as effective |
| 035 | Allows confirmed Facebook Stories to be `published` or `expired` while preserving publication evidence requirements | No later migration supersedes the expiry allowance | Effective `ck_fb_story_confirmed_id` permits both statuses | Applied but unrecorded | Record after schema-definition comparison; do not replay SQL |
| 037 | Owner-scoped `business_profiles`, owner FK, one-profile-per-owner uniqueness, field checks, timestamps, and index | No later migration supersedes it | Table, columns, owner FK, uniqueness, checks, and index exist; zero rows | Applied but unrecorded | Record only after complete constraint/index comparison |
| 039 | Owner-scoped engagement snapshots, provider identity, availability states, retry/lease fields, uniqueness, FK, and index | No later migration supersedes it | Table, columns, checks, FK, uniqueness, and index exist; zero rows | Applied but unrecorded | Record only after complete definition comparison |
| 036 | Nullable publishing media bindings and Facebook-only text-feed constraints | No later migration supersedes it; applied after 035 and alongside independent 037/039 effects | Production applied transactionally; nullable media columns and validated text/group/target constraints verified; existing records preserved | Applied but unrecorded, with deployment evidence | Preserve runner history; record only in a separate reconciliation baseline, never as fabricated execution history |

## Safe correction procedure for approval

1. Take a catalog-only evidence snapshot of every object named by each migration, including normalized definitions, constraint validation flags, indexes, foreign keys, and row-count preservation.
2. Compare that snapshot to the exact migration SQL and the later effective definition for 030/035.
3. Produce a signed/operator-reviewed manifest of exact migration filenames and hashes.
4. In one transaction, insert only missing history rows into `docker_migration_history`, in dependency order, with an audit note identifying them as reconciled from pre-existing schema—not executed.
5. Abort on any definition, hash, dependency, or row-count mismatch. Never replay migration SQL or run the general runner.
6. Re-read the history and schema after commit.

Migration 038 must remain absent from both schema effects and reconciliation history. Migration 036 is now present in schema by approved deployment but remains absent from the historical execution table.

## Updated production evidence

Migration 036 is now the exception to the prior “unapplied” state: it was applied transactionally on 2026-12-29 using the authorized migration role, with `ON_ERROR_STOP`. Verification showed both `media_asset_id` columns nullable and constraints `ck_publishing_group_text_feed`, `ck_publishing_target`, and `ck_publishing_text_scope` validated. Counts remained 1 user, 24 posts, and 12 media assets. The historical `docker_migration_history` table was not modified.

Migration 038 remains unapplied.
