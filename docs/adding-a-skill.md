# Add a skill

We'll teach an agent to turn a list of changes into release notes. The
example works in any repository. If a skill only makes sense for one
project, keep it in that project's repository. Check [existing skills](../skills/)
before adding a new one.

Start in an empty folder and follow [Set up](../CONTRIBUTING.md#set-up).
Come back here once validation passes. Run the commands below from the
folder that contains `skills/`. You'll also need one of the agents listed
under [Try it in your agent](#try-it-in-your-agent).

## Create a branch

Start on an up-to-date `main`. Use a branch to keep your work separate
until someone reviews it.

```sh
git status --short
git switch -c add-release-notes
```

Expect no output from the first command. If it lists files, check whose work
they are before editing. The second should say it switched to the new branch.

If you already use a skill, follow the import steps below. To start from
scratch, jump to [Create the skill](#create-the-skill).

## Bring a skill you already have

This example uses a skill already installed in Claude Code. Replace
`release-notes` with your skill's name and use its actual folder. Review
the files for [private details](#check-for-private-names) first. From the
repository's top folder, copy the skill into a **new** folder.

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

Expect `Added release-notes` and an updated `skills/manifest.json`. The
checker blocks broken skills, unreadable files, private content and fields
that could run commands without asking, but only gives advice about size,
tool names and placeholder links. Read the `note:` lines. If you see
problems, [fix them](#common-problems) in the copy and repeat the update
until you see `ok:` and the skill count.

### Switch to the shared copy

While the original is in the agent's skills folder, install reports
`left alone` and exits with code 3. If this is your own folder, move it
to a new backup folder outside the agent's skills and install again.
If it belongs to someone else, choose another skill name.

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
uv run harness skills new release-notes --description "Use when asked to turn a list of changes into release notes."
```

Expect `Added release-notes` and a new `skills/release-notes/SKILL.md`.
The command also updates `skills/manifest.json` and checks all skills.
This **manifest** lists the files in each skill and a fingerprint of each
file's contents. Let the command generate it.

Choose a unique name of 1 to 64 lowercase letters or digits, with single
hyphens between words. The count includes hyphens. You cannot use `synced`, which
Claude Code reserves. For your own skill, replace `release-notes` throughout
this example and describe the request that should trigger it.

## Write the instructions

Open `skills/release-notes/SKILL.md` in your editor. Replace the whole
template with the text below and save it.

```markdown
---
name: "release-notes"
description: "Use when asked to turn a list of changes into release notes."
---

# Release notes

Use this skill when someone wants release notes from a list of changes.

1. If no changes were supplied, ask for the list and stop.
2. Keep only changes a user would notice. If none remain, say so and stop.
3. Start with the heading "What changed". Write one bullet per change.
   Describe the effect on the user in plain words.

Check each bullet against the list. Leave out dates, versions and claims
that the list does not support.
```

The header between the `---` lines is **front matter**. It tells the agent
the name and when to use the skill. Include one `name` matching the folder
and one nonempty `description`. Both must be text. Descriptions can span
several lines. You can keep other fields such as `license` and `metadata`.
Remove top-level `allowed-tools` and `hooks` because they can let a skill
act without permission.

In the body, give concrete steps and a way to check the result. Describe
the action in ordinary words so different agents can follow it. Put longer
examples in a text file inside the skill and link to it with a relative
path, as [centaur](../skills/centaur/SKILL.md) does.

## Choose files for the skill

Keep each skill in its own folder under `skills/`. The generated
`manifest.json` is the only file that belongs directly under `skills/`.

- Start with `SKILL.md`. You can include scripts and other UTF-8 text
  files in the same folder or its subfolders. The rules for tool names
  and links apply to Markdown. All included files get privacy checks.
- Leave out images and other binary files. The checker cannot read them yet.
- The checker ignores files left by your computer or editor, such as
  `.DS_Store`, swap files and Python's `__pycache__` folders.

## Check for private names

Never include names of people, teams, clients, projects, servers or
accounts. Never include keys or tokens. This includes file names, examples,
comments, commit messages and the pull request. Use `acme` or `example`.

Validation checks skill files for common secret patterns. This next step
is optional. To check for private names too, make a **denylist**, a local
text file of terms to flag. Create its folder outside this repository.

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

Matching ignores case. Use at least three letters or digits per term. Blank
lines and lines starting with `#` are ignored. Keep this file local. CI
cannot see it. Without it, validation prints a note that private names
were skipped. Always read your changes yourself too.

## Update and validate

```sh
uv run harness skills update
uv run harness skills validate
```

The first command should print `Changed release-notes`, rewrite the
manifest and check the skills. A second update with no edits leaves the
manifest alone. The second command checks the files without rewriting
them. Both should end with `ok: 2 skills` if you started with only
`centaur`. A higher count is fine if more skills have shipped.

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
Preview the installation first.

```sh
uv run harness skills install --dry-run
```

Look for your agent, `release-notes` and `would install` for a new skill.
The preview makes no links. The installer checks the skills first.
It looks for existing agent setups and links **all** the skills in
this checkout. Here are the usual destinations.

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

Expect an installed or already installed result for each skill. If a
different folder owns the same name, the installer leaves it alone.
Keep the checkout in place. A link points to your local files, so your
edits are visible before you commit. A successful install proves the
link is there. Check that the agent actually reads the instructions too.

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
you couldn't test. If a reviewer requests changes, edit the same branch,
run the update and trials again, then repeat the staging, commit and push
steps with a new message. A maintainer can merge after CI passes and one
maintainer approves.

Once GitHub shows **Merged**, check that `git status --short` is empty.
Return to the shared version and refresh the links.

```sh
git switch main
git pull --ff-only
uv run harness skills install
```

Git should update `main` or report it's current. Pulling updates existing
links' contents. Installing again picks up any new skills.

## Common problems

| What you see | What to do |
| --- | --- |
| Git says `Repository not found` | The address may be wrong, or Git may be using an account without access. Check the URL under **Code**. For SSH, `ssh -T -l git github.com` names the account in its greeting. For HTTPS, check the account saved for GitHub in your credential manager. If Git uses GitHub CLI to sign in, run `gh auth status --active --hostname github.com`. |
| No checkout found | Return to the folder containing `README.md` and `pyproject.toml`. |
| Invalid name or skill already exists | Choose a new lowercase name with single internal hyphens, or edit the existing skill. |
| `skill_frontmatter` | Use two `---` lines around the header. Include `name` and `description` exactly once each. Quote descriptions containing a colon followed by a space. If the error mentions a byte order mark (BOM), save as UTF-8 without BOM. |
| `skill_automatic_action` | Remove top-level `allowed-tools` and `hooks`. Describe when the agent should ask permission in the instructions. |
| `skill_name_mismatch` | Match `name` to the folder exactly. |
| `skill_link_invalid` | Fix unsafe links and missing files. Check spelling and case. A local file link such as `references/notes.md` must stay inside the skill. |
| `note:` with `skill_link_placeholder` | A bare target such as `URL` looks like a placeholder. Link to a real file or put the example in backticks. |
| `note:` with `skill_tool_reference` | A tool may work in only one agent. For wider use, replace “Use the Bash tool” with the action, such as “Run the tests.” |
| `note:` with `skill_over_budget` | Check whether the skill needs every file. An agent may lose the end of a long `SKILL.md` during a conversation. Move details to linked files. |
| `skill_manifest_mismatch` | Run the update step after editing. Include the generated manifest in the same commit. |
| `skill_nested_git` | [Remove the hidden `.git` from the copy](#remove-git-history-from-the-copy). Leave the original and the repository’s own `.git` alone. |
| `skill_binary` | Remove the binary file from the skill or replace it with text. For an image, describe what the reader needs to see. |
| `skill_loose_file` | Move the file into the skill it belongs to. Leave only skill folders and the generated manifest under `skills/`. |
| `skill_leak` | Check the file, line and rule. For example, `denylist:L1` points to line 1 in your local list. Remove private details from the skill and update again. |
| `leak_denylist_missing` | Check the local list's location. The strict check needs the file. |
| No agent found | Set up your agent on this machine or specify its skills folder with `--home`. |
| `left alone` (exit code 3) | For `skill_path_occupied`, [move your own original aside and reinstall](#switch-to-the-shared-copy). If the folder belongs to someone else, pick another name. |
| Installed but missing in chat | Start a new session. Check the agent, profile and skills folder in the environment where the agent runs. |
