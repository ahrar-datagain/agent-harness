# Add a skill

This example turns a list of changes into release notes. Check [existing skills](../skills/)
first. Keep project-specific skills in their own repository.

Follow [Set up](../CONTRIBUTING.md#set-up). Once validation passes, run the
commands here from the folder containing `skills/`. You'll need a [supported agent](#try-it-in-your-agent).

## Start with work you already do

Pick a task you have repeated and a result you would accept again.
Review the successful steps yourself. You can ask the built-in skill
creator to draft them from that example. Keep the decisions you want to
make yourself explicit. Remove personal data before sharing a draft.

- Give the skill one job. Try saying the request aloud. Put the key
  words first in the description and name a nearby request to exclude.
  A costly action needs a clear request, even when its name appears in
  a pasted document.
- Name the inputs, the result, what proves success and where to stop.
  If a missing decision affects the result, ask only for that decision.
  State what to do when a required tool or permission is missing.
- Look for an existing skill first. Reuse it for a shared step and name
  the dependency. Keep the main instructions short. Link to examples
  or host details only where needed. Use a script for repeatable work
  such as checking counts or producing a file.
- Keep personal choices such as reviewer preferences in your own agent
  instructions. Keep local tooling and private values out of the shared
  folder. Read inherited licenses and preserve required attribution.

## Create a branch

Start on an up-to-date `main`. Use a branch to keep your work separate
until someone reviews it.

```sh
git status --short
git switch -c add-release-notes
```

If the first command lists files, check whose work they are before editing.
The second should confirm the switch. To start from scratch, skip to
[Create the skill](#create-the-skill).

## Bring a skill you already have

For a Claude Code skill, replace `release-notes` with its name. Check for
[private details](#check-for-private-names), then copy it into a new folder.

```sh
mkdir skills/release-notes && cp -R "$HOME/.claude/skills/release-notes/." skills/release-notes/
```

**Stop if that command fails.** If the destination already exists, choose
another name or work with the existing skill.

### Remove Git history from the copy

A skill cloned from GitHub can contain a hidden `.git` folder. This command
removes it only from the new copy. Your original keeps its full history.

```sh
test ! -L skills/release-notes && rm -rf -- skills/release-notes/.git
```

Now update the list of skill files.

```sh
uv run harness skills update
```

Expect `Added release-notes`, an updated `skills/manifest.json` and `ok:`
with a count. Read the advice marked `note:`. [Fix errors](#common-problems)
in the copy and repeat the update.

### Switch to the shared copy

The original blocks installation (`left alone`, exit 3). If it's yours,
move it to a new backup folder and reinstall. Otherwise, choose another name.

```sh
mkdir "$HOME/release-notes-backup" &&
  mv "$HOME/.claude/skills/release-notes" "$HOME/release-notes-backup/" &&
  uv run harness skills install --home "claude=$HOME/.claude/skills"
```

If the backup folder exists, the commands stop before moving anything.
Expect `claude / release-notes  installed`. [Try it in a new chat](#try-it-in-your-agent)
with a request you know it handles. To go back, remove only the new
`~/.claude/skills/release-notes` link and move the original folder from
`~/release-notes-backup/` back into `~/.claude/skills/`.

## Create the skill

```sh
uv run harness skills new release-notes --description "Use to draft release notes from a change list. Skip code review and publication."
```

Expect `Added release-notes` and a new `skills/release-notes/SKILL.md`.
The command checks all skills and updates the **manifest**, a list of
files and their fingerprints in `skills/manifest.json`.

Choose a unique name of 1 to 64 characters. Use lowercase letters, digits
and single hyphens between words. Claude Code reserves `synced`. Replace
`release-notes` throughout and describe when to use your skill.

## Write the instructions

Open `skills/release-notes/SKILL.md` in your editor. Replace the whole
template with the text below and save it.

```markdown
---
name: "release-notes"
description: "Use to draft release notes from a change list. Skip code review and publication."
---

# Release notes

Draft a short note for readers. A request to review the code or publish a
release is outside this skill.

1. If no changes were supplied, ask for the list and stop.
2. Keep only changes a user would notice. If none remain, say so and stop.
3. Start with the heading "What changed". Write one bullet per change.
   Describe the effect on the user in plain words.

Check each bullet against the list. Leave out dates, versions and claims
that the list does not support. Return the draft in chat and stop.
```

The checker rejects invalid YAML in the header between the `---` lines.
Write each field once. Use the folder name for `name` and nonempty text
for `description`. Quote descriptions containing a colon, for example
`description: "Draft notes: list changes."`

In unquoted text, a space before `#` starts a comment. If the remaining
description is valid, the checker gives advice and accepts it.

You can keep fields like `license` and `metadata`. Remove top-level
`allowed-tools` and `hooks` because they can allow actions without permission.
In the body, spell out the steps and how to check the result.

## Choose files for the skill

Only skill folders and the generated manifest belong under `skills/`.
Include `SKILL.md`, scripts and other UTF-8 text. Leave out binary files.
The checker ignores swap files, `.DS_Store` and `__pycache__`. It checks
all included files for private details. Tool and link checks apply to
Markdown. Relative links can point to files or folders inside the skill,
such as `[Examples](examples/)`.

## Check for private names

Never include names of people, teams, organizations, projects, servers or
accounts. Never include keys or tokens. This includes file names, examples,
comments, commit messages and the pull request. Use `acme` or `example`.

Validation checks for common secrets. To flag private names too, create
a local **denylist** outside the repository. First create its folder.

```sh
mkdir -p "${XDG_CONFIG_HOME:-$HOME/.config}/agent-harness"
```

This normally prints nothing. In your editor, create or open
`~/.config/agent-harness/leak-denylist.txt`. Here `~` means your home folder.
If you set `XDG_CONFIG_HOME`, use that folder in place of `~/.config`.
Keep any existing entries. Add one private word or phrase per line and
save as UTF-8 plain text. Here is a sample file.

```text
acme
example account
```

Matching ignores case, blank lines and lines starting with `#`. Use at
least three letters or digits per entry. **A name split across lines
won't match**, so keep it on one line or list its parts separately.

Skills use strict matching, so `Ana` even matches inside `analysis`.
In product repositories `Ana` matches `getAnaData` and `ana_id`, and a
single star at either end widens that side (`Ana*` includes `analysis`).
Stars make no difference in strict checks. For an ordinary word like
Max or Grant, list the full name.

Keep the list local. CI cannot see it. Without it, validation reports
that private names were skipped. Always review your changes yourself.

## Update and validate

```sh
uv run harness skills update
uv run harness skills validate
```

Expect `Changed release-notes` and a refreshed manifest. Validation checks
without writing. Both commands should report one more skill than you
started with. If you started with eleven skills, expect `ok: 12 skills`.

If you created a private list, confirm the checker can find it.

```sh
uv run harness skills validate --require-denylist
```

Expect the same count. This form fails if the list is missing. For any
failure, read the file, line (when available), suggested fix and code in
brackets. Fix the [reported problems](#common-problems) and run the update
again after every edit.

## Try it in your agent

Use the machine where the agent runs. Open the agent once to set it up.
If that machine has an installed harness release, read
[the next section](#on-a-machine-with-an-installed-release) first.
Preview the installation first.

```sh
uv run harness skills install --dry-run
```

Look for your agent, `release-notes` and `would install`. The preview
checks all skills without creating links. These are the usual destinations.

| Agent | Skills folder |
| --- | --- |
| [Claude Code](https://code.claude.com/docs/en/skills) | `~/.claude/skills` or `$CLAUDE_CONFIG_DIR/skills` if [configured](https://code.claude.com/docs/en/env-vars) |
| [Codex](https://learn.chatgpt.com/docs/build-skills) | `~/.agents/skills` |
| [Antigravity](https://antigravity.google/docs/ide-skills) | `~/.gemini/config/skills` |
| [Antigravity in T3 Code](https://github.com/pingdotgg/t3code/blob/main/docs/user/providers-antigravity.md) | Each existing profile's `config/skills` under `~/.t3/userdata/providers/antigravity/` |

Choose **one** of the next two commands. To install everywhere shown in
the preview, run the default command.

```sh
uv run harness skills install
```

To target only one folder instead, use this form for Codex. The path
after `=` is the skills folder itself. Repeat `--home` to choose several.

```sh
uv run harness skills install --home "codex=$HOME/.agents/skills"
```

Expect `installed` or `already installed`. Links reflect uncommitted edits.
If you move the folder, run `uv run harness onboard` there to redirect
them. [Check other messages](#common-problems).

Start a new conversation outside this repository. In Claude Code or
Antigravity, select `/release-notes`. In Codex, select `$release-notes`.
In T3 Code, pick the skill from the skills menu. Send this request with it.

> Draft release notes from these changes. Users can now export a table as
> CSV. We renamed an internal test helper.

Expect a **What changed** heading and one bullet about CSV export. There
should be no test helper, date or version. In a second fresh conversation,
select the skill again and send just “Draft release notes.” It should ask
for the changes. If either trial fails, edit the instructions, update the
manifest and retry in a fresh conversation.

Then try “Turn these changes into release notes” without selecting the
skill. Try “Review the code that generates release notes” separately.
Only the first should produce a draft. Check the actual result and any
side effects. See [the shipped workflows](skill-checks.md) for
further examples. Revisit the instructions after real misses and trim
workarounds that are no longer needed.

### On a machine with an installed release

Where `~/.local/bin/harness` is an installed release, agents get their
skills from that release and from nowhere else. No flag or setting changes
this. There `skills install`, `onboard` and `doctor --fix` never link a
checkout into an agent's skills folder, and `--release-root` is refused
(`skill_release_only`). Your skill reaches those agents with the release
that ships it.

Do not copy an edited skill into an agent's folder by hand. No record names
such a copy, so no later release replaces it, and every session on the machine
reads it at once.

To try an edited skill in Claude Code before then, with your own sign-in, link
it into a throwaway project folder and start Claude Code there with the
project's settings only:

```sh
trial="$(mktemp -d)"
mkdir -p "$trial/.claude/skills"
ln -s "$PWD/skills/release-notes" "$trial/.claude/skills/release-notes"
cd "$trial" && claude --setting-sources project
```

Only that session reads your copy, and saved edits reach it at once. Without
`--setting-sources project` the installed skill of the same name wins. With it
the session also runs without your own settings, hooks and other skills.
Delete the folder when you finish.

Codex reads skills from `.agents/skills` in the folder it is started in, and
shows both when two have the same name. That way has not been tried here, and
none is known for Antigravity.

To try the whole set, install into a scratch home. A home without an
installed release links from the checkout exactly as described above.

```sh
scratch="$(mktemp -d)"
HOME="$scratch" uv run harness skills install --home "claude=$scratch/.claude/skills"
```

Expect `claude / release-notes  installed` and `ok:` with a count. The
links and their records are all inside the scratch folder. Nothing in your
own home changes. If you set `XDG_STATE_HOME`, unset it for this command so
the records stay there too.

An agent loads the skill only when it starts with the same `HOME`. It has
no sign-in there, so sign in first or run the trial on a machine without an
installed release. Delete the scratch folder when you finish.

## Submit the change

```sh
git status --short
git add -- skills/release-notes/SKILL.md skills/manifest.json
git diff --cached
```

Expect a new skill and an updated manifest. If you added any other files,
include their paths in the `git add` command too. Read the diff, the exact
changes about to go into the commit. If Git opens a viewer, press `q`
to leave it. Stop if anything private or unrelated appears.

```sh
git commit -m "Add a skill for drafting release notes"
git push -u origin add-release-notes
```

Git prints a commit ID and publishes the branch. [Open a pull request](../CONTRIBUTING.md#open-a-pull-request)
from `add-release-notes` into `main`. Include both trial results and anything
you couldn't test. For revisions, update and retest, then commit and push
on the same branch.

Once GitHub shows **Merged**, check that `git status --short` is empty.
Return to the shared version and refresh the links.

```sh
git switch main
git pull --ff-only
uv run harness skills install
```

Git updates `main` or reports it's current. Installation links new skills
and deletes links to retired skills. Skills found only in another copy
keep their links. On a machine with an installed release the new skill
arrives with the next release instead, and the output says so.

## Common problems

Run `uv run harness doctor` to check links without changing them. For
`[fix]`, run `uv run harness onboard` in your chosen copy. The messages
below follow the agent and skill names. A checkout is a local copy.

| `doctor` | `skills install` | `onboard` |
| --- | --- | --- |
| `would link to this checkout (it pointed to another one). Run uv run harness onboard.` | `now links to this checkout (it pointed to another one)` | `now links to this checkout (it pointed to another one).` |
| `would remove the old link and its record for this retired skill. Run uv run harness onboard.` | `removed the old link and its record for this retired skill` | `removed the old link and its record for this retired skill.` |
| `would finish an interrupted installation. Run uv run harness onboard.` | `finished an interrupted installation` | `finished an interrupted installation.` |

For `left alone` (exit 3), check the reason. Only `install` adds the error code.

| What you see | What to do |
| --- | --- |
| `left as it is. It comes from another checkout.` | No action needed. Only the other copy has this skill. |
| `left alone. Cannot read the installation record` followed by a path (`skill_receipt_invalid`) | `If its permissions are not 0600, set them to that and run the same command again. Otherwise delete that file and run uv run harness skills install again.` Delete only the named `receipt.json`. |
| `left alone. Something else has that name.` (`skill_path_occupied`) | `If this is your own older copy, move it outside the agent's skills folder and run uv run harness skills install again. If it is your own outdated link, delete just that link and run uv run harness skills install again. Otherwise, pick another name.` [Backup steps](#switch-to-the-shared-copy). |
| `left as it is.` or `not closed yet` with a code that starts `skill_checkout_`, `skill_move_` or `skill_retired`, or `carries no skill bundle` | This machine has an installed release. See [Skills on a machine with an installed release](release-check.md#skills-on-a-machine-with-an-installed-release). |
| Git says `Repository not found` | Check the URL under **Code**. Git may be using the wrong account. For SSH, `ssh -T -l git github.com` names the account in its greeting. For HTTPS, check the account saved for GitHub in your credential manager. If Git uses GitHub CLI to sign in, run `gh auth status --active --hostname github.com`. |
| No checkout found | Return to the folder containing `README.md` and `pyproject.toml`. |
| Invalid name or skill already exists | Choose a new lowercase name with single internal hyphens, or edit the existing skill. |
| `skill_frontmatter` | Check the `---` lines, indentation and required fields. Quote text containing a colon. Save as UTF-8 without a byte order mark (BOM). |
| `note:` with `skill_description_comment` | `The description ends before the #.  Put the description in quotes to keep the rest.` |
| `skill_automatic_action` | Remove top-level `allowed-tools` and `hooks`. Describe when the agent should ask permission in the instructions. |
| `skill_name_mismatch` | Match `name` to the folder exactly. |
| `skill_link_invalid` | Check spelling and case. Local files and folders must exist inside the skill. |
| `note:` with `skill_link_placeholder` | A bare target such as `URL` looks like a placeholder. Link to a real file or put the example in backticks. |
| `note:` with `skill_tool_reference` | Describe the action so other agents can follow it, for example “Run the tests.” |
| `note:` with `skill_over_budget` | Remove unnecessary files. Move details from a long `SKILL.md` to linked files. |
| `skill_manifest_mismatch` | Run the update step after editing. Include the generated manifest in the same commit. |
| `skill_nested_git` | [Remove the hidden `.git` from the copy](#remove-git-history-from-the-copy). Leave the original and the repository’s own `.git` alone. |
| `skill_binary` | Remove the binary file from the skill or replace it with text. For an image, describe what the reader needs to see. |
| `skill_loose_file` | Move the file into the skill it belongs to. Leave only skill folders and the generated manifest under `skills/`. |
| `skill_leak` | Check the file, line and rule. For example, `denylist:L1` points to line 1 in your local list. Remove private details from the skill and update again. |
| `leak_denylist_missing` | Check the local list's location. The strict check needs the file. |
| `Set CLAUDE_CONFIG_DIR to a full path.` or `Set CODEX_HOME to a full path.` | [Use a full path or start with `~/`](../CONTRIBUTING.md#set-up). |
| No agent found | Set up your agent on this machine or specify its skills folder with `--home`. |
| Installed but missing in chat | Start a new session. Check the agent, profile and skills folder in the environment where the agent runs. |
