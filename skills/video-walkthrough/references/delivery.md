# Name and deliver a complete walk

Resolve the recording request, account, existing folder, role labels,
environment, time zone and retention policy from the user's latest
instructions and project settings. Keep actual account identities, IDs,
links and private values out of the shared skill. Do not invent a
destination or use a different account merely because it is connected.

## Title and contents

Use the workflow, actual start date and time with zone, verified roles
in order of first appearance and environment. Use the user's convention
when specified. The [helper](../scripts/delivery.py) generates names from
the recording time. For other recordings supply an offset-aware timestamp
from the actual capture record. Example inputs here are fictional.

```sh
python3 -I -B scripts/delivery.py title --workflow "Export" --environment QA --started "2026-12-14T09:30:12+00:00" --zone UTC --role "Client Admin" --role "System Admin" --role "Internal Manager"
```

The example yields `Export walk 14 Dec 2026 09-30-12 UTC — Client Admin + System Admin + Internal Manager [QA].mp4`.

Do not claim an unavailable role. Label partial takes before delivery.
Keep screenshots requested for key decisions alongside the relevant
workflow, named by workflow, role, time and step. If the latest request
asks for full videos alone, keep screenshots as private working evidence.
Never substitute a gallery of clips for a full walk.

## Upload only the requested material

1. Confirm the request covers the transfer, explicitly or by clear
   implication. Use existing authorization for the exact purpose. Check
   the target account, parent chain and stable folder ID. With Drive,
   prefer approved connected tools for identity, folder and upload. If
   they cannot access the specified account, use the authorized host
   route. Never switch personal accounts or sign in as somebody else.
2. Keep the existing sharing arrangement. Never create a restricted
   substitute folder, change permissions, invite people or move earlier
   recordings on your own. Preserve authorized business detail without
   masking it. Exclude credentials and unrelated private screens at
   capture. If the audience exceeds the approved scope, explain exactly
   what differs and hold only the affected transfer. Do not re-ask after
   the user has resolved that same issue.
3. Upload the final video to the specified folder. Keep raw logs, traces,
   OCR, internal reports and intermediate frames out. If a transfer times
   out, reconcile it by file ID, parent and checksum before any retry.
   Preserve earlier versions. A name match alone can be a duplicate.
4. Reload the destination. Check the exact parent, name, size, number of
   selected files, availability, checksum where provided and playback of
   the beginning, a middle handoff and the end. Use [Drive file metadata](https://developers.google.com/workspace/drive/api/reference/rest/v3/files)
   or equivalent. Report pending processing separately. A link alone
   cannot establish playback or the intended audience's access.
5. Give the user the verified links and a short issue summary. Remove only
   the staging files this run owns after verification and according to
   the approved retention policy. Protect an unmatched original in the
   permitted durable location. Report any hold and the next safe action.

## Optional local inventory check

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
