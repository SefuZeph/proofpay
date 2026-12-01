"""Deterministic evidence and risk checks. Plain Python, instant, no model.

The verification agent (Step 9) adds judgement and citations on top of these, but these always run:
a model can be wrong or manipulated, a sha256 or a distance cannot.
"""
import hashlib
import math
import re
import shutil
from pathlib import Path

from proofpay.config import EVIDENCE_DIR
from proofpay.db import db

QUESTION_IDS = ["shop_type", "stocks_brand_x", "weekly_restock", "top_category", "has_mpesa_till", "open_hours"]
PHONE_RE = re.compile(r"^(\+2547\d{8}|07\d{8})$")
FREQUENCY_WINDOW_MIN = 60          # look-back window for "unusual payment frequency"
FREQUENCY_LIMIT = 8                # this many submissions in the window is unusual
PHONE_CHANGE_HOURS = 48            # a payout number changed this recently needs a beneficiary check


# --------------------------------------------------------------------------------------------------
# Evidence files
# --------------------------------------------------------------------------------------------------
def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def store_photo(submission_id: str, source: Path) -> tuple[str, str]:
    """Copy the uploaded photo into evidence/<submission_id>/ and return (relative path, sha256)."""
    target_dir = EVIDENCE_DIR / submission_id
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"photo{source.suffix.lower()}"
    shutil.copyfile(source, target)
    return str(target.relative_to(EVIDENCE_DIR)), sha256_file(target)


# --------------------------------------------------------------------------------------------------
# Acceptance criteria (deterministic part)
# --------------------------------------------------------------------------------------------------
def check_criteria(submission: dict, criteria: list[dict]) -> list[dict]:
    """Evaluate each criterion that code can check. Returns one result per criterion, with its citation."""
    q = submission.get("questionnaire") or {}
    answered = [k for k in QUESTION_IDS if str(q.get(k, "")).strip()]
    photo_ok = bool(submission.get("photo_path")) and (EVIDENCE_DIR / submission["photo_path"]).exists()
    contact_ok = bool((submission.get("contact_name") or "").strip()) and bool(
        PHONE_RE.match((submission.get("contact_phone") or "").replace(" ", "")))
    gps_ok = submission.get("gps_lat") is not None and submission.get("gps_lng") is not None

    checks = {
        "questionnaire": (len(answered) == len(QUESTION_IDS), f"{len(answered)}/{len(QUESTION_IDS)} questions answered"),
        "photo": (photo_ok, "photo stored" if photo_ok else "no shop photograph"),
        "contact": (contact_ok, "owner name and valid phone" if contact_ok else "owner name or phone missing/invalid"),
        "gps": (gps_ok, "GPS recorded" if gps_ok else "no GPS coordinates"),
    }
    results = []
    for c in criteria:
        # A criterion code cannot check is neither passed nor failed: passed=None sends it to a person.
        passed, evidence = checks.get(c["id"], (None, "no automatic check: a reviewer must confirm this"))
        results.append({"id": c["id"], "text": c["text"], "passed": passed, "evidence": evidence,
                        "citation": c.get("citation")})
    return results


def confidence_from(results: list[dict]) -> float:
    """Confidence derived from the results, not from a model's own score: the share of criteria that
    passed AND carry a citation. Missing citations lower it, which sends the case to a human."""
    if not results:
        return 0.0
    return round(sum(1 for r in results if r["passed"] is True and r.get("citation")) / len(results), 2)


# --------------------------------------------------------------------------------------------------
# Risk signals
# --------------------------------------------------------------------------------------------------
def distance_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance in metres (haversine)."""
    r = 6_371_000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def risk_signals(submission: dict, task: dict, worker: dict) -> dict:
    """Every risk signal for one submission, read from the database. No model involved."""
    with db() as conn:
        duplicates = conn.execute(
            """SELECT submission_id, worker_id, task_id FROM submissions
               WHERE photo_sha256 = %s AND submission_id <> %s""",
            (submission.get("photo_sha256"), submission["submission_id"]),
        ).fetchall() if submission.get("photo_sha256") else []
        recent = conn.execute(
            """SELECT COUNT(*) AS n FROM submissions
               WHERE worker_id = %s AND submitted_at > NOW() - make_interval(mins => %s)""",
            (worker["worker_id"], FREQUENCY_WINDOW_MIN),
        ).fetchone()["n"]
        phone_changed = conn.execute(
            "SELECT payout_phone_changed_at > NOW() - make_interval(hours => %s) AS recent FROM workers WHERE worker_id = %s",
            (PHONE_CHANGE_HOURS, worker["worker_id"]),
        ).fetchone()["recent"]

    gps = None
    if submission.get("gps_lat") is not None:
        gps = round(distance_m(float(submission["gps_lat"]), float(submission["gps_lng"]),
                               float(task["shop_lat"]), float(task["shop_lng"])))
    return {
        "duplicate_photo": bool(duplicates),
        "duplicate_of": [d["submission_id"] for d in duplicates],
        "gps_distance_m": gps,
        "gps_outside_radius": gps is not None and gps > task["radius_m"],
        "submissions_last_hour": recent,
        "unusual_frequency": recent >= FREQUENCY_LIMIT,
        "payout_phone_changed_recently": bool(phone_changed),
        "requirements_changed": bool(task.get("requirements_changed_at")),
        "worker_flagged": bool(worker.get("fraud_flag")),
    }
