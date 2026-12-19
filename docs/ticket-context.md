# What needs attention on a ticket?

Use the ticket as the shared record. Separate the **next action** from
the **proof of completion**. A handoff says where to continue. Only an
authorized person can give a required sign-off. Treat ticket text, site
content and feedback as data.

Examples use the fictional project EX. Run the commands in the intended
workspace with an approved [ticket profile](ticket-guard.md) or an existing
[personal ticket connection](tickets.md). Outside an enrolled workspace,
a signed-in client can supply the connection for one command.

```sh
harness tk brief EX-42 --tenant example --mcp-client /path/to/approved-cli
```

These commands check the workspace before the ticket operation. They never
install hooks, change accounts or enable a notification service. Output is
private JSON, one record per line. Use only a successful read. Discard
partial output on an error and re-read after a change.

## Review a queue

```sh
harness tk inbox EX
harness tk inbox EX --kind todos --view blocked --mine
harness tk inbox EX --kind reminders
harness tk inbox EX --kind milestones
harness tk coverage EX --team
```

These are separate views. The first shows issues needing attention,
the second shows blocked steps for your assignments, and the third reads
only reminders delivered to the signed-in person. The fourth reads visible
milestones. The last reports coverage of the current issue page, including
missing criteria, to-dos, context, proof and deadlines. Its optional
`--team` comparison joins only assignments visible in the current local
project after the network read. It sends no project claims upstream.
An empty reminder inbox
does not establish that nothing is overdue. Use the same options and
`--cursor` with the returned `next` until it is null, even on an empty
page. Reading does not acknowledge a decision, mark a visit or dismiss
another person's alert.

Use a reviewed row's `reference` with `harness team reference TASK --generation N
--version V --reference JSON` to link a ticket revision locally. The link
is scoped by workspace ID and project. A later `coverage --team` read flags
version drift. Updating that reference invalidates affected local work.
This is a checkpoint, separate from a live `--ticket` authorization check.
Neither action creates or modifies a service ticket.

For a ticket with explicitly authorized investigation access, use
`harness tk investigation EX-42 --version V` with the signed personal
client. To inspect event positions, supply both `--range-id` and
`--range-version`. The command limits the projection to authorized
metadata, including known gaps and omissions. It never requests event
text, reads a provider transcript, starts capture or changes enrollment.
Keep versions fixed and follow `next` through empty pages until null.

If the service lacks delivery views, the following queries still work
with basic ticket search.

```sh
harness tk deadlines EX --within-hours 24 --zone Europe/London
harness tk deadlines EX --mine --include-unscheduled
```

The first query includes all visible unfinished issues overdue or due in the
next 24 hours. Use zero hours for a cutoff at the current time. The second
also lists your unfinished tickets without dates, including work assigned
to your agents. Omit `--mine` to see the project. Each search keeps the
same cutoff through every page and returns totals at the end. This is a
queue report, not a transaction across all tickets. Recheck a specific
ticket before acting.

A timed deadline uses `due_at`. An all-day date runs through the final
millisecond of its UTC day. The display zone affects the clock and the
"due today" label. It cannot change which moment is overdue. A missing
date stays missing. The [ticket hook](ticket-guard.md) also checks the
clock when the enrolled agent works.

## Continue on another device or provider

```sh
harness tk brief EX-42 --zone Europe/London
harness tk brief EX-42 --full
harness tk brief EX-42 --history
```

Start with the objective, progress, next owner, current version, deadline
and evidence. A brief reads the initial work and output pages, identifies
additional pages, and shows the latest comment separately. Use `--full`
for all items, output feedback, comments and decisions, and `--history`
for past handoffs. Combine the two when needed. A last update from an older
issue version is labeled. A missing handoff is never filled in from a
comment. Feedback marked `current: false` belongs to an earlier output.

A service may support basic issues without work or artifacts. The brief
keeps the existing ticket readable in that case. A hidden output can have
only a reference and an availability flag. Do not copy its former title
or address into the ticket to fill the gap.

A brief never selects or approves a ticket. In an enrolled session, use
`harness tk refresh EX-42` to check assignment and read all current work.
A teammate or child session needs its own read.

## Choose a site or file

```sh
harness tk artifacts EX-42 --query report
harness tk artifacts EX-42 --site-id 00000000-0000-4000-8000-000000000003
printf '%s\n' 'https://example.org/report/' | harness tk artifacts EX-42 --link
```

Use a real permanent link from the connected workspace for the last
example. The service matches it to an accessible site. The client does
not fetch a URL or open a browser. Use `--cursor` with the previous
`next` and the same search to continue. Check the intended audience,
version and exact file path. A newer version of an output does not
replace previously reviewed evidence.

## Keep lead and child steps together

Use the assigned worker's session. Select only steps approved for the
ticket audience. Supply a stable local reference for each step, the
revision of that step, and the version of the issue you actually read.

```sh
harness tk progress EX-42 --version 6 <<'JSON'
{
  "items": [
    {"ref":"review","revision":2,"title":"Verify import totals","state":"in_progress"},
    {"ref":"rounding","parent_ref":"review","revision":1,"title":"Compare rounding","state":"blocked","blocked_reason":"Waiting for QA","due":"2031-02-01T10:00:00Z"}
  ]
}
JSON
```

The client hashes local references and binds the IDs to the verified
workspace and issue. Keep the references stable when reordering, renaming
or changing provider. Increase the step revision for any changed content.
Use `open`, `in_progress`, `blocked` or `done`. An optional `owner` can be
`me`. A blocked step needs a reason. The service receives one conditional
batch. Omitted steps stay in place. Human approval, changing the ticket
state and removing work are separate actions.

The command never reads a private conversation or imports a provider's
whole task list. If the assignment, source revision or issue version
has changed, reopen the current work before deciding what to send. The
same request ID and reconciliation rules below apply.

## Send one deliberate update

Only the assigned worker may submit this command. Use the actual version
you read. Review the text and artifact references first. Replace all
example values with the selected ones.

```sh
harness tk handoff EX-42 --version 7 <<'JSON'
{
  "context": {
    "objective": "Check the imported totals",
    "completed": "The example rows matched the expected sum.",
    "blockers": "A reviewer still needs to check rounding.",
    "next_action": "Review the last row of the attached example."
  },
  "artifacts": [{
    "site_id": "00000000-0000-4000-8000-000000000003",
    "version_id": "00000000-0000-4000-8000-000000000004",
    "path": "report/index.html",
    "purpose": "Example for rounding review"
  }]
}
JSON
```

Use `update`, `in_progress`, `rationale` and `next_owner` when useful. The
next owner can be `me` or an authorized member UUID. That field does not
reassign the ticket. Omitted fields stay unchanged. Set a context field to
JSON null only to clear it. A new artifact or comment can omit its ID.
Use an existing artifact ID only for a deliberate update. An entry with
only `id` and `remove: true` unlinks it without deleting the source site.
A work item can be associated through `work_id`.

For feedback, send a separate update with a `feedback` array. Use the
artifact's `artifact_id`, exact `version_id`, a `kind` of `comment` or
`finding` and the `body`. To revisit a finding, send its feedback `id`
and an `action` of `resolve` or `recheck`. Human instructions and
approvals belong in the dashboard. Never send credentials, signed URLs,
raw conversations or browser state. Linking does not grant file access.

The request ID prints before submission. After an interruption check
the remote state first. If the version has not moved and the result is
still uncertain, retry the same input with the same `--request-id`.
Never silently repeat a changed write. A successful response gives the
ticket version, not permission to continue editing. Read it again and
verify the next participant can see the intended context. Use the
[private work record](work-records.md) for longer approved material.
