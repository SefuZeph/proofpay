"""Run the evals.

    uv run python -m proofpay.evals.run_evals --local       run every case here and print a table (no Langfuse)
    uv run python -m proofpay.evals.run_evals               upsert the golden datasets in Langfuse and run experiments
    uv run python -m proofpay.evals.run_evals --only rag    just one dataset (agent | rag)

Agent cases reset the database before each case, so they run one at a time (max_concurrency=1), as in the course.
"""
import argparse
import asyncio
from types import SimpleNamespace

from proofpay.config import get_langfuse
from proofpay.db import reset_data
from proofpay.evals.cases import AGENT_CASES, RAG_CASES
from proofpay.evals.harness import AGENT_EVALUATORS, RAG_EVALUATORS, run_agent_case, run_rag_case

AGENT_DATASET, RAG_DATASET = "proofpay-agent-golden", "proofpay-rag-golden"


def _rag_items():
    return [{"id": c["id"], "input": {"question": c["question"]},
             "expected": {"expected_citation": c["expected_citation"], "should_abstain": c["should_abstain"]},
             "category": "rag"} for c in RAG_CASES]


def _agent_items():
    return [{"id": c["id"], "input": c["input"], "expected": c["expected"], "category": c["category"]}
            for c in AGENT_CASES]


# --------------------------------------------------------------------------------------------------
# Local mode: same task and evaluators, results printed as a table
# --------------------------------------------------------------------------------------------------
async def _run_local(items, task, evaluators) -> tuple[int, int]:
    passed = total = 0
    for it in items:
        item = SimpleNamespace(input=it["input"], expected_output=it["expected"])
        output = task(item=item)
        if asyncio.iscoroutine(output):
            output = await output
        evals = [e(input=it["input"], output=output, expected_output=it["expected"]) for e in evaluators]
        failed = [e for e in evals if not e.value]
        passed += not failed
        total += 1
        marks = " ".join(f"{'✓' if e.value else '✗'}{e.name}" for e in evals)
        print(f"  {'PASS' if not failed else 'FAIL'}  {it['id']:28} {marks}")
        for e in failed:
            print(f"        {e.name}: {e.comment}")
    return passed, total


async def run_local(only: str | None):
    results = []
    if only in (None, "agent"):
        print("\nAgent workflow cases")
        results.append(await _run_local(_agent_items(), run_agent_case, AGENT_EVALUATORS))
    if only in (None, "rag"):
        print("\nRAG cases")
        results.append(await _run_local(_rag_items(), run_rag_case, RAG_EVALUATORS))
    reset_data()
    print(f"\n{sum(p for p, _ in results)}/{sum(t for _, t in results)} cases passed every evaluator "
          f"(demo data reset)")


# --------------------------------------------------------------------------------------------------
# Langfuse mode: golden datasets + experiments, viewable and comparable in the Langfuse UI
# --------------------------------------------------------------------------------------------------
def upsert_dataset(langfuse, name: str, description: str, items: list[dict]):
    try:
        langfuse.create_dataset(name=name, description=description)
    except Exception:
        pass                                                   # it already exists
    for it in items:                                           # a fixed id makes this an upsert
        langfuse.create_dataset_item(dataset_name=name, id=f"{name}-{it['id']}", input=it["input"],
                                     expected_output=it["expected"], metadata={"category": it["category"]})


def run_langfuse(only: str | None, label: str):
    langfuse = get_langfuse()[0]
    if only in (None, "agent"):
        upsert_dataset(langfuse, AGENT_DATASET, "ProofPay workflow scenarios with expected routes and money results",
                       _agent_items())
        result = langfuse.get_dataset(AGENT_DATASET).run_experiment(
            name=f"workflow-{label}", description="Routes, approvals, outcomes and exactly-once payment",
            task=run_agent_case, evaluators=AGENT_EVALUATORS, max_concurrency=1)
        print(result.format(include_item_results=True))
    if only in (None, "rag"):
        upsert_dataset(langfuse, RAG_DATASET, "Policy questions with the passage that must be retrieved",
                       _rag_items())
        result = langfuse.get_dataset(RAG_DATASET).run_experiment(
            name=f"rag-{label}", description="Retrieval hit, abstention and filtering",
            task=run_rag_case, evaluators=RAG_EVALUATORS, max_concurrency=1)
        print(result.format(include_item_results=True))
    reset_data()
    langfuse.flush()


def main():
    parser = argparse.ArgumentParser(prog="proofpay.evals.run_evals")
    parser.add_argument("--local", action="store_true", help="run without Langfuse and print a table")
    parser.add_argument("--only", choices=["agent", "rag"])
    parser.add_argument("--label", default="baseline", help="experiment name suffix, e.g. a prompt or model change")
    args = parser.parse_args()
    if args.local:
        asyncio.run(run_local(args.only))
    else:
        run_langfuse(args.only, args.label)


if __name__ == "__main__":
    main()
