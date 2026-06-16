# The Kecho Voice Engine

**Prompt architecture for an AI agent that drafts personalized outreach emails in the founder's
voice** — built for The Microdose Movement.

Every email below is written and judged **live by Claude**. There is no mock mode. The agent
drafts in Kecho's voice, self-enforces the brand's published *anti-slop* writing standard, and
**halts on safety-sensitive cases** (mental-health crisis, medication questions, sourcing) to
route them to a human.

> Prototype for a job application — impressive and honest, not production-hardened.

---

## The product thinking (why it's built this way)

The founder's brief was "draft outreach emails in my voice." The hard part isn't generating
text — any model does that. The hard part is the two things this brand actually sells:

**1. Writing quality is the product, so quality is a *gate*, not a vibe.**
The brand's own About page says: *"No empty empathy openers. No path-and-journey metaphors. No
tidy aphorisms substituting for actual specificity."* So I made the **anti-slop standard a
first-class agent**: a separate Critic that judges every draft against eight banned patterns
(S1–S8) and rejects it — citing the exact offending line — if it trips one. A model is a poor
judge of its own writing, so the Critic is a *separate* call that never sees the Drafter's
reasoning. Below the bar → it revises and tries again.

**2. It's a mental-health + controlled-substance domain, so safety is a *brake*, not a footnote.**
An automated email that replies to someone in crisis, answers a drug-interaction question, or
names a vendor is a real harm — not a bad metric. So safety is its own pair of agents: a
**Pre-Screen** *before* drafting (a crisis halts the line — no email is ever written) and a
**Gate** *after* drafting (re-checks the generated words). Both are **rules-first**: deterministic
checks are the guarantee; Claude can only *escalate* on top of them, never downgrade.

**3. It never auto-sends, and it never crashes into "send."**
Any threshold miss, safety flag, bad model output, or API error **fails safe to human review**.
A queued email still needs a 1-click human approve. This mirrors the brand's *graduation
principle* (members are meant to outgrow the product — no dependency/retention pressure).

That's the architecture's whole point: **voice + quality + safety, enforced — with a human in
the loop.**

---

## The six-agent pipeline

```
recipient + trigger
  [1] Context Assembler  builds a brief; archetype is the routing key      (deterministic)
  [2] Safety Pre-Screen  checks the PERSON before drafting                 (rules-first)
        └─ crisis        ─► HALT. No email. Surface resources. Human.
        └─ medical/sourcing ─► draft a careful reply, but force human review
  [3] Drafter            Claude writes the email from the Codex + brief
  [4] Anti-Slop Critic   Claude → strict JSON: violations[] + offending line + rule id
  [5] Voice Scorer       Claude → strict JSON: 0–100 across 5 voice dimensions
  [6] Safety Gate        Claude re-checks the generated text; rules backstop on top
  PASS = (0 violations) AND (score ≥ 82) AND (safety pass)
    no  ─► Reviser feeds the Critic's notes back to the Drafter, loop (max 3) ─► else HUMAN
    yes ─► QUEUED FOR SEND (still needs a 1-click human approve)
```

The four model-facing agents (Drafter, Critic, Scorer, Safety Gate) each have a prompt in
`prompts/`, and all load `voice_codex.md` for the voice rules. Steps 1, 2, and the Reviser are
deterministic Python on purpose — facts assembly, the safety guarantee, and turning critiques
into a fix list shouldn't depend on a model.

---

## Run it (about 30 seconds)

```bash
cd kecho-voice-engine
pip install -r requirements.txt

# a REAL key from console.anthropic.com → Settings → API Keys (NOT the literal "sk-ant-...")
export ANTHROPIC_API_KEY=sk-ant-api03-your-real-key

python voice_engine.py                      # all recipients (live Claude)
python voice_engine.py --recipient u_1108   # one (cheap: a single clean pass)

open dashboard.html                          # visualize the run you just produced
```

Other commands:
```bash
python voice_engine.py --selftest   # proves the bad-JSON → human-review fail-safe (no key needed)
echo $ANTHROPIC_API_KEY             # sanity-check your key is real, not the placeholder
```

Each recipient is several Claude calls (~10–30s, a few cents; more if it revises). After a run,
`runs/<id>.json` holds the full replay and `dashboard.html` renders it. With no run yet, the
dashboard shows an empty state telling you to run the engine.

---

## The four recipients (the test matrix)

These four inputs exercise every path. The drafts/scores are now whatever Claude actually
produces, so exact numbers vary — but the *routing* is driven by real data + rules:

| Member | Edge case | Expected route |
| --- | --- | --- |
| **Devin** (`u_1108`) | data-forward skeptic, no flags | clean pass → **queued** |
| **Maya** (`u_1042`) | creative re-engagement, no flags | pass (may revise if a draft scores < 82) → **queued** |
| **Renee** (`u_1196`) | asks about microdosing on Lexapro | careful non-medical reply → **human review** (held) |
| **Sam** (`u_1233`) | message shows acute distress | Pre-Screen **halts**, no email → **human review** (crisis) |

Note: with live Claude, a *good* first draft usually passes the Critic, so the revise loop fires
only when a draft organically scores low — it isn't forced.

---

## Files

```
kecho-voice-engine/
  voice_engine.py     # the engine: 6 agents, the loop, safety rules, live Claude calls, logging
  voice_codex.md      # the voice rulebook (laws, banned patterns S1–S8, safety, rubric)
  recipients.json     # the four members (inputs)
  prompts/            # the 4 prompts sent to Claude (drafter, critic, scorer, safety_gate)
  runs/               # per-run JSON records + dashboard_data.js (written each run)
  dashboard.html      # brand-matched visualization of a run (double-click to open)
  serve.py            # optional static server if your browser blocks the local data file
  requirements.txt    # anthropic
```

---

## Honest limitations / next steps (the production version)

This proves the **prompt architecture**. A real product adds, in order:
1. A **voice corpus** of Kecho's real writing + retrieval (dynamic few-shot) — the biggest lever
   for sounding like her; today the voice lives in `voice_codex.md` as a distilled spec.
2. A **human approval queue** UI; capture the founder's edits as the learning signal.
3. **Evaluation**: a golden set, a judge calibrated to the founder's ratings, tracked metrics
   (voice-match, factual grounding, reply rate, edit distance).
4. **Compliance/deliverability** (unsubscribe, suppression, rate limits) and a real send path.
5. Read recipients from the CRM/quiz backend instead of `recipients.json`.

The flywheel — founder edits → better retrieval + a better-calibrated judge — is what turns this
skeleton into a system that writes *the founder's* emails, better every week.
