"""The prompt registry (ADR 0029): exact files, strict templates, immutable versions."""

import json
import sys

import pytest

from app import prompts
from app.orchestrator import pipeline
from app.prompts import (
    Prompt,
    PromptError,
    Texts,
    file_hashes,
    hash_prompts,
    load_prompt,
    load_texts,
    lock_problems,
    read_lock,
)
from scripts import prompts_lock


@pytest.fixture
def prompt_dir(tmp_path, monkeypatch):
    """A registry in a temporary directory, with the loaders' caches cleared around it."""
    monkeypatch.setattr(prompts, "PROMPTS_DIR", tmp_path)
    monkeypatch.setattr(prompts, "LOCK_FILE", tmp_path / "prompts.lock.json")
    monkeypatch.setattr(prompts_lock, "LOCK_FILE", tmp_path / "prompts.lock.json")
    load_prompt.cache_clear()
    load_texts.cache_clear()
    yield tmp_path
    load_prompt.cache_clear()
    load_texts.cache_clear()


# ── The repository's own prompts ─────────────────────────────


def test_every_prompt_file_is_locked_and_unchanged():
    assert lock_problems(file_hashes(), read_lock()) == []


def test_the_lock_names_only_prompt_files():
    assert all(prompts.FILE_NAME.match(name) for name in read_lock())


def test_every_agent_prompt_is_a_locked_file():
    lock = read_lock()
    for cls in pipeline.AGENT_CLASSES.values():
        for prompt in cls.prompts():
            suffix = "json" if isinstance(prompt, Texts) else "md"
            assert lock[f"{prompt.id}.{suffix}"] == prompt.sha256


def test_every_registry_text_an_agent_uses_is_in_its_prompt_set():
    # A text left out would change requests without changing prompt_hash
    for cls in pipeline.AGENT_CLASSES.values():
        module = sys.modules[cls.__module__]
        used = {
            v.id
            for v in [*vars(module).values(), *vars(cls).values()]
            if isinstance(v, (Prompt, Texts))
        }
        assert used <= {p.id for p in cls.prompts()}, cls.__name__


def test_the_existing_prompts_load_as_they_did_before_the_registry_kept_newlines():
    # These three were loaded with .strip(); they must read the same now
    for name in ("cert_judge", "soc2_extraction", "iso27001_extraction"):
        raw = (prompts.PROMPTS_DIR / f"{name}.v1.md").read_text(encoding="utf-8")
        assert load_prompt(name, 1).text == raw.strip()


def test_the_ofac_status_lines_cover_every_screening_status():
    ofac = load_texts("compliance_ofac_status", 1)
    assert set(ofac.texts) == {"clear", "match", "possible_match", "unavailable"}
    assert "do NOT treat the vendor as clear" in ofac["unavailable"]


def test_prompt_hash_covers_every_agent_prompt():
    every = [p for cls in pipeline.AGENT_CLASSES.values() for p in cls.prompts()]
    assert pipeline.PROMPT_HASH == hash_prompts(every)
    assert len(pipeline.PROMPT_HASH) == 64


# ── Loading ──────────────────────────────────────────────────


def test_a_file_holds_its_prompt_exactly_but_for_the_final_newline(prompt_dir):
    (prompt_dir / "x.v1.md").write_text(
        "\n  indented\ntrailing   \n\n", encoding="utf-8"
    )
    assert load_prompt("x", 1).text == "\n  indented\ntrailing   \n"


def test_a_file_without_a_final_newline_is_read_whole(prompt_dir):
    (prompt_dir / "x.v1.md").write_text("no newline", encoding="utf-8")
    assert load_prompt("x", 1).text == "no newline"


def test_a_missing_version_is_file_not_found(prompt_dir):
    with pytest.raises(FileNotFoundError):
        load_prompt("x", 2)


def test_texts_must_be_an_object_of_strings(prompt_dir):
    (prompt_dir / "t.v1.json").write_text('{"a": 1}\n', encoding="utf-8")
    with pytest.raises(PromptError):
        load_texts("t", 1)
    (prompt_dir / "u.v1.json").write_text('["a"]\n', encoding="utf-8")
    with pytest.raises(PromptError):
        load_texts("u", 1)


def test_texts_are_read_only(prompt_dir):
    (prompt_dir / "t.v1.json").write_text('{"a": "A"}\n', encoding="utf-8")
    texts = load_texts("t", 1)
    assert texts["a"] == "A" and texts.get("b", "B") == "B"
    with pytest.raises(TypeError):
        texts.texts["a"] = "changed"  # type: ignore[index]


