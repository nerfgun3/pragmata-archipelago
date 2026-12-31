"""Which AP save folder a profile uses and how an older seed's files are cleared out of it."""
from __future__ import annotations

from pathlib import Path
import json

from launcher.api_support import write_json_atomic
from launcher.session_constants import ACTIVE_PHASES
from launcher.session_texts import (CLEAR_TEXT, EVICT_NOTE, EVICTED_TEXT, GAME_QUIT_TEXT, RESTORE_NOTE,
                                    RESTORE_TEXT)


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

    # ------------------------------------------------ automatic room-making and restore (2026-12-31)
    def _evictable_gen(self, folder, holder, new_pid):
        """The library gen that makes `folder` safe to hand to another seed, else None. Eligible only when `holder` is
        not the profile being started, has no active session, and its latest library gen verifies AND the folder's
        files hash-equal that gen (nothing unsnapshotted)."""
        from launcher import pool
        if holder == new_pid:
            return None
        if self.state and self.state.get("phase") in ACTIVE_PHASES and self.state.get("profile") == holder:
            return None
        try:
            sm = self._sm()
            n = sm.latest_gen(holder)
            if n is None:
                return None
            want = sm.verify_gen(holder, n)
            d = Path(self._get_layout().app_dir) / "remote" / folder
            have = pool.tree_hashes(d) if d.is_dir() else {}
        except Exception:  # noqa: BLE001
            return None
        return n if have == dict(want) else None

    def _room_for(self, pid):
        """(folder, victim pid or None, victim gen or None): a free folder, else the least recently played eligible one.
        Raises PoolFull (plain text) when every folder holds progress that is not backed up."""
        from launcher import pool
        reg = self._registry()
        for f, v in pool.read_assignments(reg).items():
            if v is None:
                return f, None, None
        for f, v in pool.lru_order(reg, exclude=pid):
            n = self._evictable_gen(f, v["profile_id"], pid)
            if n is not None:
                return f, v["profile_id"], n
        raise pool.PoolFull(pool.FRIENDLY_FULL_TEXT)

    def _evict_note(self, victim):
        try:
            prof = self.P.load_profile(self.home, victim)
            seed, slot = prof.seed_name, prof.slot
        except Exception:  # noqa: BLE001
            seed, slot = victim, "?"
        return seed, slot

    def _restore_marker_path(self, pid):
        return self.P.profile_dir(self.home, pid) / "pool_restore_pending.json"

    def _read_restore_marker(self, pid):
        try:
            m = json.loads(self._restore_marker_path(pid).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return m if isinstance(m, dict) and m.get("pid") == pid and isinstance(m.get("folder"), str) \
            and isinstance(m.get("gen"), int) else None

    def _drop_restore_marker(self, pid):
        try:
            self._restore_marker_path(pid).unlink()
        except OSError:
            pass

    def _pool_room_step(self, pid):
        """play(), before the seed step. A new seed with all folders taken evicts the least recently played eligible
        one (its save stays in the library); a profile that lost its folder gets one back and its latest library gen
        restored into it. Returns a play() error dict or None."""
        from launcher import pool
        if self._legacy_ap_dir(pid):
            return None
        reg = self._registry()
        sm = self._sm()
        held = next((f for f, v in pool.read_assignments(reg).items() if v and v["profile_id"] == pid), None)
        mk = self._read_restore_marker(pid)
        if mk and held != mk["folder"]:
            self._drop_restore_marker(pid)    # a stale marker (folder reassigned): never act on it
            mk = None
        gen = sm.latest_gen(pid)
        if mk is None and (held or (gen is None and any(v is None for v in pool.read_assignments(reg).values()))):
            return None
        if self._game_running() is not False:
            return {"ok": False, "error": "game_running", "text": GAME_QUIT_TEXT}
        note = None
        if mk is None:
            folder, victim, vgen = self._room_for(pid)
            if victim:
                seed, slot = self._evict_note(victim)
                a = pool.read_assignments(reg)[folder]
                note = EVICT_NOTE.format(seed=seed, slot=slot, date=pool.last_used(a)[:8] or "earlier")
            if gen is None:           # a new seed: it starts empty (release clear step) / from the template (dev)
                if self._is_release_build():
                    write_json_atomic(self._clear_marker_path(pid), {"pid": pid, "folder": folder, "files": None,
                                                                "created_utc": self._utc()})
                pool.take_over(reg, folder, pid, victim=victim, victim_gen=vgen)
                self._log_recovery({"note": "pool_evict", "folder": folder, "victim": victim, "gen": vgen})
                self._pool_note = note
                if not self._is_release_build():
                    return None
                r = self._release_clear_step(pid)
                if r and r.get("error") == "steam_restart_needed" and note:
                    r["text"] = note + " " + r["text"]
                return r
            write_json_atomic(self._restore_marker_path(pid), {"pid": pid, "folder": folder, "gen": gen,
                                                              "created_utc": self._utc()})
            pool.take_over(reg, folder, pid, victim=victim, victim_gen=vgen, keep_evicted=True)
            self._log_recovery({"note": "pool_restore_start", "folder": folder, "victim": victim, "gen": gen})
            mk = {"pid": pid, "folder": folder, "gen": gen}
        return self._run_restore(pid, mk, note)

    def _run_restore(self, pid, mk, note=None):
        from launcher import pool
        folder, gen = mk["folder"], mk["gen"]
        remote = Path(self._get_layout().app_dir) / "remote"
        want = dict(self._sm().verify_gen(pid, gen))
        d = remote / folder
        if (pool.tree_hashes(d) if d.is_dir() else {}) == want:
            self._finish_restore(pid)          # a crash after the copy: nothing left to do
            return None
        pend = self._pending_clear
        if pend and pend.get("pid") != pid:
            self._pending_clear = None
        if self.probes.steam_running():
            self._pending_clear = {"pid": pid, "folder": folder, "template": None, "restore": gen}
            self._log_recovery({"note": "pool_restore_pending", "folder": folder, "gen": gen})
            text = ((note + " ") if note else "") + RESTORE_NOTE + " " + RESTORE_TEXT
            return {"ok": False, "error": "steam_restart_needed", "text": text, "reason": "restore_save"}
        self._restore_files(pid, folder, gen)
        return None

    def _restore_files(self, pid, folder, gen):
        """Steam is closed: archive and clear the folder, copy the gen's files (hash-verified against the gen manifest)
        and only then drop the marker and the evicted record. Safe to repeat after a crash at any point."""
        from launcher import pool
        sm = self._sm()
        want = dict(sm.verify_gen(pid, gen))
        remote = Path(self._get_layout().app_dir) / "remote"
        pool.archive_and_clear(remote, folder, steam_running=False, home=self.home)
        src = sm.gen_dir(pid, gen)
        for rel in sorted(want):
            pool._copy_verified(src / rel, remote / folder / rel)
        if pool.tree_hashes(remote / folder) != want:
            raise pool.PoolError(f"{folder} does not match the stored save after the restore")
        self._finish_restore(pid)
        self._log_recovery({"note": "pool_restored", "folder": folder, "gen": gen})

    def _finish_restore(self, pid):
        from launcher import pool
        pool.drop_evicted(self._registry(), pid)
        self._drop_restore_marker(pid)

    def _pending_clear_valid(self, pend) -> bool:
        """Release: the folder is still assigned to that pid and the pid still has no library gen."""
        from launcher import pool
        try:
            if pend.get("restore") is not None:   # restore: assigned to that pid, marker names this folder and gen
                mk = self._read_restore_marker(pend["pid"])
                held = pool.read_assignments(self._registry()).get(pend["folder"])
                return bool(mk and mk["folder"] == pend["folder"] and mk["gen"] == pend["restore"]
                            and held and held["profile_id"] == pend["pid"])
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

