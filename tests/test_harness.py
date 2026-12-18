# -*- coding: utf-8 -*-
"""插件层集成测试：用假 AstrBot + mock 服务商跑通命令、关键词触发与 llm_tool。

直接 python tests/test_harness.py 运行，不需要真实 AstrBot / 网络 / API Key。
"""

import asyncio
import base64
import importlib.util
import os
import re
import sys
import tempfile
import time
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

# 每个测试进程用独立数据目录
os.environ.setdefault("FAKE_IMGGEN_DATA", tempfile.mkdtemp(prefix="imggen_harness_"))

sys.path.insert(0, HERE)
import fake_boot  # noqa: F401,E402
from astrbot.api import AstrBotConfig, REGISTERED_TOOLS  # noqa: E402
from astrbot.api.event import AstrMessageEvent  # noqa: E402
from astrbot.api.message_components import Image as FakeImage, Plain as FakePlain  # noqa: E402
from astrbot.api.star import Context  # noqa: E402
from core.providers.mock import render_placeholder  # noqa: E402
from core.store import ImageStore  # noqa: E402
from astrbot.api.web import request as fake_web_request  # noqa: E402

REF_PNG = render_placeholder(32, 32, "reference")

passed = 0


def check(cond, msg):
    global passed
    assert cond, "FAIL: " + msg
    passed += 1
    print("  ok -", msg)