# ── Templates ────────────────────────────────────────────────


def test_render_fills_every_placeholder():
    p = Prompt("t", 1, "Vendor: {{vendor}}\nAgain {{vendor}}, {{other}}.")
    assert p.render(vendor="Okta", other="x") == "Vendor: Okta\nAgain Okta, x."


@pytest.mark.parametrize(
    "values, problem",
    [
        ({"vendor": "Okta"}, "missing ['other']"),
        ({"vendor": "Okta", "other": "x", "typo": "y"}, "unexpected ['typo']"),
    ],
)
def test_render_refuses_a_missing_or_unknown_value(values, problem):
    p = Prompt("t", 1, "{{vendor}} {{other}}")
    with pytest.raises(
        PromptError, match=problem.replace("[", r"\[").replace("]", r"\]")
    ):
        p.render(**values)


def test_render_refuses_a_value_that_is_not_a_string():
    with pytest.raises(PromptError, match="format it first"):
        Prompt("t", 1, "{{n}}").render(n=3)  # type: ignore[arg-type]


def test_a_value_is_never_read_as_a_template():
    # Vendor text that looks like a placeholder stays text
    out = Prompt("t", 1, "{{a}} / {{b}}").render(a="{{b}}", b="B")
    assert out == "{{b}} / B"


def test_single_braces_are_text():
    p = Prompt("t", 1, '{"score": <0-100>} {{x}}')
    assert p.placeholders == {"x"}
    assert p.render(x="1") == '{"score": <0-100>} 1'


# ── Fingerprint ──────────────────────────────────────────────


def test_fingerprint_ignores_order_and_repeats():
    a, b = Prompt("a", 1, "A"), Prompt("b", 1, "B")
    assert hash_prompts([a, b]) == hash_prompts([b, a, a])


def test_fingerprint_changes_with_any_text_or_version():
    a, b = Prompt("a", 1, "A"), Prompt("b", 1, "B")
    base = hash_prompts([a, b])
    assert hash_prompts([a, Prompt("b", 1, "B.")]) != base
    assert hash_prompts([a, Prompt("b", 2, "B")]) != base
    assert hash_prompts([a]) != base


# ── The lock ─────────────────────────────────────────────────


def test_lock_problems_names_new_changed_and_missing_files():
    problems = lock_problems(
        {"new.v1.md": "n", "same.v1.md": "s", "edited.v1.md": "e2"},
        {"same.v1.md": "s", "edited.v1.md": "e1", "gone.v1.md": "g"},
    )
    assert any(p.startswith("new.v1.md is not in the lock") for p in problems)
    assert any(p.startswith("edited.v1.md changed after release") for p in problems)
    assert any(p.startswith("gone.v1.md is in the lock but missing") for p in problems)
    assert len(problems) == 3


def test_lock_problems_can_allow_new_files():
    assert lock_problems({"new.v1.md": "n"}, {}, new_ok=True) == []


def test_make_prompts_lock_adds_new_files(prompt_dir):
    (prompt_dir / "a.v1.md").write_text("A\n", encoding="utf-8")
    assert prompts_lock.main() == 0
    lock = json.loads((prompt_dir / "prompts.lock.json").read_text())
    assert lock == {"a.v1.md": load_prompt("a", 1).sha256}


def test_make_prompts_lock_never_rewrites_a_released_prompt(prompt_dir, capsys):
    (prompt_dir / "a.v1.md").write_text("A\n", encoding="utf-8")
    assert prompts_lock.main() == 0
    before = (prompt_dir / "prompts.lock.json").read_text()

    load_prompt.cache_clear()
    (prompt_dir / "a.v1.md").write_text("A, edited\n", encoding="utf-8")
    (prompt_dir / "b.v1.md").write_text("B\n", encoding="utf-8")
    assert prompts_lock.main() == 1
    assert "a.v1.md changed after release" in capsys.readouterr().err
    # Nothing written, not even the new file
    assert (prompt_dir / "prompts.lock.json").read_text() == before


def test_make_prompts_lock_refuses_when_a_released_file_is_gone(prompt_dir):
    (prompt_dir / "a.v1.md").write_text("A\n", encoding="utf-8")
    assert prompts_lock.main() == 0
    (prompt_dir / "a.v1.md").unlink()
    assert prompts_lock.main() == 1


def test_files_that_are_not_prompts_are_ignored(prompt_dir):
    (prompt_dir / "README.md").write_text("notes\n", encoding="utf-8")
    (prompt_dir / "a.v0.md").write_text(
        "version 0 is not a version\n", encoding="utf-8"
    )
    assert file_hashes() == {}
