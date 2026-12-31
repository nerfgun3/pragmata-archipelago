"""Player-facing texts of the session supervisor."""
CLOUD_TEXT = ("Steam Cloud for PRAGMATA must be off: in Steam open PRAGMATA > Properties > General "
              "and switch Steam Cloud off.")
EVICTED_TEXT = ("This seed's AP save is stored in the launcher's library, not in a game save folder. "
                "Press Play to bring it back.")
RESTORE_TEXT = ("Bringing back your AP save for this seed. Steam has to close for a moment so the launcher can put "
                "the save files in place, then Steam starts again.")
EVICT_NOTE = ("To make room, your AP save for seed {seed} ({slot}, last played {date}) was stored in the launcher's "
              "library. It comes back automatically if you play that seed again.")
RESTORE_NOTE = "Bringing back your AP save for this seed (Steam restarts once)."
RELAUNCHED_TEXT = ("PRAGMATA was started again before your saves were restored. Quit it; "
                   "next time press Play in the launcher.")
GAME_QUIT_TEXT = "Quit the game first; the launcher never closes your game."
CLEAR_TEXT = ("This AP save folder still holds save files from an older seed. Steam has to close for a moment so the "
              "launcher can move them aside (they are kept), then Steam starts again.")
REDIRECT_REFUSED_TEXT = ("Quit PRAGMATA now and do not save. The AP save folder could not be switched on, so the "
                         "game is using your normal saves. Item delivery was stopped; after the game closes the "
                         "launcher puts your normal saves back.")
GAME_UPDATE_PENDING_TEXT = ("Steam is updating PRAGMATA or has an update queued. Let Steam finish, then try again; "
                            "after a game update the mod may need an update first.")
GAME_UPDATED_TEXT = ("Quit PRAGMATA now and do not save. Steam updated the game while it was starting, so the AP mod "
                     "is not active (vanilla rewards would land in your AP save). Item delivery was stopped. "
                     "The mod needs an update for the new game build.")
RELEASE_EXE_TEXT = ("PRAGMATA was updated (exe sha {sha}; supported build 26641706). This test version only works with "
                    "the older build. Check the releases page for an update; do not play AP on this build. To stay on "
                    "the supported build, set Steam > PRAGMATA > Properties > Updates > 'Only update when I launch' "
                    "before the game patches.")
RELEASE_UNINSTALL_HINT = (" If a file was edited, delete reframework/autorun/pragmata_ap*, "
                          "reframework/pragmata_ap_delivery and dinput8.dll by hand or "
                          "reinstall the game files (Steam 'Verify integrity' does not remove extra files).")
