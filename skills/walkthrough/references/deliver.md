# Name and deliver a complete walk

Check the final file. Reuse verified evidence. Do not start a second recording
for an upload. Use the requested account, existing folder and retention
policy. Keep private values out of the skill. Never infer the account from
connectivity.

## Everywhere

Use the workflow, actual start date and time with zone, verified roles
in order of first appearance and environment. Use the user's convention
when specified. The [helper](../scripts/delivery.py) generates names from
the recording time. For other recordings supply an offset-aware timestamp
from the actual capture record. Example inputs here are fictional.

```sh
python3 -I -B scripts/delivery.py title --workflow "Export" --environment "Example A" --started "2026-12-14T09:30:12+00:00" --zone UTC --role "Editor" --role "Reviewer"
```

The example prints two lines:

```text
Title on the page: Export walk 14 Dec 2026 09-30-12 UTC — Editor + Reviewer [Example A]
Name of the file: export-walk-14-dec-2026-09-30-12-utc-editor-reviewer-example-a.mp4
```

Write the title above the recording on the page, and call the file by its
name. A file with a space or a “—” in its name never shows on a page. A page
keeps the name of its subject for good, with no date in it.

Do not claim an unavailable role. Label partial takes before delivery.
Keep screenshots requested for key decisions alongside the relevant
workflow, named by workflow, role, time and step. If the latest request
asks for full videos alone, keep screenshots as private working evidence.
Never substitute a gallery of clips for a full walk.

- Confirm the request covers the transfer, explicitly or by clear
  implication. Use existing authorization for the exact purpose. Use only
  the verified destination.
- Preserve authorized business detail without masking it. Exclude
  credentials and unrelated private screens at capture. If the audience
  exceeds the approved scope, explain exactly what differs and hold only the
  affected transfer. Do not re-ask after the user has resolved that same issue.
- Keep raw logs, traces, OCR, internal reports and intermediate frames out.
  Keep technical analysis separate from team videos. Preserve earlier versions.
- Check the uploaded copy. Give the user the verified links and a short issue
  summary. Protect an unmatched original in the permitted durable location.
  Report any hold and the next safe action.
- Leave every picture and video in place, even after publication. Never delete
  a folder that contains them. T3 threads need the original paths. Only the
  cleanup program may remove temporary media, and only after 14 days.
- On any error, delete nothing. After verifying all required uploads, remove
  only this run's disposable non-media staging files and only as the approved
  retention policy permits.

Pin a defect to the exact version of the file and to its millisecond range.

## Choose the audience

A walk is private unless the owner names its audience. Anybody who has the
address can open an `unlisted` page. Choose it on purpose, for stakeholders,
and only after somebody has stated whose data the pictures show.

An old version of a page stays readable at its own address, also after a
picture was taken out of the newest one. On an `unlisted` page anybody with
that address can open it. “I'll take it out later” does not work there. Take
it out before the first upload.

Never open a private address later. All its older versions would open with it.
Stakeholders get a page of their own under a second name.

## Colophon site

Use it when the folder of the walk is finished: an `index.html` with its
pictures and recordings beside it.

```sh
harness ui publish FOLDER --subject NAME --check
harness ui publish FOLDER --subject NAME
```

1. The line with `--check` shows what would go out and what changes. It sends
   nothing, so run it early.
2. The same line without `--check` sends it, reads every file back and tries
   the address signed out.
3. For stakeholders use a second NAME and all three of these, every time:
   `--anyone-with-the-link-can-open-it`, `--pictures-show-data-of "WHOSE"` and
   `--every-picture-looked-at-by "WHO"`. WHO really looked at every picture.
   Such a page has no e-mail address and no private name but those in WHOSE.
4. Hand on `Link:` after all checks pass. For cleanup, consider only non-media
   files the command explicitly lists as safe to delete. Neither “Sent” nor
   “Read back” is enough. If the walk goes to Drive too, check that upload first.
5. `NOT FINISHED`: the walk may be there or still arrive. Delete nothing. Run
   the same line again.
6. `NOT SENT`: nothing left. Mend what the message names and run it again.
7. `harness ui publish --due` names what is older than 14 days and has a newer
   walk. It only reads. A page published by hand or under another NAME is
   never named.

- **NAME** is the subject, without a date, and stays for good. A new walk of
  the same subject is a new version.
- **Who can open it:** without more options only members of the workspace.
  For them the workspace's own setting for private names counts.
- **In the folder:** png, jpg, webp, mp4, webm, html, css and vtt, at most
  100 MB a file and 1 GB a walk. The page shows or links every file. What no
  page names is refused. So are scripts, forms, frames and anything loaded
  from another address. Put only what is for the reader there.
- **Names of files and folders:** only the letters a to z, digits and `. _ -`.
  For any other the command proposes one. Change it on the page too.
- **Recordings:** give each one a still picture (`poster`) and this sentence
  below it: If this video does not play, reload the page. If it still does not,
  a newer walkthrough has replaced it.
- **Pictures:** the command cannot see what they show. It refuses one whose file
  holds words, a place or a second picture beside the pixels. Every screenshot
  made with macOS does. The message has the line that mends it. A screenshot
  from Chrome has none of that.

A project can keep its recordings in the owner's own bucket. The line `Goes to`
says so, and nothing else changes for you.

All details are in `docs/walks.md` of the harness checkout.

## Google Drive

A project can ask for Drive. That is its choice, not a general rule. Its walks
go to Drive and to the Colophon site. If the request names only one of the two,
use only that one.

1. Check the target account, parent chain and stable folder ID. Prefer
   approved connected tools for identity, folder and upload. If
   they cannot access the specified account, use the authorized host
   route. Never switch personal accounts or sign in as somebody else.
2. Keep the existing sharing arrangement. Never create a restricted
   substitute folder, change permissions, invite people or move earlier
   recordings on your own.
3. Upload the final video to the specified folder. If a transfer times
   out, reconcile it by file ID, parent and checksum before any retry.
   A name match alone can be a duplicate.
4. Reload the destination. Check the exact parent, name, size, number of
   selected files, availability, checksum where provided and playback of
   the beginning, a middle handoff and the end. Use [Drive file metadata](https://developers.google.com/workspace/drive/api/reference/rest/v3/files)
   or equivalent. Report pending processing separately. A link alone
   cannot establish playback or the intended audience's access.

### Optional local inventory check

Use Python 3.11+ with a fresh listing of the submitted batch. Finish listing
all relevant pages and include every matching candidate so duplicate names
are caught. Use consistent private aliases for the verified account, parent
and file IDs. Convert byte counts to integers. Omit a checksum only if
the provider does not expose it. The exact JSON shape is below.

```json
{
  "account": "team",
  "folder": "walks",
  "listing_complete": true,
  "files": [
    {"name": "sample.mp4", "bytes": 4096, "id": "item-1", "parent": "walks", "trashed": false}
  ]
}
```

```sh
python3 -I -B scripts/delivery.py verify --account team --folder walks "$PRIVATE/sample.mp4" < "$PRIVATE/listing.json"
```

The helper has no network access and takes the expected account and folder
independently of the listing. It reports checksum matches separately from
metadata-only matches. Exit 3 means the inventory is unverified. It cannot
establish authorization, source freshness, playback or visibility. Never
delete a file based solely on its exit status.
