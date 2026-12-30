------------------------------- MODULE Pair -------------------------------
EXTENDS Naturals, Sequences, FiniteSets, TLC

(* One hand-in names two reviewed tips. Each landing record can contain
   neither tip, only this tip, only a different one, or both in that order.
   The selected revisions are the landing commits of the original tips. *)
CanStart(shape, a, b, yesA, yesB, used) ==
  /\ shape = "whole" /\ a \in {1, 3} /\ b \in {1, 3}
  /\ yesA /\ yesB /\ ~used
Ask(row) == PrintT(ToString(row))
Choices ==
  \A shape \in {"whole", "half", "mixed", "extra"}, a, b \in 0..3,
     yesA, yesB, used \in BOOLEAN :
    Ask(<<"choose", shape, a, b, yesA, yesB, used, CanStart(shape, a, b, yesA, yesB, used)>>)
ASSUME Choices

(* The two Git histories in program.py. A lands, then unrelated work on A,
   then B. Unrelated submissions cannot complete each other. A no while
   waiting cancels the pair. A later no removes it from both targets.
   A restart observes an already accepted put. *)
VARIABLES step, trial, stage, production, calls
Init ==
  /\ step = 0 /\ trial \in {"waiting", "late", "unrelated"}
  /\ stage = FALSE /\ production = FALSE /\ calls = <<>>
Next ==
  /\ UNCHANGED trial
  /\ step < 6 /\ step' = step + 1
  /\ LET shape == IF trial = "unrelated" THEN "mixed" ELSE "whole"
         approved == trial # "waiting" \/ step' = 1
         send == CanStart(shape, 3, IF step' >= 2 THEN 1 ELSE 0, approved, step' < 5, calls # <<>>)
         withdraw == step' >= 5
     IN /\ stage' = ((stage \/ send) /\ ~withdraw)
        /\ production' = ((production \/ (stage /\ step' = 4)) /\ ~withdraw)
        /\ calls' = CASE send -> Append(calls, "put staging")
                       [] ~production /\ production' -> Append(calls, "put production")
                       [] production /\ withdraw -> calls \o <<"back production", "back staging">>
                       [] OTHER -> calls

Steps == <<"A ahead", "B lands", "restart", "promote", "refuse", "retry">>
Tells ==
  step > 0 => Ask(<<"observe", trial, step, Steps[step], stage, production, calls>>)
WholeOnce ==
  /\ Cardinality({i \in DOMAIN calls : calls[i] = "put staging"}) <= 1
  /\ (step < 2 \/ trial # "late") => calls = <<>>
  /\ (step >= 2 /\ trial = "late") => calls # <<>>
  /\ step >= 5 => ~stage /\ ~production
=============================================================================
