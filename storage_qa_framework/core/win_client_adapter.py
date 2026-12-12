"""Адаптер Windows-клиента хранилища (iSCSI + SMB) через PowerShell Remoting / WinRM.

Показывает, как наборы тестов, ориентированные на Linux, расширяются на
Windows-инициаторы: тесты написаны против
:class:`~storage_qa_framework.core.storage_manager.StorageInitiator`, а этот
адаптер отображает каждую операцию на командлеты PowerShell
(``Connect-IscsiTarget``, ``Get-Disk``, ``Initialize-Disk``, ``New-Partition``,
``Format-Volume``, ``New-SmbMapping``, ``Get-FileHash``).

Транспорты:

* :class:`WinRMTransport` - настоящая сессия ``pywinrm`` (NTLM/Kerberos/CredSSP).
* :class:`MockPowerShellTransport` - эмуляция перечисленных командлетов в памяти
  с состоянием, чтобы логика адаптера проверялась unit-тестами в CI без Windows-хостов.
"""

from __future__ import annotations

import abc
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

from storage_qa_framework.core.executor import CommandResult
from storage_qa_framework.core.storage_manager import StorageInitiator
from storage_qa_framework.exceptions import CommandError, ConnectionFailed
from storage_qa_framework.utils.retry import wait_until

LOG = logging.getLogger(__name__)


def ps_quote(value: str) -> str:
    """Заключает строковый литерал PowerShell в одинарные кавычки."""
    return "'" + value.replace("'", "''") + "'"


# =============================================================================
# Транспорты
# =============================================================================


class PowerShellTransport(abc.ABC):
    host: str

    @abc.abstractmethod
    def run_ps(self, script: str, timeout: float = 120) -> CommandResult: ...


class WinRMTransport(PowerShellTransport):
    def __init__(self, host: str, user: str, password: str, *, transport: str = "ntlm",
                 port: int = 5986, verify_tls: bool = True) -> None:
        try:
            import winrm  # type: ignore[import-untyped]
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise ConnectionFailed("pywinrm is not installed: pip install pywinrm") from exc
        scheme = "https" if port == 5986 else "http"
        self.host = host
        self._session = winrm.Session(
            f"{scheme}://{host}:{port}/wsman", auth=(user, password), transport=transport,
            server_cert_validation="validate" if verify_tls else "ignore",
        )

    def run_ps(self, script: str, timeout: float = 120) -> CommandResult:
        start_wall, start = time.time(), time.monotonic()
        wrapped = "$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'\n" + script
        resp = self._session.run_ps(wrapped)
        return CommandResult(script, resp.status_code, resp.std_out.decode(errors="replace"),
                             resp.std_err.decode(errors="replace"), time.monotonic() - start, self.host, start_wall)


@dataclass
class _MockDisk:
    number: int
    serial: str
    size: int
    partition_style: str = "RAW"
    is_offline: bool = True
    drive_letter: str | None = None
    fs: str | None = None


@dataclass
class _MockState:
    targets: dict[str, bool] = field(default_factory=dict)          # iqn -> подключён
    disks: dict[int, _MockDisk] = field(default_factory=dict)
    smb: dict[str, str] = field(default_factory=dict)               # буква диска -> UNC
    files: dict[str, bytes] = field(default_factory=dict)


