# How full the disk is, and who has taken it

`harness disk` answers three questions about the machine it runs on: who has taken the space, how much came in a week, and in
how many days the disk is full at this rate. It only reads. The one thing that it can delete are
[leftovers in the temporary folder](#what-may-go-by-itself), and only where somebody has asked for that.

```sh
harness disk                     # the last look, at once
harness disk --owner Codex       # the largest folders of one owner
harness disk look                # look at the whole disk now: about a minute for three million files
harness disk clean               # which leftovers of tests, builds and agents may go; --apply removes them at once
harness disk hourly              # the timer: a reading and the leftovers every hour, a look every night. Each installation sets it
harness disk cleaned NAME ...    # for programs that clean up, at the end of each run
```

**Why.** On 25 December 2026 a program refused its update, because the disk of its machine was full. It was the third time in
25 days. The free space of every day stood in a report that nobody read, and the program that was to clean up had deleted
nothing for 49 days. Each time somebody made room by hand, and it filled up again.

## What you read

```text
Somebody has to act now: 56 of 581 GB are free, and T3 needs 57 GB for its next update.
Looked at 25 Dec 03:10: 10,134,190 files in 412 s

    GB   in 7 days  again?  whose
    58          +3  partly  Docker, by its own word
    52         +11  no      T3
    44          +5  no      Codex
    12          +9          Nobody claims this
                               5.5  ~/notes-of-somebody
    60          +2          Can't be read by this user
                               /root, /srv/checks and 36 more
```

- **Each folder counts once,** for the owner of the nearest rule above it. T3's checkouts are not T3's records.
- **"Nobody claims this"** is what no rule names. That is where to look first. Give a folder an owner in
  `~/.config/agent-harness/disk.toml`, and it gets a line of its own. Your word counts more than a rule of the harness, and of
  two lines for one folder the lower one:

  ```toml
  [owners]
  "~/archive" = "Old papers"
  "/srv/*" = "Databases for checks"
  ```

- Projects need no rule: T3 knows its own, and any other folder with a Git repository counts as one. Each has its whole path as
  its name.
- **"Can't be read by this user"** has a size all the same: what the disk says is taken, without what the look has found.
- **Docker** keeps its folders to itself on most machines. Only there it is asked (`docker system df`), for a minute at most, and
  believed if it says more than what could be read.
- **"Deleted, but a program still has it open"** comes back when that program ends.
- `>` means at least: the time ran out before the whole disk was read. Then it stands at every number, what is missing stands
  under "Not read", and the look is compared with no other. Neither is one that went by other rules.
- A folder that is mounted in a second place counts where it really lies.
- `again?` says whether it can be made or fetched again. It is no permission to delete.

### Folders in shared memory

On Linux the same look lists the folders in `/dev/shm` by size. They take memory, so their sizes stay out of the disk
totals and the forecast. The difference from what the system reports includes loose files and what could not be read.
`harness disk --owner TEXT` accepts part of an owner's name or a thread ID. In `harness disk --json` this is `look.shared`.

A rule in `disk.toml` can name the owner. To find the thread that made a folder, the look checks its creation time
against completed commands and file changes in T3 and what agents said they created in the daily text. A mention in
a brief gives nobody a claim. With missing or conflicting evidence the maker stays unknown.

After a day without a change or a file read anywhere inside, the look checks for programs, sockets, containers and
the keep file as it does for temporary folders. Only the maker gets a reminder, at its next step on this machine.
Folders go together. Each is named once until it is used again. Nothing wakes a thread or removes a folder.

## When somebody hears of it

**Too full is not zero.** It is the floor below which the machine can't do what it needs next. The floor is the largest of these:
what T3 wants for its next update (it copies its database first: 1.05 times the size and 256 MB), `keep_free_disk_gb` of
[`[room]`](room.md), and 5 % of the disk.

| What is said | When |
| --- | --- |
| `Somebody has to act now` | Less than the floor is free. Or it will be within 12 hours, and it was not as low in the three days before. The pace is that of the stretch between two readings in which the least went, of the last three. Each is 50 minutes or longer. So copies that come and go for an hour or two are no news, and with fewer stretches nothing is said. One stretch of three hours or more, in which nobody has read the disk, is enough by itself. If it goes so fast that half an hour is left, it is said in any case |
| `Soon` | At the middle rate of the last three days it is too full in 5 days |

- **First at the start of every session on that machine, if somebody has to act now.** Then the line asks the session to tell its user.
  What is only `Soon` stands in `harness brief`, and once on the desk of whoever leads the machines. It comes on top of the ten lines of a brief, so nothing else is cut off for it.
- **On all other machines in `harness machines --details`,** also of a machine that gives nothing to runs, such as a Mac.
- **At the start of sessions on the other machines,** if somebody has to act now and no session on that machine was told so for a
  day. Only whoever works in the main folder of a project is told, and only they count: a session in a worktree and a helper
  answer whoever has sent them, who can be on another machine. A thread that only goes on has heard nothing. If T3 can't be
  read there any more, the others always say it, because then no session begins there. `harness radar` shows it. It travels
  with [the list of who works where](neighbours.md), so it needs T3 on that machine and a line in `[machines]`.
- **Again on the same day** if another disk of that machine fills up, or the same one after it had room in between.
- **Also when not one byte is left there.** Then that machine can't take part in the exchange any more. Whoever asks it gets the
  full disk as the answer.
- **Any other disk of the machine** with less than 5 % free is named too, and a disk that can hardly take any more files.
- **If the look every night doesn't come any more,** that is said after three days. A timer that has stopped looks just like a
  disk on which nothing happens. `harness doctor` says how the timer stands.

A clean-up by hand ends the days that count, and one busy day after it is no rate yet. Tried on 49 days of a real machine, it spoke two to three days before each of the three times. Once it spoke for nothing: when
100 GB went within four days and then no more.

## Programs that clean up say so

A cleaner that does nothing looks exactly like one that has nothing to do. So each calls this at the end of every run:

```sh
harness disk cleaned docker-images --every 1d --removed 7GB --could 0
harness disk cleaned old-scratch --every 15m --could 70GB --refused "its keep file has a line that can't be read"
harness disk cleaned old-scratch --gone       # this program is no more
```

`--could` is what it has left, though its rules would let it go. `harness disk` lists all of them with their last run and the day on
which each last removed something. Whoever leads the machines hears of one, if

- it has left a gigabyte or more in three of its runs and for at least a day, and each time removed less than a tenth of that and
  less than a gigabyte,
- it refuses to work for as long as that, with its reason,
- it hasn't reported for as long as that.

One that finds nothing to remove is well, however long that lasts.

## What may go by itself

The timer removes it every hour. `harness disk clean` shows what would go now, and with `--apply` it goes at once.

| In `/tmp`, by the names that the programs give | Goes after |
| --- | --- |
| Runs of pytest (`pytest-of-*/pytest-N`), but not the last one | 1 day |
| Of these, one that was stopped before its end, as by a time limit | 1 hour |
| Tests and builds of Go (`go-build…`, `TestName…/001`) | 1 day |
| The scratch folder of a Claude conversation on this machine | 3 days, also since its last word |
| One whose conversation isn't on this machine. It may have moved, or something lies there for somebody | 14 days |

The time begins when anything in it was written, moved or read last. Linux writes down the first reading after a change and then
one a day, so what was read counts a day longer.

pytest itself keeps three runs. One that was stopped hard leaves its lock behind, and then pytest waits three days: on 26 December
2026 a hundred of them had 9 GB on one machine by noon. The number of its process stands in the lock. If no Python of the same user
has it any more, also in no sandbox, that run is over, and an hour counts, without the day for what was read. If one has it, the run
may go on, and it stays for two days after its last change: in another sandbox somebody else can have the same number. That holds for
the tests of every project.

**It stays all the same if**

- a program works in it, has a file of it open or in memory, listens on a socket in it, or was started with its name. That is
  asked again right before a folder goes, if the last answer is older than a second,
- a container has it, also one that is stopped. If the `docker` command is there and gets no answer, nothing goes. "Permission
  denied" is an answer: whoever may not ask Docker has started no container. So is the `docker` of Windows' Linux that only
  says that there is no Docker in it,
- somebody has the conversation open, or a scratch folder has a Git repository in it,
- it has a file of another user or a mounted disk in it, or not all of it can be read,
- `~/.config/janitor/keep` names it: `path /tmp/x 2027-01-31 who why` counts until that day. If nobody can read a line of that
  file, nothing goes, because somebody wanted to keep something.

Everything else in `/tmp` belongs to somebody and is never looked at: browsers, Playwright, single files, whatever a person
made there. What must stay longer than that belongs into a folder of its own anyway, because `/tmp` can be empty after any
restart. Of a program that hides what it does, as an agent for keys does, only what it was started with counts. A Mac can't say
what is in use, so there nothing goes. While somebody [holds the room of the machine](room.md), for example for a release, the
timer waits for the next hour.

The timer says after each run what it has removed and left, as `temporary-folders` in the list of
[programs that clean up](#programs-that-clean-up-say-so). So if it can't work for days, somebody hears of it. Without
the timer, nobody waits for it. Two never work at once.

## When T3 can't clear its write log

T3 writes into a log beside its store (`statev2.sqlite-wal`) and clears it whenever nobody reads. On 26 December 2026 three programs
whose ssh connection was gone read the whole store for 18 minutes. The log grew to 1.4 GB, and T3 answered up to 4.6 seconds late.

Each look asks for the size of that log, and for nothing else. Over 300 MB it finds out once a minute who is reading at that moment.
Whoever has read for two minutes without a break is ended if that is safe. Everybody else is named on the desk of whoever leads the
machines, with the reason:

> On MACHINE T3's write log is over 300 MB, so T3 answers late. `python3.15` (process 4711, from OTHER, since 11:31 IST) reads without a
> break. Not ended: process 4700 `bash` waits for it.

**It ends a program only if all of this is so.** Then nobody gets a message, and [its command is written
down](listener.md#a-command-over-ssh-that-nobody-waits-for-any-more):

- It belongs to the same user, and its parent is gone. So nobody waits for it.
- It was started over ssh from one of our machines, in a login session. A service, for example a backup, also has no parent.
- It has the store open for reading only. With the log that says nothing: SQLite opens that for writing also for a mere reader.
- Nobody can receive or find what it writes: no file, no program that is still there, no connection. The same holds for all that came
  with it, as in `export | gzip > FILE &`. Whoever left an export running in the background wants to have it.
- It is the same process and still reads, looked at again right before the end. First it is asked to go, ten seconds later it has to.

The reason is looked at again once a minute. So a reader whose caller goes away later is ended then.

T3 itself and what it has started itself never count. Whoever only has the store open holds up nobody, and isn't named either. If the
log is over 500 MB and nobody is seen reading, the line says that. It goes away by itself once the log is small again, after ten minutes
at the earliest. It has only the name of a program, because a password can stand anywhere in what that was started with.

Neither the store nor the log is opened for this. Who reads stands in `/proc/locks`. A Mac has no such list, so there only the line
about 500 MB can come.

## What it costs

The timer uses one process at the lowest CPU priority. A look took 48 seconds for 2.9 million files on a busy machine and ends after 20
minutes at the latest. It runs between 1 and 6 at night by the clock of the machine, the first one too, and by day only if it was
missed for three days. It doesn't begin while somebody holds the `pause_file` of [`[room]`](room.md), and never beside another
look. Kept are 30 days of readings and the sums of 60 looks, below `~/.local/state/agent-harness/disk/`. A session start reads
two small files, and takes a reading of its own only if the last one is an hour old.

### When disk priority works

The timers ask systemd for `IOSchedulingClass=idle`. To see whether the [Linux disk scheduler](https://docs.kernel.org/block/ioprio.html)
honors that request, read `/sys/block/DEVICE/queue/scheduler` for the disk that holds the files. The name in brackets is active.
Both `[bfq]` and `[mq-deadline]` honor the request. With `[none]`, the job competes with other work for disk access as usual.

For [work handed out](handed-out.md), the harness asks systemd for `IOWeight=5` on the whole group. Linux must give the
user's service manager the [`io` controller](https://docs.kernel.org/admin-guide/cgroup-v2.html#io-interface-files) and
enable weight-based sharing on the device. Without the controller, `systemctl` can still show the requested weight even
though the group has no `io.weight` file.

## What it doesn't do

- Apart from `/dev/shm`, it looks for owners on the disk that holds the home folder. If `/` is on another disk, the system
  isn't in the list.
- On a Mac "Can't be read by this user" is mostly the system itself, on a sealed disk of its own, and what Time Machine still
  keeps of deleted files. Both take from the same free space.
- A Mac has no timer for it. There every session start takes a reading, and a look has to be started by hand.
- It doesn't check what another program that cleans up says of itself.
- It never touches earlier installations of the harness, checkouts, records of agents or anything outside of `/tmp`.
