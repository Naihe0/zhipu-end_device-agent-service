"""跨设备关联：让模型像人一样，看到一台设备的情况时会想到去看另一台。

不写死"温度高就去看烟雾传感器"之类的规则，而是三件事配合：
1. 提示（related）：意图识别时按"同属当前事件 / 历史关联 / 同一位置 / 正在出事"给其他设备打分，
   把最相关的几台及其最近数据交给模型参考，是否相关由模型判断。
2. 观察（见 observation.py）：编排器有只读的观察工具，模型自己决定去看哪台设备；
   确认相关的设备纳入当前事件（link），之后它的触发也归入同一事件。
3. 学习：每次处理查看了哪些设备（consulted）、确认了哪些设备相关（linked）、
   哪些设备在短时间内先后触发（co_triggered），都记为证据，作为下一次提示的排序依据。
"""

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import distinct, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from device_agent.database import utcnow
from device_agent.models import Device, DeviceLinkObservation, Incident, IncidentDevice, IntentLog
from device_agent.services.devices import DeviceService
from device_agent.services.incidents import IncidentService

logger = logging.getLogger(__name__)

CONSULTED, LINKED, CO_TRIGGERED = "consulted", "linked", "co_triggered"
KINDS = (CONSULTED, LINKED, CO_TRIGGERED)
# 排序权重：确认相关 > 同时段触发 > 仅被查看过；同属当前事件的设备总是排在最前
WEIGHTS = {LINKED: 2.0, CO_TRIGGERED: 1.0, CONSULTED: 0.5}
SAME_INCIDENT_BONUS = 5.0
SAME_LOCATION_BONUS = 1.0
ACTIVE_INCIDENT_BONUS = 0.5


