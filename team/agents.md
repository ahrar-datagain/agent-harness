<!-- Team rules, version 1 -->
- **Configurability before customization.** Build a shared capability once.
  Before planning, coding or reviewing business behavior, ask what can vary by
  customer, industry, organization, role, jurisdiction or time. Reuse the
  existing UI and workflow so authorized users can change validated,
  database-backed choices. The same code must apply each choice in its scope.
  Supported variations require no customer-specific code, schema migration,
  direct database edit or deployment. Extend the shared capability when needed.
  Keep authorization, tenant isolation, data integrity and calculation accuracy
  enforced in code. Avoid settings for implementation details. Verify on one
  build that changing a choice through the UI survives reload, changes the
  real outcome and leaves unrelated scopes unchanged.
