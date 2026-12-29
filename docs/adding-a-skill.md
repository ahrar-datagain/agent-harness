# Add a skill

Put the steps below a header in `skills/release-notes/SKILL.md`. Match the name to the folder.

```markdown
---
name: release-notes
description: Draft release notes from a change list.
---
```

## Check for private names

Keep one name or phrase per line in `~/.config/agent-harness/leak-denylist.txt` outside Git.
Use `$XDG_CONFIG_HOME` instead of `~/.config` if set. A name split across lines can escape detection.

```sh
uv run harness skills update
uv run harness skills validate --require-denylist
```

## Try it in your agent

Leave installed skills alone. Preview in a disposable home.

```sh
trial=$(mktemp -d) &&
  env -u XDG_STATE_HOME HOME="$trial" uv run harness skills install --home "claude=$trial/.claude/skills"
```

Start Claude with that home. Try a matching request and a near miss. Remove the trial directory afterwards.
Commit `skills/manifest.json` with the change.

## Common problems

If a local skill blocks installation, move your copy outside the skills folder before retrying.
