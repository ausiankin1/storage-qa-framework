# Storage QA Framework: автоматизация тестирования инфраструктуры и СХД

Фреймворк на Python/PyTest для тестирования системы хранения данных (СХД) корпоративного класса и
Docker-стенд на Linux, который выступает тестируемой системой (SUT):

- **Блочный доступ (iSCSI)**: LUN нарезаются из LVM поверх loop-устройств и публикуются через `tgtd`.
- **Файловый доступ (NFSv4.1)**: NFS-Ganesha экспортирует RAID1-том (или линейный LV).
- **Объектный доступ (S3)**: S3-шлюз SeaweedFS.
- **Плоскость управления**: `storage-agent` — собственный демон с REST API, метриками Prometheus, CLI (`storagectl`) и файловыми блокировками операций. В нём есть один **намеренно оставленный дефект** (BUG-1427), который ловит регрессионный тест.
- **Внесение сетевых сбоев** на уровнях L2–L4 модели OSI через `tc`/`netem`, `iptables` и `ip link`.
- **CI**: декларативный `Jenkinsfile` с уровнями smoke → regression → fault injection, отчёты JUnit и Allure, сбор диагностики при падениях.

Как устроены уровни тестирования и как они оптимизированы под CI/CD, описано в [TEST_STRATEGY.md](TEST_STRATEGY.md).

---

## 1. Архитектура

```mermaid
flowchart LR
  subgraph CI["Jenkins controller (profile: ci)"]
    J[Jenkinsfile pipeline]
  end
  subgraph CLIENT["client / test runner (privileged)"]
    P[pytest + storage_qa_framework]
    I[open-iscsi initiator]
    N[NFS client]
    F[fio / iostat]
    T[tc netem · iptables · tcpdump]
  end
  subgraph TARGET["storage-target (privileged)"]
    A[storage-agent :8080<br/>REST · metrics · locks]
    S[sshd :22]
    TG[tgtd iSCSI :3260]
    G[NFS-Ganesha :2049]
    L[(LVM VG vg_storage<br/>on loop0..2)]
  end
  M[(SeaweedFS S3 :9000)]

  J -- docker compose exec --> P
  P -- "mgmt-net 172.30.0.0/24<br/>SSH + REST (control plane)" --> S & A
  I -- "data-net 172.31.0.0/24<br/>iSCSI" --> TG
  N -- "data-net · NFSv4.1" --> G
  P -- "data-net · S3" --> M
  A --> L
  TG --> L
  G --> L
  T -. "faults scoped to data-net / ports" .-> I & N
```

**Две сети — намеренно.** Управляющий трафик (SSH, API агента) идёт по `mgmt-net`, трафик данных
(iSCSI, NFS, S3) — по `data-net`, как при выделенном storage VLAN. Сбои вносятся только в путь данных,
поэтому тестовая обвязка сохраняет управляющий канал, пока протоколы хранения деградируют.

### Стек хранения на целевом узле

| Уровень | Реализация | Что имитирует |
|---|---|---|
| Физические диски | 3 разреженных образа → `losetup --direct-io` → `/dev/loopN` | полка HDD/SSD |
| Дисковая группа / пул | `pvcreate` + `vgcreate vg_storage` | RAID-группа / пул хранения |
| Защищённый том | `lvcreate --type raid1 -m1` (линейный, если нет `dm-raid`) | LUN с RAID-1 |
| LUN | `lvcreate` на каждый том, управляет `storage-agent` | толстые (thick) LUN |
| Блочный экспорт | `tgtd` + `tgtadm` (один target/IQN на том, LUN 1) | фронтенд-порты FC/iSCSI |
| Файловый экспорт | NFS-Ganesha, VFS FSAL, только NFSv4.1 | NAS-голова |
| Объектный доступ | S3-шлюз SeaweedFS в сети данных (образы MinIO больше не скачиваются публично) | S3-шлюз |
| Плоскость управления | `storage-agent` (демон на Python, только stdlib) | ПО управления массивом |
| Менеджер сервисов | `svc` (start/stop/status/logs по образцу systemd, без systemd) | юниты systemd |

### API `storage-agent`

