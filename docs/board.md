# What people see on the project page

**“Next” lists changes that have a sentence for people.** Write what somebody who uses the program can do or see now
that they couldn't before. On the list of earlier changes, the sentence stands beside the name. The [work graph](graph.md)
keeps the names that agents use.

```sh
harness desk say --people "You can see your whole list, even entries from last year."
```

You can describe what you're working on before you hand it in. Give the sentence again with
[`--ready`](desk.md#as-an-agent). It belongs to that commit. A later `--people` corrects the last title you handed in
under that name, even after the change goes out. Give the same `--unit NAME` if you used one. Give new work a new name.

If only agents notice a change, say `--people nothing`. A repair after a request for changes keeps the original title when
you say that with `--ready`. To remove a title, say `--people nothing` on its own.

A sentence has at most 160 letters. Keep private names out. If your project lists words of its own in `.harness.toml`,
the desk asks once per commit about those words. The change goes through either way.

```toml
[people]
our_words = ["reader", "hand-in"]
```

## Show what changed

The [reviewer](readings.md#the-verdict) can replace the title and show up to four comparisons with it.
Each compares what they saw in the two versions. A picture can show the change instead.
If the reviewer writes `For people: nothing`, the change has no page. Without a valid new title, the writer's words stay.

Keep the output from the old and new versions. Add both with the hand-in or to the same change afterwards.

```sh
harness desk say --before old.txt --now new.txt
```

People see the first 12 rows of each, up to 100 letters per row. For a new feature give `--before nothing`.
If you can't show an example, give a reason with `--before "nothing: The only example has a real address in it."`
and omit `--now`. For a screen, use [pictures](walks.md) instead.
