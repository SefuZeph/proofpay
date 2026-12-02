// Shared helpers for the ProofPay pages. Every string from the server is escaped before it reaches the page:
// questionnaire answers and dispute statements are written by workers and are untrusted.
const $ = (s) => document.querySelector(s);
const $$ = (s) => [...document.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const kes = (n) => "KES " + Number(n || 0).toLocaleString("en-KE", {maximumFractionDigits: 0});
const time = (t) => new Date(t).toLocaleTimeString("en-GB", {hour: "2-digit", minute: "2-digit", second: "2-digit"});
const when = (t) => new Date(t).toLocaleString("en-GB", {day: "numeric", month: "short", hour: "2-digit", minute: "2-digit"});

const REASONS = {
  AMOUNT_ABOVE_AUTO_LIMIT: "Above the KES 1,000 automatic limit",
  AMOUNT_ABOVE_SENIOR_LIMIT: "Above KES 10,000, so a senior reviewer must approve",
  DAILY_LIMIT_EXCEEDED: "Would take this agent over KES 5,000 today",
  BUDGET_INSUFFICIENT: "The budget cannot cover it",
  LOW_CONFIDENCE: "Some criteria could not be confirmed with a cited source",
  LOCATION_MISMATCH: "GPS was recorded far from the shop",
  BENEFICIARY_CHANGED: "Payout number changed in the last 48 hours",
  REQUIREMENTS_CHANGED: "Requirements changed after assignment",
  UNUSUAL_FREQUENCY: "Unusually many submissions in the last hour",
  IMPLAUSIBLE_ANSWERS: "Questionnaire answers don't look like a real visit",
  SCREENING_UNAVAILABLE: "Screening was unavailable, so a person checks",
  DUPLICATE_EVIDENCE: "Photo was already used in another submission",
  SUSPICIOUS_SUBMISSION_TEXT: "Questionnaire text tries to instruct the system",
  WORKER_FLAGGED: "Agent is flagged by the risk team",
};
const REFUSALS = {
  REVIEWER_NOT_ALLOWED: "This reviewer can't approve at this level, or is inactive.",
  SAME_REVIEWER_AS_ORIGINAL: "The reviewer who rejected it can't decide the dispute.",
  INSUFFICIENT_APPROVAL_LEVEL: "This dispute needs a reviewer with a higher approval level.",
  APPROVAL_BINDING_MISMATCH: "The approval didn't match the payout's terms.",
  BUDGET_EXCEEDED: "The budget can't cover this payout.",
  UNKNOWN_ACTION: "That action isn't available here.",
};
const STEPS = {
  load_submission: "Submission received", screen_submission: "Text screened (Jev)",
  load_requirements: "Acceptance criteria retrieved", check_risk: "Risk signals checked",
  verify_evidence: "Each criterion checked", policy_decision: "Payout rules applied",
  request_correction: "Correction requested", payout_created: "Payout created", create_payout: "Payout recorded",
  record_decision: "Reviewer answered", payout_decided: "Decision recorded on the payout",
  payout_sent: "Sent to the payment provider", payout_unknown: "No answer from the provider",
  reconciled: "Checked with the provider", payout_confirmed: "Provider confirmed payment",
  payout_failed: "Provider rejected payment", reconcile_failed: "Provider unreachable",
  execute_payout: "Payment step finished", notify_worker: "Agent notified", handoff: "Handed to a person",
  load_case: "Dispute opened", prepare_brief: "Dispute brief prepared", record_dispute_decision: "Dispute reviewer answered",
};
const reason = (r) => r.startsWith("MISSING: ") ? "Missing: " + r.slice(9) : (REASONS[r] || r);

async function api(path, body) {
  const res = await fetch(path, body ? {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)} : {});
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
  return data;
}

function toast(text) {
  const t = $("#toast"); if (!t) return;
  t.textContent = text; t.classList.add("show");
  clearTimeout(toast.timer); toast.timer = setTimeout(() => t.classList.remove("show"), 6000);
}

