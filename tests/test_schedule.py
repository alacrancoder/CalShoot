"""Tests for pausing and resuming the scheduled sync.

launchd's vocabulary is the thing worth pinning down: because the plist sits
in ~/Library/LaunchAgents, launchd reloads it at every login, so `bootout`
alone is not an off switch. These tests assert that `disable` is always part
of pausing and `enable` always part of resuming.
"""

from __future__ import annotations

import pytest

from calshoot import schedule


class FakeLaunchctl:
    """Stands in for the launchctl binary, recording what it was asked."""

    def __init__(self, *, loaded=True, disabled=False, fail_on=()):
        self.loaded = loaded
        self.disabled = disabled
        self.fail_on = set(fail_on)
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args):
        self.calls.append(args)
        verb = args[0]

        if verb in self.fail_on:
            return 1, f"launchctl: {verb} refused"
        if verb == "print":
            return (0, "state = running") if self.loaded else (113, "Could not find")
        if verb == "print-disabled":
            marker = "disabled" if self.disabled else "enabled"
            return 0, f'\tdisabled services = {{\n\t\t"{schedule.LABEL}" => {marker}\n'
        if verb == "bootout":
            self.loaded = False
            return 0, ""
        if verb == "bootstrap":
            self.loaded = True
            return 0, ""
        if verb == "disable":
            self.disabled = True
            return 0, ""
        if verb == "enable":
            self.disabled = False
            return 0, ""
        return 0, ""

    def verbs(self) -> list[str]:
        return [c[0] for c in self.calls]


@pytest.fixture
def installed(monkeypatch, tmp_path):
    """Pretend the job's plist is installed, and that we are on macOS."""
    plist = tmp_path / "com.calshoot.sync.plist"
    plist.write_text("<plist/>")
    monkeypatch.setattr(schedule, "installed_plist", lambda: plist)
    monkeypatch.setattr(schedule.sys, "platform", "darwin")
    return plist


@pytest.fixture
def not_installed(monkeypatch, tmp_path):
    monkeypatch.setattr(schedule, "installed_plist", lambda: tmp_path / "absent.plist")
    monkeypatch.setattr(schedule.sys, "platform", "darwin")


class TestParsingDisabledOutput:
    def test_reads_a_disabled_label(self):
        out = '\t\t"com.calshoot.sync" => disabled\n\t\t"com.other" => enabled'
        assert schedule.parse_disabled(out) is True

    def test_reads_an_enabled_label(self):
        out = '\t\t"com.calshoot.sync" => enabled'
        assert schedule.parse_disabled(out) is False

    def test_a_label_absent_from_the_list_counts_as_enabled(self):
        out = '\t\t"com.apple.something" => disabled'
        assert schedule.parse_disabled(out) is False

    def test_empty_output_counts_as_enabled(self):
        assert schedule.parse_disabled("") is False

    def test_another_labels_state_is_not_confused_for_ours(self):
        out = '\t\t"com.calshoot.sync.helper" => disabled\n\t\t"com.calshoot.sync" => enabled'
        # The exact-quoted match must win over the lookalike.
        assert schedule.parse_disabled(out) is False


class TestReadingState:
    def test_running_normally(self, installed):
        state = schedule.read_state(FakeLaunchctl(loaded=True, disabled=False))
        assert state.on is True
        assert state.describe() == "on — syncing on schedule"

    def test_cleanly_off(self, installed):
        state = schedule.read_state(FakeLaunchctl(loaded=False, disabled=True))
        assert state.on is False
        assert state.describe() == "off"

    def test_unloaded_but_still_enabled_warns_it_will_return(self, installed):
        # The trap: bootout without disable.
        state = schedule.read_state(FakeLaunchctl(loaded=False, disabled=False))
        assert state.on is False
        assert "next log in" in state.describe()

    def test_loaded_but_disabled_warns_it_will_not_return(self, installed):
        state = schedule.read_state(FakeLaunchctl(loaded=True, disabled=True))
        assert state.on is False
        assert "will not start again" in state.describe()

    def test_not_installed_is_reported_as_such(self, not_installed):
        state = schedule.read_state(FakeLaunchctl())
        assert state.installed is False
        assert state.describe() == "not installed"


