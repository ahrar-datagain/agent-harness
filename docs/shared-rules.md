# General rules

Keep one private `~/.config/agent-harness/rules.md` on the distributing machine.
Start with a title, a rule, its reason and source, and the end marker.

```markdown
# General rules

- Commit by path.
  <!-- why: shared files | whose: the owner -->

<!-- end -->
```

Use `harness rules say` for later changes. Begin `whose` with `the owner` for a rule that only the owner can retire.

## To the other machines

List receiving machines in the distributor’s `host.toml`. Set `own_rules = true` in a machine’s entry to leave its rules local.
Find displaced files under `~/.local/state/agent-harness/rules/kept/`.
