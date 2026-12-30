"""Install and uninstall of the mod bundle for the launcher."""
from __future__ import annotations

import time

from launcher.api_support import ApiError, api_method
from launcher.install import is_baseline
from launcher.session_constants import ACTIVE_PHASES
from launcher.session_texts import RELEASE_EXE_TEXT


class SessionInstallMixin:
    """Install methods of the Supervisor."""

    def _guard_idle(self):
        if self.state and self.state["phase"] in ACTIVE_PHASES:
            raise ApiError("session_active", "Finish or stop the running session first.")

    def _closed_probe(self):
        return bool(self.probes.game_processes())

    @staticmethod
    def _install_result(res):
        return {"ok": bool(res.ok), "text": res.message, "problems": list(res.problems),
                "record": str(res.record_path) if res.record_path else None,
                "rolled_back": bool(res.rolled_back)}

    @api_method
    def install(self, dev_opt_flags=()):
        self._guard_idle()
        layout = self._get_layout()
        rec = self.home / "install" / "records"
        rep = self._verify(layout.game_dir, rec)
        res = res_loader = None
        release = self._is_release_build()
        if release:
            es = (rep.exe or {}).get("status")
            if es == "mismatch_game_updated":
                raise ApiError("game_updated", RELEASE_EXE_TEXT.format(sha=str((rep.exe or {}).get("sha256"))[:12]))
            if es != "ok":
                raise ApiError("game_exe_unchecked", f"PRAGMATA.exe could not be checked ({es}); is the game installed "
                                                 "and is the Steam folder detected? Nothing was changed.")
            dev_opt_flags = ()   # a release never switches dev flags on
            lp = self.I.plan_loader(self.repo, layout.game_dir, rec)
            if lp["action"] == "refuse":
                raise ApiError("loader_refused", lp["refuse"])
        loader_by_play = False
        if release and (rep.loader or {}).get("status") == "absent":
            # release order: loader first, so a failed Lua install can return the folder to vanilla (rollback below)
            res_loader = self.I.install_loader(self.repo, layout.game_dir, rec, self._closed_probe, release=True)
            if not res_loader.ok:
                return self._install_result(res_loader)
            loader_by_play = res_loader.record_path is not None
        if rep.kind != "installed_ok":
            ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self._now()))
            extra = {"opt_flags": tuple(dev_opt_flags)} if dev_opt_flags else {}
            try:
                if release:
                    prof = self.I.release_profile(self.repo)
                    bundle = self.I.build_bundle(self.repo, layout.game_dir, self.home / "install" / "bundles" / ts,
                                                 entry_eol="lf", baseline="clean", flags=prof["flags"],
                                                 modules=prof["modules"])
                else:
                    bundle = self.I.build_bundle(self.repo, layout.game_dir, self.home / "install" / "bundles" / ts,
                                                 entry_eol="lf", baseline="dev", **extra)
            except self.I.BundleError as e:
                if loader_by_play:
                    self.I.uninstall_loader(layout.game_dir, rec, self._closed_probe)
                if not extra and not release:
                    raise
                raise ApiError("bad_dev_flags" if not release else "install_refused", str(e))
            plan = self.I.plan_install(bundle, layout.game_dir)
            if not plan.ok:
                if loader_by_play:
                    self.I.uninstall_loader(layout.game_dir, rec, self._closed_probe)
                raise ApiError("install_refused", "Install refused: " + "; ".join(plan.refusals))
            res = self.I.install(plan, rec, self._closed_probe)
            if not res.ok:
                if loader_by_play:
                    self.I.uninstall_loader(layout.game_dir, rec, self._closed_probe)
                return self._install_result(res)
        if not release and (rep.loader or {}).get("status") == "absent":
            res_loader = self.I.install_loader(self.repo, layout.game_dir, rec, self._closed_probe)
            if not res_loader.ok:
                return self._install_result(res_loader)
        if res is None and res_loader is None:
            return {"ok": True, "text": "The mod is already installed and verified.", "problems": []}
        return self._install_result(res or res_loader)

    @api_method
    def uninstall(self):
        self._guard_idle()
        layout = self._get_layout()
        rec = self.home / "install" / "records"
        rep = self._verify(layout.game_dir, rec)
        res = None
        if not is_baseline(rep.kind):
            res = self.I.uninstall(rec, layout.game_dir, self._closed_probe)
            if not res.ok:
                return self._install_result(res)
        if (rep.loader or {}).get("status") == "present_pinned_ours":
            res = self.I.uninstall_loader(layout.game_dir, rec, self._closed_probe)
        return self._install_result(res) if res else {"ok": True, "text": "Nothing to uninstall.", "problems": []}

