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

from harness_core import paths, vault, vault_keeper, vault_list, vault_rules, vault_take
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
    "vault_value_lost": "The list has it, but its value cannot be opened ({why}). It has to be given again.",
    "vault_loosened": "It would be open to more than before, or than this project. Only a person at a terminal may do that.",
    "vault_name": "A name has up to 60 small letters, digits, dots and hyphens, such as shop-admin.",
    "vault_kind": "Say of which kind it is, with --kind: `harness vault give --help` has them.",
    "vault_field": "A field has small letters, digits, - and _, such as password, and each one that is named has to be given.",
    "vault_field_taken": "It has a field {field} already, or you give a text of that name. The hidden value needs a name of its own.",
    "vault_short": "A hidden value has at least {least} signs. A shorter one could not be taken out of what a command prints.",
    "vault_missing": "It also has the hidden field {field}. Give that one too, or take the entry out and give it anew.",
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
    "vault_no_older": "There is no older value. It is kept for one week.",
    "vault_nothing_to_read": "All of it is hidden. Use it with `harness vault run`.",
    "vault_no_such_field": "It has no field of that name.",
    "vault_which_keeper": "Say which machine keeps the vault, too: harness vault keeper NAME.",
    "vault_which_field": "It has several fields. Say which one: --env NAME=FIELD.",
    "vault_command": "Say which command gets it: harness vault run NAME --env VARIABLE -- COMMAND",
    "vault_settings": "vault.toml is not right: {key}. It takes `keeper`, the name of a machine in [machines] of host.toml; `users`"
    " and `never`, lists of claude, codex, antigravity, and for users also shell or any; and `take`, a list of card and chat.",
    "vault_keeper_silent": "{machine}, which keeps the vault, did not answer.",
    "vault_keeper_old": "The harness on {machine}, which keeps the vault, is older and doesn't know the question.",
    "vault_keeper_new": "The harness here is older than the one on {machine}, which keeps the vault. Renew it here.",
    "vault_keeper_unknown": 'host.toml has no [machines.{machine}] there. docs/room.md shows the lines, under "Allow a machine".',
    "vault_keeper_has_one": "{machine} asks another machine itself: {keeper}. Name that one, or take `keeper` out of its vault.toml.",
    "vault_keeper_other": "It asks {machine} already. To move a vault from one keeper to another is not built yet.",
    "vault_keeper_differs": "From there, {machine} leads to another machine.",
    "vault_keeper_nobody": "None of the machines that this one knows gets to a vault under the name {machine}. If that is what this"
    " machine is called, give it that name in [machines] of host.toml on the others first: docs/room.md shows the lines.",
    "vault_let_in": "Only a person at a terminal may let {agent} use the vault. Nothing was changed.",
    "sealed_no_openssl": "This needs the program `openssl`, and it is not there.",
    "sealed_key_unsafe": "The key of the vault on this machine, keys/vault.key beside vault.toml, is not a file that only you can read.",
    "vault_moved": "The vault is not there any more. That machine asks {machine} itself.",
    "vault_not_understood": "The machine that keeps the vault could not do it.",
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


def _some(text: str) -> list[str]:
    return [one.strip() for one in text.split(",") if one.strip()]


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
    give = add("give", "Keep something under a name. A value that is there already stays for a week, and what you don't name stays as it is.")  # fmt: skip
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
    add(
        "take-out",
        "Take it out of the vault, and the copies of it on the machines that have used it lately.",
    )
    add("back", "Use the older value again.")
    used = add("uses", "Who used what, the newest first.", named=False)
    used.add_argument("name", nargs="?", default="")
    used.add_argument("--machine", default="", help="All that one machine has used, each name once.")  # fmt: skip
    used.add_argument("--most", type=int, default=50)
    keep = add("keeper", "Let one machine keep the vault for all: set it on every machine in [machines], and hand over what each of them has kept until now. Without a name: how it stands.", named=False)  # fmt: skip
    keep.add_argument("name", nargs="?", default="")
    keep.add_argument("--here", action="store_true", help="Only on this machine.")
    for key, text in (("users", "Who may use the vault, such as claude,antigravity,shell."), ("never", "Who gets no value at all, such as codex."), ("take", "What goes in by itself: card,chat. Nothing with an empty text.")):  # fmt: skip
        keep.add_argument(f"--{key}", type=_some, help=text)
    add("answer", "What another machine asks this one. Nobody types this.", named=False)
    return root


