# What holds on every machine

One list says what every machine needs where agents work: programs, settings, skills, sign-ins, the name for commits. Before
that, each machine was set up by hand after the other one. What the owner had set for all of them stood on one, and nobody knew
which one lacked what.

**`harness doctor` says how it stands,** under `everywhere`. The list is `~/.config/agent-harness/everywhere.toml`. It is written
on one machine and [brought to all others](shared-rules.md#to-the-other-machines) as it is, together with the general rules, so change it only there. Its last line is `[end]`.

**If the list is missing, broken or cut off, nothing happens on that machine,** and one line on the desk says so until it is mended.
Whoever has only one machine needs no list and hears nothing.

## What happens by itself

Once an hour each machine compares itself with the list, in the same look that asks its `harness doctor`.

| What is found | What happens |
| --- | --- |
| It is missing, and the row has an `add` | It is put there **once**. A change of `file` or `is` starts that count anew |
| It is missing again after that | Nothing. Somebody may have taken it away on purpose, so it is said |
| It is there, but not as in the list | Nothing. Somebody may have meant it, so it is said |
| It is missing, and there is no `add`, or that went wrong | It is said, with the reason. One that went wrong and has changed nothing is tried again each hour |
| It went wrong and has changed something there | It is said and **not tried again**: a second time could add the same line twice. Once somebody has taken away what is there or corrected the `add`, it is |

"Said" is one line on the desk of [whoever leads the machines](desk.md), until it is over. A machine that has a good reason gets an
exception in the list, and nobody hears of it again.

**One `add` of a row runs at a time.** If whoever began it is ended, it goes on, and the next look notes how it went. If it was
cut off as well, by a restart for example, and has left something there, that may be only half and is said. If nobody knows how it
went for two hours, that is said too.

**An old note without `file` and `is` counts only if the thing is still there.** A different value stays as it is. Only
[names in a list of settings](#names-in-a-list-of-settings) follow by themselves, in both directions.

## Until 5 January 2027: which lines run at all

The installed harness notes on every machine which lines of its own functions have run, in `~/.local/state/agent-harness/gone-through`:
one file for each source file, one byte for each line. No argument, no text and no time goes in, and nothing leaves the machine by itself.
What no machine has gone through in seven days is then looked at and taken out. It costs a hook 2 ms, stops by itself on 5 January at
12:00 in India, and `harness_core/gone_through.py` leaves with the version after that. It doesn't see what runs from a checkout, what
travels to another machine (`trip.CODE`, `ways_away.OWN`) and the scripts that load nothing of `harness_core`, such as
`version_there.py`. No line of those counts as unused because of it.

## A row

```toml
[[row]]
id = "claude.effort"                 # small letters, once in the list. With claude, codex or antigravity in it, it is only
what = "Claude's effort in a shell"  # said where agents of that provider work
setting = "~/.claude/settings.json"
key = ["effortLevel"]
is = "xhigh"
add = true
but = { laptop = "the owner's own settings" }
```

Each row has exactly one of these:

| | It holds if |
| --- | --- |
| `program = ["jq", "rg"]` | the shell of every agent finds all of them. A login shell finds more, so that is not asked. With `least = "1.7"` none is older than that, by the numbers at the beginning. One that doesn't say its version counts as good |
| `file = "~/a/file"` | it is there. With `holds = ["text"]` all of these are in it, with `is = "text"` that is all of it. `*` stands for any name of a file or folder, and one that fits is enough. If several fit, all have to be as in the list |
| `setting = "~/a/file.json"`, `key = ["a", "b"]` | the key is in that JSON or TOML file, with `is` also with that value, with `holds = ["x"]` if it is a list that has all of these |
| `names_from_there = true` | Git knows a name and an address for commits in every project of T3. A missing one comes from the same project on the machine that [keeps the commits](commits.md), and is set in that repository only |

- **`add`** is a command that puts it there. It runs in the home folder, nobody is there to answer it, and after five minutes it is
  ended. Only a change in what the row names is noticed, so an `add` has to stand being run again. If it ends with an error, what it was to put there isn't taken for whole, also if it is there. Only `is` proves that.
  For the first key of a JSON file `add = true` is enough: the line goes in, and nothing else in the file changes. That needs a
  path without `*`.
- **`same = true`** at a `file` below `~/`: it is brought from the machine on which the list is written, each time it has changed, and
  the home folder in it becomes that of the other machine. Such a row needs no `add`.
- **`but`** names the machines that go without, each with the reason. **`on`**, with a `why`, names the only ones that need it.
  Machines are called as in `[machines.NAME]` of host.toml.
- A row that can't be used costs only itself. A slip is said on the desk by the machine on which the list is written. Elsewhere it
  is a note in `harness doctor`, because an older harness may just not know a new word yet.

### Names in a list of settings

```toml
[[row]]
id = "claude.unused-tools"
what = "The list of Claude's tools that nobody here uses"
why = "they cost 11,000 tokens at every step, and nobody called one in 310,094 steps"
setting = "~/.claude/settings.json"
key = ["permissions", "deny"]
holds = ["Workflow", "ScheduleWakeup", "ReportFindings"]
add = true
```

With `holds` and `add = true` the harness puts these names into that list on every machine, and takes them out again as soon as the row
doesn't name them any more, is gone, or makes an exception of the machine. **So the way back for all machines is this one row.**

- Each machine notes which names came from here. What somebody else has put into the same list stays, also if the row names it too.
- A name that somebody has taken out by hand stays out, whoever had put it there, and that is said.
- **Whoever misses something** finds in `harness doctor`, or with `harness rules why Workflow`, why it isn't there and how it comes back: on this
  machine by taking it out of the list by hand, on all by the row.
- If the list is missing, cut off, or has a row that can't be read here, nothing is taken out: that row may be the one that wants them.
- The rest of the file stays letter for letter. A file that is a link, lies in a repository or is no JSON is left alone, and it is said why.

**Never give these an `add`:** sign-ins and keys, the entries for hooks, T3's list of tool servers, packages of the system, and
whatever can't be undone at once. A row without one is good enough to be told.

What belongs to the harness itself isn't in the list. Each installation puts that there, and what runs regularly and is late is
[said the same way](desk.md).
