"""Validation helpers for JSON RPA script documents.

Conditional/loop steps ('if', 'forLoopElements', 'forLoopTimes', 'while',
'break') ARE supported: ScriptExecutor in humanexbot_v5.py interprets
them (see its module comment for the semantics and caps). This module
validates them recursively, including nested step lists.
"""

from typing import Any, Dict, List, Optional


# Step types that act on a page element and therefore need a selector.
SELECTOR_STEP_TYPES = frozenset({"click", "input"})

# Step types the executor understands (ScriptExecutor._execute_steps),
# plus the legacy aliases normalize_action_type maps to them — validation
# runs on raw data, so an alias must not be rejected here (M3).
KNOWN_STEP_TYPES = frozenset({
    # Canonical executor types (all 15).
    "newPage", "navigate", "wait", "scroll", "click", "input",
    "closePage", "refresh", "closeTab", "if", "forLoopElements",
    "forLoopTimes", "while", "break", "quitBrowser",
    # Legacy aliases accepted by normalize_action_type.
    "gotoUrl", "goto", "gotoURL", "goToUrl", "openUrl",
    "waitTime", "waitFor", "delay", "sleep", "pause",
    "scrollPage", "pageScroll", "scrollTo",
    "clickElement", "clickOn",
    "inputText", "typeText", "enterText",
    "openPage", "createPage", "newTab", "openTab",
    "close", "closeCurrentPage",
})

# Condition kinds understood by ScriptExecutor._evaluate_condition.
# Structured conditions are written as condition_type / condition_value /
# condition_selector on the step (flat, or inside its 'config' dict).
CONDITION_TYPES = frozenset(
    {"element_exists", "text_contains", "url_contains", "title_contains"}
)

# Keys that hold nested step lists on a step (flat, or inside 'config').
NESTED_STEP_KEYS = ("steps", "then_steps", "else_steps")

# Deepest allowed nesting of step lists (top-level steps are depth 0).
# Guards both the validator and, via the executor's own check, scripts
# that bypass validation on the run path.
MAX_NESTING_DEPTH = 10


def _step_field(step: Dict[str, Any], key: str) -> Any:
    """Return a step field, from the top level or its 'config' dict.

    Steps may be written flat (``{'type': 'click', 'selector': ...}``) or
    with a nested config (``{'type': 'click', 'config': {...}}``); the
    normalizer flattens the latter, but validation runs on raw data.
    """
    if key in step:
        return step[key]
    config = step.get("config")
    if isinstance(config, dict):
        return config.get(key)
    return None


def _nested_steps(step: Dict[str, Any], key: str) -> Optional[Any]:
    """Return a nested step list for *key*, flat or inside 'config'."""
    if key in step:
        return step[key]
    config = step.get("config")
    if isinstance(config, dict):
        return config.get(key)
    return None


def _is_int(value: Any) -> bool:
    """True for real ints (JSON counts); bools are not counts."""
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_condition(step: Dict[str, Any], label: str) -> None:
    """Validate the condition on an 'if' / 'while' step.

    Either the structured form (condition_type + condition_value and/or
    condition_selector) or the legacy free-text 'condition' string must be
    present. The legacy string is honoured by the executor as an
    element-exists check (a quoted locator selector is extracted, else the
    bare string is used as a CSS selector); it is never evaluated as code.
    """
    condition_type = _step_field(step, "condition_type")
    legacy = _step_field(step, "condition")

    if condition_type is not None:
        if not isinstance(condition_type, str) or condition_type not in CONDITION_TYPES:
            raise ValueError(
                f"{label}: 'condition_type' must be one of "
                f"{sorted(CONDITION_TYPES)}"
            )
        value = _step_field(step, "condition_value")
        if condition_type in ("text_contains", "url_contains", "title_contains"):
            if not isinstance(value, str) or not value:
                raise ValueError(
                    f"{label}: '{condition_type}' requires a non-empty "
                    "'condition_value'"
                )
        if condition_type == "element_exists":
            selector = _step_field(step, "condition_selector")
            if selector is None:
                selector = _step_field(step, "selector")
            if selector is None and isinstance(legacy, str) and legacy.strip():
                selector = legacy
            if not isinstance(selector, str) or not selector.strip():
                raise ValueError(
                    f"{label}: 'element_exists' requires a non-empty "
                    "'condition_selector' (or 'selector')"
                )
        for key in ("condition_value", "condition_selector", "selector"):
            field = _step_field(step, key)
            if field is not None and not isinstance(field, str):
                raise ValueError(f"{label}: '{key}' must be a string")
    elif isinstance(legacy, str) and legacy.strip():
        # Legacy free-text condition: accepted, interpreted by the executor
        # as an element-exists check (see _validate_condition docstring).
        pass
    else:
        raise ValueError(
            f"{label}: must define a condition "
            "('condition_type' + 'condition_value'/'condition_selector', "
            "or legacy 'condition')"
        )


