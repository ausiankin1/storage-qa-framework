#!/usr/bin/env bash
# Ждёт, пока целевой узел, S3-шлюз и клиент станут healthy, а агент начнёт отвечать.
# использование: scripts/wait_for_sut.sh [таймаут_в_секундах]
source "$(dirname "$0")/lib.sh"

TIMEOUT="${1:-180}"
deadline=$(( SECONDS + TIMEOUT ))
for svc in storage-target s3 client; do
    while true; do
        state="$(health_of "$svc")"
        [[ "$state" == healthy ]] && { log "$svc: healthy"; break; }
        if [[ "$state" == unhealthy || "$state" == exited || $SECONDS -ge $deadline ]]; then
            compose logs --tail 80 "$svc" >&2 || true
            die "$svc not healthy (state=$state) after ${TIMEOUT}s"
        fi
        sleep 3
    done
done

compose exec -T client curl -fsS http://target-mgmt:8080/health | tee "$ARTIFACTS/sut-health.json"
echo
compose exec -T client sh -c 'sshpass -p "$SSH_PASSWORD" ssh -o StrictHostKeyChecking=no -o ConnectTimeout=5 \
    root@target-mgmt "lvs; tgtadm --lld iscsi --op show --mode sys | head -5"' || die "SSH to storage target failed"
log "SUT ready"
