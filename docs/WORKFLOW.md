# Optimal Cable Routes — Project Workflow

Status: **APPROVED v0.7** (canonical copy: `~/projects/cabler/source/docs/WORKFLOW.md`) (v0.3 approved: 4-week timeline, QGIS adapter, Spatial Analyst licence, AI agent requirement. v0.4 changes: everything runs in WSL2 Ubuntu instead of Windows; the AI agent moves to the last phase and becomes a nice-to-have. v0.7 changes: cadastral parcels (ALKIS) belong to Phase 1, decided 2026-11-09, so that the parcel graph of Phase 5 starts from loaded, checked data) · Date: 2026-11-07 · Owner: Paul · Source brief: slide 3 of `Projekte 2025.pptx`

---

## 1. Goal

Build a system that plans and prices grid-connection cable routes from wind farms to substations (Umspannwerke), for **NRW and Hamburg first, designed to scale to every German state**, to production-engineering standard, with a research contribution that goes beyond a single cost-distance run.

### 1.1 Brief (from the deck)

| Core | Optional |
|---|---|
| Route cables from wind farms to nearest substations | Python automation |
| Compute cost of each route | Atlas (cover page, overview maps) |
| Select the cheapest route | Cost of user-digitised routes |
| Show routes on maps | Special routing wishes (e.g. only along parcel edges) |
| | Web app (deck says ArcGIS Online; we deliver open-source) |
| | 3D visualisation |

### 1.2 Decisions already made

| # | Decision |
|---|---|
| D1 | Core engine is **open source**; an **ArcGIS Pro / arcpy adapter** satisfies the brief's Spatial Analyst requirement (licence confirmed) and provides the benchmark baseline; a **QGIS adapter** is equally first-class (atlas, layouts, PyQGIS) |
| D2 | Study areas: NRW + Hamburg. **Scalability to all German states is a hard requirement** |
| D3 | Solo, **4 weeks** (2026-11-09 to 2026-12-06) |
| D4 | English for code, docs, maps |
| D5 | All four optional extras are wanted |
| D6 | Phase delivery: sandbox → staging → production, then a hands-on implementation of the phase in the `development` environment, reviewed against the production result |
| D7 | An **AI agent** is wanted as the **last phase and a nice-to-have, not a must**: explain results, run what-if scenarios, help with data quality, write atlas text, and where possible run the whole pipeline under supervision. Nothing else may slip to make room for it |
| D9 | **Linux first.** Development and all environments run in **WSL2 Ubuntu 24.04** (Python 3.12, GDAL, Docker). The project lives on the Linux filesystem, not on the Windows D: drive. ArcGIS Pro and QGIS are used as Windows desktop applications and talk to the same database over localhost; Docker Desktop is shared between Windows and Ubuntu |
| D10 | **Built from scratch.** No code or data from Paul's other projects is used |
| D8 | Agent powered by the **Claude API** (Paul supplies his own key); available through **both a command line and a web chat panel** |

---

## 2. Research contribution (hypotheses to test, not claims yet)

Novelty claims are only made after a literature scan in Phase 0 and only where our experiments show a measurable gain.

| ID | Contribution | Why plain cost-distance fails | Evidence we will produce |
|---|---|---|---|
| R1 | **Engineering-realistic cable cost model**: capacity-tiered cable cross-sections, trenchless crossings (rivers, rail, motorways), minimum bend radius | Per-cell cost cannot express a cost that depends on how many turbines a cable serves, or a discrete crossing cost | Cost difference vs. naive baseline on real farms |
| R2 | **Parcel-aware routing**: parcel-edge routing plus an easement cost per additional landowner | "Number of owners crossed" is not additive per cell; it needs a parcel graph | Routes with fewer owners at small extra length; Pareto of length vs. owners |
| R3 | **Uncertainty-aware routing**: Monte Carlo over cost-surface parameters, output a robust route and a corridor-confidence map | Single "optimal" route hides sensitivity to expert-set weights | Route stability metrics, regret analysis |
| R4 | (stretch) Multi-objective Pareto routes (cost vs. environment vs. social) | One weighted sum hides trade-offs | Pareto fronts per farm |
| R5 | **Benchmark vs. ArcGIS Spatial Analyst** | Needed so every claim is anchored to the tool the brief expects | Cost/length/runtime/geometry-deviation table |

