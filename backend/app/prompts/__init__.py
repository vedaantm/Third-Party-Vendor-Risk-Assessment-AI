"""
Versioned LLM prompts (ADR 0029).

Each prompt is a file `<name>.v<N>.md` in this directory. Short texts that
code chooses between are one file, `<name>.v<N>.json`: an object of strings.
A file holds its prompt exactly; only the newline that ends the file is not
part of it. The agents' v1 files reproduce the strings that used to live in
the agents' code byte for byte, blank first lines and indentation included,
so moving them changed no request.

A released version is never edited: a change is a new file with the next
version. `prompts.lock.json` records the sha256 of every file's text, a test
fails when a file differs from it, and `make prompts-lock` adds new files
to it but refuses to change an entry. Results store the versions that
produced them (`Prompt.id`, and `prompt_hash` for an evaluation), so a
score can be traced to its exact prompts and the Phase 2 evals can compare
versions. CLAUDE.md: changing a prompt needs `make eval-smoke` and its
metric diff in the PR.

A template marks where code-formatted values go with `{{name}}`. render()
needs a string for every placeholder and refuses any other value, so a
renamed placeholder fails at once rather than reaching the model as text.
"""

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from types import MappingProxyType

PROMPTS_DIR = Path(__file__).parent
LOCK_FILE = PROMPTS_DIR / "prompts.lock.json"

FILE_NAME = re.compile(
    r"^(?P<name>[a-z0-9_]+)\.v(?P<version>[1-9][0-9]*)\.(?P<kind>md|json)$"
)
PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")


class PromptError(ValueError):
    """A prompt file is malformed, or a template was filled wrongly."""


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Prompt:
    name: str
    version: int
    text: str

    @property
    def id(self) -> str:
        """e.g. "soc2_extraction.v1", stored alongside what the prompt produced."""
        return f"{self.name}.v{self.version}"

    @property
    def sha256(self) -> str:
        return _sha256(self.text)

    @property
    def placeholders(self) -> frozenset[str]:
        return frozenset(PLACEHOLDER.findall(self.text))

    def render(self, **values: str) -> str:
        """The template with each {{name}} replaced, in one pass: a value is never scanned."""
        wanted = self.placeholders
        missing = sorted(wanted - values.keys())
        unexpected = sorted(values.keys() - wanted)
        if missing or unexpected:
            raise PromptError(f"{self.id}: missing {missing}, unexpected {unexpected}")
        for key, value in values.items():
            if not isinstance(value, str):
                raise PromptError(
                    f"{self.id}: {key} is {type(value).__name__}; format it first"
                )
        return PLACEHOLDER.sub(lambda m: values[m.group(1)], self.text)


@dataclass(frozen=True)
class Texts:
    """Short prompt texts code picks between, such as one line per OFAC status."""

    name: str
    version: int
    texts: Mapping[str, str]

    @property
    def id(self) -> str:
        return f"{self.name}.v{self.version}"

    @property
    def sha256(self) -> str:
        return _sha256(_texts_canonical(self.texts))

    def __getitem__(self, key: str) -> str:
        return self.texts[key]

    def get(self, key: str, default: str) -> str:
        return self.texts.get(key, default)


def _texts_canonical(texts: Mapping[str, str]) -> str:
    return json.dumps(dict(texts), sort_keys=True, ensure_ascii=False)


def _read(path: Path) -> str:
    if not path.is_file():
        raise FileNotFoundError(f"no prompt file {path.name} in {path.parent}")
    raw = path.read_text(encoding="utf-8")
    return raw.removesuffix("\n")


@cache
def load_prompt(name: str, version: int) -> Prompt:
    return Prompt(name, version, _read(PROMPTS_DIR / f"{name}.v{version}.md"))


@cache
def load_texts(name: str, version: int) -> Texts:
    path = PROMPTS_DIR / f"{name}.v{version}.json"
    data = json.loads(_read(path))
    if not isinstance(data, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in data.items()
    ):
        raise PromptError(f"{path.name}: must be a JSON object of strings")
    return Texts(name, version, MappingProxyType(data))


def hash_prompts(prompts: Iterable[Prompt | Texts]) -> str:
    """One sha256 for a set of prompt versions: equal exactly when every text is."""
    lines = sorted({f"{p.id} {p.sha256}" for p in prompts})
    return _sha256("\n".join(lines))


def file_hashes() -> dict[str, str]:
    """Every prompt file in the directory and the sha256 of its text, as the lock records them."""
    hashes = {}
    for path in sorted(PROMPTS_DIR.iterdir()):
        match = FILE_NAME.match(path.name)
        if not match:
            continue
        name, version = match["name"], int(match["version"])
        if match["kind"] == "md":
            hashes[path.name] = load_prompt(name, version).sha256
        else:
            hashes[path.name] = load_texts(name, version).sha256
    return hashes


def read_lock() -> dict[str, str]:
    return (
        json.loads(LOCK_FILE.read_text(encoding="utf-8")) if LOCK_FILE.is_file() else {}
    )


def lock_problems(
    hashes: Mapping[str, str], lock: Mapping[str, str], *, new_ok: bool = False
) -> list[str]:
    """
    Why the files and the lock disagree: [] when every file is locked,
    unchanged and present. new_ok: a file not locked yet is not a problem.
    """
    problems = []
    for file, digest in sorted(hashes.items()):
        if file not in lock:
            if not new_ok:
                problems.append(f"{file} is not in the lock: run make prompts-lock")
        elif lock[file] != digest:
            problems.append(
                f"{file} changed after release: restore it and put the change in the next version"
            )
    for file in sorted(lock.keys() - hashes.keys()):
        problems.append(
            f"{file} is in the lock but missing: results that name it can't be traced"
        )
    return problems
