----------------------------- MODULE Recovery -----------------------------
EXTENDS Naturals, TLC

Protected == {"stop", "stay", "person", "later", "answer", "race", "slow", "old"}
Waiting == {"starting", "paused"}
Trials == Protected \cup Waiting \cup {"limit", "notice", "cancelled", "full",
                                     "refused", "missing", "lost", "lag", "queued"}

VARIABLES trial, step, pauses, attempts, accepted, started, receipt
Init ==
  /\ trial \in Trials
  /\ step = 0 /\ pauses = 0 /\ attempts = 0
  /\ accepted = 0 /\ started = 0 /\ receipt = 0

Next ==
  /\ UNCHANGED trial
  /\ step < 4 /\ step' = step + 1
  /\ LET eligible == trial \notin Protected /\ (trial # "full" \/ step >= 1)
         ready == eligible /\ receipt = 0 /\ accepted = 0 /\ (step # 1 \/ pauses + attempts = 0)
         pause == ready /\ trial \in Waiting /\ pauses = 0
         send == ready /\ ~(pause /\ trial = "paused")
         take == send /\ ~(trial \in {"refused", "missing"} /\ attempts = 0)
         visible == trial # "queued" /\ (trial # "lag" \/ step' = 4) /\ (trial # "lost" \/ step' >= 2)
     IN /\ pauses' = IF pause THEN 1 ELSE pauses
        /\ attempts' = IF send THEN attempts + 1 ELSE attempts
        /\ accepted' = IF take THEN accepted + 1 ELSE accepted
        /\ started' = IF visible THEN accepted' ELSE 0
        /\ receipt' = IF take /\ trial # "lost" THEN 1 ELSE IF started' > 0 THEN 1 ELSE receipt

Safe ==
  /\ started <= accepted /\ accepted <= 1 /\ accepted <= attempts
  /\ trial \in Protected => pauses + attempts = 0
  /\ (step = 4 /\ trial \notin (Protected \cup {"queued"})) => started = 1
  /\ trial = "queued" => started = 0
Tells ==
  step > 0 => PrintT(ToString(<<trial, step, pauses, attempts, accepted, started, receipt>>))
=============================================================================
