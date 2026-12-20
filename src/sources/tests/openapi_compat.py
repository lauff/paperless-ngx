"""Check that an OpenAPI schema only adds to a baseline schema.

Clients of the REST API (mobile apps, paperless-ai, paperless-gpt) were built
against upstream. The fork must not break them, so compared with the upstream
schema it may only

* add paths, operations, response codes, components and enum values,
* add optional request fields and optional query parameters,
* add response fields,
* change descriptions, titles and examples.

Everything else (removed or renamed fields, changed types or formats, new
required request fields or parameters, removed enum values, ...) is reported.
``$ref`` values are compared by name, components are compared by name too, so
a renamed component shows up both as a changed ``$ref`` and as a removed
component.
"""

from __future__ import annotations

from typing import Any

#: Keys whose values are documentation only.
IGNORED_KEYS = frozenset(
    {"description", "summary", "title", "example", "examples", "externalDocs"},
)

#: Keys that may appear in a schema object without changing its meaning.
ADDABLE_KEYS = IGNORED_KEYS | {"deprecated"}

#: Containers whose entries are named by the API; new entries are additions.
OPEN_CONTAINERS = frozenset(
    {"paths", "properties", "responses", "content", "schemas", "headers"},
)

HTTP_METHODS = frozenset(
    {"get", "put", "post", "delete", "options", "head", "patch", "trace"},
)


def compare_schemas(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Return every incompatible change from ``old`` to ``new``.

    An empty list means ``new`` is a compatible extension of ``old``.
    """
    problems: list[str] = []
    old_paths = old.get("paths", {})
    new_paths = new.get("paths", {})
    for path, old_item in old_paths.items():
        where = f"paths.{path}"
        if path not in new_paths:
            problems.append(f"{where}: path removed")
            continue
        new_item = new_paths[path]
        for method, old_op in old_item.items():
            if method not in HTTP_METHODS:
                _compare(
                    old_op,
                    new_item.get(method),
                    f"{where}.{method}",
                    "request",
                    problems,
                )
                continue
            if method not in new_item:
                problems.append(f"{where}.{method}: operation removed")
                continue
            _compare_operation(old_op, new_item[method], f"{where}.{method}", problems)

    old_components = old.get("components", {})
    new_components = new.get("components", {})
    for section, old_entries in old_components.items():
        new_entries = new_components.get(section, {})
        for name, old_spec in old_entries.items():
            where = f"components.{section}.{name}"
            if name not in new_entries:
                problems.append(f"{where}: component removed")
                continue
            _compare(
                old_spec,
                new_entries[name],
                where,
                _component_direction(section, name),
                problems,
            )
    return problems


def _component_direction(section: str, name: str) -> str:
    """Whether a component is sent by clients (request) or read (response).

    With ``COMPONENT_SPLIT_REQUEST`` request bodies get their own components
    named ``...Request``; all other schemas describe what clients read.
    """
    if section in {"parameters", "requestBodies"} or name.endswith("Request"):
        return "request"
    return "response"


def _compare_operation(
    old: dict[str, Any],
    new: dict[str, Any],
    where: str,
    problems: list[str],
) -> None:
    if old.get("operationId") != new.get("operationId"):
        problems.append(
            f"{where}: operationId changed from {old.get('operationId')!r} "
            f"to {new.get('operationId')!r}",
        )
    if old.get("security") != new.get("security"):
        problems.append(f"{where}: security changed")
    _compare_parameters(
        old.get("parameters", []),
        new.get("parameters", []),
        f"{where}.parameters",
        problems,
    )
    if "requestBody" in old:
        if "requestBody" not in new:
            problems.append(f"{where}.requestBody: removed")
        else:
            _compare(
                old["requestBody"],
                new["requestBody"],
                f"{where}.requestBody",
                "request",
                problems,
            )
    elif new.get("requestBody", {}).get("required"):
        problems.append(f"{where}.requestBody: new required request body")
    _compare(
        old.get("responses", {}),
        new.get("responses", {}),
        f"{where}.responses",
        "response",
        problems,
        container="responses",
    )


def _compare_parameters(
    old: list[dict[str, Any]],
    new: list[dict[str, Any]],
    where: str,
    problems: list[str],
) -> None:
    def key(param: dict[str, Any]) -> tuple[str, str]:
        return (param.get("in", ""), param.get("name", param.get("$ref", "")))

    new_by_key = {key(p): p for p in new}
    old_keys = {key(p) for p in old}
    for param in old:
        param_where = f"{where}[{key(param)[0]}:{key(param)[1]}]"
        if key(param) not in new_by_key:
            problems.append(f"{param_where}: parameter removed")
            continue
        _compare(param, new_by_key[key(param)], param_where, "request", problems)
    for k, param in new_by_key.items():
        if k not in old_keys and param.get("required"):
            problems.append(f"{where}[{k[0]}:{k[1]}]: new required parameter")


def _compare(
    old: Any,
    new: Any,
    where: str,
    direction: str,
    problems: list[str],
    container: str | None = None,
) -> None:
    if isinstance(old, dict) and isinstance(new, dict):
        _compare_dicts(old, new, where, direction, problems, container)
    elif isinstance(old, list) and isinstance(new, list):
        _compare_lists(old, new, where, direction, problems, container)
    elif old != new:
        problems.append(f"{where}: changed from {old!r} to {new!r}")


def _compare_dicts(
    old: dict[str, Any],
    new: dict[str, Any],
    where: str,
    direction: str,
    problems: list[str],
    container: str | None,
) -> None:
    is_open = container in OPEN_CONTAINERS
    for key, old_value in old.items():
        if key in IGNORED_KEYS and not is_open:
            continue
        child = f"{where}.{key}"
        if key not in new:
            what = "entry" if is_open else "key"
            problems.append(f"{child}: {what} removed")
            continue
        _compare(
            old_value,
            new[key],
            child,
            direction,
            problems,
            container=None if is_open else key,
        )
    if is_open:
        return
    for key in new.keys() - old.keys():
        if key in ADDABLE_KEYS or key.startswith("x-"):
            continue
        if key == "required" and direction == "response":
            continue  # a stronger guarantee for readers
        problems.append(f"{where}.{key}: added {new[key]!r}")


def _compare_lists(
    old: list[Any],
    new: list[Any],
    where: str,
    direction: str,
    problems: list[str],
    container: str | None,
) -> None:
    if container == "tags":
        return  # grouping in the API docs only
    if container == "enum":
        removed = [v for v in old if v not in new]
        if removed:
            problems.append(f"{where}: values removed {removed!r}")
        return
    if container == "required":
        if direction == "request":
            added = [v for v in new if v not in old]
            if added:
                problems.append(f"{where}: newly required {added!r}")
        else:
            dropped = [v for v in old if v not in new]
            if dropped:
                problems.append(f"{where}: no longer required {dropped!r}")
        return
    if len(old) != len(new):
        problems.append(f"{where}: changed from {old!r} to {new!r}")
        return
    for index, (old_item, new_item) in enumerate(zip(old, new, strict=True)):
        _compare(old_item, new_item, f"{where}[{index}]", direction, problems)