Priority: R5, R1, R2 are required. R3 is the research highlight. R4 is a stretch goal.

---

## 3. Requirements

### 3.1 Functional
- F1 Ingest and validate the data sets for any state through a per-state **adapter**.
- F2 Build a cost surface from configurable criteria (hard barriers, soft costs, crossing penalties).
- F3 Route each wind farm to its best substation (assignment plus path), report cost breakdown.
- F4 Evaluate a user-digitised route and compare it with the optimum.
- F5 Support parcel-edge routing and per-owner easement cost.
- F6 Produce maps, an atlas (cover, overview, per-farm sheets), a web app and a 3D view.
- F7 Run everything from config files, with no manual steps.
- F8 An AI agent that discovers and acquires source data, runs ingestion, explains data-quality failures, answers questions about results, runs what-if scenarios, writes atlas text, and can orchestrate the full pipeline (section 4.1).

### 3.2 Non-functional (what "industrial grade" means here)
| Area | Standard |
|---|---|
| Reproducibility | Same inputs plus same config plus same code version gives bit-identical results; every run records code SHA, config hash, data checksums |
| Scalability | Tiled processing; coarse-to-fine corridor refinement; memory bounded per tile; **acceptance test: add a third state with only a data adapter and config, no core code change** |
| Data quality | Schema constraints, geometry validity, CRS enforcement (EPSG:25832), automated validation reports, data lineage |
| Code quality | Typed Python, ruff, mypy, pytest with coverage gate, pre-commit, CI on every change |
| Database | Versioned migrations, indexes reviewed with `EXPLAIN`, backups and restore tested, least-privilege roles |
| Operations | Docker Compose environments, structured logging, one-command setup, runbook |
| Security | No secrets in git, `.env` templates only, dependency pinning |
| Agent-readiness | **Every pipeline stage is a typed, idempotent, config-driven function returning structured (JSON-serialisable) results and a run manifest.** This is designed into P1 to P6 from the start, so the agent is a thin layer, not a retrofit |
| Documentation | Architecture decision records (ADRs), data dictionary, user and developer docs |

---

## 4. Architecture (target)

```
 state adapters ──► raw ──► staging ──► core ──► results
 (NRW, HH, ...)    files    PostGIS     PostGIS   PostGIS + COG
                     │                    │
                     │        cost-surface builder (tiled, COG output)
                     │                    │
                     │        routing engine (raster Dijkstra, any-angle option,
                     │        coarse-to-fine, parcel graph via pgRouting)
                     │                    │
                     └──────► cable cost model ──► optimiser (assignment, tiers)
                                          │
        ┌─────────────────────────────────┼─────────────────────────┐
   ArcGIS Pro adapter           atlas (QGIS + arcpy.mp)    web app + 3D (MapLibre)
   QGIS adapter                 (same data, both tools)
   (benchmark, SA parity)
```

- **Platform:** WSL2 Ubuntu 24.04 (D9). Engine, database, tests and CI run on Linux. The ArcGIS Pro and QGIS adapters run on the Windows desktop (arcpy is Windows-only; QGIS is already installed there) and connect to `localhost:544x`; rasters are exchanged as files.
- **CRS:** ETRS89 / UTM 32N (EPSG:25832) throughout.
- **Storage:** PostgreSQL 16 + PostGIS + pgRouting for vectors and results; Cloud Optimized GeoTIFF for rasters.
- **Code:** one installable Python package `cabler`, `src/` layout, Python 3.12 (supported 3.12 to 3.13) in a project-local environment (ADR-0002).
- **Repository:** `source` is the single git repository; `sandbox` is Claude's uncommitted scratch workspace; `staging` and `production` are clones of tagged commits of `source` (ADR-0001).
- **Per-state variation lives only in:** `adapters/<state>/` plus `config/states/<state>.yaml`.
- Candidate data sources (**to be verified in Phase 1**, licences and formats checked first): state ALKIS parcels, ATKIS/Basis-DLM, elevation models, CORINE/land cover, protected areas (BfN), OpenStreetMap substations and lines, Marktstammdatenregister for turbines.

---

### 4.1 AI agent (last phase, nice-to-have)

