# Who owns the wait and retry?

First name the job, required delivery, ordering, progress, cancellation
and failure owner. Reuse an existing queue or scheduler if it already
meets the contract. An event log, a work queue and a durable workflow
can participate together. Give each effect one execution and retry owner.

## Temporal

Use a workflow for durable waits, decisions, timers, multi-step recovery
or compensation. Keep workflow logic deterministic. Put external effects
in [idempotent activities](https://docs.temporal.io/activities) keyed by
logical operation and step. Use a durable timer for a deadline, an update
when the caller needs acknowledgement, or a signal for asynchronous input.
Check late, duplicate and competing responses.

Pass references and checkpoints instead of full objects. Batch by range
and bytes. Define activity timeout, heartbeat, retry budget and cancellation
behavior. Bound event history with [Continue-As-New](https://docs.temporal.io/workflow-execution/continue-as-new)
where appropriate. Carry necessary state and finish active handlers before
the handoff. Test old histories on changed workers. Observe schedule-to-start
delay, execution time, backlog age, failures and [available worker slots](https://docs.temporal.io/develop/worker-performance)
along with downstream pressure.

## RabbitMQ

Use routed work queues when delivery and competing consumers solve a
specific need. Check publisher returns for unroutable work, publisher
confirms and [consumer acknowledgements](https://www.rabbitmq.com/docs/confirms)
separately. Acknowledge after the durable effect or accepted handoff.
Expect a crash before acknowledgement to redeliver. Test deduplication,
bounded retry, poison routing and safe replay.

Budget [prefetch](https://www.rabbitmq.com/docs/consumer-prefetch/) against
message bytes, consumers, processing time and memory. Inspect ready and
unacknowledged counts, redeliveries and oldest age. Increasing prefetch
can hide work in clients. Isolate long jobs so heavy traffic from one
group of callers cannot starve interactive work. Preserve fairness across replicas.
