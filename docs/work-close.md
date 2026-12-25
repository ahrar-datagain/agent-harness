# What a close is worth

`harness work done` and `harness work land` print one of three states.

| State | It means |
| --- | --- |
| `CERTIFIED` | The close decision passed, every required criterion rests on machine evidence, and an independent judge passed the item's files on that exact tree. Where the close rests on a walkthrough, that walkthrough shows the commit of every repository judged running. |
| `VERIFIED, not certified: <reason>` | The close decision passed and a part of that is missing. Each missing part is one line with the command that supplies it. |
| `CLOSED-UNVERIFIED` | The decision did not pass and the item was closed anyway with `--unverified-close --reason ...`. |

A certified close says one thing more: `deployment_shown`, with the commits the walkthrough saw
running, or `deployment_not_checked`. The second is every close that rests on a code review. It says
that the code was proved and reviewed, and not that it is deployed anywhere. With `--json` it is
`decision.certification.basis.deployment.shown`.

A flag such as `--require-walkthrough` or `--require-evaluator` decides only whether a missing part
stops the close. It never makes a part hold.

An item can be closed again, and everything is asked again. New proof or a review can certify it then. A
close that is refused leaves it closed as it was. Where the item is certified and the same files are
judged, the certificate stays, and `certificate_kept` names what this close could not show any more, such
as a folder that was tidied up. New proof, a new contract or a waiver takes the certificate when it is
recorded, and `--unverified-close` takes it where the close is refused.

**What is recorded against certified work takes its certificate in the same step**: a rejected code
review, walkthrough or visual proof, and a failed run. It is taken from every item that was closed on that
tree and has one of the files. A walkthrough that fails takes it from its own item. A record that does not
say its files, such as the rejection of a visual proof that was made for no item, counts for all of them
on that tree. A rejection of other files on the same tree still stops the next close, but it takes
nothing. An older version records a rejection and leaves the certificate. The next close, which is refused
for it, takes it then. The certificate comes back only with a new close.

## Which tree and which commit a close is about

A close judges one tree for every repository the item touches. A folder that has no checkout of one of
them, such as a task folder with a part of the workspace, closes nothing: a rejection there would go
unseen. The refusal (`repository_not_here`) names the repository, its files and the workspace's main
folder. A hand-in is taken there, and says what is left for the close. A link counts where its own name
lies and where it leads, for the close, for the paths a review was given and for the files an item is
given.

Where the whole workspace has a repository of the item no more, its checks, hand-ins and closes are
refused too (`repository_gone`). Put it back, and what stood against it there stands again. If it is
gone for good, start a fresh item for the files that are still here and close this one as it is
(`--unverified-close`). No command takes the lost files out of an item: a rejection there would go with
them.

What a path of the item is, a file, a link, a folder or nothing any more, is said by the tree that is
judged. For a repository judged by a commit that is the commit's tree, whatever lies in the checkout.

