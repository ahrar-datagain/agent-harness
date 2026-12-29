# Passwords, keys and sign-ins

Keep secrets out of arguments and messages. Chat retains them. A command can save or print them.
A `fact` is readable. A `test-account` works across projects. A `service-key` is project-bound.

## Use a file by name

For an SSH identity file already approved as a service key for this project, store the text at `PATH`
in a hidden field. The original file stays in place. Reuse the entry by name.

```text
harness vault give NAME --kind service-key --for "WHAT" --project . --file FIELD=PATH
harness vault run NAME --file VARIABLE[=FIELD] -- COMMAND
```

The child gets a temporary file's path in `VARIABLE`. Omit `=FIELD` for one hidden field.
The vault removes the file when the command ends. Use `--env` for the value.

In `vault.toml`, `never` overrides `users`. The machine and project also need access.
If refused, stop and report it. Do not retry through another agent, machine, project or credential.

## When a sign-in fails

Use `harness vault worked NAME no` only for a definite rejection. Verify redirects with the person.
Signing out ends the shared session. Removing an entry leaves the password valid.
For a lost machine, shut it out, check `harness vault uses --machine NAME`, rotate credentials and end sessions.

## Consent on a password card

Add an optional field with `secret: false`, label
`May the site remember this browser? Type yes` and this exact line in the reason.

```text
The site may remember this browser and then asks for a code less often. Whoever gets at this machine could then sign in without a code.
```

## Recover the vault

Keep copies and their key on separate machines. If the old server works, run `harness vault tend` there and stop
`harness-vault.timer` and `harness-vault-server` first. On the replacement run
`harness vault up --back --copies COPY_HOST --key KEY_HOST`. Re-enter changes since the copy.
