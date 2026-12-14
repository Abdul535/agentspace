"""Building a playbook's plan (ADR-057 §1, §4): inputs filled in, embeds flattened, cycles and depth refused."""

import pytest

from agentspace.playbooks.plan import (
    EmbedStep,
    PlanError,
    PlaybookInput,
    PlaybookSpec,
    PromptStep,
    build_plan,
    check_structure,
    unknown_placeholders,
)


def prompt(title: str, text: str, tools: list[str] | None = None) -> PromptStep:
    return PromptStep(title=title, prompt=text, tools=tools)


def embed(playbook_id: str) -> EmbedStep:
    return EmbedStep(playbook_id=playbook_id)


def spec(id: str, *steps: PromptStep | EmbedStep, inputs: list[PlaybookInput] | None = None) -> PlaybookSpec:
    return PlaybookSpec(id=id, name=id, inputs=inputs or [], steps=list(steps))


def test_inputs_are_filled_in_once_and_defaults_apply() -> None:
    root = spec(
        "release",
        prompt("Bump", "Bump to {{version}} on {{ branch }}."),
        inputs=[PlaybookInput(name="version"), PlaybookInput(name="branch", default="main")],
    )
    plan = build_plan(root, {"release": root}, {"version": "{{branch}}"})
    # The value holding a placeholder is not expanded again.
    assert [s.prompt for s in plan] == ["Bump to {{branch}} on main."]
    assert plan[0].source == "release"


def test_a_missing_required_input_is_refused_by_name() -> None:
    root = spec("release", prompt("Bump", "Bump to {{version}}."), inputs=[PlaybookInput(name="version")])
    with pytest.raises(PlanError, match="version"):
        build_plan(root, {"release": root}, {})


def test_an_input_the_playbook_does_not_declare_is_refused() -> None:
    root = spec("a", prompt("One", "hi"))
    with pytest.raises(PlanError, match="colour"):
        build_plan(root, {"a": root}, {"colour": "red"})


def test_an_embedded_playbook_is_flattened_in_place_and_inherits_inputs_by_name() -> None:
    child = spec("tests", prompt("Run", "Test {{version}}."), inputs=[PlaybookInput(name="version")])
    root = spec(
        "release",
        prompt("Bump", "Bump {{version}}."),
        embed("tests"),
        prompt("Tag", "Tag it."),
        inputs=[PlaybookInput(name="version")],
    )
    plan = build_plan(root, {"release": root, "tests": child}, {"version": "2.0"})
    assert [(s.title, s.prompt, s.source) for s in plan] == [
        ("Bump", "Bump 2.0.", "release"),
        ("Run", "Test 2.0.", "tests"),
        ("Tag", "Tag it.", "release"),
    ]


def test_an_embedded_input_with_no_value_names_both_playbooks() -> None:
    child = spec("tests", prompt("Run", "Test {{suite}}."), inputs=[PlaybookInput(name="suite")])
    root = spec("release", embed("tests"))
    with pytest.raises(PlanError, match=r"tests.*suite.*release|release.*tests.*suite"):
        build_plan(root, {"release": root, "tests": child}, {})


def test_a_cycle_through_embeds_is_refused_and_names_the_loop() -> None:
    a = spec("a", prompt("A", "a"), embed("b"))
    b = spec("b", embed("a"))
    with pytest.raises(PlanError, match="a → b → a"):
        check_structure(a, {"a": a, "b": b})
    with pytest.raises(PlanError, match="a → b → a"):
        build_plan(a, {"a": a, "b": b}, {})


def test_a_playbook_embedding_itself_is_a_cycle() -> None:
    a = spec("a", embed("a"))
    with pytest.raises(PlanError, match="a → a"):
        check_structure(a, {"a": a})


def test_embedding_deeper_than_three_levels_is_refused() -> None:
    d = spec("d", prompt("D", "d"))
    c = spec("c", embed("d"))
    b = spec("b", embed("c"))
    a = spec("a", embed("b"))
    every = {"a": a, "b": b, "c": c, "d": d}
    check_structure(b, every)  # b → c → d is three levels
    with pytest.raises(PlanError, match="3 levels"):
        check_structure(a, every)


def test_an_embed_of_a_missing_playbook_is_refused() -> None:
    a = spec("a", embed("gone"))
    with pytest.raises(PlanError, match="no longer exists"):
        check_structure(a, {"a": a})


def test_the_flattened_plan_is_capped() -> None:
    child = spec("big", *[prompt(f"S{i}", "x") for i in range(20)])
    root = spec("root", embed("big"), embed("big"), embed("big"))
    with pytest.raises(PlanError, match="at most 40 can run"):
        check_structure(root, {"root": root, "big": child})


def test_placeholders_naming_no_input_are_found() -> None:
    steps = [prompt("One", "{{version}} and {{ typo }}"), embed("x")]
    assert unknown_placeholders(steps, [PlaybookInput(name="version")]) == ["typo"]