| Метод | Путь | Примечания |
|---|---|---|
| GET | `/health` | ёмкость VG, состояние tgt, удерживаемые блокировки (`503` при деградации) |
| GET | `/metrics` | текст Prometheus: тома, свободные байты VG, блокировки, счётчики и длительность операций |
| GET | `/v1/volumes` · `/v1/volumes/{name}` | включает `locked` и активные iSCSI-сессии `sessions` |
| POST | `/v1/volumes` | `{name, size_mb, fs: ext4\|xfs\|none, export: iscsi\|none}` → `201` |
| POST | `/v1/volumes/{name}/resize` | только увеличение, `{size_mb, grow_fs}`; перед повторной публикацией LUN останавливает (quiesce) ввод-вывод |
| DELETE | `/v1/volumes/{name}` | `409`, пока подключены инициаторы, `423`, пока том заблокирован |
| GET | `/v1/locks` | файлы блокировок операций (для оператора и расследований) |

Ошибки имеют общий формат (`{"error", "message", "details", "request_id"}`), каждый ответ возвращает
`X-Request-ID`. Строки лога уровня WARN и выше дублируются в `/dev/kmsg`, поэтому ошибки демона видны в
`dmesg` рядом с событиями ядра. Состояние атомарно сохраняется в `state.json`, и после перезапуска агент
сверяет по нему LVM и tgt. CLI: `storagectl health | list | create NAME SIZE | resize | delete | locks | metrics`.

---

## 2. Структура репозитория

```
.
├── docker-compose.yml            # SUT: storage-target, s3 (SeaweedFS), client (+ jenkins с --profile ci)
├── Jenkinsfile                   # декларативный пайплайн (smoke → regression → fault injection → audit)
├── Makefile                      # up / down / lint / typecheck / unit / smoke / regression / fault / full
├── pyproject.toml                # пакет, маркеры и опции pytest, ruff, mypy --strict
├── docker/
│   ├── common/svc                # минимальный супервизор сервисов (замена systemd)
│   ├── storage-target/
│   │   ├── Dockerfile  entrypoint.sh
│   │   ├── setup_lvm_iscsi.sh    # loop → PV → VG → RAID1 LV → NFS-экспорт; идемпотентен
│   │   ├── teardown_storage.sh   # освобождает tgt-таргеты, dm-таблицы, loop-устройства (объекты ядра хоста)
│   │   ├── storage-agent/storage_agent.py   # демон плоскости управления + CLI storagectl (содержит BUG-1427)
│   │   ├── svc.d/*.conf          # описания сервисов sshd, tgtd, rpcbind, ganesha, storage-agent
│   │   └── config/               # ganesha.conf, sshd_config, обёртка запуска агента
│   ├── client/                   # open-iscsi, nfs-common, fio, iproute2/tc, iptables, tcpdump, Python 3.12
│   └── jenkins/                  # образ контроллера: docker CLI, Allure, плагины, описание задачи в JCasC
├── scripts/                      # wait_for_sut, run_tests, run_unit, collect_diagnostics, teardown
├── docs/live-run/2026-12-12-orbstack/   # артефакты живого прогона: JUnit, диагностика по BUG-1427
├── storage_qa_framework/
│   ├── config.py  exceptions.py  pytest_plugin.py (опции CLI)
│   ├── resources/thresholds.yaml # пороги производительности по профилям (ci | lab)
│   ├── core/
│   │   ├── executor.py           # CommandExecutor (ABC), LocalExecutor, DryRunExecutor, журнал команд
│   │   ├── ssh_client.py         # SSHClient на paramiko, ServiceManager (systemd|svc), KernelLog (dmesg)
│   │   ├── storage_manager.py    # тома, подключение iSCSI/NFS, монтирование, fio, контрольные суммы, df/lsblk/iostat
│   │   ├── network_fault_injector.py  # сбои netem/iptables/link, счётчики TCP, PacketCapture
│   │   ├── win_client_adapter.py # Windows-инициатор через PowerShell/WinRM + эмулятор командлетов
│   │   ├── agent_client.py  object_storage.py  capabilities.py  diagnostics.py
│   └── utils/parsers.py retry.py # чистые парсеры (fio/iostat/df/lsblk/dmesg/tc/ss/iscsiadm) + ожидание состояний
└── tests/
    ├── conftest.py               # фикстуры, проверка возможностей окружения, очистка, диагностика при падениях
    ├── test_storage_crud.py      # создание, расширение, удаление, права доступа, персистентность, NFS, S3
    ├── test_io_and_load.py       # параллельный fio + проверка SHA-256, пороги IOPS/задержки, BUG-1427
    ├── test_network_resilience.py# потери/задержка/джиттер, разделение сети, флап линка, RST против DROP, таймаут API
    ├── test_negative_and_kernel_logs.py  # ENOSPC, неверные размеры блоков, валидация API, аудит dmesg и логов
    ├── test_windows_initiator.py # запускается только с --win-host
    └── unit/                     # 45 тестов: парсеры, команды сбоев, логика агента (вкл. BUG-1427), Windows-адаптер
```

