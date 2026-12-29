"""`harness vault`: what a person has given once, used by its name."""

import argparse
import json
import sqlite3
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from harness_core import (
    paths,
    vault,
    vault_list,
    vault_over,
    vault_rules,
    vault_server,
    vault_take,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import since
from harness_core.threads import one_line
from harness_core.vault_rules import as_typed

from .creds import split

SAYS: Final[dict[str, str]] = {
    "vault_not_for_you": "The vault is not open to {agent} here. Who may use it stands in `users` in vault.toml. Ask your lead"
    " to do this step.",
    "vault_unknown": "The vault has nothing under this name.{near} `harness vault` shows what it has. If it isn't there under another"
    " name, ask the person once, and give it to the vault.",
    "vault_name_taken": "Another project has something under this name. Take another name.",
    "vault_other_project": "This belongs to other projects, not to {project}. The person who gave it can add the project. If this is a"
    " folder with several repositories that belong together, an empty .harness.toml in it makes one project of them.",
    "vault_broken": "It didn't work the last time it was used, so nobody gets it, and no account is locked. Tell the person once that it"
    " has to be given anew.",
    "vault_not_ready": "This vault isn't safe enough yet for something of the kind {kind}. Nothing was kept.",
    "vault_loosened": "It would be open to more than before, or than this project. Only a person at a terminal may do that.",
    "vault_name": "A name has up to 60 small letters, digits, dots and hyphens, such as shop-admin.",
    "vault_kind": "Say of which kind it is, with --kind: `harness vault give --help` has them.",
    "vault_field": "A field has small letters, digits, - and _, such as password, and each one that is named has to be given.",
    "vault_field_taken": "It has a field {field} already, or you give a text of that name. The hidden value needs a name of its own.",
    "vault_short": "A hidden value has at least {least} signs. A shorter one could not be taken out of what a command prints.",
    "vault_by_hand": "Something under this name was put in, changed or deleted in the server's own page, so nobody knows for whom it is. A"
    " person at a terminal can take it out, and then it can be given anew.",
    "vault_missing": "It also has the hidden field {field}. Give that one too, or take the entry out and give it anew.",
    "vault_not_noted": "Nothing was noted: the vault doesn't have the value any more that this thread has used. If the one that is there doesn't"
    " work either, use it once and say it then.",
    "vault_not_used": "This thread has not given it to a command, so it cannot say whether it worked.",
    "vault_empty": "One of the values is empty.",
    "vault_too_large": "That is more than 64 KB.",
    "vault_hidden": "Everything in it may be read, so it is a fact: --kind fact.",
    "vault_fact_hidden": "A fact has nothing to hide. Name its fields with --text, or choose another kind.",
    "vault_page": "The page has to be a whole https:// address, or http:// on this machine, without a user name in it. Its host has"
    " letters, digits, dots and hyphens.",
    "vault_only_a_person": "Its password belongs to the address that it was given for. Only a person may allow another one, or that a"
    " site remembers the browser: `harness vault page` and `harness vault trust`.",
    "vault_page_not_there": "It has no such address. `harness vault` shows those that it has.",
    "vault_only_page": "It is the only one. Add the right one first.",
    "vault_what": "Say in up to 200 characters what it is for, with --for.",
    "vault_value_in_words": "What it is for, or the page, has the hidden value in it. Say it without.",
    "vault_no_older": "The server has no older value of it.",
    "vault_nothing_to_read": "All of it is hidden. Use it with `harness vault run`.",
    "vault_no_such_field": "It has no field of that name.",
    "vault_which_field": "It has several fields. Say which one: --env NAME=FIELD.",
    "vault_command": "Say which command gets it: harness vault run NAME --env VARIABLE -- COMMAND",
    "vault_settings": "vault.toml is not right: {key}. It takes `users` and `never`, lists of claude, codex, antigravity, and for users"
    " also shell or any; and `take`, a list of card and chat.",
    "vault_nowhere": "This machine has no sign-in to the vault. `harness vault up` on the machine with the server gives it one.",
    "vault_sign_in_file": "keys/vault-server.json, beside vault.toml, is not a whole file that only you can read. `harness vault up` on the"
    " machine with the server writes it anew.",
    "vault_open_line": "The address of the vault is not encrypted, and leads neither to this machine nor to one of Tailscale. It has to begin"
    " with https://. Nothing was sent.",
    "vault_silent": "The vault does not answer. Nobody gets anything from it until it does. What was to go in just now has to be given again, if the list doesn't show it then.",
    "vault_machine_shut": "The vault does not let this machine in. On the machine with the server `harness vault up` gives it a new sign-in, if"
    " it is meant to have one.",
    "vault_refused": "The vault has refused this: {why}",
    "vault_busy": "Others change the same entry just now. Do the same again.",
    "vault_not_over": "{name} is not in the vault on the server as it is here, so nothing was taken away here.",
    "vault_not_set_up": "The vault is not set up to its end. `harness vault up` on the machine with the server goes on.",
    "sealed_no_openssl": "This needs the program `openssl`, and it is not there.",
    "vault_server_silent": "The vault doesn't answer, so nobody gets anything. `harness doctor` on the machine that keeps it says more.",
    "vault_server_refused": "The vault refused this ({status}, {asked}).",
    "vault_server_machine_silent": "{machine} did not answer, or could not do it. Nothing was changed there.",
    "vault_server_which_machine": "{machine} is no machine in [machines] of host.toml, or it is named for the copies and for the key."
    " One machine may not have both.",
    "vault_server_holder_out": "{machine} is shut out, so neither the copies nor the key go there: name another one with --copies or --key.",
    "vault_server_is_there": "There is a vault on this machine already. A copy only comes back where there is none.",
    "vault_server_back_from_where": "Name both, where the copies go and where the key lies, on two machines: --copies NAME --key NAME.",
    "vault_server_nothing_there": "There is no key on {key} or no copy on {copies}, so nothing can come back from there. Nothing was changed.",
    "vault_server_elsewhere": "There is no vault here, but the key of one lies on: {key}, and copies of one on: {copies}. Nothing was changed, because a new vault would take the place of that key, and no copy could be opened any more. To bring that one here: `harness vault up --back --copies NAME --key NAME`. For a new one, first put that key and those copies away yourself.",
    "vault_server_other_key": "On {machine} lies the key of another vault, and it is never written over: ~/.config/agent-harness/keys/vault-key.json. Name another machine with --key, or put it away yourself. Nothing was changed.",
    "vault_server_together": "{machine} would have copies and a key together, and whoever gets in there could open all of it. Name another machine, or put away what lies there: ~/.local/share/harness-vault-copies, ~/.config/agent-harness/keys/vault-key.json. Nothing was changed.",
    "vault_server_older": "The vault is on {machine} now, and the one here is older. It gives nothing any more, and nothing was changed. On {machine}, `harness vault up` gives this machine its sign-in. To bring the vault back here instead: first `harness vault tend` on {machine}, so that the newest is in the copy, then `harness vault up --back` here.",
    "vault_server_newer_copies": "The copies on {copies} are not the newest. A later vault sent its copies to: {machine}. Nothing was changed. If that machine is gone for good and the older ones have to do: on {key} and wherever else it lies, delete ~/.config/agent-harness/keys/vault-whose, then the same again.",
    "vault_server_runs_there": "The vault runs on {machine}, and there is only one. Nothing was changed. If it is to come here: on {machine} first `harness vault tend`, so that the newest is in the copy, then stop `harness-vault.timer` and `harness-vault-server` there with systemctl. Then `harness vault up --back` here, within the day.",
    "vault_server_not_sure": "No other machine says that the vault here is the present one, so it stays closed after a start. It is tried again every five minutes. If it is the present one: `harness vault up`.",
    "vault_server_key_unreadable": "The key on {machine} can't be read. Nothing was changed.",
    "vault_server_no_copy_opens": "No copy on {copies} can be opened with the key on {key}. Nothing was changed there. Is it the key of another vault?",
    "vault_server_not_empty": "/var/lib/harness-vault has something in it, but isn't the space of its own that the vault gets. Nothing was changed. Look what it is, and put it away.",
    "vault_server_holds": "{machine} holds the copies or the key. First give them to another one: `harness vault up --copies NAME --key NAME`. Then shut it out.",
    "vault_server_no_private_network": "Other machines ask the vault through Tailscale, which encrypts by itself, and it doesn't answer here.",
    "vault_server_not_here": "So far the vault needs Linux with systemd on x86_64 or aarch64.",
    "vault_server_no_download": "OpenBao could not be fetched from github.com. Nothing was changed.",
    "vault_server_not_genuine": "What came as OpenBao is not what its makers have signed. Nothing was changed.",
    "vault_server_set_up": "It could not be set up. The last words were: {step}",
    "vault_server_not_open": "The vault did not open within 90 seconds. `journalctl -u harness-vault-server` says why, with --user where it"
    " has no user of its own.",
    "vault_server_no_server": "This machine keeps no vault. `harness vault up` sets one up.",
    "creds_env_var": "A variable has letters, digits and _, and begins with no digit.",
    "command_not_found": "There is no such command.",
    "command_not_allowed": "This command cannot be started.",
    "command_took_too_long": "The command was ended after {seconds} seconds.",
    "invalid_http_url": "--start takes a whole http:// or https:// address, without a user name in it.",
}


def words(exc: HarnessError) -> str:
    text = SAYS.get(exc.code)
    if exc.code.startswith("sign_in_"):
        from harness_core import sign_in

        text = sign_in.ERRORS.get(exc.code)
    if text is None:
        return exc.code
    detail: dict[str, Any] = {"why": "", "machine": "The other machine", **exc.detail}
    detail["near"] = f" Do you mean {detail['near']}?" if "near" in detail else ""
    try:
        return text.format(**detail)
    except KeyError:
        return text


def _pair(text: str) -> tuple[str, str]:
    name, sign, value = text.partition("=")
    if not sign or not name or not value:
        raise argparse.ArgumentTypeError("expected NAME=VALUE")
    return name, value


def _place(file: bool) -> Any:
    def place(text: str) -> vault.Place:
        variable, _, field = text.partition("=")
        return vault.Place(variable, field, file)

    return place


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="harness vault",
        description="What a person has given once: passwords, keys and facts, used by name on every machine and never shown."
        " Without a command: the list.",
        allow_abbrev=False,
    )
    root.add_argument("--json", action="store_true")
    sub = root.add_subparsers(dest="do")

    def add(name: str, text: str, *, named: bool = True) -> argparse.ArgumentParser:
        one = sub.add_parser(name, help=text, description=text, allow_abbrev=False)
        if named:
            one.add_argument("name")
        return one

    add("list", "What is in it, what for, who used it last, and whether it works.", named=False)  # fmt: skip
    give = add("give", "Keep something under a name. The value of before can be brought back, and what you don't name stays as it is.")  # fmt: skip
    kinds = "; ".join(f"{k}: {v.means}" for k, v in vault.KINDS.items() if v.ready)
    give.add_argument("--kind", default="", choices=["", *vault.KINDS], metavar="KIND", help=kinds)  # fmt: skip
    give.add_argument("--for", dest="what", default="", help="What it is for, in a few words.")  # fmt: skip
    give.add_argument("--page", help="Where to sign in with it.")
    give.add_argument("--project", action="append", default=[], help="Who may use it. This project, if none is named, or with a dot.")  # fmt: skip
    give.add_argument("--text", type=_pair, action="append", default=[], metavar="FIELD=TEXT", help="Something agents may read, such as user=NAME.")  # fmt: skip
    give.add_argument("--file", type=_pair, action="append", default=[], metavar="FIELD=PATH", help="Something hidden, from a file.")  # fmt: skip
    give.add_argument("--stdin", metavar="FIELD", help="Something hidden, from the input.")  # fmt: skip
    give.add_argument("--from-chat", action="store_true", help="It was typed into a conversation, where it still stands.")  # fmt: skip
    use = add("run", "Give it to one command: harness vault run NAME --env VARIABLE -- COMMAND")  # fmt: skip
    use.add_argument("--env", type=_place(False), action="append", default=[], metavar="VARIABLE[=FIELD]")  # fmt: skip
    use.add_argument("--file", type=_place(True), action="append", default=[], metavar="VARIABLE[=FIELD]", help="The variable gets the path of a file.")  # fmt: skip
    use.add_argument("--limit", type=float, default=600, help="Seconds.")
    enter = add("sign-in", "Sign in to its page, and get a file with the signed-in session. The password is typed only on the address that the vault has for it.")  # fmt: skip
    enter.add_argument("--start", default="", metavar="URL", help="Where to begin, if the site sends you from there to its sign-in page.")  # fmt: skip
    enter.add_argument("--proof", default="", metavar="TEXT", help="A text that only somebody sees who is signed in.")  # fmt: skip
    enter.add_argument("--code-file", type=Path, metavar="FILE", help="The code that the site has asked for, from the person's card.")  # fmt: skip
    enter.add_argument("--window", action="store_true", help="Open a window, for a person who sits at this machine.")  # fmt: skip
    after = enter.add_mutually_exclusive_group()
    after.add_argument("--refused", action="store_true", help="Of the last sign-in whose end was not clear: the site said that the password is wrong.")  # fmt: skip
    after.add_argument("--not-judged", action="store_true", help="Of the same: the site never looked at the password.")  # fmt: skip
    page = add("page", "Let its password be typed at one more address too, such as the company's own sign-in behind the page. Only a person can: at a terminal, or on the card that this names.")  # fmt: skip
    page.add_argument("address")
    page.add_argument("--remove", action="store_true", help="No longer at this one.")
    trust = add("trust", "Let its site remember the browser, so that it asks for a code less often. Only a person can say yes: at a terminal, or on the card that this names.")  # fmt: skip
    trust.add_argument("ok", choices=["yes", "no"])
    sort = add("sort", "Put it under the name it belongs to, and say what it is. Under a name that is there it is the new value.")  # fmt: skip
    sort.add_argument("to", metavar="new-name")
    sort.add_argument("--kind", default="", choices=["", *vault.KINDS], metavar="KIND", help=kinds)  # fmt: skip
    sort.add_argument("--for", dest="what", default="", help="What it is for, in a few words.")  # fmt: skip
    sort.add_argument("--page", help="Where to sign in with it.")
    sort.add_argument(
        "--project",
        action="append",
        default=[],
        help="Who may use it. A dot means this project.",
    )
    sort.add_argument("--field", default="", help="What its one hidden value is, such as password.")  # fmt: skip
    sort.add_argument("--text", type=_pair, action="append", default=[], metavar="FIELD=TEXT", help="Something agents may read, such as user=NAME.")  # fmt: skip
    say = add("worked", "Say whether it worked in the command that you ran with it. After a no nobody gets it until it is given anew.")  # fmt: skip
    say.add_argument("ok", choices=["yes", "no"])
    add("read", "Show what agents may read of it.")
    add("take-out", "Take it out of the vault, with all its older values.")
    add("back", "Use the older value again.")
    used = add("uses", "Who used what, the newest first.", named=False)
    used.add_argument("name", nargs="?", default="")
    used.add_argument("--machine", default="", help="All that one machine has used, each name once.")  # fmt: skip
    used.add_argument("--most", type=int, default=50)
    over = add("come-over", "Bring what lay in the vault of this machine to the server, and compare it. Every machine does it once, and nothing changes the second time.", named=False)  # fmt: skip
    over.add_argument("--then-delete", action="store_true", help="And take it away here, if all of it is there.")  # fmt: skip
    up = add("up", "Set up the vault on this machine, with a sign-in for each machine in [machines]. Again changes only what is not as it should be.", named=False)  # fmt: skip
    up.add_argument("--copies", default="", metavar="MACHINE", help="Where a copy goes after each change and once a day.")  # fmt: skip
    up.add_argument("--key", default="", metavar="MACHINE", help="Where its key is kept as well. Not where the copies are.")  # fmt: skip
    up.add_argument("--back", action="store_true", help="The machine that kept it is gone: begin with the newest copy.")  # fmt: skip
    up.add_argument("--let-in", default="", metavar="MACHINE", help="One that was shut out gets a sign-in again.")  # fmt: skip
    add("shut-out", "Take the vault away from one machine, at once.")
    way_in = add("owner", "A person's own way into the page of the vault in the browser.")  # fmt: skip
    way_in.add_argument("--file", required=True, help="Where the password lies.")
    add("tend", "What the timer does every five minutes. Nobody types this.", named=False)  # fmt: skip
    return root


