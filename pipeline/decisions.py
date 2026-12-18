"""Scoped decision cache. Keys include the full model input and decision contract."""

import hashlib
import json
from .runtime import ACTIVE, write


def cached(task, request, validate, compute):
    run = ACTIVE.get()
    if not run:
        return compute(), False
    digest = hashlib.sha256(
        json.dumps([task, request], sort_keys=True).encode()
    ).hexdigest()
    path = run.directory.parent / "cache" / "decisions" / (digest + ".json")
    if path.is_file():
        try:
            result = json.loads(path.read_text(encoding="utf8"))
            if validate(result):
                return result, True
        except (OSError, ValueError):
            pass
    result = compute()
    if validate(result):
        path.parent.mkdir(exist_ok=True, parents=True)
        write(path, result)
    return result, False