def load_plugin():
    spec = importlib.util.spec_from_file_location(
        "imggen_main", os.path.join(ROOT, "main.py")
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses 需要能从 sys.modules 找到模块
    spec.loader.exec_module(module)
    return module


MOD = load_plugin()
ImageGenPlugin = MOD.ImageGenPlugin
_CREATED = []


def make_plugin(**overrides):
    # 每个插件实例使用干净的额度状态，避免持久化文件影响其它用例
    try:
        data_root = Path(os.environ["FAKE_IMGGEN_DATA"]) / "astrbot_plugin_imggen"
        (data_root / "usage.json").unlink()
        (data_root / "providers.json").unlink()
    except (KeyError, FileNotFoundError, OSError):
        pass
    config = {
        "provider": "mock",
        "api_key": "",
        "model": "",
        "auto_trigger": True,
        "cooldown_seconds": 0,
        "daily_limit": 0,
        "show_progress": False,
        "default_images": 1,
    }
    config.update(overrides)
    plugin = ImageGenPlugin(Context(), AstrBotConfig(config))
    _CREATED.append(plugin)
    return plugin


async def drive(handler, event):
    outs = []
    async for item in handler(event):
        outs.append(item)
    return outs


async def drive_like_astrbot(handler, event):
    """模拟 AstrBot 调度器：事件已停止时，后续 yield 不再进入发送阶段。"""
    outs = []
    agen = handler(event)
    async for item in agen:
        if event.is_stopped():
            break
        outs.append(item)
    if hasattr(agen, "aclose"):
        await agen.aclose()
    return outs


async def drain_bg(plugin):
    """等待工具后台 worker 处理完所有排队任务。"""
    queue = getattr(plugin, "_tool_queue", None)
    if queue is not None:
        await asyncio.wait_for(queue.join(), timeout=20)


def chain_paths(event):
    paths = []
    for chain in event.chains:
        for comp in chain:
            if isinstance(comp, FakeImage):
                paths.append(comp.path or comp.file)
    return paths


def chain_texts(event):
    texts = []
    for chain in event.chains:
        for comp in chain:
            if isinstance(comp, FakePlain):
                texts.append(comp.text)
    return texts


async def main():
    print("== 插件注册 ==")
    check("generate_image" in REGISTERED_TOOLS, "llm_tool generate_image 已注册")
    check("list_image_styles" in REGISTERED_TOOLS, "llm_tool list_image_styles 已注册")

    plugin = make_plugin()

    print("== /画 基础出图 ==")
    event = AstrMessageEvent("画 一只戴墨镜的橘猫")
    await drive(plugin.draw_cmd, event)
    paths = chain_paths(event)
    check(len(paths) == 1, "返回 1 张图片")
    check(Path(paths[0]).exists(), "图片文件已落盘")
    check(Path(paths[0]).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n", "落盘文件是合法 PNG")
    check(any("绘制完成" in text for text in chain_texts(event)), "回复带完成说明")
    history_items = await asyncio.to_thread(plugin._list_recent_images, 5)
    check(
        bool(history_items)
        and history_items[0]["has_meta"]
        and history_items[0]["prompt"] == "一只戴墨镜的橘猫",
        "历史记录保存生成参数",
    )

    print("== 指定风格 ==")
    event = AstrMessageEvent("画 国风水墨 山间小筑")
    await drive(plugin.draw_cmd, event)
    check(
        any("国风水墨" in text for text in chain_texts(event)), "按名称指定国风水墨风格"
    )

    event = AstrMessageEvent("画 二次元 猫耳少女")
    await drive(plugin.draw_cmd, event)
    check(any("二次元" in text for text in chain_texts(event)), "按名称指定二次元风格")

    event = AstrMessageEvent("画 pixel 机器人")
    await drive(plugin.draw_cmd, event)
    check(any("像素风" in text for text in chain_texts(event)), "按 id 指定像素风")

    print("== 参数与比例 ==")
    event = AstrMessageEvent("画 赛博朋克 雨夜街景 --比例 16:9 --n 2")
    await drive(plugin.draw_cmd, event)
    paths = chain_paths(event)
    check(len(paths) == 2, "--n 2 生效")
    check(any("1024x576" in text for text in chain_texts(event)), "--比例 16:9 生效")

    event = AstrMessageEvent("画 写实摄影 猫 --n 99")
    await drive(plugin.draw_cmd, event)
    check(len(chain_paths(event)) == 4, "--n 受 max_images=4 约束")

    print("== 帮助与错误输入 ==")
    event = AstrMessageEvent("画")
    await drive(plugin.draw_cmd, event)
    check(event.texts and "生图用法" in event.texts[-1], "空参数返回用法")

    event = AstrMessageEvent("画 帮助")
    await drive(plugin.draw_cmd, event)
    check(any("也可以在聊天里" in text for text in event.texts), "帮助文案")

    event = AstrMessageEvent("画 未知风格 一只猫")
    await drive(plugin.draw_cmd, event)
    check(len(chain_paths(event)) == 1, "未知风格回退默认并照常出图")

    print("== 风格命令 ==")
    event = AstrMessageEvent("画风")
    await drive(plugin.styles_cmd, event)
    check(event.texts and "可用风格" in event.texts[-1], "/画风 列出风格")
    check(
        "国风水墨" in event.texts[-1] and "二次元" in event.texts[-1],
        "列表包含中英文名",
    )

    event = AstrMessageEvent("画风 详情 国风水墨")
    await drive(plugin.styles_cmd, event)
    check(
        "风格前缀" in event.texts[-1] and "guofeng" in event.texts[-1],
        "/画风 详情 展示模板",
    )

    print("== 状态 ==")
    event = AstrMessageEvent("画状态")
    await drive(plugin.status_cmd, event)
    status = event.texts[-1]
    check("服务商" in status and "风格数" in status, "状态包含服务商与风格数")
    check("本地图片" in status, "状态包含本地存储")

    print("== 关键词自动触发 ==")
    event = AstrMessageEvent("画一张 小房子", group_id="g1")
    await drive(plugin.auto_trigger, event)
    check(event.call_llm is True, "触发后禁止默认 LLM 请求")
    check(not event.stopped, "触发后不能停止事件，否则调度器会丢弃结果")
    check(len(chain_paths(event)) == 1, "关键词触发出图")

    # 回归：show_progress=True 时第一个 yield 发生在服务商请求之前。
    # 旧实现先 stop_event()，调度器会在第一个 yield 处丢掉整个事件链，
    # 生成器被挂起，服务商根本收不到请求。
    print("== 关键词触发在真实调度语义下不被吞掉 ==")
    progress_plugin = make_plugin(show_progress=True)
    event = AstrMessageEvent("画一张 小房子", group_id="g1")
    outs = await drive_like_astrbot(progress_plugin.auto_trigger, event)
    check(not event.stopped, "关键词触发不会提前停止事件")
    check(event.call_llm is True, "关键词触发只禁止默认 LLM，不阻断发送链路")
    check(len(outs) >= 1, "进度与结果能通过调度器")
    check(len(chain_paths(event)) == 1, "调度语义下仍能拿到图片")

    event = AstrMessageEvent("帮我画 一只柴犬", group_id="g1")
    await drive(plugin.auto_trigger, event)
    check(len(chain_paths(event)) == 1, "“帮我画”前缀触发")

    event = AstrMessageEvent("/画 一只猫")
    await drive(plugin.auto_trigger, event)
    check(not event.stopped and not event.results, "斜杠命令不重复触发")

    event = AstrMessageEvent("今天天气不错")
    await drive(plugin.auto_trigger, event)
    check(not event.results, "普通聊天不触发")

    print("== 关键词触发后的提示词剥离 ==")
    event = AstrMessageEvent("画一张 戴帽子的猫", group_id="g1")
    await drive(plugin.auto_trigger, event)
    check(len(chain_paths(event)) == 1, "触发后剩余描述可正常出图")

    print("== llm_tool ==")
    tool_event = AstrMessageEvent("帮我画一只赛博朋克猫")
    reply = await REGISTERED_TOOLS["generate_image"](
        plugin, tool_event, prompt="赛博朋克风格的猫", style="anime"
    )
    check("已开始生成" in reply, "generate_image 立即返回已开始生成")
    check(len(tool_event.results) == 0, "工具不通过事件回包，而是主动发送")
    await drain_bg(plugin)
    check(len(plugin.context.sent) == 1, "后台完成后 context.send_message 主动发图")
    sent_chain = plugin.context.sent[0][1]
    check(any(isinstance(c, FakeImage) for c in sent_chain), "主动发送的消息包含图片")

    listed = await REGISTERED_TOOLS["list_image_styles"](plugin, AstrMessageEvent(""))
    check("二次元" in listed and "anime" in listed, "list_image_styles 返回风格与 id")

    print("== llm_tool 参数容错 ==")
    sent_before = len(plugin.context.sent)
    tool_event = AstrMessageEvent("画一张赛博朋克猫")
    reply = await REGISTERED_TOOLS["generate_image"](
        plugin,
        tool_event,
        prompt="赛博朋克猫",
        aspect_ratio="16:9",
        num_images=2,
        quality="hd",
        seed=42,
    )
    check("已开始生成 2 张" in reply, "工具吸收未知参数并按 num_images 生成 2 张")
    await drain_bg(plugin)
    new_sent = plugin.context.sent[sent_before:]
    check(
        bool(new_sent) and sum(isinstance(c, FakeImage) for c in new_sent[-1][1]) == 2,
        "主动发送的消息包含 2 张图片",
    )

    reply = await REGISTERED_TOOLS["generate_image"](
        plugin, AstrMessageEvent(""), aspect_ratio="1:1"
    )
    check("请先给出" in reply, "缺少 prompt 时给出提示而不是 TypeError")

    print("== llm_tool 不阻塞（避开 120s 工具超时） ==")
    slow_plugin = make_plugin()
    original_create = slow_plugin._create_images
    gate = asyncio.Event()

    async def gated_create(*args, **kwargs):
        await gate.wait()
        return await original_create(*args, **kwargs)

    slow_plugin._create_images = gated_create
    started = time.monotonic()
    reply = await REGISTERED_TOOLS["generate_image"](
        slow_plugin, AstrMessageEvent("画 慢图"), prompt="慢图"
    )
    elapsed = time.monotonic() - started
    check("已开始生成" in reply, "生成未完成时工具也先返回")
    check(bool(slow_plugin._tool_workers), "后台 worker 池已启动并等待")
    check(elapsed < 0.5, f"工具没有等待生成完成（{elapsed:.3f}s）")
    gate.set()
    await drain_bg(slow_plugin)
    check(len(slow_plugin.context.sent) == 1, "后台完成后主动发图")

    print("== 任务列表与取消 ==")
    job_plugin = make_plugin(max_concurrency=1)
    original_job_create = job_plugin._create_images
    job_gate = asyncio.Event()
    job_started = asyncio.Event()

    async def gated_job_create(*args, **kwargs):
        job_started.set()
        await job_gate.wait()
        return await original_job_create(*args, **kwargs)

    job_plugin._create_images = gated_job_create
    reply = await REGISTERED_TOOLS["generate_image"](
        job_plugin, AstrMessageEvent("画 慢任务"), prompt="慢任务"
    )
    match = re.search(r"#([0-9a-f]{6})", reply)
    check(match is not None, "工具返回任务编号")
    job_id = match.group(1) if match else ""
    await asyncio.wait_for(job_started.wait(), timeout=2)

    task_event = AstrMessageEvent("画任务")
    await drive(job_plugin.tasks_cmd, task_event)
    check(
        bool(task_event.texts) and f"#{job_id}" in task_event.texts[-1],
        "画任务 列出运行中的任务",
    )
    check("生成中" in task_event.texts[-1], "任务状态显示生成中")

    cancel_event = AstrMessageEvent(f"画取消 {job_id}")
    await drive(job_plugin.cancel_cmd, cancel_event)
    check(
        bool(cancel_event.texts) and "已取消 1 个任务" in cancel_event.texts[-1],
        "画取消 终止运行中的任务",
    )
    await drain_bg(job_plugin)
    await asyncio.sleep(0)
    check(
        job_plugin._tool_jobs[job_id]["status"] == "cancelled", "任务记录标记为已取消"
    )
    check(len(job_plugin.context.sent) == 0, "取消后不会发送图片")

    print("== 排队任务取消 ==")
    queue_plugin = make_plugin(max_concurrency=1)
    original_queue_create = queue_plugin._create_images
    queue_gate = asyncio.Event()
    queue_started = asyncio.Event()

    async def gated_queue_create(*args, **kwargs):
        queue_started.set()
        await queue_gate.wait()
        return await original_queue_create(*args, **kwargs)

    queue_plugin._create_images = gated_queue_create
    first_reply = await REGISTERED_TOOLS["generate_image"](
        queue_plugin, AstrMessageEvent("画 占位", sender_id="20001"), prompt="占位"
    )
    first_id = re.search(r"#([0-9a-f]{6})", first_reply).group(1)
    await asyncio.wait_for(queue_started.wait(), timeout=2)

    second_reply = await REGISTERED_TOOLS["generate_image"](
        queue_plugin, AstrMessageEvent("画 排队", sender_id="20002"), prompt="排队"
    )
    second_id = re.search(r"#([0-9a-f]{6})", second_reply).group(1)
    check(
        queue_plugin._tool_jobs[second_id]["status"] == "queued",
        "不同用户的第二个任务进入排队",
    )

    queued_cancel = AstrMessageEvent(f"画取消 {second_id}", sender_id="20002")
    await drive(queue_plugin.cancel_cmd, queued_cancel)
    check(
        queue_plugin._tool_jobs[second_id]["status"] == "cancelled",
        "排队任务可立即取消",
    )
    queue_gate.set()
    await drain_bg(queue_plugin)
    await asyncio.sleep(0)
    check(len(queue_plugin.context.sent) == 1, "只发送未被取消的任务")
    check(
        queue_plugin._tool_jobs[first_id]["status"] == "success",
        "先运行的任务正常完成",
    )

    print("== 熔断 ==")
    breaker_plugin = make_plugin()
    breaker_plugin._ensure()
    provider = breaker_plugin._chain[0]
    calls = {"n": 0}

    async def failing_generate(*args, **kwargs):
        calls["n"] += 1
        raise MOD.ProviderError("模拟上游失败", retryable=True)

    provider.generate = failing_generate
    for _ in range(3):
        try:
            await breaker_plugin._create_images("猫", "", 1, "1:1")
        except MOD.ProviderError:
            pass
    check(calls["n"] == 3, "熔断前三轮都调用服务商")
    try:
        await breaker_plugin._create_images("猫", "", 1, "1:1")
        raised = None
    except MOD.ProviderError as exc:
        raised = exc
    check(calls["n"] == 3, "熔断后不再调用服务商")
    check(raised is not None and "熔断" in raised.message, "返回熔断提示")

    print("== 黑名单 ==")
    blocked = make_plugin(blocked_words="违规词,猫")
    event = AstrMessageEvent("画 一只猫")
    await drive(blocked.draw_cmd, event)
    check(event.texts and "禁止" in event.texts[-1], "命中黑名单被拒绝")

    print("== 冷却 ==")
    cooled = make_plugin(cooldown_seconds=60)
    event = AstrMessageEvent("画 第一只")
    await drive(cooled.draw_cmd, event)
    check(len(chain_paths(event)) == 1, "冷却前首次可出图")
    event = AstrMessageEvent("画 第二只")
    await drive(cooled.draw_cmd, event)
    check(event.texts and "冷却" in event.texts[-1], "冷却期内被拒绝")

    print("== 每日额度 ==")
    limited = make_plugin(daily_limit=1)
    event = AstrMessageEvent("画 第一只")
    await drive(limited.draw_cmd, event)
    check(len(chain_paths(event)) == 1, "额度内可出图")
    event = AstrMessageEvent("画 第二只")
    await drive(limited.draw_cmd, event)
    check(event.texts and "额度" in event.texts[-1], "超额被拒绝")

    print("== 群聊/私聊开关 ==")
    group_off = make_plugin(allow_group=False)
    event = AstrMessageEvent("画 猫", group_id="g1")
    await drive(group_off.draw_cmd, event)
    check(event.texts and "群聊" in event.texts[-1], "关闭群聊后群消息被拒绝")

    print("== 未配置服务商 ==")
    unconfigured = make_plugin(provider="openai", api_key="", model="")
    event = AstrMessageEvent("画 猫")
    await drive(unconfigured.draw_cmd, event)
    check(
        any("还没有可用的生图服务" in text for text in event.texts),
        "缺配置时给出明确指引",
    )

    print("== 主服务失败 → 备用降级 ==")
    fallback = make_plugin(
        provider="openai",
        api_key="sk-fake",
        base_url="http://127.0.0.1:1/v1",
        model="gpt-image-1",
        max_retries=0,
        request_timeout=5,
        backup_enabled=True,
        backup_provider="mock",
    )
    event = AstrMessageEvent("画 降级测试")
    await drive(fallback.draw_cmd, event)
    check(len(chain_paths(event)) == 1, "主服务不可达时由备用服务商出图")
    check(
        any("绘制完成" in text for text in chain_texts(event)), "降级后仍返回完成说明"
    )

    print("== 图生图（QQ 附图） ==")
    ref_plugin = make_plugin()
    ref_event = AstrMessageEvent("画", message=[FakeImage.fromBytes(REF_PNG)])
    await drive(ref_plugin.draw_cmd, ref_event)
    ref_paths = chain_paths(ref_event)
    check(len(ref_paths) == 1, "附图后返回 1 张图")
    check(Path(ref_paths[0]).read_bytes() == REF_PNG, "mock 图生图原样返回参考图")
    check(
        any("图生图完成" in text for text in chain_texts(ref_event)),
        "回复标注图生图完成",
    )

    class FakeReply:
        def __init__(self, chain):
            self.chain = chain

    quote_event = AstrMessageEvent(
        "画 改成水彩", message=[FakeReply([FakeImage.fromBytes(REF_PNG)])]
    )
    await drive(ref_plugin.draw_cmd, quote_event)
    check(len(chain_paths(quote_event)) == 1, "引用图片后可改图")
    check(
        any("图生图完成" in text for text in chain_texts(quote_event)),
        "引用图片改图标注图生图完成",
    )

    print("== 插件页面接口 ==")
    check(len(plugin.context.web_apis) == 16, "启动时注册了 16 个界面接口")
    check(
        any(
            item["route"] == "/astrbot_plugin_imggen/state"
            for item in plugin.context.web_apis
        ),
        "接口路由带插件名前缀",
    )

    state_res = await plugin.api_state()
    check(state_res.get("status") == "ok", "state 接口返回 ok")
    state_data = state_res["data"]
    check(len(state_data["styles"]) >= 30, "state 返回风格列表")
    check(state_data["provider"]["ready"] is True, "state 返回服务商可用状态")

    async def fake_body():
        return {
            "prompt": "一只戴墨镜的橘猫",
            "style": "anime",
            "ratio": "16:9",
            "count": 2,
        }

    plugin._json_body = fake_body
    gen = await plugin.api_generate()
    check(gen.get("status") == "ok", "generate 接口返回 ok")
    gen_data = gen["data"]
    check(len(gen_data["images"]) == 2, "generate 返回 2 张图")
    check(
        gen_data["images"][0]["thumb"].startswith("data:image/jpeg;base64,"),
        "generate 返回缩略图 data URI",
    )
    check(gen_data["style"]["name"] == "二次元", "界面按指定风格生成")
    check(gen_data["ratio"] == "16:9", "界面按指定比例生成")
    image_name = gen_data["images"][0]["name"]
    check((Path(plugin._store.root) / image_name).is_file(), "界面生成的图片已落盘")

    hist = await plugin.api_history()
    check(hist["status"] == "ok" and hist["data"]["items"], "history 返回最近图片")

    plugin._query_str = lambda key, default="": image_name
    thumb = await plugin.api_thumb()
    check(thumb["status"] == "ok" and thumb["data"]["thumb"], "thumb 返回缩略图")
    image = await plugin.api_image()
    check(
        isinstance(image, dict) and Path(image["path"]).is_file(), "image 返回文件响应"
    )

    plugin._query_str = lambda key, default="": "../etc/passwd"
    bad = await plugin.api_thumb()
    check(bad["status"] == "error", "非法图片名被拒绝")

    cleanup = await plugin.api_cleanup()
    check(
        cleanup["status"] == "ok" and "remaining" in cleanup["data"],
        "cleanup 返回清理统计",
    )

    reload_res = await plugin.api_reload()
    check(
        reload_res["status"] == "ok" and reload_res["data"]["styles"] >= 30,
        "reload 重读配置与风格",
    )

    async def empty_body():
        return {}

    plugin._json_body = empty_body
    empty = await plugin.api_generate()
    check(
        empty["status"] == "error" and "画面描述" in empty["message"],
        "界面空描述被拒绝",
    )

    print("== 工作台图生图 ==")
    ref_b64 = base64.b64encode(REF_PNG).decode()

    async def image_body():
        return {
            "prompt": "",
            "image": "data:image/png;base64," + ref_b64,
            "ratio": "1:1",
            "count": 1,
        }

    plugin._json_body = image_body
    edited_res = await plugin.api_generate()
    check(edited_res.get("status") == "ok", "工作台图生图返回 ok")
    check(edited_res["data"]["edited"] is True, "工作台返回 edited 标记")
    edited_name = edited_res["data"]["images"][0]["name"]
    check(
        (Path(plugin._store.root) / edited_name).read_bytes() == REF_PNG,
        "工作台图生图使用参考图字节",
    )

    async def bad_image_body():
        return {"prompt": "改图", "image": "data:image/png;base64,AAAA"}

    plugin._json_body = bad_image_body
    bad_image = await plugin.api_generate()
    check(
        bad_image["status"] == "error" and "参考图" in bad_image["message"],
        "非法参考图被拒绝",
    )

    gemini_plugin = make_plugin(
        provider="gemini", api_key="k", model="gemini-2.5-flash-image"
    )
    gemini_plugin._json_body = image_body
    unsupported = await gemini_plugin.api_generate()
    check(
        unsupported["status"] == "error" and "不支持图生图" in unsupported["message"],
        "非 OpenAI 兼容服务商拒绝图生图",
    )

    print("== 正负面提示词参数 ==")
    spec = plugin._parse_request("一只猫 --负面 模糊, 畸形")
    check(
        spec.prompt == "一只猫" and spec.negative == "模糊, 畸形",
        "解析 --负面 参数",
    )
    spec = plugin._parse_request("正面：一只猫 负面：模糊, 多余手指")
    check(
        spec.prompt == "一只猫" and spec.negative == "模糊, 多余手指",
        "解析 正面/负面 标签",
    )
    neg_event = AstrMessageEvent("画 一只猫 --负面 模糊")
    await drive(plugin.draw_cmd, neg_event)
    check(len(chain_paths(neg_event)) >= 1, "带负面提示词可正常出图")
    neg_hist = await asyncio.to_thread(plugin._list_recent_images, 1)
    check(
        neg_hist
        and "画面中避免出现：" in neg_hist[0]["final_prompt"]
        and neg_hist[0]["final_prompt"].endswith("模糊")
        and neg_hist[0]["negative"] == "模糊",
        "独立负面提示词进入最终提示词并写入历史",
    )

    # 上一个临时插件把共享 providers.json 写成了 gemini，这里清掉让主插件按自己的配置重建
    try:
        (
            Path(os.environ["FAKE_IMGGEN_DATA"])
            / "astrbot_plugin_imggen"
            / "providers.json"
        ).unlink()
    except (KeyError, FileNotFoundError, OSError):
        pass
    plugin._catalog_obj = None

    print("== 设置 / 模型目录接口 ==")
    settings_res = await plugin.api_settings()
    check(settings_res.get("status") == "ok", "settings 接口返回 ok")
    settings_data = settings_res["data"]
    check(
        [item["id"] for item in settings_data["provider_kinds"]]
        == ["openai", "gemini", "dashscope", "mock"],
        "settings 返回 4 种服务商类型",
    )
    check(
        len(settings_data["models"]) == 1
        and settings_data["active_model"]["model"] == "mock-1",
        "初始模型列表来自插件配置",
    )
    check(len(settings_data["styles"]) >= 30, "settings 返回默认风格选项")

    def settings_payload(**overrides):
        body = {
            "openai_response_format": "auto",
            "backup_enabled": False,
            "backup_provider": "mock",
            "backup_model": "",
            "backup_base_url": "",
            "backup_api_key": "",
            "default_style": "anime",
            "default_ratio": "16:9",
            "default_images": 2,
            "prompt_enhance": False,
        }
        body.update(overrides)
        return body

    async def save_main():
        return settings_payload()

    plugin._json_body = save_main
    saved = await plugin.api_save_settings()
    check(saved.get("status") == "ok", "保存默认设置成功")
    check(saved["data"]["persisted"] is True, "配置已写回（假 AstrBot）")
    check(plugin.settings.default_style == "anime", "默认风格已保存")
    check(plugin.settings.default_ratio == "16:9", "默认比例已保存")
    check(plugin.settings.default_images == 2, "默认张数已保存")
    check(plugin.config["prompt_enhance"] is False, "提示词增强开关写入配置")

    async def save_bad_style():
        return {"default_style": "zzz-not-a-style"}

    plugin._json_body = save_bad_style
    bad_style = await plugin.api_save_settings()
    check(
        bad_style["status"] == "error" and "风格" in bad_style["message"],
        "未知默认风格被拒绝",
    )

    print("== 提供商与模型大列表 ==")

    async def add_provider():
        return {
            "name": "OpenAI 官方",
            "kind": "openai",
            "base_url": "https://api.example.com/v1",
            "api_key": "sk-test-abcd1234",
            "quality": "high",
            "models": ["gpt-image-1", "dall-e-3"],
        }

    plugin._json_body = add_provider
    added = await plugin.api_save_provider()
    check(added.get("status") == "ok", "新增提供商成功")
    provider_id = added["data"]["provider"]["id"]
    check(len(added["data"]["models"]) == 3, "多模型汇总到大列表")
    check(
        any(
            row["provider_id"] == provider_id and row["model"] == "dall-e-3"
            for row in added["data"]["models"]
        ),
        "提供商下的多个模型都出现在大列表",
    )

    settings_data = (await plugin.api_settings())["data"]
    openai_row = next(
        (row for row in settings_data["providers"] if row["id"] == provider_id), {}
    )
    check(openai_row.get("api_key_masked") == "sk-****1234", "提供商密钥只返回掩码")
    check(
        all("api_key" not in row for row in settings_data["providers"]),
        "提供商列表不返回密钥字段",
    )

    uid = f"{provider_id}::gpt-image-1"

    async def switch_uid():
        return {"uid": uid}

    plugin._json_body = switch_uid
    switched = await plugin.api_switch_model()
    check(switched.get("status") == "ok", "大列表切换模型成功")
    check(
        plugin.settings.primary.kind == "openai"
        and plugin.settings.primary.model == "gpt-image-1",
        "切换后立即生效",
    )
    check(switched["data"]["active_model"]["model"] == "gpt-image-1", "返回当前模型")

    async def switch_bad():
        return {"uid": "nope::model"}

    plugin._json_body = switch_bad
    bad_switch = await plugin.api_switch_model()
    check(bad_switch["status"] == "error", "切换到不存在的模型被拒绝")

    print("== 聊天切模型与提供商 ==")
    model_event = AstrMessageEvent("画模型 dall-e-3")
    await drive(plugin.models_cmd, model_event)
    check(
        any("你的模型已切换到" in text for text in model_event.texts),
        "普通用户可切换自己的模型",
    )
    user_key = plugin._user_key(model_event)
    check(
        plugin._catalog().user_model(user_key)["model"] == "dall-e-3", "个人模型已保存"
    )
    eff_settings, _chain, model_info = plugin._effective_for_user(user_key)
    check(eff_settings.primary.model == "dall-e-3", "生成时解析到个人模型")
    check(model_info and model_info["model"] == "dall-e-3", "解析出模型信息")

    list_event = AstrMessageEvent("画模型")
    await drive(plugin.models_cmd, list_event)
    check(
        any(
            "OpenAI 官方" in text and "gpt-image-1" in text for text in list_event.texts
        ),
        "画模型列出全部提供商的模型",
    )

    deny_event = AstrMessageEvent("画模型 全局 gpt-image-1", admin=False)
    await drive(plugin.models_cmd, deny_event)
    check(
        any("仅管理员" in text for text in deny_event.texts), "非管理员不能切全局模型"
    )

    global_event = AstrMessageEvent("画模型 全局 gpt-image-1", admin=True)
    await drive(plugin.models_cmd, global_event)
    check(
        plugin._catalog().active_model()["model"] == "gpt-image-1", "管理员可切全局模型"
    )

    reset_event = AstrMessageEvent("画模型 默认")
    await drive(plugin.models_cmd, reset_event)
    check(
        plugin._catalog().user_uid(plugin._user_key(reset_event))
        == plugin._catalog().active_uid,
        "画模型 默认 恢复跟随全局",
    )

    provider_list_event = AstrMessageEvent("画服务商")
    await drive(plugin.providers_cmd, provider_list_event)
    check(
        any("OpenAI 官方" in text for text in provider_list_event.texts),
        "画服务商列出提供商与模型",
    )
    provider_switch_event = AstrMessageEvent("画服务商 OpenAI 官方")
    await drive(plugin.providers_cmd, provider_switch_event)
    check(
        plugin._catalog().user_model(plugin._user_key(provider_switch_event))["model"]
        == "gpt-image-1",
        "画服务商 <名称> 切到该提供商第一个模型",
    )

    async def update_provider():
        return {
            "id": provider_id,
            "name": "OpenAI 官方",
            "kind": "openai",
            "base_url": "https://api.example.com/v1",
            "api_key": "",
            "quality": "high",
            "models": ["gpt-image-1"],
        }

    plugin._json_body = update_provider
    updated = await plugin.api_save_provider()
    check(updated.get("status") == "ok", "编辑提供商成功")
    check(
        plugin._catalog().provider_edit_data(provider_id)["api_key"]
        == "sk-test-abcd1234",
        "编辑提供商空密钥保留原值",
    )
    check(len(updated["data"]["models"]) == 2, "编辑模型列表后大列表同步")

    async def delete_provider():
        return {"id": provider_id}

    plugin._json_body = delete_provider
    deleted = await plugin.api_delete_provider()
    check(deleted.get("status") == "ok", "删除提供商成功")
    check(len(deleted["data"]["models"]) == 1, "删除提供商后其模型从大列表移除")

    async def delete_last_provider():
        return {"id": plugin._catalog().providers[0]["id"]}

    plugin._json_body = delete_last_provider
    last_del = await plugin.api_delete_provider()
    check(last_del["status"] == "error", "至少保留一个提供商")

    async def add_mock2():
        return {
            "name": "备用 Mock",
            "kind": "mock",
            "base_url": "",
            "api_key": "",
            "quality": "auto",
            "models": ["mock-2"],
        }

    plugin._json_body = add_mock2
    added_mock = await plugin.api_save_provider()
    mock2_id = added_mock["data"]["provider"]["id"]
    uevent = AstrMessageEvent("画模型 mock-2")
    await drive(plugin.models_cmd, uevent)
    draw_event = AstrMessageEvent("画 个人模型测试")
    await drive(plugin.draw_cmd, draw_event)
    check(len(chain_paths(draw_event)) >= 1, "个人模型可正常生成")
    hist = await asyncio.to_thread(plugin._list_recent_images, 1)
    check(
        hist and hist[0]["model"] == "mock-2",
        "生成时实际使用用户选择的模型",
    )
    check(
        plugin.settings.primary.model == "mock-1",
        "个人模型切换不影响全局模型",
    )

    async def delete_mock2():
        return {"id": mock2_id}

    plugin._json_body = delete_mock2
    await plugin.api_delete_provider()

    print("== 历史分页 ==")
    hist_plugin = make_plugin()
    hist_plugin._ensure()
    hist_plugin._store = ImageStore(
        tempfile.mkdtemp(prefix="imggen_history_page_"), keep_days=0, max_files=100
    )
    for _ in range(5):
        hist_plugin._store.save(REF_PNG)
    check(hist_plugin._count_images() == 5, "历史图片总数统计正确")
    page1 = await asyncio.to_thread(hist_plugin._list_recent_images, 2, 0)
    page2 = await asyncio.to_thread(hist_plugin._list_recent_images, 2, 2)
    check(len(page1) == 2 and len(page2) == 2, "历史列表支持 limit/offset 分页")
    fake_web_request.query.data = {"limit": "2", "offset": "2"}
    page_res = await hist_plugin.api_history()
    fake_web_request.query.data = {}
    page_data = page_res.get("data", {})
    check(
        page_res.get("status") == "ok"
        and page_data.get("total") == 5
        and page_data.get("has_more") is True
        and len(page_data.get("items", [])) == 2,
        "history 接口返回总数与 has_more",
    )
    await hist_plugin.terminate()

    print("== 风格管理 ==")
    style_res = await plugin.api_style_list()
    check(style_res.get("status") == "ok", "风格列表接口返回 ok")
    base_rows = style_res["data"]["styles"]
    check(
        any(row["id"] == "anime" and row["builtin"] for row in base_rows),
        "风格列表包含内置风格",
    )

    async def save_custom_style():
        return {
            "id": "my_style",
            "name": "我的风格",
            "category": "自定义",
            "summary": "测试风格",
            "prefix": "手绘插画",
            "suffix": "柔和配色",
            "negative": "模糊",
            "ratio": "4:3",
            "aliases": "我的风,自定",
        }

    plugin._json_body = save_custom_style
    saved_style = await plugin.api_save_style()
    check(saved_style.get("status") == "ok", "新建自定义风格成功")
    check(
        any(
            row["id"] == "my_style" and not row["builtin"]
            for row in saved_style["data"]["styles"]
        ),
        "自定义风格出现在列表",
    )
    state_styles = (await plugin.api_state())["data"]["styles"]
    check(any(item["id"] == "my_style" for item in state_styles), "新风格立即用于生成")

    async def override_style():
        return {
            "id": "anime",
            "name": "二次元改",
            "category": "动漫",
            "summary": "覆盖测试",
            "prefix": "覆盖前缀",
            "suffix": "",
            "negative": "",
            "ratio": "1:1",
            "aliases": "二次元",
        }

    plugin._json_body = override_style
    overridden = await plugin.api_save_style()
    check(
        any(
            row["id"] == "anime" and row["overridden"] and row["name"] == "二次元改"
            for row in overridden["data"]["styles"]
        ),
        "可覆盖内置风格",
    )

    async def toggle_style():
        return {"id": "my_style", "enabled": False}

    plugin._json_body = toggle_style
    toggled = await plugin.api_toggle_style()
    check(
        any(
            row["id"] == "my_style" and not row["enabled"]
            for row in toggled["data"]["styles"]
        ),
        "可停用自定义风格",
    )

    async def delete_custom_style():
        return {"id": "my_style"}

    plugin._json_body = delete_custom_style
    deleted_style = await plugin.api_delete_style()
    check(
        all(row["id"] != "my_style" for row in deleted_style["data"]["styles"]),
        "可删除自定义风格",
    )

    async def restore_builtin_style():
        return {"id": "anime"}

    plugin._json_body = restore_builtin_style
    restored = await plugin.api_delete_style()
    check(
        any(
            row["id"] == "anime" and not row["overridden"]
            for row in restored["data"]["styles"]
        ),
        "可恢复内置风格默认值",
    )

    print("== 提示词增强 ==")

    class FakeLLM:
        async def text_chat(self, prompt="", system_prompt="", **kwargs):
            return type(
                "Resp",
                (),
                {"completion_text": "a cute cat, cinematic lighting"},
            )()

    enhance_plugin = make_plugin(prompt_enhance=True)
    enhance_plugin._ensure()

    async def fake_provider(umo=None):
        return FakeLLM()

    enhance_plugin.context.get_using_provider_async = fake_provider
    enhanced = await enhance_plugin._enhance_prompt("一只猫", "test:Group:1")
    check(enhanced == "a cute cat, cinematic lighting", "提示词增强返回 LLM 结果")

    class BadLLM:
        async def text_chat(self, prompt="", system_prompt="", **kwargs):
            raise RuntimeError("llm down")

    async def bad_provider(umo=None):
        return BadLLM()

    enhance_plugin.context.get_using_provider_async = bad_provider
    fallback = await enhance_plugin._enhance_prompt("一只猫", "test:Group:1")
    check(fallback == "一只猫", "提示词增强失败回退原描述")

    print("== 模型提示词预设 ==")
    enhance_plugin.context.get_using_provider_async = fake_provider
    translated, preset = await enhance_plugin._prepare_prompt_for_model(
        "一只猫", "nai-diffusion-4-5-full", "test:Group:1"
    )
    check(
        translated == "a cute cat, cinematic lighting"
        and preset is not None
        and preset.id == "novelai",
        "NovelAI 模型自动翻译为英文并匹配预设",
    )

    nai_plugin = make_plugin()

    async def add_nai_provider():
        return {
            "name": "NAI 中转",
            "kind": "mock",
            "base_url": "",
            "api_key": "",
            "quality": "auto",
            "models": ["nai-diffusion-4-5-full"],
        }

    nai_plugin._json_body = add_nai_provider
    added_nai = await nai_plugin.api_save_provider()
    nai_id = added_nai["data"]["provider"]["id"]
    nai_uid = f"{nai_id}::nai-diffusion-4-5-full"

    async def switch_nai():
        return {"uid": nai_uid}

    nai_plugin._json_body = switch_nai
    nai_switched = await nai_plugin.api_switch_model()
    check(
        nai_switched["data"].get("model_preset", {}).get("id") == "novelai",
        "切换模型接口返回 NovelAI 预设",
    )
    nai_event = AstrMessageEvent("画 a cat")
    await drive(nai_plugin.draw_cmd, nai_event)
    check(len(chain_paths(nai_event)) == 1, "NovelAI 预设模型可正常出图")
    nai_hist = await asyncio.to_thread(nai_plugin._list_recent_images, 1)
    final_prompt = nai_hist[0]["final_prompt"] if nai_hist else ""
    check(
        "masterpiece" in final_prompt and "avoid:" in final_prompt,
        "生成时自动附加 NovelAI 正负面提示词",
    )
    check(
        all(ord(ch) < 128 for ch in final_prompt),
        "NovelAI 最终提示词为纯英文",
    )

    class NaiLLM:
        async def text_chat(self, prompt="", system_prompt="", **kwargs):
            text = "ugly, extra ears" if "模糊" in prompt else "a cat"
            return type("Resp", (), {"completion_text": text})()

    async def nai_provider(umo=None):
        return NaiLLM()

    nai_plugin.context.get_using_provider_async = nai_provider

    async def nai_generate_body():
        return {
            "prompt": "一只猫",
            "negative": "模糊",
            "style": "general",
            "ratio": "1:1",
            "count": 1,
        }

    nai_plugin._json_body = nai_generate_body
    nai_gen = await nai_plugin.api_generate()
    check(nai_gen.get("status") == "ok", "NovelAI 带独立负面词生成成功")
    nai_hist2 = await asyncio.to_thread(nai_plugin._list_recent_images, 1)
    nai_final = nai_hist2[0]["final_prompt"] if nai_hist2 else ""
    check(
        "a cat" in nai_final
        and "ugly, extra ears" in nai_final
        and "avoid:" in nai_final,
        "NovelAI 自动翻译并合并独立负面提示词",
    )
    check(
        all(ord(ch) < 128 for ch in nai_final),
        "NovelAI 独立负面词翻译后仍为纯英文",
    )
    await nai_plugin.terminate()

    print("== 生命周期 ==")
    await plugin.terminate()
    check(plugin._http is None, "terminate 关闭并释放 HTTP 会话")
    for extra in _CREATED:
        await extra.terminate()

    print(f"\n全部通过：{passed} 项")


if __name__ == "__main__":
    asyncio.run(main())
