import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import invented
from invented import put, t3

import harness_cli
from harness_core import (
    board,
    content,
    desk,
    fresh_readers,
    landing,
    live,
    machine_sample,
    machines,
    neighbours,
    neighbours_list,
    neighbours_look,
    paths,
    reading_order,
    readings,
    return_range,
    waits,
    who_read,
)
from harness_core import desk_return as dr
from harness_core.leak.repository import git

root = tempfile.TemporaryDirectory(prefix="shop-combined-")
base = Path(root.name)
os.environ["HOME"] = str(base)
writer = ("source", "mcp:launch:writer")
lead = ("gate", "mcp:lead")
cap = ("captain", "mcp:captain")
reader = ("source", "harness:reading:abcdef12")
actors = {"source": writer, "gate": lead, "captain": cap}
unit = "SHOP-2"
when = round(time.time() - 1200, 3)
start = when + 5
finished = start + 5


def iso(n):
    return datetime.fromtimestamp(n, UTC).isoformat()


def enter(side):
    home = base / side
    home.mkdir(exist_ok=True)
    os.environ["HOME"] = str(home)
    os.environ["T3CODE_THREAD_ID"] = actors[side][1]
    invented.HOME = home
    invented.SHOP = home / "Documents/shop"
    if invented.SHOP.is_dir():
        os.chdir(invented.SHOP)


def config():
    return paths.resolve()


def state():
    return config().state


def g(*args, data=b""):
    return git(invented.SHOP, *args, data=data, env=content.ENV).decode().strip()