- `harness work done` judges what was said last of the item in each repository: the commit
  handed in with `harness work submit`, its recorded landing or release, or the commit that
  an earlier close was given with `--sha`. Opening a closed item again ends all of it
  ([what counts, and for how long](parity.md#closing-a-work-item)).
  Without a recorded result, the close, the item's page and the review judge the caller's
  checkout, including its edits. Another folder can stop a close. It never supplies its commit.
  `judged_as_handed_in` says when that checkout differs from the hand-in. Hand the fix in
  again to replace it. A dirty hand-in clears the old commit.
- `item_source_unclear` stops a submission from a folder that has nothing unpublished of
  its own while another one holds the work, and one that would replace an earlier hand-in
  without having it. Run the printed command from the right folder. A configuration that
  requires a cross-thread override keeps that override on the command. If the same source
  landed on two sides of a merge and neither result came first, inspect the named commits.
- `parity_item_unchanged` names the starting commit when the listed files still match
  it. It says nothing about the age of proof. The first start keeps the root and starting
  folder commits for comparison. Resuming the item preserves them. Older rows without
  them stay readable. A branch left before any operation observed it cannot be attributed.
  The start also keeps the commit on the line. Opening a closed item again keeps the new
  one, and what is checked out then. Nothing of that is the work of this round. So it cannot
  be handed in, or named with `--sha`, while a folder or branch of the item has later work
  on its files. Work of an earlier round that nobody published still holds the close.
- `parity_work_elsewhere` names what a close leaves outside: the place, the commit and the
  first few files. The work stays where it is
  ([which places, and what holds a close](parity.md#closing-a-work-item)). A commit which Git
  no longer has (`handed_in_commit_gone`) needs recovery or the commit that carries its work.
- `work_elsewhere` and `source_gone` mean the close goes through and certifies nothing, because the item
  was also worked on somewhere else. For `work_elsewhere` that work is published and not in what is
  judged, so nothing is lost. Or something there is not published, and nobody said whether it is the
  item's: publish what belongs to it, or without a remote bring it into one checkout and name its commit.
  Or the last hand-in names no commit, and nothing shows that it was the same: hand the item in again
  from a folder that has the commit. Or the item was opened again, what is judged is what an earlier
  round ended with, and the published line has newer changes of its files. A closed item takes no new
  run, so open it again, update the folder and hand it in from there. For `source_gone` its branch or
  folder is gone, and nobody can say whether that work is in what is judged. Bring all of it into one
  checkout and hand the item in from it, or close by its commit. Both say which work is meant.
- `harness work land <ID> --sha <commit>` judges that commit's tree in the repository of the item that
  has the commit, and reads nothing from that checkout. Every other repository the item touches is
  judged as `harness work done` judges it. `--sha` takes a commit's ID, full or short (four characters
  or more), and the full one is recorded. A name (a branch, a tag, `HEAD`) is refused with the ID to use: a name moves, and
  it can mean another commit in each repository. A branch called like the start of an ID is a name
  too, when it is shorter than that or when the ID alone fits more than one commit. A commit that no repository of the item has is refused, and so is one
  that several have, because nothing says in which it landed. `--repo <name>` names it, and the command
  that a landing prints for the close always does.
- `harness land <source> --work <ID>` judges the item the way the close after it does: the commit it
  lands in that repository, and every other repository of the item as `harness work done` does. What
  holds the item in another repository therefore stops the landing before anything is applied, in the dry run too, and
  the line `item_judged_elsewhere` names the repository and two commands: the same landing without the
  item, and the one that shows what the item still needs. A landing without `--work` never looks at an
  item. To land an item one repository at a time, give `--work` to the last landing only.

**A file in a submodule is judged by the commit that the repository above names for the submodule**, where
that repository is judged by a commit: after a hand-in, and by `--sha`. Which commit the submodule has
checked out decides nothing then. Without either, a close judges what lies in the checkout, and is refused
while the submodule there is behind the commit named for it. `harness land` says that it is, with the
command that updates it. A commit of the submodule itself that was given with `--sha` counts until one of
the repository above is given. If the named commit is not here, the close is refused
(`submodule_commit_missing`) with the command that brings it. The commit of the repository above is what
lands and what is deployed, so its line and its deployment are asked for, also where the item has no file
of its own in it. A rejection of it holds such an item too, until an independent review that was given the
submodule passes. Nothing else has to be proved there. This holds for the submodules directly in the
workspace's own repository. One inside another submodule counts by the commit that its parent names.

**A commit of a submodule is published once the line of the repository above names it**, or a later one that
has it. A remote branch of the submodule has to have it too, or nobody else can check that repository out.
Where one of the two is missing, the close goes through, names the commit and certifies nothing. A commit
that was only pushed to a branch of the submodule is not landed: the repository above goes on naming another
one. The close says whether the submodule's own line has it, because then only the repository above is
behind. No remote is asked. A push from another folder is known here after a `git fetch` in the submodule.
Git keeps the store of a submodule that is not checked out any more, and that one is asked too. If no
store here has the commit, the close says that nobody here can tell, prints the `git submodule update`
that asks the remote, and certifies nothing. The same holds where Git cannot read a remote branch of it,
for example because its file is damaged: the close names the branch and what brings it back.

**A hand-in is judged as the item it will leave**: with the files it adds, and with whoever hands it in
as one of the item's parties. A pass that was not given an added file clears nothing for it. An item
without a contract is handed in without that decision, unless a flag asks for it: a rejection that
stands is then named at the close, which always decides.

The commit that names each of those trees is the landed commit, the one the item was handed in or
landed with, or the commit checked out in a repository with nothing uncommitted. A repository that is
judged as it lies with uncommitted changes has a tree and no commit.

A folder that is no Git repository has no tree a change would show in. Only an entry made by hand
proves a criterion of an item there, it still counts after the files change, and the item is
verified at most.

**The close is written for the version of the item that was judged.** When another command changes the
item in that time, the close does nothing and says so (`work_item_changed`). Right before the write
everything is judged once more by the same function. When the files, the line, the settings or the
evidence lead to something else by then, the close does nothing either (`close_changed_meanwhile`). A
new pass or run that leaves the decision as it was changes nothing. Git and the store share no lock,
so a moment stays open between that reading and the write. In a checkout with 50,000 files that second
reading took about one second, with 100 files a tenth of one. The close keeps in the item's history
what it was written for: the trees, commits and lines, the evaluation and the proof of each criterion.
A hand-in is written only for the version of the item it was judged as. The ticket call and the
release of claims come after the write. The call waits in the item's queue until it went through, so
`harness work sync` sends it when the command is cut off. When Colophon refuses it, the item is put
back as it was.

## A ticket whose contract another item has

A contract and its proof lie on one machine. An item that somebody starts for the same ticket on another machine has
neither, and nothing in it would keep it from closing the ticket. So the ticket itself says which item has its contract.

**The first contract of an item leaves a comment on its ticket:** the number of the item and the number that T3 gave the
machine. It holds no text of the contract and no name of the machine. Without Colophon it waits in the item's queue.
Open items with a contract from before get theirs with the next `harness work sync`.

| Then | What happens |
| --- | --- |
| `harness work start --ticket KEY` for another item, on any machine | Refused, `work_contract_elsewhere`, with the machine that has the contract. Nothing is started |
| `harness work done`, `harness work land` and `harness land --work` for another item | Refused, `contract_elsewhere`. `--unverified-close` closes the item and leaves the ticket where it is |
| The other work is given up | `harness work start --ticket KEY --take-over` says so on the ticket. From then on the other item is the one that is refused |
| The item with the contract closes, whatever the close is worth | Its comment ends the mark. What is started for the ticket after that is new work |

**When nobody can look, there are two cases:**
- **The ticket is reached, and its comments can't be read to the end:** the close is refused, `ticket_comments_unread`.
- **Colophon can't be reached:** the close goes on as ever and is not certified, `contracts_not_looked_for`. Its message
  waits, and `harness work sync` looks before it sends it. If another item has the contract by then, nothing is sent, the
  ticket stays as it is, and the waiting line names the machine.

What this can't see: a contract that was made without Colophon and whose comment still waits on its machine, and items of
an older version, which leaves no mark and doesn't look for one. The ticket is believed: a comment that somebody writes in
exactly the form of a mark counts as one, and one in the form of a close ends the mark of the item it names. What a note
quotes counts as neither.

## A required walkthrough and a deployment

A required walkthrough and a required deployment are two requirements. A close that requires a
walkthrough (`--require-walkthrough`, or `[ui] require_walkthrough` or `require_evaluator` in the
settings) is never refused for a reason of deployment. A revision or a deployment ID the caller names
(`--expected-frontend-sha`, `--expected-backend-sha`, `--expected-deployment-id`) is compared with
what the walkthrough recorded, and only a difference refuses: at which address it was recorded
decides only the state, as below. Which commit has to be running is never the caller's to say: it is
the one that names the tree being closed.

**The settings can require a deployment.** Where the line a repository lands on is listed in
`require_deployed_on` ([parity.md](parity.md#deployment-lines)), every item with a file in that
repository closes once a walkthrough shows the commit being closed running in that environment, at
the environment's own `base_url`. That holds for an item that changes only a document, and for one
that has not landed yet.

**A commit is held to every line that really has it**, so to one that has to be deployed as soon as it is
among them:

- the line it is about to be landed on,
- the lines a landing put it on, whoever landed it. A landing writes that down, because the root can have
  another branch checked out later. One that was killed before it could write that down counts while the
  branch that it was about to move has the commit. One that never got there says nothing. If that branch
  was deleted or set back since, nothing tells the two apart any more, and the points below are what is
  left. The same landing once more, right after it was cut off, settles it for good,
- what the root's branch follows, while that branch has the commit,
- the remote lines that have it, as this checkout last saw them.

Where more than one of them has to be deployed, the first in this order is asked for, and the item's own
landing before somebody else's. Where none is known (nobody has landed it, or an older build has), it is
the line the item kept while it waited, else what the root's branch follows. Where that follows none
either, the close is refused (`deployment_line_unknown`) and asks for the line in `[parity.repos]`.

After all of these come the lines that have another commit, which a landing made of this one. They only
add: no line above is left out for them. That other commit is what runs there, so the refusal names it
with the command that closes the item by it.

| Step | What happens |
| --- | --- |
| `harness work submit`, `harness land <source> --work <ID> --apply` | Nothing is refused for it: both come before a deployment. Each says what the item still waits for (`deployment_pending`). The landing applies its commit and leaves the item open, as `awaiting_deployment` |
| `harness ui walkthrough --work <ID> --env <name> --flow <flow.json>` | Walks the environment at the addresses the settings give for it |
| `harness work done`, `harness work land --sha <commit>` | Refused without such a walkthrough (`deployment_unproven`). With one the item closes, and the evaluation of that walkthrough certifies it |

The walkthrough has to be one of the environment the settings require, by its name, whether or not
`--env` is given at the close: two environments can have the same address.

The commit that runs has to be the one being closed. Where others landed before the deployment, close
the item at the deployed commit: verify it there first (`harness work verify <ID>`), since a run
counts for the tree it ran on. A repository set to `[]` is never asked for, and one the settings do
not name is not asked for either. An item whose repositories have to be deployed in two environments
is refused before it lands (`deployment_in_two_environments`), because one walkthrough shows one of
them. Where nothing of an item can be shown, close it with `--unverified-close --reason ...`.

What the walkthrough shows of the deployment decides what the close is worth. A close that rests on
a walkthrough is `CERTIFIED` only where that walkthrough shows the commit of every repository
judged running at the workspace's application address. Otherwise it is `VERIFIED`, with one line
`deployment_not_shown: <reason>` for each thing that is missing. For a walkthrough close to be
certified a workspace needs five things:

| It needs | The line when it is missing |
| --- | --- |
| `[ui].base_url` set to the application's address, and the walkthrough captured there | `deployment_base_missing`, `deployment_base_mismatch` |
| the revision read where the settings say: at `[ui].version_url`, or on the pages themselves where that is not set. Where it is set it has to report every service: a page beside it can only disagree. A walkthrough keeps the address, because two deployments can share the application's address and differ in this one alone. A walkthrough an older build recorded does not say it and has to be captured again | `deployment_source_mismatch`, `deployment_source_unnamed`, `deployment_source_unrecorded` |
| each service mapped to its repository: `[ui].frontend_repo`, `[ui].backend_repo` | `deployment_repo_mapping_required` |
| the walkthrough run against a deployment of the commit being closed, one that reports the full ID of the commit it runs | `deployment_revision_missing`, `deployment_revision_mismatch`, `deployment_revision_short` |
| a commit that names the tree: nothing uncommitted in the repository, and a walkthrough recorded for the files of one repository | `<repository> has uncommitted changes`, `<repository> has no commit`, `deployment_commit_missing` |

A walkthrough recorded for the files of two repositories carries their joined name, and no commit is
named that way: the close is `VERIFIED`. For an item whose files lie in two, record it for the files
of one of them, against a deployment that reports the revision of both services. A repository that is never
deployed is said to be so with `<repository> = []` in `[land.environments.<name>.repos]`. A code
review certifies an item in a workspace that requires no walkthrough and no deployment exactly as
before: none of this applies to it.

## Which run counts as proof

A criterion that rests on a verification receipt is judged from what that run recorded: the tree
it ran on and the tests and runner it read, against today's settings. What lies in the checkout at
the time of the close is not compared with what lay there during the run.

| The run | At the close |
| --- | --- |
| ran its tests on exactly the tree being closed | counts, and can certify |
| ran while something it could read was in no commit or could not be read: another file of the checkout, or the settings that choose its tests (`proof_surroundings_local`) | counts toward the close; the close is verified at most |
| was recorded by a build from before runs said which tree and tests they read (`proof_identity_missing`) | no proof; the line asks for a new run |
| ran no test | meets a criterion that asks for none, as an entry made by hand does (`proof_by_hand`): verified at most. It never meets a `test` criterion |
| was followed by a failed run on the same tree that was given one of the same files, whatever the settings were then | no proof; only a newer run is. A failed run of several repositories whose trees an older build did not keep counts as one on the same tree |
| anything else the proof check refuses (the codes are in [mapped-verification.md](mapped-verification.md)) | no proof |

"Followed" is the order in which the store recorded the runs, never the clock. A folder counts as
every file under it. For runs over several repositories each is compared by its own tree: a failure
in one that has changed since cancels nothing.

**The runs of an item cover its files together.** The runs that its `test` and `api_calc` criteria
rest on have to have been given every file of the item between them. A close is refused while one is
left out (`files_not_tested`). The line names the files, the command that runs them all, and says
whether anything else keeps the item open. `harness work verify <ID> --files <some of them>` says the
same at once. It is one more line and no refusal where a criterion is waived, or where the runs prove
`manual` criteria only: then the close says already that a person vouched for a part of it.

A run is proof of single files in a repository. For an item that names a folder, or a file in no
repository, nothing shows that everything there was tested, so it is verified at most
(`proof_not_by_file`).

Which tree a receipt has to be for depends on the command, as above. `harness work verify`,
`harness work prove --receipt` and `harness work done` attach and judge proof against the checkout
as it lies, so somebody else's uncommitted file in the same repository stops them: the line says
how many such paths there are, and their names are printed on the same screen and recorded nowhere.
`harness work land --sha <commit>` and a landing by branch judge the commit's tree and read nothing
from that repository's checkout, so a run that was attached while it was clean still counts after
another agent's file appears there.

Those names are for the screen of the command that ran. `harness work done` and `harness work
land` print them, and with `--json` carry them in `decision.verification_proof`: that is the output
of the command the person ran. The context pack, the hand-off, a hand-in and a landing's report
carry the same key empty, so nothing that is packed, handed on or stored names a file the item
never touched. A refused `harness work verify` or `harness work prove --receipt` says them in its
one sentence and in no error detail.

A line that names a command names one the item takes as the person finds it, and the command says
which item it is for, so it does not act on another open item of the same caller:

- An open item is verified in place (`harness work verify <ID> --no-cache`). One that names no files
  is given them in the same command (`--files=<paths>`), which records them on the item. That command
  attaches its run to `test` criteria. A `manual` or `api_calc` criterion that rests on a run is given
  the new one by a second command (`harness work prove <ID> --criterion=<CODE> --receipt <its receipt>`).
- A closed item takes no `work verify`: its files are verified on their own and that receipt is
  attached (`harness verify --no-cache --work <ID>`, then `harness work prove <ID>
  --criterion=<CODE> --receipt <its receipt>`).
- A command about a whole item names the item and not its files, of which there can be a thousand.
  `harness verify --work <ID>` runs all of them, for any item, and records nothing on it.
  `harness consult --work-id <ID>` gives all of them to the reviewer.
- A criterion's code is said as the contract has it, one `--criterion` for each. `--ac` takes a list, and
  splits a code that has a comma in it.
- A run is proof of single files. Where the item names a folder, the command says `<files under
  sub>`: name each file you changed there. `harness verify --work` refuses an item with a folder that
  no given file lies under.
- The lines of a close are for the item as that close leaves it: closed where it passed, or where
  `--unverified-close` closed it anyway, and as it was where it was refused. An unverified close says
  what was not verified.
- A line that says to close the item, or to close it again, repeats the close that was asked for: the
  same action, commit and repository, `--transition`, `--env`, the `--expected-` and `--require-`
  options, `--keep-resources` and `--allow-cross-thread`. A shorter command would ask for another close:
  it could release claims the first one kept, or ask for no evaluator. A `--note` or `--reason` that was
  given is named without its text (`--note ...`). A close by a commit that is still to be made leaves the
  expected revisions open (`--expected-frontend-sha <revision>`).
- Where the person asked about another workspace than the one they are in, each command is printed with
  `--workspace=<folder>`. A reason that is stored has no folder in it.
- A close by commit judges that commit, whatever is checked out. A new run sees only what is checked
  out, so the line for one names the commit to have there first.
- New proof, a new contract or a waiver is taken on a closed item too. It takes the certification away,
  because that is worked out when an item is closed. The answer says so and names the close as it was
  asked for. The item's history keeps every certificate that went, and what took it
  (`certification_gone`).
- Somebody who works on another thread's item is told each command with `--allow-cross-thread`, where
  it takes that option. Without it the command would be refused.

## Who is independent of an item

There are two levels, and every check uses the same one read of the item to decide them.

- **No hand in the item.** None of a thread's IDs is recorded for anyone who acted on the item: its
  owner, whoever wrote a contract for it, asked for `harness work verify` (also where the run came
  from the cache), recorded proof for it, made a run it rests on, or handed it in. **Whoever only ran
  the checks has none**: a reviewer can run `harness verify --work <ID> --no-cache` to see for
  themselves. A hand-in and a landing look at such a run and record nobody for it, and
  `harness work verify` attaches the item's own run before somebody else's where both count. Only a
  thread without a hand can waive a criterion or approve a weaker contract. A waiver keeps every ID
  its approver was known by, and stops counting once one of them has a hand in the item. Whether that is so could not be told of an ID that cannot be read, so nobody
  with such an ID asks for a review (`work_caller_unidentified`) or passes one
  (`review_caller_unidentified`). A rejection is taken from anybody.
- **An independent judge of the item.** No hand in it, and its model family is known and is not the
  family of the item's owner, of whoever handed it in, or of the author of the walkthrough or
  screenshots being judged. Only the pass of such a judge clears a rejection for the item or counts as
  its evaluation. Writing a contract or verifying bars a thread by its IDs and not by its family.

A pass is recorded for a tree, not for an item, so one pass can count for one item and not for
another on the same tree. A reviewer on another thread of the owner's own model family is not an
independent judge of that owner's item.

`harness consult <paths>` asks the same question before it sends a code review out. The review is for
the item named with `--work-id`, or for the caller's open item. A caller with several open items means
the one whose files the paths cover, or else the one they have a part of. Where that is none of them
or more than one, the command says so, the brief carries no item's contract, and nothing is said about
an evaluation. An item that is named, by `--work-id` or by its walkthrough, is asked about with its
own files where no path is given, and so is the newest open item with `--mode evaluate`. The
walkthrough sent for that evaluation is the newest one of the trees a close would judge, with every
uncommitted file there. Another one that is named is refused (`walkthrough_scope_mismatch`).

The review goes to a reviewer of a model family outside every family that produced the item, wherever
the workspace allows one and an assignment can bind its verdict. None binds a reviewer of the caller's
own family. Where there is no such reviewer, where a producer's family is unknown, or where
`--prefer-provider` names a reviewer of a producer's family, the review goes where it would have gone
without the item.

The command then says whether the close will count a pass of that review, and `--json` carries the same
under `item_evaluation` (`can_count`, `code`, `note`). A pass is not counted where the reviewer is of a
producer's family, where the paths leave out a file of the item or the item names none, where the
review is of screenshots, where the workspace requires a walkthrough, or where no assignment binds a
verdict to the review. The last is so when the caller's own model is not known: name it with
`--author-model`. A review of screenshots evaluates no item, so the item's producers do not decide who
gets it.

A review may be given more than the item's files, in the same repository or in others. Its pass does
not count where the paths take in a file Git ignores, because the close does not judge that file with
the item, and none counts for an item with a file in no repository. The command names the review to ask
for.

Three passes count at a certain close only, which `code` and `note` name while `can_count` stays true.
For a closed item (`item_closed`) it is the item's next close. Where other uncommitted files lie beside
the item's own (`other_files_uncommitted`) it is a close by commit, `harness work land <ID> --sha
<commit>`: `harness work done` judges the checkout with those files in it. The same goes for a review of
something else than the commit the item was handed in with (`judged_as_handed_in`). A landing names the
commit of one repository, so where that is so in two or more of the item's repositories a pass is not
counted until all but one agree (`other_files_in_several_repositories`,
`handed_in_in_several_repositories`).

An owner that gave an item up is still one of its parties. When another thread takes an item over
(`harness work start --ticket KEY`), the earlier owner's IDs and its model family stay barred beside
the new owner's. An item started by a thread of one family and taken over by a thread of a second
can be certified only by a third, so start an item from the thread that will do the work.

## What a code review says about an item

A code review is a verdict on each repository it was given, at that repository's tree.

- **A rejection holds the tree.** It stands for every item that touches one of those repositories at
  that tree, whatever paths the review was given. Where several writers share one checkout, one
  rejection therefore holds the others too, until the tree changes or their own files are passed, also
  where the rejected paths themselves were passed later.
- **A pass is of files.** For an item, a rejection is cleared by a newer pass of an independent judge
  whose paths cover the item's files in that repository. A pass that did not look at a file of the
  item lifts nothing for it. An item that names no files has nothing a pass could cover, so no pass
  clears it: record its files first.
- **One review evaluates.** The evaluation of an item in several repositories is one review that covers
  its files in all of them. Two reviews of the parts clear a rejection and evaluate nothing
  (`evaluation_in_parts`).

The line of a refused close names the review to ask for, and says so where the rejected review was
given other files than the item's. Which files, who asked and what the reviewer wrote are printed under
it, and with `--json` are in `decision.rejected_reviews`. Like the names above, they are recorded
nowhere.

A review an older build recorded names its repositories together only. It counts for an item in exactly
those, as it did.

## When a family cannot be known

A host that offers the models of more than one vendor says nothing about the family unless the model
was recorded or the host still has the run. When that is so for the item's owner, for whoever handed
it in, or for the author of a walkthrough, every vendor the host offers is barred. A judge of another
family is independent of the item, whichever of them ran.

For a walkthrough or screenshots without a saved model the host is asked until an assigned verdict on
them is recorded. The verdict then keeps the answer and its time (`host_model`, `host_model_at`), so a
pass does not stop counting because a host later deletes the thread. An empty `host_model` says that
the host was asked and could not show one, and it is not asked again. For the item's owner and for
whoever handed it in the host is asked each time.

A host this build does not know, one that routes to any vendor's models, and a producer record that
cannot be read bar everybody. Nobody can then be shown to be an independent judge of the item: no pass
clears a rejection for it and none evaluates it. The line says which producer that is and what can be
done. A rejection stands until the tree changes. The item can still close as verified. To have the
work certified, start a fresh item from a thread on a recognised host. Asking for another review does
not help and is not suggested.

## Items made before producers were recorded

An item made by a build that did not record producers is judged by what its store says: its owner
and the host named on the item, and its contract authors. Where that host belongs to one vendor the
family is known and the item is judged like any other. When another thread takes such an item
over, its stored owner is first written down as a producer, so the earlier owner stays barred.

- A walkthrough of such an item still proves its criterion. A pass it was given before a reviewer's
  identity was recorded is nobody's evaluation, so the item closes as verified.
- To certify it where a walkthrough is required, capture a new walkthrough and ask for its
  evaluation: `harness ui walkthrough --work <ID> --url <url> --flow <flow.json>`, then
  `harness consult --mode evaluate --work-id <ID> --walkthrough-receipt <its id>`. Elsewhere, ask for
  a code review of its files: `harness consult --work-id <ID>`.

**Two stated limits.**

1. That older build recorded no actor when an item was handed in, and it let another thread hand an
   item in only under an explicit flag. A hand-in made before the upgrade is therefore read as the
   owner's. This applies to items handed in before the upgrade and to nothing else: a hand-in on the
   current build records who made it and gets the full rule.
2. That older build recorded who made a verification receipt, a walkthrough or a screenshot: the
   thread and the provider, without the model. The current build does not read that yet. When such
   evidence is used as proof for an item, the item gets a producer record that names nobody. So the
   author of that evidence is not barred by it, and can still approve a waiver for the item or
   evaluate it, unless it had another hand in the item. Evidence made on the current build names its
   author, and that author is barred under every ID.

## An older version on the same store

Several versions can work on one workspace's stores: another machine, a long-running process, a version
somebody went back to. What an older one does not know, it cannot respect. Where that would undo a
decision, the store itself holds every program to a rule, whatever its version:

- **A run and a review are removed only when nothing recorded before them is left.** An older version
  removes by the clock. After the clock has stepped back, that would take a rejection or a failure and
  leave the pass before it, which would count again. Its removal now passes over such a row and ends
  as before. The row goes with the ones before it.
- **Walkthrough and screenshot verdicts keep their order.** After the first write by this version,
  the store numbers verdicts from every version as they arrive and preserves the rejection a surviving
  pass must answer, even if an older version removes the picture or closes without checking that order.
- **Where the settings require a deployment, an item is closed as done or landed only by a version that
  asks for it.** The first command of this version that acts on an item marks the workspace, also when
  it is refused: `harness land --apply --work`, and each `harness work` command that starts, checks,
  hands in, closes, proves, waives or sends something, or changes a contract. What only looks leaves no
  mark. An older version's `harness work done` then ends with
  `error code=internal_error class=IntegrityError` and the item stays open. It writes last, so by then
  it has sent its ticket call and released the claims: the ticket can say Done while the item is open.
  Close the item with this version once the deployment is shown. A close it writes as unverified goes
  through, and so does everything else it does.

The rules are put in by the first write of this version, in the same step as the store's new columns.
After going back to an older version they stay, and it keeps working under them. To take them out,
run `harness work config --drop-store-rules` with this version before going back. The next write of this
version puts them in again.
