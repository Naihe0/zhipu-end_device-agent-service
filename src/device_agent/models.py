"""ORM 模型。A2A 任务本身由 a2a-sdk 的 DatabaseTaskStore 存在同一个库的 `tasks` 表中。"""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, Boolean, Float, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from device_agent.database import Base, UTCDateTime, utcnow


class ToolPolicyAction(StrEnum):
    """自动任务（由设备数据触发）调用某个设备工具时的处理方式。"""

    ALLOW = "allow"  # 直接执行
    CONFIRM = "confirm"  # 提交人工审批，批准后再执行
    DENY = "deny"  # 拒绝（对所有来源生效）


class DeviceType(StrEnum):
    IOT_SENSOR = "iot_sensor"
    SMART_CAMERA = "smart_camera"
    SMART_SPEAKER = "smart_speaker"
    MOBILE_APP = "mobile_app"
    DESKTOP_APP = "desktop_app"
    INDUSTRIAL_PLC = "industrial_plc"
    PRINTER = "printer"
    DISPLAY = "display"
    ROBOT = "robot"
    OTHER = "other"


class Device(Base):
    """终端设备。每个设备暴露一个 MCP Server（Streamable HTTP），其工具即设备能力。"""

    __tablename__ = "devices"

    device_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    device_type: Mapped[str] = mapped_column(String(50), default=DeviceType.OTHER)
    description: Mapped[str] = mapped_column(Text, default="")
    mcp_url: Mapped[str] = mapped_column(String(500))
    location: Mapped[str | None] = mapped_column(String(200))
    system_prompt: Mapped[str | None] = mapped_column(Text, doc="设备特定的意图识别提示词")
    supported_data_types: Mapped[list[str]] = mapped_column(JSON, default=list)
    hardware_info: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    tools: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, default=list, doc="MCP tools/list 结果缓存：[{name, description, input_schema, annotations}]"
    )
    tool_policies: Mapped[dict[str, str]] = mapped_column(
        JSON, default=dict, doc="按工具名覆盖默认策略：{tool_name: allow | confirm | deny}"
    )
    is_online: Mapped[bool] = mapped_column(Boolean, default=True)
    last_seen: Mapped[datetime | None] = mapped_column(UTCDateTime)
    tools_refreshed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class RemoteAgent(Base):
    """通过 Agent Card URL 注册的外部 A2A Agent，可被编排器委派任务。"""

    __tablename__ = "remote_agents"

    agent_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    card_url: Mapped[str] = mapped_column(String(500), unique=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    card: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, doc="最近一次获取的 Agent Card")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    available: Mapped[bool] = mapped_column(Boolean, default=False)
    last_error: Mapped[str | None] = mapped_column(Text)
    refreshed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class IntentLog(Base):
    """多模态意图识别记录：一次对某设备新数据的分析。"""

    __tablename__ = "intent_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    device_id: Mapped[str] = mapped_column(String(100), index=True)
    event_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    data_summary: Mapped[str] = mapped_column(Text, default="")
    intent_detected: Mapped[bool] = mapped_column(Boolean, default=False)
    intent_type: Mapped[str] = mapped_column(String(100), default="")
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    reasoning: Mapped[str] = mapped_column(Text, default="")
    action_required: Mapped[bool] = mapped_column(Boolean, default=False)
    investigate: Mapped[bool] = mapped_column(
        Boolean, default=False, doc="需要先查看其他设备再决定是否处理（派发调查任务）"
    )
    instruction: Mapped[str] = mapped_column(Text, default="")
    priority: Mapped[str] = mapped_column(String(20), default="low")
    task_id: Mapped[str | None] = mapped_column(String(100))
    category: Mapped[str] = mapped_column(String(30), default="other")
    incident_id: Mapped[str | None] = mapped_column(String(100), index=True)
    task_state: Mapped[str | None] = mapped_column(String(50), doc="自动任务状态；suppressed 表示被冷却合并")
    result_text: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)


class Incident(Base):
    """事件：一段时间内的相关触发归并到同一个事件，事件 ID 即自动任务的 A2A contextId。

    事件可以涉及多台设备（见 IncidentDevice），device_id 是最初触发它的设备。
    """

    __tablename__ = "incidents"

    incident_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    device_id: Mapped[str] = mapped_column(String(100), index=True, doc="最初触发事件的设备")
    status: Mapped[str] = mapped_column(String(20), default="open", index=True)
    title: Mapped[str] = mapped_column(String(200), default="")
    trigger_count: Mapped[int] = mapped_column(Integer, default=0)
    opened_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_triggered_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class IncidentDevice(Base):
    """事件涉及的设备：触发事件的设备（origin），以及确认属于同一情况、被纳入事件的设备（linked）。

    被纳入的设备之后的触发也归入这个事件。
    """

    __tablename__ = "incident_devices"

    incident_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    device_id: Mapped[str] = mapped_column(String(100), primary_key=True, index=True)
    role: Mapped[str] = mapped_column(String(20), default="origin")
    reason: Mapped[str] = mapped_column(Text, default="")
    added_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class DeviceLinkObservation(Base):
    """设备关联的一条证据，用来学习"哪些设备的数据应该一起看"。

    - consulted：处理 source 的触发时查看了 target（单向：反映"看到 A 会去看 B"）
    - linked：确认二者属于同一情况（双向记录）
    - co_triggered：二者在短时间内先后触发了处理（双向记录）
    同一事件中同一种证据只记一次。
    """

    __tablename__ = "device_link_observations"
    __table_args__ = (
        UniqueConstraint(
            "incident_id", "source_device_id", "target_device_id", "kind", name="uq_device_link_observation"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    incident_id: Mapped[str] = mapped_column(String(100))
    source_device_id: Mapped[str] = mapped_column(String(100), index=True)
    target_device_id: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)


class Approval(Base):
    """自动任务中需要人工确认的设备工具调用。批准后按原参数执行，不再经过模型。"""

    __tablename__ = "approvals"

    approval_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    device_id: Mapped[str] = mapped_column(String(100))
    tool_name: Mapped[str] = mapped_column(String(200))
    arguments: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    reason: Mapped[str] = mapped_column(Text, default="")
    task_id: Mapped[str | None] = mapped_column(String(100))
    context_id: Mapped[str | None] = mapped_column(String(100), index=True)
    decision_note: Mapped[str | None] = mapped_column(Text)
    result: Mapped[Any] = mapped_column(JSON, nullable=True)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
