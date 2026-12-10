.DEFAULT_GOAL := help
SHELL := /bin/bash

.PHONY: help tools up verify status creds down test lint

help: ## Show the available targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  \033[1m%-8s\033[0m %s\n", $$1, $$2}'

tools: ## Install kind, kubectl and helm (pinned, checksum-verified) into ~/.local/bin
	@scripts/install-tools.sh

up: ## Create the lab: kind, Gitea, Argo CD, monitoring and the demo app
	@scripts/bootstrap.sh

verify: ## Run the end-to-end checks against the running lab
	@scripts/verify.sh

status: ## Show the Argo CD applications
	@kubectl -n argocd get applications.argoproj.io

creds: ## Print the lab credentials
	@cat .secrets/credentials.env

down: ## Delete the lab cluster
	@kind delete cluster --name heimdall

test: ## Lint and test the demo app
	@cd demo/url-shortener && ruff check . && ruff format --check . && python3 -m pytest -q

lint: ## Lint shell scripts and YAML
	@shellcheck -x scripts/*.sh scripts/ci/*.sh demo/url-shortener/scripts/*.sh
	@yamllint --strict .
