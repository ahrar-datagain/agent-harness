# Take a thread or a project to another machine

One command takes a T3 thread to another of your machines: its conversation, its branches, everything that is still
open in them, and its notes. It goes on working there, and here everything stays as it was.

```sh
harness move thread --to agents-1                      # this thread, from inside it
harness move thread --to agents-1 --thread ADDRESS     # another thread of this machine that rests
harness move project ~/Documents/shop --to agents-1    # set a project up there. Can be repeated
harness move                                           # what stands where, and what is on its way
```

**If anything goes wrong before the conversation leaves, both machines are as before, and one sentence says why.**

## Before the first move

The machine a thread leaves has to know the other one. Its `host.toml` (`~/.config/agent-harness/host.toml`) needs these
lines, the same ones that [runs on another machine](room.md) use:

```toml
[machines.agents-1]
ssh = "agents-1"                             # as you would type it after `ssh`. It must work without a password
folder = "~/check-room"
python = "/Users/me/.local/bin/python3.15"
uv = "/Users/me/.local/bin/uv"
checkouts = []                               # only for runs. A move doesn't need it
move_without_click = true                    # see below. Leave it out, and a person confirms each move
```

A machine behind Windows needs its `shell` line too, as for runs.

The two machines also have to be linked in T3 with full access, the project has to stand on both, and somebody has to be
signed in over there with the account the thread uses. The command checks all of that and says what is missing. **The
other machine needs no harness of this version:** what has to run there is sent along.

For the way back, the other machine needs such lines about this one.

## With or without a click

**As shipped, a person confirms every move.** The command gets everything ready over there, then T3 shows its card in
the thread. Nothing moves until somebody presses it. If the person says no: `harness move back MOVE`.

With `move_without_click = true` for a machine, threads go there without a click. That is the owner's permission for
that one machine, so only the owner sets it. It allows this and nothing else: moving a thread that somebody asked to
move with this command. The harness never answers a card, whoever put it up, and `harness move` keeps who asked.

`--card` asks for a click even where none is needed. With several repositories a card can't take open work along: commit
it first.

## What happens

1. **It waits until the thread rests**, 30 minutes unless you give `--wait`. A thread that moves itself writes its last
   answer and ends its turn, and the rest happens in the background. If it can't go, it gets a message with the reason.
2. **It looks at both machines and changes nothing.** [What keeps a thread here](#what-keeps-a-thread-here) is said now.
3. **It gets everything ready over there** in a waiting folder, and compares every commit and file.
4. **T3 moves the conversation.** That takes about two seconds. For that moment open work stands under HEAD as a commit,
   because T3 takes no folder with open work in one of several repositories. No branch and no file changes.
5. **The finished folders get their place** before the agent over there reads its first word. Here the folder gets its
   open work back and lets go of its branch, so that the thread can come back to it.
6. **The thread hears where it is**, if the harness over there has this version: from which machine it came, what has
   arrived, and its new address. If its folder should not be complete, the same moment completes it, or tells the thread
   to stop and which command to run.

A move that breaks off anywhere is brought to an end by the next `harness move`. It asks T3 which side the thread is
on, and goes forward or back from there.

## What goes along

| | |
| --- | --- |
| Commits, staged, open and new files | Yes, each in the state it had |
| Commits that only `refs/keep` or `refs/lead` hold | Yes, if the conversation or a note names their number. They lie under `refs/keep/moved` there |
| Files in the thread's folder beside the repositories | Yes |
| Notes elsewhere, such as `/dev/shm/notes` | Only with `--notes PATH`, to the same path if possible. A file that is there already stays, and yours lies in `~/moved-notes` |
| Files with secrets: `.env`, keys, notes with a password in them | **No.** They are named |
| What Git ignores | No |
| A password in the conversation | **It goes along**, as part of the conversation. The command says which kind and when it was written |
| Pictures in the conversation | No. T3 takes only text, the newest 2,000 messages |
| Schedules, pull request watches, folders of finished helpers | No. They are named |

Old full paths in scripts and notes keep working: a link leads from the old folder's path to the new one. It replaces
nothing, except a link of ours that leads nowhere any more.

## Afterwards

The command prints the new address: a link that opens the thread in T3, on a computer and on a phone, and below it the
`environmentId` and `threadId` that an agent needs to write to it. **Nobody can write to the old one any more**, T3
refuses it. `harness move` keeps the list of old and new addresses, in `~/.local/state/agent-harness/moves` on the
machine the thread left. The old folder can go once you no longer need it: the record names the commits that were
compared over there.

T3 always lets the thread begin at once there, with its own sentence "Continue where it left off". If it should stand
still, its last answer before the move has to say so.

## What keeps a thread here

- It works in the project's own folder. Its agent calls T3's `t3_worktree_handoff` first, which gives the thread a folder
  of its own and keeps its history.
- It is another thread's helper, or helpers of its own still count as open.
- Another thread is working in the same folder, or it holds a [lock](coordination.md) that others here wait for.
- A merge or rebase is half done, or open work lies in a submodule or in a repository inside a repository.
- A branch of the same name over there holds other work. An older state of the same work only moves forward. If another
  folder there uses the branch, the thread arrives without a branch and says so.
- Several repositories, and one of them uses Git LFS.
- Nobody is signed in there, the model is missing there, or the disk is too full.

## Setting up a project

`harness move project` copies the folder as it lies here, with every branch and name, compares them, and only then gives
it its name there. **A folder that is there already is never written to.** Then it enters the project in T3, makes the
folder for moved threads if the project has several repositories, and gives each repository a remote for the way back.
Files with secrets stay here and are listed. `node_modules`, `.venv` and other caches stay too.

It does not keep the two copies in step afterwards, and it sets up no machine: accounts, T3 and tools have to be there.

## When T3 changes

The move uses a request of T3 that T3 promises to nobody. Before each use the command sends it for a thread that doesn't
exist. If the answer isn't the known one, nothing is moved, the command says so, and `--card` leads through T3's own card.
T3's own record of the thread decides whether it has gone, never our notes. If that can't be read, nothing is touched.