def _ago(at: object, now: float) -> str:
    return f"{since(now - float(str(at)))} ago" if at else ""


def _state(row: Mapping[str, Any], now: float) -> str:
    if row["broken_at"]:
        return f"DOESN'T WORK, since {since(now - row['broken_at'])}. It has to be given anew"
    if row["worked_at"]:
        return f"worked {_ago(row['worked_at'], now)}"
    return "used, but nobody said whether it worked" if row["used_at"] else "not tried yet"  # fmt: skip


def show(rows: Sequence[Mapping[str, Any]], now: float) -> list[str]:
    """What is broken comes first, because somebody has to do something about it."""
    lines: list[str] = []
    for row in sorted(rows, key=lambda one: (not one["broken_at"], one["name"])):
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


def keepers(done: Mapping[str, Mapping[str, Any]], name: str) -> list[str]:
    """Each machine with what holds there now, or why nothing has changed."""
    lines: list[str] = []
    for at, row in done.items():
        label = "this machine" if at == vault_keeper.HERE else at
        if "no" in row:
            why = words(HarnessError(row["no"], detail=row["detail"]))
            own = {
                "vault_keeper_silent": "It did not answer.",
                "vault_keeper_old": "Its harness is older. Renew it, and then the same command again.",
                "vault_keeper_new": "The harness here is older. Renew it here, and then the same command again.",
            }
            if row["detail"].get("machine") == at:
                why = own.get(row["no"], why)
            lines.append(f"{label}: {'not set. ' * bool(name)}{why}")
        elif row.get("keeps"):
            lines.append(f"{label}: keeps the vault.")
        elif "id" in row:
            n = _count(row["entries"])
            still = f" {n} still there: `harness vault keeper {row['keeper']}` hands over." * bool(row["entries"])  # fmt: skip
            lines.append(f"{label}: asks {row['keeper']}.{still}" if row["keeper"] else f"{label}: keeps a vault itself, with {n}.")  # fmt: skip
        else:
            lines.append(f"{label}: asks {name} now. {_count(row['entries'])} went there.")  # fmt: skip
            lines += [f"  {old} is {new} there." for old, new in sorted(row["other"].items())]  # fmt: skip
            lines += [f"  {one} stays: {words(HarnessError(code))}" for one, code in sorted(row["stay"].items())]  # fmt: skip
    return lines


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