def prepare(side: str) -> dr.Nomination | None:
    nomination = None
    enter(side)
    main = invented.SHOP
    main.mkdir(parents=True)
    os.chdir(main)
    g("init", "-q", "--template=", "--initial-branch=main")
    g("config", "user.name", "shop")
    g("config", "user.email", "shop@example.test")
    (main / "prices").write_text("1")
    (main / ".harness.toml").write_text(
        '[live]\nline = "main"\ncoordination = "required"\nput = "true $COMMIT"\nseen = "true"\ncheck = "git grep -q 2 $COMMIT -- prices"\nread = "landed"\nyes = "nobody"\n[ways]\nprices = "cat prices > $OUT/prices"\n'
    )
    g("add", "--", "prices", ".harness.toml")
    g("commit", "-qm", "Initial")
    repo = g("rev-parse", "HEAD")
    g("update-ref", "refs/remotes/origin/main", repo)
    g("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    role = {
        "gate": ("lead", "LEAD · Shop", ""),
        "captain": ("captain", "CAPTAIN · Prices · Shop", ""),
        "source": ("launch:writer", "WRITER · Prices · SHOP-2", ""),
    }[side]
    store = t3(role)
    (store.parent / "environment-id").write_text(side)
    with sqlite3.connect(store) as db:
        if side != "gate":
            by = cap if side == "source" else lead
            db.execute(
                "UPDATE orchestration_v2_projection_messages SET payload_json=?",
                (json.dumps({"createdBy": "agent", "text": "Shop", "linkedSender": {"environmentId": by[0], "threadId": by[1]}}),),
            )
    with desk.writing(state()) as db:
        who = actors[side]
        by = cap if side == "source" else lead if side == "captain" else desk.NOBODY
        db.execute("INSERT INTO desk_led VALUES (?,?,?)", (who[1], "\t".join(by) if side != "gate" else "", when - 60))
        if side != "source":
            db.execute("INSERT INTO desk_heirs VALUES (?,?,?)", (desk.PART + "\t" + repo, "\t".join(lead), when - 200))
    with readings.writing(state()):
        pass
    if side == "gate":
        landing.Lands(config(), main).keeps(watch=repo, since=when - 20)
    if side == "source":
        main = base / side / "price-worktree"
        g("worktree", "add", "-q", "-b", "price", str(main), "main")
        with sqlite3.connect(store) as db:
            db.execute(
                "UPDATE orchestration_v2_projection_threads SET payload_json=json_set(payload_json,'$.worktreePath',?) WHERE thread_id=?",
                (str(main), writer[1]),
            )
        invented.SHOP = main
        (main / "prices").write_text("2")
        g("add", "--", "prices")
        g("commit", "-qm", "SHOP-2 Prices", "--", "prices")
        tip = g("rev-parse", "HEAD")
        tree = g("rev-parse", "HEAD^{tree}")
        nomination = dr.Nomination(repo, writer, cap, lead, unit, unit, desk.key(writer[1], unit), when, "price", return_range.Range(repo, tip, tree, (tip,)))
        with desk.writing(state()) as db:
            db.execute(
                "INSERT INTO desk_lines(thread,unit,lead,ready,text,unchecked,branch,tip,file,at,asked,seen,different,route,said,ticket) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (writer[1], unit, "\t".join(cap), 1, "Price compared", "nothing", "price", tip, "", when, "Price", "2", "nothing", desk.FOLLOW, when, unit),
            )
        board.handed(state(), writer, unit, tip, when, board.Shown("Price shown", "1", "2"))
        desk.made(state(), dr._line(nomination, ""), repo, True, when)
        piece = readings.Piece(
            main, repo, tip, repo, frozenset(), "Price compared", "nothing", "", asked="Price", seen="2", different="nothing", mends={tip: []}
        )
        fresh_readers.keeps(state(), writer, cap, unit, piece, [], when, unit)
        prompt = reading_order.task("abcdef12", unit, piece, readings.Step(""), "", form=readings.ORDINARY_FORM)
        answer = f"## Verdict\nVERDICT abcdef12 GO {tip}"
        model = dict(instanceId="codex", model="gpt-6.3-astra")
        with sqlite3.connect(store) as db:
            put(
                db,
                "orchestration_v2_projection_threads",
                thread_id=reader[1],
                project_id="p",
                title="Reader",
                payload_json=json.dumps({"id": reader[1], "projectId": "p", "title": "Reader"}),
            )
            put(
                db,
                "orchestration_v2_projection_runs",
                run_id="run-review",
                thread_id=reader[1],
                ordinal=1,
                status="completed",
                completed_at=iso(finished),
                payload_json=json.dumps(dict(startedAt=iso(start), completedAt=iso(finished), userMessageId="order", modelSelection=model)),
            )
            for key, role_, text_ in [("order", "user", prompt), ("reply", "assistant", answer)]:
                put(
                    db,
                    "orchestration_v2_projection_messages",
                    message_id=key,
                    thread_id=reader[1],
                    role=role_,
                    run_id="run-review",
                    created_at=iso(start),
                    updated_at=iso(start),
                    payload_json=json.dumps({"text": text_}),
                )
        with readings.writing(state()) as db:
            db.execute(
                "UPDATE reading_hands SET began=?,over=?,about=json_set(about,'$.order',json(?))",
                (start, finished, json.dumps({"abcdef12": [], "form": {"abcdef12": readings.ORDINARY_FORM}})),
            )
            db.execute(
                "INSERT INTO readings(id,thread,unit,lead,repo,base,tip,round,attempt,target,own,at,state,began,ended,reader,model) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "abcdef12",
                    writer[1],
                    unit,
                    "\t".join(cap),
                    repo,
                    repo,
                    tip,
                    1,
                    1,
                    json.dumps(dict(providerInstanceId="codex", model="gpt-6.3-astra")),
                    "",
                    start - 1,
                    "go",
                    start,
                    finished,
                    "\t".join(reader),
                    "codex/gpt-6.3-astra",
                ),
            )

    def caught_up():
        who_read.hears(state(), time.time())
        return not any(x.itself for x in who_read.heard(state(), time.time())[1])

    if not waits.until(caught_up, 10):
        raise RuntimeError("Review history unavailable")
    return nomination


channel = base / "ssh"
channel.write_text("""#!/bin/sh
while [ "$1" != -- ] && [ "$#" -gt 0 ]; do shift; done
case "$2" in source|captain|gate) ;; *) exit 25;; esac
case "$3" in
*" desk return --peer;"*) set -- "$1" "$2" desk return --peer;;
*" live --project-request;"*) set -- "$1" "$2" live --project-request;;
*) exit 28;;
esac
export HOME="$(dirname "$0")/$2"
export PATH="$SHOP_PATH"
unset T3CODE_THREAD_ID
cd "$HOME" || exit 29
shift 2
exec "$HOME/.local/bin/harness" "$@"
""")
channel.chmod(0o755)
os.environ["SHOP_PATH"] = os.environ["PATH"] = f"{base}:/usr/bin:/bin"
live.begin = lambda *a, **k: None
neighbours.begin = lambda *a, **k: None


