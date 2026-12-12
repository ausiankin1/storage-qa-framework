#!/usr/bin/env bash
# =============================================================================
# setup_lvm_iscsi.sh - развёртывание плоскости данных узла хранения (идемпотентно)
#
#   разреженные образы  ->  loop-устройства (losetup) = "физические диски"
#   loop-устройства     ->  LVM PV -> VG              = "дисковая группа / пул"
#   VG                  ->  LV "nfs_share" (raid1, если доступен dm-raid)
#                           смонтирован в /exports/share и экспортирован по NFS
#   свободные экстенты VG -> LUN, создаваемые storage-agent по запросу (iSCSI)
#
# Повторный запуск подключает существующие образы, а не создаёт их заново,
# поэтому данные переживают перезапуск контейнера (образы лежат в именованном томе).
# =============================================================================
set -Eeuo pipefail

DISK_DIR="${DISK_DIR:-/var/lib/storage-disks}"
DISK_COUNT="${DISK_COUNT:-3}"
DISK_SIZE_MB="${DISK_SIZE_MB:-1024}"
VG_NAME="${VG_NAME:-vg_storage}"
NFS_LV="${NFS_LV:-nfs_share}"
NFS_SIZE_MB="${NFS_SIZE_MB:-256}"
NFS_FS="${NFS_FS:-ext4}"
NFS_EXPORT_DIR="${NFS_EXPORT_DIR:-/exports/share}"
RAID_MODE="${RAID_MODE:-auto}"          # auto | raid1 | linear

LVM_CFG='activation{udev_sync=0 udev_rules=0 verify_udev_operations=1} devices{obtain_device_list_from_udev=0}'
export DM_DISABLE_UDEV=1 LVM_SUPPRESS_FD_WARNINGS=1

log()  { printf '%s [setup] %s\n' "$(date -Is)" "$*"; }

# Без udev LVM может гоняться с собственным созданием dm-узла при затирании нового LV
# ("Device open 252:0 has no path names"). Создаём с -Wn -Zn, создаём узлы,
# а затем сами обнуляем заголовок LV.
prepare_new_lv() {
    local dev="/dev/$1"
    "vgmknodes" --config "$LVM_CFG" "${1%%/*}" >/dev/null 2>&1 || true
    for _ in $(seq 1 50); do [[ -b "$dev" ]] && break; sleep 0.1; done
    [[ -b "$dev" ]] || die "device node $dev did not appear"
    wipefs -aq "$dev"
    dd if=/dev/zero of="$dev" bs=1M count=1 oflag=direct conv=fsync status=none
}
die()  { log "FATAL: $*"; exit 1; }
lvmc() { local cmd=$1; shift; "$cmd" --config "$LVM_CFG" "$@"; }
trap 'die "line $LINENO: command failed: $BASH_COMMAND"' ERR

require_privileges() {
    [[ -e /dev/loop-control ]] || die "/dev/loop-control missing - run the container with --privileged and -v /dev:/dev"
    [[ -w /dev/kmsg ]] || log "WARN: /dev/kmsg not writable; daemon->dmesg correlation disabled"
    # Некоторые ядра ВМ (например, OrbStack) поставляют ext4/xfs модулями, которые не грузятся при mount автоматически.
    for mod in dm_mod loop ext4 xfs; do modprobe "$mod" 2>/dev/null || true; done
    grep -qw ext4 /proc/filesystems || die "host kernel has no ext4 support"
}

# dm-таблицы и loop-устройства живут в ядре хоста и переживают контейнер.
# Таблица, оставшаяся от аварийного/нечистого прогона, может быть устаревшей (например, target "error")
# и удерживает свои loop-устройства, которые автоочищаются в момент исчезновения таблицы.
# Поэтому СНАЧАЛА удаляем неиспользуемые устаревшие таблицы, ждём завершения автоочистки loop
# и только потом подключаем/переиспользуем loop-устройства.
cleanup_stale_dm() {
    local found=0
    while IFS=: read -r name open; do
        [[ -n "$name" ]] || continue
        found=1
        if [[ "$open" == 0 ]]; then
            log "removing stale dm table $name ($(dmsetup table "$name" | awk '{print $3}'))"
            dmsetup remove "$name" || true
        else
            die "dm device $name is still open (open=$open) by another mount namespace - refusing to continue"
        fi
    done < <(dmsetup info -c --noheadings -o name,open 2>/dev/null | awk -v p="${VG_NAME}-" 'index($1, p) == 1')
    [[ $found == 1 ]] && sleep 1   # let deferred loop auto-clear complete
    return 0
}