class MockPowerShellTransport(PowerShellTransport):
    """Минимальный эмулятор командлетов: достаточно точный, чтобы прогнать логику адаптера."""

    def __init__(self, host: str = "win-mock", portal_targets: tuple[str, ...] = ()) -> None:
        self.host = host
        self.state = _MockState(targets={iqn: False for iqn in portal_targets})
        self.scripts: list[str] = []
        self._next_disk = 1

    def _ok(self, script: str, out: Any = "") -> CommandResult:
        text = out if isinstance(out, str) else json.dumps(out)
        return CommandResult(script, 0, text, "", 0.0, self.host)

    def _err(self, script: str, msg: str) -> CommandResult:
        return CommandResult(script, 1, "", msg, 0.0, self.host)

    def run_ps(self, script: str, timeout: float = 120) -> CommandResult:
        self.scripts.append(script)
        s = self.state
        if m := re.search(r"New-IscsiTargetPortal -TargetPortalAddress '([^']+)'", script):
            return self._ok(script, {"TargetPortalAddress": m[1]})
        if "Get-IscsiTarget" in script and "Connect-IscsiTarget" not in script:
            return self._ok(script, [{"NodeAddress": iqn, "IsConnected": c} for iqn, c in s.targets.items()])
        if m := re.search(r"Connect-IscsiTarget -NodeAddress '([^']+)'", script):
            if m[1] not in s.targets:
                return self._err(script, f"Connect-IscsiTarget : The target name is not found ({m[1]})")
            s.targets[m[1]] = True
            disk = _MockDisk(self._next_disk, serial=m[1], size=64 * 1024**2)
            s.disks[disk.number] = disk
            self._next_disk += 1
            return self._ok(script, {"IsConnected": True})
        if m := re.search(r"Disconnect-IscsiTarget -NodeAddress '([^']+)'", script):
            s.targets[m[1]] = False
            s.disks = {n: d for n, d in s.disks.items() if d.serial != m[1]}
            return self._ok(script)
        if "Get-Disk" in script and "Initialize-Disk" not in script:
            return self._ok(script, [{"Number": d.number, "SerialNumber": d.serial, "Size": d.size,
                                      "PartitionStyle": d.partition_style, "IsOffline": d.is_offline,
                                      "BusType": "iSCSI"} for d in s.disks.values()])
        if m := re.search(r"Initialize-Disk -Number (\d+).*?New-Partition.*?-DriveLetter (\w).*?"
                          r"Format-Volume -FileSystem (\w+)", script, re.S):
            disk = s.disks[int(m[1])]
            disk.is_offline, disk.partition_style = False, "GPT"
            disk.drive_letter, disk.fs = m[2], m[3]
            return self._ok(script, {"DriveLetter": m[2], "FileSystem": m[3], "HealthStatus": "Healthy"})
        if m := re.search(r"New-SmbMapping -LocalPath '(\w):' -RemotePath '([^']+)'", script):
            s.smb[m[1]] = m[2]
            return self._ok(script, {"Status": "OK", "LocalPath": f"{m[1]}:", "RemotePath": m[2]})
        if m := re.search(r"Remove-SmbMapping -LocalPath '(\w):'", script):
            s.smb.pop(m[1], None)
            return self._ok(script)
        if m := re.search(r"\$path = '([^']+)'; \$size = (\d+)", script):
            # детерминированное псевдослучайное содержимое, чтобы хэши воспроизводились в тестах
            data = hashlib.sha256(m[1].encode()).digest() * (int(m[2]) * 1024 * 1024 // 32)
            s.files[m[1].lower()] = data
            return self._ok(script, {"Hash": hashlib.sha256(data).hexdigest().upper()})
        if m := re.search(r"Get-FileHash -Path '([^']+)' -Algorithm (\w+)", script):
            stored = s.files.get(m[1].lower())
            if stored is None:
                return self._err(script, f"Get-FileHash : Cannot find path '{m[1]}'")
            digest = hashlib.new(m[2].lower(), stored).hexdigest().upper()
            return self._ok(script, {"Algorithm": m[2].upper(), "Hash": digest, "Path": m[1]})
        if "Test-NetConnection" in script:
            return self._ok(script, {"TcpTestSucceeded": True})
        return self._err(script, f"MockPowerShellTransport: unsupported script: {script[:120]}")


# =============================================================================
# Адаптер
# =============================================================================


@dataclass(frozen=True)
class WinDisk:
    number: int
    serial: str
    size: int
    partition_style: str
    is_offline: bool


class WindowsClientAdapter(StorageInitiator):
    def __init__(self, transport: PowerShellTransport) -> None:
        self.t = transport

    def _ps(self, script: str, timeout: float = 120) -> Any:
        res = self.t.run_ps(script, timeout)
        if not res.ok:
            raise CommandError(res)
        out = res.stdout.strip()
        return json.loads(out) if out.startswith(("{", "[")) else out

    # -- связность ----------------------------------------------------------------
    def test_port(self, host: str, port: int) -> bool:
        data = self._ps(f"Test-NetConnection -ComputerName {ps_quote(host)} -Port {port} "
                        f"-InformationLevel Detailed | Select-Object TcpTestSucceeded | ConvertTo-Json")
        return bool(data.get("TcpTestSucceeded"))

    # -- iSCSI --------------------------------------------------------------------
    def iscsi_login(self, portal: str, iqn: str) -> str:
        self._ps(f"New-IscsiTargetPortal -TargetPortalAddress {ps_quote(portal)} | "
                 f"Select-Object TargetPortalAddress | ConvertTo-Json")
        self._ps(f"Connect-IscsiTarget -NodeAddress {ps_quote(iqn)} -IsPersistent $false | "
                 f"Select-Object IsConnected | ConvertTo-Json")
        disk = wait_until(lambda: self.disk_for_target(iqn), timeout=60, interval=2,
                          description=f"Windows disk for {iqn}")
        return f"PhysicalDrive{disk.number}"

    def iscsi_logout(self, portal: str, iqn: str) -> None:
        self._ps(f"Disconnect-IscsiTarget -NodeAddress {ps_quote(iqn)} -Confirm:$false")

    def list_disks(self) -> list[WinDisk]:
        # -InputObject @(...) сохраняет JSON-массив при 0/1 результатах в Windows PowerShell 5.1 (нет -AsArray)
        data = self._ps("ConvertTo-Json -InputObject @(Get-Disk | Where-Object BusType -eq 'iSCSI' | "
                        "Select-Object Number,SerialNumber,Size,PartitionStyle,IsOffline)")
        rows = data if isinstance(data, list) else [data] if data else []
        return [WinDisk(int(r["Number"]), str(r["SerialNumber"]), int(r["Size"]), str(r["PartitionStyle"]),
                        bool(r["IsOffline"])) for r in rows]

    def disk_for_target(self, iqn: str) -> WinDisk | None:
        # tgt отдаёт серийник из IQN; на реальных массивах - через Get-IscsiSession | Get-Disk
        return next((d for d in self.list_disks() if iqn in d.serial or d.serial in iqn), None)

    def format_disk(self, number: int, letter: str, fs: str = "NTFS", label: str = "STORAGEQA") -> dict[str, Any]:
        script = (
            f"Set-Disk -Number {number} -IsOffline $false; "
            f"Initialize-Disk -Number {number} -PartitionStyle GPT -PassThru | "
            f"New-Partition -UseMaximumSize -DriveLetter {letter} | "
            f"Format-Volume -FileSystem {fs} -NewFileSystemLabel {ps_quote(label)} -Confirm:$false | "
            f"Select-Object DriveLetter,FileSystem,HealthStatus | ConvertTo-Json"
        )
        result: dict[str, Any] = self._ps(script, timeout=300)
        return result

    # -- SMB ----------------------------------------------------------------------
    def smb_map(self, unc: str, letter: str, user: str | None = None, password: str | None = None) -> None:
        creds = f" -UserName {ps_quote(user)} -Password {ps_quote(password or '')}" if user else ""
        self._ps(f"New-SmbMapping -LocalPath '{letter}:' -RemotePath {ps_quote(unc)}{creds} -Persistent $false | "
                 f"Select-Object Status,LocalPath,RemotePath | ConvertTo-Json")

    def smb_unmap(self, letter: str) -> None:
        self._ps(f"Remove-SmbMapping -LocalPath '{letter}:' -Force -UpdateProfile")

    # -- целостность данных -------------------------------------------------------
    def write_test_file(self, path: str, size_mb: int) -> str:
        script = (
            f"$path = {ps_quote(path)}; $size = {size_mb}; "
            "$buf = New-Object byte[] (1MB); $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create(); "
            "$fs = [System.IO.File]::Open($path, 'Create', 'Write', 'None'); "
            "try { for ($i = 0; $i -lt $size; $i++) { $rng.GetBytes($buf); $fs.Write($buf, 0, $buf.Length) }; "
            "$fs.Flush($true) } finally { $fs.Dispose() }; "
            "Get-FileHash -Path $path -Algorithm SHA256 | Select-Object Hash | ConvertTo-Json"
        )
        return str(self._ps(script, timeout=600)["Hash"]).lower()

    def checksum(self, path: str, algorithm: str = "SHA256") -> str:
        data = self._ps(f"Get-FileHash -Path {ps_quote(path)} -Algorithm {algorithm} | "
                        f"Select-Object Algorithm,Hash,Path | ConvertTo-Json")
        return str(data["Hash"]).lower()
