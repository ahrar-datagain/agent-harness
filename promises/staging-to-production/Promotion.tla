----------------------------- MODULE Promotion -----------------------------
EXTENDS Naturals, TLC
CONSTANT Without
(* 0 is the good version already running. 1 and 2 are successive releases.
   The two numbers in a pair name independent commits in different repositories.
   Only a pair from the same release is a complete delivery. Either half can
   arrive first. The earlier commit is still available if its line moves on. *)
Base == <<0, 0>>
Bundle(n) == <<n, n>>
Whole == {Bundle(n) : n \in 0..2}
Does(part) == Without # part

VARIABLES
  lines,     \* latest reviewed commit in each repository
  stage,     \* pinned pair and current step of this staging visit
  no,        \* refused hand-in, including one that survives into the next version
  data,      \* which release has an irreversible change, 0 for neither
  event,     \* one interruption, hand start or hold, at any step
  job,       \* durable production intent and the previous good version
  serving,   \* what is actually visible in production, independent of the journal
  failed,    \* versions that made production worse
  wrong      \* first broken promise at a send, switch or return
vars == <<lines, stage, no, data, event, job, serving, failed, wrong>>

Visit(v, id, step) == [pin |-> v, visit |-> id, step |-> step]
Idle == [pin |-> Base, old |-> Base, visit |-> 0, step |-> "idle"]
Init ==
  /\ lines = Base /\ stage = Visit(Base, 0, "empty")
  /\ no = "" /\ data \in 0..2 /\ event = "none"
  /\ job = Idle /\ serving = Base /\ failed = {} /\ wrong = ""

(* A2 contains A1. B2 replaces B1. A no to either new hand-in of the
   second version has the same effect, so there is just one such no. *)
Refused(v) == CASE no = "A1" -> v[1] >= 1
                [] no = "B1" -> v[2] = 1
                [] no = "B2" -> v[2] = 2
                [] OTHER -> FALSE
Ready == IF lines[1] <= lines[2] THEN lines[1] ELSE lines[2]
Held == event = "held"
Down == event \in {"crash", "no reply"}
Trouble == {"checks failed", "put failed", "half seen", "ways skipped", "no answer", "new error"}
Current(v) == v = stage.pin /\ stage.step = "quiet 15"
Green(v) == v \in Whole \ {Base} /\ Current(v) /\ ~Held /\ ~Refused(v)
Eligible(v) == Green(v) /\ v \notin failed /\ v[1] > serving[1]
(* Decision at the actual start. These operators also answer program.py.
   seconds = 0 when the everyday ways have not passed on this visit. *)
Allow(checked, put, seen, seconds, healthy, exact, requested, approved, held) ==
  /\ checked /\ put /\ seen /\ healthy /\ exact /\ requested
  /\ seconds >= (IF Does("full wait") THEN 900 ELSE 899)
  /\ Does("last reading") => approved
  /\ Does("hold") => ~held
Receipt(complete, failedPut, seen) ==
  CASE failedPut -> "stop"
    [] ~complete \/ seen = "absent" -> "observe"
    [] seen = "exact" -> "watch"
    [] OTHER -> "stop"
(* History newest first. A safe step may be crossed even if that version
   itself cannot run. An irreversible step bars every older version. *)
Previous(history) ==
  LET reachable == {i \in DOMAIN history :
        history[i].proved /\ ~history[i].refused /\ \A j \in 1..i : history[j].safe}
  IN IF reachable = {} THEN 0 ELSE CHOOSE i \in reachable : \A j \in reachable : i <= j
MaySend(v, id) ==
  /\ v \notin failed /\ (v[1] > serving[1] \/ v[2] > serving[2])
  /\ LET k == stage.step
         quiet == k \in {"quiet 14", "quiet 15"}
         seconds == IF k = "quiet 15" THEN 900 ELSE IF quiet THEN 899 ELSE 0
         visit == id = stage.visit \/ (~Does("visit id") /\ job.step = "checking")
     IN \/ Allow(k # "checks", k \notin {"checks", "put"}, quiet, seconds,
                 quiet, v = stage.pin, visit, ~Refused(v), Held)
        \/ ~Does("same visit") /\ job.step = "checking" /\ v # stage.pin
        \/ ~Does("all answers") /\ v = stage.pin /\ k \in Trouble
        \/ ~Does("hand check") /\ job.step = "by hand"

(* People and other processes. None of these is required for progress. *)
Arrive ==
  /\ \E r \in 1..2 : lines[r] < 2 /\ lines' = [lines EXCEPT ![r] = @ + 1]
  /\ UNCHANGED <<stage, no, data, event, job, serving, failed, wrong>>
Refuse ==
  /\ no = "" /\ no' \in {"A1", "B1", "B2"}
  /\ UNCHANGED <<lines, stage, data, event, job, serving, failed, wrong>>
Hold ==
  /\ event = "none" /\ event' = "held"
  /\ UNCHANGED <<lines, stage, no, data, job, serving, failed, wrong>>
