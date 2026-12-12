# =============================================================================
# Клиентский узел / исполнитель тестов - iSCSI-инициатор, NFS-клиент, fio, tc/netem,
# iptables, tcpdump и фреймворк на PyTest. Контекст сборки: корень репозитория.
# =============================================================================
FROM python:3.12-slim-bookworm

ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        open-iscsi nfs-common \
        fio sysstat \
        iproute2 iptables iputils-ping tcpdump ethtool netcat-openbsd \
        openssh-client sshpass \
        e2fsprogs xfsprogs util-linux kmod procps lsof \
        curl jq git make \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /artifacts /mnt/qa

WORKDIR /opt/storage-qa
COPY requirements.txt requirements-dev.txt ./
RUN pip install --no-cache-dir -r requirements-dev.txt

COPY pyproject.toml Makefile ./
COPY storage_qa_framework/ storage_qa_framework/
COPY tests/ tests/
# исходники агента + скрипты: нужны unit-этапу CI (unit-тесты агента, lint, bash -n)
COPY scripts/ scripts/
COPY docker/ docker/
RUN pip install --no-cache-dir --no-deps -e . \
    && python -c "import storage_qa_framework, paramiko, boto3" \
    && fio --version && iscsiadm --version && tc -V

COPY docker/client/entrypoint.sh /usr/local/sbin/entrypoint.sh
RUN chmod 0755 /usr/local/sbin/entrypoint.sh

ENV PYTHONUNBUFFERED=1 \
    ARTIFACTS_DIR=/artifacts
HEALTHCHECK --interval=5s --timeout=3s --retries=10 CMD test -f /run/client-ready
ENTRYPOINT ["/usr/local/sbin/entrypoint.sh"]
CMD ["sleep", "infinity"]
