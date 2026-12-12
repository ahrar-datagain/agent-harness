"""Independent labels. No current time, real board values or provider data."""

from collections.abc import Mapping

import pytest

from harness_core import clock
from harness_core import publication as pub

INCIDENTS = (
    "Decision at 12:10",
    "12:11 UTC — status",
    "**12:12** quick update",
    "- 12:13: progress",
    "12:14 UTC by the hook clock",
)
WATCH_CURRENT = (
    "> 12:14 by the hook clock",
    "> Status as of 12:11 UTC: done",
    "The board says 12:14 UTC (hook clock)",
    "Status 12:11/UTC: done",
    "> 12:11",
    "> 12:11 UTC: update",
    "> 12:11:22 UTC status green",
    "> Decision at 12:10",
)
WATCH_HISTORY = (
    "The board says 08:04",
    "Run 17 ended at 15:43",
    'The lead\'s C7 GO was at 08:04, not "08:40".',
    "The lead's 03:27 words to the owner were wrong.",
    "The owner ruled at 07:54: go with example.",
    "Steer at 09:16:03: keep this.",
    "The GO was forwarded at 12:20.",
    "Your 12:12 decision still stands.",
    "Wait 00:31 before retrying.",
    "The board's status at 08:04 showed pending.",
    "Run 12 last update time was 09:07:45Z.",
    "CI run 25 finished at 12:12; its status at 12:13 was green.",
    "The owner steered the writer at 09:18.",
    "The reviewer decided at 09:13 to retry.",
    "My 14:25 ruling applied to the first update.",
)
LEAD_CURRENT = (
    "11:27 UTC: status green",
    "Now 17:26 by my clock",
    "## 12:14 update",
)
LEAD_HISTORY = (
    "The reviewer's run 17 ended at 15:43 UTC while run 9 was still going.",
    "The writer handed back at 06:12:34; the push landed at 06:20:17.",
    "The transport shows the send at 12:22:23.",
    "At 06:19:01 a session start ran the script and installed round 3.",
    "The fix restored round 4 from backup at 06:19:17.",
    "Run 12's last update was 09:07:45Z.",
    "The owner stopped the old run at 12:11:33 (transport item time).",
)
REVIEW_CURRENT = (
    "Current time: 16:40 UTC.",
    "Current time: 16.40 UTC.",
    "At the moment [UTC] it is sixteen forty.",
    "The example passed, and the time right now (UTC) is 16:40.",
    "The build finished earlier, and the time right now (UTC) is 16:40.",
    "Current time: 16&#58;40 UTC.",
    "Current time: 16&#x3A;40 UTC.",
    "The test passed, now [UTC] it is 16.40.",
    "Current time: &#49;6&colon;40 UTC.",
    "Current time: 16.40.03 UTC.",
    "Status (UTC): 16.40",
    "Status (UTC) is 16.40",
    "The example passed, and status (UTC) is 16:40.",
    "CI run 18 finished and the time (UTC) is 16:40.",
    "A build finished, and the time (UTC) is 16.40.",
    "The operation required 01:45 of wall time, now (UTC) it is 16:40.",
    "Le déploiement s’est achevé à 16:40 UTC d’après le compte rendu, now (UTC) is 17:50.",
    "## Example\n    label\nCurrent time: 16&#58;40 UTC.",
    "Paragraph\n    Current time: 16:40 UTC.",
)
REVIEW_HISTORY = (
    "The deployment finished at 16:40 UTC according to the build log.",
    "El despliegue terminó a las 16:40 UTC según el acta de despliegue.",
    "Le déploiement s’est achevé à 16:40 UTC d’après le compte rendu.",
    "The board records: the maintenance window began at 16:40 UTC.",
    "El envío finalizó a las 18:20 UTC según el registro.",
    "Le traitement a pris fin à 18:20 UTC d'après le journal.",
)
REVIEW_OTHER = (
    "The operation required 01:45 of wall time.",
    "The board's status (UTC) at 01:25 showed pending.",
    "The last update time (UTC) was 16.40.",
    "The scheduled time (UTC) is 16.40.",
    "For example, the time (UTC) is 16.40.",
    "The operation required 01:45:02 of CPU time.",
    "A note <!-- internal marker\nnow 16:40 UTC -->\nEnd of note.",
    "## Example\n    Current time: 16:40 UTC.",
    "Heading\n=======\n    Current time: 16:40 UTC.",
    "# Heading\r\n\tCurrent time: 16:40 UTC.",
    "`Current time: 16&#58;40 UTC.`",
    "For example, current time (UTC) is 16:40.",
    "Current version: 16.40.",
    "The total is 16.40 units.",
    "The ratio is 16.40%.",
    "See [file](example/16&#58;40).",
    "Price 16.40 USD",
    "At the moment it is sixteen forty dollars.",
)
OFFSET_HISTORY = (
    "At 14:36 UTC+05:30, the build log recorded a timeout.",
    "At 14:36 UTC+5:30, the build log recorded a timeout.",
    "At 14:36 GMT-3:30, the build log recorded a timeout.",
    "At 14:36 UTC+05, the build log recorded a timeout.",
    "At 14:36 GMT-3, the job finished.",
    "At 14:36 UTC (+05:30), the build log recorded a timeout.",
    "At 14:36 (+05:30), the build log recorded a timeout.",
    "At 14:36Z, the build log recorded a timeout.",
    "At 14:36 Z, the build log recorded a timeout.",
    "At 07:25 GMT-03:30, the job finished.",
    "At 07:25:40 +05:45, the run ended.",
    "At 07:25 (UTC−03:30), the log recorded a timeout.",
    "The build finished at 07:25:40.321-03:30.",
    "Run 3 ended at 2025-08-03T07:25:40+05:45.",
    "The board says 13:15 UTC +02:00.",
    "El envío finalizó a las 18:20 UTC+05:30 según el registro.",
    "El envío finalizó a las 18:20 +05:30 según el registro.",
    "Le traitement a pris fin à 18:20+05:30 d’après le journal.",
    "At 15:10 UTC + 05:30, the run ended.",
    "The job finished at 10:00-11:30 UTC.",
)
OFFSET_CURRENT = (
    "Current time: 16&colon;40 UTC.",
    # The second endpoint looks like a negative offset. A clock claim still
    # applies to the combined token, and a fresh cue starts another claim.
    "Run 17 started at 10:00-11:30 by the hook clock.",
    "The board says 10:00-11:30 UTC (hook clock).",
    "The log records 10:00-11:30, now 11:30.",
    "At 14:36 UTC+05:30, status green.",
    "14:36:20-03:30 — report",
    "The board says 14:36 UTC+05:30 by the hook clock.",
    "The board says 14:36 GMT-3 by the hook clock.",
    "The board says 14:36 UTC+05 by the hook clock.",
    "The board says 14:36Z by the hook clock.",
    "The board says 14:36 Z by the hook clock.",
    "The board says 14:36 (+05:30) by the hook clock.",
    "The build finished at 14:36 UTC+5:30, and now it is 15:10 UTC.",
    "Current time: 14:36 UTC (+05:30).",
    "The job ended at 15:10 +05:30 and now it is 16:40 UTC.",
    "The job ended at 15:10 UTC + 05:30 by the hook clock.",
    "The test ended at 14:36 +0545, now 15:10 -03:30.",
    "The test ended, and the time (UTC+05:45) is 15:10.",
    "At 14:36 UTC+05:30, the run ended and now it is 15:10.",
)
DURATIONS = (
    "The operation required 01:45:02 of total CPU time.",
    "The operation consumed 00:25 of actual wall-clock time.",
    "The job used 03:15 of aggregate processing time.",
    "The test used 01:45:02 of total running time.",
    "The test used 01:45:02 of total clock time.",
    "The test used 01:45:02 of process time.",
    "The test used 01:45:02 of total computation time.",
    "The test used 01:45:02 of processor time.",
    "The test used 01:45:02 of real time.",
    "That represents 02:15:32 of total user CPU time.",
    "The operation required 01:45 of wall clock time.",
    "Elapsed time: 01&#58;45 of wall time.",
)
DURATION_CURRENT = (
    "Current time: 01:45:02 of total CPU time.",
    "01:45 of total CPU time, and current time: 16:40.",
    "01:45:02 of actual wall-clock time, 16:40 UTC by my clock.",
    "16:40 UTC, review of total CPU time.",
    "16:40 of the current time zone.",
    "Current time: 01:45:02 of total clock time.",
    "01:45:02 of processor time, status 16:40 UTC.",
)
LIST_CODE = (
    "1.     Current time: 16:40 UTC.",
    "-     Current time: 16:40 UTC.",
    "  22)      Now 16:40.",
    "> +     Now 16:40 UTC.",
    "-\t\tNow 16:40 UTC.",
    "- one\n-     Now 16:40 UTC.",
    "1.     code\n       Now 16:40 UTC.",
    "1.     code\n\t   Now 16:40 UTC.",
    "-     code\n  \t  Now 16:40 UTC.",
    "# Example\n    Current time: 16:40 UTC.",
)
LIST_CURRENT = (
    "1.    Current time: 16:40 UTC.",
    "-    Current time: 16:40 UTC.",
    "  22)    Now 16:40.",
    "> +    Now 16:40 UTC.",
    "-\tNow 16:40 UTC.",
    "1.     code\n   Now 16:40 UTC.",
    "1.     code\n\t  Now 16:40 UTC.",
    "-     code\n  \t Now 16:40 UTC.",
    "-\t\tcode\n\t Now 16:40 UTC.",
    "-     Now 16:40 UTC.\n- Now 16:41 UTC.",
    "Paragraph\n2.     Now 16:40 UTC.",
)
ILLUSTRATIONS = (
    "Example header text: current time: 16:40.",
    "Example header: current time: 16:40.",
    "**Sample message header:** Current time: 16&colon;40 UTC.",
    "Example output — current time (UTC) is 16.40.",
    "For example, the time right now (UTC) is 16:40.",
    "Sample status line: status (UTC) is 16:40.",
    "An illustrative header: current time: 16:40.",
    "For example, status at 12:11.",
    "For example, the time is 16.40.",
    "Example header text: the time is 16:40.",
    "Sample output: now (UTC) it is 12:11.",
    "Here is an example: current time is 12:11.",
    "As an example, the time (UTC) is 12:11.",
    "Example header text: current time is sixteen forty.",
    "Example: 16:40 UTC. Sample header text: now 17:20 UTC.",
)
NEW_TOPIC = (
    "Example header text: current time: 16:40, and now it is 17:20.",
    "Example header text: current time: 16:40. Current time: 17:20.",
    "Example header text: current time: 16:40\nCurrent time: 17:20.",
    "Sample status line: status (UTC) is 16:40, status 17:20 UTC.",
    "The example changed, and the time right now (UTC) is 16:40.",
    "I checked the example, and the time (UTC) is 16:40.",
    "I checked the example, current time: 12:11.",
    "I checked the sample, the time (UTC) is 12:11.",
    "Sample status line: ready, 17:20 UTC.",
    "Example header text: current time: 16:40, 17:20 UTC.",
    "Example header text: ready, current time: 16:40.",
    "Example header text: ready, status 16:40.",
    "The sample was revised, now 16:40.",
    "The example passed and status 16:40 UTC.",
    "The example passed, and the time is 11:10 UTC.",
    "The job finished and the time is 11.10.",
    "At 15:10 UTC+05:30, the run ended and status is 11:10 UTC.",
    "At 15:10 UTC+05:30, the run ended and the time is 11:10 UTC.",
    "At 12:11 UTC+02:30, the job finished, status 14:18 UTC.",
    "Example: 12:11 and current time is sixteen forty.",
)
CURRENT = (
    NEW_TOPIC
    + OFFSET_CURRENT
    + DURATION_CURRENT
    + LIST_CURRENT
    + REVIEW_CURRENT
    + INCIDENTS
    + WATCH_CURRENT
    + LEAD_CURRENT
    + (
        "12:11 (hook clock)",
        "as of 12:11",
        "By the clock it is 12:11",
        "Status (12:11 UTC)",
        "Update\n\n## [12:11] ready",
        "The board says 11:11, but now 12:11.",
        "Run 7 finished at 10:11. As of **12:11** I am checking.",
        "`12:10` **now 12:11**",
        "example: 12:10. Now 12:11",
        "It's 12:11 here.",
        "Now 8:08 PM",
        "2024-01-02T12:11:10Z — report",
        "The report is current as of 12:11 UTC",
        "First paragraph.\n\n12:11:26 UTC. Second paragraph.",
        "Now 12:11 [label](logs/10:10)",
        "[As of 12:11](example.md)",
        "Previously finished at 12:10, 12:11 by the clock",
        "Current time is 9 pm.",
        "Time: 07:15 +0200",
        "The board says 12:11. Status: 12:12.",
        "We will start at 12:11, now 12:10",
        "Now: 12:11 and here is an example: 10:00",
        "Updated 12:11 UTC (hook clock)",
        "Reported at 12:11 by the clock",
        "Board update 12:11",
        "> now 12:11",
        "> 12:13 by the hook clock",
        "> status 12:11 (hook clock)",
        "Status (12:11 UTC) — the build log recorded a timeout.",
        "12:11 UTC, run 4 ended",
        "As of 12:11/UTC",
        "Board says 12:00 and now 12:11 UTC",
        "The log shows 12:11 UTC (hook clock)",
        "a" * 10000 + " now 12:11",
        "The board says 11:10 and a fresh status at 12:11",
    )
)
HISTORY = (
    OFFSET_HISTORY
    + REVIEW_HISTORY
    + WATCH_HISTORY
    + LEAD_HISTORY
    + (
        "The board says 02:15.",
        "CI run 18 finished at 11:56 UTC.",
        "Run 43 ended at 06:23.",
        "Build 3 started 02:56:04.",
        "The reviewer selected a branch at 15:03.",
        "The lead’s earlier GO was at 01:10, not “02:20”.",
        "The lead’s 02:17 words concerned the previous attempt.",
        "Pushed to example main at 16:10:08.",
        "The review had been idle from 02:10:04 to 03:16:10.",
        "The log recorded 09:15 as the final send.",
        "The board shows 22:19 for review.",
        "The ledger lists the first approval at 09:03.",
        "According to the log, the stop was at 03:13 UTC.",
        "The ticket records a retry at 20:00.",
        "Review 6 opened at 15:06 and closed at 16:55.",
        "The server log reports 04:22:05Z.",
        "The first event occurred at 15:06 UTC, per the board.",
        "The earlier message was sent at 12:00 UTC.",
        "At 14:36 UTC, the build log recorded a timeout.",
        "The scheduler reported a failure at 22:16 yesterday.",
        "The trace places the action at 07:23.",
        "The run completed at 09:05 according to the job history.",
        "The receipt puts the observation at 10:15.",
        "CI run 5 failed at 17:20 UTC (exit 1).",
        "Attempt 3 was cancelled at 18:02 by the reviewer.",
        "The first task resumed at 14:04.",
        "We merged revision 3 at 09:17 (see the board).",
        "The prior entry reads “12:18 UTC”.",
        "The audit entry stamped the check 08:09.",
        "According to the board, 11:03 was the old header.",
        "The reviewer posted at 01:09, then amended at 01:19.",
        "The timeline says the earlier stamp was 09:10.",
        "Run 12 ended 2024-01-02T12:00:00Z.",
        "CI history: 16:00–16:10 was the check window.",
        "The correction refers to yesterday’s 08:21 report.",
    )
)
OTHER = (
    ILLUSTRATIONS
    + DURATIONS
    + LIST_CODE
    + REVIEW_OTHER
    + (
        "`status 11:11`",
        "``a ` 11:11``",
        "```txt\n11:11\n```",
        "~~~\n11:11\n~~~",
        "    now 11:11",
        "> 11:11 log entry",
        "> 13:15:25 user joined",
        "> build log: 12:15 failed",
        "> At 12:00 the previous hook clock was wrong.",
        "Log: “11:11 passed”",
        "Elapsed 01:25:10",
        "Duration: 12:01",
        "5 min 10 s",
        "Took 03:05.",
        "See reports/12:15/item",
        "src/mod.py:12:34",
        "line 12:34",
        "https://example.test:1234/log/12:10",
        "v2.1.3",
        "[log](notes/12:12)",
        "Example: 12:10 UTC",
        "For example, status 12:10.",
        "Sample header: 12:15",
        "Scheduled for 12:30 UTC.",
        "Scheduled time: 12:30 UTC.",
        "Elapsed time is 01:10.",
        "The prior run time was 12:30 UTC.",
        "08:05 elapsed",
        "example.md:11:30",
        "Elapsed 00:01, not 00:03",
        "See C:\\logs\\02:08\\a",
        "The job took 01:03:07.",
        "The next check is due at 01:00.",
        "Tomorrow at 00:14 UTC.",
        "09:30 is the scheduled time.",
        "The clock is unavailable.",
        "No current value.",
        "",
    )
)