class TestPause:
    def test_stops_it_and_makes_it_stick(self, installed):
        fake = FakeLaunchctl(loaded=True, disabled=False)
        ok, message = schedule.pause(fake)

        assert ok is True
        # Both verbs are required: bootout stops it now, disable keeps it off.
        assert "bootout" in fake.verbs()
        assert "disable" in fake.verbs()
        assert "stay stopped" in message

    def test_disables_even_when_it_was_not_loaded(self, installed):
        # Otherwise it would quietly come back at the next login.
        fake = FakeLaunchctl(loaded=False, disabled=False)
        schedule.pause(fake)
        assert "disable" in fake.verbs()

    def test_pausing_twice_is_harmless(self, installed):
        fake = FakeLaunchctl(loaded=False, disabled=True)
        ok, message = schedule.pause(fake)
        assert ok is True
        assert message == "Already off."
        assert fake.verbs().count("disable") == 0

    def test_reports_failure_when_launchctl_refuses(self, installed):
        fake = FakeLaunchctl(loaded=True, fail_on={"disable"})
        ok, message = schedule.pause(fake)
        assert ok is False
        assert "could not disable" in message

    def test_says_so_when_nothing_is_installed(self, not_installed):
        ok, message = schedule.pause(FakeLaunchctl())
        assert ok is False
        assert "Nothing to pause" in message


class TestResume:
    def test_starts_it_and_clears_the_disable(self, installed):
        fake = FakeLaunchctl(loaded=False, disabled=True)
        ok, message = schedule.resume(fake)

        assert ok is True
        assert "enable" in fake.verbs()
        assert "bootstrap" in fake.verbs()
        assert "again" in message

    def test_enable_comes_before_bootstrap(self, installed):
        # A disabled job cannot be bootstrapped; order matters.
        fake = FakeLaunchctl(loaded=False, disabled=True)
        schedule.resume(fake)
        verbs = fake.verbs()
        assert verbs.index("enable") < verbs.index("bootstrap")

    def test_resuming_when_already_on_does_nothing(self, installed):
        fake = FakeLaunchctl(loaded=True, disabled=False)
        ok, message = schedule.resume(fake)
        assert ok is True
        assert message == "Already on."
        assert "bootstrap" not in fake.verbs()

    def test_an_already_loaded_bootstrap_is_not_an_error(self, installed, monkeypatch):
        class AlreadyLoaded(FakeLaunchctl):
            def __call__(self, *args):
                if args[0] == "bootstrap":
                    self.calls.append(args)
                    return schedule._ALREADY_LOADED, "service already loaded"
                return super().__call__(*args)

        ok, _ = schedule.resume(AlreadyLoaded(loaded=False, disabled=True))
        assert ok is True

    def test_reports_failure_when_bootstrap_refuses(self, installed):
        fake = FakeLaunchctl(loaded=False, disabled=True, fail_on={"bootstrap"})
        ok, message = schedule.resume(fake)
        assert ok is False
        assert "could not load" in message

    def test_says_so_when_nothing_is_installed(self, not_installed):
        ok, message = schedule.resume(FakeLaunchctl())
        assert ok is False
        assert "Copy com.calshoot.sync.plist" in message


class TestOtherPlatforms:
    def test_pause_declines_off_macos(self, monkeypatch):
        monkeypatch.setattr(schedule.sys, "platform", "linux")
        ok, message = schedule.pause(FakeLaunchctl())
        assert ok is False
        assert "macOS only" in message

    def test_resume_declines_off_macos(self, monkeypatch):
        monkeypatch.setattr(schedule.sys, "platform", "linux")
        ok, message = schedule.resume(FakeLaunchctl())
        assert ok is False
        assert "macOS only" in message


class TestCommandsAreWired:
    def test_pause_and_resume_are_reachable(self):
        from calshoot.cli import build_parser

        for command in ("pause", "resume"):
            args = build_parser().parse_args([command])
            assert hasattr(args, "func")
