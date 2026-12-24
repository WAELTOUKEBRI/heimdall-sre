.DEFAULT_GOAL := help
SHELL := /bin/bash

.PHONY: help tools up llm-relay verify demo demo-verify demo-reset chaos benchmark benchmark-report benchmark-publish incidents diagnose status creds down test lint

help: ## Show the available targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  \033[1m%-17s\033[0m %s\n", $$1, $$2}'

tools: ## Install kind, kubectl and helm (pinned, checksum-verified) into ~/.local/bin
	@scripts/install-tools.sh

up: ## Create the lab: kind, Gitea, Argo CD, monitoring and the demo app
	@scripts/bootstrap.sh

llm-relay: ## Let Heimdall reach Ollama on the host (systemd service, asks for sudo)
	@scripts/llm-relay.sh install

verify: ## Run the end-to-end checks against the running lab
	@scripts/verify.sh

demo: ## Break Redis on purpose: Heimdall diagnoses it and opens a pull request
	@scripts/demo-incident.sh

demo-verify: ## After merging Heimdall's pull request: replay the load, see the verdict
	@scripts/demo-verify.sh

demo-reset: ## Before another make demo: Redis memory limit back to 256Mi on main
	@python3 chaos/lab.py reset-redis

chaos: ## Run one Chaos Lab scenario: make chaos SCENARIO=bad-image RUNS=3 (no SCENARIO: the list)
	@python3 chaos/lab.py $(if $(SCENARIO),run $(SCENARIO) --runs $(or $(RUNS),1),list)

benchmark: ## Run every Chaos Lab scenario RUNS times (default 1, about 15 min each)
	@python3 chaos/lab.py all --runs $(or $(RUNS),1)

benchmark-report: ## Write docs/benchmark.md from chaos/results.jsonl
	@python3 chaos/lab.py report

benchmark-publish: ## Show chaos/results.jsonl in the console (make benchmark does it at the end)
	@python3 chaos/lab.py publish

incidents: ## List Heimdall's incidents
	@curl -fsS http://localhost:4000/api/v1/incidents | python3 -m json.tool

diagnose: ## Run the diagnosis of an incident again: make diagnose REF=INC-0005
	@scripts/diagnose.sh "$(REF)"

status: ## Show the Argo CD applications
	@kubectl -n argocd get applications.argoproj.io

creds: ## Print the lab credentials
	@cat .secrets/credentials.env

down: ## Delete the lab cluster
	@kind delete cluster --name heimdall

test: ## Lint and test the Python code (demo app, Heimdall, Chaos Lab)
	@for dir in demo/url-shortener services/heimdall chaos; do \
	  (cd $$dir && ruff check . && ruff format --check . && python3 -m pytest -q) || exit 1; \
	done

lint: ## Lint shell scripts and YAML
	@shellcheck -x scripts/*.sh scripts/ci/*.sh demo/url-shortener/scripts/*.sh
	@yamllint --strict .
