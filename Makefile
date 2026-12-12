# Точки входа для разработчика. Внутри клиентского контейнера ARTIFACTS=/artifacts.
ARTIFACTS ?= artifacts
PY ?= python
SHELL_SCRIPTS := $(wildcard scripts/*.sh) docker/storage-target/*.sh docker/client/*.sh docker/common/svc

.PHONY: help up down logs shell lint typecheck unit smoke regression fault full test bug-1427-fixed

help:            ## list targets
	@grep -E '^[a-z0-9-]+:.*##' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-16s %s\n", $$1, $$2}'

up:              ## build and start the testbed
	docker compose up -d --build && scripts/wait_for_sut.sh 240

down:            ## stop the testbed and release kernel resources
	scripts/teardown.sh

logs:            ## follow SUT logs
	docker compose logs -f storage-target client

shell:           ## shell in the client/test-runner container
	docker compose exec client bash

lint:            ## ruff + bash syntax (+ shellcheck when installed)
	$(PY) -m ruff check storage_qa_framework tests docker/storage-target/storage-agent
	@for f in $(SHELL_SCRIPTS); do bash -n $$f || exit 1; done
	@if command -v shellcheck >/dev/null; then shellcheck -S warning $(SHELL_SCRIPTS); fi

typecheck:       ## mypy --strict on the framework
	$(PY) -m mypy && $(PY) -m mypy tests

unit:            ## framework + agent unit tests (no SUT)
	$(PY) -m pytest tests/unit -m unit --junitxml=$(ARTIFACTS)/junit-unit.xml --artifacts-dir=$(ARTIFACTS)

smoke:           ## smoke tier against the running testbed
	scripts/run_tests.sh smoke
regression:      ## regression tier
	scripts/run_tests.sh regression
fault:           ## network fault-injection tier
	scripts/run_tests.sh fault_injection
full:            ## everything
	scripts/run_tests.sh full

bug-1427-fixed:  ## recreate the agent with the BUG-1427 fix and re-run its regression test
	STORAGE_AGENT_PATCH_BUG_1427=1 docker compose up -d --force-recreate storage-target
	scripts/wait_for_sut.sh 240
	scripts/run_tests.sh regression -k test_resize_under_active_io_does_not_leak_volume_lock
