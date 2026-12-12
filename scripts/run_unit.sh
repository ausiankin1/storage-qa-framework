#!/usr/bin/env bash
# Статические проверки + unit-тесты в одноразовом клиентском контейнере (без SUT и привилегий).
# Используется docker cp вместо bind-монтирования, чтобы работало и тогда, когда сам Jenkins
# запущен в контейнере и обращается к демону хоста (пути там бы не разрешились).
source "$(dirname "$0")/lib.sh"

name="${COMPOSE_PROJECT_NAME}-unit-$$"
set +e
compose run --name "$name" --no-deps -T --entrypoint "" client \
    sh -c 'make lint typecheck unit ARTIFACTS=/artifacts'
rc=$?
set -e
docker cp "$name:/artifacts/." "$ARTIFACTS/" >/dev/null 2>&1 || warn "no unit artifacts"
docker rm -f "$name" >/dev/null 2>&1 || true
exit $rc