def _ago(at: object, now: float) -> str:
    return f"{since(now - float(str(at)))} ago" if at else ""


def _state(row: Mapping[str, Any], now: float) -> str:
    if row["broken"]:
        return "DOESN'T WORK. It has to be given anew"
    if row["worked_at"]:
        return f"worked {_ago(row['worked_at'], now)}"
    return "used, but nobody said whether it worked" if row["used_at"] else "not tried yet"  # fmt: skip


def show(rows: Sequence[Mapping[str, Any]], now: float) -> list[str]:
    """What is broken comes first, because somebody has to do something about it."""
    lines: list[str] = []
    for row in sorted(rows, key=lambda one: (not one["broken"], one["name"])):
        lines.append(f"{row['name']}: {one_line(row['what'], 200)}")
        whose = ", ".join(one_line(one, 60) for one in row["projects"])
        where = f", for {whose}" if vault.KINDS[row["kind"]].bound else ""
        lines.append(f"  {vault.KINDS[row['kind']].means}{where}. {_state(row, now)}")
        if pages := row.get("pages"):
            lines.append(f"  {_typed_at(pages, row['trusts'])}")
        used = "never used"
        if row["used_at"]:
            used = f"last used {_ago(row['used_at'], now)} by {one_line(row['used_by'])} on {one_line(row['used_on'])}"
            used += f" ({one_line(row['used_for'])}), {row['uses']} in all"
        chat = ". It was typed into a chat and still stands there" * bool(row["chat"])
        lines.append(f"  given {_ago(row['at'], now)}, {used}{chat}")
    return lines or ["The vault is empty."]


