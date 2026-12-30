"""Architecture agent: picks approved modules via RAG under environment and cost constraints."""
from __future__ import annotations

from ..catalog import Corpus
from ..config import S3_USD_PER_GB, S3_USD_PER_GB_OTHER
from ..models import ResourceSpec

QUERIES = {
    "network": "network vpc private subnet low cost lab",
    "storage": "object storage bucket encrypted private low cost",
}


class SelectionError(RuntimeError):
    pass


def _cost(m: dict, spec: ResourceSpec) -> tuple[float, str]:
    """Storage cost follows the requested size and region. Other modules have a fixed price."""
    if "storage" not in m["needs"]:
        return m["monthly_cost_usd"], m["assumptions"]
    gb, price = spec.request.storage_gb, S3_USD_PER_GB.get(spec.request.region, S3_USD_PER_GB_OTHER)
    return round(gb * price, 2), f"{gb} GB x ${price} per GB-month in {spec.request.region}. Requests and transfer not included."


def run(spec: ResourceSpec, corpus: Corpus) -> dict:
    selected, rejected, total = [], [], 0.0
    budget = spec.request.budget_usd_month
    env = spec.request.environment
    for need in spec.needs:
        hits = [h for h in corpus.search(QUERIES[need], kind="module", k=10) if need in h["doc"]["needs"]]
        chosen = too_costly = None
        for h in hits:
            m = h["doc"]
            usd, _ = _cost(m, spec)
            reason = None
            if not m["approved"]:
                reason = "module is not approved"
            elif env not in m["allowed_environments"]:
                reason = f"not allowed in environment '{env}'"
            elif total + usd > budget:
                reason, too_costly = f"cost ${usd:.2f}/mo exceeds remaining budget", usd
            if reason:
                rejected.append({"module_id": m["id"], "need": need, "reason": reason})
            elif chosen is None:
                chosen = h
        if chosen is None:
            if env == "prod":
                raise SelectionError("Production is not allowed in this lab. Choose sandbox or dev.")
            if too_costly is not None:
                raise SelectionError(f"The estimated cost is ${total + too_costly:.2f} a month, but the budget is ${budget:.2f}. "
                                     "Lower the storage size or raise the budget.")
            raise SelectionError(f"no approved module satisfies need '{need}' in '{env}' within budget")
        m = chosen["doc"]
        usd, why = _cost(m, spec)
        total += usd
        selected.append({"need": need, "module_id": m["id"], "source": m["source"], "score": chosen["score"],
                         "monthly_cost_usd": usd, "assumptions": why})
    return {"selected": selected, "rejected": rejected, "est_monthly_cost_usd": round(total, 2),
            "cost_basis": "list-price assumptions per module (see catalog/corpus.json)"}
