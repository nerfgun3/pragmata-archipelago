"""Which AP save folder a profile uses and how an older seed's files are cleared out of it."""
from __future__ import annotations

from pathlib import Path
import json

from launcher.api_support import write_json_atomic
from launcher.session_texts import CLEAR_TEXT, EVICTED_TEXT


class SaveFoldersMixin:
    """AP save folder and pool methods of the Supervisor."""

    def _template_for(self, profile):
        """A release ships no start save: the player starts a new game in an empty AP folder."""
        return None

    def _ensure_pool(self):
        """A release has no template and no pool folders; the AP folder is created empty (redirect.ensure_ap_folder)."""

    def _legacy_ap_dir(self, pid):
        """A non-pool AP folder this profile already used (sessions/*/state.json ap_dir) and that still exists."""
        from launcher import pool
        remote = self._get_layout().app_dir / "remote"
        found = None
        for p in sorted((self.home / "sessions").glob("*/state.json")):
            try:
                st = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            d = st.get("ap_dir") if isinstance(st, dict) and st.get("profile") == pid else None
            if isinstance(d, str) and d not in pool.POOL_FOLDERS and self._redir().valid_dir_name(d) \
                    and (remote / d).is_dir():
                found = d
        return found

    def _registry(self):
        """The shared pool registry (<app_dir>/pragmata-ap-pool.json); adopts <home>/pool.json once."""
        from launcher import pool
        return pool.open_registry(self._get_layout().app_dir, self.home)

    def _ap_folder(self, pid, assign=False):
        from launcher import pool
        legacy = self._legacy_ap_dir(pid)
        if legacy:
            return legacy
        reg = self._registry()
        held = any(v and v["profile_id"] == pid for v in pool.read_assignments(reg).values())
        if not held and self._sm().latest_gen(pid) is not None:
            raise pool.PoolError(EVICTED_TEXT)
        if self._is_release_build():
            return pool.assign(reg, pid, friendly=True) if assign else pool.peek(reg, pid, friendly=True)
        return pool.assign(reg, pid) if assign else pool.peek(reg, pid)

    def _seed_step(self, pid):
        """play(): a new profile's pool folder must start empty (new game). Returns a play() error dict or None."""
        if self._sm().latest_gen(pid) is not None:
            # A profile with its own library gen owes no clear; a leftover marker must never act later.
            self._drop_clear_marker(pid)
            return None
        return self._release_clear_step(pid)

    def _pending_clear_valid(self, pend) -> bool:
        """Release: the folder is still assigned to that pid and the pid still has no library gen."""
        from launcher import pool
        try:
            held = pool.read_assignments(self._registry()).get(pend["folder"])
            return bool(held and held["profile_id"] == pend["pid"]) and self._sm().latest_gen(pend["pid"]) is None
        except Exception:  # noqa: BLE001
            return False

    def _clear_marker_path(self, pid):
        return self.P.profile_dir(self.home, pid) / "pool_clear_pending.json"

    def _read_clear_marker(self, pid, folder):
        """The persisted clear-pending marker for (pid, folder), else None (a marker for another folder is dropped)."""
        p = self._clear_marker_path(pid)
        try:
            m = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if isinstance(m, dict) and m.get("pid") == pid and m.get("folder") == folder:
            return m
        self._drop_clear_marker(pid)
        return None

    def _drop_clear_marker(self, pid):
        try:
            self._clear_marker_path(pid).unlink()
        except OSError:
            pass

    def _release_clear_step(self, pid):
        """Release: a new profile's pool folder must start empty (new game). Old files are archived (verified) and
        removed only while Steam is closed; with Steam running offer the existing close-Steam flow. A persisted marker
        (<home>/profiles/<pid>/pool_clear_pending.json, written before the assignment) keeps the clear owed across a
        failure or a launcher restart, so old files are never adopted. None = nothing to do."""
        from launcher import pool
        try:
            layout = self._get_layout()
            folder = self._ap_folder(pid)
            if folder not in pool.POOL_FOLDERS or self._game_running() is not False:
                return None
            remote = Path(layout.app_dir) / "remote"
            old = pool.folder_files(remote, folder)
            marker = self._read_clear_marker(pid, folder)
            if not old:
                if marker:
                    self._drop_clear_marker(pid)   # the folder is already empty: the clear is done
                return None
            held = pool.read_assignments(self._registry()).get(folder)
            if held and held["profile_id"] == pid and not marker:
                return None   # this profile already holds the folder: its files are its own, never clear them
            if not marker:
                write_json_atomic(self._clear_marker_path(pid), {"pid": pid, "folder": folder, "files": len(old),
                                                            "created_utc": self._utc()})
            pend = self._pending_clear
            if pend and pend.get("pid") != pid:
                self._pending_clear = None   # a stale pending clear of another profile is cancelled
            steam_on = bool(self.probes.steam_running())
            pool.assign(self._registry(), pid, friendly=True)
            if steam_on:
                self._pending_clear = {"pid": pid, "folder": folder, "template": None}
                self._log_recovery({"note": "seed_step_clear_pending", "folder": folder, "extras": old})
                return {"ok": False, "error": "steam_restart_needed", "text": CLEAR_TEXT, "reason": "clear_old_files"}
            res = pool.archive_and_clear(remote, folder, steam_running=False, home=self.home)
            self._drop_clear_marker(pid)
            self._log_recovery({"note": "seed_step_cleared", "folder": folder, "archived": res.get("archived"),
                                "extras": res.get("files")})
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": "pool", "text": str(e)}
        return None

