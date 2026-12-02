"""Vespera watchdog service, restart policy and scheduled-task definitions.

The Windows service itself needs pywin32 and is built lazily (see
``build_service_class`` / module ``__getattr__``); every policy helper and XML
builder in this module is pure and testable on any platform.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from watchdog.heartbeat import BEAT_INTERVAL_S, MAX_MISSED_BEATS, HeartbeatMonitor

log = logging.getLogger(__name__)

SERVICE_NAME = "VesperaWatchdogService"
SERVICE_DISPLAY_NAME = "Vespera Watchdog (Core Heartbeat Guard)"
SERVICE_DESCRIPTION = (
    "Keeps Vespera alive. Watches the 500 ms core heartbeat and relaunches the "
    "core process with exponential backoff if it stops responding."
)
DEFAULT_INSTALL_DIR = r"C:\Vespera"
DEFAULT_CORE_EXE = rf"{DEFAULT_INSTALL_DIR}\core\VesperaCore.exe"
DEFAULT_GUARD_EXE = rf"{DEFAULT_INSTALL_DIR}\watchdog\VesperaWatchdog.exe"

TASK_TRIGGERS = ("Startup", "LogOn", "Unlock", "Resume")
TASK_FOLDER = "\\Vespera\\"
TASK_NAMES: Mapping[str, str] = {
    "Startup": "VesperaStartup",
    "LogOn": "VesperaLogOn",
    "Unlock": "VesperaUnlock",
    "Resume": "VesperaResume",
}
SESSION_UNLOCK = "SessionUnlock"
POWER_RESUME_SUBSCRIPTION = (
    "*[System[Provider[@Name='Microsoft-Windows-Power-Troubleshooter'] and EventID=1]]"
)

TASK_NAMESPACE = "http://schemas.microsoft.com/windows/2004/02/mit/task"


def build_service_config(
    *,
    core_exe: str = DEFAULT_CORE_EXE,
    install_dir: str = DEFAULT_INSTALL_DIR,
    guard_exe: str | None = None,
    restart_delay_ms: int = 1000,
    restart_attempts: int = 3,
) -> dict[str, Any]:
    """Complete ``sc.exe``-style service definition used by the installer."""

    return {
        "service_name": SERVICE_NAME,
        "display_name": SERVICE_DISPLAY_NAME,
        "description": SERVICE_DESCRIPTION,
        "start_type": "auto",
        "error_control": "normal",
        "account": "LocalSystem",
        "dependencies": [],
        "executable": guard_exe
        or install_dir.rstrip("\\") + "\\watchdog\\" + DEFAULT_GUARD_EXE.rsplit("\\", 1)[-1],
        "arguments": "--service",
        "core_exe": core_exe,
        "install_dir": install_dir,
        "restart_policy": build_restart_policy(
            delay_ms=restart_delay_ms, attempts=restart_attempts
        ),
        "heartbeat": {
            "pipe": "VesperaCoreHeartbeat",
            "interval_ms": int(BEAT_INTERVAL_S * 1000),
            "max_missed": MAX_MISSED_BEATS,
        },
    }


def build_restart_policy(*, delay_ms: int = 1000, attempts: int = 3) -> dict[str, Any]:
    """``sc.exe failure`` actions: restart after 1 s, 2 s, 5 s."""

    ladder = [1000, 2000, 5000]
    actions = [
        {"delay_ms": ladder[min(index, len(ladder) - 1)], "action": "restart"}
        for index in range(max(1, attempts))
    ]
    return {
        "reset_period_ms": 86_400_000,
        "reboot_message": "",
        "command": "",
        "actions": actions,
        "base_delay_ms": int(delay_ms),
    }


@dataclass(frozen=True, slots=True)
class RestartBackoff:
    """Exponential backoff shared by the service and the tests."""

    initial_delay_s: float = 1.0
    factor: float = 2.0
    max_delay_s: float = 30.0
    reset_after_s: float = 300.0

    def delay_for(self, attempt: int) -> float:
        if attempt < 1:
            raise ValueError("attempt must be >= 1")
        raw = self.initial_delay_s * (self.factor ** (attempt - 1))
        return round(min(raw, self.max_delay_s), 3)

    def as_dict(self) -> dict[str, float]:
        return {
            "initial_delay_s": self.initial_delay_s,
            "factor": self.factor,
            "max_delay_s": self.max_delay_s,
            "reset_after_s": self.reset_after_s,
        }


class CoreSupervisor:
    """Launches the core process and tracks backoff across crashes."""

    def __init__(
        self,
        launcher: Callable[[], int],
        *,
        backoff: RestartBackoff = RestartBackoff(),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._launcher = launcher
        self.backoff = backoff
        self._clock = clock
        self._attempts = 0
        self._last_crash: float | None = None
        self._pid: int | None = None

    @property
    def attempts(self) -> int:
        return self._attempts

    @property
    def pid(self) -> int | None:
        return self._pid

    def start(self) -> int:
        self._pid = int(self._launcher())
        return self._pid

    def note_healthy(self) -> None:
        """Reset the backoff ladder after a sustained healthy period."""

        self._attempts = 0
        self._last_crash = None

    def note_crash(self) -> float:
        """Record a crash and return the delay before the next launch."""

        now = self._clock()
        if (
            self._last_crash is not None
            and now - self._last_crash > self.backoff.reset_after_s
        ):
            self._attempts = 0
        self._attempts += 1
        self._last_crash = now
        return self.backoff.delay_for(self._attempts)

    async def restart(self) -> float:
        """Wait out the backoff delay, then relaunch. Returns the delay used."""

        delay = self.note_crash()
        log.warning("core crashed; restarting in %.1fs (attempt %d)", delay, self._attempts)
        await asyncio.sleep(delay)
        self.start()
        log.info("core relaunched with pid %s", self._pid)
        return delay


def _format_single_instance(trigger: str) -> str:
    return "<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>"


def _trigger_xml(trigger: str) -> str:
    if trigger == "Startup":
        return "<BootTrigger><Enabled>true</Enabled></BootTrigger>"
    if trigger == "LogOn":
        return "<LogonTrigger><Enabled>true</Enabled></LogonTrigger>"
    if trigger == "Unlock":
        return (
            "<SessionStateChangeTrigger><Enabled>true</Enabled>"
            f"<StateChange>{SESSION_UNLOCK}</StateChange>"
            "</SessionStateChangeTrigger>"
        )
    if trigger == "Resume":
        return (
            "<EventTrigger><Enabled>true</Enabled><Subscription>"
            f"{escape(POWER_RESUME_SUBSCRIPTION)}"
            "</Subscription></EventTrigger>"
        )
    raise ValueError(f"unknown task trigger: {trigger!r} (expected one of {TASK_TRIGGERS})")


def build_task_scheduler_xml(
    *,
    trigger: str,
    exe: str = DEFAULT_GUARD_EXE,
    args: str = "--pulse",
    working_dir: str | None = None,
    user_id: str = "S-1-5-18",
    description: str | None = None,
) -> str:
    """Return Task Scheduler 1.4 XML for one Vespera resilience trigger."""

    if trigger not in TASK_TRIGGERS:
        raise ValueError(f"unknown task trigger: {trigger!r} (expected one of {TASK_TRIGGERS})")
    arguments = f"<Arguments>{escape(args)}</Arguments>" if args else ""
    workdir = (
        f"<WorkingDirectory>{escape(working_dir)}</WorkingDirectory>" if working_dir else ""
    )
    desc = description or f"Vespera resilience guard ({trigger})"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<Task version="1.4" xmlns="{TASK_NAMESPACE}">
  <RegistrationInfo>
    <Description>{escape(desc)}</Description>
    <URI>\\Vespera\\Vespera{trigger}</URI>
  </RegistrationInfo>
  <Triggers>
    {_trigger_xml(trigger)}
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{escape(user_id)}</UserId>
      <LogonType>ServiceAccount</LogonType>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    {_format_single_instance(trigger)}
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>false</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <DisallowStartOnRemoteAppSession>false</DisallowStartOnRemoteAppSession>
    <UseUnifiedSchedulingEngine>true</UseUnifiedSchedulingEngine>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>4</Priority>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>3</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(exe)}</Command>
      {arguments}
      {workdir}
    </Exec>
  </Actions>
</Task>
"""


