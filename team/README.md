# The team layer

This folder holds the team's shared rules and way of working: the floor that every developer's harness runs on.

- **What it holds.** The team's rules written as prose, the policy compiled from that prose, and opt-in presets such
  as ways of working. Values only: nothing private, and nothing tied to one person, machine, account or project.
- **A floor, not a ceiling.** Each developer's own layers (user, host, project) can only make the team policy
  stricter. Relaxing a rule locally takes a waiver: scoped, expiring, approved by the developer, and visible to the
  team. A team rule can forbid waivers altogether.
- **No model names.** The team policy names capability classes per role. Each developer maps those classes to the
  models their own accounts can reach, in their local settings. A team that wants literal model ids ships them as an
  opt-in preset.
- **How a change reaches everyone.** A pull request changes the prose here and regenerates the compiled policy, which
  CI checks. After review by the team's maintainers (see `CODEOWNERS`), it ships in a release, and each developer
  installs that release. The next session start says what changed.

See the [role and effort guide](rules.md) and the [opt-in model preset](presets/models.toml).
