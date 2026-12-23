# Put a finished walk on Colophon

One command takes the folder of a finished walk, publishes it as one page, reads every file back and says which
files may be deleted here.

```
harness ui publish FOLDER --subject bill-automation-walk --check     # show everything, send nothing
harness ui publish FOLDER --subject bill-automation-walk
```

It prints the link, the version and the files that may be deleted. **It deletes nothing itself.** The exit code is 0
when the walk is finished and 3 when it is not. `--json` gives the same as data. `harness ui status --receipt
walk-SUBJECT` shows the last result again, and an item points to it with `harness work prove ITEM --ac CODE --manual
--note "walk-SUBJECT"`.

## One address per subject

The subject is the last part of the address and never changes. A new walk of the same subject is a new version with
its own date, so a subject with a date in it is refused. Before anything is sent, the command lists what changes
against the live version.

An address that this project did not publish from this machine is left alone, whatever is there.

## Who can open it

- **The team (default):** `private`. Only members of the workspace can open it, after signing in.
- **Stakeholders:** `unlisted`. Anyone with the link can open it. That needs three options, every time:

```
harness ui publish FOLDER --subject bill-automation-stakeholders \
  --anyone-with-the-link-can-open-it \
  --pictures-show-data-of "a made-up client" \
  --every-picture-looked-at-by "NAME"
```

The statement is recorded. The command never changes the access of an address that exists. The team's walk and the
stakeholders' walk of one subject are therefore two subjects, and neither can be published into the other.

**Know this before the first unlisted walk.** Colophon keeps every version for good, and an older version opens for
whoever can open the address now. A picture that you take out later stays in the older version. Single versions cannot
be removed, only the whole site.

**The command cannot see what a picture shows.** It checks names, kinds and text. If a page goes to stakeholders, say
on the page who looked at its pictures.

## What it checks

1. **Before anything leaves.** The folder has an `index.html`, and every file that a page names is there. It holds only
   html, css, png, jpg, webp, mp4, webm and vtt, and the content fits the ending. No links, no names that start with a
   dot. The text files and all file names pass the leak rules of the workspace. No file is over 100 MB, no walk over
   1 GB or 2,000 files. One finding is enough: nothing is sent. The command works on a private copy, so a file that
   changes meanwhile does not go out unchecked.
2. **After sending.** Every file is read back and compared by size and SHA-256. Colophon writes its own tags into every
   page, a visit counter and link previews. Only these, in their exact form and place, are overlooked.
3. **From outside.** Without signing in, it opens the page, one picture and one recording. A private walk must refuse
   them. An unlisted walk must open, show the picture and the recording unchanged, and tell search engines to stay
   away.

Only then is the walk finished. A file here is listed as deletable only if it still has the bytes that came back. If the
address has an end date, nothing is listed, because Colophon deletes the site 30 days after it.

## When it stops

`NOT SENT` means that nothing left. `NOT FINISHED` means that something arrived and is not proven: delete nothing. In
both cases run the same command again. It looks first and sends only when the live version is not this folder, so a run
that was cut off costs no second publish and no second site.

A run that was killed leaves its private copy in `~/.local/state/agent-harness/walks/SUBJECT` until the same subject is
published again. `harness gc` names such copies, and `harness gc --fix --scratch` removes those older than 14 days.

## The key

The sign-in of the `colophon` program cannot read a picture back. The command uses a key of its own from the harness
vault, named `colophon-walks`. The owner of the workspace makes it once; without it, the command prints the line to
type. The key can publish, change access and delete any site of its workspace. The command only sends GET requests and
runs `colophon publish`. It takes the key out of its environment at the start and gives it to that program alone.
The vault forgets a key after 90 days without use. At Colophon it stays valid until it is revoked under **API keys**.
