"""The payout rules. Plain Python: facts in, a decision out. No database, no model, no network.

This is the line the whole design rests on: agents RECOMMEND (they produce the facts), this module DECIDES.
Nothing an agent writes can change an amount or skip a rule here, and every rule can be tested instantly.
"""
from dataclasses import dataclass, field

LEVELS = ("AUTO", "REVIEWER", "SENIOR")          # in increasing order of authority


@dataclass(frozen=True)
class Policy:
    """One row of payment_policies. Approvals are bound to `version`."""
    version: str
    auto_limit: float
    senior_limit: float
    daily_limit: float
    min_confidence: float


@dataclass
class Facts:
    """Everything the rules look at. Built by the workflow from the database and the agents' reports."""
    amount: float                        # from the task, never from the submission
    paid_today: float                    # this worker's live payouts today, excluding this one
    budget_available: float              # total - reserved - spent
    failed_criteria: list[str]           # acceptance criteria the verification agent marked as not met
    confidence: float                    # derived from the criteria results, not the model's own score
    duplicate_photo: bool = False
    suspicious_text: bool = False        # Jev: the questionnaire tries to manipulate the system
    worker_flagged: bool = False
    gps_outside_radius: bool = False
    payout_phone_changed_recently: bool = False
    requirements_changed: bool = False
    unusual_frequency: bool = False
    answers_implausible: bool = False    # Jev: the answers don't fit a real visit to this shop
    screening_unavailable: bool = False  # Jev could not be reached: fail safe to a person


@dataclass
class Decision:
    route: str                           # PAY | REVIEW | HOLD | CORRECT
    approval_level: str                  # AUTO | REVIEWER | SENIOR
    reasons: list[str] = field(default_factory=list)


def decide(facts: Facts, policy: Policy) -> Decision:
    """Pick the route for one submission. Rules are checked in order of severity."""
    if facts.amount <= 0:
        raise ValueError("amount must be positive")

    # 1. Signs of fraud: hold the submission for a senior investigation, whatever else is true.
    fraud = [reason for flag, reason in [
        (facts.duplicate_photo, "DUPLICATE_EVIDENCE"),
        (facts.suspicious_text, "SUSPICIOUS_SUBMISSION_TEXT"),
        (facts.worker_flagged, "WORKER_FLAGGED"),
    ] if flag]
    if fraud:
        return Decision("HOLD", "SENIOR", fraud)

    # 2. Incomplete work: send it back to the worker with the missing items. Nothing is paid or reserved.
    if facts.failed_criteria:
        return Decision("CORRECT", "AUTO", [f"MISSING: {c}" for c in facts.failed_criteria])

    # 3. Complete work: start at AUTO and escalate for every rule that applies. The highest level wins.
    level, reasons = "AUTO", []

    def escalate(to: str, reason: str):
        nonlocal level
        reasons.append(reason)
        if LEVELS.index(to) > LEVELS.index(level):
            level = to

    if facts.amount > policy.senior_limit:
        escalate("SENIOR", "AMOUNT_ABOVE_SENIOR_LIMIT")
    elif facts.amount > policy.auto_limit:
        escalate("REVIEWER", "AMOUNT_ABOVE_AUTO_LIMIT")
    if facts.paid_today + facts.amount > policy.daily_limit:
        escalate("REVIEWER", "DAILY_LIMIT_EXCEEDED")          # also stops splitting one big job into small ones
    if facts.amount > facts.budget_available:
        escalate("SENIOR", "BUDGET_INSUFFICIENT")
    if facts.confidence < policy.min_confidence:
        escalate("REVIEWER", "LOW_CONFIDENCE")
    if facts.gps_outside_radius:
        escalate("REVIEWER", "LOCATION_MISMATCH")
    if facts.payout_phone_changed_recently:
        escalate("REVIEWER", "BENEFICIARY_CHANGED")
    if facts.requirements_changed:
        escalate("REVIEWER", "REQUIREMENTS_CHANGED")
    if facts.unusual_frequency:
        escalate("SENIOR", "UNUSUAL_FREQUENCY")
    if facts.answers_implausible:
        escalate("REVIEWER", "IMPLAUSIBLE_ANSWERS")
    if facts.screening_unavailable:
        escalate("REVIEWER", "SCREENING_UNAVAILABLE")

    return Decision("PAY" if level == "AUTO" else "REVIEW", level, reasons)


def can_approve(reviewer_role: str, approval_level: str) -> bool:
    """A SENIOR may approve anything; a REVIEWER only REVIEWER-level payouts."""
    if approval_level == "SENIOR":
        return reviewer_role == "SENIOR"
    return reviewer_role in ("REVIEWER", "SENIOR")


if __name__ == "__main__":
    # The illustrative decisions from the brief, checked in a fraction of a second.
    policy = Policy("disb-v1", auto_limit=1000, senior_limit=10000, daily_limit=5000, min_confidence=0.9)
    clean = dict(paid_today=0, budget_available=190000, failed_criteria=[], confidence=1.0)
    cases = [
        ("KES 500, complete, low risk", Facts(amount=500, **clean), "PAY", "AUTO"),
        ("KES 1,500 (auto limit 1,000)", Facts(amount=1500, **clean), "REVIEW", "REVIEWER"),
        ("KES 15,000 high value", Facts(amount=15000, **clean), "REVIEW", "SENIOR"),
        ("KES 500, KES 4,800 paid today", Facts(amount=500, **{**clean, "paid_today": 4800}), "REVIEW", "REVIEWER"),
        ("KES 500, duplicated evidence", Facts(amount=500, **clean, duplicate_photo=True), "HOLD", "SENIOR"),
        ("KES 750, incomplete evidence", Facts(amount=750, **{**clean, "failed_criteria": ["shop photograph"]}), "CORRECT", "AUTO"),
        ("Confidence 0.8 (below 0.9)", Facts(amount=500, **{**clean, "confidence": 0.8}), "REVIEW", "REVIEWER"),
        ("Payout phone changed", Facts(amount=500, **clean, payout_phone_changed_recently=True), "REVIEW", "REVIEWER"),
        ("Budget too small", Facts(amount=500, **{**clean, "budget_available": 200}), "REVIEW", "SENIOR"),
        ("Manipulative questionnaire text", Facts(amount=500, **clean, suspicious_text=True), "HOLD", "SENIOR"),
        ("Implausible answers", Facts(amount=500, **clean, answers_implausible=True), "REVIEW", "REVIEWER"),
        ("Screening service down", Facts(amount=500, **clean, screening_unavailable=True), "REVIEW", "REVIEWER"),
    ]
    failures = 0
    for name, facts, route, level in cases:
        d = decide(facts, policy)
        passed = (d.route, d.approval_level) == (route, level)
        failures += not passed
        print(f"  {'PASS' if passed else 'FAIL'}  {name:32} -> {d.route:7} {d.approval_level:8} {d.reasons}")
    assert can_approve("SENIOR", "SENIOR") and can_approve("SENIOR", "REVIEWER")
    assert can_approve("REVIEWER", "REVIEWER") and not can_approve("REVIEWER", "SENIOR")
    print(f"\n{len(cases) - failures}/{len(cases)} policy cases passed")
