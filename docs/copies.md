# Recover unfinished work

**Keep the originals until you have checked the restored files.** The nightly copy normally sits on the same
machine, under `~/.local/state/agent-harness/copies-1/` in a folder named for that machine. Losing that disk
can lose both. On a Mac, run `harness copies write` yourself.

Keep the whole copy private. Short passwords can survive in plain text. `MISSING.txt` lists files
that may contain them. Never store your own files inside the copy. A rebuild can remove them.

## Bring back one piece

1. Open `LIST.txt` for the branch, stash, folder or old state. Check `MISSING.txt` too.
   Even a complete scan omits ignored files, binaries and files with secret names.
2. Keep the `.files` tables under `pieces/`, `lines/` and `old/` together with `files/`.
   The text descriptions alone cannot restore the work.
3. Use a clone with the base commit. Give the copy’s machine folder to `--from` and a new path
   outside the clone and copy to `--to`.

```sh
harness copies back PROJECT NAME --from COPY --repo CLONE --to NEW_FOLDER
```

An exit of 1 can leave a partial recovery. In the new folder, find its report with
`git rev-parse --git-path harness-copies-back.txt`. A familiar filename may hold an older version,
a placeholder for a key or a Git LFS pointer. Check staged and unstaged changes separately.
Local commits can come back combined. Recover each submodule separately.

## If the original is still available

For an incomplete scan run `git status -uall` in that checkout. Check permissions, submodule access
and required Git filters. Repeat `harness copies write PROJECT` and inspect the new list before removing anything.

## Settings

In the main checkout’s `.harness.toml`, use `lines` under `[copies]` for permanent server branches.
Work published there counts as finished. Use `old` for refs whose earlier states matter.
Listing a pattern in `paths` alone does not include excluded files.
