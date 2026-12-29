------------------------------- MODULE Comes -------------------------------
(* Somebody at `home` hands out a command that runs `away`. Its end has to come back to whoever waits for it, exactly once.
   One step here is one step in the code: one transaction, one question or call to T3, one answer to an agent or one meeting of two machines. *)
EXTENDS Naturals

CONSTANTS
  NextAt,         (* where `next` is: whoever leads the giver, and may take over from them *)
  Mishaps,        (* how much goes wrong: no answer from T3, a process or a machine that ends in the middle, a line that breaks *)
  Moods,          (* how often people do something of their own: stop a thread, write to it, let another one take over *)
  Lacks           (* the parts that are taken out of the rule. None is the rule *)

M == {"home", "away"}
P == {"giver", "next"}
At(p) == IF p = "giver" THEN "home" ELSE NextAt
Other(m) == IF m = "home" THEN "away" ELSE "home"
Nobody == [to |-> "nobody", at |-> "nowhere"]

VARIABLES
  ended, took,    (* the command has ended. `next` has taken over *)
  turn,           (* of each thread: works | rests | stopped, by a person *)
  inbox, shown,   (* how often it stands in each conversation: as a message, and as a line at a step *)
  text,           (* a look has found it, and it lies ready in the listener for the next step of this turn *)
  out,            (* the step has said it, and that is being noted *)
  note,           (* what the machine of each has noted of them: none | going | has *)
  flies,          (* T3 has taken a message without a word, and hasn't recorded it yet *)
  heard,          (* what each machine has from the other one *)
  line,           (* the machines reach each other *)
  sends,          (* the message that each machine is just sending: to whom, and how far: marked | asked | taken *)
  left, moods

vars == <<ended, took, turn, inbox, shown, text, out, note, flies, heard, line, sends, left, moods>>

Wrong == left > 0 /\ left' = left - 1
Mood == moods > 0 /\ moods' = moods - 1
More(n) == IF n < 2 THEN n + 1 ELSE 2

Init ==
  /\ ended = FALSE /\ took = FALSE /\ turn \in [P -> {"works", "rests"}]
  /\ inbox = [p \in P |-> 0] /\ shown = [p \in P |-> 0] /\ text = [p \in P |-> FALSE] /\ out = [p \in P |-> FALSE]
  /\ note = [p \in P |-> "none"] /\ flies = [p \in P |-> FALSE] /\ line = TRUE /\ sends = [m \in M |-> Nobody]
  /\ heard = [m \in M |-> [end |-> FALSE, took |-> FALSE, stopped |-> FALSE, read |-> [p \in P |-> FALSE]]]
  /\ left = Mishaps /\ moods = Moods

(* What a machine knows: of itself always, of the other one since they last met. *)
Ended(m) == IF m = "away" THEN ended ELSE heard[m].end
Took(m) == IF m = NextAt THEN took ELSE heard[m].took
Stopped(m) == IF m = "home" THEN turn["giver"] = "stopped" ELSE heard[m].stopped
HasRead(m, p) == IF m = At(p) THEN note[p] = "has" ELSE heard[m].read[p]
(* Who waits for it: whoever handed it out or has taken over. If they are stopped, whoever leads them. *)
Waits(m, me) == IF Took(m) THEN "next" ELSE IF "above" \notin Lacks /\ Stopped(m) /\ me # "giver" THEN "next" ELSE "giver"
(* Whether it is still to be said to them: they haven't read it, nobody else has, and no message with it is on its way on this machine. The
   giver reads it all the same if they go on. *)
Open(m, p) ==
  /\ Ended(m) /\ Waits(m, p) = p /\ ~HasRead(m, p)
  /\ \A q \in P \ {p} : HasRead(m, q) => p = "giver" /\ turn[p] = "works"
  /\ \A q \in P : At(q) = m /\ note[q] = "going" => "step sees messages" \in Lacks /\ turn[p] = "works"

(* ---- people, and the command ---- *)
CommandEnds == ~ended /\ ended' = TRUE /\ UNCHANGED <<took, turn, inbox, shown, text, out, note, flies, heard, line, sends, left, moods>>
TakesOver == ~took /\ Mood /\ took' = TRUE /\ UNCHANGED <<ended, turn, inbox, shown, text, out, note, flies, heard, line, sends, left>>
(* What lies ready for a turn is said in no other one. *)
Drops(p) == text' = [text EXCEPT ![p] = "dropped with its turn" \in Lacks /\ @]
IsStopped == /\ turn["giver"] # "stopped" /\ ~out["giver"] /\ Mood /\ turn' = [turn EXCEPT !["giver"] = "stopped"] /\ Drops("giver")
             /\ UNCHANGED <<ended, took, inbox, shown, out, note, flies, heard, line, sends, left>>
GoesOn(p) == turn[p] # "works" /\ Mood /\ turn' = [turn EXCEPT ![p] = "works"]
             /\ UNCHANGED <<ended, took, inbox, shown, text, out, note, flies, heard, line, sends, left>>

(* ---- the machines ---- *)
Now(m) == [end |-> m = "away" /\ ended, took |-> m = NextAt /\ took, stopped |-> m = "home" /\ turn["giver"] = "stopped",
           read |-> [p \in P |-> At(p) = m /\ "notes travel" \notin Lacks /\ note[p] = "has"]]
Meet(m) == line /\ heard[Other(m)] # Now(m) /\ heard' = [heard EXCEPT ![Other(m)] = Now(m)]
           /\ UNCHANGED <<ended, took, turn, inbox, shown, text, out, note, flies, line, sends, left, moods>>
LineBreaks == line /\ Wrong /\ line' = FALSE /\ UNCHANGED <<ended, took, turn, inbox, shown, text, out, note, flies, heard, sends, moods>>
LineIsBack == ~line /\ line' = TRUE /\ UNCHANGED <<ended, took, turn, inbox, shown, text, out, note, flies, heard, sends, left, moods>>

(* ---- whoever works reads it at a step ---- *)
LookFinds(p) ==
  /\ turn[p] = "works" /\ ~text[p] /\ ~out[p] /\ Open(At(p), p) /\ text' = [text EXCEPT ![p] = TRUE]
  /\ note' = [note EXCEPT ![p] = IF "noted when it is out" \in Lacks THEN "has" ELSE @]
  /\ UNCHANGED <<ended, took, turn, inbox, shown, out, flies, heard, line, sends, left, moods>>
StepSaysIt(p) ==
  /\ turn[p] = "works" /\ text[p] /\ text' = [text EXCEPT ![p] = FALSE] /\ shown' = [shown EXCEPT ![p] = More(@)]
  /\ out' = [out EXCEPT ![p] = note[p] # "has"]
  /\ UNCHANGED <<ended, took, turn, inbox, note, flies, heard, line, sends, left, moods>>
StepIsNoted(p) ==
  /\ out[p] /\ out' = [out EXCEPT ![p] = FALSE] /\ note' = [note EXCEPT ![p] = "has"]
  /\ UNCHANGED <<ended, took, turn, inbox, shown, text, flies, heard, line, sends, left, moods>>
(* The note takes milliseconds, and an agent that ends its turn needs longer. *)
TurnEnds(p) ==
  /\ turn[p] = "works" /\ ~out[p] /\ turn' = [turn EXCEPT ![p] = "rests"] /\ Drops(p)
  /\ UNCHANGED <<ended, took, inbox, shown, out, note, flies, heard, line, sends, left, moods>>

(* ---- whoever rests gets a message ---- *)
IsMarked(m) == \E p \in P :
  /\ At(p) = m /\ sends[m] = Nobody /\ turn[p] = "rests" /\ Open(m, p)
  /\ sends' = [sends EXCEPT ![m] = [to |-> p, at |-> "marked"]] /\ note' = [note EXCEPT ![p] = "going"]
  /\ UNCHANGED <<ended, took, turn, inbox, shown, text, out, flies, heard, line, left, moods>>
AsksT3(m) == LET p == sends[m].to IN
  /\ sends[m].at = "marked"
  /\ IF turn[p] = "rests" THEN sends' = [sends EXCEPT ![m].at = "asked"] /\ note' = note
                          ELSE sends' = [sends EXCEPT ![m] = Nobody] /\ note' = [note EXCEPT ![p] = "none"]
  /\ UNCHANGED <<ended, took, turn, inbox, shown, text, out, flies, heard, line, left, moods>>
Arrives(p) == inbox' = [inbox EXCEPT ![p] = More(@)] /\ turn' = [turn EXCEPT ![p] = "works"]
IsTaken(m) == LET p == sends[m].to IN
  /\ sends[m].at = "asked" /\ Arrives(p) /\ sends' = [sends EXCEPT ![m].at = "taken"]
  /\ UNCHANGED <<ended, took, shown, text, out, note, flies, heard, line, left, moods>>
IsNoted(m) == LET p == sends[m].to IN
  /\ sends[m].at = "taken" /\ note' = [note EXCEPT ![p] = "has"] /\ sends' = [sends EXCEPT ![m] = Nobody]
  /\ UNCHANGED <<ended, took, turn, inbox, shown, text, out, flies, heard, line, left, moods>>
SaysNo(m) == LET p == sends[m].to IN
  /\ sends[m].at = "asked" /\ Wrong /\ note' = [note EXCEPT ![p] = "none"] /\ sends' = [sends EXCEPT ![m] = Nobody]
  /\ UNCHANGED <<ended, took, turn, inbox, shown, text, out, flies, heard, line, moods>>
NoAnswer(m) == LET p == sends[m].to IN      (* T3 may have taken it all the same *)
  /\ sends[m].at = "asked" /\ Wrong /\ \E f \in BOOLEAN : flies' = [flies EXCEPT ![p] = f]
  /\ sends' = [sends EXCEPT ![m] = Nobody] /\ note' = [note EXCEPT ![p] = IF "silence is no answer" \in Lacks THEN "none" ELSE @]
  /\ UNCHANGED <<ended, took, turn, inbox, shown, text, out, heard, line, moods>>
Lands(p) == flies[p] /\ flies' = [flies EXCEPT ![p] = FALSE] /\ Arrives(p)
            /\ UNCHANGED <<ended, took, shown, text, out, note, heard, line, sends, left, moods>>
(* Ten minutes later nothing is on its way any more: what stands in the inbox has come, and the rest is still to be said. *)
LooksIntoTheInbox(p) ==
  /\ note[p] = "going" /\ sends[At(p)].to # p /\ ~flies[p]
  /\ note' = [note EXCEPT ![p] = IF inbox[p] > 0 THEN "has" ELSE "none"]
  /\ UNCHANGED <<ended, took, turn, inbox, shown, text, out, flies, heard, line, sends, left, moods>>

(* ---- a restart: whatever just ran there has ended, and what lay ready is gone. T3 may still take what was being sent ---- *)
Restarts(m) ==
  /\ Wrong /\ ("not in between" \in Lacks \/ \A p \in P : At(p) = m => ~out[p])
  /\ sends' = [sends EXCEPT ![m] = Nobody]
  /\ text' = [p \in P |-> text[p] /\ At(p) # m] /\ out' = [p \in P |-> out[p] /\ At(p) # m]
  /\ \E f \in BOOLEAN : flies' = [p \in P |-> flies[p] \/ (f /\ sends[m].to = p /\ sends[m].at = "asked")]
  /\ UNCHANGED <<ended, took, turn, inbox, shown, note, heard, line, moods>>

(* Nothing is left to do. *)
AllIsQuiet == /\ ended /\ line /\ (\A p \in P : turn[p] # "works" /\ note[p] # "going" /\ ~flies[p])
              /\ (\A m \in M : ~ENABLED Meet(m) /\ ~ENABLED IsMarked(m)) /\ UNCHANGED vars

Next ==
  \/ CommandEnds \/ TakesOver \/ IsStopped \/ LineBreaks \/ LineIsBack \/ AllIsQuiet
  \/ \E p \in P : GoesOn(p) \/ LookFinds(p) \/ StepSaysIt(p) \/ StepIsNoted(p) \/ TurnEnds(p) \/ Lands(p) \/ LooksIntoTheInbox(p)
  \/ \E m \in M : Meet(m) \/ IsMarked(m) \/ AsksT3(m) \/ IsTaken(m) \/ IsNoted(m) \/ SaysNo(m) \/ NoAnswer(m) \/ Restarts(m)

(* The machines reach each other now and then, a turn ends at some time, and the clock lets somebody look again as long as something is open.
   Nobody has to write to a thread that rests, and an agent need not take another step. *)
Spec == Init /\ [][Next]_vars /\ WF_vars(LineIsBack)
        /\ \A p \in P : WF_vars(StepIsNoted(p)) /\ WF_vars(TurnEnds(p)) /\ WF_vars(Lands(p)) /\ WF_vars(LooksIntoTheInbox(p))
        /\ \A m \in M : WF_vars(Meet(m)) /\ WF_vars(IsMarked(m)) /\ WF_vars(AsksT3(m)) /\ WF_vars(IsTaken(m) \/ SaysNo(m) \/ NoAnswer(m)) /\ WF_vars(IsNoted(m))

Has(p) == inbox[p] + shown[p] > 0
NeverTwice == \A p \in P : inbox[p] + shown[p] <= 1
SoonerOrLaterAlways == ended ~> (\E p \in P : Has(p))
(* Once the machines have met, nobody is woken for what another one has had. *)
NobodyWokenForOldNews == [][\A p \in P : note[p] = "none" /\ note'[p] = "going" /\ heard[At(p)].read["giver"] = (note["giver"] = "has" /\ "notes travel" \notin Lacks)
                                          => p = "giver" \/ note["giver"] # "has"]_vars
=============================================================================
