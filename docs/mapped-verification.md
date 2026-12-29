# Shared tests

In the owning workspace's `.harness.toml`, include the repository name on both sides of a mapping.
The runner starts inside that repository. Use `[verify.commands."."]` for a single checkout.

```toml
[verify]
test_idle_seconds = 600

[verify.mappings]
"acme/src/selection.py" = ["acme/tests/test_search.py"]

[verify.commands.acme]
pytest = [".venv/bin/python", "-m", "pytest"]
```

The verifier appends the paths. Raise the idle limit only for a measured long phase.
Printing output won't reset it.

Reserve `origin/qa` for integration. Its committed settings can determine which tests a strict hand-in requires.