@dataclass(frozen=True, slots=True)
class SessionGuard:
    """The four scheduled-task triggers that resurrect Vespera per session event.

    Task Scheduler XML is generated from the same builder the shipped
    ``watchdog/tasks/*.xml`` files use, so the two can never drift.
    """

    exe: str = DEFAULT_GUARD_EXE
    args: str = "--pulse"
    working_dir: str = DEFAULT_INSTALL_DIR + "\\watchdog"
    user_id: str = "S-1-5-18"

    def task_name(self, trigger: str) -> str:
        try:
            return TASK_NAMES[trigger]
        except KeyError as exc:
            raise ValueError(f"unknown task trigger: {trigger!r}") from exc

    def task_path(self, trigger: str) -> str:
        return TASK_FOLDER + self.task_name(trigger)

    def xml(self, trigger: str) -> str:
        return build_task_scheduler_xml(
            trigger=trigger,
            exe=self.exe,
            args=self.args,
            working_dir=self.working_dir,
            user_id=self.user_id,
        )

    def definitions(self) -> dict[str, str]:
        return {trigger: self.xml(trigger) for trigger in TASK_TRIGGERS}


VesperaSessionGuard = SessionGuard


def launch_core(
    exe: str = DEFAULT_CORE_EXE,
    *,
    args: str = "",
    install_dir: str = DEFAULT_INSTALL_DIR,
    popen: Callable[..., Any] = subprocess.Popen,
) -> int:
    """Start the core detached. Returns its pid."""

    creationflags = 0
    if os.name == "nt":  # pragma: no cover - Windows only
        creationflags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | NEW_PROCESS_GROUP
    command = [exe, *([args] if args else [])]
    process = popen(
        command,
        cwd=install_dir if Path(install_dir).is_dir() else None,
        close_fds=True,
        creationflags=creationflags,
    )
    return int(process.pid)