@dataclass(slots=True)
class RelatedDevice:
    device: Device
    score: float
    same_location: bool = False
    in_current_incident: bool = False
    evidence: dict[str, int] = field(default_factory=dict)
    incidents_considered: int = 0
    active_incident: Incident | None = None

    def reasons(self, now: datetime | None = None) -> list[str]:
        now = now or utcnow()
        reasons = []
        if self.in_current_incident:
            reasons.append("同属当前事件")
        if self.same_location:
            reasons.append(f"同一位置（{self.device.location}）")
        if any(self.evidence.values()):
            parts = [
                f"{label} {self.evidence[kind]} 次"
                for kind, label in (
                    (CONSULTED, "处理时查看过它"),
                    (LINKED, "确认相关"),
                    (CO_TRIGGERED, "同时段触发"),
                )
                if self.evidence.get(kind)
            ]
            reasons.append(f"历史上该设备参与的 {self.incidents_considered} 个事件中：" + "，".join(parts))
        if self.active_incident is not None and not self.in_current_incident:
            minutes = max(0, int((now - self.active_incident.last_triggered_at).total_seconds() // 60))
            reasons.append(
                f"有进行中的事件 {self.active_incident.incident_id}"
                f"（{self.active_incident.title}，{minutes} 分钟前触发）"
            )
        return reasons

    def describe(self, now: datetime | None = None) -> str:
        d = self.device
        status = "在线" if d.is_online else "离线"
        head = f"{d.name}（id={d.device_id}，类型={d.device_type}，位置={d.location or '未知'}，{status}）"
        return f"{head}：{'；'.join(self.reasons(now))}"


class CorrelationService:
    def __init__(
        self,
        sessions: async_sessionmaker,
        devices: DeviceService,
        incidents: IncidentService,
        *,
        max_related: int,
        window_days: float,
        co_trigger_minutes: float,
    ) -> None:
        self._sessions = sessions
        self._devices = devices
        self._incidents = incidents
        self._max_related = max_related
        self._window = timedelta(days=window_days)
        self._co_window = timedelta(minutes=co_trigger_minutes)

    # ---------- 提示：哪些设备可能相关 ----------

    async def related(
        self, device: Device, now: datetime | None = None, *, limit: int | None = None
    ) -> list[RelatedDevice]:
        """按相关度排序的其他设备（只返回有任何关联依据的设备）。"""
        now = now or utcnow()
        others = [d for d in await self._devices.list_devices() if d.device_id != device.device_id]
        if not others:
            return []
        since = now - self._window
        async with self._sessions() as session:
            rows = await session.execute(
                select(
                    DeviceLinkObservation.target_device_id,
                    DeviceLinkObservation.kind,
                    func.count(distinct(DeviceLinkObservation.incident_id)),
                )
                .where(
                    DeviceLinkObservation.source_device_id == device.device_id,
                    DeviceLinkObservation.created_at >= since,
                )
                .group_by(DeviceLinkObservation.target_device_id, DeviceLinkObservation.kind)
            )
            considered = await session.scalar(
                select(func.count(distinct(IncidentDevice.incident_id))).where(
                    IncidentDevice.device_id == device.device_id, IncidentDevice.added_at >= since
                )
            )
        evidence: dict[str, dict[str, int]] = defaultdict(dict)
        for target, kind, count in rows:
            evidence[target][kind] = count

        active = await self._incidents.active(now)
        current = next(
            (i for i, members in active if any(m.device_id == device.device_id for m in members)), None
        )
        current_members = {
            m.device_id
            for i, members in active
            if current and i.incident_id == current.incident_id
            for m in members
        }
        active_of: dict[str, Incident] = {}
        for incident, members in active:  # 已按最近触发排序：每台设备取其最近的进行中事件
            for member in members:
                active_of.setdefault(member.device_id, incident)

        ranked = []
        for other in others:
            stats = evidence.get(other.device_id, {})
            same_location = bool(
                device.location and other.location and device.location.strip() == other.location.strip()
            )
            in_current = other.device_id in current_members
            score = sum(WEIGHTS[k] * n for k, n in stats.items() if k in WEIGHTS)
            score += SAME_INCIDENT_BONUS if in_current else 0.0
            score += SAME_LOCATION_BONUS if same_location else 0.0
            score += ACTIVE_INCIDENT_BONUS if other.device_id in active_of and not in_current else 0.0
            if score <= 0:
                continue
            ranked.append(
                RelatedDevice(
                    device=other,
                    score=round(score, 2),
                    same_location=same_location,
                    in_current_incident=in_current,
                    evidence={k: stats.get(k, 0) for k in KINDS},
                    incidents_considered=considered or 0,
                    active_incident=active_of.get(other.device_id),
                )
            )
        ranked.sort(key=lambda r: (-r.score, r.device.name))
        return ranked[: self._max_related if limit is None else limit]

    # ---------- 学习：记录关联证据 ----------

    async def record(
        self,
        incident_id: str,
        source_device_id: str,
        targets: set[str] | list[str],
        kind: str,
        *,
        symmetric: bool = False,
        now: datetime | None = None,
    ) -> int:
        """记录关联证据；同一事件中同一对设备的同一种证据只记一次。返回新增条数。"""
        now = now or utcnow()
        pairs = {(source_device_id, t) for t in targets if t and t != source_device_id}
        if symmetric:
            pairs |= {(t, s) for s, t in pairs}
        if not pairs:
            return 0
        async with self._sessions() as session:
            existing = set(
                (
                    await session.execute(
                        select(
                            DeviceLinkObservation.source_device_id, DeviceLinkObservation.target_device_id
                        ).where(
                            DeviceLinkObservation.incident_id == incident_id,
                            DeviceLinkObservation.kind == kind,
                        )
                    )
                ).all()
            )
            fresh = sorted(pairs - {tuple(p) for p in existing})
            session.add_all(
                DeviceLinkObservation(
                    incident_id=incident_id, source_device_id=s, target_device_id=t, kind=kind, created_at=now
                )
                for s, t in fresh
            )
            try:
                await session.commit()
            except IntegrityError:  # 并发写入了同一条证据
                await session.rollback()
                return 0
        return len(fresh)

    async def link(
        self, incident_id: str, device_id: str, reason: str, now: datetime | None = None
    ) -> tuple[list[IncidentDevice], bool]:
        """把设备纳入事件，并记录它与事件中其他设备"确认相关"。返回 (事件成员, 是否新加入)。"""
        await self._devices.get(device_id)  # 设备必须存在
        _, added = await self._incidents.add_device(incident_id, device_id, reason, now)
        members = await self._incidents.devices_of(incident_id)
        await self.record(
            incident_id, device_id, {m.device_id for m in members}, LINKED, symmetric=True, now=now
        )
        if added:
            logger.info("设备 %s 已纳入事件 %s：%s", device_id, incident_id, reason)
        return members, added

    async def record_co_triggers(self, incident_id: str, device_id: str, now: datetime | None = None) -> int:
        """该设备触发处理时，最近一段时间内也触发过处理的其他设备记为"同时段触发"。"""
        now = now or utcnow()
        async with self._sessions() as session:
            others = set(
                (
                    await session.scalars(
                        select(IntentLog.device_id)
                        .distinct()
                        .where(
                            IntentLog.device_id != device_id,
                            IntentLog.incident_id.is_not(None),
                            IntentLog.created_at >= now - self._co_window,
                        )
                    )
                ).all()
            )
        return await self.record(incident_id, device_id, others, CO_TRIGGERED, symmetric=True, now=now)
