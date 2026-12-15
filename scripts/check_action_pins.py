"""Check that workflows and actions pin third-party actions to commit SHAs.

The rule comes from docs/adrs/2026-11-15-pin-actions-to-commit-shas.md. Each
``uses`` value in a workflow or ``action.yml`` file has to be one of:

- ``owner/repo[/path]@<40-hex commit SHA>``, with a ``# vX.Y.Z`` comment after
  it on the same line. Renovate writes ``# X.Y.Z`` for an action whose tags
  have no ``v``, so that form is accepted too.
- A local path that starts with ``./``.
- ``docker://image@sha256:<64-hex digest>``.
- One of the exact tag references in ``LEGACY_TAG_REFS``, which are the ones
  the workflows used when the record was accepted, with nothing after it on
  the line. #83 converts them and then empties the set.

The file is parsed as YAML, so flow mappings, quoted keys and aliases are
checked. Only ``jobs.<id>.uses``, ``jobs.<id>.steps[].uses`` and
``runs.steps[].uses`` are action references; a ``uses`` key elsewhere, such
as an environment variable, is ignored. A ``uses`` value that isn't a plain
string, such as a number or a list, is a violation.

Usage: ``python scripts/check_action_pins.py FILE...``. Prints one line per
violation and exits 1 if there are any.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path

import yaml

# The tag references in use when the record was accepted. Remove each one as
# #83 replaces it with a SHA pin; a new tag reference is a violation.
LEGACY_TAG_REFS = frozenset(
    {
        "actions/checkout@v6.0.2",
        "actions/setup-python@v6.2.0",
        "azure/setup-helm@v5.0.0",
        "docker/build-push-action@v7.1.0",
        "docker/login-action@v4.1.0",
        "docker/setup-buildx-action@v4.0.0",
        "docker/setup-qemu-action@v4.0.0",
        "softprops/action-gh-release@v3.0.0",
    }
)

_ACTION = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*"
_SHA_PIN = re.compile(rf"{_ACTION}@[0-9a-f]{{40}}")
_VERSION_COMMENT = re.compile(r"#\s*v?[0-9]+\.[0-9]+\.[0-9]+\s*")
_DOCKER = re.compile(r"docker://[^\s@]+@sha256:[0-9a-f]{64}")


def _get(node: yaml.Node | None, key: str) -> yaml.Node | None:
    """Return the value for ``key`` in a mapping node, or None."""
    if not isinstance(node, yaml.MappingNode):
        return None
    for key_node, value in node.value:
        if isinstance(key_node, yaml.ScalarNode) and key_node.value == key:
            return value
    return None


def _step_uses(steps: yaml.Node | None) -> Iterator[yaml.Node]:
    """Yield the ``uses`` value of each step in a steps sequence."""
    if isinstance(steps, yaml.SequenceNode):
        for step in steps.value:
            uses = _get(step, "uses")
            if uses is not None:
                yield uses


def _uses_nodes(document: yaml.Node) -> Iterator[yaml.Node]:
    """Yield every ``uses`` value that names an action or reusable workflow.

    That's ``jobs.<id>.uses`` and ``jobs.<id>.steps[].uses`` in a workflow,
    and ``runs.steps[].uses`` in a composite action. A ``uses`` key anywhere
    else, such as an environment variable, isn't an action reference.
    """
    jobs = _get(document, "jobs")
    if isinstance(jobs, yaml.MappingNode):
        for _, job in jobs.value:
            uses = _get(job, "uses")
            if uses is not None:
                yield uses
            yield from _step_uses(_get(job, "steps"))
    yield from _step_uses(_get(_get(document, "runs"), "steps"))


# A YAML comment starts with "#" after whitespace. In a flow mapping, closing
# brackets and commas can sit between the value and the comment.
_COMMENT = re.compile(r"\s(#.*)$")


def _comment_after(lines: Sequence[str], node: yaml.Node) -> str:
    """Return the comment on the line where ``node`` ends, or ``""``."""
    mark = node.end_mark
    if mark.line >= len(lines):
        return ""
    match = _COMMENT.search(lines[mark.line][mark.column :])
    return match.group(1) if match else ""


def ref_is_allowed(ref: str, trailing: str) -> bool:
    """Return whether one ``uses`` value is allowed.

    Args:
        ref: The parsed ``uses`` value.
        trailing: The comment on the line where the value ends, or ``""``.

    Returns:
        True if the value is a local path, a SHA pin with a version comment,
        a digest-pinned Docker image, or a legacy tag reference with no
        comment.
    """
    if ref.startswith("./"):
        return True
    if ref in LEGACY_TAG_REFS:
        return not trailing.strip()
    if _DOCKER.fullmatch(ref):
        return True
    return bool(_SHA_PIN.fullmatch(ref) and _VERSION_COMMENT.fullmatch(trailing))


def find_violations(text: str) -> list[tuple[int, str]]:
    """Find the ``uses`` values in one YAML file that break the pin rule.

    Args:
        text: The contents of one workflow or action file.

    Returns:
        ``(line_number, reference)`` pairs, numbered from 1. A file that
        isn't valid YAML gives one violation at the parse error.
    """
    try:
        documents = list(yaml.compose_all(text, Loader=yaml.SafeLoader))
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        return [((mark.line + 1) if mark else 1, f"YAML parse error: {error}")]

    lines = text.splitlines()
    violations = []
    for document in documents:
        if document is None:
            continue
        for node in _uses_nodes(document):
            line = node.start_mark.line + 1
            if not isinstance(node, yaml.ScalarNode):
                violations.append((line, f"<{node.id}>"))
            elif not ref_is_allowed(node.value, _comment_after(lines, node)):
                violations.append((line, node.value))
    return sorted(violations)


def main(argv: Sequence[str]) -> int:
    """Check each file named in ``argv`` and report violations.

    Args:
        argv: Paths of the files to check.

    Returns:
        1 if any file has a violation, otherwise 0.
    """
    status = 0
    for name in argv:
        text = Path(name).read_text(encoding="utf-8")
        for number, ref in find_violations(text):
            print(
                f"{name}:{number}: pin third-party actions as "
                f"owner/repo@<40-char SHA> # vX.Y.Z, not {ref!r}"
            )
            status = 1
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
