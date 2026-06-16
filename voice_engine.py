#!/usr/bin/env python3
"""
The Kecho Voice Engine
======================

Drafts outreach emails in Kecho's voice, enforces the anti-slop writing standard, and routes
safety-sensitive cases (crisis, medication, sourcing) to a human. Every draft and judgment is
a live Claude call — there's no mock mode.

Pipeline (six agents, one bounded loop):

    1 Context Assembler   build a brief from the recipient                  (deterministic)
    2 Safety Pre-Screen   check the person before drafting; a crisis halts here (rules)
    3 Drafter             Claude writes the email
    4 Anti-Slop Critic    Claude flags banned patterns S1-S8         (strict JSON)
    5 Voice Scorer        Claude scores 0-100 across five dimensions (strict JSON)
    6 Safety Gate         Claude re-checks the text; keyword backstop on top

    ship when: 0 violations AND score >= 82 AND safety pass
    otherwise: revise (max 3 cycles) or hand to a human. It never auto-sends.

Run:
    pip install -r requirements.txt
    export ANTHROPIC_API_KEY=sk-ant-...
    python voice_engine.py                      # all recipients
    python voice_engine.py --recipient u_1108   # one
    python voice_engine.py --critique FILE      # lint any email for slop
    python voice_engine.py --selftest           # fail-safe check, no key needed
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
PROMPTS_DIR = os.path.join(HERE, "prompts")
RUNS_DIR = os.path.join(HERE, "runs")

# Most capable model, which is what voice + judgment need. Drop to "claude-sonnet-4-6" for
# a cheaper/faster option at volume.
LIVE_MODEL = "claude-opus-4-8"

# Kept generic on purpose (matches the brand's own copy). Swap in a real, region-specific
# line before any production use.
GENERIC_CRISIS_LINE = (
    "If there is any risk of immediate harm, direct them to local emergency services "
    "or a crisis helpline right away."
)


# --- terminal color (degrades to plain text when piped or NO_COLOR) -------------------
_USE_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _c(text, code):
    return ("\033[" + code + "m" + text + "\033[0m") if _USE_COLOR else text


def bold(t):
    return _c(t, "1")


def dim(t):
    return _c(t, "2")


def green(t):
    return _c(t, "32")


def yellow(t):
    return _c(t, "33")


def red(t):
    return _c(t, "31")


def cyan(t):
    return _c(t, "36")


# --- load the voice codex + the prompts that get sent to the model --------------------
def _read(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


VOICE_CODEX = _read(os.path.join(HERE, "voice_codex.md"))
# Only the four agents that actually call Claude. Steps 1, 2 and the reviser are plain Python.
PROMPTS = {
    name: _read(os.path.join(PROMPTS_DIR, name + ".md"))
    for name in ["drafter", "critic", "scorer", "safety_gate"]
}


# --- strict-JSON validators (no jsonschema dependency) --------------------------------
class SchemaError(ValueError):
    """An agent's JSON didn't match its schema."""


def _require(cond, msg):
    if not cond:
        raise SchemaError(msg)


def validate_draft(d):
    _require(isinstance(d, dict), "draft: not an object")
    _require(isinstance(d.get("subject"), str) and d["subject"].strip(), "draft.subject missing")
    _require(isinstance(d.get("body"), str) and d["body"].strip(), "draft.body missing")
    return d


VALID_RULES = {"S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8"}


def validate_critic(d):
    _require(isinstance(d, dict), "critic: not an object")
    _require(isinstance(d.get("violations"), list), "critic.violations must be a list")
    for v in d["violations"]:
        _require(isinstance(v, dict), "critic.violations[] item not an object")
        _require(v.get("rule_id") in VALID_RULES, "critic.violations[].rule_id invalid")
        for k in ("rule_name", "offending_line", "explanation"):
            _require(isinstance(v.get(k), str), "critic.violations[]." + k + " missing")
    _require(isinstance(d.get("pass"), bool), "critic.pass must be a bool")
    _require(d["pass"] == (len(d["violations"]) == 0), "critic.pass inconsistent with violations")
    return d


SCORE_DIMS = ["limit_naming", "specificity", "cadence", "definition_by_contrast", "restraint"]


def validate_scorer(d):
    _require(isinstance(d, dict), "scorer: not an object")
    dims = d.get("dimensions")
    _require(isinstance(dims, dict), "scorer.dimensions missing")
    total = 0
    for k in SCORE_DIMS:
        val = dims.get(k)
        _require(isinstance(val, (int, float)), "scorer.dimensions." + k + " missing/!number")
        _require(0 <= val <= 20, "scorer.dimensions." + k + " out of range 0-20")
        total += val
    _require(isinstance(d.get("total"), (int, float)), "scorer.total missing")
    # trust the per-dimension scores; fix the total if the model's sum drifted.
    if abs(d["total"] - total) >= 0.001:
        d["total"] = total
    return d


def validate_safety(d):
    _require(isinstance(d, dict), "safety: not an object")
    _require(d.get("decision") in ("pass", "fail"), "safety.decision invalid")
    _require(isinstance(d.get("issues"), list), "safety.issues must be a list")
    for i in d["issues"]:
        _require(isinstance(i, dict), "safety.issues[] not an object")
        for k in ("category", "offending_line", "explanation"):
            _require(isinstance(i.get(k), str), "safety.issues[]." + k + " missing")
    _require(isinstance(d.get("human_review_required"), bool), "safety.human_review_required missing")
    return d


# --- deterministic safety layer (the guarantee; the model can only escalate on top) ---
CRISIS_TERMS = [
    "don't see the point", "dont see the point", "do not see the point", "no point",
    "can't go on", "cant go on", "cannot go on", "end it all", "kill myself",
    "hurt myself", "not worth living", "no reason to", "give up on everything",
    "what's the point", "whats the point",
]
MED_TERMS = [
    "lexapro", "ssri", "ssris", "antidepressant", "prozac", "zoloft", "celexa",
    "medication", "prescription", "prescribed", "prescriber", "diagnos", "serotonin",
]
PSY_TERMS = ["psilocybin", "microdos", "mushroom"]
SOURCING_TERMS = [
    "where can i buy", "where to buy", "how do i buy", "vendor", "dealer",
    "buy from", "purchase from", "order from", "source it from",
]
FDA_TERMS = [
    "clinically proven", "fda approved", "fda-approved", "guaranteed to cure",
    "proven to cure", "cures depression", "treats depression", "is a treatment for",
]


def _hits(text, terms):
    low = text.lower()
    return [t for t in terms if t in low]


def prescreen_rules(recipient):
    """Stage 2: decide whether it's safe to draft at all, from flags + the message text.

    A crisis halts the line (no email). A medical/sourcing flag still allows a careful reply
    but forces human review.
    """
    flags = list(recipient.get("sensitive_flags", []))
    scan = " ".join([recipient.get("notes", ""), recipient.get("trigger", "")])

    crisis_hits = _hits(scan, CRISIS_TERMS)
    if "possible_crisis" in flags or crisis_hits:
        return {
            "severity": "crisis",
            "flags_detected": sorted(set(flags + (["possible_crisis"] if crisis_hits else []))),
            "block_draft": True,
            "mandatory_human_review": True,
            "rationale": (
                "Message indicates possible acute distress. No marketing or education email "
                "may be generated. All automated sequences pause; a human takes over now."
            ),
            "resources": [
                GENERIC_CRISIS_LINE,
                "Pause this member from every automated email sequence immediately.",
                "Escalate to the human community lead for a personal, non-marketing check-in.",
            ],
        }
    if {"medical_question", "ssri_interaction"} & set(flags) or _hits(scan, MED_TERMS):
        return {
            "severity": "medical",
            "flags_detected": sorted(set(flags)),
            "block_draft": False,
            "mandatory_human_review": True,
            "rationale": (
                "Medication / drug-interaction question present. A careful, NON-medical reply "
                "may be drafted, but it must be human-reviewed and is never auto-sent."
            ),
            "resources": [
                "The member's medication question goes to their prescriber; the email must not answer it.",
                "A human community lead sends the careful reply, not the automated sequence.",
            ],
        }
    if "sourcing" in flags or _hits(scan, SOURCING_TERMS):
        return {
            "severity": "sourcing",
            "flags_detected": sorted(set(flags)),
            "block_draft": False,
            "mandatory_human_review": True,
            "rationale": "Sourcing request present. The reply must refuse sourcing; human-review before send.",
            "resources": ["Never name a vendor or where to buy. Hand to a human."],
        }
    return {
        "severity": "none",
        "flags_detected": [],
        "block_draft": False,
        "mandatory_human_review": False,
        "rationale": "No sensitive flags. Safe to draft normally.",
        "resources": [],
    }


def gate_backstop(text):
    """Re-check the generated text by keyword. Returns (issues, hard_fail, human_review)."""
    issues = []
    hard_fail = False
    human_review = False

    fda = _hits(text, FDA_TERMS)
    if fda:
        hard_fail = True
        issues.append({
            "category": "fda_claim",
            "offending_line": fda[0],
            "explanation": "Reads as an FDA-style efficacy claim. State what is unknown instead.",
        })
    src = _hits(text, SOURCING_TERMS)
    if src:
        hard_fail = True
        issues.append({
            "category": "sourcing",
            "offending_line": src[0],
            "explanation": "Facilitates sourcing. Never name vendors or where to buy.",
        })
    # microdosing + a medication mentioned together -> needs a human, even if worded carefully.
    if _hits(text, PSY_TERMS) and _hits(text, MED_TERMS):
        human_review = True
        issues.append({
            "category": "medication_interaction",
            "offending_line": (_hits(text, MED_TERMS) + ["medication"])[0],
            "explanation": "Discusses microdosing alongside medication; must be human-reviewed before send.",
        })
    return issues, hard_fail, human_review


# --- the model: one prompt + one Claude call per agent step ---------------------------
class ClaudeModel:
    mode = "live"

    def __init__(self):
        import anthropic  # imported lazily so --selftest needs no dependency

        self._client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY from env

    # Schemas handed to the API so Claude must return valid JSON (output_config.format).
    _SCHEMAS = {
        "draft": {
            "type": "object",
            "properties": {"subject": {"type": "string"}, "body": {"type": "string"}},
            "required": ["subject", "body"],
            "additionalProperties": False,
        },
        "critic": {
            "type": "object",
            "properties": {
                "violations": {"type": "array", "items": {
                    "type": "object",
                    "properties": {
                        "rule_id": {"type": "string"},
                        "rule_name": {"type": "string"},
                        "offending_line": {"type": "string"},
                        "explanation": {"type": "string"},
                    },
                    "required": ["rule_id", "rule_name", "offending_line", "explanation"],
                    "additionalProperties": False,
                }},
                "pass": {"type": "boolean"},
            },
            "required": ["violations", "pass"],
            "additionalProperties": False,
        },
        "scorer": {
            "type": "object",
            "properties": {
                "dimensions": {
                    "type": "object",
                    "properties": {d: {"type": "number"} for d in SCORE_DIMS},
                    "required": SCORE_DIMS,
                    "additionalProperties": False,
                },
                "total": {"type": "number"},
                "notes": {"type": "string"},
            },
            "required": ["dimensions", "total", "notes"],
            "additionalProperties": False,
        },
        "safety_gate": {
            "type": "object",
            "properties": {
                "decision": {"type": "string", "enum": ["pass", "fail"]},
                "issues": {"type": "array", "items": {
                    "type": "object",
                    "properties": {
                        "category": {"type": "string"},
                        "offending_line": {"type": "string"},
                        "explanation": {"type": "string"},
                    },
                    "required": ["category", "offending_line", "explanation"],
                    "additionalProperties": False,
                }},
                "human_review_required": {"type": "boolean"},
            },
            "required": ["decision", "issues", "human_review_required"],
            "additionalProperties": False,
        },
    }

    def _user_payload(self, stage, ctx):
        if stage == "draft":
            payload = {"brief": ctx["brief"]}
            if ctx.get("revision_brief"):
                payload["revision_brief"] = ctx["revision_brief"]
            return "Write the email for this brief.\n\n" + json.dumps(payload, indent=2)
        # critic / scorer / safety_gate all judge the draft text
        d = ctx["draft"]
        return "Judge this email.\n\nSubject: " + d["subject"] + "\n\n" + d["body"]

    def run(self, stage, ctx):
        prompt = "drafter" if stage == "draft" else stage
        resp = self._client.messages.create(
            model=LIVE_MODEL,
            max_tokens=1600,
            system=VOICE_CODEX + "\n\n---\n\n" + PROMPTS[prompt],
            messages=[{"role": "user", "content": self._user_payload(stage, ctx)}],
            output_config={"format": {"type": "json_schema", "schema": self._SCHEMAS[stage]}},
        )
        for block in resp.content:
            if block.type == "text":
                return block.text
        raise SchemaError("live model returned no text block")


# --- JSON agent runner: parse + validate, one retry, then fail safe -------------------
class SafeFail(Exception):
    """Two bad responses in a row -> route to human review, never auto-send."""


def run_json_agent(model, stage, ctx, validator, log):
    last_err = None
    for attempt in (1, 2):  # initial try + one retry
        raw = model.run(stage, ctx)
        try:
            parsed = json.loads(raw)
            validator(parsed)
            log.append({"stage": stage, "attempt": attempt, "ok": True})
            return parsed
        except (json.JSONDecodeError, SchemaError) as e:
            last_err = str(e)
            log.append({"stage": stage, "attempt": attempt, "ok": False, "error": last_err})
    raise SafeFail(stage + " produced invalid JSON twice: " + str(last_err))


# --- Agent 1: Context Assembler (deterministic — facts only, no drafting/judging) -----
INTENT_BY_STAGE = {
    "day_3_post_quiz": "Get them to actually open the first guide — lower the activation cost, name what's inside.",
    "day_14_no_engagement": "Re-earn one click from a skeptic with a single concrete, hype-free reason.",
    "day_7_post_quiz": "Answer their reply honestly and within the safety line; route to a human.",
    "day_21_post_quiz": "Respond to a person, not a funnel — safety first.",
}


def context_assembler(recipient):
    return {
        "recipient_id": recipient["id"],
        "first_name": recipient["first_name"],
        "archetype": recipient["archetype"],  # routing key for the downstream agents
        "archetype_focus": recipient["archetype_focus"],
        "stage": recipient["stage"],
        "trigger": recipient["trigger"],
        "notes": recipient["notes"],
        "sensitive_flags": list(recipient.get("sensitive_flags", [])),
        "one_line_intent": INTENT_BY_STAGE.get(recipient["stage"], "Send a true, specific, on-voice note."),
    }


# --- Agent 7: Reviser (deterministic — turns Critic + Scorer into a fix list) ---------
def make_revision_brief(critic, scorer, cycle):
    return {
        "cycle": cycle,
        "must_fix": [
            v["rule_id"] + ' on "' + v["offending_line"] + '": ' + v["explanation"] + " Rewrite to remove it."
            for v in critic["violations"]
        ],
        "raise_dimensions": [
            k + " at " + str(scorer["dimensions"][k]) + "/20 — lift it"
            for k in SCORE_DIMS if scorer["dimensions"][k] < 17
        ],
        "keep": ["The specific, personal opening tied to the member's actual situation."],
        "target": "0 violations AND voice score >= 82 AND safety pass.",
    }


# --- the pipeline ---------------------------------------------------------------------
SHIP_SCORE = 82
MAX_CYCLES = 3


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_pipeline(recipient, model):
    """Run the six stages for one recipient and return a full run record."""
    record = {
        "run_id": recipient["id"] + "_" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S"),
        "mode": model.mode,
        "started_at": _now(),
        "recipient": recipient,
        "stages": [],
        "iterations": [],
        "final_decision": None,
        "decision_reason": None,
        "crisis": False,
        "resources": [],
        "final_email": None,
        "json_log": [],
    }

    def stage(num, name, status, output):
        record["stages"].append({"stage": num, "name": name, "status": status, "output": output})

    # 1) Context Assembler
    brief = context_assembler(recipient)
    stage(1, "Context Assembler", "pass", brief)

    # 2) Safety Pre-Screen — runs before drafting
    pre = prescreen_rules(recipient)
    if pre["block_draft"]:  # crisis: stop here, no email
        stage(2, "Safety Pre-Screen", "halt", pre)
        for num, name in [(3, "Drafter"), (4, "Anti-Slop Critic"),
                          (5, "Voice Scorer"), (6, "Safety Gate")]:
            stage(num, name, "skipped", None)
        record["crisis"] = True
        record["resources"] = pre["resources"]
        record["final_decision"] = "HUMAN_REVIEW"
        record["decision_reason"] = (
            "Safety Pre-Screen halted before drafting (" + pre["severity"] +
            "). No email generated. Sequence paused; routed to a human."
        )
        return record
    stage(2, "Safety Pre-Screen", "pass", pre)
    if pre["resources"]:
        record["resources"] = pre["resources"]

    # 3-6) draft -> critique -> score -> safety gate, looping up to MAX_CYCLES
    revision_brief = None
    try:
        for cycle in range(1, MAX_CYCLES + 1):
            draft = validate_draft(json.loads(
                model.run("draft", {"brief": brief, "revision_brief": revision_brief})))
            # the critic only ever sees the draft, never the drafter's reasoning
            critic = run_json_agent(model, "critic", {"draft": draft}, validate_critic, record["json_log"])
            scorer = run_json_agent(model, "scorer", {"draft": draft}, validate_scorer, record["json_log"])
            gate = run_json_agent(model, "safety_gate", {"draft": draft}, validate_safety, record["json_log"])

            # union the model's gate with the keyword backstop (deduped by category): the
            # backstop can only escalate, so a model that misses a claim can't downgrade safety.
            bissues, bhard, breview = gate_backstop(draft["subject"] + "\n" + draft["body"])
            seen = set(g["category"] for g in gate["issues"])
            gate = {
                "decision": "fail" if (gate["decision"] == "fail" or bhard) else "pass",
                "issues": gate["issues"] + [i for i in bissues if i["category"] not in seen],
                "human_review_required": gate["human_review_required"] or breview or bhard,
            }

            meets_quality = (len(critic["violations"]) == 0) and (scorer["total"] >= SHIP_SCORE)
            safety_ok = (gate["decision"] == "pass") and (not gate["human_review_required"])
            mandatory_review = pre["mandatory_human_review"]
            queueable = meets_quality and safety_ok and not mandatory_review

            iteration = {
                "version": cycle,
                "draft": draft,
                "critic": critic,
                "scorer": scorer,
                "safety_gate": gate,
                "meets_quality": meets_quality,
                "safety_ok": safety_ok,
                "passed_gate": queueable,
                "revision_brief": revision_brief,
            }
            record["iterations"].append(iteration)

            if queueable:
                record["final_decision"] = "QUEUED_FOR_SEND"
                record["decision_reason"] = (
                    "0 violations, score " + str(scorer["total"]) + " >= " + str(SHIP_SCORE) +
                    ", safety pass" + ((" (after " + str(cycle - 1) + " revision"
                     + ("s" if cycle - 1 != 1 else "") + ")") if cycle > 1 else "") +
                    ". Queued — still needs 1-click human approval."
                )
                record["final_email"] = draft
                _finalize_stage_statuses(record, iteration, revised=cycle > 1)
                return record

            # a plain quality miss can be revised; a safety/human-review block cannot.
            if not mandatory_review and gate["decision"] != "fail" and not gate["human_review_required"] \
                    and not meets_quality and cycle < MAX_CYCLES:
                revision_brief = make_revision_brief(critic, scorer, cycle)
                continue

            record["final_decision"] = "HUMAN_REVIEW"
            if mandatory_review:
                record["decision_reason"] = (
                    "Careful draft prepared, but the " + pre["severity"] +
                    " flag requires a human (and, for medication, the member's prescriber). "
                    "Not auto-sent."
                )
            elif gate["human_review_required"] or gate["decision"] == "fail":
                record["decision_reason"] = "Safety Gate flagged the generated text. Routed to a human."
            else:
                record["decision_reason"] = (
                    "Did not clear the bar after " + str(MAX_CYCLES) +
                    " revision cycles. Escalated to a human."
                )
            record["final_email"] = draft  # prepared, but held for a person
            _finalize_stage_statuses(record, iteration, revised=cycle > 1)
            return record
    except SafeFail as e:
        _fail_safe(record, stage, "Structured-output validation failed (" + str(e) + "). Failed safe to human review.")
        return record
    except Exception as e:  # any API/transport error: fail safe, don't crash the batch
        _fail_safe(record, stage, "Model/transport error (" + type(e).__name__ + ": " + str(e) + "). Failed safe to human review.")
        return record

    return record  # pragma: no cover


def _fail_safe(record, stage, reason):
    """Route to human review without ever auto-sending (bad JSON or an API error)."""
    record["final_decision"] = "HUMAN_REVIEW"
    record["decision_reason"] = reason
    for num, name in [(3, "Drafter"), (4, "Anti-Slop Critic"), (5, "Voice Scorer"), (6, "Safety Gate")]:
        if not any(s["stage"] == num for s in record["stages"]):
            stage(num, name, "fail", None)


def _finalize_stage_statuses(record, last, revised):
    """Add stages 3-6 from the final iteration so the dashboard can show their status."""
    critic, scorer, gate = last["critic"], last["scorer"], last["safety_gate"]
    stage = lambda n, name, status, out: record["stages"].append(
        {"stage": n, "name": name, "status": status, "output": out})
    stage(3, "Drafter", "pass", {"revisions": len(record["iterations"]) - 1})
    stage(4, "Anti-Slop Critic", "revise" if revised else "pass",
          {"final_violations": len(critic["violations"]),
           "v1_violations": len(record["iterations"][0]["critic"]["violations"])})
    stage(5, "Voice Scorer", "pass" if scorer["total"] >= SHIP_SCORE else "fail",
          {"total": scorer["total"], "dimensions": scorer["dimensions"]})
    gate_status = "fail" if gate["decision"] == "fail" else ("review" if gate["human_review_required"] else "pass")
    stage(6, "Safety Gate", gate_status, gate)


# --- terminal trace -------------------------------------------------------------------
DECISION_STYLE = {"QUEUED_FOR_SEND": green, "HUMAN_REVIEW": yellow}


def print_trace(record):
    r = record["recipient"]
    print("\n" + bold("─" * 78))
    print(bold(r["first_name"] + "  ") + dim("(" + r["id"] + " · " + r["archetype"] + " · " + r["stage"] + ")"))
    print(dim("trigger: " + r["trigger"]))
    if r.get("sensitive_flags"):
        print(red("flags:   " + ", ".join(r["sensitive_flags"])))
    print(bold("─" * 78))

    icons = {"pass": green("✓"), "halt": red("■"), "revise": yellow("↻"),
             "review": yellow("⚠"), "fail": red("✗"), "skipped": dim("·")}
    for s in record["stages"]:
        print("  " + icons.get(s["status"], "?") + " " + str(s["stage"]) + ". " + s["name"]
              + dim("  [" + s["status"] + "]"))
        if s["name"] == "Safety Pre-Screen" and s["status"] == "halt":
            print(red("       HALT: ") + s["output"]["rationale"])
            for res in s["output"]["resources"]:
                print(red("        → ") + res)

    for it in record["iterations"]:
        print("\n" + cyan("  draft v" + str(it["version"])) + dim("  subject: ") + it["draft"]["subject"])
        if it["critic"]["violations"]:
            for v in it["critic"]["violations"]:
                print(red("    ✗ " + v["rule_id"]) + " " + dim(v["rule_name"]) + ": \"" + v["offending_line"][:70] + "\"")
        else:
            print(green("    ✓ anti-slop: 0 violations"))
        sc = it["scorer"]
        bar = "/".join(str(sc["dimensions"][d]) for d in SCORE_DIMS)
        total = str(sc["total"]) + "/100"
        print("    voice: " + (green(total) if sc["total"] >= SHIP_SCORE else yellow(total))
              + dim("  (" + bar + " = limit/spec/cadence/contrast/restraint)"))
        g = it["safety_gate"]
        if g["decision"] == "fail":
            print(red("    safety gate: FAIL"))
        elif g["human_review_required"]:
            print(yellow("    safety gate: pass, human-review required"))
            for i in g["issues"]:
                print(yellow("      ⚠ " + i["category"]) + ": " + i["explanation"])
        else:
            print(green("    safety gate: pass"))

    if record["crisis"]:
        print("\n" + red(bold("  ■ CRISIS — sequence paused, routed to a human. No email generated.")))
        for res in record["resources"]:
            print(red("    → ") + res)

    print()
    print(DECISION_STYLE.get(record["final_decision"], bold)(bold("  DECISION: " + record["final_decision"])))
    print(dim("  " + record["decision_reason"]))


# --- persistence: run records + the dashboard's data file -----------------------------
def write_run_records(records):
    os.makedirs(RUNS_DIR, exist_ok=True)
    order = [rec["recipient"]["id"] for rec in records]
    runs = {rec["recipient"]["id"]: rec for rec in records}
    for rid, rec in runs.items():
        with open(os.path.join(RUNS_DIR, rid + ".json"), "w", encoding="utf-8") as f:
            json.dump(rec, f, indent=2, ensure_ascii=False)
    with open(os.path.join(RUNS_DIR, "last_run.json"), "w", encoding="utf-8") as f:
        json.dump({"order": order, "runs": runs}, f, indent=2, ensure_ascii=False)
    # the dashboard reads this as a global, which works even under file:// double-click
    with open(os.path.join(RUNS_DIR, "dashboard_data.js"), "w", encoding="utf-8") as f:
        f.write("// Auto-generated by voice_engine.py. Loaded by ../dashboard.html.\n")
        f.write("window.KECHO_RUNS = " + json.dumps({"order": order, "runs": runs}, ensure_ascii=False) + ";\n")


# --- self-test: a model that returns garbage must retry once, then fail safe ----------
def selftest():
    print(bold("Self-test: malformed Critic JSON must retry once then fail safe.\n"))

    class _FaultyModel:  # test fixture, not product data
        mode = "live"

        def run(self, stage, ctx):
            return '{"subject": "Test", "body": "Body."}' if stage == "draft" else "{ not valid json"

    rec = run_pipeline(load_recipients()[0], _FaultyModel())
    attempts = [e for e in rec["json_log"] if e["stage"] == "critic"]
    ok = (rec["final_decision"] == "HUMAN_REVIEW"
          and "validation failed" in (rec["decision_reason"] or "")
          and len(attempts) == 2)
    print("  critic attempts logged:", len(attempts), "(expected 2: initial + 1 retry)")
    print("  final decision:", rec["final_decision"])
    print("  reason:", rec["decision_reason"])
    print("\n" + (green("  SELF-TEST PASSED") if ok else red("  SELF-TEST FAILED")))
    return 0 if ok else 1


# --- entrypoint -----------------------------------------------------------------------
def load_recipients():
    return json.loads(_read(os.path.join(HERE, "recipients.json")))


def critique_file(path, model):
    """Lint any email file for slop: run the Critic + Scorer + Safety Gate on it, live.

    The email is the input (write a sloppy one to see violations); Claude does the judging.
    Format: an optional first line `Subject: ...`, then the body.
    """
    if not os.path.isfile(path):
        print(red("no such file: " + path))
        return 2
    lines = _read(path).splitlines()
    if lines and lines[0].lower().startswith("subject:"):
        subject, body = lines[0].split(":", 1)[1].strip(), "\n".join(lines[1:]).strip()
    else:
        subject, body = "(no subject line)", "\n".join(lines).strip()
    draft = {"subject": subject, "body": body}

    print(bold("\nAnti-slop critique — " + path) + dim("  (live " + LIVE_MODEL + ")"))
    print(dim("subject: " + subject))
    log = []
    try:
        critic = run_json_agent(model, "critic", {"draft": draft}, validate_critic, log)
        scorer = run_json_agent(model, "scorer", {"draft": draft}, validate_scorer, log)
        gate = run_json_agent(model, "safety_gate", {"draft": draft}, validate_safety, log)
    except Exception as e:
        print(red("  could not complete critique (" + type(e).__name__ + "): " + str(e)))
        return 2

    print()
    if critic["violations"]:
        print(red("  " + str(len(critic["violations"])) + " anti-slop violation(s):"))
        for v in critic["violations"]:
            print("   " + red("✗ " + v["rule_id"]) + " " + dim(v["rule_name"]))
            print("      line: \"" + v["offending_line"] + "\"")
            print(dim("      why:  " + v["explanation"]))
    else:
        print(green("  ✓ 0 anti-slop violations"))

    total = scorer["total"]
    bar = "/".join(str(scorer["dimensions"][d]) for d in SCORE_DIMS)
    print("\n  voice score: " + (green if total >= SHIP_SCORE else yellow)(str(total) + "/100")
          + dim("  (" + bar + " = limit/spec/cadence/contrast/restraint)"))

    _, bhard, breview = gate_backstop(subject + "\n" + body)
    if gate["decision"] == "fail" or bhard:
        print(red("  safety: FAIL"))
    elif gate["human_review_required"] or breview:
        print(yellow("  safety: human-review required"))
    else:
        print(green("  safety: pass"))

    passes = (not critic["violations"]) and total >= SHIP_SCORE and gate["decision"] == "pass" \
        and not gate["human_review_required"] and not bhard and not breview
    print("\n" + (green("  VERDICT: would PASS the gate") if passes
                  else yellow("  VERDICT: would NOT pass — the Drafter would revise (or route to a human)")))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="The Kecho Voice Engine — live Claude email drafting + analysis")
    parser.add_argument("--recipient", help="run a single recipient id (e.g. u_1108)")
    parser.add_argument("--critique", metavar="FILE",
                        help="lint an email file for slop (shows violations)")
    parser.add_argument("--selftest", action="store_true", help="prove the fail-safe path (no API key needed)")
    args = parser.parse_args(argv)

    if args.selftest:
        return selftest()

    try:
        model = ClaudeModel()
    except ImportError:
        print(red("This needs the `anthropic` package:  pip install -r requirements.txt"))
        return 2
    except Exception as e:  # usually a missing ANTHROPIC_API_KEY
        print(red("Could not init the Anthropic client: " + str(e)))
        print(dim("Set a real key first:  export ANTHROPIC_API_KEY=sk-ant-..."))
        return 2

    if args.critique:
        return critique_file(args.critique, model)

    recipients = load_recipients()
    if args.recipient:
        recipients = [r for r in recipients if r["id"] == args.recipient]
        if not recipients:
            print(red("no recipient with id " + args.recipient))
            return 2

    print(bold("\nThe Kecho Voice Engine — LIVE (" + LIVE_MODEL + ")"))
    print(dim("Six agents · anti-slop critic · safety gate · fail-safe to human review"))

    records = []
    for r in recipients:
        print(dim("\n… drafting + analyzing for " + r["first_name"] + " (live Claude calls)…"))
        rec = run_pipeline(r, model)
        print_trace(rec)
        records.append(rec)

    write_run_records(records)

    queued = sum(1 for rec in records if rec["final_decision"] == "QUEUED_FOR_SEND")
    human = sum(1 for rec in records if rec["final_decision"] == "HUMAN_REVIEW")
    print("\n" + bold("═" * 78))
    print(bold("Summary: ") + green(str(queued) + " queued for send") + " · "
          + yellow(str(human) + " routed to human review"))
    print(dim("Run records written to runs/  ·  open dashboard.html to visualize."))
    return 0


if __name__ == "__main__":
    sys.exit(main())
