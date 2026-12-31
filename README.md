# PRAGMATA Archipelago 0.1.2

An [Archipelago](https://archipelago.gg) randomizer for PRAGMATA. The items and abilities you would normally pick up
are shuffled across the game, or across every game in a multiworld, and the game's own rewards at those spots are
replaced by whatever Archipelago put there.

It has three parts:
- `pragmata.apworld`, the Archipelago world (game name "PRAGMATA");
- a mod for the game that notices your checks and gives you the items you receive;
- a launcher that sets up a session, starts the game and cleans up afterwards.

This is an early preview for play testers, so expect rough edges and please report what breaks (see
"Reporting bugs" below).

## What you need

- Windows, 64-bit.
- PRAGMATA on Steam, on the supported build (26641706). If Steam updates the game, the launcher notices and won't start
  the mod until there is a new release. To avoid a surprise update, set Steam > PRAGMATA > Properties > Updates to only
  update the game when you launch it.
- Steam Cloud turned off for PRAGMATA (Steam > PRAGMATA > Properties > General). The launcher won't start a session
  while it is on.
- Archipelago 0.6.8 or newer to generate and host a seed, or a room someone else hosts (for example on archipelago.gg).

Everything else is in the download.

## What is in the download

- `pragmata.apworld`: the world for Archipelago.
- `PragmataAP-0.1.2.zip`: the launcher and the mod, plus what they need to run: Python 3.13.5 (embeddable) with
  websockets and certifi, REFramework (nightly-01433 `dinput8.dll`) and a copy of Archipelago 0.6.8's core, which the launcher's
  Tracker tab uses to show what is in logic.

Nothing is installed system-wide. The launcher keeps its own data in `%LOCALAPPDATA%\PragmataAP`. When you press Play it
copies REFramework's `dinput8.dll` and the mod files into the game folder, and it removes them again after the session.
If you already have the same `dinput8.dll` there, it is left alone. If you have a different one (another REFramework
build or another mod loader), the launcher stops and asks you to move it out first.

## Setup

1. Install `pragmata.apworld`: double-click it and Archipelago installs it for you, or copy it into the
   `custom_worlds` folder of your Archipelago install. Then restart Archipelago.
2. Turn Steam Cloud off for PRAGMATA.
3. Unzip `PragmataAP-0.1.2.zip` to any folder you can write to.
4. Make your player YAML (the launcher's Options tab can save one for you), then generate a seed and host it, or join
   someone else's room.

## Playing

1. Close PRAGMATA if it is running. During an AP session, don't start the game from Steam yourself.
2. Double-click `Pragmata AP.cmd`. The launcher opens in its own window.
3. Enter the room address (`host:port` or an `archipelago://` link), your slot name and the room password, if there is
   one. The password is not saved.
4. Press Play. The launcher checks your setup, points the game at a separate AP save folder, connects to the room,
   installs the mod and starts PRAGMATA. You can close the launcher window while you play.

The first time you play a seed, Steam may need one restart so it sees the new save folder. The launcher tells you when
and has a Restart Steam button for it.

### Your first session on a seed

Saves are tied to your Steam account, so there is no start save: every run starts with a new game.
- The AP save folder starts empty, so the game may show "Failed to load system save data." (choose Close) and then
  "System save data will be recreated. Are you sure?" (choose Yes). This only affects the AP save folder.
- Start a New Game and play the intro. Checks are sent right away. Items you receive wait until the intro is over
  (when you reach the Shelter) and then arrive.
- Save in the game as you normally would.

## Stopping and resuming

- To stop, quit the game. The launcher notices, disconnects from the room, waits until the save files have settled,
  backs up the AP save, checks that your normal saves are unchanged and removes the mod. It never closes the game for
  you. Stop session in the launcher ends a session while the game is not running, for example during setup.
- To continue later, open the launcher and press Play with the same room and slot. Your AP save for that seed is still
  there, so you can simply press Continue on the title screen. Loading your last manual save works too.
- Items sent to you while the game was closed arrive once your save is loaded. Nothing is given twice. Checks that did
  not reach the room yet are sent again when the launcher reconnects.
- If you load a different save: another slot of the same run with the same or more progress is fine (you get a short
  notice). An older save, a save from before the AP run or a different playthrough pauses item delivery, and the
  launcher tells you to load your AP save or press Play again. Delivery picks up by itself once the right save is
  loaded.
- If the PC or the launcher crashes during a session, just start the launcher again. It picks the session up, removes
  leftover mod files and checks your normal saves.
- The launcher keeps the four most recently played seeds ready in the game's save location and stores older ones in
  its own library automatically. If you play an older seed again, its save comes back by itself (Steam restarts once
  when needed). The library copy is never deleted by the launcher.

Please don't:
- start PRAGMATA from Steam while a session is set up;
- keep playing if the launcher says "Quit PRAGMATA now and do not save" (the game is on your normal saves then);
- move or edit the `win64_ap_pool*` save folders while you still play those seeds.

## Options

The player options in the YAML:
- Scan Upgrades: `with_scan` (default) unlocks Object Scan and Bot Scan as soon as you have Scan; `in_pool` makes
  them items.
- Stamp Club Checks: every Stamp Club cell and bingo reward is a check (on by default, 69 checks).
- Training Sim Checks: clearing a Training Sim is a check (on by default, 30 checks). The single objectives inside a
  sim are not checks, so you never have to complete all of them.
- Data Log Checks: reading a data log is a check (on by default, 53 checks).
- Early Abilities: Overdrive, Lim Eraser, Cleanse and Deletion Protocol can be placed early.

With the default options a seed has 546 checks. The post-game Hidden Chamber has none.

## Known limitations

- This is a preview that has been tested on only a few PCs.
- Only the supported game build and the bundled REFramework build work.
- Turning the Stamp Club or Training Sim checks off has had little testing in the game so far.
- A few spots give their normal reward because the mod cannot detect or replace them yet.
- After you quit the game the launcher takes a moment to finish: it waits for the save files to settle first.

## Reporting bugs

Please open an issue at https://github.com/nerfgun3/pragmata-archipelago/issues and include:
- what you did and what happened;
- screenshots, if you can;
- the report from the launcher: press "Save a report" and attach the zip it writes to
  `%LOCALAPPDATA%\PragmataAP\reports` (`pragmata-ap-report-<time>.zip`). It contains the launcher and session logs
  and hides your Windows user name, Steam id and the room password.

## Uninstall

The launcher removes the mod and the REFramework file it installed at the end of every session. To remove the rest,
delete the unzipped folder, `%LOCALAPPDATA%\PragmataAP` and the `.apworld`. If the launcher ever reports a leftover,
delete `reframework/autorun/pragmata_ap*`, `reframework/pragmata_ap_delivery` and `dinput8.dll` in the game folder by
hand. The `win64_ap_pool*` folders in PRAGMATA's Steam save location are your AP saves; delete them once you are done
with those seeds.

## About AI use

AI (Anthropic's Claude) was a tool in this project, not a replacement for doing the work myself. I steered it step by
step, questioned what it proposed and checked the results in the game; this was not blind vibe coding.

It helped most with the reverse engineering: working out the game's flags, hashes and ids that every check and item
delivery depends on. That would have taken me far longer by hand. Along the way it also helped me understand Lua and
how REFramework scripts work.

It also drafted code and tests. I read what it produced, had it changed where it was wrong, and tested the result in
the game.

## Legal

PRAGMATA is a game by Capcom. This is an unofficial fan project, not affiliated with or endorsed by Capcom or the
Archipelago project. You need your own copy of the game; no game files or assets are included. The mod hooks into the
running game, so use it at your own risk. The project is MIT licensed (see `LICENSE`). The download also contains
programs by other people (REFramework, Python, websockets, certifi and the core of Archipelago); their licenses are in
`THIRD_PARTY_NOTICES.md`, which sits next to this README in the download and in the repository.

## Credits

- [Archipelago](https://archipelago.gg) (ArchipelagoMW).
- [REFramework](https://github.com/praydog/REFramework) by praydog.
- PRAGMATA_AP by Andrewki44 (https://github.com/Andrewki44/PRAGMATA_AP), an earlier PRAGMATA Archipelago project,
  credited as inspiration. No code from it is included.
