---
name: "video-walkthrough"
description: "Do not use. Renamed to walkthrough, which has all the instructions. Only points there if a message names video-walkthrough."
---

# This skill is now `walkthrough`

Use the `walkthrough` skill. Nothing else is here. Recording a workflow,
reviewing footage and delivering a recording are jobs in its first table.
The scripts moved there unchanged, with the same names.

If `walkthrough` is not in your list of skills yet, run
`uv run harness skills install` in the harness checkout and start a new
session. Until then read the new text through this file, in a shell:

```sh
cat "$(dirname "$(realpath PATH_OF_THIS_FILE)")/../walkthrough/SKILL.md"
```
