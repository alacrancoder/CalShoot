"""Turning the scheduled sync on and off.

Wraps launchd, whose vocabulary is easy to get wrong. The trap: the job's
plist lives in ~/Library/LaunchAgents, so launchd loads it again at every
login. `bootout` alone therefore stops it only until the next login — a
persistent off needs `disable` as well, and turning it back on needs `enable`
before `bootstrap`.

The launchctl calls go through an injectable runner so the logic is testable
without touching the real scheduler.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

LABEL = "com.calshoot.sync"
PLIST_NAME = f"{LABEL}.plist"

# launchctl exit code for "no such service".
_NOT_LOADED = 113
# launchctl exit code for "service already loaded".
_ALREADY_LOADED = 37


def installed_plist() -> Path:
    """Where launchd expects to find the job."""
    return Path.home() / "Library" / "LaunchAgents" / PLIST_NAME


def domain() -> str:
    return f"gui/{os.getuid()}"


def target() -> str:
    return f"{domain()}/{LABEL}"


def run_launchctl(*args: str) -> tuple[int, str]:
    """Call launchctl. Returns (exit code, combined output)."""
    try:
        done = subprocess.run(
            ["launchctl", *args], capture_output=True, text=True, timeout=20
        )
        return done.returncode, (done.stdout or "") + (done.stderr or "")
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)


def parse_disabled(output: str, label: str = LABEL) -> bool:
    """Read a label's state out of `launchctl print-disabled`.

    Lines look like `"com.calshoot.sync" => disabled`. A label absent from the
    list has never been disabled, which means enabled.
    """
    for line in output.splitlines():
        if f'"{label}"' in line:
            return line.rstrip().endswith("disabled")
    return False


@dataclass(frozen=True)
class ScheduleState:
    installed: bool
    loaded: bool
    disabled: bool

    @property
    def on(self) -> bool:
        """True when syncs will keep happening, now and after a reboot."""
        return self.installed and self.loaded and not self.disabled

    def describe(self) -> str:
        if not self.installed:
            return "not installed"
        if self.loaded and not self.disabled:
            return "on — syncing on schedule"
        if not self.loaded and self.disabled:
            return "off"
        if self.loaded and self.disabled:
            return "on for now, but will not start again after you log out"
        return "off for now, but will start again when you next log in"


def read_state(run=run_launchctl) -> ScheduleState:
    code, _ = run("print", target())
    _, disabled_out = run("print-disabled", domain())
    return ScheduleState(
        installed=installed_plist().is_file(),
        loaded=code != _NOT_LOADED and code == 0,
        disabled=parse_disabled(disabled_out),
    )


def _unsupported() -> tuple[bool, str] | None:
    if sys.platform != "darwin":
        return False, "The scheduled sync uses launchd, which is macOS only."
    return None


def pause(run=run_launchctl) -> tuple[bool, str]:
    """Stop scheduled syncs, including across reboots."""
    unsupported = _unsupported()
    if unsupported:
        return unsupported

    state = read_state(run)
    if not state.installed:
        return False, (
            f"No scheduled job is installed at {installed_plist()}. "
            f"Nothing to pause."
        )
    if not state.loaded and state.disabled:
        return True, "Already off."

    if state.loaded:
        run("bootout", target())
    # Without this the job comes back by itself at the next login.
    code, output = run("disable", target())
    if code != 0:
        return False, f"launchctl could not disable the job: {output.strip() or code}"
    return True, "Off. Scheduled syncs are stopped and will stay stopped."


def resume(run=run_launchctl) -> tuple[bool, str]:
    """Start scheduled syncs again."""
    unsupported = _unsupported()
    if unsupported:
        return unsupported

    state = read_state(run)
    if not state.installed:
        return False, (
            f"No scheduled job is installed at {installed_plist()}. "
            f"Copy com.calshoot.sync.plist there first."
        )
    if state.on:
        return True, "Already on."

    # `disable` is sticky, so clear it before loading.
    run("enable", target())
    if not state.loaded:
        code, output = run("bootstrap", domain(), str(installed_plist()))
        if code not in (0, _ALREADY_LOADED):
            return False, f"launchctl could not load the job: {output.strip() or code}"
    return True, "On. Syncing on schedule again."
