# Engagement Metrics release hygiene manifest

Prepared read-only; the original working tree is preserved.

## Approved release contents

Use the already validated Engagement Metrics staging workspace and include only the deployed Onboarding baseline plus:

- engagement snapshot model and migration 039;
- provider metric retrieval/normalization;
- Monitoring and Dashboard integration;
- disabled-by-default synchronization worker;
- Insights OAuth scope and permission diagnostics;
- approved frontend handover documentation;
- required runtime dependencies and startup files.

## Explicit exclusions

- migration 036 and Facebook text-only implementation;
- migration 038 and Automatic Meta Lead Capture;
- draft Privacy Policy endpoint;
- backups, dumps, logs, diagnostics, temporary scripts, test credentials, `.env` files, and secrets;
- unrelated pending Customer Admin and frontend-authentication work;
- the unreviewed working-tree modifications outside the validated staging manifest.

## Hygiene controls

- `.gitignore` and `.dockerignore` exclude environment files, credentials, sessions, dumps, logs, caches, uploaded media, and temporary artifacts.
- Proposed tracked files must be scanned for secret-shaped material without printing matches or values.
- Build only from the clean staging directory; never build from the contaminated project root.
- Inspect the final image file list and verify that migrations 036/038, excluded modules, secrets, backups, logs, and test artifacts are absent.
- Do not modify or clean the original working tree as part of release preparation.
