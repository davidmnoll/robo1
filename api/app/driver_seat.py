"""Session-owned controls for a rover. Media subscriptions have a separate lifetime."""
import asyncio
import hashlib
from pathlib import Path
import json
import secrets
from dataclasses import dataclass
from weakref import WeakSet

from app.composition import Run


# The robot preset pins this immutable bundle, including for existing stations.
DRIVE = json.loads((Path(__file__).with_name("workflows") / "drive_v2.json").read_text())
DRIVE["digest"] = hashlib.sha256(json.dumps(DRIVE, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
CONTROL_ROLES = {command: role for role, binding in DRIVE["controls"].items() for command in binding["commands"]}


@dataclass
class Attachment:
    account: object
    visit: str
    channel: object
    allowed: tuple | set
    device: str | None


@dataclass
class Occupant:
    account: object
    visit: str
    session: str | None
    resume: str
    grant: str | None
    timeout: asyncio.TimerHandle | None = None


class RobotControls:
    stations = WeakSet()
    roles = tuple(field[0] for field in DRIVE["contracts"][DRIVE["entry"]]["outcomes"]["held"])

    def __init__(self, rover, stop_driver):
        self.rover = rover
        self.stop_driver = stop_driver
        self.sessions = {}
        self.occupants = {}
        self.stations.add(self)

    def attach(self, session, account, visit, channel, allowed=None, device=None):
        if session in self.sessions:
            return False
        self.sessions[session] = Attachment(account, visit, channel, self.roles if allowed is None else allowed, device)
        self.notify()
        return True

    def elsewhere(self, session, account):
        return sorted(f"{room.rover} · {role}" for room in self.stations
                      for role, occupant in room.occupants.items()
                      if occupant.account == account and occupant.session != session)

    def notify(self):
        for session, attachment in tuple(self.sessions.items()):
            channel, allowed = attachment.channel, attachment.allowed
            if channel is None or channel.readyState != "open":
                continue
            roles = {}
            for role in self.roles:
                occupant = self.occupants.get(role)
                info = {"available": occupant is None and role in allowed, "eligible": role in allowed}
                if occupant and occupant.session == session:
                    info.update(grant=occupant.grant, resume=occupant.resume)
                roles[role] = info
            channel.send(json.dumps({"type":"driver_state", "roles":roles, "workflow":DRIVE["digest"],
                                     "commands":CONTROL_ROLES, "session":session,
                                     "elsewhere":self.elsewhere(session, attachment.account)}))

    def changed(self):
        for room in list(self.stations):
            room.notify()

    def claim(self, session, role, *, resume=None, acknowledged=()):
        if session not in self.sessions or role not in self.roles:
            return False
        attachment = self.sessions[session]
        account, visit, allowed = attachment.account, attachment.visit, attachment.allowed
        if role not in allowed:
            return False
        occupant = self.occupants.get(role)
        if resume is not None:
            if not occupant or occupant.session is not None or (occupant.account, occupant.visit, occupant.resume) != (account, visit, resume):
                return False
            occupant.timeout.cancel()
            occupant.timeout = None
        elif occupant or list(acknowledged) != self.elsewhere(session, account):
            return False
        else:
            occupant = self.occupants[role] = Occupant(account, visit, None, secrets.token_urlsafe(32), None)
        occupant.session = session
        occupant.grant = secrets.token_urlsafe(24)
        self.changed()
        return True

    def claim_both(self, session, acknowledged):
        if session not in self.sessions:
            return False
        attachment = self.sessions[session]
        account, visit, allowed = attachment.account, attachment.visit, attachment.allowed
        if set(self.roles) != set(allowed) or self.elsewhere(session, account) != acknowledged:
            return False
        # This primitive acquires live connection grants synchronously. Publish
        # the pair only after the graph accepts the provider's indexed evidence.
        entry = DRIVE["entry"]
        inputs = {"rover": {"type": "Rover", "id": self.rover, "indices": []},
                  **{binding["session_input"]: {"type": "Session", "id": session, "indices": []}
                     for binding in DRIVE["controls"].values()}}
        run = Run.start(DRIVE["definitions"][entry], DRIVE["contracts"], secrets.token_urlsafe(16),
                        inputs, {"gateway": self.rover})
        def authorized(provider, capability, args):
            return provider == self.rover and capability == "ClaimControls@2" and args == inputs
        call = run.dispatch(authorized)
        if any(o.session != session for o in self.occupants.values()):
            run.accept(self.rover, call["id"], "busy", {})
            return False
        occupants = dict(self.occupants)
        evidence = {}
        for role, kind, *indices in DRIVE["contracts"][call["capability"]]["outcomes"]["held"]:
            if role not in occupants:
                occupants[role] = Occupant(account, visit, session, secrets.token_urlsafe(32), secrets.token_urlsafe(24))
            evidence[role] = {"type": kind, "id": occupants[role].grant,
                              "indices": [call["args"][name]["id"] for name in indices]}
        if not run.accept(self.rover, call["id"], "held", evidence) or run.state["result"]["tag"] != "held":
            return False
        self.occupants = occupants
        self.changed()
        return True

    def update_allowed(self, session, allowed):
        attachment = self.sessions.get(session)
        if not attachment or set(attachment.allowed) == allowed:
            return
        attachment.allowed = allowed
        for role in self.roles:
            if role not in allowed:
                self.release(session, role)
        self.notify()

    def permits(self, session, role, grant):
        occupant = self.occupants.get(role)
        return bool(occupant and occupant.session == session and occupant.grant and occupant.grant == grant)

    def permits_command(self, session, command, grant):
        role = CONTROL_ROLES.get(command) if isinstance(command, str) else None
        return role is not None and self.permits(session, role, grant)

    def release(self, session, role, reconnect=False):
        occupant = self.occupants.get(role)
        if not occupant or occupant.session != session:
            return
        occupant.session = occupant.grant = None
        if role == "driver":
            self.stop_driver(session)
        if reconnect:
            occupant.timeout = asyncio.get_running_loop().call_later(10, self.forget, role)
            self.changed()
        else:
            self.forget(role)

    def forget(self, role):
        self.occupants.pop(role, None)
        self.changed()

    def detach(self, session):
        self.sessions.pop(session, None)
        for role in self.roles:
            self.release(session, role, reconnect=True)
