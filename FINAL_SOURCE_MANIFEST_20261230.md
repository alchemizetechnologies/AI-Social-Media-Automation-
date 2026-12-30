# Final backend GitHub handover source manifest

Prepared for review only. No commit or push was performed.

## Currently deployed and preserved

- Existing Campaign, publishing, scheduling, Campaign Optimization, budget management, Library, Monitoring, Dashboard, onboarding, AI quota, and manual Leads functionality.
- Automatic Meta Lead Capture implementation and migration 038, deployed in `backend-backend:release-candidate-20261230-lead-capture-v2` (`sha256:c1dd421a0a05d94e460b400131cb85b79a646ec2e8e8e22f323258304306830f`).
- Existing OAuth-safety configuration and disabled execution-worker defaults.

## Validated but undeployed

- Frontend authentication corrections: strict callback allowlisting, callback redirects, authenticated `/auth/csrf`, `X-CSRF-Token`, no-store behavior, and credentialed CORS.
- These corrections are included in this handover source boundary but require the combined candidate deployment and complete hosted Social UI assets/browser acceptance before activation.

## Explicitly excluded

- Social UI frontend build/source assets, because the complete package was not supplied.
- Privacy Policy draft and endpoint.
- Customer self-service, onboarding, tenant isolation, AI quota enforcement, and usage reporting are included. Administrator-specific customer management, role authorization, per-customer quota allocation, and aggregate usage reporting await confirmed frontend/admin scope.
- Migration reconciliation development runner and incomplete governance implementation; it is documented separately in `D:\Backend\migration-reconciliation-dev-20261230`.
- Secrets, credentials, sensitive environment files, dumps, logs, caches, temporary artifacts, test databases, test data, and unapproved changes.

## Remaining dependencies

- Complete Social UI package and hosted `/social-ui/` plus `/social-ui/available` routes.
- Browser authentication acceptance and approved success/error redirect URLs.
- Meta credential remediation, Business approval, Lead Access, and webhook/Page subscription for live Lead Capture operation.
- Separate Customer Admin Panel authorization and management scope decision.
