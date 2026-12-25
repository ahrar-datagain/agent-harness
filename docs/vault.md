# The vault: given once, used by name

A person gives a password, a key or a fact once. From then on every agent that may uses it by its name, on every
machine, and nobody has to ask for it again. What is hidden is never shown to an agent.

## What an agent does

```bash
harness vault                                                     # what is in it, what for, and whether it works
harness vault run mail-key --env MAIL_KEY -- ./send-test-mail     # one command gets it, in a variable
harness vault run git-host --file KEY_FILE=key -- ./fetch         # or in a file that the variable names
harness vault read shop-admin                                     # the fields that may be read, such as the user
harness vault sign-in shop-admin                                  # a file with a session that is signed in to its page
```

**Look here before you ask a person for anything.** What a person gives, also in a message, goes in here at once, and is
used by its name from then on.

- What the command prints is read first, and the value is taken out: as it is, in the ways that JSON, HTML, addresses,
  shells and Python write it, in base64 and hex, and also where a long one is broken into lines, even if they come slowly.
  A command can still write it into a file, turn it round or print a part of it, so look at what you start.
- **For a site**, let [`sign-in`](sign-in.md) type the password. It does that only on the address that the vault has for it.
- **A file is gone when its command ends**, also when the harness itself is stopped or killed. After a power cut the next
  use of the vault removes it.
- **Never put a value into a command line.** Every program of the machine can read it there.
- **Say whether it worked**, after a command: `harness vault worked mail-key yes`, or `no`. After a no nobody gets the
  value again until somebody gives another one. So no account is locked by five agents that try the same wrong password.
  Say nothing if you can't know, for example when the service did not answer.
- **A name that is not there** is answered with the one that it has now, or with one that looks like it.

## What a person does

```bash
harness vault give shop-admin --kind test-account --for "the shop's test site" --page https://shop.example/login \
    --text user=NAME --file password=FILE       # or --stdin password
harness vault take-out shop-admin               # out of the vault, and its copies on the other machines
harness vault back shop-admin                   # the value before this one, within a week. Once more goes forward again
harness vault page shop-admin ADDRESS           # its password may be typed there too. --remove: no longer
harness vault trust shop-admin yes              # its site may remember the browser, or no
harness vault uses shop-admin                   # who used it, on which machine and what for
harness vault uses --machine NAME               # all that a machine has used: to be changed if it is stolen
```

**For a new password, name only that:** `harness vault give shop-admin --file password=FILE`. The page, the user, the
projects, what it is for and what you have allowed stay as they were.

An agent can give and take out too, but nothing that belongs only to other projects. Only a person at a terminal can do
that, open something to other projects than its own, or turn it into another kind.

**A password belongs to the address that it was given for.** [`sign-in`](sign-in.md) types it there, on exactly that
host and port, and nowhere else. An agent may name the first address of an entry that has none, or another path of the same
site. All else needs a person:

- **One more address**, for example because the page leads on to the company's own sign-in: `harness vault page`.
- **That the site may remember the browser**, so that it asks for a code less often: `harness vault trust`. Whoever gets at
  the machine could then sign in without a code.

You say it at a terminal, and see the address first as the browser names it, with foreign letters as `xn--…`, because some
look like others. **Or on a card in T3:** if an agent types one of these two commands, it gets the card to open. The first
line of its reason names the entry and the address, and you type `yes` below. Only that very line counts, and it stands
there because a phone shows the title and the labels cut short. T3's cards have no box to tick. Both stay with a new password, and
go with the name when it is taken out. Whoever may use the entry can take either of them back.

**To take something out does not close it.** The password still opens the site until it is changed there. The command
also removes the copies on every machine that has used it lately, also on one that only the keeper reaches. If one of
those does not answer, it names it: there the copy can still be used for up to a day, while the vault does not answer. The
same goes for a new password, the one before it, another name, another kind and other projects.

