"""Slideshow: periodically activate gallery assets on the Frame TV(s).

Runs in a daemon thread inside the integration (same threading model as the
gallery refresh), cycling through a filtered selection of local gallery
assets. The selection can be narrowed by tag and/or media-folder.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .const import (
    SLIDESHOW_DEFAULT_INTERVAL_SECONDS,
    SLIDESHOW_MAX_CONSECUTIVE_FAILURES,
    SLIDESHOW_MAX_INTERVAL_SECONDS,
    SLIDESHOW_MIN_INTERVAL_SECONDS,
)

_LOGGER = logging.getLogger(__name__)


class SlideshowManager:
    """Cycles gallery assets on the configured TVs until stopped."""

    def __init__(
        self,
        activate: Callable[..., Dict[str, Any]],
        list_assets: Callable[..., List[str]],
        state_check: Optional[Callable[..., Dict[str, Any]]] = None,
    ) -> None:
        self._activate = activate
        self._list_assets = list_assets
        # Optional callable returning a {"tvs": {...}} state report (as
        # GalleryService.tv_status). When set, the slideshow only activates
        # artwork while every target TV is in art mode, so it never switches
        # the picture while the TV is being watched.
        self._state_check = state_check

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._skip_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._config: Dict[str, Any] = {}
        self._order: List[str] = []
        self._index = 0
        self._current_asset_id: Optional[str] = None
        self._current_filename: Optional[str] = None
        self._last_error: Optional[str] = None
        self._shown_count = 0
        self._skipped_count = 0
        self._last_skip_state: Optional[str] = None
        self._consecutive_failures = 0
        self._started_at: Optional[float] = None

    # ------------------------------------------------------------------ API

    def status(self) -> Dict[str, Any]:
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
            return {
                "running": running,
                "config": dict(self._config),
                "assets_in_rotation": len(self._order),
                "index": self._index,
                "current_asset_id": self._current_asset_id,
                "current_filename": self._current_filename,
                "shown_count": self._shown_count,
                "skipped_count": self._skipped_count,
                "last_skip_state": self._last_skip_state,
                "consecutive_failures": self._consecutive_failures,
                "last_error": self._last_error,
            }

    def start(
        self,
        tv_ips: Optional[List[str]],
        tag: Optional[str],
        folder: Optional[str],
        interval_seconds: int,
        shuffle: bool,
    ) -> Dict[str, Any]:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                # Restart with the new configuration.
                self._stop_event.set()

        interval = max(SLIDESHOW_MIN_INTERVAL_SECONDS, min(SLIDESHOW_MAX_INTERVAL_SECONDS, int(interval_seconds)))

        asset_ids = self._list_assets(tag=tag, folder=folder)
        if not asset_ids:
            from .errors import NoRandomAssetsError

            raise NoRandomAssetsError("No gallery images match the selected collection")

        if shuffle:
            random.shuffle(asset_ids)
        else:
            asset_ids.sort()

        with self._lock:
            self._config = {
                "tv_ips": list(tv_ips) if tv_ips else None,
                "tag": tag,
                "folder": folder,
                "interval_seconds": interval,
                "shuffle": bool(shuffle),
            }
            self._order = asset_ids
            self._index = 0
            self._current_asset_id = None
            self._current_filename = None
            self._last_error = None
            self._shown_count = 0
            self._skipped_count = 0
            self._last_skip_state = None
            self._consecutive_failures = 0
            self._started_at = time.time()

            self._stop_event = threading.Event()
            self._skip_event = threading.Event()
            thread = threading.Thread(
                target=self._run,
                daemon=True,
                name="frame-art-slideshow",
            )
            self._thread = thread

        thread.start()
        return self.status()

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            if self._thread is not None:
                self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=15.0)
        return self.status()

    def skip(self) -> Dict[str, Any]:
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
            if not running:
                from .errors import InvalidInputError

                raise InvalidInputError("Slideshow is not running")
            self._skip_event.set()
            # Wake the wait loop early.
        return self.status()

    # ------------------------------------------------------------- internals

    def _run(self) -> None:
        _LOGGER.info("Slideshow started: %s", self._config)
        try:
            while not self._stop_event.is_set():
                self._show_next(force_state=True)
                if self._stop_event.is_set():
                    break

                interval = max(5, int(self._config.get("interval_seconds", SLIDESHOW_DEFAULT_INTERVAL_SECONDS)))
                # Back off on failures so a slow/overloaded TV gets room to
                # recover instead of being hammered at the configured interval.
                with self._lock:
                    failures = self._consecutive_failures
                effective = interval if failures == 0 else max(interval, min(interval * failures, 300))
                # While Art mode is off, poll cheaply so the slideshow resumes
                # within seconds of the TV returning to Art mode.
                effective = self._wait(effective)
                if self._stop_event.is_set():
                    break
        finally:
            _LOGGER.info("Slideshow stopped")
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None

    def _art_mode_state(self, force: bool = False) -> str:
        """Aggregated TV state: ``art``, ``on``, ``off`` or ``unknown``.

        Without a configured ``state_check`` the gating is unavailable and
        the slideshow keeps its legacy behaviour (returns ``art``).
        """
        if self._state_check is None:
            return "art"
        try:
            result = self._state_check(tv_ips=self._target_ips(), force=force)
        except Exception as exc:  # noqa: BLE001 - keep the slideshow alive
            _LOGGER.debug("Slideshow state check failed: %s", exc)
            return "unknown"
        tvs = (result or {}).get("tvs") or {}
        if not tvs:
            return "unknown"
        states = [str(item.get("state") or "unknown") for item in tvs.values()]
        if any(state == "off" for state in states):
            # One target TV being off is enough: switching that TV away from
            # its picture is pointless (and would wake nothing).
            return "off"
        if any(state == "unknown" for state in states):
            return "unknown"
        return "art" if all(state == "art" for state in states) else "on"

    def _target_ips(self) -> Optional[List[str]]:
        ips = self._config.get("tv_ips")
        return [str(ip) for ip in ips] if ips else None

    def _wait(self, seconds: float) -> float:
        """Wait up to ``seconds`` (or skip/stop).

        With art-mode gating active, the wait polls the (cached) TV state
        every 2 s and ends early when art mode is back after a skip or right
        after start, so the next picture shows promptly when allowed.
        """
        if self._state_check is None:
            # Legacy behaviour: plain interval wait.
            waited = 0.0
            while waited < seconds and not self._stop_event.is_set() and not self._skip_event.is_set():
                time.sleep(0.5)
                waited += 0.5
            self._skip_event.clear()
            return waited

        waited = 0.0
        poll_step = 2.0
        next_poll = waited  # poll on the first step too
        while waited < seconds and not self._stop_event.is_set() and not self._skip_event.is_set():
            time.sleep(0.5)
            waited += 0.5
            if waited >= next_poll:
                next_poll = waited + poll_step
                state = self._art_mode_state()
                # Resume promptly only when the cached state leaves the state
                # that caused the last skip (e.g. off -> art). This avoids a
                # tight loop when a stale cache said "art" but the fresh check
                # just before it skipped.
                if state == "art" and self._last_skip_state is not None and state != self._last_skip_state:
                    break
        self._skip_event.clear()
        return waited

    def _show_next(self, force_state: bool = False) -> None:
        state = self._art_mode_state(force=force_state)
        if state != "art":
            with self._lock:
                self._skipped_count += 1
                self._last_skip_state = state
            _LOGGER.info("Slideshow skips picture: TV state is %s (waiting for art mode)", state)
            return

        with self._lock:
            if not self._order:
                self._stop_event.set()
                return
            if self._index >= len(self._order):
                # Wrap around; reshuffle if configured.
                if self._config.get("shuffle"):
                    random.shuffle(self._order)
                self._index = 0
            asset_id = self._order[self._index]
            self._index += 1

        try:
            # Slideshow activations skip the trailing force-refresh: with short
            # intervals it would hammer the TV with constant full re-scans. The
            # next gallery refresh picks up the state anyway.
            result = self._activate(
                asset_id,
                tv_ips=self._config.get("tv_ips"),
                ensure_upload=True,
                activate=True,
                trigger_refresh=False,
                require_art_mode=True,
            )
            not_art = [
                entry for entry in result.get("results", {}).values()
                if entry.get("code") == "TV_NOT_ART_MODE"
            ]
            if not_art:
                # The TV left art mode between the pre-check and the switch
                # (or right at the switch moment). Treat it as a skip, not a
                # failure: keep the slideshow alive without hammering it.
                with self._lock:
                    self._skipped_count += 1
                    self._last_skip_state = "not_art"
                _LOGGER.info("Slideshow switch skipped: TV left art mode at switch moment")
                return
            all_ok = bool(result.get("results")) and all(
                entry.get("ok") for entry in result.get("results", {}).values()
            )
            with self._lock:
                self._current_asset_id = asset_id
                self._shown_count += 1
                self._last_skip_state = None  # successful show clears pending resume
                if all_ok:
                    self._consecutive_failures = 0
                    self._last_error = None
                else:
                    self._consecutive_failures += 1
                    errors = [
                        entry.get("error") or entry.get("code") or "unknown error"
                        for entry in result.get("results", {}).values()
                        if not entry.get("ok")
                    ]
                    self._last_error = "; ".join(errors)[:200]
        except Exception as exc:  # noqa: BLE001 - keep the slideshow alive
            _LOGGER.warning("Slideshow activation failed for %s: %s", asset_id, exc)
            with self._lock:
                self._consecutive_failures += 1
                self._last_error = str(exc)[:200]

        with self._lock:
            if self._consecutive_failures >= SLIDESHOW_MAX_CONSECUTIVE_FAILURES:
                _LOGGER.error(
                    "Slideshow stopping after %s consecutive failures: %s",
                    self._consecutive_failures,
                    self._last_error,
                )
                self._stop_event.set()
