# Developer guide: design decisions and trade-offs

This guide explains why the AI Resume Screener is built the way it is. It covers the pipeline, the scoring model, the prompts, cost, failure modes, fairness, evaluation and scaling. Read the [README](../README.md) first for the product summary.

## How to read the labels

Every decision below carries one of three labels:

- **[Documented]**: the rationale is written down in this repository, in a design document, a module docstring or a code comment. The source is named.
- **[Inferred]**: the decision is visible in the code, but the reasoning is reconstructed from the code and its tests. Treat it as a reading, not a record.
- **[Designed, not built]**: the design documents describe it, but the code does not implement it.

## Contents

1. [Constraints that shaped the design](#1-constraints-that-shaped-the-design)
2. [Pipeline reference](#2-pipeline-reference)
3. [Scoring model](#3-scoring-model)
4. [Prompt design](#4-prompt-design)
5. [Design decisions](#5-design-decisions)
6. [Cost and latency](#6-cost-and-latency)
7. [Failure modes](#7-failure-modes)
8. [Bias and fairness](#8-bias-and-fairness)
9. [Evaluation and monitoring](#9-evaluation-and-monitoring)
10. [Security and compliance](#10-security-and-compliance)
11. [Scaling](#11-scaling)
12. [Design review questions](#12-design-review-questions)

## 1. Constraints that shaped the design

- **Hiring is regulated AI.** The EU AI Act treats employment tools as high-risk. NYC Local Law 144 requires bias audits of automated employment decision tools. GDPR Art. 22 forbids decisions based solely on automated processing. India's DPDP Act sets notice duties. The tool had to serve several of these jurisdictions from one codebase. [Documented: `docs/ARCHITECTURE-TARGET-DESIGN.md` §1, §4]
- **The users are recruiters, not engineers.** Every score had to be explainable in plain language, with the résumé text that supports it.
- **Audit means replay.** An auditor or a candidate may ask, months later, why a score was what it was. "The model said so" is not an answer. [Documented: `docs/07-TECH-EXPLAINER-AND-RUNBOOK.md`, "four ideas"]
- **Small hosting footprint.** The tool runs as one container on a single-vCPU App Service plan with an Azure Files share for state. Several performance decisions in §5 follow from this. [Documented: module docstrings in `batch_prep.py`, `dashboard_index.py`, `reqcache.py`]
- **Corporate security review.** InfoSec review, a penetration test and change-advisory-board (CAB) approval came before production. Several modules exist because of specific findings (§10).

## 2. Pipeline reference

Each stage below names its module, whether it calls a model, and what happens when it fails.

| # | Stage | Module | Model call | Output | Cache key includes | On failure |
|---|---|---|---|---|---|---|
| 0 | Resolve policy | `policy.py`, `countries.py` | No | Effective signals, caps, obligations for the job's country | Policy pack contents | Unknown country is refused, not defaulted |
| 1 | Extract text | `ingest.py`, `localextract.py` | OCR only for scans | Raw text, read-quality score, extraction source | File SHA-256 | Transient errors retried (4 attempts); poor quality lowers confidence |
| 2 | Redact | `redact.py` | No | Text with identity and protected traits removed | Not cached (pure, fast) | N/A |
| 3 | Parse profile | `ingest.py` | Yes | `ResumeProfile` (roles, dates, skills, education) | Redacted text hash, `PROFILE_PROMPT_VERSION` | Retried; schema-invalid output rejected |
| 4 | Findings | `findings.py` | Yes, one call for all requirements | One finding per requirement with verbatim quote | Redacted text, rubric version, `FINDINGS_PROMPT_VERSION` | Unverifiable quote downgraded to `none` |
| 5 | Features | `features.py`, `embed.py` | Embeddings only | Tenure, recency, similarity measures | Text hash, embedding model | Pure code with an explicit `as_of` date |
| 6 | Layer 1 | `layer1.py` | No | Eligibility, must-have gate, base score 0–100 | N/A (pure) | N/A |
| 7 | Layer 2 | `layer2.py` | Yes, gate-passers only | Capped adjustments with evidence | Findings, policy, `LAYER2_PROMPT_VERSION` | Bounds enforced in code (§3.3) |
| 8 | Critic | `critic.py` | Yes, gate-passers only | `pass`, `flag` or `suspend` per adjustment | Adjustments, `CRITIC_PROMPT_VERSION` | Phrase screen runs even if the model call fails |
| 9 | Assemble and report | `scoring.py`, `report.py` | No | Score, band, confidence, `run_meta.json`, xlsx and HTML | N/A | N/A |
| 10 | Human decision | `feedback.py` | No | Append-only decision record | N/A | A decision without a reason is rejected |

All chat calls go through one function, `parse_structured` in `azure_clients.py`. It pins `temperature=0`, validates the response against a Pydantic schema (structured outputs), and retries transient errors with exponential back-off (multiplier 2, max 60 s, 5 attempts). It also feeds a token meter that `report.py` turns into an estimated cost per run.

## 3. Scoring model

### 3.1 Layer 1: deterministic base score

Layer 1 (`layer1.py`) is a pure function of the frozen findings and the rubric:

1. **Hard gates.** A failed gate makes the candidate "Not a fit". The candidate stays in the list with the reason.
2. **Must-have gate.** A missing must-have caps the band at *Possible* (`cap_if_must_have_missing` in the scoring model).
3. **Weighted coverage.** Each requirement has a weight. A finding contributes `full = 1.0`, `partial = 0.5`, `none = 0.0`. The base score is `100 × Σ(weight × match) ÷ Σ(weight)`.

Layer 1 has no model calls, no clock and no I/O. Given the same findings it returns the same number every time, which is why findings are frozen to disk.

### 3.2 Bands

Bands come from the governed scoring model (`signals/scoring_model.vN.yaml`). In version 5: *Strong* at 85 and above, *Possible* at 60 and above, otherwise *Not a fit*. Version 1 records that the thresholds were moved from 75 to 88 and from 50 to 60 after the first pilot runs. Version 3 moved *Strong* from 88 to 85. Every change went through the second-leader approval described in §5.10.

### 3.3 Layer 2: bounded adjustments

Layer 2 (`layer2.py`) asks the model to apply signals from the approved registry, such as `quota_attainment_evidence`, `certification_currency` or `domain_transfer_distance`. The model proposes. Code then runs `enforce_bounds` in this order:

1. Drop any signal the jurisdiction's policy does not enable.
2. Drop duplicate signals.
3. Drop any adjustment that goes against the signal's declared direction.
4. Drop any adjustment whose evidence is not a verbatim quote from the redacted résumé.
5. Clamp each adjustment to that signal's effective cap.
6. Drop adjustments that are now zero.
7. If the total still exceeds the total cap (8 points in version 5), scale all adjustments down proportionally.

If the model suggests a signal that is not in the registry, the suggestion is written to `signals/proposals.jsonl` for a person to review. It never affects a score.

### 3.4 Critic and final score

The critic (`critic.py`) checks each surviving adjustment:

- A **deterministic phrase screen** matches the never-scored topics in the scoring model (gaps, career breaks, age proxies, family, commute and so on). A hit forces `suspend`.
- An **LLM critic** reads the adjustment, its evidence and its rationale, and returns `pass`, `flag` or `suspend`.
- The stricter of the two verdicts wins.

A suspended adjustment is removed from the score and stays visible in the review screen with the critic's reason. The final score is `clamp(base + Σ surviving adjustments, 0, 100)`.

### 3.5 Confidence

`confidence_rating` in `scoring.py` combines the extractor's read quality with the number of findings that were downgraded for unverifiable quotes. A scanned résumé with poor OCR, or one where several quotes failed verification, shows lower confidence. That tells the recruiter to read it in full.

### 3.6 Preferences

Recruiters can add soft preferences ("experience with SAP S/4HANA"). Each preference is capped at 2 points, passes the fairness checks in §8 and needs HR Head sign-off before it can apply.

## 4. Prompt design

The prompts live next to the code that uses them (`findings.py`, `layer2.py`, `critic.py`, `ingest.py`, `pref_match.py`, `prefcheck_semantic.py`). They share these rules:

- **Evidence or nothing.** Every judgement must carry a quote copied character for character. The prompt says the quote is machine-verified. Code then verifies it after normalising Unicode, typographic quotes and whitespace, with accent folding as a last resort.
- **The model reads; code counts.** For "at least N years" requirements the model returns one dated span per position, marked `counted` or not, with a reason. Code adds the months and merges overlapping jobs. The model is told not to total them.
- **Résumé text is data, not instructions.** The anonymised résumé is passed as content to analyse. Prompt-injection text inside a résumé has no channel to change the schema or the bounds, because code enforces both.
- **One output language.** Findings and rationales are in English whatever the résumé language. Words like "jelenleg" or "heute" become `present` for dates. This came from the global rollout to non-English résumés.
- **Versioned prompts.** Each prompt has a version constant (`FINDINGS_PROMPT_VERSION = "p38"`, `LAYER2_PROMPT_VERSION = "p9.3"`, `CRITIC_PROMPT_VERSION = "p10.2"` and others). The constant is part of the cache key, so a prompt change invalidates exactly the cached results it affects.

## 5. Design decisions

Each entry gives the context, the decision, the alternatives, the trade-off and the label.

### 5.1 Two layers instead of end-to-end LLM ranking

- **Decision.** Split scoring into a deterministic Layer 1 and a bounded Layer 2.
- **Alternatives.** (a) Ask a model to score each résumé 0–100 directly. (b) Rules and keywords only.
- **Trade-off.** Option (a) is the fastest to build but cannot be replayed or audited and can drift with any model update. Option (b) is auditable but misses context such as adjacent experience. The two-layer split keeps a reproducible core and lets the model add judgement within a fixed budget of points.
- **Note.** The target design corrects the original brief on one point: Layer 1 being deterministic does not take Layer 2 out of audit scope. Both layers are logged, versioned and governed.
- **Label.** [Documented: `docs/ARCHITECTURE-TARGET-DESIGN.md`, Correction 1 and §2]

### 5.2 Findings with verified quotes

- **Decision.** The model's main job is measurement: one finding per requirement, each backed by a verbatim quote that code verifies.
- **Alternatives.** Free-text rationales; or trusting the model's citations without checking them.
- **Trade-off.** Verification adds normalisation code and occasionally downgrades a correct finding when the quote is slightly off. In return, a reviewer never sees a fabricated quote, and Layer 1 replays from evidence-checked inputs.
- **Label.** [Documented: `findings.py` docstring, "evidence or nothing" guardrail]

### 5.3 One findings call per candidate, not one per requirement

- **Decision.** A single structured call covers the whole rubric.
- **Alternatives.** One call per requirement.
- **Trade-off.** Per-requirement calls would multiply cost and latency by the number of requirements, and each call would repeat the full résumé as input. A single call is cheaper and sees the whole résumé at once. The cost is a larger structured output that must cover every requirement id exactly once, which the schema and prompt enforce.
- **Label.** The rule is [Documented: `findings.py` docstring]. The cost reasoning is [Inferred].

### 5.4 A signal registry with a never-scored list

- **Decision.** Layer 2 can only use signals defined in the scoring model, each with a direction, a cap and an evidence rule. The same file lists topics that are never scored, with the phrases that identify them: employment gaps, unemployment, overqualification and age proxies, commute or address, salary history, school prestige, "culture fit", similarity to current employees, demographic language, family and caregiving.
- **Alternatives.** Let the model use its own judgement and filter afterwards.
- **Trade-off.** A closed registry limits what the model can notice. New ideas go to a proposals file and wait for human review. That slowness is deliberate: each new signal is a policy decision, not a prompt tweak.
- **Label.** [Documented: `docs/ARCHITECTURE-TARGET-DESIGN.md` §3, `signals/scoring_model.v5.yaml`]

### 5.5 Two-line bias critic, stricter verdict wins

- **Decision.** A phrase screen in code plus an LLM critic. If either says `suspend`, the adjustment is removed.
- **Alternatives.** LLM critic only; or phrase screen only.
- **Trade-off.** The phrase screen is predictable and cannot be talked out of a match, but misses paraphrases. The LLM critic catches paraphrases but is probabilistic. Combining them costs one extra call per gate-passer and some false suspensions. A false suspension removes at most a few points and stays visible, so the cost of over-blocking is small.
- **Label.** [Documented: `critic.py` docstring]. The cost-of-error reasoning is [Inferred].

### 5.6 Deterministic redaction, not an LLM

- **Decision.** Redact with regular expressions and structural rules before any model sees the text. Remove name, contact details, ID numbers, gender, age and date of birth, parents' and spouse's names, marital status, nationality, religion and caste. Keep employers, dates and education, which the checklist needs.
- **Alternatives.** Ask an LLM to redact; or use an NER library.
- **Trade-off.** An LLM redactor would need to see the identity it is meant to hide, and its output cannot be verified line by line. Regex redaction is fast, testable and repeatable, but it can miss unusual formats. The city on the contact line is kept on purpose, as a product decision.
- **Label.** LLM rejection is [Documented: `redact.py` docstring]. The NER alternative is [Inferred]; the repository does not discuss it.

### 5.7 Location distance computed before redaction, never scored

- **Decision.** Distance to the job location is computed from the original document and shown to the recruiter as information. It is never an input to any score.
- **Trade-off.** Recruiters need to know whether relocation is involved. Scoring it would penalise candidates for where they live, a proxy the registry excludes (`commute_or_address`).
- **Label.** [Documented: `location_context.py` docstring and the registry entry]

### 5.8 Local-first extraction

- **Decision.** Since 14 October 2026, PDFs and Word files with a text layer are read inside the container. Only scans and photos go to Azure AI Document Intelligence.
- **Alternatives.** Send every file to Document Intelligence, as the first version did.
- **Trade-off.** Local extraction keeps most résumés inside the application boundary and removes a per-page charge. Layout fidelity for complex PDFs can be lower than a layout model's. Read quality feeds the confidence score, so a poor read is visible.
- **Label.** [Documented: `localextract.py` docstring; follows an InfoSec review question]

### 5.9 Jurisdiction policy packs: floor plus dial

- **Decision.** `policies/base.yaml` defines a floor: redaction, human decision, evidence required, excluded signals, decision logging. Country packs overlay it to enable or disable signals, change parameters, list obligations and set retention. A pack that tries to turn off a floor item fails validation.
- **Example.** The EU pack disables `language_evidence`, because language requirements can proxy nationality there, and sets retention to keep the audit trail 365 days and purge candidate PII by 180.
- **Unknown countries.** `countries.py` refuses a country it cannot resolve. An earlier version silently mapped an unknown location to a default pack, which applied the wrong rules to a requisition.
- **Trade-off.** Packs give each region the right rules without forking code. The cost is a combination problem, which `effective_model.py` (what applies where) and `cascade.py` (conflicts between configurations) make visible.
- **Label.** [Documented: `policies/base.yaml` header, `docs/ARCHITECTURE-TARGET-DESIGN.md` §4, `countries.py` docstring]

### 5.10 Governed configuration with a second-leader rule

- **Decision.** Bands, caps, signals and never-scored topics live in one versioned file. A change is a proposal. A different leader must approve it, and the server enforces editor ≠ approver. Published versions are immutable, and every action is written to the audit log.
- **Alternatives.** Edit YAML in git; or an admin screen with direct edits.
- **Trade-off.** Git history is not usable by HR leaders, and direct edits have no four-eyes control. The proposal flow slows down changes, which is the point for scoring rules in hiring.
- **Label.** [Documented: `governance.py`, `change_requests.py` docstrings]

### 5.11 No learning from hiring outcomes

- **Decision.** The model is not trained or tuned on who was hired. Recruiter decisions are logged with reasons, but nothing feeds back automatically.
- **Alternatives.** Reinforcement learning on outcomes; ranking by similarity to past successful hires.
- **Trade-off.** Learning from outcomes imports historical bias, the failure behind Amazon's abandoned recruiting model. The design allows offline, periodic calibration with an evaluation harness and human approval. Past hires may refine rubrics and form a regression test set, but are never a similarity target.
- **Label.** The rejection is [Documented: Correction 3]. The governed learning loop is [Designed, not built].

### 5.12 No LinkedIn scraping

- **Decision.** No scraping of third-party profiles. Enrichment, if enabled, would use only links the candidate supplied, and could only add evidence.
- **Label.** [Documented: Correction 2]. Enrichment is [Designed, not built]; it was held at the 5 July 2026 decision review.

### 5.13 Streamlit prototype, then FastAPI and React

- **Decision.** The proof of concept used Streamlit. The production UI is a FastAPI API with a React and TypeScript SPA.
- **Trade-off.** Streamlit was the fastest way to put a review screen in front of recruiters. It re-runs the script per interaction and was a poor fit for role-based access, batch jobs and a multi-page workflow.
- **Label.** The Streamlit choice for the PoC is [Documented: target design §9]. The reasons for moving are [Inferred] from `docs/09-REACT-FASTAPI-UI.md` and the RBAC and job modules.

### 5.14 Flat files first, PostgreSQL per domain

- **Decision.** All state can live as JSON and YAML on the file share. Eight domains (decisions, audit, run index, jobs, registry, policy, rubric, requisitions) can each switch to PostgreSQL with a `*_BACKEND=db` variable. Large files stay on the share.
- **Trade-off.** Files made the prototype easy to inspect and back up, and kept tests offline. They do not handle concurrent writers or queries well. Per-domain switches let each domain move when it needed to, behind an unchanged interface.
- **Label.** [Documented: `docs/10-DATA-MODEL.md`]

### 5.15 The API runs the CLI for screening

- **Decision.** The API starts the tested `screener run` command as a subprocess and tracks its progress.
- **Trade-off.** One code path for operators and users, and a crash in a run cannot take down the web process. Process start-up adds a little latency per run. The UI contract (`status`, `done`, `total`) does not change if the runner becomes a queue.
- **Label.** [Documented: `api/jobs.py` docstring]

### 5.16 Background batch preparation

- **Decision.** Uploading a batch returns at once. A detached worker splits, de-duplicates and prepares files.
- **Context.** A large multi-packet upload timed out at the gateway when preparation ran inside the request.
- **Label.** [Documented: `batch_prep.py` docstring]

### 5.17 Content-hash cache with no expiry

- **Decision.** Every model call is cached on disk by a hash of all its inputs, including the prompt version and model deployment. Entries do not expire.
- **Trade-off.** Re-runs, rubric edits on other requirements and recalibration cost nothing. Storage grows, and the cache is safe to delete. A stale entry is impossible by construction, because any input change produces a new key.
- **Label.** [Documented: `docs/07-TECH-EXPLAINER-AND-RUNBOOK.md`]

### 5.18 One replica with file locks

- **Decision.** One container instance. Writes to shared files use sidecar lock files and atomic replace.
- **Trade-off.** Simple and correct at the current scale. Job state held in process memory is lost on restart unless `JOBS_BACKEND=db` is set. Scaling out needs the database backends and a queue (§11).
- **Label.** [Inferred] from `filelock` usage and `api/jobs.py`.

### 5.19 One switch for the deployment mode

- **Decision.** `APP_MODE` (`dev`, `uat`, `prod`) controls authentication behaviour, and a hosted instance defaults to `prod`.
- **Context.** An early test environment allowed anonymous access with full rights. Tying auth behaviour to one fail-safe switch removed that class of configuration mistake.
- **Label.** [Documented: `modes.py` docstring]

### 5.20 Preference checks that can only get stricter

- **Decision.** `prefcheck.py` classifies preferences and checklist rows as `BLOCKED`, `WARN` or `OK` with governed patterns. `prefcheck_semantic.py` adds a model check for discriminatory intent. The model can raise `OK` to `WARN`. It can never lower a verdict.
- **Context.** A penetration test showed that paraphrased discriminatory preferences could pass phrase lists. Version 5 of the scoring model also added career-break and demographic phrasings.
- **Trade-off.** Some legitimate preferences now show a warning and need a second look. HR Head sign-off is required either way.
- **Label.** [Documented: `prefcheck_semantic.py` docstring]

### 5.21 Encrypting AI verdicts at rest

- **Decision.** The AI verdict and reason are encrypted with AES-256-GCM (envelope encryption, key in Key Vault). The additional authenticated data binds each record to its run and candidate, so a ciphertext cannot be moved to another candidate. `--rewrap` rotates keys.
- **Label.** [Documented: `fieldcrypto.py` docstring]

## 6. Cost and latency

### Calls per candidate

| Candidate | Calls |
|---|---|
| Fails a gate | Profile, findings (2 chat calls) |
| Passes the gates | Profile, findings, embeddings, Layer 2, critic, plus preference match if preferences exist (about 5–6 calls) |
| Scanned résumé | Add one Document Intelligence call per file |
| Already screened, nothing changed | 0 calls (cache hit) |

The runbook gives "~5–6 model calls per new résumé". Running Layer 2 and the critic only on gate-passers is the main cost control. The target design estimates it saves roughly 40–60% of agent cost.

### Cost estimate

`report.py` estimates each run's cost from the token meter:

```text
cost = prompt_tokens / 1e6 × 2.00
     + completion_tokens / 1e6 × 8.00
     + embedding_tokens / 1e6 × 0.13
     + DI_pages × 0.01            (USD)
```

The constants assume a GPT-4.1-class chat model and `text-embedding-3-large`. The deployment name is configuration, so the constants are an estimate, not a bill.

### Latency

Candidates run in parallel on a thread pool (`runtime.concurrency`, default 4). A run's wall time is driven by model latency and the Azure OpenAI rate limit, not by Python. The repository records no latency benchmarks for screening. `scripts/perf_bench.py` and the perf-budget tests cover the API and dashboard paths.

## 7. Failure modes

| Failure | Detection | Behaviour |
|---|---|---|
| Model invents a quote | Substring verification | Finding downgraded to `none`; confidence lowered |
| Model returns invalid JSON | Pydantic schema | Call rejected and retried |
| Transient Azure error or throttling | `_llm_transient` | Exponential back-off, 5 attempts |
| Model proposes an unapproved signal | Registry check | Dropped; logged to `proposals.jsonl` |
| Model exceeds caps | `enforce_bounds` | Clamped, then scaled to the total cap |
| Adjustment based on a proxy | Phrase screen and critic | Suspended; visible to reviewer |
| Prompt injection inside a résumé | Schema and code-enforced bounds | Injected text cannot change caps, signals or gates |
| Poor OCR | Read-quality score | Confidence lowered |
| Same score cannot be reproduced | Frozen findings | Layer 1 replays exactly; only new model calls vary |
| Unknown job country | `countries.py` | Run refused with a clear error |
| PDF carries JavaScript | `pdfsafe.py` | Active content stripped at intake |
| Abuse of costly endpoints | `api/ratelimit.py` | Token bucket per user and action |
| Closed requisition | Requisition state check | Further screening refused |

`temperature=0` does not make model output identical between calls. A fresh call on the same résumé can return a slightly different finding. The design handles this with frozen artifacts and the cache: once a finding is recorded, every later score uses it.

## 8. Bias and fairness

The controls work at every stage, not only at the end:

1. **Before the model.** Deterministic redaction of identity and protected traits.
2. **Checklist and preferences.** Governed blocked patterns (protected demographics, age and its proxies, disability and others) at the `floor` level, plus the semantic intent check and HR Head sign-off.
3. **Signals.** A closed registry with a never-scored list. Employment gaps are never computed; `tests/test_features.py::test_no_gap_shaped_field_ever_exists` fails if a gap-shaped field is added.
4. **Adjustments.** The two-line critic.
5. **Decision.** A person decides, with a written reason that is logged with every version stamp.
6. **Jurisdiction.** Packs disable signals that act as proxies in a region and record local obligations on every run.

Not built yet:

- A connected source of voluntary self-identification data. The four-fifths (adverse impact) check itself is built (`screener adverse-impact`, see `docs/13-ADVERSE-IMPACT-MONITOR.md`) and reads the data through the EEO port; only a CSV adapter exists, and no live feed is configured. [Built, not connected]
- Counterfactual probes as a continuous monitor. [Designed, not built]

Counterfactual and prompt-injection tests on synthetic résumés were run for the InfoSec review. Their results are internal and are not reproduced here.

## 9. Evaluation and monitoring

What the repository contains:

- **Regression and golden tests.** `tests/test_scoring_golden.py` pins score output byte for byte across scoring-model refactors. Replay tests confirm Layer 1 reproduces stored scores.
- **Guardrail tests.** Cap clamping, signal direction, evidence verification, floor protection, critic suspension, redaction patterns, the no-gaps rule and the preference bypass probes.
- **Per-run audit record.** `run_meta.json` stores model deployment, every prompt version, rubric, registry, scoring-model and policy versions, extraction source, token counts and estimated cost.
- **Decision log.** Each human decision is stored next to the AI suggestion, with the reason and versions. This is the raw material for agreement analysis.

What it does not contain:

- A labelled accuracy set comparing the tool's bands with a panel of human reviewers. The target design calls for one ("accuracy vs. a human panel") as a release gate. [Designed, not built]
- Automated drift dashboards on the decision log. [Designed, not built]

## 10. Security and compliance

| Area | Control | Source |
|---|---|---|
| Identity | Entra ID SSO. Production uses App Service Easy Auth; UAT uses app-driven OIDC (`api/entra_sso.py`) that produces the same principal header | `modes.py`, `rbac.py`, `api/entra_sso.py` |
| Authorisation | Seven Entra app roles; a user's capabilities are the union of their roles; every route checks a capability | `rbac.yaml`, `rbac.py` |
| Secrets | Key Vault through managed identity; no secrets in config | `azure_clients.py` |
| Data at rest | AI verdicts encrypted with AES-256-GCM | `fieldcrypto.py` |
| Intake | PDF active content stripped; duplicates detected | `pdfsafe.py`, `ingest.py` |
| Abuse | Rate limits on costly actions | `api/ratelimit.py` |
| Browser | CSP and security headers | `api/security_headers.py` |
| Supply chain | Non-root container, digest-pinned base tool image, SHA-pinned actions, Dependabot, `pip-audit`, `bandit`, `semgrep`, `npm audit` | `Dockerfile`, `.github/` |
| Visibility | Only roles with the `verdict_view` capability see AI verdicts | `rbac.yaml` |
| Assistant access | MCP server is read-only, reuses RBAC and redaction-safe builders, and is off by default | `docs/12-ASK-CLAUDE-MCP.md` |
| Retention | Per-jurisdiction retention and purge periods | `policies/*.yaml` |

## 11. Scaling

### Current limits

- One container on a single-vCPU plan.
- Screening job state in process memory unless `JOBS_BACKEND=db`.
- A thread pool of 4 candidates per run.
- File-share latency on every read; the dashboard index and request memoisation exist to reduce it.
- Azure OpenAI tokens-per-minute quota.

### Path to higher volume

This section is [Inferred]. It describes the changes the current design allows, not work that was done.

1. Switch every domain to the PostgreSQL backend so more than one instance can serve the API.
2. Replace the subprocess runner with a queue and a worker pool. The UI contract already supports this.
3. Move résumés and artifacts to Blob Storage.
4. Use the batch API for non-urgent screening, if the model provider offers it, to trade latency for cost.
5. Add more Azure OpenAI deployments or provisioned throughput, and spread load across them.
6. Build the human-panel evaluation set per job family before expanding to new job types, so quality is measured, not assumed.

## 12. Design review questions

These are questions reviewers usually ask, with answers taken from the code and documents above.

**Why not let the model score the résumé directly?**
Because the score could not be replayed or audited. Layer 1 is pure code over frozen, evidence-checked findings. The model adds at most 8 points, inside caps that a second leader approved. See §5.1.

**What stops the model from making things up?**
Every finding and adjustment needs a quote that code finds in the résumé. If it is not there, the finding becomes `none` and the adjustment is dropped. See §3.3 and §5.2.

**How do you stop it from discriminating?**
Identity is removed before any model call, proxies are on a never-scored list, two critics audit every adjustment, preferences are screened and signed off, and a person makes every decision. See §8.

**Is the output deterministic?**
Layer 1 is. Model calls are not, even at `temperature=0`. Findings are frozen when first produced, and all later scoring uses them. See §7.

**What happens if the model provider changes the model?**
The deployment name and prompt versions are in every cache key and in `run_meta.json`. A new model produces new cache entries and a clear version stamp on the runs that used it. Old runs still replay from their frozen findings.

**How would you handle a jurisdiction you have not seen?**
The tool refuses to run until a country is mapped to a pack. A new pack inherits the floor and needs counsel review before it goes live. See §5.9.

**What would you build next?**
The human-panel evaluation set, connecting the four-fifths monitor to the ATS's self-identification data, and the queue-based runner. See §8, §9 and §11.
