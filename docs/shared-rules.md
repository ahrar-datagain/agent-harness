# The general rules: one source for every provider and every machine

What a person wants of every agent, in every project, stands in one file. Each machine writes the standing rules for Claude, Codex
and Antigravity from it. The [listener](listener.md) reads that same source for rules that apply at a particular moment.

Under each rule stands why it is there. Agents don't read that part. It is for whoever asks "why is that a rule?", and for the program
that looks every night whether the rule is still true.

A rule that is about one project doesn't belong here. It goes into that project's own `AGENTS.md`.

## The person says it, and that is all

An agent that hears a rule from a person calls this, on whichever machine and with their own words:

```sh
harness rules say "docker should keep the last three deployments, not two"
```

One closed question to a model finds the part where it belongs and the rule that it replaces. The program shows both, puts the older
one into the archive, and every machine has the new one within a minute. The question may only sort: a name or a part that isn't there
counts as no answer, and then the words go in as they are, under the part "New", and that is said.

- **It looks whether they typed it.** Then the rule is their word, with the date. If nobody typed these words, it counts as a rule of
  ours, and it can't replace one of theirs. For words that were typed only a part of the time, `…` stands for what is left out.
- `--rule TEXT`, `--in PART`, `--replaces NAME`, `--for WHOM`, `--on MACHINE`, `--why TEXT` and `--until DAY` say what you know better.
  With a text and a place no model is asked. `--dry-run` changes nothing.
- `--until DAY` gives the nightly review the last day of a rule. It never removes the owner's words by itself.
- **A rule that replaces another one** takes its place and is for whom that one was. `--for` and `--on` change that, and `all` behind them makes it
  one for everybody. With `--in` and another part it goes there, and is for whom that part is. If that is somebody else than before, it is said.

