# Share team rules with your agents

You choose whether to add the team's instructions. They apply across projects in each agent home you enroll. Your personal instructions stay outside a marked block. You can remove the block later.

The [team instructions](../team/agents.md) cover configurability before
customization and [operator workflow checks](../skills/centaur/references/workflow.md).
For example, an administrator can change a customer's export columns
through the product. Verify the actual download and what it takes to
produce it, including a retry after failure.
The instructions guide the agent. They do not change any product settings.

Version 3 adds the [video walkthrough choice](../skills/walkthrough/references/hosts/session.md).
Only a timely Yes selects the personal browser extension. The default is
an isolated host browser. The agent remembers the choice for the current
session. Video review alone does not open a browser.

Version 4 adds [Scale Architect](../skills/scale-architect/SKILL.md).
Trace substantial changes through the full workflow and check costs as
data grows. [Hooks and evidence checks](scale.md) come with the
installation. Adding rules never installs hooks.

Version 5 makes host Chrome the default for ordinary work and tests.
When the user or project has already selected the host, skip the recording
card. Otherwise keep the single opt-in card. Close private test contexts
and their browser on every exit. Leave shared services and other tabs
alone. See [teardown and cancellation](../skills/walkthrough/references/record.md).

Version 7 names [walkthrough](../skills/walkthrough/SKILL.md) and says when to
use it and when not.
Codex shows its model only the names of skills, so these lines are what starts
it there for frontend work. The choice of a browser stays as it was.

Version 6 tells agents to look in the [daily text](history.md) before
they ask a person again. It applies only to a session that begins with the
`History:` line, so where the daily text has settings and for those it is open to.

Version 8 tells agents to look in the [vault](vault.md) before they ask a
person for a password, a key or an address, to put in what they are given,
and to use it by its name. An agent that the vault refuses asks its lead. If
your own instructions forbid agents every password, change that line too, or
they will go on asking. Install this version of the harness first: with an
older one, which has no `harness vault`, agents ask as before.

