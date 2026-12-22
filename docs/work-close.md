# What a close is worth

`harness work done` and `harness work land` print one of three states.

| State | It means |
| --- | --- |
| `CERTIFIED` | The close decision passed, every required criterion rests on machine evidence, and an independent judge passed the item's files on that exact tree. Where a deployment is required, it was shown. |
| `VERIFIED, not certified: <reason>` | The close decision passed and a part of that is missing. Each missing part is one line with the command that supplies it. |
| `CLOSED-UNVERIFIED` | The decision did not pass and the item was closed anyway with `--unverified-close --reason ...`. |

A flag such as `--require-walkthrough` or `--require-evaluator` decides only whether a missing part
stops the close. It never makes a part hold.

## Which tree and which commit a close is about

A close judges one tree for every repository the item touches.

- `harness work done` judges each of them as it lies in the checkout: its checked-out commit and
  every uncommitted file.
- `harness work land --sha <commit>` judges that commit's tree in the repository of the item that
  has the commit, and reads nothing from that checkout. Every other repository the item touches is
  judged as it lies. A commit that no repository of the item has is refused. So is one that several
  have while none has it checked out, because nothing says which was meant.

Where a deployment has to be shown (a walkthrough is required by a flag or by the settings), it is
the deployment of the commit that names each of those trees: the landed commit, or the commit
checked out in a repository with nothing uncommitted. A repository with uncommitted changes has a
tree and no commit, so nothing deployed can be shown to run it. The close says which repository
that is: commit the changes, then close with `harness work land --sha <commit>`. Where no
walkthrough is required, a walkthrough still proves its criterion on the tree it was made on and no
deployment is looked for.

## Who is independent of an item

There are two levels, and every check uses the same one read of the item to decide them.

- **No hand in the item.** None of a thread's IDs is recorded for anyone who acted on the item: its
  owner, whoever wrote a contract for it, verified it, recorded proof for it or handed it in. Only
  such a thread can waive a criterion or approve a weaker contract.
- **An independent judge of the item.** No hand in it, and its model family is known and is not the
  family of the item's owner, of whoever handed it in, or of the author of the walkthrough or
  screenshots being judged. Only the pass of such a judge clears a rejection for the item or counts as
  its evaluation. Writing a contract or verifying bars a thread by its IDs and not by its family.

A pass is recorded for a tree, not for an item, so one pass can count for one item and not for
another on the same tree. A reviewer on another thread of the owner's own model family is not an
independent judge of that owner's item.

`harness consult <paths>` asks the same question before it sends a code review out. From a thread
with an open item, or with `--work-id`, the review goes to a reviewer of a model family outside every
family that produced the item, so that its pass can count. Where the workspace allows no such
reviewer, where a producer's family is unknown, or where `--prefer-provider` names a reviewer of a
producer's family, the review is still sent, and the command says that it will not count as the
item's evaluation and why. `--json` carries the same under `item_evaluation`.

An owner that gave an item up is still one of its parties. When another thread takes an item over
(`harness work start --ticket KEY`), the earlier owner's IDs and its model family stay barred beside
the new owner's. An item started by a thread of one family and taken over by a thread of a second
can be certified only by a third, so start an item from the thread that will do the work.

## When a family cannot be known

A host that offers the models of more than one vendor says nothing about the family unless the model
was recorded or the host still has the run. When that is so for the item's owner or for whoever
handed it in, nobody can be shown to be an independent judge of the item: no pass clears a rejection
for it and none evaluates it. The line says which producer is unknown and what can be done. A
rejection stands until the tree changes. The item can still close as verified. To have the work
certified, start a fresh item from a thread whose model is recorded. Asking for another review does
not help and is not suggested.

## Items made before producers were recorded

An item made by a build that did not record producers is judged by what its store says: its owner
and the host named on the item, and its contract authors. Where that host belongs to one vendor the
family is known and the item is judged like any other. When another thread takes such an item
over, its stored owner is first written down as a producer, so the earlier owner stays barred.

- A walkthrough of such an item still proves its criterion. A pass it was given before a reviewer's
  identity was recorded is nobody's evaluation, so the item closes as verified.
- To certify it where a walkthrough is required, capture a new walkthrough and ask for its
  evaluation: `harness ui walkthrough --url <url> --flow <flow.json>`, then
  `harness consult --mode evaluate --walkthrough-receipt <its id>`. Elsewhere, ask for a code review
  of its files: `harness consult <paths>`.

**Two stated limits.**

1. That older build recorded no actor when an item was handed in, and it let another thread hand an
   item in only under an explicit flag. A hand-in made before the upgrade is therefore read as the
   owner's. This applies to items handed in before the upgrade and to nothing else: a hand-in on the
   current build records who made it and gets the full rule.
2. That older build did not record who made a verification receipt, a walkthrough or a screenshot.
   When such evidence is used as proof for an item on the current build, the item gets a producer
   record that carries no ID. That record bars nobody, because there is no ID in it to compare. It
   is still written, so the item's history shows that evidence of unrecorded authorship was used.
   Evidence made on the current build names its author, and that author is barred under every ID.
