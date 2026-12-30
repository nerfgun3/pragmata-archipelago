"""The checks behind the Play button: install, game, Steam, room, saves and the AP save folder."""
from __future__ import annotations

from pathlib import Path
import dataclasses

from launcher.api_support import ApiError, api_method
from launcher.install import is_baseline
from launcher.session_constants import ACTIVE_PHASES, EXE_NAME
from launcher.session_texts import CLOUD_TEXT, GAME_UPDATE_PENDING_TEXT


class PreflightMixin:
    """Preflight checks of the Supervisor."""

    def _checks(self, pid):
        out = []

        def add(code, ok, text, **extra):
            out.append({"code": code, "ok": bool(ok), "text": text, **extra})
        profile, layout, rep = self._check_install(add, pid)
        self._pf_game = None
        if layout is not None:
            self._game_update_check(add, layout)
        self._check_game_closed(add)
        self._check_steam(add, pid)
        self._redirect_checks(add, pid, layout, rep, profile)
        sm = self._sm()
        profile = self._check_room(add, profile)
        self._check_catalog(add, profile)
        return out, profile, sm

    def _check_install(self, add, pid):
        """Profile, Steam layout and the mod files. Returns (profile, layout, verify report)."""
        profile = layout = rep = None
        try:
            profile = self.P.load_profile(self.home, pid)
            add("profile", True, "Profile is complete.")
        except Exception as e:  # noqa: BLE001
            add("profile", False, f"The profile is not complete: {e}")
        try:
            layout = self._get_layout()
            add("steam_layout", True, "Steam and PRAGMATA were found.")
        except ApiError as e:
            add("steam_layout", False, e.text)
        if layout is not None:
            try:
                rep = self._verify(layout.game_dir, self.home / "install" / "records")
            except Exception as e:  # noqa: BLE001
                add("install", False, f"Could not check the mod installation: {e}")
        if rep is not None:
            if rep.kind == "installed_ok":
                add("install", True, "Mod is installed and verified.")
            elif is_baseline(rep.kind):
                add("install", False, "Mod not installed: press Install")
            else:
                add("install", False, f"The mod files are {rep.kind}; press Install or Uninstall to repair.")
            es = (rep.exe or {}).get("status")
            add("exe_pin", es == "ok", "PRAGMATA.exe matches the supported build." if es == "ok" else
                ("The game was updated; the mod needs an update." if es == "mismatch_game_updated"
                 else f"PRAGMATA.exe could not be checked ({es})."))
            ls = str((rep.loader or {}).get("status", ""))
            add("loader_pin", ls.startswith("present_pinned"),
                "The REFramework loader matches the supported build." if ls.startswith("present_pinned")
                else f"The REFramework loader is {ls}; press Install.")
            helper = (rep.canonical_envelope or {}).get("present")
            add("canonical_envelope", helper, "The item delivery helper is present." if helper else
                "canonical_envelope.lua is missing from the game folder; grants would refuse.")
        if layout is not None:
            from launcher import install as install_mod  # the real read-only scanner (not the injectable self.I)
            try:
                bad = install_mod.foreign_loader_paths(layout.game_dir)
            except Exception as e:  # noqa: BLE001
                bad = [{"file": "?", "path": str(e), "why": "could not be checked"}]
            add("autorun_paths", not bad, "Every mod script loads its files from this game folder." if not bad else
                "A mod script loads a file from another place, which breaks the AP save folder at game start ("
                + "; ".join(f"{b['file']} -> {b['path']} ({b['why']})" for b in bad[:3])
                + "). This happens when mod files were copied from another PC; edit or reinstall that script so it "
                  "loads its files from this game folder.")
        return profile, layout, rep

    def _check_game_closed(self, add):
        running = self._game_running()
        add("game_closed", running is False, "The game is not running." if running is False else
            ("PRAGMATA is running; quit it first." if running else "Could not tell whether the game is running."))

    def _check_steam(self, add, pid):
        """Steam is running and Steam Cloud is off for PRAGMATA."""
        try:
            steam_ok = bool(self.probes.steam_running())
            add("steam_running", steam_ok,
                "Steam is running." if steam_ok else "Steam is not running; start Steam first.")
        except Exception as e:  # noqa: BLE001
            add("steam_running", False, f"Could not tell whether Steam is running: {e}")
        try:
            cloud = bool(self.probes.cloud_confirmed(pid))
        except Exception:  # noqa: BLE001
            cloud = False
        add("cloud_off", cloud, "Steam Cloud is off for PRAGMATA." if cloud else CLOUD_TEXT)

    def _check_room(self, add, profile):
        """The room answers and its seed matches the profile. Returns the (possibly updated) profile."""
        room = None
        if profile is not None:
            try:
                room = self.d["fetch_room_info"](profile.host, profile.port)
                add("room", True, f"The room at {profile.host}:{profile.port} answered.")
                self._room_state = ("ok", f"The room at {profile.host}:{profile.port} answered.")
            except Exception as e:  # noqa: BLE001
                add("room", False, str(e))
                self._room_state = ("error", str(e))
        if room is not None:
            if not profile.seed_name:
                profile = dataclasses.replace(profile, seed_name=room["seed_name"])
                self.P.save_profile(self.home, profile)
                add("seed", True, f"The profile had no seed yet; took the room's seed {room['seed_name']}.")
            elif room["seed_name"] == profile.seed_name:
                add("seed", True, "The room's seed matches the profile.")
            else:
                add("seed", False, "The room has a different seed than this profile "
                                   f"({room['seed_name']} vs {profile.seed_name}). "
                                   "A different seed needs a new profile.")
        return profile

    def _check_catalog(self, add, profile):
        """The location draft file exists and the catalog for this seed can be found."""
        draft = Path(getattr(self.R, "DEFAULT_DRAFT", ""))
        draft = draft if draft.is_absolute() else self.repo / draft
        add("draft", draft.is_file(), "The location draft file exists." if draft.is_file()
            else f"The location draft file is missing: {draft}")
        try:
            if profile is None or not hasattr(self.R, "resolve_catalog"):
                raise LookupError
            cat = self.R.resolve_catalog(self.repo, profile, self.home)
            add("catalog", True, "The catalog matches this seed." if cat != "worlds/pragmata/catalog.json"
                else "The current catalog is used for this seed.")
        except LookupError:
            pass
        except Exception as e:  # noqa: BLE001
            add("catalog", False, str(e))

    def _exe_stamp(self, layout):
        try:
            s = (Path(layout.game_dir) / EXE_NAME).stat()
            return {"exe_size": s.st_size, "exe_mtime_ns": s.st_mtime_ns}
        except OSError:
            return {"exe_size": None, "exe_mtime_ns": None}

    def _game_update_check(self, add, layout):
        """Refuse while Steam has an update pending, and remember which build/exe the preflight saw."""
        try:
            us = self.d["update_state"](layout)
        except Exception as e:  # noqa: BLE001
            us = {"pending": False, "reason": f"unknown ({e})", "buildid": None}
        self._pf_game = {"buildid": us.get("buildid"), **self._exe_stamp(layout)}
        if us.get("pending"):
            add("game_update", False, GAME_UPDATE_PENDING_TEXT, detail=us.get("reason"))
        elif us.get("reason") == "unknown":
            add("game_update", True, "Could not read Steam's update state for PRAGMATA; not blocking.")
        else:
            add("game_update", True, f"PRAGMATA is up to date (Steam build {us.get('buildid')}).")

    def _needed_files(self, profile, folder, layout):
        from launcher import pool
        names = set()
        d = Path(layout.app_dir) / "remote" / folder
        if d.is_dir():
            names.update(p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file())
        tpl = self._template_for(profile)
        if tpl is not None and tpl.is_dir():
            try:
                names.update(pool.template_names(tpl))
            except pool.PoolError:
                pass
        return sorted(names)

    def _redirect_checks(self, add, pid, layout, rep, profile=None):
        rd = self._redir()
        try:
            name = self._ap_folder(pid) if layout is not None else None
        except Exception as e:  # noqa: BLE001
            add("ap_folder", False, str(e))
            return
        if name is None:
            return
        add("ap_folder", rd.valid_dir_name(name), f"Your AP save folder is {name}." if rd.valid_dir_name(name)
            else "The AP save folder name is not valid.")
        if layout is None:
            return
        try:
            chk = self.d.get("steam_knows") or __import__("launcher.steam", fromlist=["x"]).steam_knows
            k = chk(layout, name, self._needed_files(profile, name, layout))
            st = k.get("state")
            if st == "restart_needed":
                add("steam_index", False, k["text"], machine="steam_restart_needed")
            elif st == "unknown":
                add("steam_index", True,
                    "Could not check whether Steam sees the AP save folder (" + str(k.get("text", "")) +
                    "). You can continue; if the game says it failed to load the save, restart Steam once.",
                    level="warn")
            else:
                add("steam_index", True, k.get("text", ""))
        except Exception as e:  # noqa: BLE001
            add("steam_index", True, f"Could not check whether Steam sees the AP save folder: {e}")
        from launcher.install import REDIRECT_REL
        mod = Path(layout.game_dir) / "reframework" / REDIRECT_REL
        ok = rep is not None and rep.kind == "installed_ok" and mod.is_file()
        add("redirect_installed", ok, "The save-redirect module is installed and verified." if ok
            else "The save-redirect module is not installed; press Install.")
        try:
            cur = rd.read_flag(layout.game_dir)
            note = ""
            if cur is not None:
                rd.remove_flag(layout.game_dir)  # no session is active here, so any flag is stale
                note = " (a stale flag from an earlier run was removed)"
            clear = rd.read_flag(layout.game_dir) is None
            add("redirect_flag", clear, "No save-redirect flag is present" + note + "." if clear
                else "A save-redirect flag exists and could not be removed.")
        except Exception as e:  # noqa: BLE001
            add("redirect_flag", False, f"Could not check the save-redirect flag: {e}")

    @api_method
    def preflight(self, pid):
        if self.state and self.state["phase"] in ACTIVE_PHASES:
            raise ApiError("session_active", "A session is already active.")
        self._pending = None
        checks, profile, sm = self._checks(pid)
        ok = all(c["ok"] for c in checks)
        scope = None
        if ok:
            gen = sm.latest_gen(pid)
            scope = {"sid": self._new_sid(), "seed": profile.seed_name, "slot": profile.slot,
                     "host": profile.host, "port": profile.port, "save_gen": 0 if gen is None else gen,
                     "grants": "proven", "families": list(self.R.GRANT_FAMILIES.split(","))}
            self._pending = {"pid": pid, "scope": scope}
        return {"ok": ok, "checks": checks, "scope": scope}

