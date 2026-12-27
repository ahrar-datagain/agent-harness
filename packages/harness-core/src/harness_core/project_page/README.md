# The page of your programs

One HTML file out of what is known about each project. It loads nothing from elsewhere, so it can be opened from a disk or put behind a sign-in.

```sh
node build.mjs DATA OUT.html                 # or harness_core.project_page.draw(DATA, OUT)
```

`DATA` has one folder for each program with `map.json`, `ways.json`, `work.json` and `live.json` (format 1). Each may be missing, and a
missing field is never an error. A body that can't be read is said on stderr and left out. `places.json` is written beside the map: where
the parts lie, the start of the next drawing. Keep it, or every part moves.

- `layout.mjs`: where the parts of a program lie. Pure, the same data gives the same land.
- `words.mjs`: names and changes in words for somebody who reads no code.
- `page.html`, `page.css`, `page.js`: the page. `tokens.css` is generated from the dashboard's design tokens.
- `ways.mjs`, `work.mjs` with their styles: the workflows and the graph of the work, each a drawing of its own. Without the file there is no tab.
- `fonts.css`: Newsreader and Schibsted Grotesk as text inside the page, both under the SIL Open Font License.

The signs of work count as now for 30 minutes after `made`. Then the page says when it was reported last.
