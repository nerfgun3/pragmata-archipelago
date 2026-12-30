"""Error type, JSON-safe API decorator and atomic JSON writer used by the supervisor classes."""
from __future__ import annotations

import functools
import json
import os
from pathlib import Path


class ApiError(Exception):
    def __init__(self, code, text):
        super().__init__(text)
        self.code, self.text = code, text


def json_safe(obj):
    return json.loads(json.dumps(obj, default=str))


def api_method(fn):
    """Run a public method under the supervisor lock and turn errors into {ok: False, error, text} dicts."""
    @functools.wraps(fn)
    def wrapper(self, *a, **k):
        with self._lock:
            try:
                return json_safe(fn(self, *a, **k))
            except ApiError as e:
                return {"ok": False, "error": e.code, "text": e.text}
            except Exception as e:  # noqa: BLE001 - public methods never raise
                return {"ok": False, "error": "internal", "text": f"Unexpected error: {type(e).__name__}: {e}"}
    return wrapper


def write_json_atomic(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, path)
