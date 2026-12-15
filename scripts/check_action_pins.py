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

The file is parsed as YAML, so flow mappings, quoted keys and every nesting
level are checked. A ``uses`` value that isn't a plain string, such as a
number or a list, is a violation.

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
_VERSION_COMMENT = re.compile(r"\s*#\s*v?[0-9]+\.[0-9]+\.[0-9]+\s*")
_DOCKER = re.compile(r"docker://[^\s@]+@sha256:[0-9a-f]{64}")


def _uses_nodes(node: yaml.Node) -> Iterator[yaml.Node]:
    """Yield the value node of every ``uses`` key under ``node``."""
    seen: set[int] = set()
    stack = [node]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, yaml.MappingNode):
            for key, value in current.value:
                if isinstance(key, yaml.ScalarNode) and key.value == "uses":
                    yield value
                stack.extend((key, value))
        elif isinstance(current, yaml.SequenceNode):
            stack.extend(current.value)


def _comment_after(lines: Sequence[str], node: yaml.Node) -> str:
    """Return the text on the node's last line after the node ends."""
    mark = node.end_mark
    if mark.line >= len(lines):
        return ""
    return lines[mark.line][mark.column :]


def ref_is_allowed(ref: str, trailing: str) -> bool:
    """Return whether one ``uses`` value is allowed.

    Args:
        ref: The parsed ``uses`` value.
        trailing: The rest of the source line after the value, which holds
            any comment.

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
