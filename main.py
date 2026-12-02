"""astrbot_plugin_humanizer
让机器人回复更像真人：
  1. 每段回复前随机延迟（分段发送时逐段延迟）
  2. 去除尾随句号 + 拆分换行（多行拆成多条短句）
  3. 已读不回 / 选择性忽略（LLM 决策或概率模式）
  4. 加群请求处理（默认关闭）
  5. 好友申请处理（manual/auto/llm 三种模式）

仅 aiocqhttp 平台生效。
"""
from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import logging
import os
import random
import re
import time
from typing import Any

import httpx

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register

try:
    from astrbot.api import AstrBotConfig
except ImportError:
    from astrbot.core import AstrBotConfig

try:
    from astrbot.api import logger as logger
except Exception:
    logger = logging.getLogger("astrbot.plugins.humanizer")

# SessionServiceManager：官方会话级 TTS/LLM 开关（用于 TTS 决策写入 session 状态）
try:
    from astrbot.core.star.session_llm_manager import SessionServiceManager
except Exception:
    SessionServiceManager = None

# Quart 请求上下文（用于 TTS 控制面板 Web API 读取 POST body）
try:
    from quart import request as _quart_request
except Exception:
    _quart_request = None

# IndexTTS TTS Provider 适配器（官方 provider 体系）
from astrbot.core.provider.entities import ProviderType
from astrbot.core.provider.provider import TTSProvider
from astrbot.core.provider.register import register_provider_adapter
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from astrbot.core.utils.datetime_utils import generate_timestamp_id

# UNO 游戏服务（惰性导入，避免 aiohttp 未装时影响插件加载）
try:
    from .uno_server import UnoServer
    _UNO_AVAILABLE = True
except Exception as _e:  # pragma: no cover
    _UNO_AVAILABLE = False
    logger.warning("UNO 服务导入失败: %s", _e)


# ---------- 配置 ----------
# 功能总开关默认值（WebUI 里每个功能可单独开关，这些仅作兜底默认）
DELAY_ENABLE = True
TRIM_ENABLE = True
GROUP_REQUEST_ENABLE = False
FRIEND_REQUEST_ENABLE = True
UNO_ENABLE = True

# 各功能生效的平台白名单（platform_meta.name，小写）。空列表或含 "*" 表示所有平台。
# 默认：延迟与已读不回仅在 aiocqhttp(QQ) 生效；去句号/拆行在所有平台（含 mattermost）生效。
DELAY_PLATFORMS = ["aiocqhttp"]
TRIM_PLATFORMS = []
READ_NO_REPLY_PLATFORMS = ["aiocqhttp"]

# 每个待发送分段的额外延迟（秒）。AstrBot 自带的分段间隔仍会保留。
DELAY_MIN = 1.0
DELAY_MAX = 4.0
DELAY_PEAK = 2.0  # 三角分布峰值，多数情况延迟接近这个值
# 按分段字数增加少量时间，避免长段和短段完全一样
DELAY_PER_CHAR = 0.015
# 命令回复也加延迟？默认 False，命令是即时操作不需要模拟
DELAY_FOR_COMMAND = False
# 群聊和私聊都加延迟
DELAY_ENABLE_GROUP = True
DELAY_ENABLE_PRIVATE = True

# 延迟分布类型: "triangular"(三角) | "lognormal"(对数正态，推荐，更像真人) | "mixed"(混合，有偶发长延迟)
DELAY_DISTRIBUTION = "mixed"
# 对数正态参数（仅 distribution=lognormal 或 mixed 时生效）
DELAY_LOGNORMAL_MU = 0.65    # 位置参数，影响中位数
DELAY_LOGNORMAL_SIGMA = 0.45  # 形状参数，越大尾部越长
# mixed 模式：偶发长延迟的概率和范围
DELAY_MIXED_LONG_PROB = 0.08  # 8% 概率触发"走神/被打断"长延迟
DELAY_MIXED_LONG_MIN = 4.0
DELAY_MIXED_LONG_MAX = 9.0

# 去除尾随句号
TRIM_TRAILING_PERIOD = True
# 只对纯文本消息生效（含图片/at 的不处理，避免误伤）
TRIM_PLAIN_ONLY = True

# ---------- 已读不回 / 回复时机 决策配置 ----------
# 总开关
READ_NO_REPLY_ENABLE = True
# 决策模式: "probability"（概率）| "llm"（LLM 判断）
READ_NO_REPLY_MODE = "llm"
# 私聊和群聊是否启用
READ_NO_REPLY_PRIVATE = True
READ_NO_REPLY_GROUP = False
# 连续忽略上限：同一个会话连续忽略这么多条后，下一条一定回。0=不限制
# --- 概率模式配置 ---
READ_NO_REPLY_PROB_DAY = 0.08       # 白天不回概率
READ_NO_REPLY_PROB_NIGHT = 0.35     # 深夜不回概率
READ_NO_REPLY_DAY_HOURS = (8, 23)   # 白天时段

# --- LLM 模式配置 ---
# 指定用于决策的 LLM provider ID。留空 "" 则使用当前会话的默认 LLM。
# 在 WebUI 的 模型管理 页面可以看到每个 provider 的 ID。
READ_NO_REPLY_LLM_PROVIDER_ID = ""
# LLM 超时（秒），超时则回退到概率模式
READ_NO_REPLY_LLM_TIMEOUT = 8
# 决策超时后用概率模式兜底
READ_NO_REPLY_LLM_FALLBACK_TO_PROB = True
# 传给 LLM 的最近聊天记录条数（含当前消息），0=不传历史
READ_NO_REPLY_LLM_HISTORY_COUNT = 10

READ_NO_REPLY_LLM_SYSTEM_PROMPT = """你是达妮娅的潜意识判断层。你只负责决定：收到这条消息后，达妮娅大概等多久再回复。

注意：你无权决定不回复。达妮娅最终一定会回复（可能是正常回应，也可能是岔开话题、敷衍、表情包等），你的任务只是决定回复的时机。

背景：
- 达妮娅是一个真实的人，在星炬学院上学。她不是随时盯着手机的。
- 她会困、会忙、会走神、会看到消息先放着。
- 但如果对方明显很着急、连发很多条、或者说的是很重要的事，她会回得快一些甚至立刻回。
- 深夜她可能睡得很沉，回复会延迟很久。

你会收到最近的聊天记录（格式：[HH:MM] 发送者: 内容，"我"表示达妮娅自己说的话）以及当前收到的消息。请结合上下文判断：对方是不是在等回复、话题是否进行到一半、是否需要立刻回应。

请根据以下信息做判断，只输出 JSON，不要输出任何其他内容：
{"delay_seconds": 数字, "reason": "简短原因"}

字段说明：
- delay_seconds: 回复前等待多少秒。0=立刻回。建议 0~3600。
- reason: 一句话说明为什么等这么久。

判断规则：
- 对方连发多条、语气急切、提到紧急/救命/出事了、问"在吗"后又追问 → delay_seconds 较小（0~10）。
- 深夜（24:00-08:00）、对方只是闲聊/分享日常、语气平缓 → 可以延迟较久（60~600秒）。
- 对方问问题、需要回应 → 应该回，但可以延迟一会（10~60秒）。
- 对方只是发了个表情包/语气词 → 可以延迟很久或不延迟，随意。
"""

# 加群请求处理模式: "off" | "auto_accept" | "auto_reject" | "notify_admin"
GROUP_REQUEST_MODE = "off"
# 管理员 QQ 号（notify_admin 模式下通知谁），字符串列表
ADMIN_IDS: list[str] = ["2196983736"]

# ---------- 好友申请处理 ----------
# 模式: "manual"（手动，通知管理员）| "auto"（自动同意）| "llm"（LLM 判断，不确定时询问管理员）
FRIEND_REQUEST_MODE = "llm"
# LLM 模式用的 provider ID，留空用默认
FRIEND_REQUEST_LLM_PROVIDER_ID = ""
# LLM 超时秒
FRIEND_REQUEST_LLM_TIMEOUT = 10
# LLM 判断系统提示
FRIEND_REQUEST_LLM_SYSTEM_PROMPT = """你是达妮娅的社交安全判断层。有人申请加达妮娅为 QQ 好友，你需要严格决定是否同意。

背景：
- 达妮娅是一个真实的女大学生，在星炬学院上学。
- 她只加认识的人：同学、朋友、家人，或者能明确说出共同身份/共同朋友的人。
- 陌生人、含糊其辞的、疑似营销/诈骗/色情的，一律拒绝。
- 宁可拒绝也不要放过垃圾账号。拿不准就拒绝，绝不为了"礼貌"而同意。

请根据申请人 QQ 号和验证消息做判断，只输出 JSON，不要输出其他内容：
{"decision": "accept"或"reject"或"ask", "reason": "简短原因"}

严格判断规则（按优先级）：
1. 验证消息包含以下任一特征 → reject：
   - 广告、刷单、兼职、返利、加微/加v、扫码、免费领、福利、色/约/黄/资源
   - "你好"、"在吗"、"加个好友"、"认识一下"等无实质内容的打招呼
   - 空验证消息或纯表情/纯符号
   - 明显的推广语、诱导点击、带链接
   - 称呼"美女"、"小姐姐"等搭讪式语气
2. 验证消息同时满足以下全部条件 → accept：
   - 明确说出了达妮娅的真实身份（名字/学校/专业/班级/宿舍等）
   - 或者明确说出了共同朋友/共同经历
   - 语气自然，不像机器人或营销
3. 其他情况 → reject（默认拒绝，不主动问管理员）
4. 只有当验证消息提到了达妮娅但信息模糊到无法确认（比如只说"我是你同学"但不说名字）时 → ask

注意：默认拒绝是安全的，不要轻易 accept。"""


# ---------- TTS 语音回复决策（LLM 自主判断是否用语音）----------
# 总开关。启用后由 LLM 判断每条回复是否用语音，覆盖官方随机概率。
TTS_DECIDE_ENABLE = False
# 决策模式: "llm"（LLM 判断）| "probability"（官方随机概率，本功能不干预）
TTS_DECIDE_MODE = "llm"
# 生效平台白名单（platform_meta.name，小写）。空列表或含 "*" 表示所有平台。
# 注意：语音最终能否发送还取决于平台是否支持 Record 段（mattermost/aiocqhttp 都支持）
TTS_DECIDE_PLATFORMS: list[str] = []
# LLM 决策用的 provider ID，留空用当前会话默认 LLM
TTS_DECIDE_LLM_PROVIDER_ID = ""
# LLM 决策超时（秒），超时回退到"不语音"（保守，避免卡住回复）
TTS_DECIDE_LLM_TIMEOUT = 8
# 最近聊天记录条数（帮助 LLM 判断语境），0=不传历史
TTS_DECIDE_LLM_HISTORY_COUNT = 6

TTS_DECIDE_LLM_SYSTEM_PROMPT = """你是达妮娅的语音表达决策层。你决定两件事：这条回复要不要用语音（而不是文字）；如果用语音，用哪一个参考音色当母版。

背景：
- 达妮娅是一个真实的女大学生，现在在一个 IM 平台上和朋友聊天。
- 她平时大多发文字。只有某些时刻她会想"用语音说"——比如情绪比较浓、想拉近距离、觉得语音比文字更自然。
- 但语音也有成本：太频繁会显得刻意，而且有些内容不适合念出来（比如代码、链接、长段分析）。

你会收到最近的聊天记录、可用的参考音色列表、以及达妮娅准备回复的内容。请判断这条回复适不适合用语音，并选择合适的音色。

只输出 JSON，不要输出其他内容：
{"use_voice": true或false, "spk_audio_prompt": "音色文件名", "reason": "简短原因"}

判断规则（用语音 = use_voice true）：
- 达妮娅情绪明显（高兴、难过、安慰、撒娇、惊讶）→ 倾向用语音。
- 回复是日常闲聊、问候、关心、分享感受 → 倾向用语音。
- 对方刚发过语音，或明显希望听到达妮娅的声音 → 倾向用语音。
- 回复太长（超过 ~80 字）、是代码/列表/结构化信息/技术讲解 → 不用语音。
- 回复是客观陈述、复述事实、纯信息传递 → 不用语音。
- 深夜（24:00-07:00）→ 谨慎用语音（可能打扰）。
- 连续好几轮都在用语音 → 这轮可以缓一缓，偶尔用文字。

选音色规则（spk_audio_prompt）：
- 从"可用参考音色"列表里选一个文件名（如 024.wav）。
- 根据当前情绪/语境匹配音色的描述：撒娇用撒娇音色、警告用低沉音色、日常用默认音色。
- 不确定时用默认音色；如果 use_voice 为 false，spk_audio_prompt 可以填空字符串。

默认倾向：日常对话里约 3~4 成回复用语音，不要每次都语音。"""

