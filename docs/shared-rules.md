# General rules

On the distributor keep `~/.config/agent-harness/rules.md` private.

```markdown
# Rules

- Commit by path.
  <!-- why: shared files | whose: the owner -->

<!-- end -->
```

Update with `harness rules say`. Only the owner can retire a rule if its
`whose` starts with `the owner`. List machines in `host.toml`, using
`own_rules = true` for local rules. Originals go to
`~/.local/state/agent-harness/rules/kept/`.

The common `visible-project-threads` rule reaches every role at startup
and resume. WSL changes only its own unedited Windows text. `harness rules
status` checks it. Agent receipt stays unverified.
