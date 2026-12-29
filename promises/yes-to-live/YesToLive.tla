------------------------------ MODULE YesToLive ------------------------------
(* From handed in to live. Each step here is one in the program, and its place in the code stands beside it.
   What the program does, and where. Each setting Without one of these parts has to break the promise that it names:
     "asks before the line moves"            landing.Lands._moves
     "asks before it is sent"                live.Go._refused
     "takes off what is refused"             landing.Lands._remove
     "brings it back whole"                  landing.Lands._restore
     "tries it again once the no has ended"  live._tried
     "counts a no only for what was read"    landing.Said.verdicts
     "keeps the first part in"               landing.Lands.handed *)
EXTENDS Naturals, Sequences, FiniteSets, TLC
Times == 2      (* so often one piece can be handed in: the first time, and then a repair or its next part *)
CONSTANTS
  Pieces,       (* what writers hand in: "top" is built on the first version of "piece", and "other" has nothing to do with either *)
  Smooth,       (* those of them that are handed in once, get their yes at once and keep it *)
  CanBeRed,     (* those of them whose first version the full check can refuse *)
  Needs,        (* those that don't work without the one that they are built on: taking that off clashes, or is red *)
  Again,        (* so often a reviewer changes their mind about something that they have read *)
  ByHand,       (* so often somebody joins a piece to the main line themselves, whatever was said of it *)
  PeopleAct,    (* TRUE: what needs a person gets done sooner or later: a repair by its writer, a clash by the lead. FALSE: perhaps never *)
  Without       (* which of its parts the program doesn't have in this setting *)
VARIABLES
  said,         (* what is known of each hand-in of a piece: "open", "yes", "no", or "mended": a no, and then a yes to its repair *)
  bad,          (* pieces whose first version the full check refuses *)
  back,         (* hand-ins that were red alone, so their writer has them *)
  line,         (* the main line, the oldest first: a piece, which hand-in of it is there from here on, and "on" or "off" *)
  live,         (* so much of the main line is live *)
  joined,       (* pieces that are joined and green, and only wait for the line to move *)
  alone,        (* pieces that go one by one, because together they were red *)
  out,          (* the version that is on its way: how much of the line, and how far it is *)
  tried,        (* so much of the line didn't get out last *)
  hands, again, (* how often somebody has joined by hand, and how often a reviewer has changed their mind *)
  wrong         (* what the program has joined or sent although its no was known then *)
vars == <<said, bad, back, line, live, joined, alone, out, tried, hands, again, wrong>>

Does(part) == part \notin Without
Below(p) == IF p = "top" THEN {"piece"} \cap Pieces ELSE {}
Above(p) == {q \in Pieces : p \in Below(q)}
Half == 9       (* only the repair, without the piece that it repairs *)
Nothing == [to |-> 0, step |-> "none"]
Newest(p) == Len(said[p])
Now(p) == IF said[p] = <<>> THEN "open" ELSE said[p][Newest(p)]
Last(some) == IF some = {} THEN 0 ELSE CHOOSE n \in some : \A m \in some : m <= n
(* Which hand-in of a piece a version has that goes as far as the first k of the line. *)
In(p, k) == LET i == Last({i \in 1..k : line[i][1] = p}) IN IF i = 0 THEN 0 ELSE line[i][2]
OnLine(p) == In(p, Len(line))
(* Git takes a commit that it has seen on the line for being there, also if it was taken off. *)
Seen(p) == Last({line[i][2] : i \in {j \in 1..Len(line) : line[j][1] = p /\ line[j][3] = "on"}})

(* who_read._decided: where hand-in n is there, a no to hand-in i ends with a later yes to it, or to its repair if that is there too. *)
Stands(p, i, n) == said[p][i] = "no" \/ (said[p][i] = "mended" /\ ~\E j \in i + 1..n : said[p][j] = "yes")
OwnNo(p, n) == n \in 1..Newest(p) /\ \E i \in 1..n : Stands(p, i, n)
(* Said.verdicts: a no counts only for what was read. Without that it counts for the piece below as well, which this one is built on. *)
Refused(p, n) == OwnNo(p, n) \/ (~Does("counts a no only for what was read") /\ n > 0 /\ \E q \in Above(p) : OwnNo(q, Newest(q)))
(* Lands.refused: what a reviewer has refused exactly as it was joined. *)
ComesOff(p) == LET n == OnLine(p) IN n \in 1..Newest(p) /\ Stands(p, n, n)
(* live._said: nothing that is new in this version is refused, and nothing that was joined and is still in it. *)
Good(k) == \A p \in Pieces : LET n == In(p, k) IN
  n \in 1..Newest(p) => ~Stands(p, n, n) /\ \A i \in 1..n : In(p, live) < i => ~Stands(p, i, n)

Init ==
  /\ said = [p \in Pieces |-> <<>>] /\ bad \in SUBSET CanBeRed /\ back = {}
  /\ line = <<>> /\ live = 0 /\ joined = {} /\ alone = {} /\ out = Nothing /\ tried = 0 /\ hands = 0 /\ again = 0 /\ wrong = {}

(* What a piece is built on comes along if it was never there. In Git that is one join, here it has one of its own. *)
Along(some) == LET its == {x \in Pieces \ some : Seen(x) = 0 /\ Above(x) \cap some # {}} IN [i \in 1..Cardinality(its) |-> <<"piece", 1, "on">>]

(* ---- people and agents ---- *)
HandsIn(p) ==       (* desk say --ready: the first time, the repair of what was refused or red, or the next part *)
  /\ Newest(p) < (IF p \in Smooth THEN 1 ELSE Times) /\ (said[p] = <<>> \/ Now(p) \in {"no", "yes"})
  /\ said[p] = <<>> => \A x \in Below(p) : Newest(x) = 1
  /\ said' = [said EXCEPT ![p] = Append(@, IF p \in Smooth THEN "yes" ELSE "open")]
  /\ UNCHANGED <<bad, back, line, live, joined, alone, out, tried, hands, again, wrong>>
Hears(p, n, word) == (* a yes also ends the no to what it repairs *)
  said' = [said EXCEPT ![p] = [i \in 1..Newest(p) |-> IF i = n THEN word ELSE IF i < n /\ @[i] = "no" /\ word = "yes" THEN "mended" ELSE @[i]]]
Reads(p) ==         (* readings: the first verdict. The last repair has to be a good one *)
  /\ said[p] # <<>> /\ Now(p) = "open"
  /\ \E word \in {"yes", "no"} : (word = "no" => Newest(p) < Times \/ Does("takes off what is refused")) /\ Hears(p, Newest(p), word)
  /\ UNCHANGED <<bad, back, line, live, joined, alone, out, tried, hands, again, wrong>>
ThinksAgain(p) ==   (* a no after a yes, or a yes after a no, to the same commit, also once it is live *)
  /\ again < Again /\ again' = again + 1 /\ p \notin Smooth
  /\ \E n \in 1..Newest(p) :
       /\ said[p][n] \in {"yes", "no"} /\ \A m \in 1..Newest(p) : (n < m => said[p][m] = "open") /\ (m < n => said[p][m] = "yes")
       /\ Hears(p, n, IF said[p][n] = "no" THEN "yes" ELSE "no")
  /\ UNCHANGED <<bad, back, line, live, joined, alone, out, tried, hands, wrong>>
JoinsByHand(p) ==   (* git merge past the program, by somebody who has run the full check. What waits for the old line is void *)
  /\ hands < ByHand /\ hands' = hands + 1
  /\ p \notin Smooth /\ said[p] # <<>> /\ Seen(p) = 0 /\ ~(p \in bad /\ Newest(p) = 1)
  /\ line' = line \o Along({p}) \o <<<<p, Newest(p), "on">>>> /\ joined' = {}
  /\ UNCHANGED <<said, bad, back, live, alone, out, tried, again, wrong>>

(* ---- landing.Lands ---- *)
(* handed: the newest that has its yes and that Git has never seen on the line, or else the newest hand-in. The newer one is always built on it here. *)
Goes(p) == LET n == Last({i \in 1..Newest(p) : said[p][i] = "yes"}) IN IF Does("keeps the first part in") /\ n > Seen(p) THEN n ELSE Newest(p)
Lies(p) == IF Does("brings it back whole") THEN OnLine(p) >= Goes(p) ELSE Seen(p) >= Goes(p)
Brings(p) == IF Does("brings it back whole") \/ Seen(p) = 0 \/ OnLine(p) > 0 THEN Goes(p) ELSE Half
(* judged: so has all that it brings along. What Git has seen on the line already it doesn't bring. *)
MayGo(p) == /\ said[p] # <<>> /\ said[p][Goes(p)] = "yes" /\ ~Refused(p, Goes(p)) /\ <<p, Goes(p)>> \notin back /\ ~Lies(p)
            /\ \A x \in Below(p) : Seen(x) > 0 \/ said[x][1] = "yes"
RECURSIVE InOrder(_)
InOrder(some) == IF some = {} THEN <<>> ELSE LET p == CHOOSE x \in some : Below(x) \cap some = {} IN <<<<p, Brings(p), "on">>>> \o InOrder(some \ {p})
Joins ==            (* one, _joined, _checked: all that may, together. Red together: one by one. Red alone: back to its writer *)
  /\ joined = {}
  /\ LET good == {p \in Pieces : MayGo(p)}
         some == IF good \cap alone # {} THEN {CHOOSE p \in good \cap alone : Below(p) \cap good \cap alone = {}} ELSE good
         red  == \E p \in some : (p \in bad /\ Goes(p) = 1) \/ (p \in Needs /\ \E x \in Below(p) : x \notin some /\ OnLine(x) = 0)
     IN /\ some # {}
        /\ joined' = IF red THEN {} ELSE some
        /\ alone' = IF red /\ Cardinality(some) > 1 THEN some ELSE alone \ some
        /\ back' = IF red /\ Cardinality(some) = 1 THEN back \cup {<<p, Goes(p)>> : p \in some} ELSE back
  /\ UNCHANGED <<said, bad, line, live, out, tried, hands, again, wrong>>
Moves ==            (* _moves: judged once more, and the line moves while nobody can write a word *)
  /\ joined # {} /\ joined' = {}
  /\ IF Does("asks before the line moves") => \A p \in joined : MayGo(p)
     THEN line' = line \o Along(joined) \o InOrder(joined) /\ wrong' = wrong \cup {p \in joined : OwnNo(p, Goes(p))}
     ELSE UNCHANGED <<line, wrong>>
  /\ UNCHANGED <<said, bad, back, live, alone, out, tried, hands, again>>
(* Taken off is the join. What was joined of the piece before that is still there. *)
Off(p) == LET i == Last({i \in 1..Len(line) : line[i] = <<p, OnLine(p), "on">>}) IN <<p, In(p, i - 1), "off">>
Stuck(p) == \E q \in Needs : p \in Below(q) /\ OnLine(q) > 0
TakesOff ==         (* _remove: the join of what is refused is reverted, checked like any other join, and judged once more *)
  /\ Does("takes off what is refused") /\ joined' = {}
  /\ \E p \in Pieces : ComesOff(p) /\ ~Stuck(p) /\ line' = Append(line, Off(p))
  /\ UNCHANGED <<said, bad, back, live, alone, out, tried, hands, again, wrong>>
LeadTakesOff ==     (* it clashes or is red, so the lead was told, and takes off both *)
  /\ Does("takes off what is refused") /\ joined' = {}
  /\ \E p \in Pieces, q \in Needs : ComesOff(p) /\ p \in Below(q) /\ OnLine(q) > 0 /\ line' = line \o <<Off(q), Off(p)>>
  /\ UNCHANGED <<said, bad, back, live, alone, out, tried, hands, again, wrong>>

(* ---- live.Go ---- *)
(* _tried: which version isn't tried again by itself, once this one was refused in the last question. 0: none. *)
Remembers(k) == IF Does("tries it again once the no has ended") THEN 0 ELSE k
Ready == Last({k \in live + 1..Len(line) : Good(k)})
Picks ==            (* one: ready, _tried, and _wrong: all that takes minutes *)
  /\ out = Nothing /\ Ready > 0 /\ Ready # tried /\ out' = [to |-> Ready, step |-> "looked at"]
  /\ UNCHANGED <<said, bad, back, line, live, joined, alone, tried, hands, again, wrong>>
Asks ==             (* _goes: _refused, the last question *)
  /\ out.step = "looked at"
  /\ IF Does("asks before it is sent") /\ ~Good(out.to)
     THEN out' = Nothing /\ tried' = Remembers(out.to) /\ UNCHANGED wrong
     ELSE out' = [out EXCEPT !.step = "sent"] /\ wrong' = wrong \cup {p \in Pieces : In(p, live) # In(p, out.to) /\ OwnNo(p, In(p, out.to))} /\ UNCHANGED tried
  /\ UNCHANGED <<said, bad, back, line, live, joined, alone, hands, again>>
Puts ==             (* _goes: put, one to three minutes, until it is seen running *)
  /\ out.step = "sent" /\ out' = Nothing /\ tried' = 0 /\ live' = out.to
  /\ UNCHANGED <<said, bad, back, line, joined, alone, hands, again, wrong>>

Next ==
  \/ \E p \in Pieces : HandsIn(p) \/ Reads(p) \/ ThinksAgain(p) \/ JoinsByHand(p)
  \/ Joins \/ Moves \/ TakesOff \/ LeadTakesOff \/ Picks \/ Asks \/ Puts
(* The program goes on by itself, and a reviewer reads what was handed in. People do their part only with PeopleAct. *)
Spec ==
  /\ Init /\ [][Next]_vars
  /\ WF_vars(Joins) /\ WF_vars(Moves) /\ WF_vars(TakesOff) /\ WF_vars(Picks) /\ WF_vars(Asks) /\ WF_vars(Puts)
  /\ \A p \in Pieces : WF_vars(Reads(p)) /\ (PeopleAct => WF_vars(Now(p) # "yes" /\ HandsIn(p)))
  /\ PeopleAct => WF_vars(LeadTakesOff)

(* ---- the promises ---- *)
(* What had its no when the program joined it or sent it. *)
RefusedStaysOut == wrong = {}
(* A no that comes later, also in the minutes in which a version is being sent. *)
Runs(p) == In(p, live)
RefusedLeavesAgain == \A p \in Pieces : OwnNo(p, Runs(p)) ~> ~OwnNo(p, Runs(p))
NothingGoesLiveInHalf == \A p \in Pieces : Runs(p) # Half
IsGood(p) == said[p] # <<>> /\ Now(p) = "yes" /\ ~OwnNo(p, Newest(p)) /\ <<p, Newest(p)>> \notin back /\ ~(Newest(p) = 1 /\ p \in bad)
MayGoLive(p) == IsGood(p) /\ \A x \in Below(p) : IsGood(x)
YesDoesntStandStill == \A p \in Pieces : MayGoLive(p) ~> (~MayGoLive(p) \/ Runs(p) = Newest(p))
(* The same for a first part whose writer has handed in the next one. If both were taken off together, it waits for the repair. *)
HasFirst(p) == said[p] # <<>> /\ said[p][1] = "yes" /\ p \notin bad /\ (Seen(p) > 0 => OnLine(p) > 0)
FirstPartDoesntWait == \A p \in Pieces : LET ready == HasFirst(p) /\ \A x \in Below(p) : HasFirst(x) IN ready ~> (~ready \/ Runs(p) > 0)

(* What the rule says in each situation, for program.py. There "top" is handed in once, and of the rare things only one happens. *)
Few == Len(said["top"]) < 2 /\ hands + again < 2
Tell(question, upto, runs, answer) == PrintT(ToString(<<question, said["piece"], said["top"], SubSeq(line, 1, upto), runs, answer>>))
Named(some) == {x[1] \o "-" \o ToString(x[2]) : x \in some}
Tells == Few =>
  /\ Tell("What may go onto the main line?", Len(line), 0, Named({<<p, Goes(p)>> : p \in {x \in Pieces : MayGo(x)}}))
  /\ Tell("What comes off the main line?", Len(line), 0, Named({<<p, OnLine(p)>> : p \in {x \in Pieces : ComesOff(x)}}))
  /\ Tell("What is on the main line?", Len(line), 0, Named({<<p, n>> \in Pieces \X (1..Times) : n <= OnLine(p)}))
  /\ Tell("How far does the next version go?", Len(line), live, {Ready} \ {0})
  /\ \A k \in live + 1..Len(line) :
       Tell("When may all of it be sent?", k, live, {IF Good(k) THEN "at once" ELSE IF Remembers(k) = 0 THEN "once the no has ended" ELSE "never again"})
===============================================================================