The agent **orchestrates and explains; it never computes routes or costs itself.** All numbers come from deterministic `cabler` tools, so results stay reproducible and the agent cannot invent them.

| Level | Capability | Control |
|---|---|---|
| L1 Assistant | Explain results ("why was substation X chosen?"), data-quality help, atlas and report text | Read-only database role (`cabler_ro`) |
| L2 Operator | Run data acquisition and ingestion, other pipeline stages and what-if scenarios, compare against the baseline | Asks Paul before any write, long job or costly step |
| L3 Autonomous pipeline | "Run the whole thing for state X" from data acquisition to atlas | Supervised: stops at approval gates for data downloads (licences), writes to `core` or `results`, anything in production, and API spend above a set budget |

Honest limits: a data download from a state portal involves licence terms and Paul's approval; weights and cost parameters that need expert judgement are proposed by the agent with sources and confirmed by Paul; research claims are never made by the agent.

Design rules:
- Tool layer first: typed tools with JSON schemas, wrapping the existing Python functions.
- **Data acquisition and ingestion are agent tools from the start**: source discovery for a state, licence and format check, download from an allow-listed host, checksum, ingest into `raw`, validation, lineage report. New sources and every download need Paul's approval; downloaded files are never executed; every file is checksummed and recorded in `meta`.
- Every tool call, input, output and answer is logged with the run ID, so any statement can be traced to a database row.
- **Evaluation suite**: fixed questions and scenarios with expected tool calls and expected numbers; checks that the agent calls the right tool and never states a number the tools did not return.
- The API key lives only in the gitignored `env/*.env` file, supplied by Paul. Spend is capped per run.
- Interfaces: command line first, then a chat panel in the web app, both using the same agent core.
- SDK choice (Claude Agent SDK or the plain API tool loop) is decided in an ADR when the phase starts.

## 5. Environments and promotion gates

All environments run locally on Paul's machine, separated logically. Local PostgreSQL service on 5432 is not touched.

| Env | Location | Database | Purpose |
|---|---|---|---|
| sandbox | `~/projects/cabler/sandbox` (scratch workspace, **never committed**) | Docker, port 5441, disposable | Claude builds and experiments |
| source | `~/projects/cabler/source` (the git repository) | none | Source of truth: only vetted, promoted code is committed and tagged |
| staging | `~/projects/cabler/staging` (clone of a tag) | Docker, port 5442, snapshot of real data | Full test of the release candidate |
| production | `~/projects/cabler/production` (clone of a tag) | Docker, port 5443, backed up | Tagged, immutable releases only |
| development | `~/projects/cabler/development` (own git repository) | Docker, port 5444 | Paul's hands-on implementation of each phase, reviewed against the production result |

All paths are inside WSL2 Ubuntu 24.04 (D9). Windows reaches the files at `\\wsl.localhost\Ubuntu\home\geodevops\projects\cabler`.

### Gate checklist (every phase must pass before promotion)
1. Unit, integration and data-validation tests green in sandbox.
2. Lint and type checks clean; migrations apply from an empty database.
3. Clean-room rebuild on staging passes the same tests on real data.
4. Phase docs and ADRs updated; vetted files promoted from sandbox into `source`, committed and tagged.
5. Promoted to production; smoke test passes.
6. **Implementation review** (section 6) completed.

---

## 6. Implementation and review (per phase)

1. **Design notes:** purpose of the phase and its key idea.
2. **Incremental build:** the phase is implemented in small steps in the `development` environment, each step run immediately.
3. **Checkpoints:** each step has an expected output, compared with the production result.
4. **Phase test:** the implementation passes the same tests as production.
5. **Review notes:** pitfalls, alternatives, and behaviour at larger scale.

The 4-week plan assumes the `development` implementation runs **one phase behind** the sandbox build and overlaps the next phase. The last days of week 4 are reserved for catch-up.

## 7. Phases

