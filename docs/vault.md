# Passwords, keys and sign-ins

Keep values out of command lines and messages. Use `harness vault run` with a command you trust.
A program can save a secret or print part of it. A password typed in chat stays in the original message
even after the vault has it.

**Choose the audience before giving a value.** A `test-account` is available across projects.
Use a project-bound `service-key` for a private service. Every field of a `fact` is readable.
A changed Git origin can make a project look new. After verifying the move, a person can grant access
again from the new folder with `harness vault sort NAME NAME --project .`.

## When a sign-in fails

Run `harness vault worked NAME no` only for a definite refusal. A timeout leaves the answer open.
After a redirect, verify the new address with the person before allowing it.
Use the shared session in place. Signing out ends it for others.

Removing an entry leaves the password valid at the site. If a machine is lost, shut it out of the vault,
check `harness vault uses --machine NAME`, rotate affected credentials and end sessions at each site.

## Consent on a password card

To ask whether the site may remember the browser, include an optional field with `secret: false`
and label `May the site remember this browser? Type yes`. Include this exact line in the reason.

```text
The site may remember this browser and then asks for a code less often. Whoever gets at this machine could then sign in without a code.
```

## Recover the vault

Keep copies and their key on separate machines. If the server is gone, on its replacement run
`harness vault up --back --copies COPY_HOST --key KEY_HOST`. Re-enter changes made after the recovered copy.

If the current server still works, run `harness vault tend` there first. Stop `harness-vault.timer`
and `harness-vault-server` there before bringing the vault back on the other machine.