# ---------- 参考音频目录（IndexTTS 零样本克隆参考）----------
# 参考音频存于 IndexTTS 服务的 references 目录，元数据（名称/描述）存 metadata.json
INDEXTTS_REFERENCES_DIR = os.environ.get(
    "INDEXTTS_REFERENCES_DIR",
    "/home/dingshaozhen/echo/indextts/references",
)
INDEXTTS_API_BASE = os.environ.get("INDEXTTS_API_BASE", "http://127.0.0.1:6350")

# LLM 决策选中的参考音频母版（文件名），通过 contextvar 从 humanizer 决策层传给
# ProviderIndexTTS.get_audio()。官方 TTS 流程里 get_audio(text) 签名固定无法传参，
# 只能借 asyncio 任务上下文传递（on_decorating_result 与 get_audio 在同一 task）。
_tts_spk_ctxvar: contextvars.ContextVar = contextvars.ContextVar(
    "humanizer_tts_spk", default=None
)


# ============================================================
# IndexTTS TTS Provider 适配器
# 在模块 import 时通过装饰器注册进官方 provider 体系。
# AstrBot 核心生命周期：插件先加载 → provider 后初始化，
# 所以这里 import 时注册的 provider 能被 provider_manager 识别。
# 与上方 tts_decide（LLM 语音决策）配合：tts_decide 决定"该不该语音"，
# 本 provider 负责"把文字变成语音"。
# ============================================================
def _register_indextts_provider(cls):
    """幂等注册：避免插件 reload 时 provider_cls_map 未清理导致重复注册报错。

    AstrBot 的 _cleanup_plugin_state 会清理 star/handler/tool/platform_adapter，
    但不会清理 provider_cls_map。插件热重载时，若上一次注册的 indextts_tts 仍在
    provider_cls_map 里，装饰器会抛"已经注册"。这里先移除旧条目再重新注册，
    保证重载可重复执行。
    """
    try:
        from astrbot.core.provider.register import provider_cls_map, provider_registry

        for key in list(provider_cls_map.keys()):
            if key == "indextts_tts":
                old = provider_cls_map.pop(key, None)
                if old is not None and old in provider_registry:
                    provider_registry.remove(old)
    except Exception as _e:
        logger.warning("[humanizer] 清理旧的 indextts provider 注册失败: %s", _e)

    # 正常走官方装饰器注册（此时已无冲突）
    return register_provider_adapter(
        provider_type_name="indextts_tts",
        desc="IndexTTS 本地语音合成",
        provider_type=ProviderType.TEXT_TO_SPEECH,
        provider_display_name="IndexTTS",
        default_config_tmpl={
            "type": "indextts_tts",
            "id": "indextts",
            "enable": False,
            "api_base": "http://127.0.0.1:6350",
            "lang": "ZH",
            "spk_audio_prompt": "024.wav",
            "timeout": 600,
            "retries": 1,
        },
    )(cls)