def _typed_at(pages: Sequence[str], trusts: bool) -> str:
    at = " and ".join(one_line(one, 200) for one in pages) or "no address"
    return f"typed only at {at}" + ". The site may remember the browser" * trusts


def _count(n: int) -> str:
    return "1 entry" if n == 1 else f"{n or 'no'} entries"


def _values(args: argparse.Namespace) -> tuple[dict[str, str], list[str]]:
    shown = dict[str, str](args.text)
    hidden = {name: Path(path).expanduser().read_text() for name, path in args.file}
    if args.stdin:
        hidden[args.stdin] = sys.stdin.read()
    if shown.keys() & hidden.keys():
        raise HarnessError("vault_field")
    hidden = {name: as_typed(value) for name, value in hidden.items()}
    return shown | hidden, [*shown]


def _signed_in(conf: paths.HarnessPaths, name: str) -> None:
    """Whoever takes something back hears where a session can still lie. Only that machine itself can end it."""
    if there := vault.signed_in(conf, name):
        print(f"Signed in with it lately: {', '.join(there)}. The last five minutes can be missing. A session there ends at the next `harness vault sign-in {name}`, or when the site ends it.")  # fmt: skip


def _site(conf: paths.HarnessPaths, args: argparse.Namespace) -> int:
    """One more address, or that the site may remember the browser. A person sees what they allow in the very letters that
    are kept, and an agent gets the card on which it can ask them."""
    now, change = vault.site(conf, args.name), dict[str, Any]()
    if args.do == "trust":
        at, change["trusts"] = "", args.ok == "yes"
        there = now.trusts == change["trusts"]
    else:
        at = vault_list.origin(vault_list.checked_page(args.address))
        change["remove" if args.remove else "add"] = args.address
        there = not args.remove and at in map(vault_list.origin, now.pages)
    more = not there and (change.get("trusts") or ("add" in change and now.pages))
    if more and vault.who(conf).agent != vault_rules.PERSON:
        print("Only a person can allow this, so nothing has changed. Ask once, with this card of T3's `request_secret`. Put why it is"
              f" needed into the second line of the reason, and change nothing else:\n{json.dumps(vault_take.asks(args.name, at))}")  # fmt: skip
        return 3
    if more:
        if not sys.stdin.isatty():
            raise HarnessError("vault_only_a_person")
        said = f"{vault_take.question(args.name, at)}\n{vault_take.YES}: "
        if input(said).strip().casefold() != "yes":
            print("Nothing has changed.")
            return 3
    done = now if there else vault.site(conf, args.name, **change)
    print(f"{args.name}: {_typed_at(done.pages, done.trusts)}.")
    if not there and not more:
        _signed_in(conf, args.name)
    return 0


