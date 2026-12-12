# =============================================================================
# Целевой узел хранения - LVM на loop-устройствах, iSCSI (tgt), NFSv4 (ganesha),
# демон плоскости управления storage-agent, sshd для удалённого запуска тестов.
# Контекст сборки: ./docker   (чтобы docker/common/* был общим с клиентом)
# =============================================================================
FROM ubuntu:24.04

ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        lvm2 thin-provisioning-tools dmsetup \
        tgt \
        nfs-ganesha nfs-ganesha-vfs rpcbind dbus \
        openssh-server \
        python3 \
        e2fsprogs xfsprogs util-linux kmod \
        fio sysstat procps psmisc \
        iproute2 iptables tcpdump ethtool \
        curl ca-certificates jq less \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /run/sshd /var/log/ganesha /var/log/storage-agent /etc/storage-agent \
                /var/lib/storage-agent /run/storage-agent/locks /exports/share /etc/svc.d

COPY common/svc /usr/local/sbin/svc
COPY storage-target/svc.d/ /etc/svc.d/
COPY storage-target/config/ganesha.conf /etc/ganesha/ganesha.conf
COPY storage-target/config/sshd_config /etc/ssh/sshd_config
COPY storage-target/config/storage-agent-run /usr/local/sbin/storage-agent-run
COPY storage-target/setup_lvm_iscsi.sh storage-target/teardown_storage.sh storage-target/entrypoint.sh /usr/local/sbin/
COPY storage-target/storage-agent/storage_agent.py /opt/storage-agent/storage_agent.py

RUN chmod 0755 /usr/local/sbin/* /opt/storage-agent/storage_agent.py \
    && printf '#!/bin/sh\nexec python3 /opt/storage-agent/storage_agent.py ctl "$@"\n' > /usr/local/bin/storagectl \
    && chmod 0755 /usr/local/bin/storagectl \
    && python3 -m py_compile /opt/storage-agent/storage_agent.py

# 22 ssh | 3260 iSCSI | 2049 NFSv4 | 8080 API storage-agent
EXPOSE 22 3260 2049 8080
VOLUME ["/var/lib/storage-disks", "/var/lib/storage-agent"]

HEALTHCHECK --interval=5s --timeout=4s --start-period=40s --retries=12 \
    CMD curl -fsS http://127.0.0.1:8080/health >/dev/null || exit 1

STOPSIGNAL SIGTERM
ENTRYPOINT ["/usr/local/sbin/entrypoint.sh"]