// Status as staff see it. Agents see a gentler version (statusForAgent): internal controls are not revealed.
function statusOf(s) {
  const route = s.decision && s.decision.route;
  if (s.payout_status === "CONFIRMED") return ["Paid", "s-paid"];
  if (s.dispute_status === "OPEN") return ["Disputed", "s-fix"];
  if (s.payout_status === "PENDING_APPROVAL") return route === "HOLD" ? ["Held for investigation", "s-hold"] : ["Approval required", "s-wait"];
  if (s.payout_status === "SENT" || s.payout_status === "UNKNOWN") return ["Confirming with provider", "s-wait"];
  if (s.status === "NEEDS_CORRECTION") return ["Correction requested", "s-fix"];
  if (s.payout_status === "REJECTED") return [s.dispute_status === "UPHELD" ? "Rejected, dispute upheld" : "Rejected", "s-muted"];
  return ["In progress", "s-muted"];
}
function statusForAgent(s) {
  const [label, cls] = statusOf(s);
  if (label === "Held for investigation" || label === "Approval required") return ["Being reviewed", "s-wait"];
  return [label, cls];
}

function trailLine(e) {
  const d = e.detail || {};
  let what = "", cls = "";
  if (e.step === "policy_decision") what = `${d.route} (${d.approval_level})` + (d.reasons && d.reasons.length ? ": " + d.reasons.map(reason).join("; ") : "");
  else if (e.step === "record_decision" || e.step === "record_dispute_decision") {
    if (d.accepted === false) { what = "Refused: " + (REFUSALS[d.reason] || d.reason); cls = "refused"; }
    else what = (d.action || d.decision || "") + (d.note ? `: “${d.note}”` : "");
  }
  else if (e.step === "payout_confirmed") { what = `${d.provider_ref}, ${d.received_count} instruction received`; cls = "money"; }
  else if (e.step === "payout_sent") { what = `${kes(d.amount)} to ${d.beneficiary}`; cls = "money"; }
  else if (e.step === "payout_unknown") { what = d.error || ""; cls = "refused"; }
  else if (e.step === "reconciled") what = `Provider says: ${d.provider_status}`;
  else if (e.step === "load_requirements") what = (d.criteria || []).map((c) => `${c[0]} [${c[1] || "no source"}]`).join(", ");
  else if (e.step === "screen_submission") what = d.unavailable ? "unavailable" : `manipulation ${d.probability}, plausible ${d.plausible_probability}`;
  else if (e.step === "check_risk") what = [d.duplicate_photo && "duplicate photo", d.gps_distance_m != null && `GPS ${d.gps_distance_m} m from shop`, d.payout_phone_changed_recently && "payout number changed"].filter(Boolean).join(", ");
  else if (e.step === "payout_created" || e.step === "payout_decided") what = `${d.status}${d.purpose === "DISPUTE" ? " (after dispute)" : ""}`;
  else if (e.step === "prepare_brief") what = `suggests ${d.recommendation}`;
  else if (e.step === "handoff") what = d.reason || "";
  return `<li class="${cls}"><time>${time(e.created_at)}</time><b>${esc(STEPS[e.step] || e.step)}</b> <span class="who">${esc(e.actor)}</span>${what ? `<span class="what">${esc(what)}</span>` : ""}</li>`;
}