Release ==
  /\ Held /\ event' = "used"
  /\ UNCHANGED <<lines, stage, no, data, job, serving, failed, wrong>>

(* A new visit invalidates every answer from the previous one immediately.
   Only a positive answer advances the check. A missing or bad answer cannot
   become good merely by waiting. Restart with fresh evidence. *)
Advance == [k \in {"checks", "put", "seen", "ways", "quiet 14"} |->
  CASE k = "checks" -> "put" [] k = "put" -> "seen" [] k = "seen" -> "ways"
    [] k = "ways" -> "quiet 14" [] OTHER -> "quiet 15"]
Start(v) == Visit(v, stage.visit + 1, IF Refused(v) THEN "removed" ELSE "checks")
Revisit ==
  /\ event = "none" /\ event' = "used" /\ stage.pin # Base
  /\ \E n \in 1..stage.pin[1] : stage' = Start(Bundle(n))
  /\ UNCHANGED <<lines, no, data, job, serving, failed, wrong>>
Begin ==
  /\ LET next == IF Does("both halves") THEN Bundle(Ready) ELSE lines
     IN /\ next[1] > stage.pin[1] \/ next[2] > stage.pin[2]
        /\ stage' = Start(next)
Check ==
  /\ stage.step \in DOMAIN Advance \cup Trouble
  /\ stage' = IF stage.step \in Trouble THEN Start(stage.pin) ELSE [stage EXCEPT !.step = Advance[stage.step]]
Remove ==
  /\ Refused(stage.pin) /\ stage.step # "removed"
  /\ stage' = [stage EXCEPT !.step = "removed"]
Staging ==
  /\ Begin \/ IF Refused(stage.pin) THEN Remove ELSE Check
  /\ UNCHANGED <<lines, no, data, event, job, serving, failed, wrong>>
Problem ==
  /\ event = "none" /\ stage.step \in DOMAIN Advance \cup {"quiet 15"}
  /\ LET why == CASE stage.step = "checks" -> "checks failed"
                  [] stage.step = "put" -> "put failed"
                  [] stage.step = "seen" -> "half seen"
                  [] stage.step = "ways" -> "ways skipped"
                  [] OTHER -> "new error"
     IN \E answer \in {why, "no answer"} : stage' = [stage EXCEPT !.step = answer]
  /\ event' = "used"
  /\ UNCHANGED <<lines, no, data, job, serving, failed, wrong>>

(* Automatic and manual starts meet at Send. A hand request can name even
   a half, an obsolete version, or one that has never been checked. *)
Pick ==
  /\ Does("wake") /\ job.step = "idle" /\ ~Refused(serving)
  /\ MaySend(stage.pin, stage.visit)
  /\ job' = [job EXCEPT !.pin = stage.pin, !.visit = stage.visit, !.step = "checking"]
  /\ UNCHANGED <<lines, stage, no, data, event, serving, failed, wrong>>
Hand ==
  /\ event = "none" /\ event' = "used"
  /\ job.step = "idle" \/ (~Does("single writer") /\ job.step = "going back")
  /\ \E v \in {Bundle(1), Bundle(2), lines} :
       job' = [job EXCEPT !.pin = v, !.visit = stage.visit, !.step = "by hand"]
  /\ UNCHANGED <<lines, stage, no, data, serving, failed, wrong>>
Send ==
  /\ job.step \in {"checking", "by hand"}
  /\ IF MaySend(job.pin, job.visit) /\ ~Refused(serving)
     THEN /\ job' = [job EXCEPT !.old = serving, !.step = "sent"]
          /\ wrong' = CASE Refused(job.pin) -> "a no before send"
                        [] job.visit # stage.visit \/ ~Green(job.pin) -> "sent without green"
                        [] OTHER -> wrong
     ELSE /\ job' = [job EXCEPT !.step = "idle"]
          /\ UNCHANGED wrong
  /\ UNCHANGED <<lines, stage, no, data, event, serving, failed>>

(* The two components may take different times to prepare. Only one switch
   can expose them. The remote operation may finish while the sender is down.
   Until it is reconciled nobody else, including a person, can start a put. *)
Prepare ==
  /\ job.step = "sent"
  /\ job' = [job EXCEPT !.step = "one ready"]
  /\ serving' = IF Does("one switch") THEN serving ELSE <<job.pin[1], serving[2]>>
  /\ UNCHANGED <<lines, stage, no, data, event, failed, wrong>>
Switch ==
  /\ job.step = "one ready"
  /\ serving' = IF Does("pin") THEN job.pin ELSE stage.pin
  /\ job' = [job EXCEPT !.step = "awaiting receipt"]
  /\ wrong' = IF serving' # job.pin THEN "substituted after send" ELSE wrong
  /\ UNCHANGED <<lines, stage, no, data, event, failed>>
Observe ==
  /\ job.step = "awaiting receipt"
  /\ Receipt(TRUE, FALSE, IF serving = job.pin THEN "exact" ELSE "different") = "watch"
  /\ job' = [job EXCEPT !.step = "watching"]
  /\ UNCHANGED <<lines, stage, no, data, event, serving, failed, wrong>>
