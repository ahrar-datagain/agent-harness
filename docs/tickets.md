# Create and find tickets

Use `harness tk create` to file a ticket. An agent needs to call this command
explicitly. A compaction or a new conversation does not file a ticket.
When a service is connected, it supplies the workflow and official issue keys.
Without a connection, Harness can keep a private text record on this machine.

Projects can [require a fresh ticket before each agent write](ticket-guard.md).
Use `harness tk refresh ISSUE` in the editing session after an assignment,
comment or scope change. An offline draft cannot authorize an edit.

Use [deadlines and handoffs](ticket-context.md) to see what needs attention,
read the current context without taking ownership, find an existing site or
file, and share feedback about a particular version.

## Save a ticket during an outage

From the harness checkout, use the same command with or without a service.
Replace `EX` with the project key. The summary is the title. Keep details in
the description and any project fields. Standard input keeps them out of
command arguments.

```sh
printf '%s\n' '{"summary":"Check the import","description":"Compare the rows with the source file.","type":"task"}' | uv run harness tk create EX
```

- With no configured service, an unreachable service, or a missing ticket API,
  the result includes `storage: local`, `delivery: not_sent`, a local issue key,
  the request ID and the exact file path. Exit 0 confirms a **local save**.
  Report the local ID and location to the person who requested the ticket.
- If a write might already have reached the service, exit 3 remains an error.
  The `local` object identifies the saved copy with `delivery: unconfirmed`.
  For a failed batch, the file includes only rows whose creation is still
  uncertain or outstanding. The confirmed count and available server keys
  are recorded separately. Keep the original request for reconciliation.
- Permission failures, missing keys, mismatched workspaces, rejected input
  and failed privacy checks still return errors. A local write failure also
  returns an error. Never report an official ticket without server confirmation.

Use `create EX --local` to stay offline explicitly, or `create EX --require-service`
to require a remote result and disable the fallback. These options are mutually
exclusive. Saved tickets are never sent automatically. Repeating an unchanged
request with the same `--request-id` in the same project and workspace returns
its local receipt. Reusing the ID with different content fails. A new invocation
without an ID is a new request.

## Read the text files

```sh
uv run harness tk projects --local
uv run harness tk list EX --local
uv run harness tk list EX --local --date 2026-12-15 --zone Asia/Kolkata
uv run harness tk view EX-LOCAL-00000000000000000000000000000001-1
```

Replace the example ID with a key from the list. `view` returns the full
submitted details. The calendar filter uses the system time zone unless
`--zone` names an IANA zone. Continue with the same flags and `--cursor`
when `next` is present. Use `--local offline` on these read commands to
find pre-setup records after connecting to a workspace.

The default location is
`~/.local/state/agent-harness/tickets/offline/<PROJECT>/<UTC-date>/`.
With a configured service, a digest of its origin and workspace replaces
`offline`. A custom `XDG_STATE_HOME` replaces `~/.local/state`. The first
save creates the directories with mode 0700 and the files with mode 0600.
Each submission produces one UTF-8 `.txt` file with readable, indented JSON.
A batch shares a file and every issue has its own ID. Keep the hidden
`.requests` receipts alongside the files. Manual edits invalidate checksums.

The records are snapshots. They contain the submitted details and an opaque
agent label. They do not capture chats, screenshots, credentials or raw session
IDs from the agent. Edits, comments, transitions and links still need the
service. Verify any uncertain outcome there before submitting anything again.

## Check the service first

Ask your maintainer for the API origin and the agent header name. An origin
is just the scheme, host and optional port. Never include a key in the URL.
In the harness folder, replace the example origin and run

```sh
uv run harness tk probe https://tickets.example.org
```

This checks `GET /api/v1/capabilities` without a credential. If you see
`tickets_server_unavailable`, check the API address and ask the maintainer
whether ticket support is deployed. A successful probe describes the server,
not your account. Do not send a key to another address to try to fix a 404.

## Connect your own workspace

Use a personal key issued by the ticket service. Reading and changing issues
needs the tickets scope. Applying project configuration needs the projects
scope and the corresponding permissions in the workspace.

Keep the following in the **private** user configuration. On Linux the
default is `~/.config/agent-harness/user.toml`. A custom `XDG_CONFIG_HOME`
replaces `~/.config`. macOS uses the same default.
Use an owner-only folder (mode 0700) and file (0600). If you already have
a file, keep your other settings. Replace all three example values.

```toml
[tickets]
backend = "service"
base_url = "https://tickets.example.org"
workspace = "example"
agent_header = "Example-Agent"
```

Save the personal key alone in `keys/tickets-agent` under that configuration
folder with mode 0600. A private `key_file` setting can point to another
absolute, owner-only file. Use a personal terminal or secret manager. Never
paste the key in chat, in the configuration, in a repository or into a
command. The worker refuses linked or shared keys.

