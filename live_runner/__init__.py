"""Live session runner: observer snapshots in, location checks out, received items delivered natively.

Started by ``tools/live_session.py`` (see ``live_runner.cli``). It composes the detectors from ``bridge/`` and talks to
the Archipelago server on loopback or an allowed remote host. Detections go to a persistent per-(seed, slot) Journal;
with ``--grants proven`` received items are delivered through the in-game grant protocol in one worker thread.
A restart resumes a session directory only if its identity matches; one lock allows one run per directory.
session.py assembles RunnerSession from the mixins; cli.py parses arguments; run.py holds the main loop.
"""