| Phase | Scope | Key deliverables | Exit criteria |
|---|---|---|---|
| **P0 Foundations** | Problem formalisation, literature scan, metrics, repo, tooling, environments, check ArcGIS Spatial Analyst licence | Repo skeleton, CI, Docker environments, ADR-001..005, literature table | `make setup` works from scratch; CI green |
| **P1 Data** | Acquire NRW + HH data (grid, wind units, terrain, land cover, protected areas, **cadastral parcels**), adapters, schema, validation | PostGIS schema + migrations, adapters, terrain catalogue, core layer with review step, data dictionary, validation reports | All layers load, valid, CRS-correct, lineage recorded |
| **P2 Cost surface** | Criteria, hard barriers, soft costs, weights, sensitivity | Tiled COG cost surfaces, config-driven builder, sensitivity report | Reproducible build; unit tests on reclass logic |
| **P3 Baseline routing** | Raster least-cost routing and Spatial Analyst parity | Routing engine v1, ArcGIS adapter, benchmark R5 | Route cost within agreed tolerance of Spatial Analyst |
| **P4 Cable cost & network** | R1: cost model, capacity tiers, crossings, assignment to substations | Cost model, optimiser, per-route cost breakdown | Costs reconcile with independent hand calculations |
| **P5 Research core** | R2 parcel graph, R3 Monte Carlo | Parcel-edge routing, easement cost, uncertainty maps, experiment notebooks | Hypotheses tested with documented results |
| **P6 Digitised routes** | F4: price and compare user routes | Import, validate and score tool | Compared against optimum on test routes |
| **P7 Delivery** | Atlas, web app, 3D | Auto-generated atlas, web app, 3D scene | One command regenerates all outputs |
| **P8 Hardening & scale** | Performance, **third-state acceptance test**, docs, report | Release 1.0, runbook, final report | Third state added with no core change |
| **P9 Agent (optional, last)** | F8: tool layer, data acquisition and ingestion agent, L1 and L2 agent, command line, web chat panel, evaluation suite; L3 supervised end-to-end run as the stretch | Agent core, tools, evaluation suite, CLI, chat panel, audit log | Evaluation suite passes; agent reproduces a stored result without inventing numbers. Starts only after Release 1.0 |

### 7.1 Closing P1 (agreed 2026-11-15)
P1 is finished when three releases are done; each is built and tested in the sandbox, promoted, and
then implemented by hand like every phase.

| Release | Content | Done when |
|---|---|---|
| v0.22.0 | Validation and the exit check: one table-driven check over every layer (geometry, CRS, validity, lineage, licence, verdict), a verdict for the wind unit register, stored reports, `make exit-check` | The exit check passes on the sandbox data; seeded defects are each found by a test |
| v0.23.0 | Data dictionary: a comment on every table and column, `make dictionary` writes `docs/data-dictionary.md`, a test fails for an undocumented column | The dictionary is current and complete |
| v0.24.0 | Three benchmark sites of about 10 x 10 km (NRW farmland, NRW hilly forest, Hamburg urban), chosen by a stored rule, approved by a person, exported as one package for ArcGIS Pro, QGIS and the engine | Three approved sites with a checksummed package each |

Staging and production keep only the schema until the first release that needs their data (decided
at the start of P2). The exit check fails on errors and lists warnings.

**Status 2026-12-04: P1 is done.** The three releases are out. The final exit check passed on the
sandbox data with 0 errors and 21 warnings (check run 41). The three benchmark sites were approved
by a person and each has a checksummed package (`docs/benchmark-sites.md`, ADR-0030):

| Profile | Square | Place |
|---|---|---|
| NRW farmland | `E0331N5621_10k` | Vettweiß, Zülpich plain |
| NRW hilly forest | `E0304N5613_10k` | Hürtgenwald, Eifel |
| Hamburg urban | `E0562N5931_10k` | Hamburg centre, Alster to the harbour |

### 7.2 Schedule to 3 January 2027 (agreed 2026-12-08)
The phases from P2 on are delivered as eight releases. Each is built and tested in the sandbox,
promoted to staging and production, and then implemented by hand. Should and Could items are
taken only if time remains; a cut drops optional items, never a quality gate.

