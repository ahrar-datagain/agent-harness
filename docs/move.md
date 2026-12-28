# Take a thread or a project to another machine

One command takes a T3 thread to another of your machines: its conversation, its branches, everything that is still
open in them, and its notes. It goes on working there, and here everything stays as it was.

```sh
harness move thread --to big                           # this thread, from inside it
harness move thread --to big --thread ADDRESS          # another thread of this machine that rests
harness move project ~/Documents/shop --to big         # set a project up there. Can be repeated
harness move                                           # what stands where, and what is on its way
```

**If anything goes wrong before the conversation leaves, both machines are as before, and one sentence says why.**

## Before the first move

The machine a thread leaves has to know the other one. Its `host.toml` (`~/.config/agent-harness/host.toml`) needs these
lines, the same ones that [runs on another machine](room.md) use:

```toml
[machines.big]
ssh = "big"                                  # as you would type it after `ssh`. It must work without a password
folder = "~/check-room"
python = "/Users/me/.local/bin/python3.15"
uv = "/Users/me/.local/bin/uv"
checkouts = []                               # only for runs. A move doesn't need it
move_without_click = true                    # see below. Leave it out, and a person confirms each move
```

A machine behind Windows needs its `shell` line too, as for runs.

The two machines also have to be linked in T3 with full access, the project has to stand on both, and somebody has to be
signed in over there with the account the thread uses. The command checks all of that and says what is missing. **The
other machine needs no harness of this version:** what has to run there is sent along. It needs Python 3.15, which the
line `python` names. Only a move with a click, of a thread with several repositories, needs the harness there to know
this command, because then the thread itself completes its folder.

For the way back, the other machine needs such lines about this one.

## With or without a click

**As shipped, a person confirms every move.** The command gets everything ready over there, then T3 shows its card in
the thread. Nothing moves until somebody presses it. If the person says no: `harness move back MOVE`.

With `move_without_click = true` for a machine, threads go there without a click. That is the owner's permission for
that one machine, so only the owner sets it. It allows this and nothing else: moving a thread that somebody asked to
move with this command. The harness never answers a card, whoever put it up, and `harness move` keeps who asked. The
permission is read again right before the thread leaves, so one that was taken back in the meantime counts.

`--card` asks for a click even where none is needed. With several repositories a card can't take open work along: commit
it first.

## What happens

1. **It waits until the thread rests**, 30 minutes unless you give `--wait`. A thread that moves itself writes its last
   answer and ends its turn, and the rest happens in the background. If it can't go, it gets a message with the reason.