def register(side):
    enter(side)
    prog = base / side / ".local/bin/harness"
    prog.parent.mkdir(parents=True, exist_ok=True)
    prog.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m harness_cli "$@"\n')
    prog.chmod(0o755)
    c = config()
    machine_sample.tend(c)
    for _ in range(2):
        neighbours_look.look(c, asked=())
    with neighbours.opened(state()) as db:
        out = {k: v for k, (_, v) in neighbours_list.own(db, side).items()}
    out["threads"]["offer"]["host"] = machine_sample.report(c)
    if side == "captain":
        with neighbours.writing(state()) as db:
            row = db.execute("select said from parts where machine=? and name='threads'", (side,)).fetchone()
            payload = json.loads(zlib.decompress(row[0]))
            payload["told"] = {cap[1] + "\t" + writer[0] + "\t" + writer[1]: when - 500}
            db.execute("update parts set said=? where machine=? and name='threads'", (zlib.compress(json.dumps(payload).encode()), side))
    return out


def join(side, others):
    enter(side)
    c = config()
    c.config.mkdir(exist_ok=True, parents=True)
    c.host_toml.write_text(
        "".join(
            f"[{'helpers' if 'source' in (side, other) else 'machines'}.{other}]\nany=true\nssh='{other}'\nfolder='~/runs'\npython='python3'\nuv='uv'\ncheckouts=['~/Documents/shop']\n"
            for other in others
        )
    )
    linked = {}
    with sqlite3.connect(c.home / ".t3/userdata/statev2.sqlite") as db:
        for other in others:
            put(
                db,
                "peer_environment_links",
                environment_id=other,
                label=other,
                access="full-access",
                expires_at=(datetime.now(UTC) + timedelta(days=1)).isoformat(),
                urls_json="[]",
                fenced=1,
            )
            if "source" not in (side, other):
                invented.comes(other, state(), reports[other])
                with neighbours.writing(state()) as peers:
                    put(peers, "lines", name=other, id=other, tried=time.time(), rest=0.0)
                continue
            limited = reports[other]["threads"]["offer"] | {"links": [], "projects": [{"id": "p", "repos": [repo], "base": "", "server": False}]}
            linked[other] = dict(name=other, auto=False, route=neighbours_list.digest(machines.only_helpers(c)[other]), offer=limited, at=time.time())
    with neighbours.writing(state()) as db:
        neighbours_list.keep(db, time.time(), connected=linked, called=side)
    neighbours.alive(state())


n = prepare("source")
if n is None:
    raise RuntimeError("The writer has no comparison")
repo = n.repo
prepare("gate")
prepare("captain")
reports = {side: register(side) for side in actors}
for role in actors:
    join(role, [other for other in actors if other != role])
enter("gate")


def commission(*args):
    for side in actors:
        neighbours.alive(base / side / ".local/state/agent-harness")
    return subprocess.run(
        [sys.executable, "-m", "harness_cli", "live", "--json", "allow", "--coordinate", *args], cwd=invented.SHOP, text=True, capture_output=True, timeout=90
    )


preview = commission()
if preview.returncode != 1 or "proposal" not in preview.stdout:
    raise RuntimeError(preview.stdout + preview.stderr)
plan = json.loads(preview.stdout)
inventory = plan["inventory"]
if (
    plan["commissioned"] is not False
    or set(inventory["members"]) != set(actors)
    or set(inventory["publishers"]) != {"gate", "captain"}
    or inventory["lead"] != list(lead)
    or inventory["candidate"] != repo
):
    raise RuntimeError("The proposed Shop membership changed.")
confirmed = commission(plan["proposal"])
if confirmed.returncode:
    raise RuntimeError(confirmed.stdout + confirmed.stderr)
print("Shop confirmed the two original publishers and the limited writer.")
(invented.SHOP / "stock").write_text("In stock")
g("add", "--", "stock")
g("commit", "-qm", "Stock", "--", "stock")
line = g("rev-parse", "HEAD")
register("gate")
for name in actors:
    neighbours.alive(base / name / ".local/state/agent-harness")
form = base / "form.json"
form.write_text(json.dumps(n.fields()))


def cli(*args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = harness_cli.main(["desk", "--json", *args])
    return code, json.loads(out.getvalue())


exit_code, result = cli("return", "--nomination", str(form))
if exit_code:
    raise RuntimeError(result["message"])
for side in ("captain", "gate"):
    enter(side)
    read = cli()[1]
    matches = [line for line in read["lines"] if line["key"] == n.key and line["at"] == n.at and line["tip"] == n.tip]
    print(side, "has the original comparison", len(matches))
print("The reviewed prices joined the new stock change", g("log", "-1", "--format=%P") == f"{line} {n.tip}")
print("A repeat leaves the same join", cli("return", "--nomination", str(form))[0] != 0 and g("rev-parse", "HEAD^2") == n.tip)
os.chdir(base.parent)
root.cleanup()