async def run_watchdog_runtime(
    *,
    stop: asyncio.Event,
    monitor: HeartbeatMonitor | None = None,
    supervisor: CoreSupervisor | None = None,
    core_exe: str = DEFAULT_CORE_EXE,
) -> None:
    """Service body: watch heartbeats and restart the core when they stop."""

    monitor = monitor or HeartbeatMonitor()
    monitor.register("core")
    supervisor = supervisor or CoreSupervisor(lambda: launch_core(core_exe))
    restarting = asyncio.Lock()

    async def restart_core() -> None:
        if restarting.locked():
            return
        async with restarting:
            await supervisor.restart()

    async def on_lost(lost: Any) -> None:
        for notice in lost:
            log.error(
                "watchdog: %s silent for %.1fs (%d missed beats)",
                notice.source,
                notice.silence_s,
                notice.missed_beats,
            )
        await restart_core()

    poller = asyncio.create_task(monitor.run(on_lost))
    try:
        await stop.wait()
    finally:
        monitor.request_stop()
        poller.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await poller


def build_service_class() -> type:
    """Create the pywin32 ``ServiceFramework`` subclass on demand."""

    if os.name != "nt":
        raise OSError("The Vespera watchdog service can only run on Windows 11.")

    import servicemanager  # noqa: F401  (validated lazily)
    import win32event
    import win32service
    import win32serviceutil

    class VesperaWatchdogService(win32serviceutil.ServiceFramework):
        _svc_name_ = SERVICE_NAME
        _svc_display_name_ = SERVICE_DISPLAY_NAME
        _svc_description_ = SERVICE_DESCRIPTION

        def __init__(self, args: list[str]) -> None:
            super().__init__(args)
            self.hWaitStop = win32event.CreateEvent(None, 0, 0, None)
            self._stop = asyncio.Event()
            self._loop: asyncio.AbstractEventLoop | None = None

        def SvcStop(self) -> None:
            self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
            if self._loop is not None:
                self._loop.call_soon_threadsafe(self._stop.set)
            win32event.SetEvent(self.hWaitStop)

        def SvcDoRun(self) -> None:
            servicemanager.LogInfoMsg(f"{SERVICE_NAME} starting")
            try:
                self._loop = asyncio.new_event_loop()
                asyncio.set_event_loop(self._loop)
                self._loop.run_until_complete(run_watchdog_runtime(stop=self._stop))
            finally:
                self._loop.close()
                servicemanager.LogInfoMsg(f"{SERVICE_NAME} stopped")

    return VesperaWatchdogService


def main(argv: list[str] | None = None) -> int:
    """Entry point used by ``VesperaWatchdog.exe``."""

    if os.name != "nt":
        log.error("the watchdog service requires Windows 11")
        return 1
    import win32serviceutil

    argv = list(sys.argv[1:] if argv is None else argv)
    win32serviceutil.HandleCommandLine(build_service_class(), argv=argv)
    return 0


def __getattr__(name: str) -> Any:
    """Expose ``VesperaWatchdogService`` only where pywin32 exists."""

    if name == "VesperaWatchdogService":
        return build_service_class()
    raise AttributeError(name)


if __name__ == "__main__":  # pragma: no cover - Windows service entry point
    import sys

    raise SystemExit(main())