// One submission. audience "staff" shows everything; "agent" hides payout rules, risk signals and the internal record.
function detailHtml(d, audience = "staff") {
  const s = d.submission, crit = (d.report && d.report.criteria) || [], risk = (d.report && d.report.risk_signals) || {};
  const staff = audience === "staff";
  const riskItems = [
    risk.duplicate_photo && `Same photo as ${(risk.duplicate_of || []).join(", ")}`,
    risk.gps_distance_m != null && `GPS ${risk.gps_distance_m} m from the shop (limit ${s.radius_m} m)`,
    risk.payout_phone_changed_recently && "Payout number changed in the last 48 hours",
    risk.unusual_frequency && `${risk.submissions_last_hour} submissions in the last hour`,
  ].filter(Boolean);
  return `<section class="panel detail" aria-label="Submission detail">
    <div class="detail-head">
      ${d.photo_url ? `<img src="${esc(d.photo_url)}" alt="Shop photo for ${esc(s.shop_name)}">` : `<div class="noimg">No photo</div>`}
      <div><h3>${esc(s.title)}</h3>
        <div class="meta">${esc(s.worker)}, ${kes(s.amount)}, paid to ${esc(s.payout_phone)}</div>
        <div class="meta">${esc(s.submission_id)}</div></div>
    </div>
    ${staff && d.decision ? `<h4>Payout rules</h4><div>${esc(d.decision.route)} (${esc(d.decision.approval_level)})</div>
      ${d.decision.reasons.length ? `<ul class="reasons">${d.decision.reasons.map((r) => `<li>${esc(reason(r))}</li>`).join("")}</ul>` : `<div class="meta">No rule required a person.</div>`}` : ""}
    <h4>${staff ? "Acceptance criteria" : "What the contract asks for"}</h4>
    ${crit.length ? `<ul class="plain">${crit.map((c) => `<li><span><span class="${c.passed === true ? "ok" : c.passed === false ? "no" : "unk"}">${c.passed === true ? "✓" : c.passed === false ? "✗" : "?"}</span> ${esc(c.text)} <span class="meta">${esc(c.evidence)}</span></span>
      <span class="cite ${c.citation ? "" : "none"}">${esc(c.citation || "no source")}</span></li>`).join("")}</ul>` : `<div class="meta">Not checked yet.</div>`}
    ${staff && riskItems.length ? `<h4>Risk signals</h4><ul class="plain">${riskItems.map((r) => `<li>${esc(r)}</li>`).join("")}</ul>` : ""}
    ${d.payouts.map((p) => `<div class="callout ${p.status === "CONFIRMED" ? "" : p.status === "REJECTED" ? "warn" : "info"}">
      ${staff ? `Payout #${p.payout_id}${p.purpose === "DISPUTE" ? " (after dispute)" : ""}: ` : "Payment: "}${kes(p.amount)} ${esc(p.status.toLowerCase().replace("_", " "))}${staff && p.decided_by ? `, decided by ${esc(p.decided_by)}` : ""}.
      ${p.provider_ref ? (staff ? `Provider ${esc(p.provider_ref)} received <b>${p.provider_received}</b> instruction${p.provider_received === 1 ? "" : "s"}.` : `Sent to ${esc(p.beneficiary_phone)} (reference ${esc(p.provider_ref)}).`) : ""}</div>`).join("")}
    ${d.disputes.map((x) => `<div class="callout ${x.status === "UPHELD" ? "warn" : "info"}">Dispute #${x.dispute_id}: ${esc(x.status.toLowerCase())}${staff && x.decided_by ? ` by ${esc(x.decided_by)}` : ""}. ${staff ? "Agent wrote" : "You wrote"}: “${esc(x.reason)}”</div>`).join("")}
    ${staff ? `<h4>Record of every step</h4><ol class="trail">${d.audit.map(trailLine).join("")}</ol>` : ""}
  </section>`;
}

// What happened after an action, in one sentence for the person who acted.
function describe(r) {
  if (r.refused) return ["Refused. " + (REFUSALS[r.refused] || r.refused), false];
  if (r.paused) {
    if (r.waiting_for && r.waiting_for.brief) return ["Dispute opened, waiting for a second reviewer", true];
    const level = (r.waiting_for && r.waiting_for.approval_level) || r.approval_level;
    return [`Waiting for ${level === "SENIOR" ? "a senior reviewer" : "a reviewer"}`, true];
  }
  const o = {PAID: "Paid", CORRECTION_REQUESTED: "Correction requested", REJECTED: "Rejected", DISPUTE_UPHELD: "Dispute upheld",
             PAYMENT_UNRESOLVED: "Payment being confirmed", HANDED_OFF: "Handed to a person"}[r.outcome] || r.outcome;
  return [o + (r.message ? ". " + r.message : ""), r.outcome !== "HANDED_OFF"];
}

let busy = false;
async function act(btn, out, path, body, after) {
  busy = true; btn.disabled = true; const label = btn.textContent; btn.textContent = "Working…";
  try {
    const r = await api(path, body);
    const [text, good] = describe(r);
    if (out) { out.textContent = text; out.className = "result " + (good ? "good" : "bad"); }
    toast(`${r.submission_id}: ${text}`);
    if (after) setTimeout(() => after(r), 300);
    return r;
  } catch (e) {
    if (out) { out.textContent = e.message; out.className = "result bad"; }
    toast(e.message);
  } finally { busy = false; btn.disabled = false; btn.textContent = label; }
}

// "Sign in as": kept in the address (?as=...), so a page can be bookmarked or shared per person.
function identityFromUrl() { return new URLSearchParams(location.search).get("as"); }
function setIdentityInUrl(id) {
  const u = new URL(location.href); u.searchParams.set("as", id); history.replaceState(null, "", u);
}
