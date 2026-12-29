----------------------------- MODULE Answers -----------------------------
EXTENDS Comes, TLC

(* Only read receipts travel. A message in flight is visible on its own machine. *)
Seen(m, q) == IF At(q) = m THEN note[q] ELSE IF HasRead(m, q) THEN "has" ELSE "none"

(* Two actions let the giver stop and resume after the lead reads the result.
   Only a working or resting thread reaches _back, at a step or a wake. *)
Tells ==
  \A p \in P : turn[p] # "stopped" =>
    LET m == At(p) IN
      PrintT(ToString(<<NextAt, p, turn[p], Ended(m), Took(m), Stopped(m),
                        Seen(m, "giver"), Seen(m, "next"), Open(m, p)>>))
=============================================================================
