"""Station text goals. A station assertion opens a separate confirmation ballot."""
from hashlib import sha256
from uuid import UUID

from sqlalchemy import select

from app.models import LanguageTask

CAPABILITY = "task/human_language"
TERMINAL = ("completed", "withdrawn", "declined")


def voter_id(principal, visit, session):
    return sha256(f"{principal}/{visit}/{session}".encode()).hexdigest()


def describe(task, voter=None):
    return {"id": task.id, "description": task.description, "phase": task.phase,
            "revision": task.revision, "required": len(task.voters), "approved": len(task.approvals),
            "my_vote": voter in task.approvals, "mine": voter == task.creator}


def transition(task, action, voter, revision):
    if task.revision != revision:
        raise ValueError("The task changed. Review its current state.")
    if task.phase in TERMINAL:
        raise ValueError("This task is closed.")
    if voter is not None and voter not in task.voters:
        raise ValueError("This session is outside the original vote.")
    if action == "withdraw" and (voter is None or voter == task.creator):
        task.phase = "withdrawn"
    elif action == "assert" and voter is None and task.phase == "assigned":
        task.phase, task.approvals = "confirming", []
    elif voter and task.phase in ("proposed", "confirming") and action == "reject":
        task.phase = "declined" if task.phase == "proposed" else "assigned"
        task.approvals = []
    elif voter and task.phase in ("proposed", "confirming") and action == "approve":
        if voter in task.approvals:
            return
        task.approvals = [*task.approvals, voter]
        if set(task.approvals) == set(task.voters):
            task.phase = "assigned" if task.phase == "proposed" else "completed"
    else:
        raise ValueError("This action is unavailable.")
    task.revision += 1


async def feed(db, lid):
    query = select(LanguageTask).where(LanguageTask.station_id == lid).order_by(LanguageTask.created.desc())
    active = list(await db.scalars(query.where(LanguageTask.phase.not_in(TERMINAL))))
    recent = list(await db.scalars(query.where(LanguageTask.phase.in_(TERMINAL)).limit(8)))
    return active + recent


async def exchange(db, rooms, lid, message, *, host=None, peer=None):
    # The registration lock also serializes host replacement and ballot broadcasts.
    async with rooms.registration(lid):
        current = rooms.hosts.get(lid)
        if not current or CAPABILITY not in rooms.host_seats[lid].capabilities or (host is not None and current is not host):
            return
        participants = [p for p in rooms.peers.values() if p.lid == lid and p.attached and
                        p.channel and p.channel.readyState == "open"]
        if peer is not None and peer not in participants:
            return
        voter = peer.voter if peer is not None else None
        action = message.get("action")
        error = None
        try:
            if action != "sync":
                try:
                    uid = str(UUID(message.get("id", "")))
                except (ValueError, AttributeError, TypeError):
                    raise ValueError("A task UUID is required.") from None
                task = await db.get(LanguageTask, uid)
                if action == "propose" and voter:
                    description = message.get("description")
                    if not isinstance(description, str) or not 0 < len(description.strip()) <= 500:
                        raise ValueError("Enter a task of up to 500 characters.")
                    if task:
                        if (task.station_id, task.creator, task.description) != (lid, voter, description.strip()):
                            raise ValueError("Task ID is unavailable.")
                    else:
                        existing = await feed(db, lid)
                        if sum(t.phase not in TERMINAL for t in existing) >= 32:
                            raise ValueError("Close an open task before proposing another.")
                        voters = sorted({p.voter for p in participants})
                        task = LanguageTask(id=uid, station_id=lid, creator=voter, description=description.strip(),
                                            phase="assigned" if len(voters)==1 else "proposed", revision=1,
                                            voters=voters, approvals=[voter])
                        db.add(task)
                else:
                    if not task or task.station_id != lid:
                        raise ValueError("Unknown station task.")
                    transition(task, action, voter, message.get("revision"))
                await db.commit()
        except ValueError as exc:
            error = str(exc)
        rows = await feed(db, lid)

        def frame(identity, reason=None):
            return {"type": CAPABILITY, "tasks":[describe(t, identity) for t in rows
                                                 if identity is None or identity in t.voters],
                    **({"error":reason} if reason else {})}

        if (action != "sync" and not error) or host is not None:
            try:
                await current.send_json(frame(None, error if host else None))
            except (RuntimeError, OSError):
                pass
        for member in participants:
            if member is peer or (action != "sync" and not error):
                rooms.send(member, frame(member.voter, error if member is peer else None))
