"""UNO 游戏服务（跑在 astrbot_plugin_humanizer 插件进程内）。

职责：
1. 通过 aiohttp 暴露 /uno/* HTTP API，供 private-chat BFF 反代。
2. 管理内存中的 UNO 房间（room_id -> UnoRoom）。
3. agent 出牌：调用 LLM 让 agent 决策出哪张牌。
4. 记忆桥接：房间结束 / agent 出牌时，写入 memory_companion 长期记忆，
   并同步 private_companion 的「外部活动」状态，让 QQ 里的 agent 也知道。

设计要点：
- 房间不持久化（进程重启即清空），但「游戏结束」的记忆会持久写入。
- 多人房间：支持 2~10 人；非 agent 席位由网页玩家操作，agent 席位由 LLM 自动出牌。
- agent 手牌对网页玩家不可见（只显示张数），实现信息不对称。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aiohttp import web

from . import uno
from .uno import UnoGame, UnoPlayer, UnoCard

try:
    from astrbot.api import logger as logger
except Exception:
    logger = logging.getLogger("astrbot.plugins.humanizer.uno")

PLUGIN_NAME = "astrbot_plugin_humanizer"
UNO_PORT_DEFAULT = 6340

# agent 出牌 LLM 超时（秒）
AGENT_MOVE_TIMEOUT = 60
# agent 出牌后的闲聊/评论 LLM 超时（秒）
AGENT_CHAT_TIMEOUT = 60


def _llm_response_text(response: Any) -> str:
    return str(getattr(response, "completion_text", "") or "").strip()


class UnoRoom:
    """一个 UNO 房间。"""

    def __init__(
        self,
        room_id: str,
        game: UnoGame,
        *,
        owner_name: str = "",
        owner_qq: str = "",
        bot_seat: int,
    ):
        self.room_id = room_id
        self.game = game
        self.owner_name = owner_name
        self.owner_qq = owner_qq
        self.bot_seat = bot_seat
        self.created_at = time.time()
        self.last_activity_at = time.time()
        # 网页会话身份（BFF 注入的可信 username）
        self.web_user = ""
        # 绑定 token：seat -> {"token": str, "expires_at": float}
        self.bind_tokens: dict[int, dict[str, Any]] = {}
        # 房间内聊天记录（含 agent 出牌评论），用于记忆摘录
        self.messages: list[dict[str, Any]] = []
        self.lock = asyncio.Lock()
        # agent 是否正在思考（防止并发触发）
        self.agent_thinking = False
        # 跨局统计（同房间保留，reset 不清空）
        self.total_games: int = 0                       # 总对局数
        self.win_count: dict[str, int] = {}             # 玩家标识 -> 胜场数
        self.streak: dict[str, int] = {}                # 玩家标识 -> 当前连胜数
        self.last_winner_id: str = ""                   # 上一局赢家标识（用于判连胜）

    def touch(self) -> None:
        self.last_activity_at = time.time()

    def bot_player(self) -> UnoPlayer:
        return self.game.player(self.bot_seat)

    def record_win(self, winner_seat: int) -> None:
        """记录一局胜利，更新计次与连胜。"""
        winner = self.game.player(winner_seat)
        # 用绑定身份作为统计键，未绑定用座位+名字
        key = winner.bound_user_id or f"seat:{winner.seat}:{winner.name}"
        self.total_games += 1
        self.win_count[key] = self.win_count.get(key, 0) + 1
        # 连胜：同一人连续赢则 +1，否则重置为 1
        if self.last_winner_id == key:
            self.streak[key] = self.streak.get(key, 0) + 1
        else:
            # 上一局赢家连胜中断
            if self.last_winner_id and self.last_winner_id in self.streak:
                # 连胜中断保留历史最大连胜？这里只保留当前连胜，中断即清零他人
                pass
            self.streak = {key: self.streak.get(key, 0) + 1}
            self.last_winner_id = key

    def stats_snapshot(self) -> dict[str, Any]:
        """返回跨局统计，供前端显示。"""
        return {
            "total_games": self.total_games,
            "win_count": dict(self.win_count),
            "streak": dict(self.streak),
            "last_winner_id": self.last_winner_id,
        }


class UnoServer:
    """UNO 房间服务 + HTTP 接口。"""

    def __init__(self, plugin: Any, *, host: str = "127.0.0.1", port: int = UNO_PORT_DEFAULT):
        self.plugin = plugin
        self.context = plugin.context
        self.host = host
        self.requested_port = port
        self.port = port
        self.rooms: dict[str, UnoRoom] = {}
        self._runner: web.AppRunner | None = None
        self._site: web.BaseSite | None = None
        # 房间超时清理（无活动 30 分钟销毁）
        self.idle_timeout = 1800

    # ------------------------------------------------------------------
    # 身份解析（单用户自托管：网页 owner 与主人 QQ 是同一人）
    # ------------------------------------------------------------------
    @property
    def owner_qq(self) -> str:
        """主人 QQ 号：从 humanizer 插件的 admin_ids 取第一个。

        单用户自托管系统里，网页聊天（webchat 的 CHAT_USERNAME）和 QQ
        端的 admin 是同一人。记忆系统按 user_id（QQ 号）归属，因此用
        admin QQ 号作为网页用户记忆归属的锚点，用户全程无需手填身份。
        """
        admin_ids = getattr(self.plugin, "admin_ids", None)
        if isinstance(admin_ids, (list, tuple)) and admin_ids:
            return str(admin_ids[0]).strip()
        return ""

    @property
    def owner_name(self) -> str:
        """主人名字（用于记忆 content 里的称呼）。"""
        return "主人"

    def _web_user(self, request: web.Request) -> str:
        """从请求头取 BFF 注入的可信身份。客户端无法伪造（BFF 覆盖）。

        BFF 现在注入的是「当前登录用户的 canonical username」（多用户
        场景下每个登录 key 对应一个 username）。若 username 配置为 QQ 号，
        则与 QQ 端 sender_id 天然一致，记忆、战绩、人格统一归到同一个人。
        """
        return str(request.headers.get("X-Uno-User") or "").strip()

    # ------------------------------------------------------------------
    # 绑定 token
    # ------------------------------------------------------------------
    BIND_TOKEN_TTL = 300  # 5 分钟

    def _generate_bind_token(self) -> str:
        """生成一次性绑定编号，格式 UNO-XXXX-XXXX（4+4 大写字母数字）。"""
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 去掉易混淆的 I/O/0/1
        def block(n: int) -> str:
            return "".join(secrets.choice(alphabet) for _ in range(n))
        return f"UNO-{block(4)}-{block(4)}"

    def _make_room_tokens(self, room: UnoRoom) -> dict[int, str]:
        """为房间内每个非 bot 座位生成 token，返回 seat -> token。"""
        tokens: dict[int, str] = {}
        for p in room.game.players:
            if p.is_bot:
                continue
            token = self._generate_bind_token()
            room.bind_tokens[p.seat] = {
                "token": token,
                "expires_at": time.time() + self.BIND_TOKEN_TTL,
                "bound_user_id": "",
            }
            tokens[p.seat] = token
        return tokens

    def _find_room_by_token(self, token: str) -> UnoRoom | None:
        """用 token 反查房间（token 全局唯一，逐个房间查找）。"""
        token = token.strip().upper()
        for room in self.rooms.values():
            for entry in room.bind_tokens.values():
                if entry.get("token") == token:
                    return room
        return None

    def _consume_bind_token(self, room: UnoRoom, token: str, user_id: str, name: str) -> dict[str, Any]:
        """消费一次性 token，把 (token) 绑定到 (user_id)。返回座位信息。"""
        token = token.strip().upper()
        now = time.time()
        async_hint = None  # 本方法在 lock 内调用，同步
        for seat, entry in list(room.bind_tokens.items()):
            if entry.get("token") != token:
                continue
            if entry.get("expires_at", 0) <= now:
                raise ValueError("绑定编号已过期，请重新生成")
            if entry.get("bound_user_id"):
                raise ValueError("该编号已被使用")
            # 防止同一 user 重复绑多个座位
            for other_seat, other_entry in room.bind_tokens.items():
                if other_entry.get("bound_user_id") == user_id and other_seat != seat:
                    raise ValueError("这个身份已经绑定了其他座位")
            player = room.game.player(seat)
            player.bound_user_id = user_id
            player.bound_name = name or player.name
            entry["bound_user_id"] = user_id
            # token 用后即失效（从 dict 移除，防止重放）
            room.bind_tokens.pop(seat, None)
            return {"seat": seat, "name": player.name}
        raise ValueError("绑定编号无效或已使用")

    def _token_state(self, room: UnoRoom, seat: int) -> dict[str, Any]:
        """返回某座位的绑定状态，供网页轮询。"""
        player = room.game.player(seat)
        entry = room.bind_tokens.get(seat)
        return {
            "seat": seat,
            "bound": player.is_bound,
            "bound_user_id": player.bound_user_id if player.is_bound else "",
            "bound_name": player.bound_name if player.is_bound else "",
            "token": entry.get("token") if entry else "",
            "expires_at": entry.get("expires_at", 0) if entry else 0,
        }

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._runner is not None and self._site is not None

    async def start(self) -> None:
        if self.running:
            return
        app = self._build_app()
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        last_error = None
        for candidate in range(self.requested_port, self.requested_port + 10):
            site = web.TCPSite(self._runner, self.host, candidate)
            try:
                await site.start()
            except OSError as exc:
                last_error = exc
                continue
            self._site = site
            self.port = candidate
            logger.info("[UNO] 服务已监听 http://%s:%s", self.host, self.port)
            return
        raise RuntimeError(f"UNO 无法监听端口 {self.requested_port}: {last_error}")

    async def stop(self) -> None:
        site, runner = self._site, self._runner
        self._site = None
        self._runner = None
        if site is not None:
            await site.stop()
        if runner is not None:
            await runner.cleanup()

    def _build_app(self) -> web.Application:
        app = web.Application(middlewares=[self._error_middleware])
        app.router.add_get("/uno/health", self._health)
        app.router.add_get("/uno/persona", self._persona_info)
        app.router.add_post("/uno/new", self._new_room)
        app.router.add_post("/uno/bind", self._bind)
        app.router.add_get("/uno/{room_id}/state", self._state)
        app.router.add_post("/uno/{room_id}/play", self._play)
        app.router.add_post("/uno/{room_id}/draw", self._draw)
        app.router.add_post("/uno/{room_id}/rematch", self._rematch)
        app.router.add_post("/uno/{room_id}/close", self._close)
        app.router.add_post("/uno/{room_id}/add_ai", self._add_ai)
        app.router.add_post("/uno/{room_id}/add_human", self._add_human)
        app.router.add_post("/uno/{room_id}/chat", self._chat)
        app.router.add_post("/uno/{room_id}/join", self._join)
        return app

    @web.middleware
    async def _error_middleware(self, request: web.Request, handler: Any) -> web.StreamResponse:
        try:
            return await handler(request)
        except web.HTTPException as exc:
            return web.json_response(
                {"status": "error", "message": exc.text or exc.reason},
                status=exc.status,
            )
        except (ValueError, RuntimeError) as exc:
            return web.json_response({"status": "error", "message": str(exc)}, status=400)
        except Exception as exc:
            logger.warning("[UNO] 请求处理失败: %s", exc, exc_info=True)
            return web.json_response({"status": "error", "message": "服务内部错误"}, status=500)

    # ------------------------------------------------------------------
    # 记忆桥接
    # ------------------------------------------------------------------
    def _memory_bridge(self) -> Any | None:
        for name in (
            "data.plugins.astrbot_plugin_memory_companion.main",
            "astrbot_plugin_memory_companion.main",
        ):
            module = sys.modules.get(name)
            getter = getattr(module, "get_memory_companion_bridge", None) if module else None
            if callable(getter):
                bridge = getter()
                if bridge is not None:
                    return bridge
        return None

    def _private_companion_api(self) -> Any | None:
        for name in (
            "data.plugins.astrbot_plugin_private_companion.main",
            "astrbot_plugin_private_companion.main",
        ):
            module = sys.modules.get(name)
            getter = getattr(module, "get_private_companion_api", None) if module else None
            if callable(getter):
                api = getter()
                if api is not None:
                    return api
        return None

    async def _record_game_memory(self, room: UnoRoom, result_text: str) -> None:
        """每局结束后，为每个「已绑定」的真人玩家分别写长期记忆。

        身份归属：绑定的玩家用 bound_user_id（QQ 号或 webchat username）作为
        user_id；未绑定的游客座位跳过（不写记忆）。

        idempotency_key 带局数，保证「再来一局」后每局都能写入（不被去重）。
        """
        bridge = self._memory_bridge()
        if bridge is None:
            return

        # 收集所有已绑定的真人玩家
        bound_players = [
            p for p in room.game.players
            if not p.is_bot and p.is_bound and p.bound_user_id
        ]
        if not bound_players:
            logger.debug("[UNO] 无已绑定玩家，跳过长期记忆")
            return

        external_writer = getattr(bridge, "record_external_memory", None)
        recorder = getattr(bridge, "record_shared_experience", None)

        game_no = room.total_games  # 当前是第几局（record_win 已 +1）
        stats = room.stats_snapshot()

        for p in bound_players:
            user_id = p.bound_user_id
            user_name = p.bound_name or p.name
            per_user_text = result_text  # 每人都记一份（含各自参与的事实）
            try:
                if callable(external_writer):
                    await external_writer(
                        user_id=user_id,
                        content=per_user_text,
                        summary=f"UNO 第 {game_no} 局",
                        memory_type="shared_experience",
                        source_plugin=PLUGIN_NAME,
                        tags=["uno", "game", "shared_experience"],
                        metadata={
                            "game": "uno",
                            "room_id": room.room_id,
                            "seat": p.seat,
                            "game_no": game_no,
                            "winner": result_text,
                            "stats": stats,
                        },
                        idempotency_key=f"uno:{room.room_id}:{user_id}:game{game_no}",
                    )
                    logger.info("[UNO] 已写入长期记忆(external_memory) user=%s 第%d局", user_id, game_no)
                    continue
                if callable(recorder):
                    await recorder(
                        content=per_user_text,
                        experience_type="uno",
                        user_id=user_id,
                        user_name=user_name,
                        scope="private",
                        session_id=f"uno:{room.room_id}",
                        platform="webchat",
                        source_plugin=PLUGIN_NAME,
                        metadata={
                            "game": "uno",
                            "room_id": room.room_id,
                            "seat": p.seat,
                            "game_no": game_no,
                            "stats": stats,
                        },
                    )
                    logger.info("[UNO] 已写入长期记忆(shared_experience) user=%s 第%d局", user_id, game_no)
            except Exception as exc:
                logger.debug("[UNO] 为 user=%s 写记忆失败: %s", user_id, exc)

    async def _notify_companion_activity(self, room: UnoRoom, phase: str) -> None:
        """同步 private_companion 的「外部活动」状态，让主动引擎/生活场景感知。"""
        api = self._private_companion_api()
        if api is None:
            return
        activity_id = f"uno:{room.room_id}"
        try:
            if phase == "ended":
                notifier = getattr(api, "notify_external_activity_ended", None)
                if callable(notifier):
                    notifier(activity_id)
                return
            method = (
                "notify_external_activity_started"
                if phase == "started"
                else "notify_external_activity_updated"
            )
            notifier = getattr(api, method, None)
            if callable(notifier):
                notifier(
                    activity_id,
                    user_id=room.owner_qq,
                    kind="shared_game",
                    label="正在和大家玩 UNO",
                    source_plugin=PLUGIN_NAME,
                    ttl_seconds=1800,
                    metadata={"room_id": room.room_id, "game": "uno"},
                )
        except Exception as exc:
            logger.debug("[UNO] 同步陪伴活动失败: %s", exc)

    # ------------------------------------------------------------------
    # agent 出牌决策（LLM）
    # ------------------------------------------------------------------
    async def _agent_move(self, room: UnoRoom, *, bot_seat: int | None = None) -> dict[str, Any]:
        """让某个 Bot 决策出哪张牌。返回 play/draw 动作参数。

        bot_seat 指定哪个 Bot 出牌（默认主 agent = room.bot_seat）。
        其他 AI 玩家（凑人头）也走这里，但不带人格（只做规则决策）。
        """
        game = room.game
        if bot_seat is None:
            bot_seat = room.bot_seat
        bot = game.player(bot_seat)
        playable = game.playable_indices(bot_seat)
        is_primary = bot_seat == room.bot_seat

        provider = self.context.get_using_provider()
        if provider is None or not callable(getattr(provider, "text_chat", None)):
            # 无 LLM 时退化为：优先出第一张可出的牌，否则抽牌
            if playable:
                card = bot.hand[playable[0]]
                color = random_color() if card.is_wild else ""
                return {"action": "play", "index": playable[0], "color": color}
            return {"action": "draw"}

        hand_desc = "\n".join(
            f"[{i}] {card.symbol} {card.color}" for i, card in enumerate(bot.hand)
        )
        top = game.top_card
        top_desc = f"{top.symbol}（实际颜色 {game.active_color}）"
        playable_desc = "\n".join(
            f"[{i}] {bot.hand[i].symbol} {bot.hand[i].color}" for i in playable
        ) or "（无可出的牌，需要抽牌）"

        # 叠加态提示
        stack_hint = ""
        if game.pending_draw > 0:
            stack_hint = (
                f"⚠️ 当前有 +牌叠加待处理：累计需抽 {game.pending_draw} 张，"
                f"叠加链类型是 {game.stack_kind}。"
                f"你可以出 {'+4' if game.stack_kind == '+4' else '+2 或 +4'} 继续叠加，"
                f"也可以选择 draw 直接抽 {game.pending_draw} 张断掉。"
            )
        if game.pending_skip > 0:
            stack_hint += f"\n⚠️ 当前有 skip 待响应：你可以出 skip 继续叠，或 draw 接受被跳过。"

        # 完整友好局面（玩家构成、轮到谁、各人剩余手牌、最近动作）
        state_desc = self._friendly_state(room)

        if is_primary:
            # 主 agent 带人格
            persona = await self._agent_system_prompt(room)
            system_prompt = (
                f"{persona}\n\n"
                "你正在和朋友们玩 UNO，现在轮到你出牌。你只能根据当前手牌和牌面"
                "做出一个合法出牌决定。只输出 JSON，不要输出任何其他内容。"
            )
        else:
            # 其他 AI 玩家：不带人格，纯规则决策
            system_prompt = (
                "你是一个 UNO 玩家，现在轮到你出牌。你只能根据当前手牌和牌面"
                "做出一个合法出牌决定。只输出 JSON，不要输出任何其他内容。"
            )
        prompt = (
            f"当前牌局状态：\n{state_desc}\n\n"
            f"当前顶牌：{top_desc}\n"
            f"你的手牌：\n{hand_desc}\n\n"
            f"当前可出的牌（下标）：\n{playable_desc}\n\n"
            f"{stack_hint}\n\n"
            "请决定：出牌（play）还是抽牌（draw）。"
            '输出 JSON：{"action":"play","index":下标,"color":"颜色"} 或 {"action":"draw"}。\n'
            "规则：\n"
            "1. 出的牌必须颜色相同或符号相同。\n"
            "2. 出万能牌（wildcard）或 +4 时，color 字段必须填写你要指定的颜色"
            "（只能是 red/yellow/green/blue 之一），不能留空。\n"
            "3. 出普通彩色牌时 color 字段可以留空（会自动用牌的颜色）。\n"
            "4. 有 +牌叠加时只能出对应的 +牌或选择 draw 断掉。\n"
            "5. 有 skip 待响应时只能出 skip 或选择 draw 接受跳过。\n"
            "6. 如果没牌可出就必须 draw。尽量打出策略上有利的牌。"
        )
        try:
            response = await asyncio.wait_for(
                provider.text_chat(prompt=prompt, system_prompt=system_prompt),
                timeout=AGENT_MOVE_TIMEOUT,
            )
        except Exception as exc:
            logger.debug("[UNO] agent 出牌决策失败，退化: %s", exc)
            if playable:
                card = bot.hand[playable[0]]
                return {"action": "play", "index": playable[0], "color": random_color() if card.is_wild else ""}
            return {"action": "draw"}

        text = _llm_response_text(response)
        decision = _parse_agent_json(text)
        if not decision:
            if playable:
                card = bot.hand[playable[0]]
                return {"action": "play", "index": playable[0], "color": random_color() if card.is_wild else ""}
            return {"action": "draw"}

        action = str(decision.get("action", "")).lower()
        if action == "draw":
            return {"action": "draw"}
        if action == "play":
            idx = decision.get("index")
            try:
                idx = int(idx)
            except (TypeError, ValueError):
                idx = -1
            if idx in playable:
                color = str(decision.get("color") or "")
                if color not in uno.COLORS:
                    color = ""
                if color == "" and bot.hand[idx].is_wild:
                    color = random_color()
                return {"action": "play", "index": idx, "color": color}
        # 非法决策退化为第一张可出牌
        if playable:
            card = bot.hand[playable[0]]
            return {"action": "play", "index": playable[0], "color": random_color() if card.is_wild else ""}
        return {"action": "draw"}

    def _friendly_state(self, room: UnoRoom) -> str:
        """构建一段人类可读、LLM 能准确理解的牌局状态描述。

        包含：玩家数、每个玩家的名字/身份、当前轮到谁、顶牌、叠加态、
        上一手事件（从 messages 提取最近出牌）。避免 LLM 误判局面。
        """
        game = room.game
        lines = []
        # 玩家构成
        players = game.players
        human_names = [p.name for p in players if not p.is_bot]
        bot_names = [p.name for p in players if p.is_bot]
        lines.append(
            f"本局共有 {len(players)} 名玩家。"
            f"人类玩家：{'、'.join(human_names) or '无'}；"
            f"AI 玩家（Bot）：{'、'.join(bot_names) or '无'}。"
        )
        # 当前轮到谁
        cur = game.player(game.current_seat)
        turn_hint = "你" if cur.is_bot else cur.name
        lines.append(f"当前轮到：{cur.name}（{'你' if cur.is_bot else '对方'}）。")
        # 顶牌
        top = game.top_card
        top_color = game.active_color or top.color
        lines.append(f"当前弃牌堆顶牌：{top.symbol}，实际生效颜色为 {top_color}。")
        # 叠加态
        if game.pending_draw > 0:
            lines.append(f"⚠️ 有 +牌叠加待处理：累计需抽 {game.pending_draw} 张（{game.stack_kind} 链）。")
        if game.pending_skip > 0:
            lines.append(f"⚠️ 有 skip 待响应。")
        # 各玩家手牌数
        for p in players:
            who = "你" if p.is_bot else p.name
            lines.append(f"{who} 剩余手牌：{p.card_count} 张。")
        # 最近几手（从 messages 提取）
        recent_events = []
        for m in room.messages[-12:]:
            role = m.get("role", "")
            text = str(m.get("text") or "").strip()
            if text and ("出" in text or "抽" in text or "skip" in text.lower() or "UNO" in text):
                who = "你" if role == "bot" else "对方"
                recent_events.append(f"{who}{text}")
        if recent_events:
            lines.append("最近动作：" + "；".join(recent_events[-6:]) + "。")
        return "\n".join(lines)

    async def _resolve_persona(self, room: UnoRoom) -> object:
        """按会话解析 agent 的 persona 对象（含 persona_id 和 system_prompt）。

        返回 None 表示解析失败。
        """
        session_hint = room.web_user or room.owner_qq or ""
        platform = "webchat" if room.web_user else "aiocqhttp"
        return await self._resolve_persona_by_hint(session_hint, platform)

    async def _resolve_persona_by_hint(self, session_hint: str, platform: str) -> object:
        """按会话标识解析 persona 对象（底层实现）。"""
        manager = getattr(self.context, "persona_manager", None)
        if manager is None:
            return None

        # 优先按会话解析
        try:
            resolver = getattr(manager, "resolve_selected_persona", None)
            if callable(resolver):
                resolved = await resolver(
                    umo=session_hint,
                    conversation_persona_id=None,
                    platform_name=platform,
                    provider_settings=None,
                )
                persona = resolved[1] if isinstance(resolved, (tuple, list)) else resolved
                if persona is not None:
                    return persona
        except Exception as exc:
            logger.debug("[UNO] 解析会话人格失败: %s", exc)

        # 回退默认人格
        try:
            getter = getattr(manager, "get_default_persona_v3", None)
            if callable(getter):
                try:
                    value = getter(session_hint)
                except TypeError:
                    value = getter()
                if value is not None:
                    return value
        except Exception as exc:
            logger.debug("[UNO] 读默认人格失败: %s", exc)
        return None

    async def _agent_system_prompt(self, room: UnoRoom) -> str:
        """按会话解析 agent 的人格 system_prompt（而非硬编码「达妮娅」）。"""
        persona = await self._resolve_persona(room)
        text = self._persona_text(persona) if persona is not None else ""
        if text:
            return text
        return "你正在和朋友玩 UNO，保持自然、有真实情感。"

    async def _agent_display_name(self, room: UnoRoom) -> str:
        """获取 agent 的显示名（人格名，非硬编码「达妮娅」）。"""
        persona = await self._resolve_persona(room)
        if persona is None:
            return "AI 玩家"
        name = self._persona_name(persona)
        return name or "AI 玩家"

    @staticmethod
    def _persona_text(persona: object) -> str:
        if isinstance(persona, dict):
            return str(persona.get("prompt") or persona.get("system_prompt") or "")
        return str(
            getattr(persona, "prompt", "")
            or getattr(persona, "system_prompt", "")
        )

    @staticmethod
    def _persona_name(persona: object) -> str:
        """从 persona 对象提取显示名（persona_id / name），失败返回空。"""
        raw = None
        if isinstance(persona, dict):
            raw = persona.get("persona_id") or persona.get("id") or persona.get("name")
        else:
            raw = (
                getattr(persona, "persona_id", None)
                or getattr(persona, "name", None)
                or getattr(persona, "id", None)
            )
        if raw:
            name = str(raw).strip()
            if name.lower() in ("default", "默认"):
                return ""
            return name
        return ""

    async def _agent_chat(self, room: UnoRoom, event_desc: str) -> str:
        """agent 出牌后生成一句自然评论（可选，失败静默）。"""
        provider = self.context.get_using_provider()
        if provider is None or not callable(getattr(provider, "text_chat", None)):
            return ""
        state_desc = self._friendly_state(room)
        try:
            response = await asyncio.wait_for(
                provider.text_chat(
                    prompt=(
                        f"你刚在 UNO 中做出了这个动作：{event_desc}。\n\n"
                        f"当前牌局状态：\n{state_desc}\n\n"
                        "请用你的口吻说一句简短自然的话（30字以内），"
                        "可以提及当前局面或对手，但不要提任何规则说明、不要暴露你的手牌。"
                    ),
                    system_prompt=await self._agent_system_prompt(room),
                ),
                timeout=AGENT_CHAT_TIMEOUT,
            )
        except Exception:
            return ""
        return _llm_response_text(response)[:160]

    # ------------------------------------------------------------------
    # 触发 agent 回合（轮到时自动出牌）
    # ------------------------------------------------------------------
    async def _maybe_trigger_agent(self, room: UnoRoom) -> None:
        """若当前轮到某个 Bot（AI 玩家）且尚未思考，则安排其出牌。

        支持多 AI 玩家：只要 current_seat 是 is_bot 玩家就触发出牌。
        主 agent（bot_seat）出牌后可评论、带人格；其他 AI 玩家只出牌不评论。
        """
        if room.game.is_over:
            return
        cur_player = room.game.player(room.game.current_seat)
        if not cur_player.is_bot:
            return
        if room.agent_thinking:
            return
        room.agent_thinking = True
        try:
            while True:
                await asyncio.sleep(1.5)
                async with room.lock:
                    if room.game.is_over:
                        return
                    cur_player = room.game.player(room.game.current_seat)
                    if not cur_player.is_bot:
                        return
                    bot_seat = cur_player.seat
                    decision = await self._agent_move(room, bot_seat=bot_seat)
                    event_desc = ""
                    if decision.get("action") == "draw":
                        result = room.game.draw(bot_seat)
                        event_desc = "抽了一张牌"
                        room.messages.append({"role": "bot", "text": f"{cur_player.name}（抽牌）", "event": result})
                    else:
                        result = room.game.play(
                            bot_seat,
                            decision["index"],
                            decision.get("color") or "",
                        )
                        card = result.get("card", {})
                        event_desc = f"出了 {card.get('symbol')} {card.get('color')}"
                        room.messages.append({"role": "bot", "text": f"{cur_player.name} {event_desc}", "event": result})
                    room.touch()
                # 只有主 agent（bot_seat）出牌后才评论；其他 AI 玩家不评论
                is_primary = bot_seat == room.bot_seat
                should_comment = is_primary and self._should_comment(room, result)
                if should_comment:
                    comment = await self._agent_chat(room, event_desc)
                    if comment:
                        room.messages.append({"role": "bot", "text": comment, "event": None})
                # 游戏结束写记忆并退出
                if room.game.is_over:
                    await self._finish_game(room)
                    return
                # 若仍轮到某个 bot，继续循环；否则退出
                nxt = room.game.player(room.game.current_seat)
                if not nxt.is_bot:
                    return
                await asyncio.sleep(0.8)
        finally:
            room.agent_thinking = False

    def _should_comment(self, room: UnoRoom, result: dict[str, Any]) -> bool:
        """决定 agent 出牌后是否发表一句评论。

        关键事件（叠加 +牌、被罚抽、出 +4、出万能换色、临近胜利）必评；
        普通出牌约 30% 概率评论，避免每手都说话显得啰嗦。
        """
        import random as _random
        action = result.get("action", "")
        # 罚抽/被跳过的关键事件
        if action in ("draw_penalty", "skipped"):
            return True
        card = result.get("card", {})
        ctype = str(card.get("type") or "")
        # 出 +4 / +2 / 万能换色是值得评论的关键点
        if ctype in ("+4", "+2", "wildcard"):
            return True
        # 手牌只剩 1 张（即将 UNO）也值得说一句
        bot = room.bot_player()
        if len(bot.hand) == 1:
            return True
        # 普通出牌：70% 概率（让 bot 出牌后几乎都有实时感想，而非偶尔才说）
        return _random.random() < 0.7

    async def _finish_game(self, room: UnoRoom) -> None:
        winner = room.game.player(room.game.winner_seat) if room.game.winner_seat is not None else None
        winner_name = winner.name if winner else "未知"
        # 记录跨局统计（计次 + 连胜）
        if room.game.winner_seat is not None:
            room.record_win(room.game.winner_seat)
        # 描述参与玩家（绑定玩家用名字，游客用名字+游客标记）
        human_players = [p for p in room.game.players if not p.is_bot]
        player_desc = "、".join(
            f"{p.name}{'' if p.is_bound else '(游客)'}" for p in human_players
        )
        stats = room.stats_snapshot()
        basic_text = (
            f"Bot 与 {player_desc} 玩了一局 UNO，赢家是 {winner_name}。"
            f"（本房间累计 {stats['total_games']} 局，{winner_name} 当前 {stats['streak'].get(room.game.player(room.game.winner_seat).bound_user_id or '', 0)} 连胜）"
            if winner and room.game.winner_seat is not None
            else f"Bot 与 {player_desc} 玩了一局 UNO，赢家是 {winner_name}。"
        )

        # 用外部 LLM 对整局做一次更丰富的总结（含关键转折、聊天摘录），
        # 再写入记忆，让主 LLM（QQ/网页对话）能更自然地回忆这局。
        summary_text = await self._summarize_game(room, basic_text)

        await self._record_game_memory(room, summary_text or basic_text)
        await self._notify_companion_activity(room, "ended")

    async def _summarize_game(self, room: UnoRoom, basic_text: str) -> str:
        """让 LLM 根据房间聊天记录生成一段自然、有温度的局后总结。

        失败时静默返回空串，由调用方回退到 basic_text。
        """
        provider = self.context.get_using_provider()
        if provider is None or not callable(getattr(provider, "text_chat", None)):
            return ""
        # 取房间内最近的聊天/事件记录（含 agent 出牌评论、玩家聊天）
        transcript_lines = []
        for m in room.messages[-40:]:
            role = "Bot" if m.get("role") == "bot" else "玩家"
            text = str(m.get("text") or "").strip()
            if text:
                transcript_lines.append(f"{role}：{text[:120]}")
        transcript = "\n".join(transcript_lines) or "（无聊天记录）"
        agent_name = await self._agent_display_name(room)
        try:
            response = await asyncio.wait_for(
                provider.text_chat(
                    prompt=(
                        f"一局 UNO 刚刚结束。基本信息：{basic_text}\n\n"
                        f"局内对话/事件摘录：\n{transcript}\n\n"
                        f"请以 {agent_name} 的口吻写一段 2-3 句话的局后感想总结，"
                        "自然、有温度、不说教、不罗列规则。只要正文，不要任何前缀标签。"
                    ),
                    system_prompt=f"你是 {agent_name}，刚和朋友玩完一局 UNO，用自然的口吻回忆这局。",
                ),
                timeout=AGENT_CHAT_TIMEOUT,
            )
        except Exception as exc:
            logger.debug("[UNO] 局后总结生成失败: %s", exc)
            return ""
        text = _llm_response_text(response)
        if not text:
            return ""
        return f"{basic_text} 局后感想：{text[:300]}"

    async def _summarize_room(self, room: UnoRoom) -> str:
        """房间结束时，让 LLM 对整个房间（多局）做一次总结。

        包含：总对局数、每个绑定玩家的胜场/连胜、以及局内聊天摘录。
        失败静默返回空串。
        """
        if room.total_games < 1:
            return ""
        provider = self.context.get_using_provider()
        if provider is None or not callable(getattr(provider, "text_chat", None)):
            return ""
        stats = room.stats_snapshot()
        # 整理各绑定玩家的战绩
        lines = [f"本房间共玩了 {stats['total_games']} 局 UNO。"]
        for p in room.game.players:
            if p.is_bot:
                continue
            key = p.bound_user_id or f"seat:{p.seat}:{p.name}"
            wins = stats["win_count"].get(key, 0)
            streak = stats["streak"].get(key, 0)
            label = p.bound_name or p.name
            lines.append(f"{label}：胜 {wins} 局，当前连胜 {streak} 局")
        # 局内聊天摘录
        transcript_lines = []
        for m in room.messages[-60:]:
            role = "Bot" if m.get("role") == "bot" else "玩家"
            text = str(m.get("text") or "").strip()
            if text and not text.startswith("——"):
                transcript_lines.append(f"{role}：{text[:100]}")
        transcript = "\n".join(transcript_lines) or "（无聊天记录）"
        agent_name = await self._agent_display_name(room)
        try:
            response = await asyncio.wait_for(
                provider.text_chat(
                    prompt=(
                        "一个 UNO 房间刚刚结束。以下是整体战绩：\n"
                        + "\n".join(lines)
                        + f"\n\n房间内对话摘录：\n{transcript}\n\n"
                        f"请以 {agent_name} 的口吻写一段 3-4 句话的房间总结，"
                        "自然、有温度，可以提到整体战绩和难忘的瞬间，"
                        "不要说教、不罗列规则。只要正文，不要任何前缀标签。"
                    ),
                    system_prompt=f"你是 {agent_name}，刚和朋友结束了一整个 UNO 房间，用自然的口吻回顾这段时光。",
                ),
                timeout=AGENT_CHAT_TIMEOUT,
            )
        except Exception as exc:
            logger.debug("[UNO] 房间总结生成失败: %s", exc)
            return ""
        text = _llm_response_text(response)
        return f"本次 UNO 房间结束。\n" + "\n".join(lines) + f"\n总结：{text[:400]}"

    async def _record_room_memory(self, room: UnoRoom, room_text: str) -> None:
        """房间结束时，为每个绑定玩家写一条房间级总结记忆。"""
        if not room_text:
            return
        bridge = self._memory_bridge()
        if bridge is None:
            return
        bound_players = [
            p for p in room.game.players
            if not p.is_bot and p.is_bound and p.bound_user_id
        ]
        if not bound_players:
            return
        external_writer = getattr(bridge, "record_external_memory", None)
        for p in bound_players:
            try:
                if callable(external_writer):
                    await external_writer(
                        user_id=p.bound_user_id,
                        content=room_text,
                        summary=f"UNO 房间总结（共 {room.total_games} 局）",
                        memory_type="shared_experience",
                        source_plugin=PLUGIN_NAME,
                        tags=["uno", "game", "room_summary"],
                        metadata={"game": "uno", "room_id": room.room_id, "kind": "room_summary"},
                        idempotency_key=f"uno:{room.room_id}:{p.bound_user_id}:room",
                    )
                    logger.info("[UNO] 已写入房间总结记忆 user=%s", p.bound_user_id)
            except Exception as exc:
                logger.debug("[UNO] 写房间总结记忆失败 user=%s: %s", p.bound_user_id, exc)

    # ------------------------------------------------------------------
    # HTTP handlers
    # ------------------------------------------------------------------
    async def _health(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "rooms": len(self.rooms)})

    async def _persona_info(self, request: web.Request) -> web.Response:
        """返回当前会话激活的人格名，供前端设置页动态显示（非硬编码达妮娅）。"""
        web_user = self._web_user(request)
        session_hint = web_user or self.owner_qq or ""
        platform = "webchat" if web_user else "aiocqhttp"
        persona = await self._resolve_persona_by_hint(session_hint, platform)
        name = self._persona_name(persona) if persona is not None else ""
        return web.json_response({
            "status": "ok",
            "data": {"agent_name": name or "AI 玩家"},
        })

    async def _new_room(self, request: web.Request) -> web.Response:
        payload = await request.json() if request.can_read_body else {}
        names = payload.get("players") or []
        if not isinstance(names, list) or not 2 <= len(names) <= 10:
            raise ValueError("players 需要 2~10 个玩家名")
        bot_seat = int(payload.get("bot_seat", 1))
        if not 0 <= bot_seat < len(names):
            bot_seat = 1
        # 身份：网页用户身份从 BFF 注入头取；绑定后以回填的 sender_id 为准
        web_user = self._web_user(request)
        owner_name = str(payload.get("owner_name") or names[0] or web_user or self.owner_name)
        owner_qq = str(payload.get("owner_qq") or self.owner_qq)

        # 动态解析 agent 人格名（非硬编码达妮娅）
        session_hint = web_user or owner_qq or ""
        platform = "webchat" if web_user else "aiocqhttp"
        persona = await self._resolve_persona_by_hint(session_hint, platform)
        agent_name = self._persona_name(persona) if persona is not None else "AI 玩家"
        # 若前端在 bot 位置填了具体名字（非默认占位），尊重前端；否则用人格名
        requested_bot_name = str(names[bot_seat] or "").strip()
        if requested_bot_name and requested_bot_name not in ("达妮娅", "AI", "Bot", "bot", "AI玩家"):
            agent_name = requested_bot_name

        room_id = secrets.token_hex(16)
        game = UnoGame.new(names, bot_seat=bot_seat, bot_name=agent_name)
        room = UnoRoom(
            room_id, game,
            owner_name=owner_name,
            owner_qq=owner_qq,
            bot_seat=bot_seat,
        )
        room.web_user = web_user or owner_name
        # 为每个非 bot 座位生成一次性绑定 token
        tokens = self._make_room_tokens(room)
        self.rooms[room_id] = room
        await self._notify_companion_activity(room, "started")
        # 若 agent 先手，触发
        if game.current_seat == bot_seat:
            asyncio.create_task(self._maybe_trigger_agent(room))
        return web.json_response({
            "status": "ok",
            "data": {
                "room_id": room_id,
                "bot_seat": bot_seat,
                "bot_name": agent_name,
                "tokens": tokens,
                "state": game.snapshot(viewer_seat=None),
            },
        })

    async def _bind(self, request: web.Request) -> web.Response:
        """网页填编号绑定：把 token 绑定到 user_id（QQ 号或 webchat username）。

        请求体：{"token": "UNO-XXXX-XXXX", "user_id": "...", "name": "..."}
        - user_id 为空或 "__web__" 时，用 BFF 注入的 X-Uno-User 头作为身份
          （网页端场景，用户无需手填身份）。
        - 服务端用 token 反查房间+座位，消费后绑定。
        """
        payload = await request.json() if request.can_read_body else {}
        token = str(payload.get("token") or "").strip()
        user_id = str(payload.get("user_id") or "").strip()
        name = str(payload.get("name") or "").strip()
        if not token:
            raise ValueError("缺少绑定编号")
        # 网页端身份：user_id 为空或占位时，用 BFF 注入的可信 canonical username。
        # 若 username 配置为 QQ 号，则与 QQ 端 sender_id 对齐，记忆归属一致。
        if not user_id or user_id == "__web__":
            user_id = self._web_user(request)
        if not user_id:
            raise ValueError("缺少用户身份")
        room = self._find_room_by_token(token)
        if room is None:
            raise ValueError("绑定编号无效或已使用")
        async with room.lock:
            result = self._consume_bind_token(room, token, user_id, name)
        room.touch()
        result["room_id"] = room.room_id
        return web.json_response({"status": "ok", "data": result})

    async def _state(self, request: web.Request) -> web.Response:
        room = self._get_room(request)
        seat = self._query_seat(request)
        state = room.game.snapshot(viewer_seat=seat)
        # 附带各座位的绑定状态（供前端轮询）
        if seat is not None:
            state["my_bind"] = self._token_state(room, seat)
        # 附带跨局统计（计次 + 连胜）
        state["stats"] = room.stats_snapshot()
        # 附带房间内聊天/事件流（前端据此同步 agent 主动感想）
        # 用 last_seen_message_id 增量拉取，避免每次全量重发
        after = request.query.get("after")
        after_id = -1  # 缺省/无法解析时从头返回（含 id=0），与前端「初始 -1」语义一致
        if after:
            try:
                after_id = int(after)
            except (TypeError, ValueError):
                after_id = -1
        new_messages = [
            {"id": idx, "role": m.get("role", "system"), "text": m.get("text", "")}
            for idx, m in enumerate(room.messages)
            if idx > after_id
        ]
        state["messages"] = new_messages
        state["message_count"] = len(room.messages)
        return web.json_response({"status": "ok", "data": state})

    async def _play(self, request: web.Request) -> web.Response:
        room = self._get_room(request)
        payload = await request.json()
        seat = int(payload.get("seat", -1))
        index = int(payload.get("index", -1))
        color = str(payload.get("color") or "")
        async with room.lock:
            if room.game.current_seat == room.bot_seat:
                raise ValueError("现在轮到 Bot 出牌")
            result = room.game.play(seat, index, color)
            room.touch()
            card = result.get("card", {})
            room.messages.append({
                "role": "user",
                "text": f"出了 {card.get('symbol')} {card.get('color')}",
                "event": result,
            })
        # 出牌后检查是否轮到 agent
        asyncio.create_task(self._maybe_trigger_agent(room))
        if room.game.is_over:
            await self._finish_game(room)
        return web.json_response({"status": "ok", "data": result})

    async def _draw(self, request: web.Request) -> web.Response:
        room = self._get_room(request)
        payload = await request.json()
        seat = int(payload.get("seat", -1))
        async with room.lock:
            if room.game.current_seat == room.bot_seat:
                raise ValueError("现在轮到 Bot 出牌")
            result = room.game.draw(seat)
            room.touch()
            room.messages.append({"role": "user", "text": "抽了一张牌", "event": result})
        asyncio.create_task(self._maybe_trigger_agent(room))
        if room.game.is_over:
            await self._finish_game(room)
        return web.json_response({"status": "ok", "data": result})

    async def _rematch(self, request: web.Request) -> web.Response:
        """同一房间再来一局：重置牌局，保留座位与绑定身份。"""
        room = self._get_room(request)
        async with room.lock:
            if not room.game.is_over:
                raise ValueError("当前对局还未结束，不能重开")
            # 记录上一局结束，清空聊天（保留一份在 messages 里做记忆，但避免混淆）
            room.messages.append({"role": "system", "text": "—— 新一局开始 ——"})
            room.game.reset()
            room.agent_thinking = False
            room.touch()
        # 若 agent 先手，触发
        if room.game.current_seat == room.bot_seat:
            asyncio.create_task(self._maybe_trigger_agent(room))
        return web.json_response({
            "status": "ok",
            "data": {
                "state": room.game.snapshot(viewer_seat=None),
                "message_count": len(room.messages),
            },
        })

    async def _close(self, request: web.Request) -> web.Response:
        """关闭房间：触发房间级 LLM 总结 + 写入记忆，然后销毁房间。"""
        room = self._get_room(request)
        # 生成房间总结 + 写记忆（异步，不阻塞返回）
        async def _finalize():
            try:
                room_text = await self._summarize_room(room)
                await self._record_room_memory(room, room_text)
                await self._notify_companion_activity(room, "ended")
            except Exception as exc:
                logger.debug("[UNO] 房间关闭收尾失败: %s", exc)
            finally:
                self.rooms.pop(room.room_id, None)
        asyncio.create_task(_finalize())
        return web.json_response({
            "status": "ok",
            "data": {
                "closed": True,
                "total_games": room.total_games,
            },
        })

    async def _add_ai(self, request: web.Request) -> web.Response:
        """房主加入一个 AI 玩家（凑人头，只出牌不聊天、不带人格）。"""
        room = self._get_room(request)
        payload = await request.json() if request.can_read_body else {}
        name = str(payload.get("name") or f"AI-{len(room.game.players) + 1}").strip()
        async with room.lock:
            if room.game.is_over:
                raise ValueError("对局已结束，不能加入玩家")
            if len(room.game.players) >= 10:
                raise ValueError("最多 10 名玩家")
            seat = room.game.add_ai_player(name)
            room.messages.append({"role": "system", "text": f"{name} 加入了游戏"})
            room.touch()
        # 若新 AI 正好是当前回合（不太可能，但保险），触发
        if room.game.current_seat == seat:
            asyncio.create_task(self._maybe_trigger_agent(room))
        return web.json_response({
            "status": "ok",
            "data": {"seat": seat, "state": room.game.snapshot(viewer_seat=None)},
        })

    async def _add_human(self, request: web.Request) -> web.Response:
        """房主加入一个人类玩家（补发牌，需后续绑定身份）。"""
        room = self._get_room(request)
        payload = await request.json() if request.can_read_body else {}
        name = str(payload.get("name") or "").strip()
        async with room.lock:
            if room.game.is_over:
                raise ValueError("对局已结束，不能加入玩家")
            if len(room.game.players) >= 10:
                raise ValueError("最多 10 名玩家")
            seat = room.game.add_human_player(name)
            # 为新人类座位生成绑定 token
            token = self._generate_bind_token()
            room.bind_tokens[seat] = {
                "token": token,
                "expires_at": time.time() + self.BIND_TOKEN_TTL,
                "bound_user_id": "",
            }
            room.messages.append({"role": "system", "text": f"{name or '新玩家'} 加入了游戏"})
            room.touch()
        return web.json_response({
            "status": "ok",
            "data": {"seat": seat, "token": token, "state": room.game.snapshot(viewer_seat=None)},
        })

    async def _join(self, request: web.Request) -> web.Response:
        """网页玩家加入（暂只做存在性校验，多人座位在 new 时定好）。"""
        room = self._get_room(request)
        return web.json_response({"status": "ok", "data": {"room_id": room.room_id}})

    async def _chat(self, request: web.Request) -> web.Response:
        room = self._get_room(request)
        payload = await request.json()
        text = str(payload.get("text") or "").strip()
        if not text:
            raise ValueError("消息不能为空")
        # 房间内聊天：调 LLM 生成 agent 回复（带完整友好牌局状态 + 人格）
        provider = self.context.get_using_provider()
        reply = ""
        if provider is not None and callable(getattr(provider, "text_chat", None)):
            state_desc = self._friendly_state(room)
            persona = await self._agent_system_prompt(room)
            sys_prompt = (
                f"{persona}\n\n"
                f"你正在和朋友们玩 UNO。当前牌局状态：\n{state_desc}\n\n"
                "规则提示：你的手牌是私密的，不要暴露具体手牌；"
                "可以聊当前局面、吐槽、闲聊，但不要说教或复述规则。"
            )
            try:
                response = await asyncio.wait_for(
                    provider.text_chat(prompt=text, system_prompt=sys_prompt),
                    timeout=AGENT_CHAT_TIMEOUT,
                )
                reply = _llm_response_text(response)[:500]
            except Exception as exc:
                logger.debug("[UNO] 聊天生成失败: %s", exc)
                reply = ""
        room.messages.append({"role": "user", "text": text})
        if reply:
            room.messages.append({"role": "bot", "text": reply})
        room.touch()
        return web.json_response({"status": "ok", "data": {"reply": reply}})

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    def _get_room(self, request: web.Request) -> UnoRoom:
        room_id = request.match_info.get("room_id", "")
        room = self.rooms.get(room_id)
        if room is None:
            raise web.HTTPGone(text="房间已结束或不存在")
        return room

    def _query_seat(self, request: web.Request) -> int | None:
        raw = request.query.get("seat")
        if raw is None or raw == "":
            return None
        try:
            return int(raw)
        except ValueError:
            return None


def random_color() -> str:
    import random
    return random.choice(uno.COLORS)


def _parse_agent_json(text: str) -> dict[str, Any] | None:
    """从 LLM 输出里提取第一个 JSON 对象。"""
    for candidate in re.findall(r"\{.*?\}", text or "", re.DOTALL):
        try:
            data = json.loads(candidate)
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            continue
    return None
