# Sign in with a name of the vault

An agent says a name. The harness opens a browser of its own, types the password on an address that a person gave for
this name, and hands over a file with the signed-in session. The agent never sees the password.

```sh
harness vault sign-in shop-admin
harness vault sign-in shop-admin --start https://app.example.com/orders --proof "Orders"
```

- **`--proof`** is a text that only somebody sees who is signed in. Without it a way to sign out has to be there. Either
  one counts only if it wasn't on the page before.
- **`--start`** is where to begin. Use it if the site sends you from there to its sign-in page. The password is typed only
  on an address in the vault, wherever you begin.

The next agent gets the same session, without another sign-in, for as long as the site accepts it. It is looked at each
time before it's handed out.

## Use the session

The answer names a file. It is a secret like the password, so use it where it is and don't copy it. **Don't sign out at
the end.** That ends it for everybody.

| Tool | How |
| --- | --- |
| A walk or a picture | `harness ui walkthrough --storage-state FILE`, `harness ui capture --storage-state FILE` |
| Your own Playwright, and the recorder of the `walkthrough` skill | `browser.new_context(storage_state=FILE)` |
| A Chrome with a debugging port | `chromium.connect_over_cdp(ADDRESS)`, then `new_context(storage_state=FILE)` on it. It ends when your program lets go of that Chrome |

Some sites keep a part of the session in the tab. Then the answer names a second file, a script. It goes into your own
context with `context.add_init_script(path=SCRIPT)`. The `harness ui` commands can't take it.

## What the person decides for a name

**Its addresses.** Where a company's sign-in goes over several, such as a mail page and then the company's own, the name
needs each of them. If one is missing, the sign-in stops there and says which. Only the person can say whether the site
really signs in there, because a page that only looks like the site leads there too. An agent that runs the first command is
told how to ask them:

```sh
harness vault page shop-admin https://login.example.com
harness vault page shop-admin https://login.example.com --remove
```

An address counts whole, with `https`, the full host and the port. There is no star for "everything under it", and none is
ever learned from where a page leads. The answer says on which one the password was typed. If one is taken away, the session
is deleted, because it can have come over that one.

**Whether the site may remember the browser.** Many sites ask "Don't ask again on this device?", "Stay signed in?" or
"Remember me". Without a yes of the person the harness says no, and takes out a tick that the site has set already. With
a yes the site asks for a code less often, but **a session file in the wrong hands is worth more**: it often holds for
weeks, and with the password it needs no code. What the site leaves in the browser for that is kept for this name on
this machine only. If the person takes the yes back, it's deleted. The site's own list of known devices stays as it
is, so they clear it there. If a page doesn't let go of its tick, the answer says so, and nothing of it is used for the
next sign-in.

```sh
harness vault trust shop-admin yes    # only the person, as above
harness vault trust shop-admin no
```

If a site asks for a code a second time and offers to remember the browser, the answer names the first command. It does that
once, so nobody asks the person each time.

**What is taken away ends on every machine that has signed in with the name**, whoever takes it away and wherever: the
session is deleted, a browser that waits for a code or for a person is closed, and a sign-in that is running ends without
a session and says so. A machine that does not answer is named. A session there stays until the next sign-in with that
name on it, which asks the vault first. A machine that can't find out what still holds deletes its session too.

One case can't be named: a machine signed in with its copy while the vault did not answer, and has not reached it since.
It looks again as soon as it reaches the vault.

## If something is missing

The answer says what it is and who can do it.

| It says | What to do |
| --- | --- |
| The site asks for a code | Ask the person once, on a private card, and get it as a file. Then the same command with `--code-file FILE`. The browser waits for 30 minutes, and the password isn't typed again. |
| It waits for a yes on the phone | Tell the person at once, with the number the page shows. Then the same command again. |
| A captcha, or a new password | The password isn't typed while a captcha stands beside it. Run it with `--window` on a machine where a person sits. The window stays open for 30 minutes. When they're done, run the same command again. |
| The page leads to another address | The password wasn't typed. Ask the person [whether it belongs to the name](#what-the-person-decides-for-a-name). |
| The site took the password, and another address asks for more | The same question. Until the address is there, nothing is typed again for a day, so the site doesn't send a code each time. |
| Another address wants the password once more, or a captcha | Perhaps the password was wrong. It isn't typed a second time, also not when the address has been added. Go on as in the line "Nobody can tell". |
| The site refused the password | Nobody gets it again until the person has given a new one. Tell them once. |
| Nobody can tell whether it worked | Read what the page said, or look with the session. Then run it again with `--proof TEXT`, or with `--refused`, or with `--not-judged` if the site never looked at the password. |
| Signed in three times, and it was gone each time | The site allows one session, and somebody else signs in with the same account. Take another account, or agree with them. |

**A password is typed once.** As long as nobody knows what the site thought of it, it isn't typed again for a day, so no
account gets locked. After a site was down, or said that there were too many tries, it's 15 minutes. `--not-judged` opens
it earlier, once a day.

## Where the password goes

- To the browser through a pipe. It is in no argument, variable, file, picture, recording, trace or message. Errors of the
  browser are never passed on, because they repeat what was typed.
- Into a password field, and only if the page has exactly one of the addresses in the vault, and every page around it too.
  That is checked before the page gets it, and once more in the same step that types it.
- **Until the sign-in is over, every request is looked at before it leaves.** One is stopped if a form or a forward takes the
  password to another address, or if a page would have it in its own address. The page's own script may send it on
  over https, as many sites do with their sign-in service. The answer names where.
- **A line that stays open (WebSocket) can't be stopped**, only watched. The answer names it too.

What a page says is shown without the password, also where it repeats it.

## A server whose screen is watched from elsewhere

Two settings in `sign-in.toml`, next to the harness's `host.toml`, bring every sign-in onto that screen, so a captcha or
a new password can be done from anywhere:

```toml
screen = ":99"                          # an X display of this machine
seen_at = "http://screen.example:6080"  # where a person sees it. The answer names it
```

Every sign-in on that server can be watched there, also one that needs nobody.

It needs Node.js, Playwright and Chrome, as the walks do. Without a screen everything works except a captcha and a new
password.

## What it doesn't do

- **It is no wall.** All agents run as the same user, and one that really wants the session can read the file.
- **It doesn't end a session at the site.** If a name is taken out of the vault or gets another one, its session is deleted
  on every machine that has signed in with it, and on one that does not answer at the next use of the name. With a new value it goes at the
  next use, too. The site itself accepts it until it ends or the password is changed there.
- **A session stays on its machine.** If a site allows only one, two machines throw each other out.
- **Some sites change the key while the session is used.** Then the file is old after the first agent, and the next one gets
  a new sign-in. Nobody has to do anything for that, unless the site asks for a code again.
- **It can't keep a site from doing wrong.** A page at the right address gets the password, whatever its own script does with it.
- It can't sign in where the browser itself asks for the name and password, or with a passkey.
