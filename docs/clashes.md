# Check a merge that looks finished

Git can reuse a previous answer through `rerere` and leave no conflict marks.
An old `rr-cache` can enable this across worktrees. Before committing, check
`git rerere status` and `git diff`. Check related files too. Git remembers only files that clashed.

Immediately after merging, compare the trees.

```sh
git merge-tree --write-tree --merge-base=START RELEASE PIECE
git rev-parse RELEASE^{tree}
```

Use the newest published commit in `PIECE` as `START`. Investigate a conflict or different
tree IDs while the merge is fresh. An ancestry check can pass even if a resolution dropped work.
