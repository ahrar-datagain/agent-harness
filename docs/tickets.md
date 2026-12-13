# Use a project ticket service

Tickets stay in the team's existing workspace. The harness speaks version 1
of the ticket API. The service supplies the project preset, current roles,
allowed transitions and version numbers. Running the harness installer does
not sign you in, create a project or upload any files.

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
Confirm access and review the document before creating it.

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

Results are private JSON. Lists return one page and a `next` cursor.
Pass a non-null cursor back to the same command with `--cursor`. Continue
until `next` is null. A query stays scoped to the named project.

The following commands **write**. Use only a project you are allowed to
change. Read the issue before an edit or move and supply its current version.

```sh
printf '%s\n' '{"summary":"Check the import","type":"task"}' | uv run harness tk create EX
printf '%s\n' '{"priority":"high"}' | uv run harness tk edit EX-12 --version 7
uv run harness tk move EX-12 go --version 8
printf '%s\n' 'The checks passed.' | uv run harness tk comment EX-12
uv run harness tk link EX-12 blocks EX-14
```

For bulk creation send `{"issues":[{"summary":"First"},{"summary":"Second"}]}`.
Each page is one transaction. The default batch size is 500. Match a
different server setting with `batch_size` in the private configuration.
If a later page fails, earlier pages may have committed. The error reports
how many issues the service already confirmed.

Each write prints a request UUID on standard error. If the response is lost,
retry the original request with `--request-id` and the **same UUID, input,
session and batch size** within the service's replay window. Do not retry
with a new ID until you know what committed. A version conflict requires a
fresh read and a new decision. The client never forces a stale write.
A busy response includes the server's wait in seconds when available.

An exit of 0 means the request completed. Exit 2 means invalid input. Exit 3
means the service could not confirm the requested result. Commands do not
follow redirects or queue writes for later. Ticket descriptions, comments
and fields go through the local leak check. Add the optional private-name
list described in [the skills guide](adding-a-skill.md#check-for-private-names).

This client does not provide a hosted board, an event feed, agent presence,
checkpoints or a background relay. A server must offer those features before
a live integration can use them.