2. **It looks at both machines and changes nothing.** [What keeps a thread here](#what-keeps-a-thread-here) is said now.
3. **It gets everything ready over there** in a waiting folder, and compares every commit and file. Outside of that
   folder nothing changes yet.
4. **T3 moves the conversation.** That takes about two seconds. For that moment open work stands under HEAD as a commit,
   because T3 takes no folder with open work in one of several repositories. No branch and no file changes.
5. **Code and notes get their place** before the agent over there reads its first word. Here the folder gets
   its open work back and lets go of its branch, so that the thread can come back to it.
6. **The thread hears where it is**, if the harness over there has this version: from which machine it came, what has
   arrived, which files were held back and why, its new address, and [its last answer](#the-order-of-the-conversation)
   in its own words. If its folder should not be complete, the same moment completes it, or tells the thread
   to stop and which command to run.

One move at a time holds a thread and its folder. A move that breaks off anywhere is brought to an end by the next `harness move`. It asks T3 which side the thread is
on, and goes forward or back from there.

## What goes along

| | |
| --- | --- |
| Commits, staged, open and new files | Yes, each in the state it had |
| Stashes | No, they stay in the list where they are. The thread hears how many were made on its branch and what they are called, before it leaves and on arrival. Apply and commit one that it needs, or name its number in the conversation |
| Commits that only `refs/keep`, `refs/lead` or the reflog hold | Yes, if the conversation or a note names their number. They lie under `refs/keep/moved` there. The others stay. Those whose name has the thread's branch, its number or one of its open work items in it are named, as a project can have a thousand names of other work |
| Files and links in the thread's folder beside the repositories | Yes |
| Notes elsewhere, such as `/dev/shm/notes` | Only with `--notes PATH`, to the same path if possible. A file that is there already stays, and yours lies in `~/moved-notes`. The thread hears where |
| Files with secrets by their name or folder, such as `.env`, `.netrc`, `.kube/config` or a key ([the list](../packages/harness-core/src/harness_core/secret_files.py)), and notes with a password in them | **No.** Each is named with the reason and the line in it, before the thread leaves and on arrival. One that is open work in a repository, so that Git doesn't ignore it, goes along and is named |
| What Git ignores | No, unless `--notes` names it. Files with secrets by their name are named like those above, and folders that are ignored as a whole are counted: nobody looks into them. Other files are not named |
| A change in a file that Git was told not to look at (`git update-index --skip-worktree` or `--assume-unchanged`) | No, it stays like the settings of a machine that it mostly is. The version that Git knows goes there, and each such file is named on both sides |
| The content of a submodule | No, `git submodule update --init` fetches it. Commits that lie only in there keep the thread here |
| [What the owner has said and what became of it](owner-words.md) | Yes, with every note and the words in full, but no password. The old machine only says where the list is |
| A password in the conversation | **It goes along**, as part of the conversation. The command says which kind and when it was written |
| Pictures in the conversation | No. T3 takes only text, the newest 2,000 messages |
| Schedules, pull request watches, folders of finished helpers | No. They are named |

**An open [work item](work-tickets.md) stays open on the machine where it was started**. The command names it before the thread leaves, and the thread reads the same on arrival, with the command that
closes the item. Over there `harness work` doesn't know it. Don't start it again there: the ticket would have two open
items. To close it, bring its new commits to the machine that has the item, for example with a push and a fetch, and run the named
`harness work … land ITEM --sha=COMMIT --allow-cross-thread` there. Don't run `harness work done` in its place, also if
a message suggests it: it can judge the old files. `--sha` names the commit of one repository. If an item has files in
several, the others are judged as they lie there, so check out their new commits first, or hand all of it in with
`harness work submit` from a folder that has them.

Old full paths in scripts and notes keep working: a link leads from the old folder's path to the new one. It replaces
nothing, except a link of ours that leads nowhere any more.

## Helpers

**A helper that T3 started for another thread, for example with `delegate_task`, moves like any other thread**, with its own
conversation and its own work:

```sh
harness move thread --to small --thread HELPER --thread ANOTHER
```

`--thread` can be repeated. They go one after the other, whoever rests first, and one that has to stay keeps no other one
here. At the end stands who is where, and why somebody stayed. Your own thread goes by itself, after them.

| Who | What they hear |
| --- | --- |
| The lead | One message for all of its helpers that went together: title, old number and new address of each. If the lead gave the command itself, it reads the same in the output. From then on `task_status` and `task_cancel` don't reach them, and `t3_thread_send` does |
| The helper | That it stands by itself now, who its lead is and at which address, and that T3 no longer reports for it. So it writes to its lead itself once it is finished |

**Who gave a thread its work** is noted on this machine before it goes, for every thread and also with `--card`. Over there
T3 says that a person began it. So [the desk](desk.md) of its lead still knows it.

A helper that still works goes at the end of its turn, so its lead gets the result first, as always. A lead that has moved is
told where it is now, and the helper hears that address. If the lead can't be reached, the helper goes all the same. The
command says that the lead was not told, and `harness move` tries again for a day. The same if the lead has just asked a
person something: T3 would take the message for the answer. What the helper hears comes from the harness that is installed
over there. If that one is older, the lead is told to write to its helper first.

**Two kinds can't go like this.** A helper that runs inside its lead's own session has no conversation of its own. One that
shares its lead's worktree can't go as long as its lead works there: T3 gives a folder of its own only to a thread that
works in the project's own one. It goes once its lead has gone or is archived, or its lead starts a new one over there.

A fork can go, and what was said before it was forked stays here: T3 takes only what is the thread's own, and the command
says so.

## Afterwards

The command prints the new address: a link that opens the thread in T3, on a computer and on a phone, and below it the
`environmentId` and `threadId` that an agent needs to write to it. **Nobody can write to the old one any more**, T3
refuses it. `harness move` keeps the list of old and new addresses, in `~/.local/state/agent-harness/moves` on the
machine the thread left. The old folder can go once you no longer need it: the record names the commits that were
compared over there.

### When the old entry in T3 may go

Nobody can bring it back afterwards. So the command says at its end whether it can go, and `harness move` says it of each
move. That is never drawn from what was written down. **Both machines are read at that moment and compared, message by
message:** its time, its sender and its text, here and in the thread as it is over there now.

| What it says | Why |
| --- | --- |
| The old entry can be deleted, with how many messages were compared | Each one was found over there |
| Keep it as long as anybody needs what lies only there, with how many messages and pictures | T3 takes only the text of the newest 2,000 messages along, at most 4 MB, cuts one that is longer than 200,000 characters, and takes no pictures |
| Do NOT delete it yet, with what did not arrive so far | The other machine was away, or its folder is not complete |
| Nobody knows, with the reason | One side does not answer, the comparison takes longer than 20 seconds, the thread went to another machine than the one that was made ready, or it is no longer over there |
| Nothing | It is deleted already |

**What the agent did in between goes with the old entry in any case:** its commands with their output, its thoughts and its
searches. T3 never takes them along, and the sentence says so. What T3 has written itself, such as that a helper is finished,
stays behind too and is only counted.

**What did not arrive goes there by itself.** The process that [looks who works where](neighbours.md#what-it-costs) goes on
with it, and stays as long as a move is open. It sees a person's click within seconds, and asks a machine that is away less
and less often, at most every ten minutes. If the thread is deleted before anybody has clicked, it takes back what was made
ready over there. After a week only `harness move` goes on.

That process is started by `harness move`, and by every agent that works on the machine. So there is one limit: if it ends
early on a machine where no agent works, for example because the machine was started again, nothing goes on until somebody runs
`harness move` there. The same holds with `HARNESS_RADAR=0`, which switches the process off.

**No step of a move needs the old entry once the thread has gone.** T3 keeps the messages there until somebody deletes the
entry, and clears them then, but it goes on saying where the thread went. So if somebody deletes it too early, the move is
completed all the same. Only what T3 did not take along is lost.

T3 always lets the thread begin at once there, with its own sentence "Continue where it left off". If it should stand
still, its last answer before the move has to say so. A thread that was settled before is asked to settle itself again at
the end of that turn, unless something is open or it has answered since. After a click nobody asks it, as it could have
got new work in the meantime.

### The order of the conversation

**The end of a conversation that has arrived can be old work.** T3 (0.1.17) orders messages by the number of their entry
in a turn. A message that never got one, such as one that was taken back from the queue or an answer that a restart cut
off, goes behind all others, whatever its time. T3 also puts the reports of helpers near the end. In one real move 23
older entries stood behind the last answer. We can't change that order from here: T3 reads and sends the conversation
itself, and takes no text from us for a move without a click.

Each message keeps its time. So the thread hears on arrival which answer was its last one by time, at which place of the
conversation it stands, that what T3 put behind it is no new work, and the answer itself, up to 4,000 characters. A
message that came after that answer and that nobody has answered is named as open, wherever T3 put it. If T3 left the
last answer itself behind, as it can with a very long conversation, the thread hears that and where to read it. An older
harness over there doesn't say it. Then go by the times, not by the places. With a card, what the thread gives as
`continuationPrompt` is always the last message.

## What keeps a thread here

- It works in the project's own folder. Its agent calls T3's `t3_worktree_handoff` first, which gives the thread a folder
  of its own and keeps its history.
- It is a helper that runs inside its lead's own session. [Other helpers](#helpers) can go.
- Helpers of its own still count as open.
- Another open thread has the same folder, also one that rests. Archive it if it is finished. Finished helpers don't count.
- It holds a lock that others here wait for (`harness lock status`).
- It came from another machine, and its folder is not complete yet: `harness move finish MOVE` first.
- Git cannot list the open files or check a submodule. Even a warning that Git skipped a folder stops the move,
  including when Git builds the tree with a temporary index. Check folder access and required filters, then try again.
- The checkout or its registration changes during the scan. As for [copies](copies.md), the final registered folder
  name may be a single link to the verified checkout. The folder must point back to the same registration and
  share the main repository's Git store. A link earlier in the path or a second link stops the move.
- A merge or rebase is half done, a conflict is open, or there is work in a submodule or in a repository inside a
  repository that would stay behind.
- A branch of the same name over there holds other work. An older state of the same work only moves forward. If another
  folder there uses the branch, the thread arrives without a branch and says so.
- A repository uses Git LFS.
- Nobody is signed in there, the model is missing there, or the disk is too full.

## Setting up a project

`harness move project` copies the folder as it lies here, with every branch and name, compares them, and only then gives
it its name there. **A folder that is there already is never written to.** Then it enters the project in T3, makes the
folder for moved threads if the project has several repositories, and gives each repository a remote for the way back.
Files whose name or folder says that they hold secrets, such as `.env`, `.netrc`, `.kube/config` or a key, stay here and are
listed, unless Git tracks them. A template such as `.env.example` goes along. **What is in the other files is not searched.**
`node_modules`, `.venv` and other caches stay too.

It does not keep the two copies in step afterwards, and it sets up no machine: accounts, T3 and tools have to be there.

## When T3 changes

The move uses a request of T3 that T3 promises to nobody. Before each use the command sends it for a thread that doesn't
exist. If the answer isn't the known one, nothing is moved, the command says so, and `--card` leads through T3's own card.
T3's own record of the thread decides whether it has gone, never our notes. If that can't be read, nothing is touched.

### After an update of T3

**A T3 with a large store can need minutes for its first start after an update. Don't restart it in that time.** It converts
the store first and answers everything with a 503 until then. `curl -s http://127.0.0.1:3773/` on that machine says
`{"status":"starting", …}` and at which step it is. A store of 55 GB took five minutes, and the link to other machines
about one more.

A move that is asked for meanwhile moves nothing and says why. If it is the T3 over there: `T3 on big doesn't answer over
its link right now`. If it is the one here, it says that T3 can't be asked, or that a command of `t3` failed. `--card`
doesn't help then either. Give the same command again once T3 answers.

**The new T3 takes up the turns that the update cut off by itself**, within seconds. So look at a thread before you write
"continue" to it, and write only to one that stays at rest. What it had running in the background is gone, and T3 tells it
so. A move waits for the end of such a turn, as for any other.
