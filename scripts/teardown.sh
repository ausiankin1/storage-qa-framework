#!/usr/bin/env bash
# Останавливает стенд и следит, чтобы ресурсы ядра не утекли на хост.
# использование: scripts/teardown.sh [--keep-volumes]
source "$(dirname "$0")/lib.sh"
set +e

KEEP_VOLUMES="${1:-}"

log "stopping storage-target (SIGTERM -> teardown_storage.sh releases loop/dm/tgt)"
compose stop -t 90 storage-target
# сохраняем лог остановки из контейнера: контейнер сейчас будет удалён
mkdir -p "$ARTIFACTS/env"
compose logs --no-color --tail 60 storage-target > "$ARTIFACTS/env/storage-target-shutdown.log" 2>&1
grep -E "\[teardown\]" "$ARTIFACTS/env/storage-target-shutdown.log" | tail -12 >&2 || true
if [[ "$KEEP_VOLUMES" == "--keep-volumes" ]]; then
    compose down --remove-orphans
else
    compose down -v --remove-orphans
fi

# Страховка: loop-устройства и dm-таблицы - объекты ядра хоста, они переживают контейнеры.
log "checking for leaked loop devices and device-mapper tables"
# Используем образ целевого узла: в нём есть dmsetup/losetup (в чистом ubuntu нет dmsetup,
# из-за чего в первом живом прогоне очистка dm молча пропускалась).
SAFETY_IMAGE="storage-qa/storage-target:latest"
docker image inspect "$SAFETY_IMAGE" >/dev/null 2>&1 || SAFETY_IMAGE="ubuntu:24.04"
docker run --rm --privileged -v /dev:/dev --entrypoint bash "$SAFETY_IMAGE" -c '
    dmsetup ls 2>/dev/null | awk "/^vg_storage-/{print \$1}" | while read -r t; do
        echo "removing leaked dm table $t"; dmsetup remove --retry "$t" || echo "  $t still open - left in place"; done
    # Путь к образу - "/var/lib/storage-disks/diskN.img", пока том существует, и
    # "/diskN.img (deleted)" после удаления тома compose - учитываем оба варианта.
    losetup -l -n -O NAME,BACK-FILE | awk "/(storage-disks)?\/disk[0-9]+\.img/{print \$1}" | while read -r d; do
        echo "detaching leaked $d"; losetup -d "$d"; done
    if [ -d /dev/vg_storage ] && ! dmsetup ls 2>/dev/null | grep -q "^vg_storage-"; then
        echo "removing stale /dev/vg_storage"; rm -rf /dev/vg_storage; fi
' || warn "leak check could not run"
log "teardown complete"
