.PHONY: help lint test
.DEFAULT_GOAL := help

help:
	@echo "lint  Check instructions, links and Python code"
	@echo "test  Run the workflow and runner suites"

lint:
	workflow/harness_lint
	uvx --from ruff==0.12.8 ruff check --no-cache --config workflow/ruff.toml workflow ori projects tools tests integrations install.py run_tests.py

test:
	python3 -B run_tests.py
