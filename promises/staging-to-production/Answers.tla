----------------------------- MODULE Answers -----------------------------
EXTENDS Promotion, FiniteSets

(* Feed the actual decision operators every combination of their inputs,
   including inconsistent evidence after an interruption. *)
Questions == Init /\ data = 0
Ask(q) == PrintT(ToString(q))
Reports == {"exact", "absent", "one repo", "other visit", "name", "commit A", "commit B", "build A", "build B"}
(* Refuse changes no after the first yes, including when the hand-in is
   already below the current production merge. B2 takes B1 off again. *)
Votes ==
  \A base \in 0..1, v \in 1..2 :
    Ask(<<"votes", base, v, no, Refused(Bundle(v))>>)
Parts ==
  \A commits, builds \in 0..3 :
    Ask(<<"parts", commits, builds, commits = 2 /\ builds = 2>>)
StartAnswers ==
  \A checked, put, seen, healthy, requested, approved, held \in BOOLEAN,
     age \in {0, 899, 900, 901}, report \in Reports :
    Ask(<<"send", checked, put, seen, age, healthy, report, requested, approved, held,
          Allow(checked, put, seen, age, healthy, report = "exact", requested, approved, held)>>)
RecoveryAnswers ==
  \A complete, bad \in BOOLEAN, report \in Reports :
    Ask(<<"recover", complete, bad, report, Receipt(complete, bad, report)>>)
BackAnswers ==
  \A length \in 0..2 : \A h \in [1..length -> [proved: BOOLEAN, safe: BOOLEAN, refused: BOOLEAN]] :
    Ask(<<"back", [i \in DOMAIN h |-> <<h[i].proved, h[i].safe, h[i].refused>>], Previous(h)>>)

(* Versions here identify commit pairs. A new visit or rebuild counts only
   once. A no or a regression removes the pair from the count. *)
Counted(old, v, matched) == IF matched THEN old \cup {v} ELSE old \ {v}
Automatic(correct, authorized) == authorized /\ Cardinality(correct) >= 5
PredictionAnswers ==
  \A n \in 0..6, v \in 1..6, matched, authorized \in BOOLEAN :
    LET correct == Counted(1..n, v, matched)
    IN Ask(<<"predict", n, v, matched, authorized, Cardinality(correct),
             [i \in 1..6 |-> i \in correct], Automatic(correct, authorized)>>)

ASSUME Parts /\ StartAnswers /\ RecoveryAnswers /\ BackAnswers /\ PredictionAnswers
=============================================================================
