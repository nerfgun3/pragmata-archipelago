"""Intro-tutorial hold and new-game save binding for the runner session (mixin of the session class)."""

from __future__ import annotations

from typing import Any, Optional

from bridge.chapter_state import ChapterStateError, parse_chapter_state
from bridge.ipc import ObserverSnapshot
from bridge.save_observer import build_fingerprint
from live_runner.constants import TUTORIAL_CHAPTER_HASH, TUTORIAL_RELEASE_MARKER


class TutorialMixin:
    _tutorial_hold = False                               # class defaults, so sessions built bare in tests work
    _tutorial_done = False                               # latched once the intro is seen finished (journal meta)
    _tutorial_now = False                                # the intro-finished signal holds in the current poll

    _nb_reason: Optional[str] = None
    _nb_logged: Optional[str] = None

    def _tutorial_meta_get(self) -> Optional[str]:
        try:
            return self.journal.get_meta("tutorial_done")
        except Exception:  # noqa: BLE001 - a journal without the accessor must not break the session
            return None

    def _release_tutorial(self, via: str, boot_id: Any = None) -> None:
        """Latch 'intro finished' in memory and journal meta, log it, and toast once how many items were waiting."""
        if self._tutorial_done:
            return
        self._tutorial_done = True
        try:
            self.journal.set_meta("tutorial_done", "1")
        except Exception:  # noqa: BLE001
            pass
        n = len(self._tutorial_held)
        self.log("tutorial_done", via=via, boot_id=boot_id, held=n)
        if n and self._notify == "on":
            self._toast("Intro finished: %d held item%s now delivered" % (n, " is" if n == 1 else "s are"))

    def _observe_tutorial(self, raw: dict, snap: ObserverSnapshot) -> None:
        """Track whether the intro is finished, in ready gameplay only (loading screens have transient data).

        Evidence is chapter chp_m010 cleared at least once (fresh, known block), or a ready game in a
        SHELTER_SCENES scene. The flag latches in memory and in journal meta ('tutorial_done').

        Fallback releases: the marker file <run_dir>/release_tutorial_hold (consumed once), and a manual-slot
        load or save in ready gameplay (_observe_tutorial_save). Slot-0 autosave and Continue loads never
        release, because autosaves may fire during the intro while a manual save is not offered."""
        self._tutorial_now = False
        if not self._tutorial_hold:
            return
        if not self._tutorial_done:
            marker = self.run_dir / TUTORIAL_RELEASE_MARKER
            try:
                if marker.exists():
                    marker.unlink()
                    self._release_tutorial("marker_file", snap.boot_id)
            except OSError:
                pass
        if self._wg_ready_since is None:
            return
        via = None
        if self._in_shelter:
            via = "shelter_scene"
        else:
            try:
                blk = (parse_chapter_state(raw.get("chapter_state"))
                       if isinstance(raw, dict) and raw.get("chapter_state") is not None else None)
            except ChapterStateError:
                blk = None
            if blk is not None and blk.known and blk.read_sequence == snap.sequence:
                ctx = blk.by_chapter().get(TUTORIAL_CHAPTER_HASH)
                if ctx is not None and ctx.cleared >= 1:
                    via = "chapter_cleared"
        if via is None:
            self._tutorial_intro_boots.add(snap.boot_id)      # a ready poll before the signal: the intro was observed
            return
        self._tutorial_now = True
        self._release_tutorial(via, snap.boot_id)

    def _observe_tutorial_save(self, blk: Any, snap: ObserverSnapshot) -> None:
        """Fallback release from the save observer, in ready gameplay only: a manual-slot load or save."""
        if not self._tutorial_hold or self._tutorial_done or self._wg_ready_since is None:
            return
        if blk is None or not blk.healthy_for(snap.boot_id):
            return
        if blk.last_game_load() is not None:
            self._release_tutorial("load", snap.boot_id)
        elif any(e.slot is not None and e.slot >= 1 for e in blk.saves):
            self._release_tutorial("manual_save", snap.boot_id)

    def _tutorial_hold_reason(self) -> Optional[str]:
        if self._tutorial_hold and not self._tutorial_done:
            return "held: tutorial not finished"
        return None

    def _new_game_bind_block(self, snap: ObserverSnapshot, blk: Any) -> Optional[str]:
        """Return None if a new-game bind is allowed now, else the reason.

        load_seen, fingerprint_exists and wrong_save mean the normal load-bound guard owns this save."""
        if self._save_load_key is not None or self._guard_pending:
            return "load_seen"
        if blk is None or not blk.healthy_for(snap.boot_id):
            return "observer_unhealthy"
        if blk.loads or blk.load_count or self._guard_seen is not None:
            return "load_seen"
        if self.journal.save_fingerprint() is not None:
            return "fingerprint_exists"
        if self._wrong_save is not None:
            return "wrong_save"
        if any(e.slot is not None and e.slot >= 1 for e in blk.saves):
            return "manual_save_seen"       # a manual slot was written before the signal: not a fresh game
        if snap.boot_id not in self._tutorial_intro_boots:
            return "intro_not_observed"     # the boot's first ready poll already showed 'finished': an existing save
        return None

    def _maybe_bind_new_game(self, raw: dict, snap: ObserverSnapshot, blk: Any) -> bool:
        """Bind the save fingerprint for a new game, which has no game load for the normal guard to wait on.

        The bind needs: no load event in this boot (a loaded save goes through the normal guard), no stored
        fingerprint, a healthy observer, the intro-finished signal in this poll, and a ready poll earlier in this
        boot (so a post-tutorial save loaded after an observer reset never binds as a new game); see
        _new_game_bind_block. No lineage baseline is taken: that is safe only because the tutorial hold guarantees
        zero deliveries before the bind. Blocked reasons appear in the status and as new_game_bind_blocked."""
        if not (self._tutorial_hold and self._tutorial_now):
            return False
        why = self._new_game_bind_block(snap, blk)
        if why is not None:
            self._nb_reason = why
            if why != self._nb_logged:
                self._nb_logged = why
                self.log("new_game_bind_blocked", reason=why, boot_id=snap.boot_id)
            return False
        fp = build_fingerprint(raw, blk, slot=0)
        fp["new_game"] = True
        if self.journal.set_save_fingerprint(fp, boot_id=snap.boot_id):
            self.log("save_fingerprint", verdict="bound_new_game", fingerprint=fp, boot_id=snap.boot_id)
        self._save_load_key = ("new_game", snap.boot_id)
        self._nb_reason = None
        return True

    def tutorial_status(self) -> tuple:
        """Return (tutorial_hold, held_count, save_guard) for status.json (read by the launcher).

        tutorial_hold: off | waiting_for_intro_end | released.
        save_guard: off | bound | wrong_save_suspected | pending_load | pending_new_game_bind:<reason>."""
        hold = "off" if not self._tutorial_hold else ("released" if self._tutorial_done else "waiting_for_intro_end")
        if not self._save_guard:
            sg = "off"
        elif self._wrong_save is not None:
            sg = "wrong_save_suspected"
        elif self._save_load_key is not None:
            sg = "bound"
        elif (self._tutorial_hold and self._tutorial_done and self._nb_reason
              and self._nb_reason not in ("load_seen", "fingerprint_exists", "wrong_save")):
            sg = "pending_new_game_bind:" + self._nb_reason
        else:
            sg = "pending_load"
        return hold, len(self._tutorial_held), sg