| Command | |
| --- | --- |
| `harness rules` | How many there are, whether every machine has them, and what is no longer true |
| `harness rules why WORDS` | The reason of a rule, whose word it was and when, also of one that is gone. Also why [a tool of a provider is missing here](everywhere.md#names-in-a-list-of-settings), and how it comes back |
| `harness rules show --for codex --on NAME` | What goes into the provider's file on that machine. `--for leads` shows the file for whoever leads |
| `harness rules back NAME` | Bring a rule back from the archive. Without a name: what lies there |
| `harness rules bring` | Write and bring now. It also happens by itself |
| `harness rules night --dry-run` | Look now for what is no longer true, and change nothing |

## The source

It is `~/.config/agent-harness/rules.md` on one machine, private and never in Git. That machine has the others in its
[host.toml](room.md). Whoever has only one machine needs no more than this file.

```markdown
# Global rules

## Engineering

- **Commit by path,** never everything at once.
  <!-- why: two agents' open work went into one commit | whose: the owner, 2 Dec 2026 | seen by: no commit with files of
  two claims | until: every agent has its own checkout -->

## On the machine at home
<!-- on: home -->

- **No heavy work here.** It has eight cores.
  <!-- why: it froze twice | whose: the lead, 3 Dec 2026 -->

<!-- end -->
```

- **A rule begins with `- `** and is one or two plain sentences. Quotes, dates and history go into the comment behind it. `why` and `whose` have
  to be there. The others are `seen by` (by what one sees that it is kept), `until`, `for`, `on`, `but`, [`when`](#when-a-rule-applies) and `stays`.
- **`whose`** decides who may end a rule. If it begins with "the owner" or "the person", only their word does. "Not noted" counts as theirs.
- **`for`** is `claude`, `codex`, `antigravity` or several of them. `for: leads` is only for [whoever leads others](#whoever-leads-others).
  Without `for` a rule is for everybody.
- **`on` and `but`** name machines as in `[machines.NAME]`. Under a heading they hold for the whole part.
- **The last line is `<!-- end -->`.** A file that was cut off, or that has a slip anywhere, is used for nothing: every machine keeps the
  rules that it has, and `harness doctor` names the line.

It may be edited by hand. The previous version of a rule goes into `rules-archive.md` beside it when its words or events change or it is removed.

### When a rule applies

Leave out `when` to keep a rule in the usual file. For a short instruction that matters only at a particular moment,
put `when` in the rule's own comment. A heading cannot set it.

```markdown
- Check which files the other writer owns.
  <!-- why: overlapping changes | whose: the lead | when: delegate, edit -->
```

Any one of the named events is enough. The provider and machine limits still apply. Only the words of a matching rule
reach the conversation. The rule is absent from every generated file, including the one for leads.

| Event | What the listener sees |
| --- | --- |
| `routed` | An owner's request reaches a lead whose current captains are known |
| `delegate` | A T3 call to begin a helper or one or more threads |
| `edit` | A tool reports a file change |

The listener takes the provider from the hook. It considers `for: leads` separately, using the [same T3 evidence](#whoever-leads-others)
as for the leads' file. A rule cannot make someone a lead. `harness rules why WORDS` shows the events.
Replacing a rule keeps its events. Replace rules with different events separately. `harness rules back NAME` restores the archived timing too.

**Before using an event**, verify delivery on each affected provider and machine with its running listener.
A disabled or missing hook cannot deliver a rule. A notice about an edit or delegation can arrive after the action.
Keep decisions needed beforehand in force through the existing settings, checks or standing rules.
An older receiver rejects a source with an unfamiliar field before writing anything. A blank, repeated or unknown event also
rejects the whole update. Check `harness rules` for machines that still have the previous copy.

Each event uses one version of the local source or the latest received copy, even offline. The next lookup sees a replacement
without a restart. **Before rolling back the program**, restore the previous source or remove the `when` fields, run
`harness rules bring` and verify the files on every affected machine, including any that were offline.

## What is written, and where

| Reader | File |
| --- | --- |
| Claude Code | `~/.claude/CLAUDE.md` |
| Codex | `~/.codex/AGENTS.md` |
| Antigravity | `~/.gemini/GEMINI.md`, and `GEMINI.md` in each profile that T3 Code has for it |
| Whoever leads others | `~/.local/share/agent-harness/rules/leads.md` |

`CLAUDE_CONFIG_DIR`, `CODEX_HOME` and `T3CODE_HOME` lead elsewhere if they are set. Only for a provider that is set up is anything written.
Every agent of T3 inherits `T3CODE_HOME`. With a `HOME` that isn't the account's own, one outside of it is refused: a trial would reach the real T3.
A person's own skills in `~/.agents/skills` are copied for Antigravity, because it reads none through a link.

For a temporary choice of provider, the launcher and these files use the same `~/.config/agent-harness/starts.toml`.
Send it with [`same = true`](everywhere.md#a-row). The project names, provider and exact end time come from that one setting.
At the instant given by `until` the choice ends everywhere, whatever the local time zone. Each listener rewrites its own files
on its next two-second check, also after sleep or restart. A lead's queued instructions are checked again before delivery.
There is no second entry to make or remove in `rules.md`.

**The whole file is ours.** Whoever changes it by hand is told where the source is. At the next writing it is as in the source again, and
what stood in it lies in `~/.local/state/agent-harness/rules/kept/`. `harness doctor` names it for three days. That is also so the first
time, so nothing of an older file is lost, and `harness rules` goes on naming where each of those lies. The same holds for a person's own skill
that had the name of one of the shelf. A file that is a link is left alone and named.

### Whoever leads others

Their rules stand in a file of their own, and the harness says them into the conversation by itself: at its beginning and again after each
summary, on all three providers. A helper to which only its lead writes never gets them.

- **Who leads is known from T3, not guessed** (`rules_lead.py`): in the last 24 hours a person has typed in the thread, it has begun a helper of
  T3 or a thread of its own, on whichever machine, or taken over a desk, or one of those was still at work. That counts over a summary and over a hand-over. A helper that the
  provider runs inside a turn makes nobody a lead.
- **Whoever led once and works alone since** gets them again as they begin the next helper.
- **A thread that begins its first helper in the middle of its work** gets them with the answer to that call.
- **They go first, and whole.** Claude cuts at 10,000 letters, so what doesn't fit beside them comes [with the next answer](listener.md#nothing-is-said-twice).
- **Outside of T3** nobody says them. For that, and if ever they don't come, the top of each provider's file says who needs them and where
  they are.

## To the other machines

The [listener](listener.md) looks every two seconds whether the source has changed, and then sends it to every machine of host.toml. Each
one writes its own files from its copy, so its own accounts and its own part count. Once an hour each looks again, also for a file that was
changed by hand.

- **A machine that doesn't answer** is asked again after a minute, then every ten minutes, until it has the rules. A laptop can sleep for
  days, so that is no fault, and only `harness doctor` names it. One that answers and can't take them is one line on the desk of whoever leads the
  harness, after an hour.
- **`own_rules = true`** in its row of host.toml: a person has written the rules there themselves, and nobody writes over them. The machine then
  forgets our copy. Where our text still stood untouched, theirs from before comes back.
  **`no_agents = true`**: no agent works there, so of [what holds on every machine](everywhere.md) nothing has to.
- **What goes along:** that list, and every file that a row of it calls [`same = true`](everywhere.md#a-row). A program among them goes only
  if its language can read it and nobody has changed it for ten minutes, and each machine looks again with its own. One that can't be read
  holds up only itself: the one from before stays, and it is said.

## Every night

A program looks through all rules. It asks no model for the first four, and guesses nothing. **Only what was there at an earlier look can be
gone.** A word that nobody has seen there may be an example or not there yet, so it is only named.

| What it finds | How |
| --- | --- |
| A file, a command, a word or an option of a command that is gone | It looks for the file, and asks `harness COMMAND --help`. A word where a command takes any word is no command |
| An `until` that has passed | Only one that begins with a day |
| A rule about a single project | By the names of the projects of this machine |
| The same rule twice | Nearly the same sentence in two rules that somebody reads both of. In other words: by the question of the next line |
| Two that say opposite things | One closed question over all rules, after a change and each night until an answer brings nothing new. An answer counts only if the words that it quotes stand there letter by letter. What was found once stays until the words change |

- **If only the name has changed, it corrects the line.** That has to be proven: the same content under another name since the last look, or a
  command of the same group with the same help.
- **A rule that isn't the person's own word goes into the archive** by itself, with one line to the lead, if a program can prove it.
  `harness rules back NAME` brings it back, and then it stays.
- **One of theirs is only named.** So is whatever only a model claims. If it is right as it is,
  `stays: why` in the comment ends the question.

Whether an agent keeps a rule, no file can say. `seen by` is there so that somebody can look.
