"""One-key edits of a YAML file that keep everything else as it was: comments,
quotes, key order, blank lines. The pull request then shows a one-line diff that a
human can review in seconds.
"""

import difflib
import io

from ruamel.yaml import YAML

from heimdall.remediation.policy import PolicyRefusal


def _yaml() -> YAML:
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.indent(mapping=2, sequence=4, offset=2)
    yaml.width = 4096
    return yaml


def read_key(text: str, key: str) -> str:
    node = _yaml().load(text)
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            raise PolicyRefusal(f"key {key} not found in the file")
        node = node[part]
    if isinstance(node, dict | list) or node is None:
        raise PolicyRefusal(f"key {key} does not hold a single value")
    return str(node)


def set_key(text: str, key: str, value: str) -> str:
    yaml = _yaml()
    data = yaml.load(text)
    *parents, leaf = key.split(".")
    node = data
    for part in parents:
        if not isinstance(node, dict) or part not in node:
            raise PolicyRefusal(f"key {key} not found in the file")
        node = node[part]
    if not isinstance(node, dict) or leaf not in node:
        raise PolicyRefusal(f"key {key} not found in the file")
    node[leaf] = int(value) if isinstance(node[leaf], int) and value.isdigit() else value
    out = io.StringIO()
    yaml.dump(data, out)
    return out.getvalue()


def unified_diff(path: str, before: str, after: str) -> str:
    return "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True), after.splitlines(keepends=True), f"a/{path}", f"b/{path}", n=2
        )
    )
