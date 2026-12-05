"""Unit tests for art-mode gating (slideshow) and the tv_state mapping."""

import pytest

from custom_components.samsung_frame_art.service import tv_state_of
from custom_components.samsung_frame_art.slideshow import SlideshowManager
from custom_components.samsung_frame_art.tv_client import TVSnapshot


class _Snap:
    """Stand-in for TVSnapshot in tv_state_of tests."""

    def __init__(self, online=True, supported=True, artmode=None):
        self.online = online
        self.supported = supported
        self.artmode = artmode


@pytest.mark.parametrize(
    "snapshot,expected",
    [
        (_Snap(online=False, supported=False, artmode=None), "off"),
        (_Snap(online=True, supported=True, artmode=True), "art"),
        (_Snap(online=True, supported=True, artmode=False), "on"),
        (_Snap(online=True, supported=True, artmode=None), "unknown"),
        (_Snap(online=True, supported=False, artmode=None), "on"),
    ],
)
def test_tv_state_of(snapshot, expected):
    assert tv_state_of(snapshot) == expected


def test_tvsnapshot_has_artmode_field():
    snap = TVSnapshot(
        online=True, supported=True, available_ids=set(), available_items={},
        active_id="abc", artmode=True,
    )
    assert snap.artmode is True
    assert tv_state_of(snap) == "art"


def _make_manager(state_report, calls):
    def activate(asset_id, **kwargs):
        calls.append(asset_id)
        return {"results": {"ip": {"ok": True}}}

    def state_check(tv_ips=None, force=False):
        return {"tvs": {"ip": dict(state_report)}}

    manager = SlideshowManager(
        activate=activate,
        list_assets=lambda tag=None, folder=None: ["a1", "a2"],
        state_check=state_check,
    )
    manager._config = {"tv_ips": ["ip"], "shuffle": False, "interval_seconds": 600}
    manager._order = ["a1", "a2"]
    return manager


def test_show_next_skips_when_tv_not_in_art_mode():
    calls = []
    manager = _make_manager({"state": "on"}, calls)

    manager._show_next(force_state=True)

    assert calls == []
    assert manager.status()["skipped_count"] == 1
    assert manager.status()["last_skip_state"] == "on"
    assert not manager._stop_event.is_set()


def test_show_next_runs_when_tv_in_art_mode():
    calls = []
    manager = _make_manager(
        {"state": "art", "active_content_id": None, "artmode": True}, calls
    )

    manager._show_next(force_state=True)

    assert calls == ["a1"]
    assert manager.status()["shown_count"] == 1
    assert manager.status()["skipped_count"] == 0


def test_show_next_resumes_after_art_mode_returns():
    calls = []
    manager = _make_manager({"state": "off"}, calls)

    manager._show_next(force_state=True)
    assert calls == []
    assert manager._last_skip_state == "off"

    states = iter([{"state": "art", "artmode": True}])
    manager._state_check = lambda **kwargs: {"tvs": {"ip": next(states)}}
    manager._show_next(force_state=True)

    assert calls == ["a1"]
    assert manager._last_skip_state is None


def test_legacy_behaviour_without_state_check():
    """Without state_check the slideshow keeps its old always-show behaviour."""
    calls = []
    manager = SlideshowManager(
        activate=lambda asset_id, **kw: calls.append(asset_id) or {"results": {"ip": {"ok": True}}},
        list_assets=lambda tag=None, folder=None: ["a1"],
    )
    manager._config = {"tv_ips": ["ip"], "shuffle": False, "interval_seconds": 600}
    manager._order = ["a1"]

    manager._show_next(force_state=True)
    assert calls == ["a1"]


def test_state_check_failure_is_not_hard_error():
    calls = []

    def broken(**kwargs):
        raise RuntimeError("tv down")

    manager = SlideshowManager(
        activate=lambda asset_id, **kw: calls.append(asset_id) or {"results": {"ip": {"ok": True}}},
        list_assets=lambda tag=None, folder=None: ["a1"],
        state_check=broken,
    )
    manager._config = {"tv_ips": ["ip"], "shuffle": False, "interval_seconds": 600}
    manager._order = ["a1"]

    manager._show_next(force_state=True)
    assert calls == []
    assert manager.status()["last_skip_state"] == "unknown"
    assert not manager._stop_event.is_set()


def test_multi_tv_requires_all_in_art_mode():
    """One TV outside art mode is enough to hold the slideshow back."""
    calls = []

    def multi(**kwargs):
        return {"tvs": {"ip1": {"state": "art"}, "ip2": {"state": "on"}}}

    manager = SlideshowManager(
        activate=lambda asset_id, **kw: calls.append(asset_id) or {"results": {"ip1": {"ok": True}}},
        list_assets=lambda tag=None, folder=None: ["a1"],
        state_check=multi,
    )
    manager._config = {"tv_ips": ["ip1", "ip2"], "shuffle": False, "interval_seconds": 600}
    manager._order = ["a1"]

    manager._show_next(force_state=True)
    assert calls == []
    assert manager.status()["last_skip_state"] == "on"


def test_tv_leaving_art_mode_at_switch_is_soft_skip():
    """When the TV leaves art mode between pre-check and the switch moment,
    activate_asset must refuse the switch (TV_NOT_ART_MODE) and the slideshow
    must treat it as a skip — never yank the TV back into art mode while the
    user is watching."""
    calls = []

    def activate(asset_id, **kwargs):
        calls.append((asset_id, kwargs))
        return {"results": {"ip": {"ok": False, "code": "TV_NOT_ART_MODE", "retryable": True}}}

    manager = SlideshowManager(
        activate=activate,
        list_assets=lambda tag=None, folder=None: ["a1"],
        state_check=lambda tv_ips=None, force=False: {"tvs": {"ip": {"state": "art"}}},
    )
    manager._config = {"tv_ips": ["ip"], "shuffle": False, "interval_seconds": 600}
    manager._order = ["a1"]

    manager._show_next(force_state=True)

    # The activation itself was asked to require art mode:
    assert calls and calls[0][1].get("require_art_mode") is True
    # …and the failure became a soft skip, not a failure:
    status = manager.status()
    assert status["skipped_count"] == 1
    assert status["last_skip_state"] == "not_art"
    assert status["consecutive_failures"] == 0
    assert not manager._stop_event.is_set()
