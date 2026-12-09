"""一键端到端演示：注册模拟设备与外部 Agent，然后走一遍三种路由、设备自动触发与跨设备关联。

前置（分别在不同终端运行）:
  uv run python -m device_agent.demo.mock_device                          # :9001 模拟摄像头 MCP Server
  uv run python -m device_agent.demo.mock_device --kind sensor --port 9003  # :9003 环境传感器（可选）
  uv run python -m device_agent.demo.mock_agent                           # :9002 模拟天气 A2A Agent
  uv run device-agent                                                     # :8000 本服务
然后: uv run python -m device_agent.demo.walkthrough
"""

import argparse
import asyncio
import json

import httpx
from a2a.client import ClientConfig, create_client

from device_agent.demo.a2a_chat import ask

QUESTIONS = [
    "你好，简单介绍一下你能做什么",
    "帮我用办公室摄像头拍一张照片，然后告诉我现在办公室的温湿度",
    "我下午要去上海出差，那边天气怎么样？",
]


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--device-mcp", default="http://localhost:9001/mcp")
    parser.add_argument("--sensor-mcp", default="http://localhost:9003/mcp")
    parser.add_argument("--agent-card", default="http://localhost:9002/.well-known/agent-card.json")
    args = parser.parse_args()

    async with httpx.AsyncClient(base_url=args.url, timeout=180) as http:
        print("健康检查:", (await http.get("/health")).json()["checks"])

        device = await http.post(
            "/api/devices",
            json={
                "device_id": "camera_001",
                "name": "办公室摄像头",
                "device_type": "smart_camera",
                "mcp_url": args.device_mcp,
                "location": "办公室",
                "system_prompt": "关注温度异常（高于 35°C 视为异常）、画面中的安全隐患以及现场人员的语音指令",
            },
        )
        device.raise_for_status()
        print("设备已注册:", [t["name"] for t in device.json()["tools"]])

        agent = await http.post("/api/agents", json={"card_url": args.agent_card})
        if agent.status_code == 409:
            print("外部 Agent 已存在")
        else:
            agent.raise_for_status()
            print("外部 Agent 已注册:", agent.json()["agent_id"])

        print("\n===== 通过 A2A 协议对话（流式） =====")
        a2a_http = httpx.AsyncClient(timeout=180)
        async with await create_client(
            args.url, client_config=ClientConfig(httpx_client=a2a_http, streaming=True)
        ) as client:
            for question in QUESTIONS:
                print(f"\nYou> {question}")
                await ask(client, question, None)

        print("\n===== 设备数据 → 多模态意图识别 → 自动任务 =====")
        previous = (await http.get("/api/intents", params={"limit": 1})).json()
        last_id = previous[0]["id"] if previous else 0
        for event in (
            {"type": "sensor_data", "data": {"temperature": 46.3, "humidity": 28, "unit": "°C"}},
            {"type": "text", "text": "（语音转写）这里怎么这么热，帮我把灯打开看看现场情况"},
        ):
            (await http.post("/api/devices/camera_001/events", json=event)).raise_for_status()
        # 立即触发一次扫描；若后台监控已抢先处理，则等待其结果写入日志
        await http.post("/api/intents/scan", params={"wait_for_tasks": True})
        print_log(await wait_for_intent(http, "camera_001", last_id))

        await cross_device(http, args.sensor_mcp)


KEYS = (
    "category",
    "intent_type",
    "confidence",
    "investigate",
    "instruction",
    "task_state",
    "result_text",
    "error",
)


def print_log(log: dict | None) -> None:
    print(json.dumps({k: log[k] for k in KEYS}, ensure_ascii=False, indent=2) if log else "未产生识别记录")


async def cross_device(http: httpx.AsyncClient, sensor_mcp: str) -> None:
    print("\n===== 跨设备关联：摄像头听到焦糊味 → 结合同一房间的烟雾传感器 =====")
    sensor = await http.post(
        "/api/devices",
        json={
            "device_id": "sensor_001",
            "name": "办公室环境传感器",
            "device_type": "iot_sensor",
            "mcp_url": sensor_mcp,
            "location": "办公室",
            "system_prompt": "关注烟雾浓度（高于 50ppm 视为异常）与温度异常",
        },
    )
    if sensor.status_code != 201:
        print(
            f"环境传感器不可用（{sensor_mcp}），跳过。先运行: uv run python -m device_agent.demo.mock_device --kind sensor --port 9003"
        )
        return
    # 上一个情况已处理完毕：操作员关闭事件，新的情况会开启新事件（不受上一个事件的冷却影响）
    open_incidents = await http.get("/api/incidents", params={"status": "open", "device_id": "camera_001"})
    for incident in open_incidents.json():
        await http.post(f"/api/incidents/{incident['incident_id']}/close")
    previous = (await http.get("/api/intents", params={"limit": 1})).json()
    last_id = previous[0]["id"] if previous else 0
    # 传感器读数偏高但未超过它自己的阈值：单看它不需要处理
    event = {"type": "sensor_data", "data": {"smoke_ppm": 42, "temperature": 27}}
    (await http.post("/api/devices/sensor_001/events", json=event)).raise_for_status()
    await http.post("/api/intents/scan", params={"wait_for_tasks": True})
    print("传感器单独分析:")
    print_log(await wait_for_intent(http, "sensor_001", last_id))

    event = {"type": "text", "text": "（语音转写）这里好像有一股焦糊味，是不是哪里烧起来了？"}
    (await http.post("/api/devices/camera_001/events", json=event)).raise_for_status()
    await http.post("/api/intents/scan", params={"wait_for_tasks": True})
    log = await wait_for_intent(http, "camera_001", last_id)
    print("摄像头分析（已看到同一房间传感器的最近数据）:")
    print_log(log)
    if log and log["incident_id"]:
        detail = (await http.get(f"/api/incidents/{log['incident_id']}")).json()
        print("事件涉及的设备:", [(d["device_id"], d["role"], d["reason"]) for d in detail["devices"]])
    for r in (await http.get("/api/devices/camera_001/related")).json():
        print(f"camera_001 → {r['device_id']}: 相关度 {r['score']}，依据: {'；'.join(r['reasons'])}")


async def wait_for_intent(http: httpx.AsyncClient, device_id: str, after_id: int) -> dict | None:
    async with asyncio.timeout(150):
        while True:
            logs = [
                log
                for log in (await http.get("/api/intents", params={"device_id": device_id})).json()
                if log["id"] > after_id
            ]
            if logs:
                log = logs[-1]
                pending = (
                    log["intent_detected"]
                    and (log["action_required"] or log["investigate"])
                    and log["confidence"] >= 0.6
                    and not log["error"]
                )
                if not pending or log["task_state"]:
                    return log
            await asyncio.sleep(2)


if __name__ == "__main__":
    asyncio.run(main())