def _still(silent: list[str], *, closes: bool = True) -> int:
    """After a change that every copy and every session has to hear of. ``closes`` if somebody may have it no more, and not
    only another value is there: then it is not done as long as a copy or a session can be used."""
    if silent:
        print(
            f"These have used it and did not answer: {', '.join(silent)}. A copy of {'it' if closes else 'the value before'}"
            " can still be used there for up to a day while the vault does not answer"
            f"{', and a session that was signed in with it stays there until the next sign-in' * closes}."
        )
    return 3 if silent and closes else 0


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
    return _still(done.silent)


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
    conf, now = paths.resolve(), time.time()
    if args.do in (None, "list"):
        try:
            rows, others, at = vault.listing(conf)
        except HarnessError as exc:
            if exc.code == "vault_keeper_silent" and (names := vault.at_hand(conf)):
                still = f"This machine can still use: {', '.join(names)}."
                print(f"{words(exc)} {still}", file=sys.stderr)
                return 3
            raise
        lines = show(rows, now)
        if others:
            lines.append(f"{_count(others)} more for other projects.")
        if at:
            keeper = vault.settings(conf).keeper
            lines.insert(
                0,
                f"{keeper}, which keeps the vault, does not answer. This was its list {_ago(at, now)}. Sign-ins for tests and facts"
                " that this machine has used in the last 24 hours go on working.",
            )
        lines += [
            f"Typed by a person here, and not in the vault yet: {words(HarnessError(code))} It is sealed on this machine and"
            " tried again after an hour."
            for code in vault.held(conf)
        ]
        if left := vault.left(conf):
            lines.append(f"{_count(left)} of this machine from before it had a keeper: `harness vault keeper {vault.settings(conf).keeper}` hands over.")  # fmt: skip
        print(json.dumps(rows) if args.json else "\n".join(lines))
    elif args.do == "give":
        fields, shown = _values(args)
        more: dict[str, Any] = {"projects": args.project, "page": args.page}
        done = vault.give(conf, args.name, kind=args.kind, what=args.what, fields=fields, shown=shown, chat=args.from_chat, **more)  # fmt: skip
        new = "is in the vault" if done["new"] else "has a new value. The older one stays for a week"  # fmt: skip
        print(f"{args.name} {new}.")
        _as_kept(args.page)
        if args.from_chat and len(fields) > len(shown):
            print("It still stands in the conversation where it was typed.")
        return _still(done["silent"], closes=done["closes"])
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
        silent = vault.take_out(conf, args.name)
        print(f"{args.name} is out of the vault. Where it opens something, it still does until it is changed there.")  # fmt: skip
        return _still(silent)
    elif args.do == "back":
        done = vault.back(conf, args.name)
        print(f"{args.name} has its older value again.")
        return _still(done["silent"], closes=done["closes"])
    elif args.do == "sort":
        more = {"page": args.page, "projects": args.project, "field": args.field}
        silent = vault.sort(conf, args.name, args.to, kind=args.kind, what=args.what, texts=dict(args.text), **more)  # fmt: skip
        done = "is changed" if args.to == args.name else f"is {args.to} now"
        print(f"{args.name} {done}.")
        _as_kept(args.page)
        return _still(silent)
    elif args.do == "keeper":
        lists = {key: getattr(args, key) for key in vault_keeper.LISTS}
        if args.name:
            done = vault_keeper.everywhere(conf, args.name, lists, only_here=args.here)
        elif any(value is not None for value in lists.values()) or args.here:
            raise HarnessError("vault_which_keeper")
        else:
            done = vault_keeper.look(conf)
        print(json.dumps(done) if args.json else "\n".join(keepers(done, args.name)))
        return 3 if args.name and any("no" in row or row.get("stay") for row in done.values()) else 0  # fmt: skip
    elif args.do == "worked":
        vault.worked(conf, args.name, args.ok == "yes")
        print("Noted." if args.ok == "yes" else f"Noted. Nobody gets {args.name} until it is given anew. Tell the person once.")  # fmt: skip
    else:
        machines_: list[str] = []
        if args.machine:
            rows, machines_ = vault.used_on(conf, args.machine)
        else:
            rows = vault.uses(conf, args.name, most=args.most)
        if args.json:
            print(json.dumps(rows))
        else:
            how = {None: "", 0: ", it didn't work", 1: ", it worked"}
            for row in rows:
                by = f"{one_line(row['agent'])} on {one_line(row['machine'])}, {one_line(row['project'])}"  # fmt: skip
                print(f"{_ago(row['at'], now)}: {row['name']}, {one_line(row['what'], 200)}, by {by}{how[row['worked']]}")  # fmt: skip
            if machines_:
                print(f"No machine called {args.machine} has used anything. These have: {', '.join(machines_)}.")  # fmt: skip
            elif not rows:
                print("Nothing has been used.")
    return 0


def run(argv: Sequence[str]) -> int:
    ours, command = split(argv)
    args = parser().parse_args(ours)
    if command and args.do != "run":
        parser().error("only run takes a command behind --")
    if args.do == "answer":
        return vault.answer()
    try:
        return _do(args, command)
    except HarnessError as exc:
        print(words(exc), file=sys.stderr)
    except OSError, UnicodeDecodeError, sqlite3.Error, subprocess.SubprocessError:
        print("A file could not be read, or the vault could not be opened.", file=sys.stderr)  # fmt: skip
    return 3