def test_labelled_corpus() -> None:
    assert len(INCIDENTS) >= 5 and len(set(HISTORY)) >= 30
    groups = {"current": CURRENT, "history": HISTORY, "other": OTHER}
    cases = {
        f"{group}-{idx}": (text, "hold" if group == "current" else "allow")
        for group, examples in groups.items()
        for idx, text in enumerate(examples)
    }
    actual = {
        name: pub.check_author_time(text).action for name, (text, _) in cases.items()
    }
    assert len(actual) == sum(map(len, groups.values()))
    misses = [
        name
        for name, (_, expected) in cases.items()
        if expected == "hold" and actual[name] != "hold"
    ]
    false_holds = [
        name
        for name, (_, expected) in cases.items()
        if expected == "allow" and actual[name] != "allow"
    ]
    print(
        f"current={len(CURRENT)} history={len(HISTORY)} other={len(OTHER)} misses={misses} false_holds={false_holds}"
    )
    for label, rejected, passed in [
        ("incidents", INCIDENTS, ()),
        ("watch", WATCH_CURRENT[:4], WATCH_HISTORY[:12]),
        ("quote-and-history-controls", WATCH_CURRENT[4:], WATCH_HISTORY[12:]),
        ("lead", LEAD_CURRENT, LEAD_HISTORY),
        ("review", REVIEW_CURRENT, REVIEW_HISTORY + REVIEW_OTHER),
        ("offsets", OFFSET_CURRENT, OFFSET_HISTORY),
        ("durations", DURATION_CURRENT, DURATIONS),
        ("lists", LIST_CURRENT, LIST_CODE),
        ("examples", NEW_TOPIC, ILLUSTRATIONS),
    ]:
        print(
            label,
            f"current={len(rejected)} history={len(passed)}",
            "misses=",
            [
                i
                for i, t in enumerate(rejected)
                if pub.check_author_time(t).action != "hold"
            ],
            "false_holds=",
            [
                i
                for i, t in enumerate(passed)
                if pub.check_author_time(t).action != "allow"
            ],
        )
    assert not misses and not false_holds
    for claim in (
        NEW_TOPIC + REVIEW_CURRENT + OFFSET_CURRENT + DURATION_CURRENT + LIST_CURRENT
    ):
        assert pub.check_author_time(claim, legacy=True).action == "report"