@_register_indextts_provider
class ProviderIndexTTS(TTSProvider):
    def __init__(
        self,
        provider_config: dict,
        provider_settings: dict,
    ) -> None:
        super().__init__(provider_config, provider_settings)
        self.api_base = provider_config.get("api_base", "http://127.0.0.1:6350").rstrip("/")
        self.lang = provider_config.get("lang", "ZH")
        # 参考音频文件名（在 IndexTTS 服务端 references 目录里，如 024.wav）
        self.spk_audio_prompt = provider_config.get("spk_audio_prompt", "")
        # 冷启动时模型要读 ~11G 到 GPU，机械盘下可能 5min+，这里给足超时，
        # 并额外加重试（首次超时后模型多半已加载完，重试走热调用秒回）。
        self.timeout = provider_config.get("timeout", 600)
        self.retries = provider_config.get("retries", 1)
        self.set_model("indextts-2.5")

    async def get_audio(self, text: str) -> str:
        """调用本地 IndexTTS 服务合成语音，返回 wav 文件路径。"""
        if not text.strip():
            raise ValueError("[IndexTTS] 文本不能为空")

        # LLM 决策层（humanizer tts_decide）若选定了参考音色，优先用它覆盖默认母版
        decided_spk = _tts_spk_ctxvar.get()
        spk = decided_spk or self.spk_audio_prompt

        url = f"{self.api_base}/tts"
        payload = {"text": text, "lang": self.lang}
        if spk:
            payload["spk_audio_prompt"] = spk

        logger.info(f"[IndexTTS] 合成语音: {text[:40]}...")

        last_exc = None
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            for attempt in range(self.retries + 1):
                try:
                    resp = await client.post(url, json=payload)
                    resp.raise_for_status()
                    audio_bytes = resp.content
                    break
                except httpx.HTTPError as e:
                    last_exc = e
                    logger.warning(
                        f"[IndexTTS] 第 {attempt + 1}/{self.retries + 1} 次合成失败"
                        f"（可能是冷启动加载超时）: {e!r}，准备重试..."
                    )
                    continue
            else:
                # 全部重试失败
                raise last_exc

        temp_dir = get_astrbot_temp_path()
        os.makedirs(temp_dir, exist_ok=True)
        path = os.path.join(temp_dir, f"indextts_{generate_timestamp_id()}.wav")
        with open(path, "wb") as f:
            f.write(audio_bytes)

        # Mattermost 无"语音消息"，语音靠附件内嵌播放；官方预览器只对 MP3/M4A 内嵌播放。
        # 把 wav 转成 mp3，避免 mimetypes 返回 audio/x-wav 导致降级成"下载文件"。
        try:
            import shutil

            ffmpeg = shutil.which("ffmpeg") or "/home/dingshaozhen/miniconda3/bin/ffmpeg"
            mp3_path = os.path.splitext(path)[0] + ".mp3"
            proc = await asyncio.create_subprocess_exec(
                ffmpeg, "-y", "-i", path,
                "-ac", "1", "-c:a", "libmp3lame", "-b:a", "128k",
                mp3_path,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await proc.wait()
            if proc.returncode == 0 and os.path.isfile(mp3_path):
                os.remove(path)
                path = mp3_path
            else:
                logger.warning(
                    "[IndexTTS] ffmpeg 转 mp3 失败(rc=%s)，保留 wav", proc.returncode
                )
        except Exception as _exc:
            logger.warning("[IndexTTS] ffmpeg 转 mp3 异常，保留 wav: %s", _exc)

        logger.info(f"[IndexTTS] 语音合成完成: {path} ({len(audio_bytes)} bytes)")
        return path


@register("humanizer", "AI", "拟人化助手", "1.7.0")
class Humanizer(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config if config is not None else {}
        # 诊断日志：确认 config 是否被正确传入（用于排查 WebUI 配置 tab 缺失问题）
        try:
            cfg_type = type(config).__name__ if config is not None else "None"
            cfg_keys = list(config.schema.keys()) if (config is not None and hasattr(config, "schema")) else []
            logger.info(f"[humanizer] __init__ config 类型={cfg_type} schema键={cfg_keys}")
        except Exception as _e:
            logger.info(f"[humanizer] __init__ config 诊断异常: {_e}")

        # ---------- 功能总开关 ----------
        self.delay_enable = self._cfg_bool("delay.enable", DELAY_ENABLE)
        self.trim_enable = self._cfg_bool("trim.enable", TRIM_ENABLE)
        self.group_request_enable = self._cfg_bool("group_request.enable", GROUP_REQUEST_ENABLE)
        self.friend_request_enable = self._cfg_bool("friend_request.enable", FRIEND_REQUEST_ENABLE)
        self.uno_enable = self._cfg_bool("uno.enable", UNO_ENABLE)

        # ---------- 功能生效平台白名单 ----------
        self.delay_platforms = self._cfg_list_or("delay.platforms", DELAY_PLATFORMS)
        self.trim_platforms = self._cfg_list_or("trim.platforms", TRIM_PLATFORMS)
        self.read_no_reply_platforms = self._cfg_list_or("read_no_reply.platforms", READ_NO_REPLY_PLATFORMS)

        # ---------- 回复前延迟 ----------
        self.delay_min = self._cfg_float("delay.min", DELAY_MIN)
        self.delay_max = self._cfg_float("delay.max", DELAY_MAX)
        self.delay_peak = self._cfg_float("delay.peak", DELAY_PEAK)
        self.delay_per_char = self._cfg_float("delay.per_char", DELAY_PER_CHAR)
        self.delay_for_command = self._cfg_bool("delay.for_command", DELAY_FOR_COMMAND)
        self.delay_enable_group = self._cfg_bool("delay.enable_group", DELAY_ENABLE_GROUP)
        self.delay_enable_private = self._cfg_bool("delay.enable_private", DELAY_ENABLE_PRIVATE)
        self.delay_distribution = self._cfg_str("delay.distribution", DELAY_DISTRIBUTION)
        self.delay_lognormal_mu = self._cfg_float("delay.lognormal_mu", DELAY_LOGNORMAL_MU)
        self.delay_lognormal_sigma = self._cfg_float("delay.lognormal_sigma", DELAY_LOGNORMAL_SIGMA)
        self.delay_mixed_long_prob = self._cfg_float("delay.mixed_long_prob", DELAY_MIXED_LONG_PROB)
        self.delay_mixed_long_min = self._cfg_float("delay.mixed_long_min", DELAY_MIXED_LONG_MIN)
        self.delay_mixed_long_max = self._cfg_float("delay.mixed_long_max", DELAY_MIXED_LONG_MAX)

        # ---------- 去除尾随句号 ----------
        self.trim_trailing_period = self._cfg_bool("trim.trailing_period", TRIM_TRAILING_PERIOD)
        self.trim_plain_only = self._cfg_bool("trim.plain_only", TRIM_PLAIN_ONLY)

        # ---------- 已读不回 / 回复时机 ----------
        self.read_no_reply_enable = self._cfg_bool("read_no_reply.enable", READ_NO_REPLY_ENABLE)
        self.read_no_reply_mode = self._cfg_str("read_no_reply.mode", READ_NO_REPLY_MODE)
        self.read_no_reply_private = self._cfg_bool("read_no_reply.private", READ_NO_REPLY_PRIVATE)
        self.read_no_reply_group = self._cfg_bool("read_no_reply.group", READ_NO_REPLY_GROUP)
        self.read_no_reply_prob_day = self._cfg_float("read_no_reply.prob_day", READ_NO_REPLY_PROB_DAY)
        self.read_no_reply_prob_night = self._cfg_float("read_no_reply.prob_night", READ_NO_REPLY_PROB_NIGHT)
        day_hours = self._cfg_list("read_no_reply.day_hours")
        if day_hours and len(day_hours) >= 2:
            self.read_no_reply_day_hours = (int(day_hours[0]), int(day_hours[1]))
        else:
            self.read_no_reply_day_hours = READ_NO_REPLY_DAY_HOURS
        self.read_no_reply_llm_timeout = self._cfg_int("read_no_reply.llm_timeout", READ_NO_REPLY_LLM_TIMEOUT)
        self.read_no_reply_llm_fallback = self._cfg_bool("read_no_reply.llm_fallback", READ_NO_REPLY_LLM_FALLBACK_TO_PROB)
        self.read_no_reply_llm_provider_id = self._cfg_str("read_no_reply.llm_provider_id", READ_NO_REPLY_LLM_PROVIDER_ID)
        self.read_no_reply_llm_history_count = self._cfg_int("read_no_reply.llm_history_count", READ_NO_REPLY_LLM_HISTORY_COUNT)

        # 最近消息缓存: session_id -> [(sender_id, text, timestamp), ...]，环形，最多保留历史条数
        self._recent_messages: dict[str, list[tuple[str, str, float]]] = {}
        # 会话级串行锁：保证同一 session 的消息按顺序处理，避免乱序回复
        self._session_locks: dict[str, asyncio.Lock] = {}
        # 会话级可取消延迟任务：新消息到达时取消当前等待中的延迟
        self._delay_events: dict[str, asyncio.Event] = {}
        # 会话级消息合并缓冲：A 被打断时，后续到达的消息文本暂存于此，
        # A 放行时合并到 A 的 message_str，后续消息直接 stop_event 不重复回复。
        self._merge_buffers: dict[str, list[str]] = {}

        # ---------- 加群请求 ----------
        self.group_request_mode = self._cfg_str("group_request.mode", GROUP_REQUEST_MODE)
        _admin_raw = self._cfg_list("common.admin_ids")
        if _admin_raw:
            self.admin_ids = [str(x).strip() for x in _admin_raw if str(x).strip()]
        else:
            self.admin_ids = list(ADMIN_IDS)

        # ---------- 好友申请 ----------
        self.friend_request_mode = self._cfg_str("friend_request.mode", FRIEND_REQUEST_MODE)
        self.friend_request_llm_provider_id = self._cfg_str("friend_request.llm_provider_id", FRIEND_REQUEST_LLM_PROVIDER_ID)
        self.friend_request_llm_timeout = self._cfg_int("friend_request.llm_timeout", FRIEND_REQUEST_LLM_TIMEOUT)
        # 最近一次好友申请的 flag，方便手动同意时省略 flag
        self._last_friend_flag = ""
        # 待管理员处理的好友申请: flag -> {uid, comment, flag}
        self._pending_friend_requests: dict[str, dict] = {}

        # ---------- TTS 语音回复决策 ----------
        self.tts_decide_enable = self._cfg_bool("tts_decide.enable", TTS_DECIDE_ENABLE)
        self.tts_decide_mode = self._cfg_str("tts_decide.mode", TTS_DECIDE_MODE)
        self.tts_decide_platforms = self._cfg_list_or("tts_decide.platforms", TTS_DECIDE_PLATFORMS)
        self.tts_decide_llm_provider_id = self._cfg_str("tts_decide.llm_provider_id", TTS_DECIDE_LLM_PROVIDER_ID)
        self.tts_decide_llm_timeout = self._cfg_int("tts_decide.llm_timeout", TTS_DECIDE_LLM_TIMEOUT)
        self.tts_decide_llm_history_count = self._cfg_int("tts_decide.llm_history_count", TTS_DECIDE_LLM_HISTORY_COUNT)
        # 缓存每个 session 最近一次 TTS 决策，避免同一会话频繁调用 LLM
        self._tts_decision_cache: dict[str, tuple[float, dict]] = {}
        self._tts_decision_cache_ttl = 30.0  # 决策缓存 30 秒

        # ==================== UNO 游戏服务 ====================
        # 惰性创建，避免 aiohttp 未安装时导入失败影响插件加载
        self.uno_server = None
        self._uno_started = False

    # ==================== 配置读取 ====================
    def _cfg(self, dotted_key: str, default: Any = None) -> Any:
        """读取嵌套配置，支持 a.b.c 路径。"""
        node: Any = self.config
        if isinstance(node, dict) and dotted_key in node:
            return node.get(dotted_key, default)
        for part in dotted_key.split("."):
            if not isinstance(node, dict):
                return default
            node = node.get(part)
            if node is None:
                return default
        return default if node is None else node

    def _cfg_bool(self, dotted_key: str, default: bool) -> bool:
        value = self._cfg(dotted_key, default)
        if isinstance(value, str):
            return value.strip().lower() in {"true", "1", "yes", "on", "是", "开启"}
        return bool(value)

    def _cfg_str(self, dotted_key: str, default: str = "") -> str:
        value = self._cfg(dotted_key, default)
        return default if value is None else str(value).strip()

    def _cfg_int(self, dotted_key: str, default: int) -> int:
        try:
            return int(self._cfg(dotted_key, default))
        except (TypeError, ValueError):
            return default

    def _cfg_float(self, dotted_key: str, default: float) -> float:
        try:
            return float(self._cfg(dotted_key, default))
        except (TypeError, ValueError):
            return default

    def _cfg_list(self, dotted_key: str) -> list:
        value = self._cfg(dotted_key, None)
        if value is None:
            return []
        if isinstance(value, str):
            return [value]
        if isinstance(value, (list, tuple, set)):
            return list(value)
        return []

    def _cfg_list_or(self, dotted_key: str, default: list) -> list:
        """读取列表配置；若配置里缺失才回退默认，显式空列表则返回空列表。"""
        if self._cfg(dotted_key, None) is None:
            return list(default)
        return self._cfg_list(dotted_key)

    # ==================== 生命周期 ====================
    async def initialize(self) -> None:
        """插件激活时启动 UNO 服务 + 注册 TTS 控制面板 Web API。"""
        # ---- patch Mattermost 语音发送：语音段保留 mp3 内嵌播放（纯插件方案）----
        _patch_mattermost_voice_send()

        # ---- 注册 TTS 控制面板 Web API（供 pages/控制面板 前端调用）----
        self._register_tts_web_api()

        # ---- 启动 UNO 服务 ----
        if not self.uno_enable:
            logger.info("[humanizer] UNO 功能已关闭，跳过游戏服务")
            return
        if not _UNO_AVAILABLE:
            logger.warning("[humanizer] UNO 模块不可用，跳过游戏服务")
            return
        if self.uno_server is None:
            self.uno_server = UnoServer(self)
        if not self.uno_server.running:
            try:
                await self.uno_server.start()
                self._uno_started = True
                logger.info("[humanizer] UNO 游戏服务已启动")
            except Exception as exc:
                logger.warning("[humanizer] UNO 游戏服务启动失败: %s", exc)

    def _register_tts_web_api(self) -> None:
        """注册 TTS 控制面板的后端 API（供 pages/控制面板 调用）。

        路由格式：/{plugin_name}/{endpoint}
        前端 bridge 的 apiGet("tts/status") 会请求
        /api/v1/plugins/extensions/{plugin_name}/tts/status，
        后端 _match_registered_web_api 用 subpath 匹配这里注册的 route。
        """
        context = getattr(self, "context", None)
        if context is None or not hasattr(context, "register_web_api"):
            logger.info("[humanizer] 当前 context 不支持 register_web_api，跳过 TTS 面板 API 注册")
            return
        # plugin_name 来自 metadata.yaml 的 name 字段
        plugin_name = getattr(self, "name", None) or "astrbot_plugin_humanizer"
        prefix = f"/{plugin_name}"
        try:
            context.register_web_api(
                f"{prefix}/tts/status",
                self._web_tts_status,
                ["GET"],
                "IndexTTS 服务状态",
            )
            context.register_web_api(
                f"{prefix}/tts/references",
                self._web_tts_references,
                ["GET"],
                "可用参考音频列表",
            )
            context.register_web_api(
                f"{prefix}/tts/test",
                self._web_tts_test,
                ["POST"],
                "测试合成一段语音",
            )
            # 参考音频 CRUD（bridge 只支持 GET/POST，故 update/delete 用 POST）
            context.register_web_api(
                f"{prefix}/refs",
                self._web_refs_list,
                ["GET"],
                "列出参考音频（含描述）",
            )
            context.register_web_api(
                f"{prefix}/refs/upload",
                self._web_refs_upload,
                ["POST"],
                "上传参考音频（multipart file）",
            )
            context.register_web_api(
                f"{prefix}/refs/update",
                self._web_refs_update,
                ["POST"],
                "更新参考音频描述/设默认（body: name, desc?, default?）",
            )
            context.register_web_api(
                f"{prefix}/refs/delete",
                self._web_refs_delete,
                ["POST"],
                "删除参考音频（body: name）",
            )
            # 合成并返回音频（前端播放/下载）
            context.register_web_api(
                f"{prefix}/tts/audio",
                self._web_tts_audio,
                ["POST"],
                "合成语音并返回音频文件",
            )
            # 配置读写 API：让控制面板能读取/修改 humanizer 的全部配置
            context.register_web_api(
                f"{prefix}/config",
                self._web_get_config,
                ["GET"],
                "读取 humanizer 当前配置",
            )
            context.register_web_api(
                f"{prefix}/config/save",
                self._web_save_config,
                ["POST"],
                "保存 humanizer 配置",
            )
            logger.info(f"[humanizer] TTS 控制面板 API 已注册（前缀 {prefix}）")
        except Exception as exc:
            logger.warning("[humanizer] TTS 控制面板 API 注册失败: %s", exc)

    @staticmethod
    async def _maybe_await(v):
        """若 v 是 awaitable 则 await，否则原样返回。"""
        if inspect.isawaitable(v):
            return await v
        return v

    @staticmethod
    async def _web_json_body() -> dict:
        """从 Quart 请求上下文读取 JSON body（POST 请求）。"""
        if _quart_request is None:
            return {}

        getter = getattr(_quart_request, "get_json", None)
        data = None
        if callable(getter):
            try:
                data = await Humanizer._maybe_await(getter(silent=True))
            except TypeError:
                data = await Humanizer._maybe_await(getter())
            except Exception:
                data = None
        if data is None:
            try:
                data = await Humanizer._maybe_await(getattr(_quart_request, "json", None))
            except Exception:
                data = None
        return data if isinstance(data, dict) else {}

    async def _web_tts_status(self) -> dict:
        """查询 IndexTTS 服务状态。"""
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                r = await client.get("http://127.0.0.1:6350/status")
                data = r.json()
            return {
                "ok": True,
                "loaded": data.get("loaded", False),
                "gpu_memory_mb": data.get("gpu_memory_mb", 0),
                "device": data.get("device", ""),
                "idle_timeout": data.get("idle_timeout", 0),
            }
        except Exception as exc:
            return {"ok": False, "error": f"IndexTTS 服务不可达: {exc}"}

    async def _web_tts_references(self) -> dict:
        """列出可用参考音频。"""
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                r = await client.get("http://127.0.0.1:6350/references")
                data = r.json()
            return {
                "ok": True,
                "references": data.get("references", []),
                "default": data.get("default", ""),
            }
        except Exception as exc:
            return {"ok": False, "error": f"IndexTTS 服务不可达: {exc}"}

    async def _web_tts_test(self) -> dict:
        """测试合成一段语音。"""
        body = await self._web_json_body()
        text = body.get("text", "你好，我是达妮娅")
        spk = body.get("spk_audio_prompt", "")
        try:
            payload = {"text": text, "lang": "ZH"}
            if spk:
                payload["spk_audio_prompt"] = spk
            async with httpx.AsyncClient(timeout=120) as client:
                r = await client.post("http://127.0.0.1:6350/tts", json=payload)
                if r.status_code == 200:
                    return {"ok": True, "size": len(r.content)}
                return {"ok": False, "error": f"合成失败 HTTP {r.status_code}"}
        except Exception as exc:
            return {"ok": False, "error": f"合成异常: {exc}"}

    # ==================== 参考音频 CRUD ====================
    def _refs_meta_path(self) -> str:
        return os.path.join(INDEXTTS_REFERENCES_DIR, "metadata.json")

    def _refs_load_meta(self) -> dict:
        """加载参考音频元数据（文件名 -> {desc, default}）。"""
        path = self._refs_meta_path()
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        return {}

    def _refs_save_meta(self, meta: dict) -> None:
        """保存参考音频元数据。"""
        path = self._refs_meta_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)

    def _refs_scan_files(self) -> list[str]:
        """扫描 references 目录里的 wav 文件。"""
        if not os.path.isdir(INDEXTTS_REFERENCES_DIR):
            return []
        return sorted(
            f for f in os.listdir(INDEXTTS_REFERENCES_DIR)
            if f.lower().endswith(".wav") and not f.startswith(".")
        )

    def _refs_default(self) -> str:
        """返回当前默认参考音频文件名。"""
        meta = self._refs_load_meta()
        for name, info in meta.items():
            if isinstance(info, dict) and info.get("default"):
                return name
        # 回退：metadata 没有默认，用 024.wav
        files = self._refs_scan_files()
        return "024.wav" if "024.wav" in files else (files[0] if files else "")

    async def _web_refs_list(self) -> dict:
        """列出参考音频（含描述）。"""
        try:
            files = self._refs_scan_files()
            meta = self._refs_load_meta()
            default = self._refs_default()
            items = []
            for name in files:
                info = meta.get(name, {})
                if not isinstance(info, dict):
                    info = {}
                items.append({
                    "name": name,
                    "desc": info.get("desc", ""),
                    "is_default": name == default,
                })
            return {"ok": True, "items": items, "default": default}
        except Exception as exc:
            return {"ok": False, "error": f"列出参考音频失败: {exc}"}

    async def _web_refs_upload(self) -> dict:
        """上传参考音频（multipart form-data，字段 file + desc）。"""
        if _quart_request is None:
            return {"ok": False, "error": "当前环境不支持文件上传"}
        try:
            files = await self._maybe_await(getattr(_quart_request, "files", None))
            upload = None
            if files is not None and hasattr(files, "get"):
                upload = files.get("file") or files.get("audio") or files.get("wav")
            if upload is None:
                return {"ok": False, "error": "未收到文件（字段名 file）"}
            data = await self._maybe_await(upload.read())
            filename = getattr(upload, "filename", "") or "upload.wav"
            # 描述从 query 参数或 form 字段拿
            desc = ""
            form = await self._web_form()
            desc = form.get("desc", "")
            if not data:
                return {"ok": False, "error": "文件内容为空"}
            # 校验扩展名
            if not filename.lower().endswith(".wav"):
                return {"ok": False, "error": "只支持 .wav 音频文件"}
            # 确保文件名安全
            safe_name = os.path.basename(filename)
            # 若重名，自动加后缀
            dest = os.path.join(INDEXTTS_REFERENCES_DIR, safe_name)
            base, ext = os.path.splitext(safe_name)
            counter = 1
            while os.path.exists(dest):
                dest = os.path.join(INDEXTTS_REFERENCES_DIR, f"{base}_{counter}{ext}")
                counter += 1
            final_name = os.path.basename(dest)
            os.makedirs(INDEXTTS_REFERENCES_DIR, exist_ok=True)
            with open(dest, "wb") as f:
                f.write(data)
            # 更新元数据
            meta = self._refs_load_meta()
            meta[final_name] = {"desc": desc}
            self._refs_save_meta(meta)
            # 若当前没有默认，设为默认
            if not self._refs_default():
                meta[final_name]["default"] = True
                self._refs_save_meta(meta)
            logger.info(f"[humanizer] 参考音频已上传: {final_name} (desc={desc!r})")
            return {"ok": True, "name": final_name, "desc": desc}
        except Exception as exc:
            return {"ok": False, "error": f"上传失败: {exc}"}

    async def _web_refs_update(self) -> dict:
        """更新参考音频描述（或设为默认）。body: {name, desc?, default?}"""
        body = await self._web_json_body()
        name = str(body.get("name", ""))
        if not name:
            return {"ok": False, "error": "缺少文件名"}
        # 校验文件名安全
        safe_name = os.path.basename(name)
        if safe_name != name or not safe_name.lower().endswith(".wav"):
            return {"ok": False, "error": "非法文件名"}
        dest = os.path.join(INDEXTTS_REFERENCES_DIR, safe_name)
        if not os.path.isfile(dest):
            return {"ok": False, "error": f"文件不存在: {safe_name}"}
        try:
            meta = self._refs_load_meta()
            info = meta.get(safe_name, {})
            if not isinstance(info, dict):
                info = {}
            if "desc" in body:
                info["desc"] = str(body.get("desc", ""))
            if body.get("default"):
                # 清除其他默认
                for k, v in meta.items():
                    if isinstance(v, dict):
                        v["default"] = False
                info["default"] = True
            meta[safe_name] = info
            self._refs_save_meta(meta)
            return {"ok": True, "name": safe_name, "info": info}
        except Exception as exc:
            return {"ok": False, "error": f"更新失败: {exc}"}

    async def _web_refs_delete(self) -> dict:
        """删除参考音频。body: {name}"""
        body = await self._web_json_body()
        name = str(body.get("name", ""))
        safe_name = os.path.basename(name)
        if safe_name != name or not safe_name.lower().endswith(".wav"):
            return {"ok": False, "error": "非法文件名"}
        dest = os.path.join(INDEXTTS_REFERENCES_DIR, safe_name)
        if not os.path.isfile(dest):
            return {"ok": False, "error": f"文件不存在: {safe_name}"}
        try:
            os.remove(dest)
            meta = self._refs_load_meta()
            was_default = bool(meta.get(safe_name, {}).get("default"))
            meta.pop(safe_name, None)
            # 如果删的是默认，重设默认
            if was_default:
                files = self._refs_scan_files()
                if files:
                    meta[files[0]] = {**(meta.get(files[0], {})), "default": True}
            self._refs_save_meta(meta)
            logger.info(f"[humanizer] 参考音频已删除: {safe_name}")
            return {"ok": True, "deleted": safe_name}
        except Exception as exc:
            return {"ok": False, "error": f"删除失败: {exc}"}

    async def _web_tts_audio(self) -> dict:
        """合成语音并返回音频文件（base64，前端播放/下载）。"""
        import base64
        body = await self._web_json_body()
        text = body.get("text", "你好，我是达妮娅")
        spk = body.get("spk_audio_prompt", "")
        try:
            payload = {"text": text, "lang": "ZH"}
            if spk:
                payload["spk_audio_prompt"] = spk
            async with httpx.AsyncClient(timeout=120) as client:
                r = await client.post(f"{INDEXTTS_API_BASE}/tts", json=payload)
                if r.status_code == 200:
                    audio_b64 = base64.b64encode(r.content).decode("ascii")
                    return {
                        "ok": True,
                        "audio_base64": audio_b64,
                        "size": len(r.content),
                        "mime": "audio/wav",
                        "filename": f"tts_{int(time.time())}.wav",
                    }
                return {"ok": False, "error": f"合成失败 HTTP {r.status_code}"}
        except Exception as exc:
            return {"ok": False, "error": f"合成异常: {exc}"}

    async def _web_form(self) -> dict:
        """从 Quart 请求读取 form 字段。"""
        if _quart_request is None:
            return {}
        form = getattr(_quart_request, "form", None)
        if form is None:
            return {}
        try:
            result = await self._maybe_await(form)
        except Exception:
            result = form
        if isinstance(result, dict):
            return {str(k): str(v) for k, v in result.items()}
        # form 可能是 ImmutableMultiDict，转 dict
        try:
            return {str(k): str(v) for k, v in result.items(multi=False)}
        except Exception:
            try:
                return {str(k): str(v) for k, v in result.items()}
            except Exception:
                return {}

    async def _web_get_config(self) -> dict:
        """返回 humanizer 当前配置（dict 形式，供面板展示/编辑）。"""
        try:
            cfg = self.config if isinstance(self.config, dict) else {}
            return {"ok": True, "config": dict(cfg)}
        except Exception as exc:
            return {"ok": False, "error": f"读取配置失败: {exc}"}

    async def _web_save_config(self) -> dict:
        """保存 humanizer 配置（接收 JSON body，合并到当前 config 并持久化）。"""
        body = await self._web_json_body()
        if not isinstance(body, dict) or not body:
            return {"ok": False, "error": "请求体为空或不是 JSON 对象"}
        try:
            # 合并新配置到现有 config（浅合并，仅更新传入的键）
            if isinstance(self.config, dict):
                self.config.update(body)
            else:
                self.config = body
            # 持久化
            save = getattr(self.config, "save_config", None)
            if callable(save):
                save()
            elif hasattr(self.config, "save_config_async"):
                await self.config.save_config_async()
            logger.info(f"[humanizer] 配置已保存: {list(body.keys())}")
            # 重新读取配置到实例属性（让开关立即生效）
            self._reload_config_attrs()
            return {"ok": True, "config": dict(self.config)}
        except Exception as exc:
            return {"ok": False, "error": f"保存配置失败: {exc}"}

    def _reload_config_attrs(self) -> None:
        """配置更新后，重新读取关键开关到实例属性（立即生效）。"""
        try:
            self.delay_enable = self._cfg_bool("delay.enable", DELAY_ENABLE)
            self.trim_enable = self._cfg_bool("trim.enable", TRIM_ENABLE)
            self.read_no_reply_enable = self._cfg_bool("read_no_reply.enable", READ_NO_REPLY_ENABLE)
            self.tts_decide_enable = self._cfg_bool("tts_decide.enable", TTS_DECIDE_ENABLE)
            self.tts_decide_mode = self._cfg_str("tts_decide.mode", TTS_DECIDE_MODE)
            self.tts_decide_platforms = self._cfg_list_or("tts_decide.platforms", TTS_DECIDE_PLATFORMS)
        except Exception as exc:
            logger.warning(f"[humanizer] 重载配置属性失败: {exc}")

    async def terminate(self) -> None:
        """插件禁用/重载时关闭 UNO 服务。"""
        if self.uno_server is not None and self.uno_server.running:
            try:
                await self.uno_server.stop()
            except Exception:
                pass
            self._uno_started = False
            logger.info("[humanizer] UNO 游戏服务已停止")

    # ==================== UNO QQ 上下文注入 ====================
    @filter.on_llm_request(priority=-10)
    async def on_llm_request_inject_uno_context(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """让 QQ 里的 agent 知道当前有 UNO 对局进行中（只读事实，不控制操作）。"""
        if self.uno_server is None or not self.uno_server.running:
            return
        sender_getter = getattr(event, "get_sender_id", None)
        sender_qq = str(sender_getter() or "").strip() if callable(sender_getter) else ""
        if not sender_qq:
            return
        # 找该身份（QQ 号或 webchat username）绑定的进行中房间
        facts: list[str] = []
        for room in list(self.uno_server.rooms.values()):
            if room.game.is_over:
                continue
            # 检查该 sender 是否绑定了某个真人座位
            bound = any(
                p.bound_user_id == sender_qq and not p.is_bot
                for p in room.game.players
            )
            if not bound:
                continue
            stats = room.stats_snapshot()
            fact = (
                f"当前有一局 UNO 正在进行（房间 {room.room_id[:8]}，共 {len(room.game.players)} 人，"
                f"当前轮到 {room.game.player(room.game.current_seat).name}）。"
            )
            # 附上跨局统计（若已有多局）
            if stats.get("total_games", 0) > 0:
                # 该用户的战绩
                key = sender_qq  # 绑定身份即 sender_id
                wins = stats.get("win_count", {}).get(key, 0)
                streak = stats.get("streak", {}).get(key, 0)
                fact += (
                    f"本房间累计 {stats['total_games']} 局，"
                    f"该用户已赢 {wins} 局，当前连胜 {streak} 局。"
                )
            facts.append(fact)
        if not facts:
            return
        context_lines = [
            "<uno_game_context>",
            "以下是 UNO 游戏插件的只读事实。仅在用户提及当前 UNO 对局时使用；"
            "不得据此声称已出牌或改变游戏状态，所有操作在网页完成。"
            "可以自然地提及当前战绩或连胜，让对话更有共同经历感。",
            *facts,
            "</uno_game_context>",
        ]
        req.system_prompt = (
            str(req.system_prompt or "") + "\n\n" + "\n".join(context_lines)
        ).strip()

    # ==================== UNO 绑定编号 ====================
    async def _bind_uno_token(self, event: AstrMessageEvent, token: str) -> str:
        """用一次性编号把当前对话的 sender_id 绑定到 UNO 座位。

        身份真相源是 sender_id：QQ 对话是 QQ 号，webchat 对话是 username。
        返回给用户的提示文案。
        """
        if self.uno_server is None or not self.uno_server.running:
            return "UNO 服务当前不可用"
        sender_id = str(event.get_sender_id() or "").strip()
        sender_name = str(event.get_sender_name() or "").strip()
        if not sender_id:
            return "无法识别你的身份，绑定失败"

        token = token.strip().upper()
        room = self.uno_server._find_room_by_token(token)
        if room is None:
            return "绑定编号无效或已使用，请回到网页重新生成"

        try:
            async with room.lock:
                result = self.uno_server._consume_bind_token(
                    room, token, sender_id, sender_name
                )
        except ValueError as exc:
            return str(exc)
        return (
            f"绑定成功！你的身份已关联到座位 {result['seat']}（{result['name']}）。\n"
            f"回到网页刷新即可继续游戏。"
        )

    @filter.command("uno_bind", alias={"绑定UNO", "绑定uno"})
    async def cmd_uno_bind(self, event: AstrMessageEvent, token: str = ""):
        """用编号绑定身份。用法：/uno_bind UNO-XXXX-XXXX"""
        if not self.uno_enable:
            yield event.plain_result("UNO 功能已关闭")
            return
        if not token:
            yield event.plain_result("用法：/uno_bind UNO-XXXX-XXXX")
            return
        yield event.plain_result(await self._bind_uno_token(event, token))

    @filter.regex(r"^UNO-[A-Z0-9]{4}-[A-Z0-9]{4}$")
    async def on_uno_bind_token(self, event: AstrMessageEvent):
        """裸编号绑定：用户直接把 UNO-XXXX-XXXX 发到对话里（需 @Bot 或唤醒）。"""
        if not self.uno_enable:
            return
        if not getattr(event, "is_at_or_wake_command", False):
            return
        yield event.plain_result(await self._bind_uno_token(event, event.message_str.strip()))

    # ==================== UNO 对话建房工具 ====================
    @filter.llm_tool(name="uno_create_room")
    async def tool_uno_create_room(self, event: AstrMessageEvent, players: str = "") -> str:
        """当用户想玩 UNO 时创建一个 UNO 游戏房间。

        只在用户明确想玩 UNO 时调用。创建后返回房间编号和每个玩家的绑定编号，
        用户需要在网页打开游戏页，然后把编号发回对话完成身份绑定。

        Args:
            players(string): 玩家名字列表，逗号分隔。必须包含"达妮娅"（Bot 自己）作为其中一个玩家。例如 "小明,达妮娅,小红"。
        """
        if not self.uno_enable:
            return json.dumps({"ok": False, "error": "UNO 功能已关闭"}, ensure_ascii=False)
        if self.uno_server is None or not self.uno_server.running:
            return json.dumps({"ok": False, "error": "UNO 服务不可用"}, ensure_ascii=False)
        import asyncio as _asyncio
        from .uno import UnoGame as _UnoGame

        names = [n.strip() for n in str(players or "").split(",") if n.strip()]
        # 若没指定 Bot，默认追加达妮娅
        if not any("达妮娅" in n or "bot" in n.lower() for n in names):
            names.append("达妮娅")
        if not 2 <= len(names) <= 10:
            return json.dumps({"ok": False, "error": "玩家数需 2~10 人"}, ensure_ascii=False)
        # 找到 bot 座位（名字含 达妮娅/bot 的）
        bot_seat = next((i for i, n in enumerate(names) if "达妮娅" in n or "bot" in n.lower()), len(names) - 1)

        # 建房（复用 UnoServer 的逻辑）
        import secrets as _secrets
        room_id = _secrets.token_hex(16)
        game = _UnoGame.new(names, bot_seat=bot_seat, bot_name="达妮娅")
        from .uno_server import UnoRoom as _UnoRoom
        room = _UnoRoom(room_id, game, owner_name=names[0], owner_qq="", bot_seat=bot_seat)
        tokens = self.uno_server._make_room_tokens(room)
        self.uno_server.rooms[room_id] = room

        # 构造给用户的绑定说明
        token_lines = []
        for seat, tok in tokens.items():
            token_lines.append(f"座位 {seat}（{names[seat]}）：{tok}")
        bind_text = "\n".join(token_lines)
        url = f"/uno/{room_id}"  # 前端相对路径（用户需在网页打开）
        return json.dumps({
            "ok": True,
            "room_id": room_id,
            "bot_seat": bot_seat,
            "tokens": tokens,
            "message": (
                f"UNO 房间已创建。请打开网页游戏页，然后在对话中回复你的编号完成绑定：\n"
                f"{bind_text}"
            ),
        }, ensure_ascii=False)

    # ==================== LLM 工具实现 ====================
    async def _get_bot_from_event(self, event: AstrMessageEvent):
        return getattr(event, "bot", None)

    def _check_tool_permission(self, event: AstrMessageEvent) -> str | None:
        """检查工具调用权限，只有管理员可以调用好友管理工具。返回 None 表示有权限，否则返回拒绝提示。"""
        try:
            sender_id = str(event.get_sender_id() or "")
        except Exception:
            sender_id = ""
        if sender_id and sender_id in self.admin_ids:
            return None
        # 没有配置管理员时，默认拒绝（避免任何人都能操作）
        return "抱歉，你没有权限执行这个操作。只有管理员才能管理好友列表和好友申请。"

    @filter.llm_tool(name="friend_list")
    async def tool_friend_list(self, event: AstrMessageEvent) -> str:
        """获取当前 QQ 账号的好友列表，返回每个好友的 QQ 号和昵称。当用户想知道自己有哪些好友、或者想找某个好友时调用。"""
        denied = self._check_tool_permission(event)
        if denied:
            return denied
        bot = await self._get_bot_from_event(event)
        if not bot:
            return "当前平台不支持好友列表"
        try:
            ret = await bot.call_action("get_friend_list")
            if not ret:
                return "好友列表为空"
            lines = [f"好友列表（共{len(ret)}人）："]
            for f in ret[:50]:
                uid = f.get("user_id", "?")
                nick = f.get("nickname", "") or f.get("remark", "") or "未知"
                lines.append(f"{uid} - {nick}")
            if len(ret) > 50:
                lines.append(f"...还有 {len(ret)-50} 个好友")
            return "\n".join(lines)
        except Exception as e:
            return f"获取好友列表失败: {e}"

    @filter.llm_tool(name="friend_delete")
    async def tool_friend_delete(self, event: AstrMessageEvent, user_id: str = "") -> str:
        """删除指定 QQ 号的好友。当用户明确要求删除某个好友时调用。注意：删除是不可逆操作，需谨慎。

        Args:
            user_id(string): 要删除的好友 QQ 号。
        """
        denied = self._check_tool_permission(event)
        if denied:
            return denied
        if not user_id:
            return "请提供要删除的好友 QQ 号"
        bot = await self._get_bot_from_event(event)
        if not bot:
            return "当前平台不支持"
        try:
            await bot.call_action("delete_friend", user_id=int(user_id))
            return f"已删除好友 {user_id}"
        except Exception as e:
            return f"删除失败: {e}"

    @filter.llm_tool(name="friend_stranger_info")
    async def tool_friend_stranger_info(self, event: AstrMessageEvent, user_id: str = "") -> str:
        """查询某个 QQ 号的陌生人信息（昵称、性别、年龄）。当用户想了解某个 QQ 号是谁时调用。

        Args:
            user_id(string): 要查询的 QQ 号。
        """
        denied = self._check_tool_permission(event)
        if denied:
            return denied
        if not user_id:
            return "请提供要查询的 QQ 号"
        bot = await self._get_bot_from_event(event)
        if not bot:
            return "当前平台不支持"
        try:
            ret = await bot.call_action("get_stranger_info", user_id=int(user_id), no_cache=False)
            if ret:
                uid = ret.get("user_id", user_id)
                nick = ret.get("nickname", "未知")
                sex_map = {"male": "男", "female": "女", "unknown": "未知"}
                sex = sex_map.get(ret.get("sex", "unknown"), "未知")
                age = ret.get("age", "未知")
                return f"QQ: {uid}\n昵称: {nick}\n性别: {sex}\n年龄: {age}"
            return f"未找到用户 {user_id} 的信息"
        except Exception as e:
            return f"查询失败: {e}"

    @filter.llm_tool(name="friend_pending_requests")
    async def tool_friend_pending_requests(self, event: AstrMessageEvent) -> str:
        """查看当前待处理的好友申请列表（包含申请人 QQ、验证消息、flag）。当用户问有没有人加她、或者想处理好友申请时调用。"""
        denied = self._check_tool_permission(event)
        if denied:
            return denied
        if not self._pending_friend_requests:
            return "当前没有待处理的好友申请"
        lines = ["待处理好友申请："]
        for flag, info in self._pending_friend_requests.items():
            lines.append(f"QQ: {info['uid']} | 验证: {info['comment']} | flag: {flag}")
        return "\n".join(lines)

    @filter.llm_tool(name="friend_accept")
    async def tool_friend_accept(self, event: AstrMessageEvent, flag: str = "", remark: str = "") -> str:
        """同意指定的好友申请。当用户决定同意某个好友申请时调用。

        Args:
            flag(string): 好友申请的 flag 值，从 friend_pending_requests 获取。留空则同意最近一次申请。
            remark(string): 可选，给对方设置的备注名。
        """
        denied = self._check_tool_permission(event)
        if denied:
            return denied
        if not flag:
            flag = self._last_friend_flag
        if not flag:
            return "最近没有好友申请"
        bot = await self._get_bot_from_event(event)
        if not bot:
            return "当前平台不支持"
        try:
            params = {"flag": flag, "approve": True}
            if remark:
                params["remark"] = remark
            await bot.call_action("set_friend_add_request", **params)
            self._pending_friend_requests.pop(flag, None)
            return f"已同意好友申请 (flag={flag})"
        except Exception as e:
            return f"操作失败: {e}"

    @filter.llm_tool(name="friend_reject")
    async def tool_friend_reject(self, event: AstrMessageEvent, flag: str = "", reason: str = "") -> str:
        """拒绝指定的好友申请。当用户决定拒绝某个好友申请时调用。

        Args:
            flag(string): 好友申请的 flag 值，从 friend_pending_requests 获取。留空则拒绝最近一次申请。
            reason(string): 可选，拒绝理由。
        """
        denied = self._check_tool_permission(event)
        if denied:
            return denied
        if not flag:
            flag = self._last_friend_flag
        if not flag:
            return "最近没有好友申请"
        bot = await self._get_bot_from_event(event)
        if not bot:
            return "当前平台不支持"
        try:
            params = {"flag": flag, "approve": False}
            if reason:
                params["remark"] = reason
            await bot.call_action("set_friend_add_request", **params)
            self._pending_friend_requests.pop(flag, None)
            return f"已拒绝好友申请 (flag={flag})"
        except Exception as e:
            return f"操作失败: {e}"

    # ==================== 0. 已读不回 / 回复时机 ====================
    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message_read_no_reply(self, event: AstrMessageEvent):
        """收到消息时决定是否回复、延迟多久。支持 LLM 决策或概率模式。

        时序 + 合并策略：
        - AstrBot 同一会话的消息并发进入 pipeline（create_task），但 agent 阶段
          有 session_lock_manager 保证 LLM 串行，历史在锁内加载/保存。
        - 本方法用 session 锁把同一 session 的消息串行化，保证按到达顺序放行。
        - 消息合并：若 A 正在延迟等待时 B 到达，B 会打断 A。A 放行时会把 B 的文本
          合并到自己的 message_str，B 则调用 stop_event 不单独回复。这样主智能体
          只回复一次，且能看到 A+B 的完整内容。
        """
        if not self.read_no_reply_enable:
            return
        if not self._platform_allowed(event, self.read_no_reply_platforms):
            return

        is_group = bool(event.get_group_id())
        if is_group and not self.read_no_reply_group:
            return
        if not is_group and not self.read_no_reply_private:
            return

        session_id = event.get_group_id() if is_group else event.get_sender_id()
        if not session_id:
            return

        msg_text = (event.message_str or "").strip()

        # 把当前消息存入最近消息缓存（供 LLM 决策时参考上下文）
        self._append_recent_message(session_id, event.get_sender_id() or "?", msg_text, event.created_at)

        # 命令永远立即回复（操作指令必须即时响应）
        if msg_text.startswith("/"):
            return

        lock = self._session_locks.setdefault(session_id, asyncio.Lock())
        delay_evt = self._delay_events.setdefault(session_id, asyncio.Event())
        merge_buf = self._merge_buffers.setdefault(session_id, [])

        # ★ 先打断上一条消息可能正在进行的延迟等待（在获取锁之前）。
        #   这样即使上一条还持有锁，它的 wait_for 也会立刻返回，释放锁。
        delay_evt.set()

        async with lock:
            # 检查是否有被合并的消息（上一条被打断时把后续消息暂存到了 merge_buf）
            if merge_buf:
                # 缓冲里的消息比当前消息先发，所以放在前面
                merged = "\n".join(merge_buf)
                event.message_str = f"{merged}\n{msg_text}" if msg_text else merged
                logger.info(f"[humanizer] 合并消息 session={session_id} 合并后={event.message_str[:80]!r}")
                merge_buf.clear()

            # 重置事件，供本次延迟使用
            delay_evt.clear()

            if self.read_no_reply_mode == "llm":
                delay, reason = await self._llm_decide_reply(event, event.message_str, session_id)
                if delay is None:
                    if self.read_no_reply_llm_fallback and self._probability_should_delay():
                        delay = self._sample_delay()
                        logger.info(f"[humanizer] 缓回(LLM失败→概率延迟) session={session_id} delay={delay:.1f}s msg={msg_text[:50]!r}")
                    else:
                        delay = 0
                        logger.info(f"[humanizer] 缓回(LLM失败→立即) session={session_id} msg={msg_text[:50]!r}")
                else:
                    if delay > 0:
                        logger.info(f"[humanizer] 缓回(LLM延迟) session={session_id} delay={delay:.1f}s reason={reason!r} msg={msg_text[:50]!r}")
                    else:
                        logger.info(f"[humanizer] 缓回(LLM立即) session={session_id} reason={reason!r} msg={msg_text[:50]!r}")
            else:
                if self._probability_should_delay():
                    delay = self._sample_delay()
                    logger.info(f"[humanizer] 缓回(概率延迟) session={session_id} delay={delay:.1f}s msg={msg_text[:50]!r}")
                else:
                    delay = 0
                    logger.info(f"[humanizer] 缓回(概率立即) session={session_id} msg={msg_text[:50]!r}")

            if delay > 0:
                # 可中断的延迟：下一条消息到达会 set 事件，提前结束等待
                interrupted = False
                try:
                    await asyncio.wait_for(delay_evt.wait(), timeout=min(delay, 600))
                    interrupted = True  # 被新消息打断
                except asyncio.TimeoutError:
                    pass  # 正常等待完毕
                if interrupted:
                    # 被新消息打断：把当前消息（含已合并的文本）存入合并缓冲，
                    # 让下一条（正在等锁的）消息携带本消息一起回复。
                    # 当前消息先发，所以插到缓冲前面。
                    merge_buf.insert(0, event.message_str)
                    logger.info(f"[humanizer] 被打断→消息合并到下一条 session={session_id} msg={event.message_str[:50]!r}")
                    # 当前消息不回复（stop_event），由下一条消息合并后统一回复
                    event.stop_event()
                    return
                # 正常等待完毕，放行回复

    def _probability_should_delay(self) -> bool:
        """概率模式：按时间段随机决定是否延迟回复。返回 True=延迟。"""
        now_hour = time.localtime().tm_hour
        day_start, day_end = self.read_no_reply_day_hours
        # 白天延迟概率低，深夜延迟概率高
        prob = self.read_no_reply_prob_day if day_start <= now_hour < day_end else self.read_no_reply_prob_night
        return random.random() < prob

    def _append_recent_message(self, session_id: str, sender_id: str, text: str, ts: float) -> None:
        """把一条消息追加到会话的最近消息缓存（环形，最多保留 history_count 条）。"""
        if not text:
            return
        buf = self._recent_messages.setdefault(session_id, [])
        buf.append((sender_id, text, ts))
        max_len = max(self.read_no_reply_llm_history_count, 1)
        # 多保留一些，避免频繁截断；取最近 max_len*2 条
        if len(buf) > max_len * 2:
            del buf[:-max_len * 2]

    def _format_recent_history(self, session_id: str, current_text: str) -> str:
        """格式化最近聊天记录供 LLM 参考。返回多行字符串，可能为空。"""
        count = self.read_no_reply_llm_history_count
        if count <= 0:
            return ""
        buf = self._recent_messages.get(session_id)
        if not buf:
            return ""
        # 取最近 count 条（当前消息已在 buf 末尾）
        recent = buf[-count:]
        lines = []
        for sender, text, ts in recent:
            # 用相对时间更直观：显示 HH:MM
            try:
                t = time.localtime(ts)
                tstr = f"{t.tm_hour:02d}:{t.tm_min:02d}"
            except Exception:
                tstr = "--:--"
            # 标记发送者
            if sender == "__self__":
                who = "我"
            elif sender in self.admin_ids:
                who = "管理员"
            else:
                who = "对方"
            lines.append(f"[{tstr}] {who}: {text}")
        return "\n".join(lines)

    async def _llm_decide_reply(self, event: AstrMessageEvent, msg_text: str, session_id: str) -> tuple[float | None, str]:
        """调用 LLM 判断延迟多久回复。返回 (delay_seconds, reason)。失败返回 (None, "")。"""
        try:
            provider = await self._get_provider(event)
            if provider is None:
                return None, ""
            text_chat = getattr(provider, "text_chat", None)
            if not callable(text_chat):
                return None, ""

            now = time.localtime()
            time_str = f"{now.tm_hour:02d}:{now.tm_min:02d}"

            # 最近聊天记录（含时间戳、发送者）
            history_text = self._format_recent_history(session_id, msg_text)
            history_block = ""
            if history_text:
                history_block = f"\n最近聊天记录：\n{history_text}\n"

            prompt = (
                f"当前时间: {time_str}\n"
                f"{history_block}"
                f"当前收到的消息: {msg_text}\n"
                f"请输出 JSON。"
            )

            response = await asyncio.wait_for(
                self._call_text_chat(text_chat, prompt),
                timeout=self.read_no_reply_llm_timeout,
            )
            decision = self._parse_llm_decision(response)
            if decision is None:
                logger.info(f"[humanizer] LLM决策解析失败 session={session_id} raw={str(response)[:200]!r}")
                return None, ""
            delay = float(decision.get("delay_seconds", 0))
            reason = decision.get("reason", "")
            logger.info(f"[humanizer] LLM决策 session={session_id} delay={delay}s reason={reason!r}")
            return delay, reason
        except asyncio.TimeoutError:
            logger.info(f"[humanizer] LLM决策超时 session={session_id}")
            return None, ""
        except Exception as e:
            logger.info(f"[humanizer] LLM决策异常 session={session_id} error={e}")
            return None, ""

    async def _get_provider(self, event: AstrMessageEvent, provider_id: str = ""):
        """复用 astrbot 的 LLM provider。优先用指定 provider_id，否则用当前会话默认。

        Args:
            event: 消息事件
            provider_id: 指定的 provider id，留空则用 read_no_reply 的配置，再回退到会话默认。
        """
        context = getattr(self, "context", None) or getattr(self, "_context", None)
        if context is None:
            return None
        # 指定 provider ID（参数优先，其次 read_no_reply 配置）
        target_id = provider_id or self.read_no_reply_llm_provider_id
        if target_id:
            getter = getattr(context, "get_provider_by_id", None)
            if callable(getter):
                try:
                    provider = getter(target_id)
                    if inspect.isawaitable(provider):
                        provider = await provider
                    if provider is not None:
                        return provider
                except Exception:
                    pass
        # 否则用当前会话默认 provider
        getter = getattr(context, "get_using_provider", None)
        if not callable(getter):
            return None
        umo = getattr(event, "unified_msg_origin", None)
        for args, kwargs in [((), {"umo": umo}), ((umo,), {}), ((), {})]:
            try:
                provider = getter(*args, **kwargs)
                if inspect.isawaitable(provider):
                    provider = await provider
                if provider is not None:
                    return provider
            except TypeError:
                continue
            except Exception:
                break
        return None

    @staticmethod
    async def _call_text_chat(text_chat, prompt: str, system_prompt: str = READ_NO_REPLY_LLM_SYSTEM_PROMPT) -> str:
        """调用 provider.text_chat，兼容不同签名。"""
        attempts = [
            {"prompt": prompt, "contexts": [], "system_prompt": system_prompt},
            {"prompt": prompt, "context": [], "system_prompt": system_prompt},
            {"prompt": prompt},
        ]
        for kwargs in attempts:
            try:
                response = text_chat(**kwargs)
                if inspect.isawaitable(response):
                    response = await response
                if response is None:
                    continue
                for attr in ("completion_text", "text", "content", "message"):
                    val = getattr(response, attr, None)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
                if isinstance(response, dict):
                    for key in ("completion_text", "text", "content", "message"):
                        val = response.get(key)
                        if isinstance(val, str) and val.strip():
                            return val.strip()
                if isinstance(response, str):
                    return response.strip()
            except TypeError:
                continue
        return ""

    @staticmethod
    def _parse_llm_decision(text: str) -> dict | None:
        """从 LLM 输出中解析 JSON 决策（含 delay_seconds 字段）。"""
        if not text:
            return None
        # 去掉可能的代码块包裹
        text = re.sub(r"^```(?:json)?\s*", "", text.strip(), flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
        # 尝试直接解析
        try:
            data = json.loads(text)
            if isinstance(data, dict) and "delay_seconds" in data:
                return data
        except Exception:
            pass
        # 尝试提取 JSON 片段
        match = re.search(r"\{[^{}]*\"delay_seconds\"[^{}]*\}", text, re.DOTALL)
        if match:
            try:
                data = json.loads(match.group())
                if isinstance(data, dict) and "delay_seconds" in data:
                    return data
            except Exception:
                pass
        return None

    @staticmethod
    def _parse_tts_decision(text: str) -> dict | None:
        """从 LLM 输出中解析 TTS 决策 JSON（含 use_voice 字段）。"""
        if not text:
            return None
        text = re.sub(r"^```(?:json)?\s*", "", text.strip(), flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
        try:
            data = json.loads(text)
            if isinstance(data, dict) and "use_voice" in data:
                return data
        except Exception:
            pass
        match = re.search(r"\{[^{}]*\"use_voice\"[^{}]*\}", text, re.DOTALL)
        if match:
            try:
                data = json.loads(match.group())
                if isinstance(data, dict) and "use_voice" in data:
                    return data
            except Exception:
                pass
        return None

    def _build_voice_catalog(self) -> str:
        """把参考音频库格式化成文本目录，供 LLM 选择母版。"""
        files = self._refs_scan_files()
        meta = self._refs_load_meta()
        default = self._refs_default()
        lines = []
        for name in files:
            info = meta.get(name, {})
            desc = info.get("desc", "") if isinstance(info, dict) else ""
            line = f"- {name}"
            if desc:
                line += f"：{desc}"
            if name == default:
                line += "（默认）"
            lines.append(line)
        return "\n".join(lines) if lines else "（无可用参考音频）"

    def _validate_spk(self, spk: str) -> str:
        """校验 LLM 选出的参考音频文件名，非法则回退默认。"""
        spk = (spk or "").strip()
        if not spk:
            return ""
        files = set(self._refs_scan_files())
        # 允许带或不带 .wav
        candidate = spk if spk.endswith(".wav") else f"{spk}.wav"
        if candidate in files:
            return candidate
        if spk in files:
            return spk
        # 非法：回退默认
        return self._refs_default()

    async def _llm_decide_tts(self, event: AstrMessageEvent, reply_text: str, session_id: str) -> dict | None:
        """调用 LLM 判断这条回复是否用语音、以及用哪个参考音色做母版。

        返回 {"use_voice": bool, "spk_audio_prompt": str, "reason": str}；
        失败返回 None（表示不干预，交回官方概率）。
        """
        try:
            provider = await self._get_provider(event, self.tts_decide_llm_provider_id)
            if provider is None:
                return None
            text_chat = getattr(provider, "text_chat", None)
            if not callable(text_chat):
                return None

            now = time.localtime()
            time_str = f"{now.tm_hour:02d}:{now.tm_min:02d}"

            # 历史记录（用 read_no_reply 的历史缓存，复用已有数据）
            history_text = self._format_recent_history(session_id, "")
            history_block = ""
            if history_text:
                history_block = f"\n最近聊天记录：\n{history_text}\n"

            # 参考音色目录（把整个音频库展开给 LLM 选择）
            voice_catalog = self._build_voice_catalog()

            prompt = (
                f"当前时间: {time_str}\n"
                f"{history_block}"
                f"可用参考音色（spk_audio_prompt 从下面选一个文件名）：\n{voice_catalog}\n"
                f"达妮娅准备回复的内容: {reply_text}\n"
                f"请输出 JSON。"
            )

            response = await asyncio.wait_for(
                self._call_text_chat(text_chat, prompt, TTS_DECIDE_LLM_SYSTEM_PROMPT),
                timeout=self.tts_decide_llm_timeout,
            )
            decision = self._parse_tts_decision(response)
            if decision is None:
                logger.info(f"[humanizer] TTS决策解析失败 session={session_id} raw={str(response)[:150]!r}")
                return None

            use_voice = bool(decision.get("use_voice", False))
            spk = self._validate_spk(decision.get("spk_audio_prompt") or decision.get("spk") or "")
            reason = decision.get("reason", "")
            logger.info(
                f"[humanizer] TTS决策 session={session_id} use_voice={use_voice} "
                f"spk={spk!r} reason={reason!r} reply={reply_text[:40]!r}"
            )
            return {"use_voice": use_voice, "spk_audio_prompt": spk, "reason": reason}
        except asyncio.TimeoutError:
            logger.info(f"[humanizer] TTS决策超时 session={session_id}")
            return None
        except Exception as e:
            logger.info(f"[humanizer] TTS决策异常 session={session_id} error={e}")
            return None

    async def _apply_tts_decision(self, event: AstrMessageEvent, use_voice: bool) -> None:
        """把 TTS 决策写入 session 级状态，供官方 result_decorate 的 TTS 逻辑读取。

        原理：官方 TTS 决策里会调 `SessionServiceManager.should_process_tts_request(event)`，
        它读取 session 的 `session_service_config.tts_enabled`。我们提前写入这个值，
        就能让官方逻辑按我们的 LLM 决策走（true=语音，false=文字）。
        """
        if SessionServiceManager is None:
            return
        session_id = getattr(event, "unified_msg_origin", None)
        if not session_id:
            return
        try:
            await SessionServiceManager.set_tts_status_for_session(session_id, use_voice)
        except Exception as e:
            logger.info(f"[humanizer] 写 TTS 决策状态失败 session={session_id} error={e}")

    # ==================== 1. 分段延迟 + 去除尾随句号 ====================
    @filter.on_decorating_result()
    async def on_decorating_trim_period(self, event: AstrMessageEvent):
        """为每次发送单独延迟，并在发送前去掉 LLM 回复尾随标点。

        延迟（delay.enable + delay.platforms）与去除尾随句号/拆行
        （trim.enable + trim.platforms）是两个独立开关。
        TTS 语音决策（tts_decide.enable）由 LLM 判断是否用语音回复。
        """
        result = event.get_result()
        if result is None:
            return

        # 每条消息开始前清空上一轮选定的 TTS 母版，避免残留到本条（非语音/决策失败时回退默认）
        _tts_spk_ctxvar.set("")

        # ---- TTS 语音回复决策：LLM 判断是否用语音 ----
        if (
            self.tts_decide_enable
            and self.tts_decide_mode == "llm"
            and self._platform_allowed(event, self.tts_decide_platforms)
            and result.is_llm_result()
        ):
            # 提取当前回复文本（决策在 trim 之前，用原始 chain 的 Plain 文本）
            chain = result.chain or []
            reply_text = "".join(
                comp.text for comp in chain if isinstance(comp, Plain)
            ).strip()
            if reply_text:
                session_id = getattr(event, "unified_msg_origin", None) or ""
                # 用缓存避免同一会话短时间频繁调用 LLM
                cached = self._tts_decision_cache.get(session_id)
                if cached and (time.time() - cached[0]) < self._tts_decision_cache_ttl:
                    decision = cached[1]
                    logger.info(
                        f"[humanizer] TTS决策(缓存) session={session_id} "
                        f"use_voice={decision.get('use_voice')} spk={decision.get('spk_audio_prompt')!r}"
                    )
                else:
                    decision = await self._llm_decide_tts(event, reply_text, session_id)
                    if decision is not None:
                        self._tts_decision_cache[session_id] = (time.time(), decision)
                # None 表示 LLM 失败/超时：保守回退为"不语音"（避免官方默认 true 反而语音）。
                # 决策成功则写入 session 状态 + 母版。
                if decision is None:
                    logger.info(f"[humanizer] TTS决策失败回退不语音 session={session_id}")
                    _tts_spk_ctxvar.set("")
                    await self._apply_tts_decision(event, False)
                else:
                    use_voice = bool(decision.get("use_voice", False))
                    # 把选定的母版写入任务上下文，供 ProviderIndexTTS.get_audio 读取
                    spk = decision.get("spk_audio_prompt") or ""
                    _tts_spk_ctxvar.set(spk if use_voice else "")
                    await self._apply_tts_decision(event, use_voice)

        # ---- 延迟：独立开关 + 平台白名单 ----
        if (
            self.delay_enable
            and self._platform_allowed(event, self.delay_platforms)
            and result.is_llm_result()
        ):
            is_group = bool(event.get_group_id())
            should_delay = (
                self.delay_enable_group if is_group else self.delay_enable_private
            )
            if should_delay and not event.get_extra("_humanizer_send_wrapped", False):
                original_send = event.send

                async def delayed_send(message_chain, *args, **kwargs):
                    text = self._extract_chain_text(message_chain)
                    delay = self._sample_delay()
                    if self.delay_per_char > 0 and text:
                        delay += min(len(text) * self.delay_per_char, self.delay_max)
                    await asyncio.sleep(delay)
                    # 把机器人发出的消息也存入历史缓存，让后续 LLM 决策能看到"我"说了什么
                    if text:
                        sid = event.get_group_id() or event.get_sender_id()
                        if sid:
                            self._append_recent_message(sid, "__self__", text, time.time())
                    return await original_send(message_chain, *args, **kwargs)

                event.send = delayed_send
                event.set_extra("_humanizer_send_wrapped", True)

        # ---- 去除尾随句号 + 拆行：独立开关 + 平台白名单 ----
        if not self.trim_enable:
            return
        if not self._platform_allowed(event, self.trim_platforms):
            return

        # 只处理 LLM 结果，不处理命令回复
        if not result.is_llm_result():
            return

        chain = result.chain
        if not chain:
            return

        # 如果只处理纯文本，检查 chain 是否全是 Plain
        if self.trim_plain_only:
            if not all(isinstance(c, Plain) for c in chain):
                return

        # 把含换行的 Plain 拆成多个独立 Plain，并去掉每个 Plain 末尾的句号
        trailing_re = re.compile(r"[.。！!？?\s]+$")
        new_chain = []
        for comp in chain:
            if isinstance(comp, Plain):
                # 处理所有换行符（\n、\r、\r\n、多个连续换行）
                parts = [p.strip() for p in re.split(r"[\r\n]+", comp.text)]
                for part in parts:
                    if not part:
                        continue
                    if self.trim_trailing_period:
                        part = trailing_re.sub("", part)
                    if part:
                        new_chain.append(Plain(part))
            else:
                new_chain.append(comp)
        result.chain = new_chain

    # ==================== 3. 加群请求处理 ====================
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def on_group_request(self, event: AstrMessageEvent):
        """监听加群请求事件（OneBot v11 request_type=group）。"""
        if not self.group_request_enable:
            return
        try:
            await self._handle_group_request(event)
        except Exception as e:
            logger.error(f"[humanizer] 处理加群请求时出错: {e}", exc_info=True)

    async def _handle_group_request(self, event: AstrMessageEvent):
        if self.group_request_mode == "off":
            return

        raw = getattr(event.message_obj, "raw_message", None)
        if not raw or not isinstance(raw, dict):
            return
        if raw.get("post_type") != "request":
            return
        if raw.get("request_type") != "group":
            return

        flag = raw.get("flag", "")
        group_id = raw.get("group_id")
        user_id = raw.get("user_id")
        sub_type = raw.get("sub_type", "")  # add / invite
        comment = raw.get("comment", "")

        bot = getattr(event, "bot", None)
        if not bot or not flag:
            return

        if self.group_request_mode == "auto_accept":
            try:
                await bot.call_action(
                    "set_group_add_request",
                    flag=flag,
                    sub_type=sub_type or "add",
                    approve=True,
                )
                logger.info(f"[humanizer] 自动同意加群请求 群:{group_id} 申请人:{user_id}")
            except Exception as e:
                logger.error(f"[humanizer] 自动同意加群失败: {e}")

        elif self.group_request_mode == "auto_reject":
            try:
                await bot.call_action(
                    "set_group_add_request",
                    flag=flag,
                    sub_type=sub_type or "add",
                    approve=False,
                    reason="",
                )
                logger.info(f"[humanizer] 自动拒绝加群请求 群:{group_id} 申请人:{user_id}")
            except Exception as e:
                logger.error(f"[humanizer] 自动拒绝加群失败: {e}")

        elif self.group_request_mode == "notify_admin":
            msg = (
                f"收到加群请求\n"
                f"群号: {group_id}\n"
                f"申请人: {user_id}\n"
                f"类型: {'邀请入群' if sub_type == 'invite' else '申请入群'}\n"
                f"验证: {comment}\n"
                f"同意: /approve_group {flag} {sub_type}\n"
                f"拒绝: /reject_group {flag} {sub_type}"
            )
            logger.info(f"[humanizer] {msg}")
            for admin in self.admin_ids:
                try:
                    await bot.call_action(
                        "send_private_msg",
                        user_id=int(admin),
                        message=msg,
                    )
                except Exception:
                    pass

    # ==================== 4. 好友申请处理 ====================
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def on_friend_request(self, event: AstrMessageEvent):
        """监听好友申请事件（OneBot v11 request_type=friend）。"""
        if not self.friend_request_enable:
            return
        try:
            await self._handle_friend_request(event)
        except Exception as e:
            # 好友申请事件绝对不能抛异常，否则 AstrBot 会把错误消息发给申请人（非好友），导致发送失败
            logger.error(f"[humanizer] 处理好友申请时出错: {e}", exc_info=True)

    async def _handle_friend_request(self, event: AstrMessageEvent):
        raw = getattr(event.message_obj, "raw_message", None)
        if not raw or not isinstance(raw, dict):
            return
        if raw.get("post_type") != "request":
            return
        if raw.get("request_type") != "friend":
            return

        uid = str(raw.get("user_id", "?"))
        comment = raw.get("comment", "") or ""
        flag_val = raw.get("flag", "")
        self._last_friend_flag = flag_val
        self._pending_friend_requests[flag_val] = {
            "uid": uid,
            "comment": comment,
            "flag": flag_val,
        }

        bot = getattr(event, "bot", None)
        if not bot:
            return

        if self.friend_request_mode == "auto":
            # 自动同意，不回复申请人（非好友无法发送）
            try:
                await bot.call_action("set_friend_add_request", flag=flag_val, approve=True)
                logger.info(f"[humanizer] 自动同意好友申请: {uid} 验证消息: {comment}")
                self._pending_friend_requests.pop(flag_val, None)
            except Exception as e:
                if self._is_no_such_request_error(e):
                    logger.info(f"[humanizer] 好友申请已过期（已被处理）: {uid}")
                    self._pending_friend_requests.pop(flag_val, None)
                else:
                    logger.error(f"[humanizer] 自动同意好友申请失败: {uid} error={e}")
            return

        # manual 或 llm 模式都需要通知管理员
        if self.friend_request_mode == "llm":
            decision = await self._llm_decide_friend_request(uid, comment)
            if decision == "accept":
                try:
                    await bot.call_action("set_friend_add_request", flag=flag_val, approve=True)
                    logger.info(f"[humanizer] LLM同意好友申请: {uid} 验证消息: {comment}")
                    self._pending_friend_requests.pop(flag_val, None)
                    return
                except Exception as e:
                    if self._is_no_such_request_error(e):
                        logger.info(f"[humanizer] 好友申请已过期（已被处理）: {uid}")
                        self._pending_friend_requests.pop(flag_val, None)
                        return
                    logger.error(f"[humanizer] LLM同意好友申请失败: {uid} error={e}")
            elif decision == "reject":
                try:
                    await bot.call_action("set_friend_add_request", flag=flag_val, approve=False)
                    logger.info(f"[humanizer] LLM拒绝好友申请: {uid} 验证消息: {comment}")
                    self._pending_friend_requests.pop(flag_val, None)
                    return
                except Exception as e:
                    if self._is_no_such_request_error(e):
                        logger.info(f"[humanizer] 好友申请已过期（已被处理）: {uid}")
                        self._pending_friend_requests.pop(flag_val, None)
                        return
                    logger.error(f"[humanizer] LLM拒绝好友申请失败: {uid} error={e}")
            # decision == "ask" 或 LLM 失败 → 通知管理员

        # 通知管理员
        await self._notify_admins_friend_request(bot, uid, comment, flag_val)

    async def _llm_decide_friend_request(self, uid: str, comment: str) -> str:
        """LLM 判断是否同意好友申请。返回 accept/reject/ask。失败返回 ask。"""
        try:
            provider = await self._get_provider_by_id(self.friend_request_llm_provider_id)
            if provider is None:
                return "ask"
            text_chat = getattr(provider, "text_chat", None)
            if not callable(text_chat):
                return "ask"

            prompt = f"申请人QQ: {uid}\n验证消息: {comment}\n请输出JSON。"
            response = await asyncio.wait_for(
                self._call_text_chat(text_chat, prompt, FRIEND_REQUEST_LLM_SYSTEM_PROMPT),
                timeout=self.friend_request_llm_timeout,
            )
            decision = self._parse_friend_decision(response)
            return decision or "ask"
        except (asyncio.TimeoutError, Exception):
            return "ask"

    async def _get_provider_by_id(self, provider_id: str):
        """获取指定 provider，空则用默认。"""
        context = getattr(self, "context", None) or getattr(self, "_context", None)
        if context is None:
            return None
        if provider_id:
            getter = getattr(context, "get_provider_by_id", None)
            if callable(getter):
                try:
                    provider = getter(provider_id)
                    if inspect.isawaitable(provider):
                        provider = await provider
                    if provider is not None:
                        return provider
                except Exception:
                    pass
        getter = getattr(context, "get_using_provider", None)
        if not callable(getter):
            return None
        for args, kwargs in [((), {}), (("default",), {})]:
            try:
                provider = getter(*args, **kwargs)
                if inspect.isawaitable(provider):
                    provider = await provider
                if provider is not None:
                    return provider
            except TypeError:
                continue
            except Exception:
                break
        return None

    @staticmethod
    def _parse_friend_decision(text: str) -> str | None:
        """从 LLM 输出解析好友申请决策。"""
        if not text:
            return None
        text = re.sub(r"^```(?:json)?\s*", "", text.strip(), flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                d = str(data.get("decision", "")).lower()
                if d in ("accept", "reject", "ask"):
                    return d
        except Exception:
            pass
        match = re.search(r'"decision"\s*:\s*"(accept|reject|ask)"', text, re.IGNORECASE)
        if match:
            return match.group(1).lower()
        # 关键词兜底
        low = text.lower()
        if "reject" in low or "拒绝" in text:
            return "reject"
        if "accept" in low or "同意" in text:
            return "accept"
        return None

    async def _notify_admins_friend_request(self, bot, uid: str, comment: str, flag_val: str):
        """给所有管理员发私聊通知好友申请。"""
        msg = (
            f"收到好友申请\n"
            f"申请人: {uid}\n"
            f"验证消息: {comment}\n"
            f"同意: /accept_friend {flag_val}\n"
            f"拒绝: /reject_friend {flag_val}"
        )
        logger.info(f"[humanizer] {msg}")
        for admin in self.admin_ids:
            try:
                await bot.call_action(
                    "send_private_msg",
                    user_id=int(admin),
                    message=msg,
                )
            except Exception:
                pass

    @staticmethod
    def _is_no_such_request_error(e: Exception) -> bool:
        """判断异常是否为'No such request'（好友申请已过期/已被处理）。"""
        # ActionFailed 的消息在 result.message / result.wording 里
        result = getattr(e, "result", None)
        for attr in ("message", "wording"):
            val = getattr(result, attr, None)
            if val and "No such request" in str(val):
                return True
        # 兜底：直接看 str
        if "No such request" in str(e):
            return True
        return False

    @filter.command("accept_friend")
    async def cmd_accept_friend(self, event: AstrMessageEvent, flag: str = "", remark: str = ""):
        """同意好友申请 用法: /accept_friend [flag值] [备注名]"""
        bot = getattr(event, "bot", None)
        if not bot:
            yield event.plain_result("当前平台不支持")
            return
        if not flag:
            flag = self._last_friend_flag
        if not flag:
            yield event.plain_result("最近未收到好友申请")
            return
        try:
            params = {"flag": flag, "approve": True}
            if remark:
                params["remark"] = remark
            await bot.call_action("set_friend_add_request", **params)
            self._pending_friend_requests.pop(flag, None)
            yield event.plain_result(f"已同意好友申请 (flag={flag})")
        except Exception as e:
            if self._is_no_such_request_error(e):
                # 请求已过期或已被处理，检查对方是否已是好友
                pending = self._pending_friend_requests.get(flag)
                uid = pending.get("uid") if pending else ""
                already_friend = False
                if uid:
                    try:
                        friend_list = await bot.call_action("get_friend_list") or []
                        already_friend = any(str(f.get("user_id")) == str(uid) for f in friend_list)
                    except Exception:
                        pass
                self._pending_friend_requests.pop(flag, None)
                if already_friend:
                    yield event.plain_result(f"该好友申请已被处理（{uid} 已经是你的好友了）")
                else:
                    yield event.plain_result(
                        f"好友申请已过期或不存在 (flag={flag})\n"
                        f"可能原因：申请已在QQ客户端处理、或请求列表已刷新。\n"
                        f"请让对方重新发送好友申请。"
                    )
            else:
                yield event.plain_result(f"操作失败: {e}")

    @filter.command("reject_friend")
    async def cmd_reject_friend(self, event: AstrMessageEvent, flag: str = "", reason: str = ""):
        """拒绝好友申请 用法: /reject_friend [flag值] [拒绝理由]"""
        bot = getattr(event, "bot", None)
        if not bot:
            yield event.plain_result("当前平台不支持")
            return
        if not flag:
            flag = self._last_friend_flag
        if not flag:
            yield event.plain_result("最近未收到好友申请")
            return
        try:
            params = {"flag": flag, "approve": False}
            if reason:
                params["remark"] = reason
            await bot.call_action("set_friend_add_request", **params)
            self._pending_friend_requests.pop(flag, None)
            yield event.plain_result(f"已拒绝好友申请 (flag={flag})")
        except Exception as e:
            if self._is_no_such_request_error(e):
                self._pending_friend_requests.pop(flag, None)
                yield event.plain_result(
                    f"好友申请已过期或不存在 (flag={flag})\n"
                    f"可能已被处理或请求列表已刷新。"
                )
            else:
                yield event.plain_result(f"操作失败: {e}")

    @filter.command("friend_request_mode")
    async def cmd_friend_request_mode(self, event: AstrMessageEvent, mode: str = ""):
        """设置好友申请处理模式 用法: /friend_request_mode manual|auto|llm|status"""
        if not mode or mode == "status":
            yield event.plain_result(f"好友申请处理模式: {self.friend_request_mode}")
            return
        if mode in ("manual", "auto", "llm"):
            self.friend_request_mode = mode
            yield event.plain_result(f"好友申请处理模式已设为: {mode}")
        else:
            yield event.plain_result("用法: /friend_request_mode manual|auto|llm|status")

    @filter.command("judge_friend")
    async def cmd_judge_friend(self, event: AstrMessageEvent, qq: str = "", comment: str = ""):
        """用 LLM 判断一个好友申请是否该同意（用于重判/测试）。用法: /judge_friend <QQ号> <验证消息>"""
        if not qq:
            yield event.plain_result("用法: /judge_friend <QQ号> <验证消息>")
            return
        decision = await self._llm_decide_friend_request(qq, comment)
        reason_map = {"accept": "建议同意", "reject": "建议拒绝", "ask": "拿不准，建议手动决定"}
        yield event.plain_result(
            f"申请人: {qq}\n验证消息: {comment}\nLLM判断: {reason_map.get(decision, decision)}"
        )

    # ==================== 辅助方法 ====================
    def _sample_delay(self) -> float:
        """采样一次发送延迟（秒）。支持三角/对数正态/混合分布。

        真实人类回复延迟特征：
        - 多数在 1-3 秒（思考+打字）
        - 偶尔较长（走神、被打断）
        - 分布右偏，众数偏低
        对数正态和混合分布比对称的三角分布更自然。
        """
        dist = self.delay_distribution
        if dist == "lognormal":
            delay = random.lognormvariate(self.delay_lognormal_mu, self.delay_lognormal_sigma)
            return max(self.delay_min, min(delay, self.delay_max))
        if dist == "mixed":
            # 小概率触发长延迟（走神/被打断）
            if random.random() < self.delay_mixed_long_prob:
                return random.uniform(self.delay_mixed_long_min, self.delay_mixed_long_max)
            delay = random.lognormvariate(self.delay_lognormal_mu, self.delay_lognormal_sigma)
            return max(self.delay_min, min(delay, self.delay_max))
        # 默认三角分布
        return random.triangular(self.delay_min, self.delay_max, self.delay_peak)

    @staticmethod
    def _platform_name(event: AstrMessageEvent) -> str:
        """返回 platform_meta.name（小写）。取不到返回空字符串。"""
        meta = getattr(event, "platform_meta", None)
        if meta is None:
            return ""
        name = getattr(meta, "name", "") or ""
        return str(name).strip().lower()

    def _platform_allowed(self, event: AstrMessageEvent, whitelist: list[str]) -> bool:
        """判断当前事件所在平台是否在指定白名单内。空列表或含 "*" 表示所有平台。"""
        if not whitelist or "*" in whitelist:
            return True
        name = self._platform_name(event)
        if not name:
            return False
        return name in {str(x).strip().lower() for x in whitelist}

    @staticmethod
    def _is_aiocqhttp(event: AstrMessageEvent) -> bool:
        """兼容旧判断：是否 aiocqhttp(QQ) 平台。"""
        meta = getattr(event, "platform_meta", None)
        if meta is None:
            return False
        name = getattr(meta, "name", "") or ""
        return "aiocqhttp" in name.lower()

    @staticmethod
    def _extract_chain_text(message_chain) -> str:
        """从本次待发送的消息链提取文本，分段发送时通常只含一个分段。"""
        if message_chain is None:
            return ""
        # MessageChain 对象用 .chain 访问组件列表；也兼容直接传 list 的情况
        components = getattr(message_chain, "chain", message_chain)
        if not components:
            return ""
        return "".join(
            component.text
            for component in components
            if isinstance(component, Plain)
        )


def _patch_mattermost_voice_send() -> bool:
    """Monkey-patch MattermostClient.send_message_chain，让 TTS 语音（Record）保留 mp3 内嵌播放。

    背景：Mattermost 没有"语音消息"，语音只能以文件附件形式发送，但官方文件预览器
    支持 MP3/M4A 内嵌播放。框架默认把 Record 用 convert_to_file_path() 强制转回 wav，
    且 Python mimetypes 把 .wav 识别成 audio/x-wav，导致移动端降级成"下载文件"。
    这里在插件内覆盖发送逻辑（纯插件方案，不改框架源码，升级 astrbot 不受影响）。
    """
    try:
        import mimetypes
        from pathlib import Path as _Path

        from astrbot.api.message_components import (
            ActionRow,
            At,
            File,
            Image,
            Plain,
            Record,
            Reply,
            Video,
        )
        from astrbot.core.platform.sources.mattermost.client import (
            MattermostClient,
        )
        from astrbot.core.utils.media_utils import detect_image_mime_type_async

        async def _patched_send_message_chain(self, channel_id, message_chain):
            text_parts: list[str] = []
            file_ids: list[str] = []
            attachments: list[dict] = []
            root_id: str | None = None

            for row_index, segment in enumerate(message_chain.chain):
                if isinstance(segment, Plain):
                    text_parts.append(segment.text)
                elif isinstance(segment, At):
                    mention_name = str(segment.name or segment.qq or "").strip()
                    if mention_name:
                        text_parts.append(f"@{mention_name}")
                elif isinstance(segment, Reply):
                    if segment.id:
                        root_id = str(segment.id)
                elif isinstance(segment, Image):
                    path = await segment.convert_to_file_path()
                    file_path = _Path(path)
                    file_bytes = await asyncio.to_thread(file_path.read_bytes)
                    mime_type = (
                        await detect_image_mime_type_async(
                            file_bytes, default_mime_type=None
                        )
                        or mimetypes.guess_type(file_path.name)[0]
                    )
                    file_ids.append(
                        await self.upload_file(
                            channel_id,
                            file_bytes,
                            file_path.name,
                            mime_type or "image/jpeg",
                        )
                    )
                elif isinstance(segment, Record):
                    # 语音段：保留原始文件（humanizer 已合成 mp3），
                    # 不再 convert_to_file_path 强制转 wav，避免变成下载文件。
                    path = segment.file or segment.url or segment.path
                    if not path or str(path).startswith(
                        ("http://", "https://", "base64://", "data:")
                    ):
                        path = await segment.convert_to_file_path()
                    file_path = _Path(path)
                    file_bytes = await asyncio.to_thread(file_path.read_bytes)
                    filename = file_path.name
                    mime = mimetypes.guess_type(filename)[0] or "audio/mpeg"
                    file_ids.append(
                        await self.upload_file(
                            channel_id, file_bytes, filename, mime
                        )
                    )
                elif isinstance(segment, File):
                    path = await segment.get_file()
                    filename = segment.name or _Path(path).name
                    file_path = _Path(path)
                    file_bytes = await asyncio.to_thread(file_path.read_bytes)
                    file_ids.append(
                        await self.upload_file(
                            channel_id,
                            file_bytes,
                            filename,
                            mimetypes.guess_type(filename)[0]
                            or "application/octet-stream",
                        )
                    )
                elif isinstance(segment, Video):
                    path = await segment.convert_to_file_path()
                    filename = _Path(path).name
                    file_path = _Path(path)
                    file_bytes = await asyncio.to_thread(file_path.read_bytes)
                    file_ids.append(
                        await self.upload_file(
                            channel_id,
                            file_bytes,
                            filename,
                            mimetypes.guess_type(filename)[0]
                            or "application/octet-stream",
                        )
                    )
                elif isinstance(segment, ActionRow):
                    attachments.append(
                        self._build_action_row_attachment(segment, row_index)
                    )
                else:
                    logger.debug(
                        "Mattermost send_message_chain skipped unsupported segment: %s",
                        segment.type,
                    )

            return await self.create_post(
                channel_id,
                "".join(text_parts).strip(),
                file_ids=file_ids or None,
                root_id=root_id,
                props={"attachments": attachments} if attachments else None,
            )

        MattermostClient.send_message_chain = _patched_send_message_chain
        logger.info(
            "[humanizer] 已 patch MattermostClient.send_message_chain：语音段保留 mp3 内嵌播放"
        )
        return True
    except Exception as exc:
        logger.warning(
            "[humanizer] patch MattermostClient.send_message_chain 失败: %s", exc
        )
        return False
