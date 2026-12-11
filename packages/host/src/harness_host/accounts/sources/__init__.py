"""Where readings come from. Every source only reads: none switches, refreshes a sign-in or writes a tool's state.

Each provider's `sources` table in the policy names them; nothing is read by default.

- `t3cache`: T3's own snapshot of a provider instance (the account in use and its usage), a file read.
- `usage_cache`: a usage document from a loopback URL, with an optional bearer key.
- `usage_command`: a usage document printed by a command.
- `usage_doc`: the usage document's schema, which any usage tool can serve.
"""
