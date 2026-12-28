# Rules for code

`harness verify-changed` and `harness land-check` run every rule in one pass of [ast-grep](https://ast-grep.github.io/reference/yaml.html)
over the changed files. Only what a change touches is red. A project's old code is left alone.

| Whose | Where |
| --- | --- |
| The harness's, for every project | `packages/harness-core/src/harness_core/rules/*.yml` |
| A project's own | `.harness/rules/*.yml` in its repository |

## A rule

```yaml
id: no-fixed-wait
language: python
message: A fixed wait hides what it waits for.
note: Wait for the thing itself, with a time limit.
rule: {pattern: time.sleep($N)}
```

- `message` says what is wrong, and `note` says in one sentence what to do instead. People see both, with file and line.
- Every rule in these folders is red, whatever its `severity` says. A hit counts if one of its lines is new or changed.
- One rule is for one language. For another one write it again below `---`, with the same `id`. TypeScript and TSX are two languages.
- `files` and `ignores` count from the top of the repository.
- An `id` that begins with `part.` is no fault. It tells the harness what a file consists of.
- `.harness-sensors.json` switches a rule off by its `id`.
- A file that ast-grep can't read stops the whole check, and the message names it.

Try one alone: `ast-grep scan --rule FILE PATH`.

## `arch.comment`

A comment may stay if a program can see one of these:

1. It has a link.
2. A tool or the law needs it, such as `noqa`, `eslint-disable`, `shellcheck`, `//go:build`, `/** @public */` or a licence. The list is in `comments.py`.
   With a licence, `// Output:` in a Go example or C above `import "C"`, all lines of the comment stay.
   So does the first comment of a shell script, which says how to call it.
3. It is one line of up to 100 characters at the top of the file or right above a definition, where `harness where` reads it for the map.
   For Go, CSS and shell, which the map doesn't have, the same places count.

Everything else that is new or changed is red, and so are the old ones in the innermost function that the change is in. It never judges
what a sentence means. Say it with a name or a type, link it, or delete it. `harness verify-changed --fix PATH` deletes what is red, and
leaves a file as it is if its code would not be the same afterwards.

It says how many comments it deleted from how many files, and how many of them were old. More than 200 at once don't go: it changes nothing
and says the number. Look at them first. If they are meant, name it: `harness verify-changed --fix --comments 240 PATH`.

Checked are Python, TypeScript, JavaScript, Go, CSS and shell, also shell scripts without an ending, by their first line.
Line ends alone are no change. `ast-grep-ignore` silences rules and never hides a comment. A note in JSX beside other code or between two
texts stays red, because people would see another blank without it: take it out by hand.
