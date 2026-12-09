"""What the club computer can tell about itself.

When a match comes out short or stuttering, the cause is almost always in the
club: the computer went to sleep, its processor was saturated, or the link to
the camera hiccuped. This module measures those three things so the platform
knows the cause instead of deducing it.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import socket
import subprocess
import sys
import threading
import time


# The health thread ticks every second; if two ticks are this far apart the
# whole process was frozen, which in practice means Windows suspended the PC.
STALL_SECONDS = 20.0
LINK_CHECK_SECONDS = 30.0
RECORDING_CHECK_SECONDS = 60.0
LINK_HISTORY = 20            # ten minutes of link checks
# Every two minutes Windows is asked who is using the processor, how fast it
# is really running and how hot it is. A processor at 97% that does a third of
# the work it did ten minutes before is being slowed down (heat, power plan):
# only these numbers tell that apart from "it has too much to do".
# Asking Windows who uses the processor is not free (PowerShell and its WMI
# service took 5-20% of the club computer for a few seconds each time): every
# ten minutes is enough to know how the computer is doing.
PROBE_SECONDS = 600.0
PROBE_TIMEOUT_SECONDS = 25
PROBE_SCRIPT = (
    "$ErrorActionPreference='SilentlyContinue';"
    "$p=Get-CimInstance Win32_PerfFormattedData_PerfProc_Process|Select-Object Name,PercentProcessorTime;"
    "$c=Get-CimInstance Win32_PerfFormattedData_Counters_ProcessorInformation -Filter \"Name='_Total'\""
    "|Select-Object PercentProcessorPerformance,PercentofMaximumFrequency,ProcessorFrequency;"
    "$t=Get-CimInstance Win32_PerfFormattedData_Counters_ThermalZoneInformation"
    "|Select-Object Name,Temperature,PercentPassiveLimit;"
    "@{p=@($p);c=@($c);t=@($t)}|ConvertTo-Json -Compress -Depth 3"
)


def parse_probe(text: str, cores: int) -> dict[str, object] | None:
    """What the Windows probe printed, as the few numbers worth sending."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None

    def rows(key: str) -> list[dict]:
        value = data.get(key)
        return [item for item in (value if isinstance(value, list) else [value]) if isinstance(item, dict)]

    def number(value: object) -> float | None:
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    # One line per process instance ("ffmpeg", "ffmpeg#1"...), 100 = one whole thread.
    usage: dict[str, float] = {}
    for row in rows("p"):
        name = str(row.get("Name") or "").split("#", 1)[0].strip()
        percent = number(row.get("PercentProcessorTime"))
        if not name or percent is None or name.lower() in {"_total", "idle"}:
            continue
        usage[name] = usage.get(name, 0.0) + percent
    threads = max(1, int(cores or 1))
    top = sorted(usage.items(), key=lambda item: item[1], reverse=True)[:6]
    report: dict[str, object] = {
        "cpu_top": [{"name": name[:40], "percent": round(value / threads, 1)} for name, value in top if value > 0],
    }
    for row in rows("c")[:1]:
        report["cpu_speed_percent"] = number(row.get("PercentProcessorPerformance"))
        report["cpu_frequency_percent"] = number(row.get("PercentofMaximumFrequency"))
        report["cpu_mhz"] = number(row.get("ProcessorFrequency"))
    zones = []
    for row in rows("t")[:4]:
        kelvin = number(row.get("Temperature"))
        if kelvin is None or kelvin <= 0:
            continue
        zones.append({
            "zone": str(row.get("Name") or "")[-24:],
            "celsius": round(kelvin - 273.15, 1),
            # 100 = free to run; below that Windows is holding the processor back to cool it.
            "passive_limit": number(row.get("PercentPassiveLimit")),
        })
    if zones:
        report["thermal"] = zones
    return report