def _as_kept(page: str | None) -> None:
    """If an address is not kept in the letters in which it was given."""
    if page and (kept := vault_list.checked_page(page)) != page:
        print(f"Its page is {kept}, as a browser names it.")


def _sign_in(conf: paths.HarnessPaths, args: argparse.Namespace) -> int:
    from harness_core import sign_in

    if args.refused or args.not_judged:
        sign_in.settle(conf, args.name, "refused" if args.refused else "not_judged")
        print(f"Noted. Nobody gets {args.name} until it is given anew. Tell the person once." if args.refused else "Noted. The password may be typed once more.")  # fmt: skip
        return 0
    code = args.code_file.expanduser().read_text() if args.code_file else ""
    answer = sign_in.sign_in(conf, args.name, start=args.start, proof=args.proof, code=code, window=args.window)  # fmt: skip
    said = sign_in.say(answer)
    if args.json:
        files = {one: str(at) if (at := getattr(answer, one)) else "" for one in ("state", "tab")}  # fmt: skip
        said = json.dumps({"ok": answer.ok, "kind": answer.kind, **files, "says": said})
    print(said)
    return 0 if answer.ok else 3


def _do(args: argparse.Namespace, command: list[str]) -> int:
    """The store of before is still looked for: a thread from then can run the older hook, and that one knows no server."""
    conf, now = paths.resolve(), time.time()
    if args.do in (None, "list"):
        rows, others, odd = vault.listing(conf)
        lines = show(rows, now)
        if others:
            lines.append(f"{_count(others)} more for other projects.")
        for name in odd:
            lines.append(f"{one_line(name, 60)} can't be read, so nobody gets it: it was put in, changed or deleted in the server's own page. A person at a terminal can take it out.")  # fmt: skip
        if vault_over.there(conf):
            lines.append("Something lies in the store of before on this machine. `harness vault come-over` brings it to the server.")  # fmt: skip
        print(json.dumps(rows) if args.json else "\n".join(lines))
    elif args.do == "give":
        fields, shown = _values(args)
        more: dict[str, Any] = {"projects": args.project, "page": args.page}
        done = vault.give(conf, args.name, kind=args.kind, what=args.what, fields=fields, shown=shown, chat=args.from_chat, **more)  # fmt: skip
        new = "is in the vault" if done["new"] else f"has a new value. `harness vault back {args.name}` brings the older one back"  # fmt: skip
        print(f"{args.name} {new}.")
        _as_kept(args.page)
        if args.from_chat and len(fields) > len(shown):
            print("It still stands in the conversation where it was typed.")
        if done["closes"]:
            _signed_in(conf, args.name)
    elif args.do == "run":
        return vault.run(conf, args.name, command, [*args.env, *args.file], limit=args.limit)  # fmt: skip
    elif args.do == "read":
        found = vault.read(conf, args.name)
        print(json.dumps(found) if args.json else "\n".join(f"{k}: {v}" for k, v in found.items()))  # fmt: skip
    elif args.do == "sign-in":
        return _sign_in(conf, args)
    elif args.do in ("page", "trust"):
        return _site(conf, args)
    elif args.do == "take-out":
        there = vault.signed_in(conf, args.name)
        vault.take_out(conf, args.name)
        print(f"{args.name} is out of the vault. Where it opens something, it still does until it is changed there.")  # fmt: skip
        if there:
            print(f"Signed in with it lately: {', '.join(there)}. The last five minutes can be missing. A session there stays until the site ends it, or somebody signs in with this name.")  # fmt: skip
    elif args.do == "back":
        done = vault.back(conf, args.name)
        print(f"{args.name} has its older value again.")
        if done["closes"]:
            _signed_in(conf, args.name)
    elif args.do == "sort":
        more = {"page": args.page, "projects": args.project, "field": args.field}
        vault.sort(conf, args.name, args.to, kind=args.kind, what=args.what, texts=dict(args.text), **more)  # fmt: skip
        done = "is changed" if args.to == args.name else f"is {args.to} now"
        print(f"{args.name} {done}.")
        _as_kept(args.page)
    elif args.do == "come-over":
        over, gone = vault_over.delete(conf) if args.then_delete else (vault_over.bring(conf), False)  # fmt: skip
        typed = f" and {over.typed} typed here that had waited" * bool(over.typed)
        print(f"{_count(over.entries)} of this machine{typed}: in the vault on the server, and compared.")  # fmt: skip
        for old, new in over.others.items():
            print(f"  {old} is {new} there, because the name was taken.")
        for name in over.lost:
            print(f"  {name} can't be opened here any more. It has to be given anew.")
        if over.brought:
            print(f"  Came over just now: {', '.join(over.brought)}.")
        if left := vault_over.there(conf):
            why = "`harness vault come-over --then-delete` does it."
            if over.lost:
                why = f"Once that is given anew, delete them yourself: {', '.join(map(str, left))}."  # fmt: skip
            elif args.then_delete:
                why = "One more time once a copy of the server is safe."
            print(f"NOTHING IS TAKEN AWAY here yet: {len(left)} files. {why}")
        else:
            print("Nothing of a value lies on this machine.")
        return 3 if over.lost or (args.then_delete and not gone) else 0
    elif args.do == "up":
        bad = False
        for line in vault_server.up(
            conf, args.copies, args.key, args.let_in, back=args.back
        ):
            print(line, flush=True)
            bad |= "DID NOT" in line
        return 3 if bad else 0
    elif args.do == "shut-out":
        vault_server.shut_out(conf, args.name)
        print(f"{args.name} gets nothing from the vault any more. What it has read before has to be changed: `harness vault uses --machine {args.name}`.")  # fmt: skip
    elif args.do == "owner":
        vault_server.owner(conf, args.name, as_typed(Path(args.file).read_text()))
        print(f"{args.name} can sign in to the page of the vault, with the method `userpass`.")  # fmt: skip
    elif args.do == "tend":
        vault_server.tend(conf)
    elif args.do == "worked":
        if not vault.worked(conf, args.name, args.ok == "yes"):
            print("Noted. Somebody has given another value since then, and for that one nothing changes.")  # fmt: skip
        else:
            print("Noted." if args.ok == "yes" else f"Noted. Nobody gets {args.name} until it is given anew. Tell the person once.")  # fmt: skip
    elif args.do == "uses":
        machines_: list[str] = []
        if args.machine:
            rows, machines_ = vault.used_on(conf, args.machine)
        else:
            rows = vault.uses(conf, args.name, most=args.most)
        if args.json:
            print(json.dumps(rows))
        else:
            for row in rows:
                by = f"{one_line(row['agent'])} on {one_line(row['machine'])}, {one_line(row['project'])}"  # fmt: skip
                what = "only looked at" if row["for"].startswith("said: ") else one_line(row["for"], 200)  # fmt: skip
                print(f"{_ago(row['at'], now)}: {row['name']}, {what}, by {by}")  # fmt: skip
            if machines_:
                print(f"No machine called {args.machine} has used anything. These have: {', '.join(machines_)}.")  # fmt: skip
            elif not rows:
                print("Nothing has been used.")
    else:
        raise AssertionError(f"nobody does {args.do}")
    return 0


def run(argv: Sequence[str]) -> int:
    ours, command = split(argv)
    args = parser().parse_args(ours)
    if command and args.do != "run":
        parser().error("only run takes a command behind --")
    try:
        return _do(args, command)
    except HarnessError as exc:
        print(words(exc), file=sys.stderr)
    except OSError, UnicodeDecodeError, sqlite3.Error, subprocess.SubprocessError:
        print("A file could not be read, or the vault could not be opened.", file=sys.stderr)  # fmt: skip
    return 3
