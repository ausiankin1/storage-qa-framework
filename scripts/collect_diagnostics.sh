#!/usr/bin/env bash
# Диагностика уровня окружения после прогона пайплайна (диагностику по каждому тесту
# фреймворк сам собирает в artifacts/diagnostics/<test>/).
source "$(dirname "$0")/lib.sh"
set +e

out="$ARTIFACTS/env"; mkdir -p "$out"
compose ps -a > "$out/compose-ps.txt" 2>&1
for svc in storage-target client s3; do
    compose logs --no-color --timestamps "$svc" > "$out/${svc}.log" 2>&1
done

target_cmds='
echo "### dmesg (tail)"; dmesg -T | tail -n 300
echo "### LVM"; pvs; vgs; lvs -a -o+devices,lv_device_open
echo "### loop"; losetup -l
echo "### dm"; dmsetup info -c
echo "### tgt"; tgtadm --lld iscsi --op show --mode target
echo "### locks"; ls -la /run/storage-agent/locks; cat /run/storage-agent/locks/*.lock 2>/dev/null
echo "### agent state"; cat /var/lib/storage-agent/state.json
echo "### services"; for s in sshd tgtd ganesha storage-agent; do svc status $s; done
echo "### network"; ip -br addr; ss -tanp; iptables -L -n -v
'
compose exec -T storage-target bash -c "$target_cmds" > "$out/storage-target-state.txt" 2>&1
compose exec -T storage-target cat /var/log/storage-agent/agent.log > "$out/storage-agent.log" 2>&1
compose exec -T storage-target bash -c 'cat /var/log/ganesha/ganesha.log /var/log/tgtd.log' > "$out/daemons.log" 2>&1

client_cmds='
echo "### iscsi sessions"; iscsiadm -m session -P 3
echo "### mounts"; mount | grep -E "nfs|/mnt/qa"
echo "### tc"; tc -s qdisc show; echo "### iptables"; iptables -L -n -v
echo "### tcp counters"; nstat -az | grep -Ei "retrans|timeout|rst"
'
compose exec -T client bash -c "$client_cmds" > "$out/client-state.txt" 2>&1
log "environment diagnostics written to $out"
exit 0