---

## 3. Устройство фреймворка

Тесты никогда не вызывают `subprocess` или `paramiko` напрямую. Каждый помощник принимает **`CommandExecutor`**:

```
CommandExecutor (ABC) ── run()/run_background()/wait_pid()/audit log
 ├── LocalExecutor   – клиентский узел, если pytest запущен на нём (по умолчанию: --client-host=local)
 ├── SSHClient       – удалённый узел через paramiko (повторы, таймаут на команду, SFTP)
 └── DryRunExecutor  – только записывает команды; unit-тесты сверяют точные строки tc/iptables/fio
```

Поэтому один и тот же код работы с хранилищем и сбоями выполняется на клиенте, на целевом узле или в
unit-тесте. Все исполнители возвращают общий тип `CommandResult` (`ok`, `check()`, `format()`), а каждая
команда попадает в ограниченный по размеру **журнал команд**, который прикладывается к упавшим тестам.

| Модуль | Ключевые возможности |
|---|---|
| `ssh_client.SSHClient` | повторы подключения с backoff, keepalive, автопереподключение, неблокирующее чтение канала с жёсткими таймаутами (зависший `cp` на NFS не подвесит прогон), `upload/download`, `run_background` |
| `ssh_client.ServiceManager` | `start/stop/restart/is_active/main_pid/logs`: `systemctl` + `journalctl` на хостах с systemd, `svc` + файлы логов в контейнерах |
| `ssh_client.KernelLog` | пишет уникальную метку `STORAGE-QA-MARK <id>` в `/dev/kmsg` и возвращает только строки `dmesg` после неё. Шаблоны ошибок: I/O errors, повреждение ext4/XFS, ошибки dm, зависшие задачи, Oops, ERROR демона |
| `storage_manager.StorageManager` | `provision_volume`, контекстный менеджер `attach(vol, via="local"|"iscsi")` (login → поиск SCSI-диска → mount → всегда logout), `nfs_mounted()`, `force_cleanup()` |
| `storage_manager.LinuxStorageOps` | `mkfs`, `mount/umount`, `df`, `lsblk`, `blockdev_size`, `iostat`, `write_test_file` → SHA-256, `verify_checksum`, `fill_until_full`, `run_fio` / fio в фоне |
| `storage_manager.FioJob` | декларативное описание задания fio → CLI (`--verify=sha256 --verify_fatal=1`, плюс `verify_backlog` для заданий по времени) |
| `network_fault_injector` | `NetemSpec`, `TrafficSelector`, netem с ограничением области, `drop_tcp_port`, `reset_tcp_port`, `partition`, `link_flap`, страховочный `schedule_heal`, `tcp_delta()`, `qdisc_stats`, `PacketCapture` |
| `win_client_adapter` | `WindowsClientAdapter` реализует тот же контракт `StorageInitiator`, что и `LinuxInitiator`; транспорт `WinRMTransport` (pywinrm) или `MockPowerShellTransport` |
| `capabilities.probe` | определяет `iscsi_tcp`, NFS-клиент, `sch_netem`, iptables, tcpdump, kmsg, S3; `@pytest.mark.requires(...)` пропускает тест и называет, чего не хватает |
| `diagnostics.DiagnosticsCollector` | при падении: журнал SSH-команд, история запросов к API агента (request id), лог агента, окно `dmesg`, состояние LVM/dm/loop/tgt/блокировок/state, сетевое состояние обоих узлов, сетевое состояние *во время сбоя*, pcap |

### Фикстуры и хуки (`tests/conftest.py`)

- **Опции CLI** (в `storage_qa_framework/pytest_plugin.py`, загружаются через `-p`, поэтому известны при старте):
  `--target-host`, `--target-data-host`, `--ssh-user`, `--ssh-password`, `--ssh-key`, `--ssh-port`,
  `--client-host`, `--agent-port`, `--s3-endpoint`, `--perf-profile ci|lab`, `--artifacts-dir`,
  `--win-host/--win-user/--win-password`, `--keep-volumes`, `--no-diagnostics`. У каждой опции есть
  запасной вариант в переменной окружения (`TARGET_HOST`, `SSH_PASSWORD`, …).
  Значения передавайте в виде `--opt=value`: pytest разбирает опции до загрузки плагинов, и форма через
  пробел может быть принята за путь.
