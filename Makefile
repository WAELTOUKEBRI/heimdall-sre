.DEFAULT_GOAL := help
SHELL := /bin/bash

.PHONY: help tools up llm-relay verify demo demo-verify incidents diagnose status creds down test lint

help: ## Show the available targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  \033[1m%-12s\033[0m %s\n", $$1, $$2}'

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

test: ## Lint and test the Python code (demo app and Heimdall)
	@for dir in demo/url-shortener services/heimdall; do \
	  (cd $$dir && ruff check . && ruff format --check . && python3 -m pytest -q) || exit 1; \
	done

lint: ## Lint shell scripts and YAML
	@shellcheck -x scripts/*.sh scripts/ci/*.sh demo/url-shortener/scripts/*.sh
	@yamllint --strict .
