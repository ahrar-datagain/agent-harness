# Put a finished walk on Colophon

During the walk, [time the actions](../skills/walkthrough/references/action.md) where permitted. Keep one line per action
under **Action timings** in the project's private walk file, outside the folder you publish. If no file is designated
and retention is permitted, the walker creates `~/.local/state/agent-harness/action-timings/PROJECT/WALK.md`.
Follow the [record format](../skills/walkthrough/references/action.md#read-the-result) so later walks can use the same
build, data size and conditions. Finished pictures cannot tell when someone pressed a key.

Write down which build you walked, as the page itself says it. For a reader who has to see the changed pages, or a check with
`harness land-check --require-visual`, hand the pictures in with `harness ui attach --route ROUTE --image PNG`, one pair for each page.

**Take the old picture too, before you change the page:** `--before PNG`, once for each `--image` and in the same order. For a page that
didn't exist say `--before nothing`. It lies beside the new one in the same receipt, as a picture of the kind `before`, or as
`"before": "nothing"`. Whoever reads gets both, and each says which it is. The verdict and the landing check are about the new one only,
so the old one may have another size, and without it all is as it was. If it can't be read as a PNG, nothing is kept.

One command takes the folder of a finished walk, publishes it as one page, reads every file back and says which files
may be deleted here.

```
harness ui publish FOLDER --subject bill-automation-walk --check     # show everything, send nothing
harness ui publish FOLDER --subject bill-automation-walk
```

It prints the link, the version and the files that may be deleted. **It deletes nothing itself.** The exit code is 0
when the walk is finished and 3 when it is not. `--json` gives the same as data.

`harness ui status --receipt walk-SUBJECT` shows the last result and when it was proven. Files may have changed since
then. For a fresh list of files you may delete, run `harness ui publish` again **without `--shows` or `--ran`**.
Repeating `--shows` can move a pin someone chose by hand. An unchanged folder needs no upload. A changed folder
publishes a new version. An item points to a walk with `harness work submit ITEM --note "walk-SUBJECT"`.

## Which outcome the walk shows

```
harness ui publish FOLDER --subject bill-walk --shows SHOP-5:9bd6d814 --ran 3fb5b39fd --check
harness ui publish FOLDER --subject bill-walk --shows SHOP-5:9bd6d814 --ran 3fb5b39fd
```

Repeat `--shows` for each outcome. Take at least eight characters of its ID from
`colophon work list SHOP-5 --kind criterion --json`. It must identify one current outcome of the ticket itself.
Project defaults don't count. The ticket must belong to the program's configured project. The named tickets take
precedence over the ticket of this thread. The check reads back their words before anything is sent.

Repeat `--ran` for each build. Give at least seven hexadecimal digits of the Git commit. It must be unique across the program's
repositories and the text of `index.html` must name it with at least seven digits. **Anyone who can open the walk can
read that number.** The command adds nothing to the page. When adding another outcome to an unchanged page, the
command shows the builds already recorded here for that exact version. Every ticket that names the same page
version shares its builds. Without any `--ran` for that version the build is unknown. When two builds of one
repository ran, the record keeps both and the workflow picks neither.

Only a proven walk records the ticket version, outcome ID, site and page version, repository and full commit.
The ticket writer pins that version beside each named outcome. **Named** says when someone used `--shows`
for the outcome. **Page published** says when Colophon created that page version. Both times are in UTC.
Naming the outcome again leaves the publication time unchanged. If it is unknown, the writer omits it.
If you choose **Use version**, the writer leaves your choice in place until someone names that outcome again.
If you edit the purpose or related work, you take over the link and later walks leave it alone.
**Unlink output** keeps that version off the ticket, even when you repeat `--shows`. A new version that
names the same outcome gets a new link. The writer picks up named outcomes on its next pass.
A general link moves when a new walk version is first reported. Rechecking the same version or adding a
build leaves the general link where you put it. A pin never marks the outcome as met.

The writer saves the ticket text first. If Colophon refuses a page, the other links still go through.
Run `harness tickets show SHOP-5` on the writing machine to see what it couldn't link and why.
After restoring a page, or to add an outcome, repeat the publish command with `--shows`. An unchanged folder
needs no new upload. If no thread is known for the ticket, the last lines give the command to pin it by hand.

**If someone rewords the outcome**, the old page no longer counts as proof of the revised outcome.
Repeating `--shows` with unchanged files prints the new wording but keeps the original page version.
The workflow checks what the ticket said when that version was published.
Walk the revised outcome, update the page to show what happened and publish the changed folder with `--shows`.

For each outcome, the machines share the latest version of a walk that named it. If someone pins an older version
by hand, the workflow cannot say what changed since that build. The original receipts stay here.

## One address per subject

The subject is the last part of the address and never changes. A new walk of the same subject is a new version with its
own date, so a subject with a date in it is refused. Before anything is sent, the command lists what changes against
the live version.

An address that this project did not publish from this machine is left alone, whatever is there. After a first send
that was cut off, the address counts as ours only if all of its content is what was sent, and every version there holds
the same. There can be two: an upload that was cut off can still arrive while the next run is sending. That run stops,
and the one after it finishes the walk.

## Who can open it

- **The team (default):** `private`. Only members of the workspace can open it, after signing in.
- **Stakeholders:** `unlisted`. Anyone with the link can open it. That needs three options, every time:

```
harness ui publish FOLDER --subject bill-automation-stakeholders \
  --anyone-with-the-link-can-open-it \
  --pictures-show-data-of "a made-up client" \
  --every-picture-looked-at-by "NAME"
```

The statement is recorded, and no option can be shortened. The command never opens an address wider than it is. The
team's walk and the stakeholders' walk of one subject are therefore two subjects, and neither can be published into the
other.

**Know this before the first unlisted walk.** Colophon keeps every version for good, and an older version opens for
whoever can open the address now. A picture that you take out later stays in the older version. Single versions cannot
be removed, only the whole site.

**Private names.** On a walk that anyone can open, every name on this machine's private list is refused, also where the
workspace allows such names in its files. Only the names that `--pictures-show-data-of` says may stand in the text. On
a walk of the team the workspace's own setting counts, and the command says when it did not check names. The subject is
checked like the title: it is part of the address, which anybody sees who gets the link. A name counts too when a line
break or a tag stands in it.

The list is `~/.config/agent-harness/leak-denylist.txt` ([what stands in
it](protect-a-repository.md#choose-private-names)). On a machine without it, no open walk goes out.

**Looked at means pictures and recordings.** Whoever is named in `--every-picture-looked-at-by` has looked at every
picture and at every recording to its end.

**The command cannot see what a picture shows, or hear what is said in a recording.** It also does not read what a
recording's file says about itself, such as the place of a phone. If a page goes to stakeholders, say on the page who
looked at its pictures.

**No e-mail address on an open page.** Cloudflare stands before Colophon and rewrites them there, so nobody could say
that the page arrived as it was sent. The command refuses such a page.

## Recordings in your own bucket

Recordings (mp4 and webm) can go into a bucket that the owner connected to Colophon. The project chooses that in its
`.harness.toml`:

```toml
[walks]
recordings = "bucket"
```

Without it they stay with Colophon, beside the page. The line "Goes to" says where they go. Page and pictures always
stay with Colophon.

**What it needs.** The owner of the bucket is signed in to the `colophon` program on this machine, the program knows
`colophon storage`, and exactly one connection takes uploads (Colophon, **Storage**, **Workspace connections**, **Enable
uploads**). If something is missing, the command says what to press and sends nothing.

**How it works.** Each recording becomes a site of its own, named `media-` and a number, with exactly the access of its
walk. The page stays as it lies in the folder: a file `_redirects` in the walk leads from `recordings/x.mp4` to the
recording. The same recording of the same walk is sent only once. Two walks never share one, so a private walk and an
open one cannot either.

**The order.** First every recording, read back and tried from outside, then the page. A file is called deletable only
when the page and every recording are proven. If a run of an open walk is cut off in between, a recording can be open
already while no page shows it. The last lines name each one with its address, and the same command finishes the walk.
After `kill -9` nobody can say it, but the numbers are in the record.

**Older versions keep what they had.** Each version has its own `_redirects`. When a project changes the setting, the
next run makes a new version and shows its recordings as changed. The earlier versions still show the recordings they
were published with, wherever these are.

**On the page.** Give each recording a still picture (`<video poster="pictures/x.png" …>`) and a sentence below it: "If
this video does not play, reload the page. If it still does not, a newer walkthrough has replaced it." On a private page
the sign-in of a reader lasts one hour. A recording that still has to load after that stops until the page is loaded
again. A page that anyone with the link can open has no such limit.

**Know this before you use it:**

- Colophon answers slowly for a bucket, and the command says so while it waits. In the first real run, 44 MB took
  80 seconds to send and about 40 to read back.
- Each recording takes one of the workspace's sites (1,000 on our plan), a changed recording another one.
- Page and recordings are several sites, so each can be opened wider or closed on its own. The command checks this in
  every run, not in between.
- Whoever deletes a walk has to delete its recordings too. The last record names all of them: `recordings` are those of
  the newest version, `earlier_recordings` all before it (`harness ui status --receipt walk-SUBJECT --json`).
- Colophon cannot delete in the bucket. Without its site nobody can open the file through Colophon any more, but it
  stays in the bucket until its owner removes it there.
- If the owner presses **Disconnect here**, no recording plays any more, and connecting again does not bring them back.
  Once the local files are deleted, the bucket has the only copy. The command says so below its list.
- The bucket itself must not be readable from outside. Whoever can read it sees every recording, also those of a private
  walk. The command cannot check this.

## Which old walks may go

```sh
harness ui publish --due
```

It looks at every subject that this project published from this machine, and names what is due at Colophon: versions and
recordings in the bucket, each with its ID. It only reads. A finished run says the same for its own subject. Ask again
later all the same: when a new walk goes out, the one before it is often not 14 days old yet. `harness gc` reminds you.

**A version is due** when all of this is true:

- Colophon published it more than 14 days ago, by Colophon's own clock.
- It is older than the live version. So neither the live version nor one after it is ever due, also after a rollback.
- The live version is one that was proven from here.
- No proven walk named an outcome for that version. A newer walk may not have reached the ticket, so the old
  version and its recordings stay protected even after a new declaration.

**A recording is due** when only versions that are due, or deleted already, ever showed it. Colophon lists the files of the
live version only, so this comes from the record on this machine. If a version stays that the record does not know, no
recording is named, and the command says why.

**The same subject is the same site at Colophon**, by its ID. No name is compared. So this is never named, and a person
has to delete it: a page that was published by hand, a subject that got another name, a walk that was published from
another project or machine. The walk of the team and the one of the stakeholders are two subjects. A newer one of the
team makes none of the stakeholders due.

A correction counts as a newer walk. The version with the mistake is due after 14 days too.

**Deleting is for good.** Whoever removed the local files after a proven run has no other copy. Colophon has no command yet
that deletes a single version, or the file of a recording in the bucket. The site of a recording, `media-` and its
number, can be deleted at Colophon. After that nobody can open the recording there.

## What it checks

1. **Before anything leaves.** One finding is enough: nothing is sent, and the message names the file.
   - The folder has an `index.html`, and it holds only html, css, png, jpg, jpeg, webp, mp4, webm and vtt. The content
     fits the ending. No links in the file system, no names that start with a dot, and no file or folder called
     `node_modules`, `__pycache__`, `_v` or `_media`.
   - **Names of files and folders have only the letters a to z, large or small, digits and `. _ -`.** A browser asks for
     `a b.png` as `a%20b.png`, and Colophon looks for a file of exactly that name. The file would arrive and never show.
     For any other name the command proposes one that no file here has yet. Change it on the page too. A page names a
     file exactly as it is called, and a folder with a slash at its end (`steps/`).
   - Every file that a page names is there, and **every file in the folder can be reached from `index.html`**, as a
     picture, a recording or a link, over other pages too. A file that nobody gets to is refused, because it may be a
     leftover.
   - A page holds all it shows. No scripts, forms or frames, nothing loaded from another address, nothing from
     `file:`, and no link to an address that only this machine or its network knows. A plain link to another page is
     fine. A picture written into the page or a style sheet itself (`data:`) is refused too, because nobody could check
     it. Save it as a file.
   - The text files, the file names, the title and the subject pass the leak rules.
   - A picture holds its pixels, their colours, its size and time, and nothing else. Words, a place, or a second picture
     that an editor or a phone put into the file keep it here. Every screenshot made with macOS holds such words, one
     from Chrome does not. `mogrify -strip FILE` takes them out. It comes with ImageMagick (on a Mac: `brew install
     imagemagick`).
   - No file is over 100 MB, no walk over 1 GB or 2,000 files.

   The command works on a private copy, so a file that changes meanwhile does not go out unchecked.
2. **After sending.** Every file is read back and compared by size and SHA-256. Colophon writes its own tags into every
   page, a visit counter and link previews. Only these, in their exact form and place, are overlooked.
3. **From outside.** Without signing in, it opens the page, one picture and one recording. A private walk must refuse
   them. An unlisted walk must open, show all three unchanged, and tell search engines to stay away. On an open page
   the one script that Cloudflare adds before the end is overlooked too.
4. **Once more.** The address must still have the access, the version and the end date it should have.

Only then is the walk finished. A file here is listed as deletable only if it still has the bytes that came back. If
the address has an end date, nothing is listed, because Colophon deletes the site 30 days after it.

## When it stops

`NOT SENT` means that nothing left in this run. If an earlier run was not finished, the command says so. `NOT FINISHED`
means that the walk may be at Colophon, or may still arrive, and is not proven: delete nothing. In both cases run the
same command again. It looks first and sends only when the live version is not this folder, so a run that was cut off
costs no second publish and no second site.

If Colophon holds a version back, the command says so and which version is live. It does not send again: somebody has
to let that version through at Colophon. A version that Colophon rejected never goes live, so only a changed walk is
sent after it.

Ctrl-C, `kill` and a closed terminal end the upload and remove the private copy, within a moment and also when Colophon
does not answer. A second one changes nothing. Once the walk is proven, there is nothing left to stop: the run says its
last lines and is finished.

After `kill -9`, or when the machine stops, the copy stays in `~/.local/state/agent-harness/walks/SUBJECT` until the same
subject is published again, and an upload that was already running may still finish. `harness gc` names such copies, and
`harness gc --fix --scratch` removes those older than 14 days.

## The key

The sign-in of the `colophon` program cannot read a picture back. The command uses a key of its own from the harness
vault, named `colophon-walks`. The owner of the workspace makes it once; without it, the command prints the line to
type. The key can publish, change access and delete any site of its workspace. The command only sends GET requests and
runs `colophon publish`, and gives the key to that program alone. For recordings in the bucket it also runs `colophon
storage list` and `colophon storage add`, without the key: Colophon takes them only from the person who is signed in.
It asks for the key last, after the folder, the subject and the statement were found good. A `COLOPHON_TOKEN` of the
shell is ignored, since it can belong to another workspace. A walk also stays in the workspace of its last version:
with the key of another one, nothing is sent.

The vault forgets a key after 90 days without use. At Colophon it stays valid until it is revoked under **API keys**.