- **Сессионные фикстуры ленивые.** Unit-тесты никогда не открывают SSH. Фикстура `storage` при старте
  удаляет тома, оставшиеся от аварийно завершённых прогонов.
- **`volume_factory`** удаляет всё, что создала, при необходимости снимая зависшие блокировки, чтобы один
  дефект не каскадировал на другие тесты.
- **`access_path`** параметризует тест по `local` (блочное устройство на целевом узле) и `iscsi` (путь
  через инициатор; пропускается, если в ядре хоста нет `iscsi_tcp`).
- **`fault_injector`** на входе убирает оставшиеся сбои, снимает трафик на интерфейсе данных, при падении
  теста фиксирует сетевое состояние, пока сбой ещё активен, и затем всегда восстанавливает сеть.
- **Диагностика собирается в момент фиксации падения** (`pytest_runtest_makereport`), *до* очистки
  фикстур. Поэтому утёкшие блокировки, тома и активные сбои ещё на месте, когда их снимают.
- **`pytest_sessionfinish`** — страховка: снимает сбои и удаляет утёкшие тома `qa-*`.
- **Маркер `order_last`**: аудит логов ядра запускается после всех остальных тестов.

---

## 4. Механика сетевых сбоев по OSI / TCP-IP

| Уровень OSI | Сбой | Команда (строит фреймворк) | Реакция стека | Что проверяет тест |
|---|---|---|---|---|
| L2 | флап линка | `ip link set dev eth1 down; sleep 8; …up` (отсоединённо на узле) | потеря несущей; маршруты сняты; TCP видит тишину | повторный логин iSCSI, накопленный ввод-вывод завершается, проверка SHA-256 в fio чистая |
| L3 | потеря пакетов 15% (корреляция 25%) | `tc qdisc … netem loss 15% 25%` | быстрая повторная передача TCP (3 dup-ACK / SACK) или таймаут RTO | прирост `RetransSegs` > 0, `dropped` в netem > 0, ноль повреждений |
| L3 | задержка + джиттер | `netem delay 150ms 40ms 25% distribution normal` | растёт RTT, медленнее растёт cwnd, растёт задержка NFS RPC | замедление измеримо и укладывается в бюджет, контрольная сумма на сервере совпадает |
| L3 | разделение сети | `iptables -I OUTPUT -d T -p tcp --dport 3260 -j DROP` + `INPUT … --sport 3260` | таймаут NOP-Out → ошибка соединения → восстановление сессии | `LOGGED_IN` за 90 с, ввод-вывод возобновляется (`replacement_timeout=60s`) |
| L4 | «чёрная дыра» на порту | `iptables … --dport 2049 -j DROP` | повторные SYN и данные с экспоненциальным ростом RTO | запись на `hard`-монтировании NFS зависает (но не падает) и завершается после восстановления |
| L4 | сброс на порту | `iptables … -j REJECT --reject-with tcp-reset` | немедленный `ECONNREFUSED` | подключение падает быстрее 1,5 с (fail fast) против таймаута ≥ 4,5 с при DROP |
| L7 (управление) | задержка API 2,5 с при таймауте клиента 1 с | netem с ограничением на `dport 8080` | клиент сдаётся, пока запрос ещё выполняется | том либо создан полностью, либо отсутствует, но не создан наполовину, и блокировка не утекла |

**Netem с ограниченной областью (prio + u32).** Netem на корневом qdisc задержал бы весь трафик, включая
SSH. Фреймворк ставит qdisc `prio`, у которого priomap направляет весь трафик в полосу `1:2` (без
изменений), вешает netem только на полосу `1:4` и направляет туда подходящие пакеты фильтром `u32`:

```
tc qdisc replace dev eth1 root handle 1: prio bands 4 priomap 1 1 1 1 1 1 1 1 1 1 1 1 1 1 1 1
tc qdisc replace dev eth1 parent 1:4 handle 40: netem loss 15% 25%
tc filter add dev eth1 parent 1:0 protocol ip prio 1 u32 \
   match ip dst 172.31.0.10/32 match ip protocol 6 0xff match ip dport 3260 0xffff flowid 1:4
```

