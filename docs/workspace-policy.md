# Which settings apply

Put `.harness.toml` in the main checkout or in the folder that groups the repositories.
A group policy takes precedence as a whole. Leaving out a section selects its defaults,
even if a member supplies that section. A linked worktree cannot override the main checkout.

## When nobody can say which file holds

Check the enclosing folder and each worktree’s `.git` link to its main checkout.
Repair broken registrations before changing policy. Run `harness doctor --workspace .`
from the affected folder.

Upgrade all installed and checkout-local commands before adding new settings.
Check the proposed file on every build that will read it. Before rolling back, let workspace
locks expire or have their holders release them. Restore the earlier policy before the earlier
harness so it can read the file.