Run `uv run harness tk doctor`. It checks the public contract before reading
the key, calls `whoami`, compares the workspace ID or subdomain and reports
the intersection of the server and credential features. It does not print
the credential or the people who administer the workspace.

This is the user tier. A short-lived worker reads the key and makes the
requests. The key stays out of command arguments and the client environment.
A process with your own operating-system permissions can still read your
files. The agent header supplies attribution only. It uses an opaque session
label and an optional `host_label` you supply. It never uses the machine name.

## Set up a project

Use the real project key instead of `EX`. Keep the working document private
until you have checked it for project details. The first command gets the
server's `lanes@1` preset. You can select a different preset with `--preset`.

```sh
uv run harness tk projects
uv run harness tk init EX --name Example > tickets.json
uv run harness project add EX --version 0 < tickets.json
```

`project add` and `tk setup` use the same path. Without `--apply` the
request is a dry run. Version 0 means you intend to create a new project.
Some servers only preview existing projects. If the project is missing
or hidden, the preview reports that limitation without creating anything.
Confirm access and review the document before creating it. The optional top-level `$schema` editor hint
is omitted from the wire request. Every configuration value sent to the
service is screened.

For an existing project, run `uv run harness tk project EX` for the
configuration version and `uv run harness tk config EX` for the current
document. Review the changes, preview against the version you read, then
include `--apply` only when authorized. For example, on version 4 run

```sh
uv run harness project add EX --version 4 < tickets.json
uv run harness project add EX --version 4 --apply < tickets.json
```

## Work with issues

```sh
uv run harness tk mine EX
uv run harness tk list EX
uv run harness tk view EX-12
uv run harness tk transitions EX-12
uv run harness tk comments EX-12
uv run harness tk history EX-12
uv run harness tk links EX-12
```

`mine` includes your own assignments and those of agents acting for you.
Results are private JSON. Lists return one page and a `next` cursor.
Pass a non-null cursor back to the same command with `--cursor`. Continue
until `next` is null. A query stays scoped to the named project.
Use `--page-size` for smaller pages (1 to 200). Replies over the configured
budget are refused with `tickets_response_too_large`. Above 80% of that
budget the worker emits a notice with the byte count. The default ticket
page budget is twice the measured 52,447,226 bytes for 200 comments of
256 KiB each. Set `response_bytes` in the private configuration to change
it. Server identity, capability and error documents use at most 1 MiB.

The following commands **write**. Use only a project you are allowed to
change. Read the issue before an edit or move and supply its current version.

```sh
printf '%s\n' '{"summary":"Check the import","type":"task"}' | uv run harness tk create EX
printf '%s\n' '{"priority":"high"}' | uv run harness tk edit EX-12 --version 7
uv run harness tk move EX-12 go --version 8
printf '%s\n' 'The checks passed.' | uv run harness tk comment EX-12
uv run harness tk link EX-12 blocks EX-14
```

When a transition requires evidence, pass `--details` to send the comment
and fields in the same versioned operation. For example, if the project
defines a hand-back transition, run

```sh
printf '%s\n' '{"comment":{"kind":"handback","body":"Checks passed"}}' | uv run harness tk move EX-12 hand_back --version 9 --details
```

A person-only transition must be performed by a person in the dashboard.
The client cannot substitute an agent or override that decision.

For bulk creation send `{"issues":[{"summary":"First"},{"summary":"Second"}]}`.
Each page is one transaction. The default batch size is 500. Match a
different server setting with `batch_size` in the private configuration.
If a later page fails, earlier pages may have committed. The error reports
how many issues the service already confirmed. Confirmed keys are returned
when the service supplied them. After a partial HTTP 413, reconcile those
issues and submit **only the remaining rows** in smaller pages with a new ID.
For a lost response or a server error the outcome may be unknown. Do not
change the page size or the input on an exact retry.

Each write prints a request UUID on standard error. If the response is lost,
check the remote result. To retry a creation that has a local record,
use `--require-service` after reconciling the original request. Repeat
`--request-id` and the **same UUID, input, session and batch size** within
the service's replay window. Do not retry
with a new ID until you know what committed. A version conflict requires a
fresh read and a new decision. The client never forces a stale write.
A busy response includes the server's wait in seconds when available.

An exit of 0 means the request completed. Exit 2 means invalid input. Exit 3
means the service could not confirm the requested result. Commands do not
follow redirects or upload local records in the background. Ticket descriptions,
comments and fields go through the local leak check. Add the optional private-name
list described in [the skills guide](adding-a-skill.md#check-for-private-names).
The list must be a regular file. It applies to free text and write content,
including project names. Project selectors in read-only lookups are validated
as identifiers. The built-in rules reject email addresses in outbound text.
Use a service-supported ID for an assignee or mention. You can also set
`token_prefixes` to an array of local token prefixes to reject in content.

This client does not provide a hosted board, an event feed, agent presence,
checkpoints or a background relay. A server must offer those features before
a live integration can use them.
