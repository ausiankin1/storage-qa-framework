#!/usr/bin/env bash
# =============================================================================
# teardown_storage.sh - освобождает ресурсы уровня ядра, занятые узлом хранения
#
# Loop-устройства, таблицы device-mapper и iSCSI-таргеты принадлежат ядру *хоста*,
# а не контейнеру. Если не освободить их при остановке, они утекут
# в следующий прогон (и на общий CI-агент). Вызывается из обработчика
# SIGTERM в entrypoint и из scripts/teardown.sh.
# =============================================================================
set -uo pipefail

VG_NAME="${VG_NAME:-vg_storage}"
NFS_EXPORT_DIR="${NFS_EXPORT_DIR:-/exports/share}"
DISK_DIR="${DISK_DIR:-/var/lib/storage-disks}"
WIPE="${1:-}"   # --wipe also deletes the disk images
LVM_CFG='activation{udev_sync=0 udev_rules=0} devices{obtain_device_list_from_udev=0}'
export DM_DISABLE_UDEV=1

log() { printf '%s [teardown] %s\n' "$(date -Is)" "$*"; }

log "stopping services"
/usr/local/sbin/svc stop storage-agent 2>/dev/null
/usr/local/sbin/svc stop ganesha 2>/dev/null

if command -v tgtadm >/dev/null && tgtadm --lld iscsi --op show --mode sys >/dev/null 2>&1; then
    for tid in $(tgtadm --lld iscsi --op show --mode target | awk '/^Target [0-9]+:/{sub(":","",$2); print $2}'); do
        log "removing iSCSI target tid=$tid"
        tgtadm --lld iscsi --op delete --force --mode target --tid "$tid" || true
    done
fi
# tgtd игнорирует SIGTERM, пока считает себя "ready" (svc ждёт 15 с и шлёт SIGKILL);
# переводим его в offline и просим завершиться, чтобы время на остановку ушло на стек хранения.
tgtadm --op update --mode sys --name State -v offline >/dev/null 2>&1 || true
tgtadm --op delete --mode system >/dev/null 2>&1 || true
/usr/local/sbin/svc stop tgtd 2>/dev/null

# Чистое размонтирование с повторами. НИКОГДА не делать ленивый umount с последующим
# принудительным удалением dm-таблицы: ФС ещё сбрасывает данные, а `dmsetup remove --force`
# подменяет LV на target "error" -> прерывание журнала / потеря данных (видели в первом живом прогоне).
sync
for mnt in $(awk -v vg="/dev/mapper/${VG_NAME}-" 'index($1, vg) == 1 {print $2}' /proc/mounts) "$NFS_EXPORT_DIR"; do
    mountpoint -q "$mnt" 2>/dev/null || continue
    log "unmounting $mnt"
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        umount "$mnt" 2>/dev/null && break
        fuser -km "$mnt" >/dev/null 2>&1 || true   # kill stragglers holding the mount
        sleep 1
    done
    mountpoint -q "$mnt" && log "ERROR: $mnt still busy - leaving it mounted rather than corrupting it"
done

# Обычно LV освобождается сразу после возврата из umount. В OrbStack монтирования контейнера
# также удерживает собственный процесс-менеджер OrbStack (`scon`, вне этого PID-пространства)
# до выхода контейнера; тогда работу на хосте завершает scripts/teardown.sh.
# Ждём недолго, чтобы не сжечь всё время, отведённое на остановку.
open_count() { dmsetup info -c --noheadings -o name,open 2>/dev/null | awk -F: -v p="${VG_NAME}-" 'index($1, p) == 1 {s += $2} END {print s + 0}'; }
for i in $(seq 1 20); do
    [[ "$(open_count)" == 0 ]] && break
    sleep 0.5
done
log "LV open count before deactivation: $(open_count) (waited $((i / 2))s)"

if vgs --config "$LVM_CFG" "$VG_NAME" >/dev/null 2>&1; then
    log "deactivating VG $VG_NAME"
    for _ in 1 2 3 4 5; do
        vgchange --config "$LVM_CFG" -an "$VG_NAME" >/dev/null 2>&1 && break
        sleep 1
    done
    dmsetup info -c --noheadings -o name,open 2>/dev/null | awk -v p="${VG_NAME}-" 'index($1, p) == 1' \
        | while IFS=: read -r name open; do
            log "WARN: $name still open (open=$open) - pinned outside this container; host-side teardown will remove it"
        done
    # udev нет: сами удаляем каталог /dev для VG, когда в нём ничего не активно
    dmsetup info -c --noheadings -o name 2>/dev/null | grep -q "^${VG_NAME}-" || rm -rf "/dev/${VG_NAME}"
fi

for img in "$DISK_DIR"/disk*.img; do
    [[ -f "$img" ]] || continue
    for dev in $(losetup -j "$img" | cut -d: -f1); do
        log "detaching $dev ($img)"
        losetup -d "$dev" || true
    done
    [[ "$WIPE" == "--wipe" ]] && rm -f "$img"
done
log "done"