**Защитные механизмы**

1. *Защита плоскости управления.* Netem без ограничения области или флап линка на интерфейсе, через который
   идёт маршрут к защищённому IP (SSH/API-узел), вызывает `FaultInjectionError`. Полное разделение с этим
   узлом запрещено, если оно не ограничено портами данных.
2. *Страховочный таймер (dead-man switch).* Сбои с длительностью сами планируют свою отмену **на узле**
   (`sleep N; iptables -D …`), поэтому сеть восстановится, даже если pytest убит или SSH-сессия оборвалась
   посреди сбоя.
3. *Помеченные правила.* Каждое правило iptables несёт `-m comment --comment storage-qa-fault`, и
   `clear_all()` удаляет помеченные правила, оставшиеся от аварийных прогонов.
4. *Доказательство, что сбой сработал.* Каждый тест устойчивости проверяет следы сбоя (счётчики потерь
   netem, прирост повторных передач TCP из `/proc/net/snmp`, реально зависшую запись). Без этого тест
   устойчивости, прошедший без сбоя, молча оказался бы зелёным.

Исходящий netem на клиенте ухудшает сегменты клиент → цель (запись iSCSI, NFS WRITE RPC, S3 PUT).
Для направления цель → клиент создайте `NetworkFaultInjector(target_ssh, …)` с
`TrafficSelector(src_port=3260)`; API одинаков на обоих узлах.

---

## 5. Локальный запуск

### Требования

| Что нужно | Зачем |
|---|---|
| Docker Engine 24+ с compose v2 | SUT |
| Привилегированные контейнеры, проброс `/dev` хоста | loop-устройства, device-mapper, `/dev/kmsg`, netlink для iscsid |
| Модули ядра хоста `loop`, `dm_mod`, `sch_netem` (+ `iscsi_tcp`, `nfs`, `dm_raid` для полного покрытия) | они принадлежат ядру хоста, а не контейнеру |

**Лучший вариант:** одноразовая Linux-ВМ или CI-агент (Ubuntu 22.04/24.04) с `sudo modprobe iscsi_tcp nfs dm_raid sch_netem`.
**Docker Desktop / OrbStack на macOS/Windows:** работают LVM, NFS-сервер, агент, ENOSPC, fio и тесты
API/сбоев. Если в ядре ВМ нет `iscsi_tcp`, все тесты iSCSI-пути **пропускаются с указанием причины**,
например `environment lacks capability: iscsi (iscsi=NO, nfs=yes, …)`. **OrbStack (ядро 7.0) проверен
вживую (§10):** доступны все возможности, включая `iscsi_tcp`. ext4/xfs — модули, которые скрипт настройки
загружает явно. `dm_raid` отсутствует, поэтому NFS-том создаётся линейным.

> ⚠️ Целевой и клиентский контейнеры получают `/dev` **хоста**. На общем Linux-хосте `lvm`/`udev` хоста
> могут сканировать loop-PV, а `iscsid` хоста будет конфликтовать с клиентским. Используйте выделенную ВМ
> или агент. `scripts/teardown.sh` отсоединяет утёкшие loop-устройства и dm-таблицы (без принудительного
> удаления, поэтому никогда не выдёргивает устройство из-под смонтированной файловой системы).

### Быстрый старт

```bash
cp .env.example .env
make up                 # сборка + запуск + ожидание готовности (≈2–4 мин в первый раз)
make smoke              # быстрый гейт ~3 мин
make regression         # функциональные + нагрузочные + негативные (BUG-1427 → ожидаемо красный)
make fault              # уровень внесения сетевых сбоев
make down               # остановка, включая очистку loop/dm
```

Другие точки входа:

```bash
scripts/run_tests.sh full                       # всё сразу, отчёты в ./artifacts
scripts/run_tests.sh regression -k persist -x   # дополнительные аргументы передаются в pytest
make shell                                      # внутри client: pytest -m "smoke" -v
make lint typecheck unit                        # без SUT (ruff, mypy --strict, 45 unit-тестов)
```

Запуск pytest с ноутбука или jump-хоста против удалённого SUT (клиентский узел тогда тоже по SSH):

```bash
LOCAL=1 scripts/run_tests.sh smoke --target-host=10.0.0.10 --target-data-host=10.0.1.10 \
    --client-host=10.0.0.20 --ssh-user=root --ssh-key=~/.ssh/lab_ed25519
```

