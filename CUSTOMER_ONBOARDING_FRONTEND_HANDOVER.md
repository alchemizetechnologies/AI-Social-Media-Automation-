# Customer Onboarding Frontend Handover

Status: local implementation complete; production release is not approved.

## Authentication

Use the existing authenticated session/internal customer identity. Browser state-changing requests require the existing CSRF header. Never send owner IDs; ownership is derived server-side from the authenticated user.

## Manual flow

`PUT /customer/onboarding/profile`

```json
{
  "company_name":"Acme Travel",
  "industry":"Travel",
  "description":"Boutique travel planning",
  "products_services":"Custom itineraries and tours",
  "website_url":"https://acme.example",
  "location":"London",
  "contact_details":{"email":"hello@acme.example"},
  "logo":null,
  "brand_colors":["#123456"],
  "target_audience":"Independent travellers",
  "brand_tone":"Warm and practical",
  "preferred_language":"en",
  "social_media_goals":"Increase qualified enquiries"
}
```

`GET /customer/onboarding/profile` returns the owner-scoped profile or `{ "profile": null, "completion_status": "incomplete" }`. A saved profile returns the profile fields, `id`, `onboarding_method`, `completion_status`, `created_at`, and `updated_at`.

## Website flow

1. `POST /customer/onboarding/website/preview` with `{ "website_url": "https://example.com" }`.
2. Display and allow editing of the returned `extracted` fields. `uncertain_fields` identifies values that were not established.
3. Submit the reviewed values to `POST /customer/onboarding/website/confirm` using the same profile payload. Only this call persists the profile and marks it complete.

Preview never saves a profile and never schedules or publishes content.

## Errors and limitations

- Invalid/missing company name: HTTP 422.
- Invalid, non-HTTPS, private, loopback, link-local, or unresolved website: HTTP 422.
- Unsupported/oversized website content is rejected or returned with incomplete editable fields; missing facts remain null.
- Unauthenticated requests return HTTP 401.
- Profiles are unique per authenticated customer and inaccessible across tenants.

## AI integration

Completed profiles are added server-side to AI job parameters for the authenticated owner, including company name, industry, description, services, audience, tone, language, and social goals. Existing `/ai/generate/*` endpoints, quotas, idempotency, media ownership, scheduling, and publishing remain customer-controlled and unchanged.

## Release note

The onboarding release contains migration 037 and onboarding files only. It excludes Facebook text-only source changes and migration 036.