attach_disks() {
    mkdir -p "$DISK_DIR"
    LOOP_DEVS=()
    for i in $(seq 0 $((DISK_COUNT - 1))); do
        local img="$DISK_DIR/disk${i}.img" dev
        if [[ ! -f "$img" ]]; then
            log "creating sparse disk image $img (${DISK_SIZE_MB} MiB)"
            truncate -s "${DISK_SIZE_MB}M" "$img"
        fi
        dev="$(losetup -j "$img" | cut -d: -f1 | head -n1)"
        if [[ -z "$dev" ]]; then
            dev="$(losetup --find --show --direct-io=on "$img" 2>/dev/null || losetup --find --show "$img")"
            log "attached $img -> $dev"
        else
            log "reusing $img -> $dev"
        fi
        LOOP_DEVS+=("$dev")
    done
    echo "${LOOP_DEVS[*]}" > /run/storage-loop-devices
}

create_vg() {
    if lvmc vgs "$VG_NAME" >/dev/null 2>&1; then
        log "VG $VG_NAME already present - re-activating"
        lvmc vgchange -ay "$VG_NAME" >/dev/null
        lvmc vgmknodes "$VG_NAME" >/dev/null 2>&1 || true
        return
    fi
    # /dev - это devtmpfs хоста: без udev никто не удаляет /dev/<vg> при деактивации,
    # а vgcreate отказывается работать, если он есть. Удалять безопасно - LVM говорит, что VG нет.
    if [[ -d "/dev/$VG_NAME" ]]; then
        log "removing stale /dev/$VG_NAME left by an earlier run"
        rm -rf "/dev/$VG_NAME"
    fi
    for dev in "${LOOP_DEVS[@]}"; do
        lvmc pvs "$dev" >/dev/null 2>&1 || lvmc pvcreate -y -ff "$dev" >/dev/null
    done
    lvmc vgcreate -y "$VG_NAME" "${LOOP_DEVS[@]}" >/dev/null
    log "created VG $VG_NAME on ${LOOP_DEVS[*]}"
}

create_nfs_lv() {
    if ! lvmc lvs "$VG_NAME/$NFS_LV" >/dev/null 2>&1; then
        local mode="$RAID_MODE"
        if [[ "$mode" == auto ]]; then
            if modprobe dm_raid 2>/dev/null || grep -qw raid /proc/devices 2>/dev/null || dmsetup targets | grep -q '^raid'; then
                mode=raid1
            else
                mode=linear
            fi
        fi
        if [[ "$mode" == raid1 ]] && lvmc lvcreate -y -W n -Z n --type raid1 -m 1 -n "$NFS_LV" -L "${NFS_SIZE_MB}M" "$VG_NAME" >/dev/null 2>&1; then
            log "created RAID1 LV $VG_NAME/$NFS_LV"
        else
            log "dm-raid unavailable - creating linear LV $VG_NAME/$NFS_LV"
            lvmc lvcreate -y -W n -Z n -n "$NFS_LV" -L "${NFS_SIZE_MB}M" "$VG_NAME" >/dev/null
        fi
        prepare_new_lv "$VG_NAME/$NFS_LV"
        # Немедленная инициализация: никакой поток ext4lazyinit не пишет в LV в фоне,
        # когда контейнер останавливается.
        local opts=()
        [[ "$NFS_FS" == ext4 ]] && opts=(-E lazy_itable_init=0,lazy_journal_init=0)
        "mkfs.$NFS_FS" -q "${opts[@]}" -L nfsshare "/dev/$VG_NAME/$NFS_LV" >/dev/null
    fi
    mkdir -p "$NFS_EXPORT_DIR"
    if ! mountpoint -q "$NFS_EXPORT_DIR"; then
        if ! mount "/dev/$VG_NAME/$NFS_LV" "$NFS_EXPORT_DIR" 2>/dev/null; then
            log "WARN: mount of $VG_NAME/$NFS_LV failed - running fsck (unclean shutdown?)"
            "fsck.$NFS_FS" -fy "/dev/$VG_NAME/$NFS_LV" || [[ $? -le 2 ]] || die "fsck could not repair $NFS_LV"
            mount "/dev/$VG_NAME/$NFS_LV" "$NFS_EXPORT_DIR"
        fi
    fi
    chmod 0777 "$NFS_EXPORT_DIR"
    log "NFS backing store mounted at $NFS_EXPORT_DIR"
}

configure_iscsi_target() {
    if ! tgtadm --lld iscsi --op show --mode sys >/dev/null 2>&1; then
        die "tgtd is not running"
    fi
    # Принимаем инициаторов только из сети данных (ACL задаются агентом для каждого таргета).
    tgtadm --lld iscsi --op update --mode sys --name State -v ready >/dev/null 2>&1 || true
    log "iSCSI target daemon ready"
}

main() {
    require_privileges
    cleanup_stale_dm
    attach_disks
    create_vg
    create_nfs_lv
    if [[ "${ISCSI_ENABLED:-1}" == 1 ]]; then
        configure_iscsi_target
    fi
    lvmc vgs -o vg_name,pv_count,lv_count,vg_size,vg_free "$VG_NAME"
    lvmc lvs -a -o lv_name,lv_size,segtype,lv_attr "$VG_NAME"
    log "storage provisioning complete"
}

main "$@"