### Отчёты

| Путь | Содержимое |
|---|---|
| `artifacts/junit-<tier>.xml` | JUnit по уровню (`junit` в Jenkins) |
| `artifacts/allure-results/` | результаты Allure (`allure serve artifacts/allure-results`) |
| `artifacts/diagnostics/<test-id>/` | диагностика по каждому падению (см. §6) |
| `artifacts/perf/*.json` | IOPS / p99 / MiB/s по тестам, для графиков трендов |
| `artifacts/capabilities.txt`, `framework.log`, `env/` | проверка окружения, лог фреймворка, логи контейнеров |

---

## 6. Намеренный дефект BUG-1427: утечка блокировки тома при resize во время активного ввода-вывода

**Где:** `VolumeService.resize_volume()` в `docker/storage-target/storage-agent/storage_agent.py`.

**Что происходит.** При изменении размера опубликованного LUN его нужно заново зарегистрировать в tgt, а
это безопасно только после того, как текущий ввод-вывод завершён. Поэтому агент выполняет *quiesce*:
опрашивает `/sys/dev/block/MAJ:MIN/stat`, пока устройство не станет простаивать или не истечёт
`QUIESCE_TIMEOUT_S`. Дефектная версия:

```python
self.locks.acquire(name, "resize")
result = self._resize_locked(vol, new_size_mb, grow_fs)   # lvextend → _quiesce() может бросить QuiesceTimeout
self.locks.release(name)                                  # ← при исключении сюда не доходим
return result
```

При непрерывной нагрузке `QuiesceTimeout` (HTTP 503) вылетает **после** того, как `lvextend` уже выполнен:

1. `/run/storage-agent/locks/<vol>.lock` **утекает**, и все последующие resize/delete возвращают `423 Locked`.
2. **Расхождение метаданных:** агент сообщает старый размер, а LV уже больше.
3. LUN по-прежнему опубликован со старой ёмкостью.

**Тест, который его ловит:**
`tests/test_io_and_load.py::test_resize_under_active_io_does_not_leak_volume_lock` пишет в LUN через fio,
меняет размер посреди ввода-вывода, принимает как `200`, так и корректный `503`, а затем проверяет все три
инварианта. Реальное падение из живого прогона (§10):

```
AssertionError: BUG-1427 regression:
  - stale lock left by resize (HTTP 503 quiesce_timeout): {'op': 'resize', 'pid': 168, 'thread': 'Thread-8 (process_request_thread)', ...}
  - metadata drift: agent reports 128 MiB, LV is 192 MiB
  - volume unmanageable after resize: DELETE -> HTTP 423 {'error': 'volume_locked', ...}
```

После этого в `artifacts/diagnostics/tests_test_io_and_load.py_test_resize_under_active_io…/` лежат:
журнал SSH-команд (запуск fio, вызовы lvs/blockdev), история запросов к API агента с request id, лог агента
(`QuiesceTimeout … did not quiesce`), окно `dmesg` с продублированными строками `storage-agent[pid]: WARNING`,
`ls -la` и содержимое каталога блокировок, `state.json` против `lvs`, состояние tgt-таргета, а также
`ss -tanpi`, `tc`, `iptables` с обоих узлов. Unit-тест `tests/unit/test_storage_agent_logic.py::test_resize_quiesce_timeout_lock_handling`
фиксирует тот же дефект без Docker (дефектная версия: утечка + расхождение; исправленная: ни того, ни другого).

**Исправление** (включается через `STORAGE_AGENT_PATCH_BUG_1427=1`): quiesce *до* `lvextend` и освобождение в `finally`:

```python
self.locks.acquire(name, "resize")
try:
    return self._resize_locked(vol, new_size_mb, grow_fs)   # _quiesce() теперь выполняется до lvextend
finally:
    self.locks.release(name)
```

Проверить исправление целиком: `make bug-1427-fixed` (пересоздаёт целевой узел с патчем и перезапускает тест)
или параметр Jenkins `PATCH_BUG_1427=true`.

---

## 7. CI на Jenkins

```bash
docker compose --profile ci up -d --build jenkins     # http://localhost:8081  (admin/admin из .env)
```

JCasC создаёт задачу `storage-qa-pipeline` из `$REPO_URL` (по умолчанию — этот каталог, смонтированный в
`/workspace`). На Linux задайте `DOCKER_GID`, чтобы пользователь `jenkins` мог работать с сокетом Docker.
Пайплайн использует `docker cp` вместо bind-монтирования, поэтому работает и тогда, когда сам Jenkins
запущен в контейнере.

