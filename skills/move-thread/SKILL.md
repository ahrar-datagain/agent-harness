---
name: "move-thread"
description: "Use when the owner or a lead says to move a T3 thread or a project to another machine, 'continue on the other machine', or that a machine is full. Skip moving files, branches or a deployment."
---

# Move a thread to another machine

`harness move` lists the machines and what stands where. One line does the rest. It takes the conversation, all branches
and everything still open in them along, and changes nothing if it can't.

## Your own thread

Stay, and say why in one sentence, only if you are in the middle of a release step or your next step needs something that
exists only here. Then move right after that step.

1. **Come to a safe point.** Finish the step you are in. Stop what you started. Your helpers must have ended, or have gone before you.
2. **Ask:**

   ```sh
   harness move thread --to MACHINE --notes PATH
   ```

   Name with `--notes` every folder or file outside your repositories that you need, such as `/dev/shm/...`. Repeat it
   for more. Commits of other threads go along if your conversation or notes name their number.
3. **Do what it prints.** Either the thread goes once your turn is over, or it tells you which card to put up with
   `t3_thread_handoff` so that a person confirms it. Tell the person first what it says about secrets. It also names what
   stays here, such as commits that nobody mentioned. If you need one, write its number in an answer and ask again.
4. **Your last answer is the brief** that you and others read over there: what is done, what is open, commit ids, who
   waits for what. T3 lets you go on at once there. If you should stand still, say so in it. Then end your turn and start
   nothing new.

If it says no, it says why and what to do. Don't work around it. Without a folder of your own, call `t3_worktree_handoff`
first.

## Another thread

Only when the owner or its lead asked for it. The thread must be on the machine where you run the command, so use `ssh`
for one elsewhere:

```sh
harness move thread --to MACHINE --thread ADDRESS --notes PATH
```

**Your helpers can go the same way.** Repeat `--thread` for several. Each keeps its conversation and stands by itself over
there: from then on you reach it only with its new address, and it writes to you itself when it is finished. The old task
number no longer reaches it.

It waits until the thread rests and wakes nobody here. **Its last answer decides what it does over there.** If that says
"next I will ...", it does so. Give its lead the new address as the command prints it, link and both numbers: nobody can
write to the old one. Pass on what the last line says about the old entry in T3: whether it can be deleted, what lies only
there, or that nobody knows. Without a clear yes it stays.

## Over there

The first thing you hear is where you are, what has arrived and what your last answer was. Go on from that answer, and not
from the end of the conversation: T3 can put old messages there. Begin your answer with your new address, link and both
numbers. If you were a helper, it names your lead: T3 no longer reports for you, so write to your lead yourself when you are
finished. If it says that your folder isn't complete, run the command it names before anything else. Then make one check
of your project run, and tell your lead that you are here.

## A project that isn't there yet

`harness move project FOLDER --to MACHINE`. It never writes to a folder that is there already, so it can be repeated.

Setting `move_without_click` in `host.toml` is the owner's permission. Never add it yourself. `docs/move.md` in Agent
Harness has the rest: what goes along, what stays, and what keeps a thread here.
