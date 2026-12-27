# The vault: given once, used by name

A person gives a password, a key or a fact once. From then on every agent that may uses it by its name, on every
machine, and nobody has to ask for it again. What is hidden is never shown to an agent.

**There is one vault.** It is [a server](#the-server), and every machine asks it. Nothing of a value lies anywhere else.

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
- **For a site**, let [`sign-in`](#sign-in-with-a-name) type the password. It does that only on the address that the vault has for it.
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
harness vault take-out shop-admin               # out of the vault, with all its older values
harness vault back shop-admin                   # the value before this one. Once more goes forward again
harness vault page shop-admin ADDRESS           # its password may be typed there too. --remove: no longer
harness vault trust shop-admin yes              # its site may remember the browser, or no
harness vault uses shop-admin                   # who used it, on which machine and what for
harness vault uses --machine NAME               # all that a machine has used: to be changed if it is stolen
```

**For a new password, name only that:** `harness vault give shop-admin --file password=FILE`. The page, the user, the
projects, what it is for and what you have allowed stay as they were.

An agent can give and take out too, but nothing that belongs only to other projects. Only a person at a terminal can do
that, open something to other projects than its own, or turn it into another kind.

**A password belongs to the address that it was given for.** [`sign-in`](#sign-in-with-a-name) types it there, on exactly that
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

**To take something out does not close it.** The password still opens the site until it is changed there. If a machine has
[signed in](#sign-in-with-a-name) with it lately, the command names it: a session there stays until the site ends it, or until somebody
signs in with that name there.

**To say what something is does not make it work.** `harness vault sort` with the same name changes the page, the kind or
the words. A value that a site has refused stays refused until somebody gives one. With another user (`--text user=NAME`) it is
another account: no session of the one before counts for it, and `harness vault back NAME` brings that one back.

**The server keeps the last 20 versions** of each entry, and `back` goes to the newest one with another value. For whom the
entry is, and what you have allowed or taken back since then, stays as it is now.

**A hidden value has at least 4 signs.** A shorter one is a part of ordinary words and could not be taken out of what a
command prints.

## Sign in with a name

```bash
harness vault sign-in shop-admin                                    # a file with a session that is signed in
harness vault sign-in shop-admin --start URL --proof "Orders"       # begin there, and this text proves that it worked
```

The harness opens a browser of its own, types the password on an address of the entry, and names a file with the session. The
next agent gets the same one, for as long as the site accepts it. **Use it where it lies, and don't sign out at the end**, because
that ends it for everybody: `new_context(storage_state=FILE)` in your own
Playwright. If a second file is named, it goes into `add_init_script`. It needs Node.js, Playwright and Chrome, as the walks do.

- **The answer says what is missing and who can do it.** For a code ask the person once, on a card, and run the same command with
  `--code-file FILE`. The browser waits for 30 minutes. For a captcha or a new password use `--window` where a person sits.
- **A password is typed once.** As long as nobody knows what the site thought of it, it isn't typed again for a day, so no account
  gets locked. Look what the page said, and run it with `--proof TEXT`, `--refused` or `--not-judged`.
- **If the page leads to another address**, the password isn't typed there. Ask the person whether that one belongs to the name,
  because a page that only looks like the site leads there too. The answer names the command.
- **Without a yes of the person** the harness clears "Remember me". With one the site asks for a code less often, but the session
  file is worth more to whoever gets it.
- **What is taken away ends at the next use**: the name, an address, or that yes. Each sign-in asks the vault first, and then an
  older session is deleted and not handed out. On another machine its file lies there until then, and the site still accepts it.
  So the command names the machines that have signed in lately. To end it at once, end it at the site.
- **Where the password goes:** to the browser through a pipe, and into a password field of that address. Until the sign-in is over
  each request is looked at, and one that would take the password to another address is stopped. The page's own script may send
  it on over https, and a line that stays open can only be watched. The answer names both.
- **A screen that is watched from elsewhere:** `screen = ":99"` and `seen_at = "http://…"` in `sign-in.toml` bring every sign-in of
  that machine there.
- **What it can't do:** keep a session from an agent that really wants the file, keep a site from doing wrong with the password,
  or sign in where the browser itself asks for it, or with a passkey. If a site allows one session, two machines throw each other
  out.

## What goes in by itself

In a thread of T3, with the harness's hooks:

- **What a person types into a card** (T3's `request_secret` with `delivery: "file"`) goes into the vault, whichever agent
  has opened the card. Without `delivery: "file"` only one tool of T3 gets it, and the agent is told so.
  The agent hears the name at once. A field that the card shows openly may be read, and the card's address becomes the
  page. If the vault has the same value already for the same page or under the same label, it stays one entry. The same
  password for two services stays two. If it is clearly a new value for an account that is there, it becomes that one's.
- **A password or key in a message** goes in as well, if there is no doubt that it is one, and none about where it begins
  and ends: `password: VALUE` at the end of a line or before a blank, a value between quotes, or a key whose shape is
  known. The agent hears the name at its next step, and tells the person once that the value still stands in that message.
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

**If the server does not answer, nothing of it is kept**, on no machine. The agent hears that and how to give it by hand later:
T3 has the file of a card for a day. A message still holds what was typed into it.

## Kinds

What each kind allows stands in one place, `KINDS` in `vault_rules.py`.

| Kind | What it is | For which projects |
| --- | --- | --- |
| `fact` | Something to know, such as an address or a customer number. **Everybody in `users` may read all of it** | Those it was given for |
| `test-account` | A sign-in to a site for tests | All |
| `service-key` | A key or a sign-in for a service | Those it was given for |
| `unsorted` | From a card without a name, until somebody sorts it | Those it was given for |
| `live-sign-in`, `release-key` | A sign-in that customers' sites take, a key that only a release may use | **Refused so far** |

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
  `.harness.toml`. Then what is given in one of them is for each, also where one lies alone on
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

## Who may use it on a machine

All agents may, and what is typed into cards and messages goes in by itself. `vault.toml` in the harness's folder for settings
(`~/.config/agent-harness`) says it if you want less on a machine:

```toml
users = ["claude", "shell"]     # who may use it. Without this line: claude, antigravity, codex and shell
never = ["codex"]               # who gets no value at all: the file of its own cards goes, too
take = ["card"]                 # what goes in by itself. Without this line: card and chat. [] for nothing
```

**It counts for this machine only**, because the server can't tell two agents on one machine apart. So write `never` on each
machine where that agent runs. Then the file of its card goes before anything else happens.

**Look whether `never` holds:** one hook of the harness takes the file of a card away. `harness doctor` says for each agent
in `never` of this machine whether that hook runs, and otherwise that the agent CAN READ what is typed there. Codex runs it
only after a person has approved it, and after a new version perhaps once more. A thread of Codex that was open before that
runs without it until Codex starts anew. For Codex the doctor says "ok" only if Codex itself has said that it runs the
hook. If it doesn't answer, has no folder here, or T3 runs it in one of its own, nobody knows, and the doctor says that. No
line about it means that no agent stands in `never` here.

## What it protects from, and what not

It keeps values out of conversations, logs, commits and copies. They lie in the server alone, and go to a machine for one use.
What does stay there: which thread used which name last, and under which name lies what was typed into a message.

**What a person has written in a conversation stays there.** Where the harness shows such text again, it takes out what looks
like a password or a key. An ordinary word that is one it can't know, also after an agent has passed it on with `value`.

**It does not stop an agent that wants a value.** All agents of a machine run as the same user, so one that looks for the
machine's sign-in finds it, and which agent and project asks is what it says itself. That is why the vault refuses the two kinds
at the end of the table. The server writes down every question with the machine it came from, however it was asked.

## What was given before there was a server

Until 25 December 2026 the harness had a sealed store of its own. Each installation brings what lies there to the server and
compares every value, and `harness vault come-over` does the same by hand. You can repeat it: nothing comes twice. What
somebody has taken out with `harness vault take-out` since then does not come back, because the server has that written down.
Whatever else is missing there comes once more.

`harness vault come-over --then-delete` looks at all of it again, and takes that store away only if every value was there already.
If one had to come over first, or can't be opened, it names it and leaves everything. Give the second kind anew, and then delete the
files that it names. The list of uses from before does not come along.

### On one machine, for 90 days

`harness creds` is something else: what is put there directly, on one machine. It has a store and a key of its own, so it can neither
list nor run nor delete anything of the vault. A value lies in the keyring of the system (`macos-keychain`, `secret-service`) or sealed
in a file that only you can read (`openssl-sealed`), and `--ref` keeps only the address in another vault. It is never printed.
`harness creds exec` gives it to a command in a file that is destroyed at the end. What nobody has used for 90 days goes by itself.

## The server

It is [OpenBao](https://openbao.org) on one machine. If it doesn't answer, nobody gets anything, and the command says so.

```bash
harness vault up --copies NAME --key NAME    # on the machine that is to keep it. Again changes only what isn't as it should be
harness vault shut-out NAME                  # at once, also for whoever is signed in there now. `up --let-in NAME` lets it in again
harness vault owner NAME --file PASSWORD     # a person's own way into the page in the browser
harness vault up --copies NAME --key NAME --back     # the machine is gone: the same on a new one, with the newest copy that opens
```

`up` fetches the pinned version, refuses it if one bit is another than its makers have signed, and starts it as a service. Where
`sudo` asks for no password it gets a user of its own, and else it runs as yours. So far it needs Linux with systemd.

- **Who reaches it:** this machine itself, and the others through [Tailscale](https://tailscale.com), which encrypts by itself. No
  other address is opened. With one machine nothing but that machine reaches it.
- **Each machine in `[machines]` has a sign-in of its own**, in `keys/vault-server.json` beside `vault.toml`. One with `no_vault =
  true` gets none. A machine that didn't answer gets it when you do the same again, and one that is gone from there loses it.
- **It opens itself after a start**, with a key that only its user can read. Whoever has all rights on that machine can read it too.
- **It writes down each question itself**: what, when, from which machine, and what the harness there says of the agent, the thread
  and the project. The newest 2,000 readings can be asked for with `harness vault uses`, five minutes later at most. What an agent
  only looked at is what it says itself, so `uses --machine` shows that too.
- **A full disk doesn't stop it**, where it has a user of its own: it lies in a gigabyte that is reserved for it. Its own log is cut at
  50 MB. As your own service it needs free space like every other program, because it answers nothing that it can't write down.
- **A copy goes to one machine after each change, and once a day.** The last 14 days stay. The key lies on another machine, because
  whoever has both can read everything. `harness doctor` says how old the last copy is.
- **`up` looks at all machines before it changes anything.** If there is no vault here, but another machine has the key or copies of
  one, it does nothing and says where they lie. Else the new key would take the place of the old one, and no copy could be opened
  any more. It never writes over another vault's key.
- **Only the present vault answers.** On the machine with the copies and on the one with the key stands since when there is the present
  vault, and where. The server isn't started by the machine but by `harness vault tend`, seconds after a start, and only if one of the
  two says that it is this one. If a later one is named, it stays closed. If neither answers, it stays closed too, and tries again every
  five minutes. One that runs goes on. With one machine there is nobody to ask, so it starts at once.
- **To bring the vault home** after it was elsewhere: `harness vault tend` on the machine that has it, stop `harness-vault.timer` and
  `harness-vault-server` there with `systemctl`, and then `harness vault up --back` at home. What lies there, because it is older or
  doesn't open any more, goes aside for that, is deleted as soon as the copy is open, and is back in its place if none opens.
- **You hear of it without looking:** if the vault wasn't looked after for an hour, or if no copy has arrived for a day, whoever leads
  the harness has it on their desk until it works again. As long as the disk of your home is full, that can't be written either.
- **What the server can't tell apart:** two agents on the same machine. Which project may have what is checked by the harness there.
- **What it looks like inside:** `vault/data/open/NAME` has one key for each field, and `_about` says what the entry is, for whom,
  and where its password may be typed. The same words stand in its metadata, where the list reads them without opening a value.
  Something that you put in by hand has no `_about`, so the harness gives it to nobody. A password that you change there
  counts as a new one. `vault_ask.py` knows the server, `vault_list.py` the rules.
- **Without encryption** the harness speaks only to the machine itself or to an address of Tailscale. Any other server needs
  `https://`, and `"ca"` in the sign-in file if its certificate is one of your own.
