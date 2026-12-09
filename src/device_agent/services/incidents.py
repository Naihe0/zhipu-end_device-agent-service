"""事件（incident）：把一段时间内属于同一情况的触发归并起来。

事件 ID 同时作为自动任务的 A2A contextId，因此同一事件里后续的自动任务能从任务表看到
之前做过什么（见 memory.py）。超过 `incident_quiet_minutes` 没有新触发的事件自动关闭。

一个事件可以涉及多台设备（incident_devices）：触发它的设备，以及调查中确认相关、
被纳入事件的设备。成员设备之后的触发都归入同一个事件。
"""

import uuid
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from device_agent.database import utcnow
from device_agent.models import Incident, IncidentDevice

OPEN, CLOSED = "open", "closed"
ORIGIN, LINKED = "origin", "linked"


class IncidentNotFoundError(LookupError):
    pass


class IncidentClosedError(ValueError):
    pass


def _member_of(device_id: str):
    return select(IncidentDevice.incident_id).where(IncidentDevice.device_id == device_id)


class IncidentService:
    def __init__(self, sessions: async_sessionmaker, quiet_minutes: float) -> None:
        self._sessions = sessions
        self._quiet = timedelta(minutes=quiet_minutes)

    def is_active(self, incident: Incident, now: datetime | None = None) -> bool:
        now = now or utcnow()
        return incident.status == OPEN and incident.last_triggered_at > now - self._quiet

    @staticmethod
    def _latest_open_for(device_id: str):
        return (
            select(Incident)
            .where(Incident.status == OPEN, Incident.incident_id.in_(_member_of(device_id)))
            .order_by(Incident.last_triggered_at.desc())
            .limit(1)
        )

    async def current(self, device_id: str, now: datetime | None = None) -> Incident | None:
        """设备当前所在的进行中事件（已打开且未进入静默期）；属于多个时取最近触发的。"""
        now = now or utcnow()
        async with self._sessions() as session:
            incident = await session.scalar(self._latest_open_for(device_id))
        return incident if incident is not None and self.is_active(incident, now) else None

    async def active(self, now: datetime | None = None) -> list[tuple[Incident, list[IncidentDevice]]]:
        """所有进行中的事件及其成员设备。"""
        now = now or utcnow()
        async with self._sessions() as session:
            incidents = (
                await session.scalars(
                    select(Incident)
                    .where(Incident.status == OPEN, Incident.last_triggered_at > now - self._quiet)
                    .order_by(Incident.last_triggered_at.desc())
                )
            ).all()
            if not incidents:
                return []
            members = (
                await session.scalars(
                    select(IncidentDevice)
                    .where(IncidentDevice.incident_id.in_([i.incident_id for i in incidents]))
                    .order_by(IncidentDevice.added_at)
                )
            ).all()
        by_incident: dict[str, list[IncidentDevice]] = {}
        for member in members:
            by_incident.setdefault(member.incident_id, []).append(member)
        return [(i, by_incident.get(i.incident_id, [])) for i in incidents]

    async def trigger(
        self, device_id: str, title: str, now: datetime | None = None, *, join: str | None = None
    ) -> Incident:
        """记录一次触发。

        join 指定了进行中的事件时（例如判断为与另一台设备的事件是同一情况）归入该事件并把设备纳入；
        否则归入设备所在的进行中事件，没有则关闭过期事件并开启新事件。
        """
        now = now or utcnow()
        async with self._sessions() as session, session.begin():
            incident = await session.get(Incident, join) if join else None
            if incident is not None and self.is_active(incident, now):
                await self._add_member(
                    session, incident.incident_id, device_id, LINKED, "判断为同一情况", now
                )
            else:
                incident = await session.scalar(self._latest_open_for(device_id))
                if incident is not None and not self.is_active(incident, now):
                    incident.status, incident.closed_at = CLOSED, now
                    incident = None
            if incident is None:
                incident = Incident(
                    # 事件 ID 同时是 A2A contextId；a2a-sdk 的 tasks.context_id 列为 VARCHAR(36)，用标准 UUID
                    incident_id=str(uuid.uuid4()),
                    device_id=device_id,
                    status=OPEN,
                    title=title[:200],
                    trigger_count=0,
                    opened_at=now,
                    last_triggered_at=now,
                )
                session.add(incident)
                await self._add_member(session, incident.incident_id, device_id, ORIGIN, "", now)
            incident.trigger_count += 1
            incident.last_triggered_at = now
        return incident

    @staticmethod
    async def _add_member(
        session, incident_id: str, device_id: str, role: str, reason: str, now: datetime
    ) -> tuple[IncidentDevice, bool]:
        member = await session.get(IncidentDevice, (incident_id, device_id))
        if member is not None:
            return member, False
        member = IncidentDevice(
            incident_id=incident_id, device_id=device_id, role=role, reason=reason[:500], added_at=now
        )
        session.add(member)
        return member, True

    async def add_device(
        self, incident_id: str, device_id: str, reason: str, now: datetime | None = None
    ) -> tuple[IncidentDevice, bool]:
        """把设备纳入进行中的事件。返回 (成员记录, 是否新加入)。"""
        now = now or utcnow()
        async with self._sessions() as session, session.begin():
            incident = await session.get(Incident, incident_id)
            if incident is None:
                raise IncidentNotFoundError(incident_id)
            if incident.status != OPEN:
                raise IncidentClosedError(f"事件 {incident_id} 已关闭")
            return await self._add_member(session, incident_id, device_id, LINKED, reason, now)

    async def devices_of(self, incident_id: str) -> list[IncidentDevice]:
        async with self._sessions() as session:
            return list(
                (
                    await session.scalars(
                        select(IncidentDevice)
                        .where(IncidentDevice.incident_id == incident_id)
                        .order_by(IncidentDevice.added_at)
                    )
                ).all()
            )

    async def close_stale(self, now: datetime | None = None) -> int:
        now = now or utcnow()
        async with self._sessions() as session, session.begin():
            result = await session.execute(
                update(Incident)
                .where(Incident.status == OPEN, Incident.last_triggered_at <= now - self._quiet)
                .values(status=CLOSED, closed_at=now)
            )
        return result.rowcount or 0

    async def get(self, incident_id: str) -> Incident:
        async with self._sessions() as session:
            incident = await session.get(Incident, incident_id)
        if incident is None:
            raise IncidentNotFoundError(incident_id)
        return incident

    async def list_incidents(
        self, *, status: str | None = None, device_id: str | None = None, limit: int = 50
    ) -> list[Incident]:
        stmt = select(Incident).order_by(Incident.last_triggered_at.desc()).limit(limit)
        if status:
            stmt = stmt.where(Incident.status == status)
        if device_id:
            stmt = stmt.where(Incident.incident_id.in_(_member_of(device_id)))
        async with self._sessions() as session:
            return list((await session.scalars(stmt)).all())

    async def close(self, incident_id: str) -> Incident:
        async with self._sessions() as session, session.begin():
            incident = await session.get(Incident, incident_id)
            if incident is None:
                raise IncidentNotFoundError(incident_id)
            if incident.status == OPEN:
                incident.status, incident.closed_at = CLOSED, utcnow()
        return incident