| Этап | Что запускается | При падении |
|---|---|---|
| Статические проверки и unit-тесты | ruff, bash -n/shellcheck, mypy --strict, 45 unit-тестов (без SUT) | сборка падает |
| Сборка и развёртывание SUT | `compose build/up`, `wait_for_sut.sh` (health + агент + SSH) | сборка падает |
| Smoke | `-m smoke`, `-x --maxfail=3` | сборка падает (гейт) |
| Regression | `-m "regression and not fault_injection"` | **UNSTABLE**, пайплайн продолжается |
| Внесение сетевых сбоев | `-m fault_injection` | **UNSTABLE**, пайплайн продолжается |
| Аудит логов ядра | `-m order_last` (dmesg с начала сессии) | **UNSTABLE** |
| post/always | диагностика окружения, JUnit, Allure, архивирование, остановка (если не `KEEP_ENV`) | — |

Параметры: `SUITE` (smoke | regression | fault_injection | full), `PERF_PROFILE`, `PATCH_BUG_1427`,
`KEEP_ENV`. Ночной таймер на `main` принудительно запускает `full`. Включён `disableConcurrentBuilds()`,
потому что SUT занимает loop-устройства хоста и фиксированные подсети (о шардировании см. TEST_STRATEGY §6).

---

## 8. Windows-клиенты

`WindowsClientAdapter` реализует контракт `StorageInitiator` через командлеты PowerShell
(`New-IscsiTargetPortal`, `Connect-IscsiTarget`, `Get-Disk`, `Initialize-Disk | New-Partition | Format-Volume`,
`New-SmbMapping`, `Get-FileHash`) поверх WinRM (`pywinrm`, NTLM/Kerberos/CredSSP, по умолчанию HTTPS 5986).
`tests/test_windows_initiator.py` запускается на реальном хосте с `--win-host=… --win-user=… --win-password=…`.
В CI логику адаптера покрывает `MockPowerShellTransport` — эмулятор этих командлетов с состоянием
(`tests/unit/test_win_client_adapter.py`).

---

## 9. Состояние проверок репозитория

| Проверка | Результат |
|---|---|
| `ruff check` (E,F,W,I,B,BLE,UP,N,S,SIM,RUF,PT) | без замечаний |
| `mypy --strict` (фреймворк + тесты) | без замечаний |
| Unit-тесты (`make unit`) | 45 пройдено: парсеры, команды и защиты инжектора сбоев, логика агента вкл. BUG-1427 (дефектная и исправленная версии), HTTP API агента целиком, Windows-адаптер |
| `docker compose config` (по умолчанию + профиль `ci`), YAML JCasC, `bash -n` по всем скриптам | валидно |
| Сбор тестов по уровням | smoke 21 · regression 42 · fault_injection 9 · audit 1 · всего 72 системных теста |
| Живой прогон SUT | smoke + регрессия BUG-1427 на OrbStack, см. §10. Полные уровни regression и fault injection вживую ещё не запускались |

---

## 10. Результаты живого прогона (2026-12-12, OrbStack)

**Окружение:** macOS + OrbStack, Docker 29.4.0, ядро Linux 7.0.14 (OrbStack). Проверка возможностей показала
`iscsi=yes, nfs=yes, fio=yes, netem=yes, iptables=yes, tcpdump=yes, kmsg=yes, s3=yes`, поэтому ни один тест не был пропущен.
Исходные артефакты: [`docs/live-run/2026-12-12-orbstack/`](docs/live-run/2026-12-12-orbstack/).

| Шаг | Результат |
|---|---|
| `make up` (образы уже собраны) | SUT готов за ~14 с: `/health` агента ok, VG 3.0 GiB, NFS-том смонтирован, tgt готов, SSH ok |
| `make smoke` | **21 пройдено, 0 пропущено** за ~6 с (создание ext4/xfs/raw, `storagectl` против REST, 13 кейсов валидации API, проверка fio, NFS целиком, S3 одиночная и multipart-загрузка) |
| Тест BUG-1427, поставляемый (дефектный) агент | **упал, как и ожидалось**, за 22,5 с. Resize вернул `503 quiesce_timeout` после ~5,4 с активного ввода-вывода. Затем: зависшая блокировка, *metadata drift: agent reports 128 MiB, LV is 192 MiB*, `DELETE` → `423 volume_locked` |
| Тест BUG-1427, `make bug-1427-fixed` | **пройден** (21,6 с). Тот же `503`, но блокировка освобождена, размер согласован, удаление прошло успешно |
| `make down` | утечек нет: 0 loop-устройств, нет dm-таблиц `vg_storage-*`, нет `/dev/vg_storage`, не осталось контейнеров и томов |

