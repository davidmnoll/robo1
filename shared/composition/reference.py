"""Offline conformance model. It has no transport, robot driver or credentials."""
import hashlib
import json
from pathlib import Path

HERE = Path(__file__).parent


def load(name):
    return json.loads((HERE / name).read_text())


def require(condition, message):
    if not condition:
        raise ValueError(message)


def signature(fields, names):
    """Substitute formal index names with caller-side variables."""
    return {name: (kind, *(names[index] for index in indices))
            for name, kind, *indices in fields}


def check_args(fields, args, env, outer=None):
    require(set(args) == {field[0] for field in fields}, "Wrong argument names")
    expected = signature(fields, {**(outer or {}), **args})
    for name, variable in args.items():
        require(variable in env and env[variable] == expected[name], f"Wrong type for {name}")


def check(program, contracts):
    """Check each reachable branch, including the first entry to every loop."""
    contract = contracts[program["implements"]]
    inputs = {f[0]: f[0] for f in contract["inputs"]}
    initial = signature(contract["inputs"], inputs)
    for a, b in program.get("distinct", []):
        require(a != b and initial[a] == initial[b] == ("Session",), "Invalid distinct constraint")
    work = [(program["entry"], initial)]
    visited = set()
    while work:
        pc, env = work.pop()
        state = pc, tuple(sorted(env.items()))
        if state in visited:
            continue
        visited.add(state)
        step = program["steps"][pc]
        callee = contracts[step["call"]]
        args = step["args"]
        check_args(callee["inputs"], args, env)
        require(("provider" in step) != ("provider_input" in step), "Choose one provider binding")
        if "provider_input" in step:
            require(env.get(step["provider_input"]) == ("Session",), "Provider must be a session")
        require(set(step["on"]) == set(callee["outcomes"]), "Handle every outcome")
        for tag, branch in step["on"].items():
            fields = callee["outcomes"][tag]
            bindings = branch.get("bind", {})
            require(set(bindings) == {f[0] for f in fields}, "Name each returned field")
            require(len(set(bindings.values())) == len(fields), "Duplicate binding")
            replacing = set(bindings.values())
            require(not replacing.intersection(inputs), "Inputs are immutable")
            # Rebinding a witness invalidates values indexed by its previous identity.
            stale = set(replacing)
            while True:
                more = {v for v, t in env.items() if stale.intersection(t[1:])} - stale
                if not more:
                    break
                stale.update(more)
            scope = {v:t for v,t in env.items() if v not in stale}
            require(not replacing.intersection(args.values()), "Cannot overwrite a call argument")
            for name, typ in signature(fields, {**args, **bindings}).items():
                scope[bindings[name]] = typ
            require(("next" in branch) != ("return" in branch), "Choose one continuation")
            if "next" in branch:
                work.append((branch["next"], scope))
            else:
                check_args(contract["outcomes"][branch["return"]], branch["values"], scope, inputs)
    require({pc for pc, _ in visited} == set(program["steps"]), "Unreachable step")


def validate(fields, values, outer):
    require(isinstance(values, dict) and set(values) == {f[0] for f in fields}, "Wrong evidence fields")
    scope = dict(outer)
    for name, kind, *indices in fields:
        value = values[name]
        require(isinstance(value, dict) and isinstance(value.get("id"), str) and value["id"]
                and value.get("type") == kind and value.get("indices") == [scope[i]["id"] for i in indices],
                f"Invalid evidence for {name}")
        scope[name] = value


class Run:
    def __init__(self, program, contracts, state):
        self.program, self.contracts, self.state = program, contracts, state

    @staticmethod
    def digest(program, contracts):
        names = {program["implements"]} | {step["call"] for step in program["steps"].values()}
        data = [program, {k:contracts[k] for k in names}]
        return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    @classmethod
    def restore(cls, program, contracts, state):
        require(state["digest"] == cls.digest(program, contracts), "Definition changed")
        return cls(program, contracts, state)

    @classmethod
    def start(cls, program, contracts, run_id, inputs, providers):
        check(program, contracts)
        validate(contracts[program["implements"]]["inputs"], inputs, {})
        for a, b in program.get("distinct", []):
            require(inputs[a]["id"] != inputs[b]["id"], "Separate sessions required")
        named = {s["provider"] for s in program["steps"].values() if "provider" in s}
        require(named <= providers.keys(), "Missing provider")
        return cls(program, contracts, {"definition":program["implements"], "digest":cls.digest(program, contracts), "run":run_id,
                   "pc":program["entry"], "generation":0, "phase":"ready", "env":dict(inputs),
                   "providers":dict(providers)})

    def dispatch(self, authorized):
        s = self.state
        if s["phase"] != "ready":
            return None
        step = self.program["steps"][s["pc"]]
        provider = (s["providers"][step["provider"]] if "provider" in step
                    else s["env"][step["provider_input"]]["id"])
        args = {name:s["env"][ref] for name,ref in step["args"].items()}
        require(authorized(provider, step["call"], args), "Grant required")
        s["generation"] += 1
        s["pending"] = {"id":f'{s["run"]}/{s["generation"]}', "provider":provider,
                        "capability":step["call"], "args":args}
        s["phase"] = "waiting"
        return s["pending"]

    def accept(self, provider, invocation, tag, values):
        s = self.state
        pending = s.get("pending")
        if s["phase"] != "waiting" or (provider, invocation) != (pending["provider"], pending["id"]):
            return False
        step = self.program["steps"][s["pc"]]
        if tag not in step["on"]:
            return False
        validate(self.contracts[step["call"]]["outcomes"][tag], values, pending["args"])
        branch = step["on"][tag]
        for name, ref in branch.get("bind", {}).items():
            s["env"][ref] = values[name]
        del s["pending"]
        if "return" in branch:
            result = {k:s["env"][v] for k,v in branch["values"].items()}
            validate(self.contracts[self.program["implements"]]["outcomes"][branch["return"]], result, s["env"])
            s.update(phase="finished", result={"tag":branch["return"], "values":result})
        else:
            s.update(pc=branch["next"], phase="ready")
        return True

    def cancel(self):
        s = self.state
        if s["phase"] == "ready":
            s["phase"] = "cancelled"
        elif s["phase"] == "waiting":
            s["phase"] = "stopping"
            return s["pending"]

    def stopped(self, provider, invocation):
        s = self.state
        if s["phase"] == "stopping" and (provider, invocation) == (s["pending"]["provider"], s["pending"]["id"]):
            del s["pending"]
            s["phase"] = "cancelled"
            return True
        return False
