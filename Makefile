# Developer shortcuts. Run `make help`.
# Recipes start with ">" instead of a tab (see .RECIPEPREFIX), so editors cannot break them.
.RECIPEPREFIX := >
SHELL := /bin/bash
PY := .venv/bin/python
ENV ?= dev

.DEFAULT_GOAL := help
.PHONY: help setup env db-up db-down db-psql db-reset migrate migrate-status sources register updates fetch load diff apply tiles catalogue validate review core windcore exit-check dictionary sites site-package cost cost-report route route-study benchmark-export benchmark-import queue evaluate places check test-int lock

help: ## show this help
> @grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-10s %s\n", $$1, $$2}'

setup: ## create .venv and install the package with dev tools
> python3 -m venv .venv
> $(PY) -m pip install --upgrade pip
> $(PY) -m pip install -e ".[dev]"

env: ## generate env/$(ENV).env with random passwords (ENV=dev|staging|production)
> $(PY) -m cabler.envgen $(ENV)

db-up: ## build and start the database of $(ENV)
> $(PY) -m cabler.dbctl up $(ENV)

db-down: ## stop the database of $(ENV) (data is kept)
> $(PY) -m cabler.dbctl down $(ENV)

db-psql: ## open psql inside the database container
> $(PY) -m cabler.dbctl psql $(ENV)

db-reset: ## DELETE the data of $(ENV) and start again
> $(PY) -m cabler.dbctl destroy $(ENV)
> $(PY) -m cabler.dbctl up $(ENV)

migrate: ## apply pending database migrations to $(ENV)
> $(PY) -m cabler.migrate up $(ENV)

migrate-status: ## show which migrations are applied on $(ENV)
> $(PY) -m cabler.migrate status $(ENV)

sources: ## list the data sources defined in config/sources
> $(PY) -m cabler.pipeline list

register: ## write sources and licences to the database of $(ENV)
> $(PY) -m cabler.pipeline register $(ENV)

updates: ## ask the publishers whether any source changed, without downloading ($(ENV))
> $(PY) -m cabler.pipeline check $(ENV)

fetch: ## download sources into snapshots: make fetch SOURCES=osm_hamburg [YES=1] ($(ENV))
> $(PY) -m cabler.pipeline fetch $(ENV) $(SOURCES) $(if $(YES),--yes,)

load: ## load fetched snapshots into the raw schema: make load SOURCES=osm_hamburg ($(ENV))
> $(PY) -m cabler.pipeline load $(ENV) $(SOURCES)

diff: ## compare loaded snapshots with their predecessors: make diff SOURCES=osm_hamburg ($(ENV))
> $(PY) -m cabler.pipeline diff $(ENV) $(SOURCES)

apply: ## apply diffed snapshots to the staging state: make apply SOURCES=osm_hamburg ($(ENV))
> $(PY) -m cabler.pipeline apply $(ENV) $(SOURCES)

tiles: ## fetch the tiles of an index source: make tiles SOURCES=nrw_dgm1 [YES=1] [LIMIT=5] ($(ENV))
> $(PY) -m cabler.pipeline tiles $(ENV) $(SOURCES) $(if $(YES),--yes,) $(if $(LIMIT),--limit $(LIMIT),)

catalogue: ## read the tile headers of terrain sources: make catalogue SOURCES=nrw_dgm1 ($(ENV))
> $(PY) -m cabler.pipeline catalogue $(ENV) $(SOURCES)

validate: ## judge applied snapshots, collect voltage hints: make validate SOURCES=osm_hamburg ($(ENV))
> $(PY) -m cabler.pipeline validate $(ENV) $(SOURCES)

review: ## substations without a tagged voltage, with evidence: make review SOURCES=osm_hamburg ($(ENV))
> $(PY) -m cabler.pipeline review $(ENV) $(SOURCES) $(if $(SUGGESTION),--suggestion $(SUGGESTION),)

core: ## build the core substations and their scenarios ($(ENV))
> $(PY) -m cabler.pipeline core $(ENV)

evaluate: ## measure the hint rules: leave-tag-out and audit labels ($(ENV))
> $(PY) -m cabler.pipeline evaluate $(ENV)

places: ## measure the places of substations and wind units against the boundaries ($(ENV))
> $(PY) -m cabler.pipeline places $(ENV)

windcore: ## build the core wind units: position quality and scenarios ($(ENV))
> $(PY) -m cabler.pipeline windcore $(ENV)

exit-check: ## judge every data layer, store the report, fail on an error ($(ENV))
> $(PY) -m cabler.pipeline exitcheck $(ENV)

dictionary: ## write docs/data-dictionary.md from the comments in the database ($(ENV))
> $(PY) -m cabler.pipeline dictionary $(ENV)

sites: ## survey the benchmark sites and show the proposals: make sites [LIST=1] ($(ENV))
> $(PY) -m cabler.pipeline sites $(ENV) $(if $(LIST),--list,)

site-package: ## write the package of the approved site: make site-package PROFILE=nrw_farmland ($(ENV))
> $(PY) -m cabler.pipeline site-package $(ENV) $(PROFILE)

cost: ## make the cost surface of an area: make cost AREA=site:nrw_farmland [WORKERS=8] ($(ENV))
> $(PY) -m cabler.pipeline cost $(ENV) $(AREA) $(if $(WORKERS),--workers $(WORKERS),)

cost-report: ## the newest cost areas with their figures and times ($(ENV))
> $(PY) -m cabler.pipeline cost-report $(ENV)

route: ## route a wind unit to its nearest substation: make route UNIT=SEE900860141953 [RES=hybrid] ($(ENV))
> $(PY) -m cabler.pipeline route $(ENV) $(UNIT) $(if $(RES),--res $(RES),) $(if $(WORKERS),--workers $(WORKERS),)

route-study: ## the resolution study of a site: make route-study SITE=nrw_farmland [SENSITIVITY=1|FINE=1] ($(ENV))
> $(PY) -m cabler.pipeline route-study $(ENV) $(SITE) $(if $(WORKERS),--workers $(WORKERS),) $(if $(SENSITIVITY),--sensitivity,) $(if $(FINE),--fine,)

benchmark-export: ## write the Spatial Analyst folder of a site: make benchmark-export SITE=nrw_farmland ($(ENV))
> $(PY) -m cabler.pipeline benchmark-export $(ENV) $(SITE)

benchmark-import: ## compare the Spatial Analyst routes of a site: make benchmark-import SITE=nrw_farmland ($(ENV))
> $(PY) -m cabler.pipeline benchmark-import $(ENV) $(SITE)

queue: ## substations a person should look at: make queue [TIER=A] [LIMIT=20] ($(ENV))
> $(PY) -m cabler.pipeline queue $(ENV) $(if $(TIER),--tier $(TIER),) $(if $(LIMIT),--limit $(LIMIT),)

check: ## lint, format check, type check, unit tests
> .venv/bin/poe check

test-int: ## database integration tests against $(ENV)
> CABLER_ENV=$(ENV) .venv/bin/poe test-int

lock: ## refresh the pinned dependency list
> mkdir -p requirements
> $(PY) -m pip freeze --exclude-editable > requirements/dev.lock