Good ==
  /\ job.step = "watching" /\ ~Refused(serving)
  /\ job' = [job EXCEPT !.step = "idle"]
  /\ UNCHANGED <<lines, stage, no, data, event, serving, failed, wrong>>

(* A refusal of the previous release can arrive while the new one is out.
   Never put a newly refused version back. Here the only earlier choice is 0. *)
SafeOld == IF Refused(job.old) THEN Base ELSE job.old
Prior(new, old) == [safe |-> ~(old[1] < data /\ data <= new[1]),
                    proved |-> TRUE, refused |-> Refused(old)]
Target == Previous(<<Prior(serving, job.old), Prior(job.old, Base)>>)
Irreversible == SafeOld[1] < data /\ data <= serving[1]
Stop == IF Does("alarm") THEN "stopped and told" ELSE "stopped silently"
NeedBack ==
  /\ job' = [job EXCEPT !.pin = SafeOld, !.step = IF Target = 0 THEN Stop ELSE "going back"]
  /\ UNCHANGED <<lines, stage, no, data, event, serving, wrong>>
Worse ==
  /\ serving # Base /\ job.step \in {"watching", "idle", "checking", "by hand"}
  /\ failed' = failed \cup {serving}
  /\ NeedBack
LateNo ==
  /\ Does("late no") /\ job.step \in {"idle", "watching"} /\ Refused(serving)
  /\ NeedBack /\ UNCHANGED failed
Back ==
  /\ job.step = "going back" /\ Does("return")
  /\ IF Target = 0
     THEN /\ job' = [job EXCEPT !.step = Stop] /\ UNCHANGED wrong
     ELSE LET choice == CASE ~Does("saved previous") /\ stage.pin # serving -> stage.pin
                          [] ~Does("return reading") -> job.pin
                          [] OTHER -> IF Target = 1 THEN job.old ELSE Base
          IN /\ job' = [job EXCEPT !.pin = choice, !.step = "return sent"]
             /\ wrong' = IF Irreversible \/ choice # SafeOld THEN "wrong return" ELSE wrong
  /\ UNCHANGED <<lines, stage, no, data, event, serving, failed>>
FinishBack ==
  /\ job.step = "return sent" /\ serving' = job.pin /\ job' = Idle
  /\ UNCHANGED <<lines, stage, no, data, event, failed, wrong>>

Interrupt ==
  /\ event = "none" /\ event' \in {"crash", "no reply"}
  /\ UNCHANGED <<lines, stage, no, data, job, serving, failed, wrong>>
Resume ==
  /\ Down /\ event' = "used"
  /\ stage' = IF stage.step \in {"quiet 14", "quiet 15"} THEN Start(stage.pin) ELSE stage
  /\ UNCHANGED <<lines, no, data, serving, failed, wrong>>
Recover ==
  /\ Resume
  /\ job' = IF ~Does("journal") /\ job.step = "going back" THEN Idle ELSE job
(* A final answer proving no switch took place permits a fresh attempt.
   Observing the old version while a command can still write does not. *)
NothingApplied ==
  /\ Resume /\ job.step \in {"sent", "one ready"} /\ serving = job.old
  /\ job' = IF Does("retry") THEN Idle ELSE [job EXCEPT !.step = "lost"]

(* All outside actions have finite budgets. Progress requires only that the
   worker runs again and outstanding commands eventually settle. *)
Work == Recover \/ NothingApplied \/ Prepare \/ Switch \/ FinishBack
        \/ (~Down /\ (Staging \/ Pick \/ Send \/ Observe \/ Good \/ LateNo \/ Back))
Next == Work \/ Arrive \/ Refuse \/ Hold \/ Release \/ Interrupt
        \/ (~Down /\ (Problem \/ Revisit \/ Hand \/ Worse))
Spec == Init /\ [][Next]_vars /\ WF_vars(Work)

ExactlyGreen == serving \in Whole /\ wrong \notin {"sent without green", "substituted after send"}
NoAtSend == wrong # "a no before send"
RightReturn == wrong # "wrong return"
Stopped == job.step = "stopped and told"
ToldAtOnce == job.step # "stopped silently" /\ (Stopped => Irreversible)
LeavesAgain == Refused(serving) ~> (~Refused(serving) \/ Stopped)
Checked == (Ready > 0 /\ Ready > serving[1]) ~>
  (stage.pin = Bundle(Ready) /\ stage.step \in {"removed", "quiet 15"})
OffStaging == Refused(stage.pin) ~> (~Refused(stage.pin) \/ stage.step = "removed")
GoesOn == \A v \in Whole \ {Base} :
  Eligible(v) ~> (~Eligible(v) \/ serving = v \/ Stopped)
ReturnPending == serving \in failed => job.step \in {"going back", "return sent", "stopped and told"}
ComesBack == serving \in failed ~> (serving \notin failed \/ Stopped)
=============================================================================