def windows_probe(cores: int, runner: Callable = subprocess.run) -> dict[str, object] | None:
    """Ask Windows (one short, low-priority PowerShell) for processes, speed and temperature."""
    if sys.platform != "win32":
        return None
    try:
        completed = runner(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", PROBE_SCRIPT],
            capture_output=True, text=True, timeout=PROBE_TIMEOUT_SECONDS,
            creationflags=0x08000000 | 0x00004000,   # no window, below-normal priority
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return parse_probe(completed.stdout or "", cores)


def _windows_cpu_times() -> tuple[float, float] | None:
    import ctypes
    from ctypes import wintypes

    idle, kernel, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
    if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        return None

    def value(filetime: object) -> float:
        return float((filetime.dwHighDateTime << 32) | filetime.dwLowDateTime)  # type: ignore[attr-defined]

    # Kernel time already includes the idle time.
    return value(idle), value(kernel) + value(user)


def _linux_cpu_times() -> tuple[float, float] | None:
    with open("/proc/stat", encoding="ascii") as stat:
        fields = [float(item) for item in stat.readline().split()[1:]]
    return fields[3] + (fields[4] if len(fields) > 4 else 0.0), sum(fields[:8])


def cpu_times() -> tuple[float, float] | None:
    """(idle, total) processor time of the whole computer, in arbitrary units."""
    try:
        if sys.platform == "win32":
            return _windows_cpu_times()
        if sys.platform.startswith("linux"):
            return _linux_cpu_times()
    except Exception:  # measuring must never raise, whatever the platform does
        return None
    return None


def cpu_model() -> str:
    try:
        if sys.platform == "win32":
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            ) as key:
                return str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).strip()
        if sys.platform.startswith("linux"):
            with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as info:
                for line in info:
                    if line.lower().startswith("model name"):
                        return line.split(":", 1)[1].strip()
    except Exception:
        pass
    try:
        return platform.processor() or platform.machine() or "desconocido"
    except Exception:
        return "desconocido"