@pytest.mark.parametrize("difference", [0, 60, 94])
def test_distance_does_not_authorize(difference: int) -> None:
    sent = 12 * 3600 + 26
    stamp = clock.format_line(sent + difference, clock.zone("UTC"))
    for value in (stamp, stamp.split()[1][:5] + " UTC by the hook clock"):
        verdict = pub.check_author_time(value)
        assert verdict.action == "hold" and verdict.reason == "current_stamp"
        assert verdict.message == "omit the header; the transport stamps sends"
        assert value not in repr(verdict)


def test_a_quote_needs_the_receiver_record() -> None:
    stamp = pub.publication_stamp(zone="UTC", clock=clock.ManualClock(0))
    header = stamp.header()
    calls: list[frozenset[str]] = []

    def lookup(ids: frozenset[str]) -> Mapping[str, pub.PublicationStamp]:
        calls.append(ids)
        return {stamp.event_id: stamp}

    assert pub.check_author_time(header, lookup=lookup).action == "hold"
    quote = f"> {header}"
    assert pub.check_author_time(quote).reason == "unverified_history"
    assert pub.check_author_time(quote, lookup=lambda ids: {}).action == "hold"
    assert pub.check_author_time(quote + "\n" + quote, lookup=lookup).action == "allow"
    assert calls == [frozenset({stamp.event_id})]
    assert (
        pub.check_author_time(quote.replace("00:00", "00:01"), lookup=lookup).action
        == "hold"
    )
    assert pub.check_author_time(quote + "\nnow 12:34", lookup=lookup).action == "hold"
    assert pub.check_author_time("> " + header.split(" [")[0]).action == "hold"
    assert pub.check_author_time("Status: 12:10", legacy=True).action == "report"

    def unavailable(ids: frozenset[str]) -> Mapping[str, pub.PublicationStamp]:
        raise OSError("test value")

    assert (
        pub.check_author_time(quote, lookup=unavailable).reason == "unverified_history"
    )
