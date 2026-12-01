.PHONY: help up down logs test local a1 a2 a3 a4 deps clean

URL ?= http://localhost:5000

help:           ## show this help
	@grep -E '^[a-z0-9]+:.*##' $(MAKEFILE_LIST) | sed 's/:.*##/\t/'

up:             ## build and start everything with Docker (balancer on :5000)
	docker compose up --build -d
	@echo "Try: curl '$(URL)/home?id=42'   and   curl $(URL)/rep"

down:           ## stop everything, including servers the balancer created
	-docker rm -f $$(docker ps -aq --filter label=lb.managed=true) 2>/dev/null
	docker compose down

logs:           ## follow the balancer's log
	docker compose logs -f load_balancer

deps:           ## install test + analysis dependencies (not needed to run the system)
	pip install -r requirements-dev.txt

test: deps      ## run the unit + integration tests (no Docker needed)
	python -m pytest tests -v

local:          ## run balancer + 3 servers as plain processes (no Docker)
	python scripts/run_local.py

a1:             ## A-1: load distribution across the current servers
	python scripts/analysis_a1.py --url $(URL)

a2:             ## A-2: automatic scaling test N=2..6 (needs the balancer to be able to spawn servers)
	python scripts/analysis_a2.py --url $(URL)

a3:             ## A-3: kill a server under load (docker mode; see README for local mode)
	python scripts/analysis_a3.py --url $(URL) --kill-cmd "docker kill {name}"

a4:             ## A-4: offline hash-function / virtual-node / resize experiments
	python scripts/analysis_a4.py

clean:          ## remove generated caches
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
	rm -rf .pytest_cache
