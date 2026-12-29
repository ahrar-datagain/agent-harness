from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from workload_analysis import count, emit, label, load, num, obj, require


def calculate(budget: dict[str, Any], inputs: dict[str, Any]) -> dict[str, Any]:
    obj(budget, "target_per_s drain_seconds connections reserve resources")
    obj(inputs, "pools resources workers backlog cost")
    target = num(budget["target_per_s"], positive=True)
    deadline = num(budget["drain_seconds"], positive=True)
    connections = count(budget["connections"])
    reserve = count(budget["reserve"])
    require(reserve < connections or reserve == connections == 0)
    failed, gaps = [], []
    pools = {}
    for kind, p in obj(inputs["pools"]).items():
        obj(p, "replicas overlap processes size overflow")
        pools[label(kind)] = (
            (count(p["replicas"], True) + count(p["overlap"]))
            * count(p["processes"], True)
            * (count(p["size"]) + count(p["overflow"]))
        )
        require(pools[kind] > 0)
    if not pools and connections != 0:
        gaps.append("pools_unmeasured")
    used = sum(pools.values())
    if used + reserve > connections:
        failed.append("connections_over_budget")
    limits = obj(budget["resources"])
    samples = obj(inputs["resources"])
    require(not samples.keys() - limits.keys())
    if not limits:
        gaps.append("resources_unbudgeted")
    rates, remaining = {}, {}
    for k, item in limits.items():
        label(k)
        require(k not in {"worker_slots", "hottest_partition"})
        obj(item, "available reserve")
        capacity = num(item["available"], positive=True) - num(item["reserve"])
        require(capacity > 0)
        if k not in samples:
            gaps.append(k + "_unmeasured")
            continue
        v = obj(samples[k], "fixed per_op")
        room = capacity - num(v["fixed"])
        demand = num(v["per_op"], positive=True)
        remaining[k] = room - target * demand
        rates[k] = max(0, room) / demand
    worker = inputs["workers"]
    if worker is not None:
        obj(worker, "count per_s partitions hottest_share")
        n = count(worker["count"], True)
        speed = num(worker["per_s"], positive=True)
        if worker["partitions"] is not None:
            partitions = count(worker["partitions"], True)
            n = min(n, partitions)
            if worker["hottest_share"] is None:
                gaps.append("partition_skew_unmeasured")
            else:
                share = num(worker["hottest_share"], positive=True)
                require(1 / partitions <= share <= 1)
                rates["hottest_partition"] = speed / share
        else:
            require(worker["hottest_share"] is None)
        rates["worker_slots"] = n * speed
    bottleneck = min(rates, key=rates.__getitem__) if rates else None
    throughput = rates[bottleneck] if bottleneck else None
    backlog = count(inputs["backlog"])
    drain = None
    if throughput is not None:
        if throughput < target:
            failed.append("below_target")
        if backlog:
            if throughput <= target:
                failed.append("backlog_cannot_drain")
            else:
                drain = backlog / (throughput - target)
                if drain > deadline:
                    failed.append("drain_over_budget")
        else:
            drain = 0
    cost = inputs["cost"]
    per_completion = None
    if cost is not None:
        obj(cost, "amount completed")
        per_completion = num(cost["amount"]) / count(cost["completed"], True)
    return dict(
        connections_by_pool=pools,
        spare_connections=connections - reserve - used,
        remaining_at_target=remaining,
        ceilings_per_s=rates,
        limiting_stage=bottleneck,
        estimated_per_s=throughput,
        estimated_drain_s=drain,
        cost_per_completed=per_completion,
        failed=failed,
        gaps=gaps,
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(
        description="Calculate peak connection use, sustainable rates and catch-up time from supplied measurements."
    )
    cli.add_argument("--policy", type=Path, required=True)
    args = cli.parse_args()
    raise SystemExit(
        emit(
            lambda: calculate(
                load(args.policy.read_bytes())["capacity"],
                load(sys.stdin.buffer.read())["capacity"],
            )
        )
    )
