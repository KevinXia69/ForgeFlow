# ForgeFlow

**Manufacturing recovery, from disruption to verified ERP changes.**

ForgeFlow is an AI-agent workbench for recovering purchase and production plans
after supplier cancellations and manufacturing disruptions. It connects business
investigation, constraint-based planning, human approval, and ERP execution in one
traceable workflow.

[Open the hosted workbench](https://forgeflowagent.com/app/) ·
[Install locally](#install-locally) ·
[Benchmark results](#benchmark-results) ·
[One recovery case](#one-recovery-case) ·
[Architecture](#architecture) ·
[Source setup](#source-setup) ·
[中文](README.zh-CN.md)

![The ForgeFlow workbench home screen](docs/images/local-workbench-home.png)

*Try the hosted demo or start an independent installation on your computer.*

## Hosted or local

Open the workbench directly, with no account, password or invitation code.
The hosted demo gives each browser profile its own case history. A local
installation opens the same operator workspace for browsers on that computer.

| Mode | Best for | Data and model |
| --- | --- | --- |
| **Hosted workbench** | Reviewing the product without installing Docker | Shared demo company, separate browser workspaces and a preconfigured model |
| **Local installation** | Running the workbench on your own computer | Your own Odoo 20, PostgreSQL and Qdrant data; your own provider keys |

Use synthetic data on the public site. Visitors share the demonstration ERP,
so approved changes can affect what others see. Clearing browser cookies or
resetting the demo can end access to earlier cases. Local data stays separate.

Start with the [three examples](docs/en/workbench-guide.md) to explore
procurement policy, product specifications and a historical recovery case.

```text
Investigate → Prepare a plan → Review and approve → Execute → Read back and verify
```

## Install locally

Start Docker with Linux containers and Compose v2. [Download and extract the
current source](https://github.com/KevinXia69/ForgeFlow/archive/refs/heads/main.zip)
or clone this repository. Open the launcher inside the extracted directory.

| Platform | Start or reopen |
| --- | --- |
| macOS | Open [Start-ForgeFlow.command](installer/Start-ForgeFlow.command) |
| Windows | Open [Start-ForgeFlow.cmd](installer/Start-ForgeFlow.cmd) |
| Linux | Run `bash installer/start.sh` |

The launcher builds the application and Odoo addon from this source tree, using the local Docker build cache on subsequent runs. Initial setup opens a private loopback page for provider configuration. When setup finishes, open [the local workbench](http://127.0.0.1:17800/app/). The workbench opens directly on each visit.

To stop the application while retaining its data, use `bash installer/stop.sh` on macOS or Linux, or `installer/Stop-ForgeFlow.cmd` on Windows. See the [installation guide](docs/LOCAL_INSTALL.md) for provider settings, storage and backups.

Use the launchers in this checkout for direct entry. The [v3.11.0 release
archives](https://github.com/KevinXia69/ForgeFlow/releases/tag/v3.11.0) predate
this change.

### Bring your own service keys

The hosted demo provides a default model. During local setup, configure the
providers that will serve your installation.

| Service | Choose or provide | Used for |
| --- | --- | --- |
| Chat and investigation | DeepSeek, Nebius, OpenAI, Anthropic, Google/Gemini, OpenRouter, DashScope/Qwen, SiliconFlow, Ollama or a custom endpoint | Assistant reasoning, tool calls and declared image capabilities |
| Web search | DeepSeek API key | Official search tool auxiliary model |
| Document processing | DashScope API key | DocumentMind parsing of uploaded material |
| Semantic search | SiliconFlow API key | Embeddings and reranking for evidence-backed retrieval |

Official DeepSeek chat uses three keys total: DeepSeek, DashScope and SiliconFlow.
Other cloud providers use their own chat key plus the document and semantic keys.
Local Ollama does not need a chat-provider key, but the other services still do.
Provider usage is charged to the user's accounts.

The [provider and protocol matrix](docs/LOCAL_INSTALL.md#provider-and-protocol-matrix)
lists supported routes and capability limits.

## What ForgeFlow delivers

| Capability | Business outcome |
| --- | --- |
| **Evidence-backed investigation** | Connect the disruption to affected orders, existing supply, inventory, and relevant business rules. |
| **Constraint-based recovery planning** | Use OR-Tools CP-SAT to calculate purchase and manufacturing plans under the selected scenario's quantity, timing, resource, and economic constraints. |
| **Approval-bound execution** | Bind a specific plan to an authorized decision, then apply its recorded business actions. |
| **Independent ERP verification** | Read the resulting records back from the ERP and keep the plan, execution journal, and verification result connected. |

## Benchmark results

**100/100 on both selected ERP-Bench recovery tasks.**

| Recovery task | Original verifier score | Applicable rules passed |
| --- | ---: | ---: |
| Supplier cancellation — task `2280` | **100 / 100** | **51 / 51** |
| Workcenter outage — task `2299` | **100 / 100** | **95 / 95** |

*Recorded product-approval workflow acceptance · Odoo 19 synthetic scenarios ·
October 2026 · evaluated source `bf880f2` · original ERP-Bench verifier.*

[Supplier-cancellation report][a-report] ·
[Supplier-cancellation raw score][a-score] ·
[Workcenter-outage report][b-report] ·
[Workcenter-outage raw score][b-score]

These benchmark records are preserved at a fixed public commit. The current
source tree includes the Odoo 20 integration; the table identifies the environment
used for these recorded results.

## One recovery case

A supplier withdraws a **3-unit purchase** linked to a **13-unit sales order**.
The recovery plan coordinates **five sales orders totaling 50 units**.

ForgeFlow replaces the failed purchase while retaining the valid supply
arrangements:

![Supplier recovery case: 3 units of failed supply, 13 units of directly linked demand, and 50 units across five sales orders. Planned coverage uses 7 stock units, 40 retained manufacturing units, and 3 replacement units.](assets/readme/forgeflow-recovery-case-en.png)

**Planned supply:** 7 units from finished stock + 40 from retained manufacturing +
3 from replacement purchasing = **50 units**.

For the directly linked order, the plan covers all **13 units** from the combined
finished stock, retained manufacturing, and replacement supply.

The approved recovery produces **two purchase-document actions** and **seven
verified execution steps**, followed by the **51/51** original-verifier result.

[Recorded case and plan][case-record] · [Execution receipt][a-execution]

## Architecture

ForgeFlow separates model-driven investigation, numerical planning, and business
execution. The control layer persists task progress and validates the authority to
move from one stage to the next.

![ForgeFlow recovery architecture: Business inputs to Router, Investigation Worker, CP-SAT planner, Human approval, Executor, Verifier, and a tracked outcome; shared Control Engine retains context, tasks, durable actions, and authorization.](assets/readme/forgeflow-architecture-en.png)

The workbench assistant explains scoped business evidence through read-only tools.
The investigation runtime can produce structured plan requests. CP-SAT solves the
numerical constraints, and the controlled execution path applies the approved
actions.

Manual reports and source scans share one recovery task per purchase
cancellation cycle. If investigation stops after a clarification, a new
worker reloads the original business object and inputs, rechecks permissions
and submits its result against the current assignment. When a write outcome
is unknown, the system reconciles the original operation before any retry.

[Recovery checks](tests/test_worker_recovery.py) · [Architecture and migration](docs/en/technical-guide.md)

[Task recovery](src/forgeflow/superagent/engine.py) ·
[Router and workers](src/forgeflow/superagent/workers.py) ·
[Plan preparation, execution, and verification](src/forgeflow/superagent/plan_effects.py) ·
[API and workbench operations](src/forgeflow/api/app.py)

## Knowledge and business facts

Document knowledge and ERP records serve complementary purposes. Documents supply
policy and product context; structured ERP queries establish the identifiers,
quantities, dates, and states needed for a recovery decision.

The source includes document-processing and semantic-retrieval modules. The
semantic answer adapter applies server-resolved tenant, document-generation and
access-control scope before retrieval, and supports configured embedding and
reranking services.

[Scoped semantic answers](src/forgeflow/knowledge/semantic_answer.py)

## What the local workbench includes

| Capability | Included workflow |
| --- | --- |
| Ask with evidence | Stream an assistant answer, attach a temporary file or supported image, and open versioned source citations |
| Build a knowledge base | Upload enterprise material, inspect parsing status and original blocks, and retrieve documents authorized for this workspace |
| Try the three examples | Ask about procurement policy, inspect a reviewed parameter comparison, or explore the clearly labeled historical synthetic recovery case |
| Inspect ERP facts | Look up supported purchasing, sales, inventory, BOM and manufacturing records in the local Odoo instance |
| Investigate disruptions | Follow source events and tracked tasks through evidence collection and recovery preparation |
| Plan recovery | Prepare supported multi-product purchasing and multi-level BOM / multiple-MO alternatives under explicit constraints |
| Review and execute | Approve a specific plan and action set, apply authorized changes to the local ERP, then inspect receipts and independent readback |
| Resume work | Keep configuration, documents, tasks and ERP records across normal stops and container replacement |

Chat remains read-only. Business changes require the authorized approval and
execution path. The included ERP records are synthetic, but approved actions
operate on a real local Odoo database. This is separate from the archived example,
which is read-only.

On a fresh local installation, look up `FF-LOCAL-PO-001`. This cancelled order
covers 12 assemblies. The warehouse holds 20 components and no finished
assemblies, so the recovery plan can demonstrate a replacement purchase for
all 12 units. Restarting an existing installation preserves its inventory.

[Workbench guide](docs/en/workbench-guide.md) ·
[Technical guide](docs/en/technical-guide.md) ·
[Capability boundaries](docs/en/current-capabilities.md)

## Stop, update keys and preserve your data

- Stop with `installer/Stop-ForgeFlow.cmd` on Windows or `bash installer/stop.sh`
  on macOS/Linux. This drains active work and keeps named Docker volumes.
- Resume with the same launcher. It reuses the installation identity and data.
- Update keys with `installer/Start-ForgeFlow.cmd -Configure` or
  `bash installer/start.sh --configure`. Leave a key blank to retain it.
- Before upgrading, drain the old workers and back up all volumes. Keep the
  operator binding and session secret. The new [worker migration](migrations/control/027_worker_binding.sql)
  runs during startup. Do not run old and new consumers concurrently.

[Operations and troubleshooting](docs/LOCAL_INSTALL.md#stop-resume-and-upgrade).

## Source setup

### Requirements

- Python **3.12–3.14** and `uv`
- Node.js **20.19+ or 22.12+**, with npm

### Install dependencies and build the frontend

```bash
git clone https://github.com/KevinXia69/ForgeFlow.git
cd ForgeFlow

cp .env.example .env
uv sync --frozen --extra planning --extra dsh-sdk

(
  cd web
  npm ci
  npm run typecheck
  npm run build
)
```

The build writes `web/dist`. The Docker build copies those assets into the
API image at `/app/`. For a development checkout, run `npm run dev` inside
`web/` while the local API is running. The development server proxies
`/api/` to port 8000. Use the [Docker launchers](#install-locally) to
initialize the local ERP, control database and knowledge index.

### Runtime configuration

The application provides the following API entry point for a configured
environment:

```bash
uv run forgeflow api --host 127.0.0.1 --port 8000
```

Set the API configuration in the process environment before starting it:

| Setting | Purpose |
| --- | --- |
| `FORGEFLOW_SESSION_SECRET` | Session signing secret, at least 32 characters |
| `FORGEFLOW_DEPLOYMENT` | Deployment mode; use `local` for local development |
| `FORGEFLOW_SECURE_COOKIE` | Use `false` only for plain-HTTP loopback development; keep `true` for HTTPS |

For the persistent Odoo 20 workflow, configure a PostgreSQL control database, an
Odoo 20 instance with the ForgeFlow add-on, and the required service processes.
Model, semantic-search and document-parsing services are configured for the
features being used. Merely copying `.env.example` does not initialize these
services or load their data.

[API settings](src/forgeflow/api/settings.py) ·
[CLI entry points](src/forgeflow/cli.py) ·
[Python dependencies and optional features](pyproject.toml)

## Tests and release gates

Run from the repository root:

```bash
uv sync --frozen --extra planning --extra dsh-sdk
uv run python scripts/check_distribution.py .
uv run python scripts/install_reference_knowledge.py --check
uv run pytest -q tests/api/test_browser_workspace.py tests/test_local_installer_setup.py

(
  cd web
  npm ci
  npm run build
  npm run smoke
  npm run test:direct-workspace
)
```

The browser checks use Chrome with synthetic data. The [installer workflow](.github/workflows/local-installer-checks.yml)
lists the source and native launcher checks. Some research and deployment tests in `tests/`
depend on external services or upstream fixtures distributed separately.
In particular, `tests/test_local_workbench.py` exercises a separate research
launcher that is absent from this distribution. Use `tests/test_local_stack_acceptance.py`
for the installer checks and `scripts/accept_local_stack.py` for a disposable Docker run.

Downloadable packages are created only after native launcher checks on Windows,
macOS and Linux, plus real empty-stack tests on Linux amd64 and arm64. They cover
synthetic ERP and fixture external services; they do not certify every provider
account or every Docker Desktop host. Target-environment and customer acceptance
remain separate requirements. Publishing an image does not approve customer
production writes.

See the [installation acceptance section](docs/LOCAL_INSTALL.md#installation-acceptance)
for the exact scope and limits.

## Repository layout

| Path | Contents |
| --- | --- |
| `src/forgeflow/` | Python application, FastAPI backend, assistant runtime, planning and ERP integration |
| `src/forgeflow/superagent/` | Routing, investigation, persistent control and recovery effects |
| `src/forgeflow/planning/` | Constraint models and action preparation |
| `src/forgeflow/integrations/odoo20/` | Odoo 20 business integration |
| `src/forgeflow/knowledge/` | Document and knowledge services |
| `src/forgeflow/local_workbench/` | Local installer setup, bootstrap and runtime |
| `web/` | React and TypeScript workbench |
| `installer/` | Windows, macOS and Linux launchers |
| `deploy/workbench/` | Local Docker Compose and image definitions |
| `odoo-addons/` | ForgeFlow Odoo add-on code |
| `migrations/` | PostgreSQL control-layer migrations |
| `contracts/` | Task-policy contracts |
| `tests/` | Source-level and integration tests |
| `docs/LOCAL_INSTALL.md` | Local installation, provider and operations guide |

## Public source and upstream projects

This repository contains the application source, Odoo add-on, migrations,
contracts, web client, local installer and tests. Runtime data, upstream benchmark
fixtures, reference solutions, model weights and production credentials are
supplied separately. The recorded benchmark links above resolve to the public
history.

ForgeFlow builds on ERP-Bench, Pi, DeepSeek Harness, Odoo, PostgreSQL, Harbor and
Google OR-Tools. Upstream attribution and version details are maintained in
[NOTICE](NOTICE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Security

Keep credentials and customer records out of the repository. Use dedicated test
ERP instances and synthetic data for experiments. Human approval and server-side
authorization govern business execution. Report security issues privately to the
repository owner.

## License

ForgeFlow is licensed under [Apache License 2.0](LICENSE).
Third-party materials retain the licenses recorded in [NOTICE](NOTICE).

[a-report]: https://github.com/KevinXia69/ForgeFlow/blob/9c673c8d479b238a18c489fab0dbac057fb72977/docs/evidence/2026-10-28-next-phase/A-final/report.json
[a-score]: https://github.com/KevinXia69/ForgeFlow/blob/9c673c8d479b238a18c489fab0dbac057fb72977/docs/evidence/2026-10-28-next-phase/A-final/original-reward.raw.json
[b-report]: https://github.com/KevinXia69/ForgeFlow/blob/9c673c8d479b238a18c489fab0dbac057fb72977/docs/evidence/2026-10-28-next-phase/B-final/report.json
[b-score]: https://github.com/KevinXia69/ForgeFlow/blob/9c673c8d479b238a18c489fab0dbac057fb72977/docs/evidence/2026-10-28-next-phase/B-final/original-reward.raw.json
[case-record]: https://github.com/KevinXia69/ForgeFlow/blob/9c673c8d479b238a18c489fab0dbac057fb72977/README.md#one-case-from-disruption-to-verified-result
[a-execution]: https://github.com/KevinXia69/ForgeFlow/blob/9c673c8d479b238a18c489fab0dbac057fb72977/docs/evidence/2026-10-28-next-phase/A-final/executed.json