def memory_status() -> tuple[float, float] | None:
    """(share in use 0-100, total gigabytes)."""
    try:
        if sys.platform == "win32":
            import ctypes

            class MemoryStatus(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = MemoryStatus()
            status.dwLength = ctypes.sizeof(MemoryStatus)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return None
            return float(status.dwMemoryLoad), status.ullTotalPhys / 1024 ** 3
        if sys.platform.startswith("linux"):
            values: dict[str, float] = {}
            with open("/proc/meminfo", encoding="ascii") as info:
                for line in info:
                    name, _, rest = line.partition(":")
                    values[name] = float(rest.split()[0])
            total = values["MemTotal"]
            available = values.get("MemAvailable", values.get("MemFree", 0.0))
            return round(100.0 * (total - available) / total, 1), total / 1024 ** 2
    except Exception:
        return None
    return None


def power_status() -> dict[str, object] | None:
    """Whether the computer runs on its battery (a notebook slows itself down there)."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        class PowerStatus(ctypes.Structure):
            _fields_ = [
                ("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte), ("BatteryLifePercent", ctypes.c_ubyte),
                ("SystemStatusFlag", ctypes.c_ubyte), ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong),
            ]

        status = PowerStatus()
        if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
            return None
        return read_power_status(status.ACLineStatus, status.BatteryFlag, status.BatteryLifePercent, status.SystemStatusFlag)
    except Exception:
        return None


def read_power_status(line: int, battery_flag: int, percent: int, saver: int) -> dict[str, object] | None:
    if battery_flag & 128 or line not in (0, 1):      # no battery at all (a desktop), or Windows does not know
        return None
    return {
        "on_battery": line == 0,
        "battery_percent": int(percent) if 0 <= percent <= 100 else None,
        "battery_saver": bool(saver & 1),
    }


def system_uptime_seconds() -> float | None:
    try:
        if sys.platform == "win32":
            import ctypes

            ctypes.windll.kernel32.GetTickCount64.restype = ctypes.c_ulonglong
            return ctypes.windll.kernel32.GetTickCount64() / 1000.0
        if sys.platform.startswith("linux"):
            with open("/proc/uptime", encoding="ascii") as uptime:
                return float(uptime.read().split()[0])
    except Exception:
        return None
    return None


def connect_milliseconds(host: str, port: int, timeout: float = 2.0) -> float | None:
    """Time to open a connection to the camera; ``None`` when it does not answer.

    Only the connection is opened and closed: it does not use one of the few
    video sessions the camera allows.
    """
    started = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return round((time.perf_counter() - started) * 1000.0, 1)
    except OSError:
        return None


def recording_steadiness(segment: Path, runner: Callable = subprocess.run) -> dict[str, float] | None:
    """How evenly the frames of a finished recording segment arrived.

    ``burst_share`` is the share of frames stamped together with the previous
    one (0 on a healthy link), ``longest_gap_ms`` the longest silence.
    """
    try:
        probe = runner(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "packet=pts_time", "-of", "csv=p=0", str(segment),
            ],
            capture_output=True, text=True, timeout=20, check=True,
            **({"creationflags": 0x08000000} if sys.platform == "win32" else {}),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    stamps: list[float] = []
    for line in probe.stdout.splitlines():
        try:
            stamps.append(float(line.split(",")[0]))
        except (ValueError, IndexError):
            continue
    stamps.sort()
    if len(stamps) < 20 or stamps[-1] <= stamps[0]:
        return None
    interval = (stamps[-1] - stamps[0]) / (len(stamps) - 1)
    steps = [later - earlier for earlier, later in zip(stamps, stamps[1:])]
    return {
        "fps": round(1.0 / interval, 1),
        "burst_share": round(sum(1 for step in steps if step < interval * 0.25) / len(steps), 3),
        "longest_gap_ms": round(max(steps) * 1000.0),
    }


def read_power_events(path: Path, limit: int = 6) -> list[dict[str, str]]:
    """Suspend/resume moments noted by the desktop app (it hears Windows say so)."""
    try:
        events = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(events, list):
        return []
    clean = [
        {"type": str(item.get("type", ""))[:24], "at": str(item.get("at", ""))[:32]}
        for item in events if isinstance(item, dict)
    ]
    return clean[-limit:]


class HealthMonitor:
    """Background measurements for the heartbeat's health report."""

    def __init__(
        self,
        storage_dir: Path,
        camera_address: Callable[[], tuple[str, int] | None] = lambda: None,
        latest_segment: Callable[[], Path | None] = lambda: None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.storage_dir = storage_dir
        # The desktop app says where it notes suspend/resume; the storage
        # folder is only the fallback (older desktop builds wrote it there).
        named = os.environ.get("COURTVISION_POWER_EVENTS", "").strip()
        self.power_events_path = Path(named) if named else storage_dir / "power-events.json"
        self.camera_address = camera_address
        self.latest_segment = latest_segment
        self.clock = clock
        self.wall_clock = wall_clock
        self.started_at = clock()
        self.cpu_model = cpu_model()
        self.cpu_cores = os.cpu_count() or 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_tick_wall: float | None = None
        self._cpu_previous = cpu_times()
        self._cpu_recent: deque[float] = deque(maxlen=60)   # one per second
        self._cpu_peak = 0.0
        self._stalls: deque[dict[str, object]] = deque(maxlen=5)
        self._stall_count = 0
        self._link: deque[float | None] = deque(maxlen=LINK_HISTORY)
        self._last_link_check = -LINK_CHECK_SECONDS
        self._recording: dict[str, float] | None = None
        self._recording_segment = ""
        self._last_recording_check = -RECORDING_CHECK_SECONDS
        self._probe: dict[str, object] | None = None
        self._probe_at: float | None = None
        self._last_probe = clock() - PROBE_SECONDS + 20.0     # first one 20 s after start
        self._probing = False

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="courtvision-health", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(1.0):
            try:
                self.tick()
            except Exception:  # measuring must never disturb the recording
                pass

    def tick(self) -> None:
        """One second of bookkeeping (public so tests can drive the clock)."""
        wall = self.wall_clock()
        with self._lock:
            previous = self._last_tick_wall
            self._last_tick_wall = wall
            if previous is not None and wall - previous >= STALL_SECONDS:
                self._stall_count += 1
                self._stalls.append({
                    "at": datetime.fromtimestamp(previous, timezone.utc).isoformat(timespec="seconds"),
                    "seconds": round(wall - previous),
                })
                # The pause would count as idle time and hide a busy processor.
                self._cpu_previous = cpu_times()
                return
        self._measure_cpu()
        now = self.clock()
        if now - self._last_link_check >= LINK_CHECK_SECONDS:
            self._last_link_check = now
            address = self.camera_address()
            if address is not None:
                measured = connect_milliseconds(*address)
                with self._lock:
                    self._link.append(measured)
        if now - self._last_probe >= PROBE_SECONDS and not self._probing and sys.platform == "win32":
            self._last_probe = now
            self._probing = True
            # On its own thread: the probe takes a second or two and this tick
            # is also what notices a frozen computer.
            threading.Thread(target=self._run_probe, name="courtvision-probe", daemon=True).start()
        if now - self._last_recording_check >= RECORDING_CHECK_SECONDS:
            self._last_recording_check = now
            segment = self.latest_segment()
            if segment is None:
                with self._lock:
                    self._recording = None
                    self._recording_segment = ""
            elif str(segment) != self._recording_segment:
                measured_recording = recording_steadiness(segment)
                with self._lock:
                    self._recording_segment = str(segment)
                    if measured_recording is not None:
                        self._recording = measured_recording

    def _run_probe(self) -> None:
        try:
            measured = windows_probe(self.cpu_cores)
            with self._lock:
                if measured is not None:
                    self._probe, self._probe_at = measured, self.wall_clock()
        except Exception:
            pass
        finally:
            self._probing = False

    def _measure_cpu(self) -> None:
        current = cpu_times()
        previous, self._cpu_previous = self._cpu_previous, current
        if current is None or previous is None:
            return
        idle, total = current[0] - previous[0], current[1] - previous[1]
        if total <= 0:
            return
        load = max(0.0, min(100.0, 100.0 * (1.0 - idle / total)))
        with self._lock:
            self._cpu_recent.append(load)
            self._cpu_peak = max(self._cpu_peak, load)

    def snapshot(self) -> dict[str, object]:
        """Health report for the next heartbeat (peaks restart with every report)."""
        memory = memory_status()
        uptime = system_uptime_seconds()
        with self._lock:
            recent = list(self._cpu_recent)
            peak, self._cpu_peak = self._cpu_peak, 0.0
            link = list(self._link)
            answered = [value for value in link if value is not None]
            report: dict[str, object] = {
                "cpu_model": self.cpu_model,
                "cpu_cores": self.cpu_cores,
                "cpu_percent": round(sum(recent) / len(recent), 1) if recent else None,
                "cpu_peak_percent": round(peak, 1) if recent else None,
                "memory_percent": memory[0] if memory else None,
                "memory_gb": round(memory[1], 1) if memory else None,
                "agent_uptime_seconds": round(self.clock() - self.started_at),
                "system_uptime_seconds": round(uptime) if uptime is not None else None,
                "camera_connect_ms": link[-1] if link else None,
                "camera_connect_max_ms": max(answered) if answered else None,
                "camera_connect_failures": sum(1 for value in link if value is None),
                "recording_feed": dict(self._recording) if self._recording else None,
                "stall_count": self._stall_count,
                "stalls": list(self._stalls),
            }
            if self._probe is not None and self._probe_at is not None and self.wall_clock() - self._probe_at < 3 * PROBE_SECONDS:
                report.update(self._probe)
        report["power_events"] = read_power_events(self.power_events_path)
        power = power_status()
        if power is not None:
            report["power"] = power
        return report