def _validate_count(step: Dict[str, Any], key: str, label: str) -> None:
    """Validate an optional count field: if present, int >= 0."""
    value = _step_field(step, key)
    if value is not None:
        if not _is_int(value) or value < 0:
            raise ValueError(
                f"{label}: '{key}' must be an integer >= 0"
            )


def _validate_steps(steps: List[Any], label: str, depth: int) -> None:
    """Recursively validate a step list and every nested step list."""
    if depth > MAX_NESTING_DEPTH:
        raise ValueError(
            f"{label}: nested steps too deep (max {MAX_NESTING_DEPTH})"
        )
    for index, step in enumerate(steps, 1):
        step_label = f"{label} {index}"
        if not isinstance(step, dict):
            raise ValueError(f"{step_label} must be an object")
        step_type = step.get("type")
        if not isinstance(step_type, str) or not step_type.strip():
            raise ValueError(f"{step_label} must define a non-empty 'type'")
        # M3: a typo'd type must fail validation instead of running a
        # script that does nothing and reports success.
        if step_type.strip() not in KNOWN_STEP_TYPES:
            raise ValueError(
                f"{step_label}: unknown step type '{step_type}'"
            )

        if step_type in SELECTOR_STEP_TYPES:
            selector = _step_field(step, "selector")
            if not isinstance(selector, str) or not selector.strip():
                raise ValueError(
                    f"{step_label} ('{step_type}') must define a "
                    "non-empty 'selector'"
                )

        if step_type == "if":
            _validate_condition(step, step_label)
        elif step_type == "while":
            _validate_condition(step, step_label)
            _validate_count(step, "max_iterations", step_label)
            _validate_count(step, "timeout", step_label)
        elif step_type == "forLoopTimes":
            _validate_count(step, "iterations", step_label)
            _validate_count(step, "count", step_label)
        elif step_type == "forLoopElements":
            selector = _step_field(step, "selector")
            if not isinstance(selector, str) or not selector.strip():
                raise ValueError(
                    f"{step_label} ('forLoopElements') must define a "
                    "non-empty 'selector'"
                )
            _validate_count(step, "max_items", step_label)

        # Nested step lists ('steps' on loops, 'then_steps'/'else_steps'
        # on 'if'); any step may carry them, so check unconditionally.
        for key in NESTED_STEP_KEYS:
            nested = _nested_steps(step, key)
            if nested is not None:
                if not isinstance(nested, list):
                    raise ValueError(
                        f"{step_label}: '{key}' must be a list"
                    )
                _validate_steps(
                    nested, f"{step_label} '{key}' step", depth + 1
                )


def validate_rpa_script_data(data: Any) -> None:
    """Validate the structure accepted by the RPA script normalizer.

    A script may be a single step object, a list of steps, or an object
    containing a ``steps`` list. Conditional/loop steps are validated
    recursively: their nested step lists must be lists, counts must be
    ints >= 0, and conditions must use the documented format (see
    _validate_condition). Detailed action-specific validation remains
    in the existing normalizer and executor.
    """
    if isinstance(data, list):
        steps = data
    elif isinstance(data, dict):
        steps = data.get("steps", [data])
        if not isinstance(steps, list):
            raise ValueError("RPA script 'steps' must be a list")
    else:
        raise ValueError("RPA script must be a JSON object or array")

    _validate_steps(steps, "RPA step", 0)
