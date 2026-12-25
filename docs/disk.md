# How full the disk is, and who has taken it

`harness disk` answers three questions about the machine it runs on: who has taken the space, how much came in a week, and in
how many days the disk is full at this rate. It only reads, and it deletes nothing.

```sh
harness disk                     # the last look, at once
harness disk --owner Codex       # the largest folders of one owner
harness disk look                # look at the whole disk now: about a minute for three million files
harness disk hourly --apply      # once on each machine: a reading every hour, a look every night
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
   >44              no      Codex
    12          +9          Nobody claims this
                               5.5  ~/notes-of-somebody
    60          +2          Can't be read by this user
                               /root, /srv/checks and 36 more
```

- **Each folder counts once,** for the owner of the nearest rule above it. T3's checkouts are not T3's records.
- **"Nobody claims this"** is what no rule names. That is where to look first. Give a folder an owner in
  `~/.config/agent-harness/host.toml`, and it gets a line of its own:

  ```toml
  [disk.owners]
  "~/archive" = "Old papers"
  "/srv/*" = "Databases for checks"
  ```

- Projects need no rule: T3 knows its own, and any other folder with a Git repository counts as one.
- **"Can't be read by this user"** has a size all the same: what the disk says is taken, without what the look has found.
- **Docker** keeps its folders to itself, so it is asked (`docker system df`), if this user may ask.
- **"Deleted, but a program still has it open"** comes back when that program ends.
- `>` means at least: the time ran out before all of it was read. Such a number is not compared with last week's.
- `again?` says whether it can be made or fetched again. It is no permission to delete.

## When somebody hears of it

**Too full is not zero.** It is the floor below which the machine can't do what it needs next. The floor is the largest of these:
what T3 wants for its next update (it copies its database first: 1.05 times the size and 256 MB), `keep_free_disk_gb` of
[`[room]`](room.md), and 5 % of the disk.

| What is said | When |
| --- | --- |
| `Somebody has to act now` | Less than the floor is free. Or so much went within 24 hours that as much again reaches it |
| `Soon` | At the middle rate of the last three days it is too full in 5 days |

- **First at the start of every session on that machine,** and in `harness brief`. When somebody has to act now, the line asks
  the session to tell its user.
- **On all other machines in `harness machines`.**
- **Any other disk of the machine** with less than 5 % free is named too, and a disk that can hardly take any more files.
- **If the look every night doesn't come any more,** that is said after three days. A timer that has stopped looks just like a
  disk on which nothing happens.

A clean-up by hand ends the days that count, and one busy day after it is no rate yet. Tried on 49 days of a real machine
(`tests/test_disk.py` has them), it spoke two to three days before each of the three times. Once it spoke for nothing: when
100 GB went within four days and then no more.

## Programs that clean up say so

A cleaner that does nothing looks exactly like one that has nothing to do. So each calls this at the end of every run:

```sh
harness disk cleaned docker-images --every 1d --removed 7GB --could 0
harness disk cleaned old-scratch --every 15m --could 70GB --refused "its keep file has a line that can't be read"
harness disk cleaned old-scratch --gone       # this program is no more
```

`--could` is what it has left, though its rules would let it go. `harness disk` lists all of them with their last run and the day on
which each last removed something. Somebody hears of one at the start of a session, if

- it leaves a gigabyte or more, and has removed nothing for three of its runs and at least a day,
- it refuses to work for as long as that, with its reason,
- it hasn't reported for as long as that.

One that finds nothing to remove is well, however long that lasts.

## What it costs

A look is one process at the lowest priority. It took 48 seconds for 2.9 million files on a busy machine and ends after 20
minutes at the latest. It runs between 1 and 6 at night by the clock of the machine, by day only if it was missed for three
days, and not at all while somebody holds the `pause_file` of [`[room]`](room.md). Kept are 30 days of readings and the sums of 60 looks, below `~/.local/state/agent-harness/disk/`.

## What it doesn't do

- It looks for owners only on the disk that holds the home folder.
- A Mac has no timer for it. There every session start takes a reading, and a look has to be started by hand.
- It cleans up nothing, and it doesn't check what a cleaner says of itself. What may go by itself is the next piece.
