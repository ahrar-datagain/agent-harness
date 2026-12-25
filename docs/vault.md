# The vault: given once, used by name

A person gives a password, a key or a fact once. From then on every agent that may uses it by its name, on every
machine, and nobody has to ask for it again. What is hidden is never shown to an agent.

## What an agent does

```bash
harness vault                                                     # what is in it, what for, and whether it works
harness vault run mail-key --env MAIL_KEY -- ./send-test-mail     # one command gets it, in a variable
harness vault run git-host --file KEY_FILE=key -- ./fetch         # or in a file that the variable names
harness vault read shop-admin                                     # the fields that may be read, such as the user
```

**Look here before you ask a person for anything.** What a person gives, also in a message, goes in here at once, and is
used by its name from then on.

- What the command prints is read first, and the value is taken out: as it is, and as JSON, HTML, base64, hex or part of
  an address. A command can still write it into a file or turn it round, so look at what you start.
- **Never put a value into a command line.** Every program of the machine can read it there.
- **Say whether it worked**, after a command: `harness vault worked mail-key yes`, or `no`. After a no nobody gets the
  value again until somebody gives another one. So no account is locked by five agents that try the same wrong password.
  Say nothing if you can't know, for example when the service did not answer.

## What a person does

```bash
harness vault give shop-admin --kind test-account --for "the shop's test site" --page https://shop.example/login \
    --text user=NAME --file password=FILE       # or --stdin password
harness vault take-out shop-admin               # gone, for every machine
harness vault back shop-admin                   # the value before this one, within a week
harness vault uses shop-admin                   # who used it, on which machine and what for
harness vault uses --machine NAME               # all that a machine has used: to be changed if it is stolen
```

**For a new password, name only that:** `harness vault give shop-admin --file password=FILE`. The page, the user, the
projects and what it is for stay as they were.

An agent can give and take out too. Only a person at a terminal can open something to more projects than before, or turn
it into another kind.

**To take something out does not close it.** The password still opens the site until it is changed there.

## What goes in by itself

In a thread of T3, with the harness's hooks:

- **What a person types into a card** (T3's `request_secret`) goes into the vault, whichever agent has opened the card.
  The agent hears the name at once. A field that the card shows openly may be read, and the card's address becomes the
  page. If the vault has the same value already, it stays one entry. If it is clearly a new value for an account that is
  there, it becomes that one's.
- **A password or key in a message** goes in as well, if there is no doubt that it is one. The agent hears the name at
  its next step, and tells the person once that the value still stands in that message.
- **What no hook has named** an agent passes on itself: T3's `request_secret` with the text as its `value` and
  `delivery: "file"`. No card opens, and it goes the same way as what is typed into one.
- **Not kept:** a code that passes, such as one for a sign-in in two steps, and whatever a card says that nobody keeps.

Such an entry has the kind `unsorted` until an agent says what it is:

```bash
harness vault sort chat-password shop-admin --kind test-account --for "the shop's test site" --field password --text user=NAME
```

No card is ever turned back. T3 deletes its own file of a card after a while, and until then the agent that opened the
card can use it.

## Kinds

What each kind allows stands in one place, `KINDS` in `vault.py`.

| Kind | What it is | For which projects | While the keeper is silent |
| --- | --- | --- | --- |
| `fact` | Something to know, such as an address or a customer number. **Everybody in `users` may read all of it** | Those it was given for | 24 hours |
| `test-account` | A sign-in to a site for tests | All | 24 hours |
| `service-key` | A key or a sign-in for a service | Those it was given for | Not usable |
| `unsorted` | From a card without a name, until somebody sorts it | Those it was given for | Not usable |
| `live-sign-in`, `release-key` | A sign-in that customers' sites take, a key that only a release may use | | **Refused so far** |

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
  the keeper has is replaced.
- **Each machine has to know the keeper by the same name** in its own `host.toml`. The command compares whether the name
  leads to the same vault everywhere.
- **A machine with an older harness is passed over.** Until it is renewed and the command is typed again, it has no vault.
- **To move the vault from one keeper to another** is not built yet. The command refuses that.

What it writes is `vault.toml` in the harness's folder for settings (`~/.config/agent-harness`). You can also change it by
hand:

```toml
keeper = "NAME"                              # not on the keeper itself
users = ["claude", "antigravity", "shell"]   # who may use it. Without this line: claude and shell
never = ["codex"]                            # who gets no value at all: the file of its own cards goes, too
take = ["card", "chat"]                      # what goes in by itself. Without this line: both. [] for nothing
```

**The keeper's own `users` decide.** `codex` is not in the list unless you put it there. With `--users`, `--never` and
`--take` the command writes these lines on every machine. Only a person at a terminal can let somebody in that way.

If the keeper does not answer, a machine goes on with a sealed copy of what the same agent got from it in the last 24
hours, for the kinds that allow it. What was used meanwhile, and what did not work, is written down there and handed over
at the next contact, before anything else. So for up to 24 hours, and only while the keeper is silent, a machine can still
use something that was taken out.

## What it protects from, and what not

It keeps values out of conversations, logs, commits and copies. Everything in the store is sealed, with a key that lies in
a file of the same user.

**It does not stop an agent that wants a value.** All agents of a machine run as the same user, so one that looks for the
key finds it, and the name of the agent that asks is what it says itself. That is why the vault refuses the two kinds at
the end of the table. The list of uses shows what was asked for in the usual way.

If the keeper is lost, so is what it held. There is no second copy yet.

## For another store

Three functions of `vault.py` know the store: `_kept`, `_read` and `_gone`. Today that is [`harness
creds`](coordination.md#continuity-standby-and-credentials). Names, kinds, rules and uses stay as they are when another
one takes its place. The copies for a silent keeper stay in the sealed files of `harness creds` in any case.
