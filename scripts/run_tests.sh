#!/usr/bin/env bash
# Запускает один уровень тестов в клиентском контейнере и копирует отчёты обратно.
#
# использование: scripts/run_tests.sh <smoke|regression|fault_injection|audit|full|unit> [доп. аргументы pytest]
#   LOCAL=1 scripts/run_tests.sh smoke --target-host 10.0.0.5   # запустить pytest на этой машине
source "$(dirname "$0")/lib.sh"

SUITE="${1:-smoke}"; shift || true

case "$SUITE" in
    smoke)           MARKERS='smoke and not unit';                                      EXTRA=(-x --maxfail=3) ;;
    regression)      MARKERS='regression and not fault_injection and not unit and not order_last'; EXTRA=() ;;
    fault_injection) MARKERS='fault_injection and not unit';                            EXTRA=() ;;
    audit)           MARKERS='order_last';                                              EXTRA=() ;;
    full)            MARKERS='not unit';                                                EXTRA=() ;;
    unit)            MARKERS='unit';                                                    EXTRA=() ;;
    *) die "unknown suite '$SUITE'" ;;
esac

PYTEST_ARGS=(-m "$MARKERS" ${EXTRA[@]+"${EXTRA[@]}"}
             --junitxml="/artifacts/junit-${SUITE}.xml" -o junit_suite_name="storage-qa-${SUITE}"
             --alluredir=/artifacts/allure-results "$@")

if [[ "${LOCAL:-0}" == 1 ]]; then
    PYTEST_ARGS=("${PYTEST_ARGS[@]/\/artifacts/$ARTIFACTS}")
    log "running '$SUITE' locally: pytest ${PYTEST_ARGS[*]}"
    cd "$ROOT_DIR" && exec python -m pytest --artifacts-dir="$ARTIFACTS" "${PYTEST_ARGS[@]}"
fi

log "running '$SUITE' in client container (markers: $MARKERS)"
set +e
compose exec -T client python -m pytest --artifacts-dir=/artifacts "${PYTEST_ARGS[@]}"
rc=$?
set -e
compose cp client:/artifacts/. "$ARTIFACTS/" >/dev/null 2>&1 || warn "could not copy artifacts from client"
# код выхода pytest 5 = тесты не собраны (например, все пропущены проверкой возможностей) - не ошибка
[[ $rc -eq 5 ]] && { warn "no tests selected for '$SUITE'"; rc=0; }
log "suite '$SUITE' finished with exit code $rc"
exit $rc
