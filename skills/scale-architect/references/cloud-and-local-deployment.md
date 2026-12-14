# Verify the actual venue

Record environment, build, active versions, role, mode, effective settings,
topology and observation window. Check producer, consumer, storage and
returned business result independently. Compare local, test and deployed
observations side by side. Keep private identifiers local. Never list
secret values, inspect message contents or enumerate customer keys.

## Local and self-managed

Inspect selected compose profiles, enabled services, startup flags,
resource limits, volumes and the running process. Check whether a local
dispatcher polls or consumes CDC. A declared profile can be inactive.
Distinguish a local service from an application using a remote endpoint.
Match database version, planner, pool mode and cache policy. Establish
what is simulated, absent or sharing capacity with another task.

## Kubernetes and AWS

When authorized, pin context, cluster identity and namespace. Use bounded
read-only status and aggregate metrics. Compare desired and ready replicas,
actual image, restarts, CPU throttling, memory pressure, pending pods
and rollout surge. For [autoscaling](https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/)
choose a signal for the bottleneck. Account for startup, stabilization,
partition assignment and the database connection budget at maximum scale.

On AWS check [RDS metrics](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/rds-metrics.html),
CPU credits on burstable instances, storage, connections, replica age,
[logical replication](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/PostgreSQL.Concepts.General.FeatureSupport.LogicalReplication.html)
and slot retention. Check [managed cache metrics](https://docs.aws.amazon.com/AmazonElastiCache/latest/dg/CacheMetrics.Redis.html)
by role. Include network transfer, cross-zone cost and failover capacity.
Use equivalent signals on other providers.

## Large objects

Stream data with bounded buffers. Use scoped object references in events.
For [multipart upload](https://docs.aws.amazon.com/AmazonS3/latest/userguide/mpuoverview.html)
track parts, checksums, retries, byte ranges, cancellation and abandoned
uploads. Check completion before publishing the durable result. Do not
assume a multipart ETag is a whole-object checksum. Account for temporary
disk, expansion during extraction, lifecycle and retry egress.