| Release | Content | Dates |
|---|---|---|
| v0.25.0 | Routing data: land use and buildings (ALKIS), water law, nature parks and biosphere zones, OSM road, rail and water lines, own constraints (ADR-0031) | Dec 9 – 11 |
| v0.26.0 | Cost surface: 2 m with a pyramid and a complexity score; accepts any area in NRW and Hamburg (a wind farm and a substation, or a drawn area), tested on at least one area that is not a benchmark site (ADR-0031; built 2026-12-12) | Dec 12 – 14 |
| v0.27.0 | Routing: A* and Dijkstra (Numba), cost-band corridor for the hybrid, Spatial Analyst benchmark R5, resolution study (2, 10 and 25 m and the hybrid on the three sites; 1 m on the farmland site), sensitivity of three factors (ADR-0032; built 2026-12-13) | Dec 15 – 18 |
| v0.28.0 | Cable cost model R1 | Dec 19 – 21 |
| v0.29.0 | Parcel-edge routing R2 | Dec 22 – 27 |
| v0.30.0 | Costing of digitised routes | Dec 28 – 29 |
| v0.31.0 | QGIS atlas | Dec 30 – 31 |
| v0.32.0 | Third state, hardening, final report, and a random check: about ten random 10 km squares per state, summary numbers only | Jan 1 – 3 |

The three benchmark sites are a purposive sample: they test the method on three kinds of terrain.
The random check of v0.32.0 shows how far the results carry to the rest of each state. Section 8
is the original four-week plan and is kept for the record.

---

## 8. Timeline (4 weeks)

| Week | Dates | Work |
|---|---|---|
| 1 | Nov 9 – 15 | P0 Foundations, P1 Data |
| 2 | Nov 16 – 22 | P2 Cost surface, P3 Baseline routing + Spatial Analyst benchmark |
| 3 | Nov 23 – 29 | P4 Cable cost and network, P5 Research core (parcel graph first, Monte Carlo reduced), P6 Digitised routes |
| 4 | Nov 30 – Dec 6 | P7 Delivery (QGIS atlas, then web app), P8 Hardening and third-state test, implementation catch-up. **P9 Agent only if time remains.** |

The agent never competes with the Must and Should items. Its tool layer is a design rule for P1 to P6 (cheap), but building it is the very last step.

### Honest scoping
Everything above in 4 weeks, solo, with a hands-on implementation of every phase, is very aggressive: roughly two phases per week. The only way it holds is by compressing depth, not by dropping quality gates. Priority so a cut is controlled and not accidental:

| Tier | Items |
|---|---|
| **Must** | P0–P4 (compact versions), benchmark R5, parcel-edge routing (core version), digitised-route costing, QGIS atlas, third-state scalability test |
| **Should** | R3 uncertainty analysis (reduced run count), web app, ArcGIS Pro atlas |
| **Could** | 3D visualisation, R4 multi-objective, **AI agent (P9, last)**: L1 and L2 first, L3 supervised end-to-end run as a stretch |

If a phase slips, the Could tier goes first. This is reviewed at each gate.

---

## 9. Risks

| Risk | Mitigation |
|---|---|
| Spatial Analyst licence unavailable | Licence confirmed by Paul; P0 still verifies `arcpy.CheckExtension("Spatial")` on this machine |
| Data licences, formats, or availability differ per state | Verify in P1 before committing the adapter design |
| Nationwide scale exceeds memory | Tiling and coarse-to-fine from the start, not retrofitted |
| arcpy, ArcGIS Pro and QGIS live on Windows | The ArcGIS and QGIS adapters run on Windows and read the same database over localhost; benchmark results are exported as files so the Linux engine and Spatial Analyst can be compared offline. ArcGIS Pro installation currently needs a repair (corrupted Python files) |
| WSL specifics (disk I/O on `/mnt/d`, Docker integration) | Project lives on the Linux filesystem; Docker runs through Docker Desktop's WSL integration, already working |
| Cost parameters (cable, trenching) are assumptions | Parameterised in config, sourced and cited, covered by sensitivity analysis |
| Timeline | Tiering above; gate reviews |

---

## 10. Status of open items
1. Workflow approved by Paul, with the 4-week and QGIS changes (this version).
2. Spatial Analyst licence confirmed by Paul; machine check happens in P0.
3. Folder and git repository creation in `D:\Project_Gis`: covered by the approval of this document.
4. Cadastral parcels (ALKIS, without owner data) are part of Phase 1 (decided 2026-11-09). NRW: 53
   district files, dl-de/zero-2-0; Hamburg: one exchange file, dl-de/by-2-0 with credit. See ADR-0019.
