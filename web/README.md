# ForgeFlow Web Workbench

English-only React entry points for the ForgeFlow Cases workbench. Both
editions use the components, base stylesheet and English messages under
`web/src/shared`. The public source export includes that directory alongside
its English-only entry points.

## What the workbench includes

- **Cases queue** with saved views for decisions, risk, execution, and verified
  work.
- **Case detail** with the order and disruption facts, timeline, proposed
  changes in table and diff form, policy checks, and a recovery plan preview.
- **Decision** panel with margin, spend, due-date, unit, and policy-check
  context, plus the approve-and-execute flow when a live product executor is
  available.
- **Ask this case** drawer with suggested questions and deterministic answers
  built from the current case fields. The optional case Q&A endpoint is used
  when the backend provides it.
- **Activity Trace** with a summarized work log, step status, elapsed time, and
  a receipt after execution.
- **Evidence** view for historical runs, plans, approvals, and verifier
  metadata.
- **Settings** for connection tests and an optional model override when
  allowed by the server. Browser model keys stay in memory only until refresh.
- **Direct access** to a browser workspace. Open the site and start working
  without creating an account or entering an invitation code.

When product execution is unavailable, the Cases view shows a clearly labelled
read-only demo case. The demo case never writes to an ERP.

## Requirements

- Node.js 20.19+ or 22.12+.
- npm.
- Google Chrome only if you want to run the optional browser smoke test.

## Build

```bash
cd web
npm ci
npm run typecheck
npm run build
```

`npm run build` writes the static bundle to `web/dist`. The Vite base path is
`/app/`, so serve `dist` at that path behind the ForgeFlow API. The frontend
uses same-origin requests under `/api/`.

## Local development

With the configured API on `127.0.0.1:8000`, run `npm run dev` in `web/`.
Open the printed URL under `/app/`. Vite proxies API requests to the local API.

## Browser smoke test

The smoke test stubs the API, opens the Cases queue and demo case,
checks Decision, Inbox, Activity, Ask this case, Evidence, Settings, and
asserts that no Chinese characters appear in the rendered page.

```bash
cd web
npm run build
npm run smoke
```

The script starts its own local static server on port 4178, mounts the build
at `/app/`, and removes its temporary mount after the check. An optional
`FORGEFLOW_STATIC_DIR` must point to a static root containing `app/index.html`.
It uses the installed Chrome channel through `playwright-core`; it does not
download a browser or call a model or ERP.

To exercise a real temporary API and Chrome, run `npm run test:direct-workspace`
after installing the Python environment in the [repository root](../README.md#source-setup).
This covers first entry, refresh, stale-tab rejection and workspace isolation
across local, installed-operator and hosted configurations.

## Source layout

The entry point, English messages, configuration and public components are in
`web/src/`. Shared React views, API access and browser workspace handling live
in `web/src/shared/`. Use `@workbench` and `@forgeflow/workbench-ui` to import
these directories respectively. Run `uv run python scripts/check_distribution.py .`
from the repository root to check imports and release inputs.

## License

ForgeFlow is released under the Apache License 2.0. See the repository
`LICENSE` and `NOTICE` for the full text and third-party attribution.

