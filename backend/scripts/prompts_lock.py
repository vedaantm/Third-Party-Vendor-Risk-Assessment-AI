# backend/scripts/prompts_lock.py
"""
Record new prompt files in app/prompts/prompts.lock.json (ADR 0029):

    make prompts-lock

A new file is added with the sha256 of its text. An entry that is already
there is never changed and never removed: a released prompt version is
immutable, because stored results name it. If a locked file differs from
its entry, or is gone, nothing is written and the exit code is 1; restore
the file and put the change in the next version instead.
"""

import json
import sys

from app.prompts import LOCK_FILE, file_hashes, lock_problems, read_lock


def main() -> int:
    hashes, lock = file_hashes(), read_lock()
    added = sorted(hashes.keys() - lock.keys())
    blocking = lock_problems(hashes, lock, new_ok=True)
    if blocking:
        for problem in blocking:
            print(f"prompts-lock: {problem}", file=sys.stderr)
        return 1
    if not added:
        print("prompts-lock: every prompt file is already locked")
        return 0
    merged = {**lock, **{file: hashes[file] for file in added}}
    LOCK_FILE.write_text(
        json.dumps(dict(sorted(merged.items())), indent=2) + "\n", encoding="utf-8"
    )
    for file in added:
        print(f"prompts-lock: locked {file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
