# AI Resume Screener

Decision support for recruiters: it reads every résumé against an approved job checklist, scores it with a deterministic core plus a small, capped AI adjustment, quotes the evidence for every point, and leaves every decision to a person.

> **About this repository.** Built for a Fortune-500 life-sciences company and running in production there after security review, penetration testing and change-advisory-board (CAB) approval. This public copy is anonymised: the client's name and branding are replaced with "Acme", and all seed data is synthetic. Internal hostnames, credentials and deployment runbooks are removed. Two sign-in page tests need the built frontend and are skipped without it (see [Tests](#tests)).

## Outcomes in production

| Metric | Value |
|---|---|
| Résumés screened | 5,000+ |
| Roles filled | 74 |
| Average time-to-fill | 6 weeks → 2 weeks |
| Active users (talent acquisition and hiring managers) | 20 |

## The problem

Recruiters read hundreds of résumés per requisition by hand. Shortlists were slow and varied between reviewers, and nobody could say afterwards why one candidate moved forward and another did not. Hiring managers waited weeks for a first shortlist.

An LLM that "ranks candidates" makes the speed problem go away and creates three new ones: scores you cannot reproduce, reasoning you cannot audit, and a real risk of discriminating on age, gender, caste or other protected traits. Hiring is a regulated, high-risk use of AI in most of the places the company hires (EU AI Act, NYC Local Law 144, GDPR Art. 22, India's DPDP Act). The design goal was therefore not "an AI that screens", but **a screening record a recruiter, an auditor and a candidate could all accept**.

## How it works

The system splits the work between code that measures and decides, and a model that reads and interprets. The model never sees a candidate's identity, never does arithmetic that counts, and can move a score only within limits a second leader has approved.

```mermaid
flowchart LR
    subgraph Intake["Intake (on upload)"]
        U[PDF / DOCX / iCIMS Bulk Print] --> S[Strip active PDF content]
        S --> D[De-dup by content hash and contact]
        D --> SP[Split multi-résumé packets]
    end
    subgraph Screen["Screening run (per candidate)"]
        X[Extract text<br/>local first, OCR only for scans] --> R[Redact PII<br/>deterministic regex]
        R --> P[Parse profile<br/>LLM, structured]
        R --> F[Findings per requirement<br/>LLM, verbatim quotes]
        F --> V{Quote really<br/>in the text?}
        V -- no --> DN[Downgrade to 'none']
        V -- yes --> L1[Layer 1<br/>pure code: gates + weighted coverage]
        DN --> L1
        L1 -->|gate-passers only| L2[Layer 2<br/>LLM proposes capped adjustments]
        L2 --> EB[enforce_bounds<br/>code drops and clamps]
        EB --> CR[Bias critic<br/>phrase screen + LLM]
        CR --> SC[Final score + band<br/>+ confidence]
    end
    SP --> X
    SC --> HR[Recruiter decides<br/>reason required, audited]
```

1. **The checklist comes first.** An LLM drafts must-haves, nice-to-haves and hard gates from the job description. A recruiter edits and publishes it as a new immutable version. Checklist rows are screened for protected-trait wording before they can be used.
2. **Identity is removed before any model reads the résumé.** Text-bearing PDFs and Word files are read locally and redacted with deterministic patterns. Only scans and photos go to Azure AI Document Intelligence for OCR.
3. **One structured call per candidate produces a finding for every requirement:** `full`, `partial` or `none`, with a quote copied from the résumé. Code checks that each quote exists in the redacted text and downgrades any that do not.
4. **Layer 1 is pure code.** Hard gates, the must-have gate and a weighted coverage score (full = 1.0, partial = 0.5, none = 0) produce the base score. It has no model calls, no clock and no I/O, so any past score can be replayed exactly from the stored findings.
5. **Layer 2 adds judgement, inside limits.** For candidates who pass the gates, the model may apply only signals that the jurisdiction enables (for example quota attainment for sales, or certification currency). It must quote evidence for each one. Code drops unknown signals, wrong directions and unverifiable quotes, then clamps each signal and the total (8 points in the current scoring model).
6. **A bias critic audits the reasoning.** A deterministic phrase screen and a second model pass check every adjustment for proxies such as gaps, age or location. A suspended adjustment is removed from the score but stays visible to the reviewer. When the two disagree, the stricter verdict wins.
7. **A person decides.** Bands (*Strong*, *Possible*, *Not a fit*) are suggestions. Nothing is auto-rejected, failed gates stay on the list with reasons, and a decision cannot be recorded without a written reason.

## What makes it production-grade

| Concern | How it is handled |
|---|---|
| Reproducibility | Findings and profiles are frozen artifacts. Layer 1 is a pure function over them. Every run is stamped with the rubric, scoring-model and policy versions. Model calls run at `temperature=0` with schema-validated outputs. |
| Governed configuration | Bands, caps, AI signals and never-scored topics live in one versioned file (`signals/scoring_model.vN.yaml`). Any change is a proposal that a *different* leader must approve; editor ≠ approver is enforced on the server. |
| Jurisdiction-aware rules | Policy packs per region (`policies/IN`, `EU`, `US-NYC`, `US-CA`, `US-default`, `SG`, `JP`) on top of a fixed floor. A pack can tune signals, retention and obligations. It can never disable redaction, human decision, evidence, exclusions or logging; tests pin this. Unknown countries are refused, not defaulted. |
| Fairness | Employment gaps are never computed (a test fails if a gap-shaped field appears). Recruiter preferences pass a deterministic classifier plus a model intent check that can only make the verdict stricter, then need HR Head sign-off. |
| Security | Entra ID SSO with seven app roles unioned per user. Secrets in Key Vault through managed identity. AI verdicts encrypted at rest with AES-256-GCM. Per-user rate limits on costly routes. CSP and security headers. Non-root container. PDFs stripped of JavaScript and launch actions. |
| Cost | Every model call is cached by a hash of all its inputs, including a prompt-version constant, so re-runs cost nothing. Layer 2 and the critic run only on gate-passers. Each run records an estimated cost. |
| Operability | `screener check` is a five-point environment doctor. `/api/health` reports the build commit. Long work (batch preparation, screening) runs in detached worker processes, so no request waits on it. |

## Architecture

```mermaid
flowchart TB
    subgraph Client
        SPA[React 18 + TypeScript SPA<br/>Vite, design-system tokens]
    end
    subgraph AppService["Azure App Service (Linux container, one replica)"]
        API[FastAPI API<br/>RBAC on every route]
        W1[Batch-prep worker<br/>detached process]
        W2[Screening run<br/>'screener run' subprocess]
        MCP[MCP server<br/>read-only, flag off by default]
    end
    subgraph Azure
        AOAI[Azure OpenAI<br/>chat + embeddings]
        DI[Document Intelligence<br/>OCR for scans only]
        KV[Key Vault]
        FS[(Azure Files share<br/>DATA_ROOT)]
        PG[(PostgreSQL<br/>optional per domain)]
        ENTRA[Entra ID]
    end
    SPA -->|HTTPS| API
    ENTRA -->|Easy Auth principal header| API
    API --> W1 & W2
    W2 --> AOAI & DI
    API & W2 --> FS
    API -. per-domain switch .-> PG
    API & W2 -->|managed identity| KV
    MCP --> API
```

- **One screening path.** The API shells out to the same tested `screener run` command that operators use, and tracks its progress. The UI never sees anything but `{status, done, total}`, so the runner can become a queue without UI changes.
- **Flat files first, Postgres per domain.** All state can live as JSON and YAML on the mounted share. Decisions, audit, runs, jobs, configuration and regions each move to PostgreSQL with a `*_BACKEND=db` switch. The caller contract is identical either way, and production uses passwordless Entra authentication to the database.
- **Ports and adapters for the ATS.** The core never sees vendor shapes. A local-folder adapter ships today. A careers-site lookup and a Bulk Print splitter bridge the gap to the native iCIMS integration, and each is built to be deleted in one change.

## Tech stack

| Layer | Technology |
|---|---|
| Backend | Python 3.11/3.12, FastAPI, Pydantic v2, Typer CLI, Uvicorn |
| AI | Azure OpenAI through the OpenAI SDK (structured outputs, `temperature=0`); embeddings (cost model assumes `text-embedding-3-large`); Azure AI Document Intelligence `prebuilt-layout` for OCR |
| AI tooling | Model Context Protocol server (`mcp`, stdio, read-only) that reuses the app's RBAC and redaction-safe builders; ships behind a flag that is off by default |
| Data | Flat JSON/YAML on Azure Files; optional PostgreSQL via SQLAlchemy 2 + Alembic (11 migrations); psycopg 3 |
| Documents | pypdf, python-docx, Pillow; deterministic PDF active-content stripping |
| Security | Entra ID (Easy Auth in production, app-driven OIDC in UAT), Azure Key Vault, `cryptography` (AES-256-GCM field encryption), token-bucket rate limiting |
| Frontend | React 18, TypeScript, Vite, Vitest |
| Delivery | Docker multi-stage build, uv with a digest-pinned image, Azure App Service (Web App for Containers), Azure Container Registry |
| CI | GitHub Actions: tests on every pull request; `pip-audit`, `bandit`, `semgrep` and `npm audit` in a security workflow; actions pinned to commit SHAs; Dependabot |

## Repository tour

| Path | What is there |
|---|---|
| `src/resume_screener/layer1.py`, `layer2.py`, `critic.py`, `scoring.py` | The scoring engine. Start here. |
| `src/resume_screener/findings.py`, `ingest.py`, `redact.py`, `localextract.py` | Extraction, redaction and the evidence-verified findings call |
| `src/resume_screener/policy.py`, `registry.py`, `effective_model.py`, `cascade.py` | Jurisdiction packs, the signal registry and how they combine |
| `src/resume_screener/governance.py`, `change_requests.py`, `scoring_model.py` | Versioned configuration and the second-leader approval gate |
| `src/resume_screener/api/` | FastAPI app, RBAC, SSO, MCP server, rate limits, security headers |
| `signals/`, `policies/` | The governed scoring model versions and jurisdiction packs |
| `docs/DEVELOPER_GUIDE.md` | Design decisions, alternatives and trade-offs in depth |
| `docs/ARCHITECTURE-TARGET-DESIGN.md` | The original target design and its three corrections to the first brief |

## Running locally (synthetic data)

```bash
uv sync
cp .env.example .env            # leave Azure values as placeholders for offline tests
uv run pytest -q                # fully offline: no Azure, no database server

cd web && npm install && npm run dev
```

With Azure access, `uv run screener check` verifies the environment, `uv run screener rubric --jd jds/example-data-analyst.md` drafts a checklist, and `uv run screener ui` serves the API and the built UI on port 8000. No résumés ship with this repository.

## Tests

Measured on this public copy on 13 December 2026:

| Suite | Result |
|---|---|
| Python (pytest, offline) | 1,777 passed, 1 skipped with `web/dist` built; 1,775 passed, 3 skipped without it |
| Web (Vitest) | 376 passed across 70 files |

The API serves the sign-in page from its SPA catch-all, which it registers only when `web/dist` exists, so the two sign-in page header tests skip until you run `npm run build` in `web/` (CI builds it first). Tests cover Layer 1 replay, cap clamping, policy floor protection, critic suspension, redaction, RBAC and the SSO principal parser, the second-leader rule, PDF sanitising, rate limits and a golden test that pins score output byte for byte across scoring-model refactors.

## My role

I designed and built this tool end to end as its forward-deployed engineer, from the first brief with talent acquisition to production. I built it with Claude Code and Cursor as pair programmers. I set the architecture and made the calls on scope and trade-offs, and I reviewed and steered the generated code. My work included:

- Framing the problem with HR and talent acquisition, and running the India pilot on Finance and Sales roles before the global rollout.
- Designing the two-layer scoring model, the governed configuration and the jurisdiction policy engine.
- Taking the tool through InfoSec review, a penetration test and CAB, and closing the findings in code (local-first extraction, verdict encryption, rate limits, PDF sanitising, preference governance).
- Running performance work on a single-vCPU hosting plan (background batch preparation, a cached dashboard index, request-scoped memoisation) and the global rollout to all regions.

## Further reading

- [`docs/DEVELOPER_GUIDE.md`](docs/DEVELOPER_GUIDE.md): decisions, alternatives considered, cost, failure modes and scaling.
- [`docs/ARCHITECTURE-TARGET-DESIGN.md`](docs/ARCHITECTURE-TARGET-DESIGN.md): the target design document the build started from.
- [`docs/10-DATA-MODEL.md`](docs/10-DATA-MODEL.md): database schema and per-domain backend switches.
- [`docs/12-ASK-CLAUDE-MCP.md`](docs/12-ASK-CLAUDE-MCP.md): the MCP server.

## License

MIT. See [LICENSE](LICENSE).
