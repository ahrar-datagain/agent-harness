# Rules that a program tries in every order

Some rules only go wrong in a certain order of events: a no comes in the seconds before the main line moves, or a writer hands in the next
part before the first one has landed. Nobody thinks of all these orders, and nobody sees them in the code. For such a rule there is a
model in `promises/`: the rule alone, written down so shortly that a program can try every order.

| Folder | What has to stay true |
| --- | --- |
| `yes-to-live` | What a reviewer has refused doesn't go live or leaves again, and what has its yes doesn't stand still. In TLA+. |
| `readers` | A no ends only with the yes of somebody who knows what it was about. In Lean. |

**A model checks the rule and not the code.** So it writes down once what it answers in each situation, in `answers.txt`, and the
[full check](release-check.md) of every version asks our functions the same. That takes seconds and needs neither Java nor Lean.

## When it is red

```sh
uv run python promises/compare.py
```

names the situation, what the model says and what the program says. `mended` is a no that a later yes to the repair has ended.

- **You didn't mean that:** your change breaks the rule in this order of events. Repair the change.
- **The rule is to be another one:** change the model in the same piece, as below.
- **A function has another name now:** enter it in the `program.py` that is named there.
- **The model has changed, or has no answers:** ask it again, as in step 3 below.

## Change a model

All commands run at the top of the repository.

1. Change the rule in the `.tla` or `.lean` file. Its steps name their places in the code.
2. Let a program try every order. In TLA+ all settings `Without…` have to break the promise that they name, and all others have to hold:

   ```sh
   (cd promises/yes-to-live
   for x in *.cfg; do echo "$x: $(java -cp ~/.local/share/tla2tools.jar tlc2.TLC -cleanup -config $x YesToLive.tla | grep -E 'violated|No error')"; done; rmdir states)
   ```

   In Lean `(cd promises/readers; lean Readers.lean)` says nothing if every proof holds.
3. `uv run python promises/compare.py NAME` asks the model of this folder and takes in its answers. If Java or Lean isn't there or ends before
   it is through, the answers from before stay, and it says so.

TLA+ needs Java and `~/.local/share/tla2tools.jar` ([version 1.7.4](https://github.com/tlaplus/tlaplus/releases/tag/v1.7.4)), Lean the version
in `lean-toolchain`.
The skill [`statechart`](https://github.com/cursor/plugins/tree/main/pstack/skills/statechart) by Lauren Tan brings both along and tells the shortest
way to a break in words.

## A new model

Only for a rule that has broken twice because of the order of events. The folder has the model, at least one setting `Without` a part that
has to break, `promise.toml` with the promise, the harm and what the model leaves out, and a `program.py` that puts each situation to the last
function that decides. A model without that comparison says "holds" whatever happens to the code.
