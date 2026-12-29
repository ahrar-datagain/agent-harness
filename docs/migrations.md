# Share Alembic revision numbers

## On several machines

Choose one machine to give out numbers. In each other machine’s `host.toml`, put
`numbers = true` under its [entry for that machine](room.md#allow-a-machine).
Keep the repository at the same path below each home folder. Upgrade every copy of the harness
first, including project-local commands. Two independent lists can issue the same number.

If a reply goes missing, repeat `harness migration next` from the same thread with the same folder
and slug. Do this before writing the file. Once the file exists, asking again gets another number.
Releasing a reservation leaves the number taken.

## Settings

For a project that assigns final numbers at merge time, set the published branches and
placeholder format in `.harness.toml`.

```toml
[migrations]
live = "origin/main"
qa = "origin/qa"
placeholder = "9"
placeholder_digits = [4, 6]
```

Here a four- or six-digit revision starting with 9 is temporary. Whoever joins the work reserves
its real number with `harness migration next` and updates the migrations that follow it.
Leave published revisions intact. Make further changes in a new migration.
