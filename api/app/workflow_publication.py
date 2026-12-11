"""Validate and pin a protocol-v1 remote station workflow before it becomes discoverable."""
import hashlib
import json
from functools import cache
from graphlib import TopologicalSorter
from itertools import combinations
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.composition import check

Name = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,47}$")]
Version = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,47}@[1-9][0-9]{0,5}$")]
Fields = Annotated[list[Annotated[list[Name], Field(min_length=2, max_length=10)]], Field(max_length=32)]


class Schema(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Signature(Schema):
    inputs: Fields
    outcomes: Annotated[dict[Name, Fields], Field(min_length=1, max_length=16)]


class Branch(Schema):
    bind: dict[Name, Name] | None = None
    next: Name | None = None
    result: Name | None = Field(None, alias="return")
    values: dict[Name, Name] | None = None


class Step(Schema):
    call: Version
    provider: Name | None = None
    provider_input: Name | None = None
    args: dict[Name, Name]
    on: dict[Name, Branch]


class Graph(Schema):
    implements: Version
    entry: Name
    distinct: list[tuple[Name, Name]] = Field(default_factory=list, max_length=120)
    steps: Annotated[dict[Name, Step], Field(min_length=1, max_length=64)]


class WorkflowBundle(Schema):
    protocol: Literal[1]
    entry: Version
    definitions: Annotated[dict[Version, Graph], Field(min_length=1, max_length=32)]
    contracts: Annotated[dict[Version, Signature], Field(min_length=1, max_length=64)]
    interchangeable_sessions: Annotated[list[Name], Field(min_length=2, max_length=16)] | None = None
    session_defaults: Annotated[dict[Name, Name], Field(max_length=16)] | None = None
    digest: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] | None = None


class Preset(Schema):
    entry: Literal["PlayTable@1"]


def pin(bundle):
    encoded = json.dumps(bundle, sort_keys=True, separators=(",", ":")).encode()
    return {**bundle, "digest": hashlib.sha256(encoded).hexdigest()}


def session_handlers(publication):
    """Lift provider_input requirements through each composite's named arguments."""
    graphs = publication["definitions"]

    @cache
    def requirements(name):
        inputs = {field for field, kind, *_ in publication["contracts"][name]["inputs"] if kind == "Session"}
        result = {field:set() for field in inputs}
        for step in graphs[name]["steps"].values():
            provider = step.get("provider_input")
            if provider in inputs:
                result[provider].add(step["call"])
            if step["call"] in graphs:
                for child, operations in requirements(step["call"]).items():
                    source = step["args"][child]
                    if source in inputs:
                        result[source].update(operations)
        return result

    return requirements(publication["entry"])


def validate_publication(upload, known_contracts, known_definitions):
    body = upload.model_dump(mode="json", by_alias=True, exclude_none=True, exclude={"digest"})
    if len(json.dumps(body)) > 128 * 1024:
        raise HTTPException(422, "Workflow bundle exceeds 128 KiB")
    graphs, contracts = body["definitions"], body["contracts"]

    def fields(items, outer=()):
        names = set(outer)
        for name, _, *indices in items:
            if name in names or not set(indices) <= names:
                raise ValueError("Duplicate field or unresolved dependent index: " + name)
            names.add(name)
        return names

    try:
        if body["entry"] not in graphs:
            raise ValueError("Missing entry definition")
        for name, signature in contracts.items():
            if name in known_contracts and known_contracts[name] != signature:
                raise ValueError("Changed signature for " + name)
            inputs = fields(signature["inputs"])
            for output in signature["outcomes"].values():
                fields(output, inputs)
        visiting, used = set(), set()

        def visit(name):
            if name in visiting:
                raise ValueError("Recursive definition: " + name)
            if name in used:
                return
            used.add(name)
            if name not in contracts:
                raise ValueError("Missing contract: " + name)
            if name not in graphs:
                return
            graph = graphs[name]
            if graph["implements"] != name or (name in known_contracts and known_definitions.get(name) != graph):
                raise ValueError("Definition identity mismatch: " + name)
            visiting.add(name)
            for step in graph["steps"].values():
                if any(("values" in arm) != ("return" in arm) for arm in step["on"].values()):
                    raise ValueError("Only a return branch can supply result values")
                visit(step["call"])
            # Remote publication has no run budget yet. Only finite workflows
            # may be pinned until executors can negotiate bounded loops.
            edges = {label: [arm["next"] for arm in step["on"].values() if "next" in arm]
                     for label, step in graph["steps"].items()}
            tuple(TopologicalSorter(edges).static_order())
            check(graph, contracts)
            visiting.remove(name)

        visit(body["entry"])
        if used != set(contracts) or not graphs.keys() <= used:
            raise ValueError("Bundle includes unreachable contracts or definitions")
        entry = body["entry"]
        sessions = [name for name, kind, *_ in contracts[entry]["inputs"] if kind == "Session"]
        defaults = body.get("session_defaults", {})
        roots = set(sessions) - defaults.keys()
        if not defaults.keys() <= set(sessions) or not set(defaults.values()) <= roots:
            raise ValueError("Each shared input must default directly to a primary session input")
        pairs = {frozenset(pair) for pair in graphs[entry]["distinct"]}
        if len(sessions) > 16 or any(frozenset(pair) not in pairs for pair in combinations(roots, 2)):
            raise ValueError("Primary session inputs must declare pairwise distinct seats")
        if any(defaults.get(a, a) == defaults.get(b, b) for a, b in graphs[entry]["distinct"]):
            raise ValueError("Distinct inputs cannot default to the same session")
        shared = body.get("interchangeable_sessions", [])
        if shared:
            handlers = session_handlers(body)
            if (len(set(shared)) != len(shared) or not set(shared) <= roots or not handlers[shared[0]]
                    or any(handlers[field] != handlers[shared[0]] for field in shared)):
                raise ValueError("Interchangeable seats need distinct primary inputs with matching session handlers")
        # A nested composite may independently require two different sessions.
        for graph in graphs.values():
            guarantees = {frozenset(pair) for pair in graph["distinct"]}
            for step in graph["steps"].values():
                child = graphs.get(step["call"])
                for a, b in child["distinct"] if child else ():
                    if frozenset((step["args"][a], step["args"][b])) not in guarantees:
                        raise ValueError("The caller must guarantee its child's distinct sessions")
    except (KeyError, ValueError, TypeError) as exc:
        raise HTTPException(422, f"Invalid workflow: {exc}") from exc
    result = pin(body)
    if upload.digest and result["digest"] != upload.digest:
        raise HTTPException(422, "Workflow digest does not match the bundle")
    return result