**To say what something is does not make it work.** `harness vault sort` with the same name changes the page, the kind or
the words. A value that a site has refused stays refused until somebody gives one. With another user (`--text user=NAME`) it is
another account: no session of the one before counts for it, and `harness vault back NAME` brings that one back for a week.

**A hidden value has at least 4 signs.** A shorter one is a part of ordinary words and could not be taken out of what a
command prints.

## What goes in by itself

In a thread of T3, with the harness's hooks:

- **What a person types into a card** (T3's `request_secret` with `delivery: "file"`) goes into the vault, whichever agent
  has opened the card. Without `delivery: "file"` only one tool of T3 gets it, and the agent is told so.
  The agent hears the name at once. A field that the card shows openly may be read, and the card's address becomes the
  page. If the vault has the same value already for the same page or under the same label, it stays one entry. The same
  password for two services stays two. If it is clearly a new value for an account that is there, it becomes that one's.
- **A password or key in a message: not yet.** The part that reads messages is there, and nothing calls it so far. Until
  then an agent passes it on as below. Later it goes in as well, if there is no doubt that it is one, and none about where
  it begins and ends: `password: VALUE` at the end of a line or before a blank, a value between quotes, or a key whose
  shape is known. The agent hears the name at its next step, and tells the person once that the value still stands in that message.
  A wrong password is worse than none, so a comma, a bracket or a full stop directly behind it is enough to leave it to
  the agent. It hears that there may be one, reads the message and passes it on as below.
- **What no hook has named** an agent passes on itself: T3's `request_secret` with the text as its `value` and
  `delivery: "file"`. No card opens, and it goes the same way as what is typed into one.
- **On the card for a password** you can ask at once whether its site may remember the browser, if it asks for codes often.
  Add a field with `secret: false`, `optional: true` and the label `May the site remember this browser? Type yes`, and give
  the reason this line, exactly:

  ```text
  The site may remember this browser and then asks for a code less often. Whoever gets at this machine could then sign in without a code.
  ```

- **Not kept:** a code that passes, such as one for a sign-in in two steps, and whatever a card says that nobody keeps.

Such an entry has the kind `unsorted` until an agent says what it is:

```bash
harness vault sort chat-password shop-admin --kind test-account --for "the shop's test site" --field password --text user=NAME
```

No card is ever turned back. T3 deletes its own file of a card after a while, and until then the agent that opened the
card can use it. An agent in `never` can't: the file goes before anything else happens, and also if nothing is kept,
such as a code that passes, a value that the vault refuses, or without `card` in `take`. Then somebody else has to do that
step.

What is typed is sealed on this machine first, and then goes to the keeper. If that one is silent or cannot take it,
it is tried again, and `harness vault` says so until it has worked.

## Kinds

What each kind allows stands in one place, `KINDS` in `vault_rules.py`.

| Kind | What it is | For which projects | While the keeper is silent |
| --- | --- | --- | --- |
| `fact` | Something to know, such as an address or a customer number. **Everybody in `users` may read all of it** | Those it was given for | 24 hours |
| `test-account` | A sign-in to a site for tests | All | 24 hours |
| `service-key` | A key or a sign-in for a service | Those it was given for | Not usable |
| `unsorted` | From a card without a name, until somebody sorts it | Those it was given for | Not usable |
| `live-sign-in`, `release-key` | A sign-in that customers' sites take, a key that only a release may use | | **Refused so far** |

**A project** is a repository, known by where it comes from: the host and the path of its `origin`. So it is the same in all
its folders, worktrees and clones on every machine, whatever the folder is called, over ssh or https, by a name out of the
settings of ssh, also if a clone was cut short. Two forks of one template are two projects. `harness vault` shows an agent what
its own project may have, and how many more there are.

- **A clone of one of our own machines** is what the repository there is. Its harness asks that machine once a day. If that
  one does not answer, the clone stays what it was, and one that was never asked for counts only as itself.
- **A port of its own, a jump host or a proxy in the settings of ssh** counts as a part of the address, because the same name
  can be another server behind it. So a clone over such a way is another project than one over https. If they are the same,
  a person says it once in the folder of the other clone: `harness vault sort NAME NAME --project REPOSITORY --project .`
- **A repository without an origin** is only itself, in its folder on this machine, and so is every clone of it that names
  it as its origin. If it gets an address later, it stays the same project in its folder, and from its next use on every
  clone has what was given there. Another repository in the same folder is another project.
- **When a repository moves to another address, or loses the one it had**, it looks like a fork, so it gets nothing of what
  was given before. A person says it once, at a terminal in its folder: `harness vault sort NAME NAME --project .`
- **Several repositories that belong together** are one project if the folder around them is marked: with a `t3.json` or
  `.harness.toml`, or as a team of the harness. Then what is given in one of them is for each, also where one lies alone on
  another machine. An empty `.harness.toml` is enough.
- **Any other folder is only itself.** Many people have all their work in one, also that of several customers. Whoever
  stands in it gets nothing of what was given in the repositories, and these get nothing of what was given in it. So give
  something in the repository that it is for.
- **When a repository comes or goes**, a marked workspace stays the same in its folder. On two machines whose folders have
  only some repositories in common, it is not.
- **Without a commit** there is only the folder, on this machine: a folder without Git, or a new repository. For that one
  it changes by itself: the first use after its first commit opens what was given before to all its clones,
  whichever repository is in the folder by then.
- **A person at a terminal can name projects** with `--project`. There the plain name is enough, and it means every one of
  that name, and `.` means the one of this folder. An agent can name only its own.

## One vault for several machines

Without a setting each machine has a vault of its own, and nothing else is needed. With several machines one of them keeps
it for all, and the others ask it over ssh. One command sets that, on any of them:

```bash
harness vault keeper NAME                    # NAME as it stands in [machines] of host.toml
harness vault keeper NAME --never codex      # the same, and these get no value at all
harness vault keeper                         # how it stands, on every machine
```

It goes to every machine in [`[machines]`](room.md#allow-a-machine), sets the keeper there, and **hands over what that
machine has kept until then**: with the older values of the last week, the list of uses, and whether something did not
work. For each machine it says what it has done, or why not. Then repair that and type the same again. It goes on where it
was cut off, and nothing leaves a machine before the keeper has it.

- **A name that the keeper has already** for something else gets a number behind it, and the command says so. Nothing that
  the keeper has is replaced. If it has the very same under another name, with the same page, the two become one. Without
  a page both stay, because many accounts have one user and one password.
- **Each machine has to know the keeper by the same name** in its own `host.toml`. The command compares whether the name
  leads to the same vault everywhere. On the keeper itself type the name that the others have for it: it asks them.
- **A machine with an older harness is passed over.** Until it is renewed and the command is typed again, it has no vault.
- **To move the vault from one keeper to another** is not built yet. The command refuses that.
- **In the list of uses** a machine has the name that the others gave it. Until they have
  [met](neighbours.md), it has the one that it gives itself, with four signs behind it, because several can call
  themselves the same.

What it writes is `vault.toml` in the harness's folder for settings (`~/.config/agent-harness`). You can also change it by
hand:

```toml
keeper = "NAME"                              # not on the keeper itself
users = ["claude", "antigravity", "shell"]   # who may use it. Without this line: these and codex
never = ["codex"]                            # who gets no value at all: the file of its own cards goes, too
take = ["card", "chat"]                      # what goes in by itself. Without this line: both. [] for nothing
```

**The keeper's own `users` decide.** Claude, Gemini and Codex are all in it unless you name others. With `--users`, `--never` and
`--take` the command writes these lines on every machine. Only a person at a terminal can let somebody in that way.

**`never` has to stand in the `vault.toml` of each machine where that agent runs.** Then the file of its card goes before
anything else happens. If only the keeper has it, the file stays whenever nothing gets as far as the keeper: with
`take = []`, with a code that passes, and as long as the keeper is silent.

**Look whether `never` holds:** one hook of the harness takes the file of a card away. `harness doctor` says for each agent
in `never` of this machine whether that hook runs, and otherwise that the agent CAN READ what is typed there. Codex runs it
only after a person has approved it, and after a new version perhaps once more. A thread of Codex that was open before that
runs without it until Codex starts anew. For Codex the doctor says "ok" only if Codex itself has said that it runs the
hook. If it doesn't answer, has no folder here, or T3 runs it in one of its own, nobody knows, and the doctor says that. No
line about it means that no agent stands in `never` here.

If the keeper does not answer, a machine goes on with a sealed copy of what the same agent got from it in the last 24
hours, for the kinds that allow it. What was used meanwhile, and what did not work, is written down there and handed over
at the next contact, before anything else. `harness vault` shows the list as this machine has last seen it, and says of
when it is. If it has never seen one, it names what can still be used here.

## What it protects from, and what not

It keeps values out of conversations, logs, commits and copies. All values are sealed, with a key that lies in a file of the
same user. Names, users, pages and what something is for are not.

**What a person has written in a conversation stays there.** Where the harness shows such text again, it takes out what looks
like a password or a key. An ordinary word that is one it can't know, also after an agent has passed it on with `value`.

**It does not stop an agent that wants a value.** All agents of a machine run as the same user, so one that looks for the
key finds it, and the name of the agent that asks is what it says itself. That is why the vault refuses the two kinds at
the end of the table. The list of uses shows what was asked for in the usual way.

If the keeper is lost, so is what it held. There is no second copy yet.

## Where it lies, and another store

Everything is in the harness's folder for state, under `vault`: the list and the uses in `vault.sqlite3`, the sealed values
in `values.sqlite3`, and on a machine that asks another one its copies and what it still has to tell in `here.sqlite3` and
`copies.sqlite3`. The key is `keys/vault.key` beside the settings. Looking waits for nobody, and many can write at once.

`harness creds` is something else: what is put there directly, on one machine, for 90 days. It has a store and a key of its
own, so it can neither list nor run nor delete anything of the vault.

Four functions of `vault_list.py` know the store: `_kept`, `_read`, `_gone` and `_left_over`. Today that is `vault_store.py`.
Names, kinds, rules and uses stay as they are when another one takes its place. The copies for a silent keeper stay in the
sealed files in any case.

## The server

There is one vault: [OpenBao](https://openbao.org) on one machine, and every other one asks it. Nothing of a value lies anywhere
else. If it doesn't answer, nobody gets anything, and the command says so.

```bash
harness vault up --copies NAME --key NAME    # on the machine that is to keep it. Again changes only what isn't as it should be
harness vault shut-out NAME                  # at once, also for whoever is signed in there now. `up --let-in NAME` lets it in again
harness vault owner NAME --file PASSWORD     # a person's own way into the page in the browser
harness vault up --copies NAME --key NAME --back     # the machine is gone: the same on a new one, with the newest copy
```

`up` fetches the pinned version, refuses it if one bit is another than its makers have signed, and starts it as a service. Where
`sudo` asks for no password it gets a user of its own, and else it runs as yours. So far it needs Linux with systemd.

- **Who reaches it:** this machine itself, and the others through [Tailscale](https://tailscale.com), which encrypts by itself. No
  other address is opened. With one machine nothing but that machine reaches it.
- **Each machine in `[machines]` has a sign-in of its own**, in `keys/vault-server.json` beside `vault.toml`. One with `no_vault =
  true` gets none. A machine that didn't answer gets it when you do the same again.
- **It opens itself after a start**, with a key that only its user can read. Whoever has all rights on that machine can read it too.
- **It writes down each question itself**: what, when, from which machine, and what the harness there says of the agent, the thread
  and the project. The newest 2,000 uses can be asked for with `harness vault uses`, five minutes later at most.
- **A copy goes to one machine after each change, and once a day.** The last 14 days stay. The key lies on another machine, because
  whoever has both can read everything. `harness doctor` says how old the last copy is.
- **What the server can't tell apart:** two agents on the same machine. Which project may have what is checked by the harness there.