**Диагностика по BUG-1427** ([`diagnostics/…test_resize_under_active_io…/`](docs/live-run/2026-12-12-orbstack/diagnostics/)),
снята, пока следы дефекта ещё были на месте:
`01_ssh_transcript_target.txt` (все SSH-команды: запуск fio, `blockdev`, `lvs`), `03_agent_api_history.txt`
(request id), `10_target_dmesg.txt` (`503 quiesce_timeout` / `423 volume_locked` агента, продублированные в
лог ядра), `11_agent_log.txt` (цикл quiesce), `20_target_storage_state.txt` (файл блокировки и JSON её
владельца, `lvs` с 192 MiB, `state.json` со 128 MiB, tgt-таргет), `21_agent_health_locks.txt`
(`locks_held: 1`), `30/31/32_*` (сетевое состояние и состояние iSCSI на обоих узлах).

**Дефекты фреймворка и стенда, выявленные живым прогоном (все исправлены и перепроверены):**

| # | Проблема | Исправление |
|---|---|---|
| 1 | Образы MinIO больше не скачиваются публично (Docker Hub и Quay) | S3-шлюз переведён на SeaweedFS `4.57` с теми же учётными данными и endpoint |
| 2 | OrbStack загружает ext4/xfs только по явному `modprobe` | entrypoint-скрипты стенда и клиента загружают их; без ext4 настройка сразу падает |
| 3 | Затирание заголовка в `lvcreate` гонится с созданием dm-узла без udev (`Device open 252:0 has no path names`) | создание с `-Wn -Zn`, `vgmknodes`, ожидание узла, затем собственное обнуление заголовка (setup + агент) |
| 4 | Остановка делала ленивый `umount`, а затем `dmsetup remove_all --force`, что подменяло живой LV на target `error`. ext4 прерывал журнал, а зависшая таблица ломала следующий старт | чистое размонтирование с повторами, открытая таблица никогда не удаляется принудительно. Setup удаляет неиспользуемые зависшие таблицы **до** подключения loop-устройств (иначе отложенная автоочистка loop выбрасывает PV посреди активации) и запускает fsck, если монтирование не удалось |
| 5 | Оставшийся `/dev/vg_storage` в devtmpfs хоста не давал выполнить `vgcreate` | удаляется в setup, если LVM не видит VG, и в обоих путях остановки |
| 6 | Страховочная очистка на хосте использовала `ubuntu:24.04`, где нет `dmsetup`, поэтому очистка dm молча ничего не делала. Шаблон loop-устройств к тому же не находил `/diskN.img (deleted)` | запускается в образе целевого узла, понимает обе формы пути, сохраняет лог остановки из контейнера |
| 7 | Диагностика запускалась *после* очистки фикстур, которая уже сняла зависшую блокировку, и в отчёте не было главной улики | диагностика собирается в `pytest_runtest_makereport`, до любой очистки; pcap прикладываются позже |
| 8 | `run_tests.sh` падал в bash 3.2 на macOS (пустой массив при `set -u`) | раскрытие `${EXTRA[@]+…}` |
| 9 | `tgtd` игнорировал SIGTERM и тратил 15 с из времени на остановку | перед остановкой переводится в offline и удаляется через `tgtadm` |

**Особенность OrbStack:** собственный менеджер контейнеров OrbStack (`scon`, вне PID-пространства
Docker-ВМ; в `dmesg` виден как `comm scon` в `ext4_put_super`) иногда удерживает ссылки на монтирования
контейнера до его завершения. В этом случае остановка внутри контейнера пишет предупреждение, а
`scripts/teardown.sh` удаляет таблицу на хосте после выхода контейнера — без принудительного удаления и без
риска для данных. Наблюдались оба варианта, и оба закончились без утечек.

**Ещё не запускалось вживую:** полный уровень regression (помимо BUG-1427), уровень внесения сетевых сбоев и
аудит логов ядра. Следующий шаг: `make up && make regression && make fault && scripts/run_tests.sh audit`.
