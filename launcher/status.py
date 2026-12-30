"""Live status aggregator the launcher UI polls.

Inputs (all optional, tolerated missing or mid-write):
  <run_dir>/run_log.jsonl   incremental tail (lifecycle + grant events)
  <run_dir>/status.json     runner counters, rewritten atomically every 5 s
  <run_dir>/summary.json    final summary (stopped reason)
  <data_root>/pragmata_ap/notify/NNNNNNNN.json   receive / sent toasts (bridge/ap_notify.py)
  <data_root>/pragmata_ap/observer.json          up to 16 MiB; parsed only when its mtime/size changed

The feed comes from the notify files, which the runner writes only with --notify on; without it the feed (and the
gate `received` flag) stays empty. Gate `delivered` is a heuristic: a grant event carries no item id, so it is true
when the gate's ability was received and a clean grant followed that toast, or the observer reports the perk unlocked.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

STATUS_STALE_SECONDS = 20.0
RUNNER_HUNG_SECONDS = 90.0   # player mode: a runner silent this long gets a plain card (shorter stale is dev-only)
OBSERVER_STALE_SECONDS = 30.0
FEED_MAX = 100
RECENT_ITEMS_MAX = 20
ARRIVING_SUFFIX = " - arriving shortly"
GATE_NAMES = ("lim_eraser", "cleanse", "deletion_protocol", "overdrive")
GATE_AP_NAMES = {"lim_eraser": "Ability: Lim Eraser", "cleanse": "Ability: Cleanse",
                 "deletion_protocol": "Ability: Deletion Protocol", "overdrive": "Ability: Overdrive"}
# Fallback perk ids (lua overdrive_block STORY_PERKS); the catalog's ability items override them.
GATE_PERK_IDS = {"lim_eraser": 3553535700, "cleanse": 4251594225,
                 "deletion_protocol": 3372994762, "overdrive": 1908363473}
_NOTIFY_RE = re.compile(r"^(\d{8})\.json$")


# --------------------------------------------------------------------------
# small pure helpers
# --------------------------------------------------------------------------
def _read_json(path: Path) -> Optional[dict]:
    """Parse a JSON object file; None when missing, unreadable, mid-replace or not an object."""
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def derive_connected(events: list[dict]) -> Optional[bool]:
    """Connectivity from the last connected/reconnected (True) vs connection_lost (False) event; None if none."""
    out = None
    for ev in events:
        name = ev.get("event")
        if name in ("connected", "reconnected"):
            out = True
        elif name == "connection_lost":
            out = False
    return out


def strip_arriving(name: str) -> tuple[str, bool]:
    s = str(name or "")
    if s.endswith(ARRIVING_SUFFIX):
        return s[:-len(ARRIVING_SUFFIX)], True
    return s, False


def _iso_to_epoch(ts: Any) -> Optional[float]:
    try:
        return datetime.strptime(str(ts), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def feed_entry(doc: dict) -> Optional[dict]:
    """One notify document -> {seq, t, kind, text, item, sender, location, arriving} in AP wording, else None."""
    if not isinstance(doc, dict) or type(doc.get("seq")) is not int:
        return None
    item, arriving = strip_arriving(doc.get("item", ""))
    sender = str(doc.get("sender") or "")
    loc = str(doc.get("location") or "")
    t = _iso_to_epoch(doc.get("ts"))
    if doc.get("kind") == "message":
        text = item
        kind = "sent" if item.startswith("Sent ") else "message"
    elif doc.get("sender_is_self") is True:
        text, kind = "Found your %s" % item, "found"
    else:
        text = "Received %s" % item
        if sender:
            text += " from %s" % sender
        if loc:
            text += " (%s)" % loc
        kind = "received"
    return {"seq": doc["seq"], "t": t, "kind": kind, "text": text, "item": item, "sender": sender,
            "location": loc, "classification": doc.get("classification"), "arriving": arriving}


def gate_view(gate: str, received: Optional[dict], grant_clean_after: bool, perk_block: Optional[dict],
              owned: Optional[bool]) -> dict:
    blocked = 0
    if isinstance(perk_block, dict) and type(perk_block.get("blocked")) is int:
        blocked = perk_block["blocked"]
    got = received is not None
    delivered = bool((got and not received.get("arriving") and grant_clean_after) or owned is True)
    return {"received": got, "delivered": delivered, "blocked_count": blocked, "owned": owned}


NEW_GAME_BIND_DELAY_S = 60.0
TUTORIAL_HOLD_TEXT = "Your items arrive once the intro ends (%d waiting)."
NEW_GAME_BIND_TEXT = {
    "observer_unhealthy": "The mod's save tracking is not ready; restart the game from the launcher (Play) - "
                          "your items are kept.",
    "manual_save_seen": "Save the game in a manual save slot, then load that save once. Item delivery starts after "
                        "the load.",
    "intro_not_observed": "Save the game in a manual save slot, then load that save once. Item delivery starts "
                          "after the load.",
}


def tutorial_view(status: dict) -> dict:
    """Runner status.json -> {"hold", "held_count", "save_guard", "bind_reason"} (unknown values become "off")."""
    hold = status.get("tutorial_hold")
    hold = hold if hold in ("off", "waiting_for_intro_end", "released") else "off"
    guard = str(status.get("save_guard") or "off")
    reason = ""
    if guard.startswith("pending_new_game_bind:"):
        reason = guard.split(":", 1)[1]
        guard = "pending_new_game_bind"
    try:
        held = max(0, int(status.get("tutorial_held_count") or 0))
    except (TypeError, ValueError):
        held = 0
    return {"hold": hold, "held_count": held, "save_guard": guard, "bind_reason": reason}


def attention_items(status: dict, events_state: dict, runner: dict, observer_stale: bool,
                    player: bool = False) -> list[dict]:
    """player=True (release): plain wording, no tool paths or reason codes, and the dev-only warnings (observer /
    runner stale, save fingerprint block) are not shown (they stay in the run log and the bug report)."""
    out: list[dict] = []

    def add(level, code, text, action=""):
        out.append({"level": level, "code": code, "text": text, "action": action})

    gs = events_state.get("grants_stopped") or status.get("grants_stopped") or ""
    if gs:
        if player and gs == "ambiguous_delivery_needs_operator":
            add("error", "grants_stopped",
                "A delivery could not be confirmed, so item delivery is paused.",
                "Press Save a report and send it to the host.")
        elif player:
            add("warn", "grants_stopped", "Item delivery stopped.",
                "Close the game and press Play again; send a report if it repeats.")
        elif gs == "ambiguous_delivery_needs_operator":
            add("error", "grants_stopped",
                "Item delivery is paused: one delivery is ambiguous and needs your review. It is never "
                "auto-resolved.",
                "Inspect with tools/session_inspect.py journal, then run tools/resolve_delivery.py (dry-run "
                "first, add --apply only after you checked the evidence).")
        else:
            add("warn", "grants_stopped", "Item delivery stopped (%s)." % gs,
                "Check the run log; restart the session once the cause is fixed.")
    if player and (events_state.get("wrong_save_suspected") or status.get("wrong_save_suspected")):
        add("error", "wrong_save_suspected",
            "This is not the save this session started with, so items are on hold.",
            "Load your AP save, or close the game and press Play again.")
    elif events_state.get("wrong_save_suspected") or status.get("wrong_save_suspected"):
        reasons = events_state.get("wrong_save_reasons")
        add("error", "wrong_save_suspected",
            "The loaded save does not match this session's save%s. Grants are blocked." %
            (" (%s)" % reasons if reasons else ""),
            "Load the save you started this session with, or start a new session.")
    fp = events_state.get("save_fingerprint")
    if not player and isinstance(fp, dict) and fp.get("verdict") == "block":
        add("error", "save_fingerprint", "Save fingerprint check blocked (%s)." % (fp.get("reasons") or "no reason"),
            "Load the matching save; accept a changed save only deliberately.")
    if events_state.get("reconnect_budget_exhausted"):
        add("error", "reconnect_budget_exhausted", "Could not reconnect to the Archipelago server in time.",
            "Check the server/room, then start the session again.")
    tv = tutorial_view(status)
    if tv["hold"] == "waiting_for_intro_end":
        add("info", "tutorial_hold", TUTORIAL_HOLD_TEXT % tv["held_count"])
    if tv["save_guard"] == "pending_new_game_bind":
        add("info", "new_game_bind", NEW_GAME_BIND_TEXT.get(
            tv["bind_reason"], "This new game is not linked to the session yet. Items wait until it is."))
    pu = events_state.get("pending_unproven") or 0
    if pu and player:
        add("info", "grant_pending_unproven", "A few items wait for a later game state. They are kept.")
    elif pu:
        add("warn", "grant_pending_unproven",
            "%d received item(s) cannot be delivered automatically yet." % pu,
            "They stay parked; see tools/session_inspect.py journal.")
    if player and runner.get("stale") and float(runner.get("stale_for") or 0) >= RUNNER_HUNG_SECONDS:
        add("error", "runner_hung", "Item delivery has stopped responding.",
            "Close the game and press Play again; your items are kept.")
    if runner.get("stale") and not player:
        add("warn", "runner_stale", "The runner has not updated its status for over %d s." % STATUS_STALE_SECONDS,
            "Check that the runner is still running.")
    if observer_stale and not player:
        add("warn", "observer_stale", "The game has not updated observer.json recently.",
            "Is the game running with the mod loaded?")
    return out


# --------------------------------------------------------------------------
# incremental run_log reader
# --------------------------------------------------------------------------
class RunLogTail:
    """Reads new complete JSON lines of a growing file. A partial last line waits for its newline."""

    def __init__(self, path) -> None:
        self.path = Path(path)
        self.offset = 0
        self.bad_lines = 0

    def read_new(self) -> list[dict]:
        try:
            size = self.path.stat().st_size
            if size < self.offset:                # truncated / replaced: start over
                self.offset = 0
            if size == self.offset:
                return []
            with open(self.path, "rb") as fh:
                fh.seek(self.offset)
                data = fh.read()
        except OSError:
            return []
        cut = data.rfind(b"\n")
        if cut < 0:
            return []
        self.offset += cut + 1
        out = []
        for raw in data[:cut].split(b"\n"):
            if not raw.strip():
                continue
            try:
                ev = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self.bad_lines += 1
                continue
            if isinstance(ev, dict):
                out.append(ev)
            else:
                self.bad_lines += 1
        return out


# --------------------------------------------------------------------------
# aggregator
# --------------------------------------------------------------------------
class StatusAggregator:
    def __init__(self, run_dir, data_root, catalog_path, *, clock: Callable[[], float] = time.time,
                 observer_every: float = 5.0, player: bool = False) -> None:
        self.player = player
        self.created_t = clock()          # observer.json older than this is a leftover of an earlier session
        self.obs_fresh = False
        self._bind_t0 = None
        self._stale_n, self._stale_t0 = 0, None
        self.run_dir = Path(run_dir)
        self.data_root = Path(data_root)
        self.clock = clock
        self.observer_every = observer_every
        self.tail = RunLogTail(self.run_dir / "run_log.jsonl")
        self.notify_dir = self.data_root / "pragmata_ap" / "notify"
        self.observer_path = self.data_root / "pragmata_ap" / "observer.json"
        self.gate_perk_ids = dict(GATE_PERK_IDS)
        self.gate_item_names = dict(GATE_AP_NAMES)
        self._load_catalog(catalog_path)
        # state
        self.status: dict = {}
        self.status_mtime: Optional[float] = None
        self.summary: Optional[dict] = None
        self.ev: dict = {"reconnects": 0, "reconnect_failures": 0, "grant_clean": 0, "grant_not_clean": 0,
                         "pending_unproven": 0}
        self.start_t: Optional[float] = None
        self.stop_reason: Optional[str] = None
        self.derived_connected: Optional[bool] = None
        self.last_log_t = 0.0
        self.clean_grant_times: list[float] = []
        self.notify_seq = 0
        self.feed: list[dict] = []
        self.received: dict[str, dict] = {}       # gate name -> first matching feed entry
        self._obs_key: Any = None
        self._obs_checked = None
        self.obs_parses = 0
        self.obs_mtime: Optional[float] = None
        self.obs: dict = {"blocked": {}, "owned": {}}

    # -- catalog -----------------------------------------------------------
    def _load_catalog(self, path) -> None:
        try:
            cat = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        by_perk = {v: k for k, v in self.gate_perk_ids.items()}
        for it in cat.get("items", []) if isinstance(cat, dict) else []:
            if not isinstance(it, dict) or it.get("family_type") != "ability":
                continue
            native = it.get("native") or {}
            gate = by_perk.get(native.get("perk_id"))
            name = it.get("ap_name") or it.get("name")
            if gate and name:
                self.gate_item_names[gate] = name

    # -- ingest ------------------------------------------------------------
    def _apply_event(self, ev: dict) -> None:
        name = ev.get("event")
        t = ev.get("t") if isinstance(ev.get("t"), (int, float)) else None
        if t is not None:
            self.last_log_t = max(self.last_log_t, t)
        st = self.ev
        if name == "start":
            self.start_t = t
        elif name == "stop":
            self.stop_reason = str(ev.get("stopped") or "stopped")
        elif name == "reconnected":
            st["reconnects"] += 1
        elif name == "reconnect_attempt":
            if ev.get("ok") is False:
                st["reconnect_failures"] += 1
            if ev.get("fatal"):
                st["fatal"] = str(ev.get("error") or "fatal")
        elif name == "reconnect_budget_exhausted":
            st["reconnect_budget_exhausted"] = True
        elif name == "grant":
            if ev.get("clean"):
                st["grant_clean"] += 1
                if t is not None:
                    self.clean_grant_times.append(t)
            else:
                st["grant_not_clean"] += 1
        elif name == "grant_pending_unproven":
            st["pending_unproven"] += 1
        elif name == "grant_deferred_no_session":
            st["deferred"] = st.get("deferred", 0) + 1
        elif name == "grants_stopped":
            st["grants_stopped"] = str(ev.get("reason") or "unknown")
        elif name == "wrong_save_suspected":
            st["wrong_save_suspected"] = True
            r = ev.get("reasons")
            st["wrong_save_reasons"] = ", ".join(map(str, r)) if isinstance(r, list) else (str(r) if r else "")
        elif name == "save_fingerprint":
            st["save_fingerprint"] = {"verdict": ev.get("verdict"),
                                      "reasons": ", ".join(map(str, ev["reasons"]))
                                      if isinstance(ev.get("reasons"), list) else ev.get("reasons")}
        elif name == "goal_triggered":
            st["goal_triggered"] = True

    def _read_status(self) -> None:
        p = self.run_dir / "status.json"
        doc = _read_json(p)
        if doc is not None:
            self.status = doc
            try:
                self.status_mtime = p.stat().st_mtime
            except OSError:
                pass
        s = _read_json(self.run_dir / "summary.json")
        if s is not None:
            self.summary = s

    def _read_notify(self) -> None:
        try:
            names = sorted(n for n in os.listdir(self.notify_dir) if _NOTIFY_RE.match(n))
        except OSError:
            return
        for n in names:
            seq = int(n[:8])
            if seq <= self.notify_seq:
                continue
            doc = _read_json(self.notify_dir / n)
            if doc is None:
                break                              # mid-write: retry next poll, keep order
            self.notify_seq = seq
            e = feed_entry(doc)
            if e is None:
                continue
            if self.start_t is not None and e["t"] is not None and e["t"] < self.start_t - 2:
                continue                           # toast of an earlier run (the folder is shared)
            self.feed.append(e)
            if e["kind"] in ("received", "found"):
                for gate, nm in self.gate_item_names.items():
                    if e["item"] == nm and gate not in self.received:
                        self.received[gate] = e
        if len(self.feed) > 400:
            self.feed = self.feed[-400:]

    def _read_observer(self) -> None:
        now = self.clock()
        if self._obs_checked is not None and now - self._obs_checked < self.observer_every:
            return
        self._obs_checked = now
        try:
            stt = self.observer_path.stat()
        except OSError:
            self.obs_mtime = None
            return
        self.obs_mtime = stt.st_mtime
        if stt.st_mtime > self.created_t:
            self.obs_fresh = True
        key = (stt.st_mtime_ns, stt.st_size)
        if key == self._obs_key:
            return
        try:
            with open(self.observer_path, "rb") as fh:
                doc = json.loads(fh.read().decode("utf-8"))
        except (OSError, ValueError):
            return                                 # mid-write; the key stays unset, retried next time
        self._obs_key = key
        self.obs_parses += 1
        blocked: dict = {}
        owned: dict = {}
        if isinstance(doc, dict):
            ob = doc.get("overdrive_block")
            perks = ob.get("perks") if isinstance(ob, dict) else None
            if isinstance(perks, dict):
                for g in GATE_NAMES:
                    if isinstance(perks.get(g), dict):
                        blocked[g] = perks[g]
            el = doc.get("enhance_levels")
            rows = el.get("perks") if isinstance(el, dict) else None
            if isinstance(rows, list):
                by_id = {v: k for k, v in self.gate_perk_ids.items()}
                for g in GATE_NAMES:
                    owned[g] = False
                for r in rows:
                    if isinstance(r, dict) and r.get("perk_id") in by_id:
                        owned[by_id[r["perk_id"]]] = bool(r.get("unlocked"))
        self.obs = {"blocked": blocked, "owned": owned}

    def update(self) -> None:
        for ev in self.tail.read_new():
            self._apply_event(ev)
            self._events_seen_connect(ev)
        self._read_status()
        self._read_notify()
        self._read_observer()

    def _events_seen_connect(self, ev: dict) -> None:
        d = derive_connected([ev])
        if d is not None:
            self.derived_connected = d

    # -- output ------------------------------------------------------------
    def snapshot(self) -> dict:
        now = self.clock()
        st, ev = self.status, self.ev
        stopped = self.stop_reason or (str(self.summary.get("stopped")) if self.summary and
                                       self.summary.get("stopped") else None)
        started = self.start_t is not None or bool(st)
        stale = bool(started and not stopped and self.status_mtime is not None
                     and now - self.status_mtime > STATUS_STALE_SECONDS)
        if stale:   # two consecutive stale polls, at least 5 s apart, before it counts
            self._stale_n += 1
            self._stale_t0 = now if self._stale_t0 is None else self._stale_t0
            stale = self._stale_n >= 2 and now - self._stale_t0 >= 5.0
        else:
            self._stale_n, self._stale_t0 = 0, None
        runner = {"started": self.start_t if self.start_t is not None else (True if st else None),
                  "stopped": stopped, "stale": stale,
                  "stale_for": round(now - self.status_mtime, 1) if stale and self.status_mtime is not None else 0.0}
        if isinstance(st.get("connected"), bool):
            connected = st["connected"]
        else:
            connected = bool(self.derived_connected)
        last_t = max(float(st.get("last_event_t") or 0.0), self.last_log_t) or None
        connection = {"connected": connected, "last_event_t": last_t,
                      "reconnects": max(int(st.get("reconnects") or 0), ev["reconnects"]),
                      "reconnect_failures": max(int(st.get("reconnect_failures") or 0), ev["reconnect_failures"]),
                      "fatal": ev.get("fatal") or (bool(st.get("reconnect_fatal")) or None)}
        checks = {"sent_distinct": int(st.get("sent_distinct") or 0), "confirmed": int(st.get("confirmed") or 0),
                  "pending": int(st.get("pending") or 0)}
        recv_items = [e for e in self.feed if e["kind"] in ("received", "found")]
        items = {"receipts_journalled": int(st.get("receipts_journalled") or 0),
                 "grant_clean": max(int(st.get("grant_clean") or 0), ev["grant_clean"]),
                 "grant_not_clean": max(int(st.get("grant_not_clean") or 0), ev["grant_not_clean"]),
                 "pending_unproven": max(int(st.get("pending_unproven") or 0), ev["pending_unproven"]),
                 "deferred": max(int(st.get("grant_deferred") or 0), int(ev.get("deferred") or 0)),
                 "recent": [{"t": e["t"], "name": e["item"], "from": e["sender"], "location": e["location"],
                             "arriving": e["arriving"]} for e in recv_items[-RECENT_ITEMS_MAX:]]}
        gates = {}
        for g in GATE_NAMES:
            rec = self.received.get(g)
            after = bool(rec and any(rec["t"] is None or t >= rec["t"] - 1 for t in self.clean_grant_times)) \
                or bool(rec and rec["t"] is None and items["grant_clean"] > 0)
            gates[g] = gate_view(g, rec, after, self.obs["blocked"].get(g), self.obs["owned"].get(g))
        obs_stale = bool(started and not stopped and self.obs_mtime is not None and self.obs_fresh
                         and now - self.obs_mtime > OBSERVER_STALE_SECONDS)
        merged = dict(ev)
        if st.get("grants_stopped"):
            merged.setdefault("grants_stopped", st["grants_stopped"])
        att_state = dict(merged, pending_unproven=items["pending_unproven"])
        attention = attention_items(st, att_state, runner, obs_stale, player=self.player)
        if tutorial_view(st)["save_guard"] == "pending_new_game_bind":   # no flash in the first seconds
            self._bind_t0 = now if self._bind_t0 is None else self._bind_t0
            if now - self._bind_t0 < NEW_GAME_BIND_DELAY_S:
                attention = [a for a in attention if a["code"] != "new_game_bind"]
        else:
            self._bind_t0 = None
        goal = {"goal_sent": bool(st.get("goal_sent")),
                "goal_triggered": bool(st.get("goal_triggered")) or bool(ev.get("goal_triggered"))}
        feed = [{k: e[k] for k in ("t", "kind", "text", "seq")} for e in self.feed[-FEED_MAX:]]
        return json.loads(json.dumps({
            "runner": runner, "connection": connection, "checks": checks,
            "items": items, "attention": attention, "gates": gates, "goal": goal,
            "feed": feed, "tutorial": tutorial_view(st), "bad_log_lines": self.tail.bad_lines}))
