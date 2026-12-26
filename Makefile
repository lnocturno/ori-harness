.PHONY: help lint test
.DEFAULT_GOAL := help

help:
	@echo "lint  Check instructions, links and Python code"
	@echo "test  Run the workflow and runner suites"

lint:
	bin/harness_lint
	uvx --from ruff==0.12.8 ruff check --no-cache --config ruff.toml bin/ori bin/harness_lint ori projects tools tests integrations install.py run_tests.py

test:
	uv run --no-project --with-requirements requirements.txt --python python3 -- python3 -B run_tests.py