Version 9 names the command that [signs in](vault.md#sign-in-with-a-name) with a name of the
vault and hands over the session.

Version 10 leaves out two older names of `walkthrough` and a command that is gone.

Run these commands from the harness checkout. If an older checkout reports
“This repository has no team rules yet,” it has no `team/agents.md`. Setup
stays quiet and removal still works for an intact block.

## Read the rules and decide

```sh
uv run harness rules show
uv run harness rules add --dry-run
```

Both commands show the same preview. Read the team text once, then check **every destination**. Each file has a short summary of the planned change and its size in bytes before and after, or the reason it will stay as it is. Antigravity also shows its shared token budget. Neither command prints or changes your personal instructions.

**Only if you agree**, run the next command yourself or ask your agent to run it. It applies to all eligible files in the listed homes. Run the preview again if you change checkouts or agent folders.

```sh
uv run harness rules add
```

This first addition lets `onboard` update that block when the team publishes a newer version. An agent running setup for you must wait for your agreement before running `rules add`.

## Check and update

```sh
uv run harness rules status
uv run harness rules add
```

The second addition should say “No changes.” If you have opened a new agent or profile since the first addition, preview again before repeating it. The command can enroll the new home too.

After you pull an update into this checkout, run the usual setup and check.

```sh
uv run harness onboard
uv run harness doctor
```

`onboard` also installs or repairs skill links. For rules it updates only an intact, older block and names each change. It never adds the first block. `harness doctor --fix` updates such a block in the same way. `doctor` reports what it finds. Start a new agent session to pick up changes.

## Remove the rules

```sh
uv run harness rules remove --dry-run
```

Check the proposed removals. When you want to take out the intact blocks, run

```sh
uv run harness rules remove
```

Removal keeps personal text, including text added after the block. It deletes a file it created only if the block is still the entire file. Future setup runs leave that home unenrolled. An intact block can be removed even if the original checkout has moved or disappeared, using a working copy of the command.

## Which files count?

| Agent | Personal file | How to select a different home |
| --- | --- | --- |
| Claude Code | `~/.claude/CLAUDE.md` | `CLAUDE_CONFIG_DIR` |
| Codex | `~/.codex/AGENTS.md` | `CODEX_HOME` |
| Antigravity | `~/.gemini/GEMINI.md` | Uses the default home |
| Antigravity in T3 Code | `~/.t3/userdata/providers/antigravity/<profile>/GEMINI.md` | `T3CODE_HOME` replaces `~/.t3` |

Use absolute paths or a leading `~/`. Only the selected homes and existing T3 profiles are checked. The command lists agents whose folders are missing. If none are set up, `rules add` reports “No changes.” and exits with code 3. Open an agent once to create its folder, then preview and add the rules again. When switching between homes, select the same home again to update or remove its block.

## If a file was left alone

- **Changed by hand.** In `rules show`, find the manual block number listed for your file. Compare that block with the reported lines in your editor. Keep your version if you prefer. To resume updates, move any wording you want to keep outside the markers, then replace just the marked section with the matching block, including both markers. Check `rules status` again.
- **Damaged or repeated markers.** Review the file yourself. Keep your personal text and at most one complete team block. Check for an existing copy before adding another.
- **Newer installed version.** Update the checkout you intend to use with `git pull` when ready. If two copies disagree at the same version, check which team text was approved before replacing anything by hand.
- **Links, read-only files or version control.** The command leaves these files alone. A symbolic link to a file or its folder can be checked if the target is a regular instruction file you own with one of the three names above. Other links, including hard links, are skipped. For a private dotfiles repository, review who can see it before copying the manual block. Future updates there are manual too.
- **Hidden or imported rules.** A nonblank Codex `AGENTS.override.md` takes precedence. A direct [Claude import](https://code.claude.com/docs/en/memory#import-additional-files) can bring in a second copy, for example from `@~/.codex/AGENTS.md`. The harness checks direct Markdown references outside code for a team marker and checks for references to other destinations. Review nested imports and Antigravity's inline references yourself. Keep one copy in the instructions the agent actually reads.
- **Interrupted write.** Inspect the file and any private folder named in the message, such as `.agent-harness-AGENTS.md.tmp` beside it. Retry the intended command once the file is whole. If the command still stops, preserve both copies and compare them locally before deciding what to keep.

For scripts, `rules status` returns **0** when only optional notes remain or all files are current, **3** when something needs attention, **1** when inspection fails, and **2** for invalid arguments. A hand edit is an optional note in status. An explicit request to change that block is refused.

## Check what the agent loaded

A file check can confirm the bytes on disk. To check a new session, use a private empty project and ask the agent, without tools, to summarize the first and last team instructions it received. Compare locally. Avoid asking it to repeat personal instructions. An incomplete answer is inconclusive.

- **Claude Code.** Check `/memory` in the new session. [Claude's memory guide](https://code.claude.com/docs/en/memory#my-claudemd-is-too-large) recommends fewer than 200 lines. In Claude Code 2.1.346 a startup file over 4 MiB disappeared entirely. The harness counts the whole proposed file and refuses to exceed that size.
- **Codex.** In an isolated test home, the local `codex debug prompt-input` output can confirm both ends of a synthetic example. Keep that output private. The [global loader](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/codex-home/src/instructions/mod.rs#L36-L72) reads the selected home file. The default 32 KiB limit applies to [project instructions](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/core/src/agents_md.rs#L175-L212).
- **Antigravity.** Check the active rules in the intended profile and test each profile in a new session. [Google documents](https://antigravity.google/docs/rules/#size-limits-and-token-budgets) 24,000 bytes per file after expansion and 20,000 tokens across active rules. A file can become a reference when that combined budget runs out. The harness checks the file size and cannot verify the combined session budget.

These instructions are guidance. Policy enforcement, approvals, hooks and per-project rules are separate.
