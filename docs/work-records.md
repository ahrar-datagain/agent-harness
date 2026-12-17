# Resume work from a private record

A work record is a short handoff with selected notes, evidence and links
to exact file versions. Start with the summary. Load a discussion, document
page or walkthrough segment only when you need it.

The private page shows the summary, revision, file labels, page numbers
and video timestamps. It opens each asset at the exact HTTPS version link
returned by the service. It loads no remote media automatically. The text
manifest stores identities and hashes and omits the URLs.

The workspace decides who can read a private site. Check that the audience
is suitable for **every** selected source, especially if a ticket or
conversation has narrower permissions. Saving an issue key does not copy
that ticket's access policy to a site. Never upload an agent directory,
private reasoning, sign-in files, raw logs or a whole chat by default.

## Check the connection

Use the approved, signed-in MCP command for the intended workspace.
The examples assume the Harness command is on your path.

```sh
harness records status --tenant example --mcp-client /path/to/approved-cli
```

Pass those two flags to every command below unless this agent already has
an [approved ticket profile](ticket-guard.md) with the same MCP client.
An existing profile supplies both values. The client must implement
`mcp --workspace <subdomain>` and verify the workspace on every call.
The guard does not configure a new account or ask for a bucket key.

Check the returned workspace ID and capabilities. Private work records
use site publishing, version listing and text reads. Connected files and
ranges are separate capabilities. A server may offer one before the other.

## Save a handoff

Write a short UTF-8 summary that names the goal, verified commit and
environment, what passed, what remains unverified, pending decisions and
the next safe step. Link evidence to the exact run. Keep source files in
a private approved directory. An example `record.json` in that directory
contains the following fields.

```json
{
  "project": "EX",
  "issue": "EX-42",
  "revision": "abc1234",
  "summary": "summary.txt",
  "evidence": {"verification": "checks.txt"},
  "history": {"decision": "approved-excerpt.txt"}
}
```

All file names are relative to the specification. Use regular, direct
UTF-8 files ending in `.txt`, `.md`, `.json`, `.jsonl` or `.log`.
Omit `history` when you have no approved conversation excerpts. Include
`--include-history` only with approval for those particular excerpts and
the destination. The built-in leak checks and local denylist still apply.

```sh
harness records save --spec /private/work/record.json --include-history
```

The first call reads the workspace and prepares a preview. No record is
uploaded. Review the project, revision, inputs, intended audience and
asset versions. When authorized, repeat with the exact returned digest.

```sh
umask 077
harness records save --spec /private/work/record.json --include-history \
  --apply-sha256 "$APPROVED" > /private/work/receipt.json
```

Check the exit status and receipt. The client requests private visibility,
then checks the resulting site's access, version, inventory, manifest and
text digest. It does not enable public links or share the site. Approval
holds and uncertain submissions remain unconfirmed. Keep the receipt with
the authorized ticket or handoff. It contains identifiers and a manifest
digest. It contains no access key.

The exact JSON request must fit the MCP service's 10 MiB limit. For longer
recordings or whole archives, put the original in approved object storage
and reference it as described below. Keep the summary and relevant excerpt
small. No existing delivery folders or retention policies change.

## Resume on another device

Sign in independently. Use the same workspace and an approved copy of the
receipt. Do not copy cookies or login files between machines.

```sh
harness records resume --receipt /private/work/receipt.json
harness records resume --receipt /private/work/receipt.json --part verification
harness records resume --receipt /private/work/receipt.json --part decision
```

If no receipt is available, use `harness records list` to discover private
records. Follow `--cursor` while `next` is present, even on an empty page.
Choose the right record and use `harness records resume --live-slug "$SLUG"`
to explicitly select its current version. Save the returned receipt before
continuing. This is a new selection. A pinned read never silently switches
to a later version.

The client reads only the needed UTF-8 byte ranges and verifies the selected
part's SHA-256. It checks access again before returning content. A summary
does not certify every referenced file. Recheck the live ticket, assignment,
approvals and evidence before acting. Resume never activates an edit receipt.

## Link media and other large assets

After the workspace owner enables a suitable storage connection, use the
dashboard to register an existing file or upload it into the approved folder.
The client does not change bucket access, upload media or mint sharing links.

```sh
harness records files
harness records asset --id "$FILE" --version-id "$VERSION" --compare /private/walk.mp4
```

A metadata check confirms the file identity and availability. The optional
comparison streams a local file and checks its length and SHA-256 against
the returned metadata. An ETag is only a validator. For a linked object whose service checksum is missing, supply an
independent SHA-256 in `source_sha256` on that reference. Use
`--source-sha256 "$DIGEST"` with `--compare` for the local original.
The result explicitly distinguishes matching the source from matching
service metadata. A source digest cannot establish which bytes a remote
viewer received. Check a separately authorized download before claiming
that the served content matches.

Add an optional `assets` object to the specification. Substitute actual
file and version UUIDs. Use an alias per point of interest. For example,
the following two aliases could identify a single-frame defect and the
page containing the expected result.

```json
{
  "assets": {
    "brief-banner": {
      "kind": "walkthrough", "id": "<video id>", "version_id": "<video version>",
      "start_ms": 4123, "end_ms": 4165
    },
    "expected-result": {
      "kind": "pdf", "id": "<document id>", "version_id": "<document version>",
      "page": 24
    }
  }
}
```

Additional supported kinds are `image`, `captions`, `evidence`, `history`
and `attachment`. Only live private references are accepted. Duplicate
references share a single lookup. Multiple versions require negotiated
`storage.lookup` support and are checked in batches of up to 200 pairs.
An omitted or changed pair stops the save.

Use `--part brief-banner` to retrieve that reference and recheck its
metadata. The authorized player or document viewer opens the content.
Check playback, seek, captions, access and the exact moment before
reporting a walkthrough delivered. A local checksum cannot establish
that someone else can play it.

### Move an existing viewer deliberately

Before changing where a page loads a recording, compare its content
security policy with the service's exact content origin. A page that
plays a video from one host may block a replacement on a different host.
For an approved migration, allow only the intended origin for `media-src`.
Programmatic downloads also need that origin in `connect-src`. Verify
image access, captions and the browser's real range requests. Keep
private PDFs as ordinary version links when inline objects are disabled.

Use the returned version URL unchanged. Never add authorization to the
URL or carry a temporary signed link into the record. Test with a
signed-in viewer, a separate signed-out viewer and a subsequent request
after access is revoked. Confirm the result before changing any existing
links or removing the original.

## Recover a failed write

Keep the same source, actor and approval. Repeating the approved command
checks for the exact published copy and verifies its bytes. The local
attempt marker is in the Harness state directory's `records/` folder.
It stays on the submitting device. A stable opaque destination allows
a second signed-in device for the same person to find an existing matching
copy. Avoid simultaneous first submissions from different devices.

If a confirmed earlier attempt ended without a site, repeat with the same
approval and `--retry-absent`. Only a verified missing destination permits
a retry. A timeout, permission error or held version does not. Do not delete
the only source or receipt while recovery remains uncertain.
