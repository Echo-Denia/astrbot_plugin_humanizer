"""UNO 核心逻辑（纯 Python，无 astrbot 依赖，可直接单测）。

多人 UNO 规则实现，供 astrbot_plugin_humanizer 的 UNO 服务使用。
- 支持 2~10 人
- 标准 108 张牌
- 双人特判：Skip / Reverse 均等价于「自己再出一次」（官方双人规则）
- +2 / +4 让下家抽牌并跳过
- 万能牌需指定颜色

设计：UnoGame 是无 I/O 的纯状态机；每步操作返回事件列表，由上层
（uno_server）决定如何广播、如何让 agent 出牌、如何写记忆。
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any

# 颜色
COLORS: tuple[str, ...] = ("red", "yellow", "green", "blue")
ALL_COLORS: tuple[str, ...] = COLORS + ("black",)

# 数字牌：每色 0×1 + 1-9×2
NUMBER_TYPES: tuple[str, ...] = tuple("0123456789")
# 功能牌：每色 skip/reverse/+2 各 2 张
ACTION_TYPES: tuple[str, ...] = ("skip", "reverse", "+2")
# 万能牌：wildcard×4 + +4×4
WILD_TYPES: tuple[str, ...] = ("wildcard", "+4")


@dataclass(frozen=True, slots=True)
class UnoCard:
    """一张不可变 UNO 牌。black 颜色表示万能牌（出牌时需指定实际颜色）。"""

    color: str
    card_type: str

    def __post_init__(self) -> None:
        if self.color not in ALL_COLORS:
            raise ValueError(f"无效颜色: {self.color}")
        if self.color == "black":
            if self.card_type not in WILD_TYPES:
                raise ValueError(f"黑色牌只能是万能牌，收到 {self.card_type}")
        else:
            if self.card_type not in NUMBER_TYPES and self.card_type not in ACTION_TYPES:
                raise ValueError(f"彩色牌类型无效: {self.card_type}")

    def as_dict(self) -> dict[str, str]:
        return {"color": self.color, "type": self.card_type, "symbol": self.symbol}

    @property
    def symbol(self) -> str:
        """给前端显示的短符号。"""
        return self.card_type.upper() if self.card_type in ACTION_TYPES + WILD_TYPES else self.card_type

    @property
    def is_wild(self) -> bool:
        return self.color == "black"

    @property
    def is_action(self) -> bool:
        return self.card_type in ACTION_TYPES

    def playable_on(self, top_color: str, top_type: str) -> bool:
        """判断这张牌能否出在 (top_color, top_type) 之上。

        top_color 是当前实际生效颜色（含万能牌指定后的颜色）。
        """
        return self.color == "black" or self.color == top_color or self.card_type == top_type


def build_deck(shuffle: bool = True) -> list[UnoCard]:
    """构建标准 108 张牌。"""
    deck: list[UnoCard] = []
    for color in COLORS:
        deck.append(UnoCard(color, "0"))
        for _ in range(2):
            for number in "123456789":
                deck.append(UnoCard(color, number))
        for _ in range(2):
            for action in ACTION_TYPES:
                deck.append(UnoCard(color, action))
    for _ in range(4):
        deck.append(UnoCard("black", "wildcard"))
        deck.append(UnoCard("black", "+4"))
    if shuffle:
        random.shuffle(deck)
    return deck


@dataclass(slots=True)
class UnoPlayer:
    """一名 UNO 玩家。"""

    seat: int
    name: str = ""
    is_bot: bool = False
    qq: str = ""
    hand: list[UnoCard] = field(default_factory=list)
    # 绑定后的用户身份（QQ 号或 webchat username），用于记忆归属。空=游客。
    bound_user_id: str = ""
    # 绑定时显示的名字（可选）
    bound_name: str = ""

    @property
    def card_count(self) -> int:
        return len(self.hand)

    @property
    def is_bound(self) -> bool:
        return bool(self.bound_user_id)

    def as_public(self) -> dict[str, Any]:
        """公开信息：不暴露手牌。"""
        return {
            "seat": self.seat,
            "name": self.name,
            "is_bot": self.is_bot,
            "card_count": self.card_count,
            "bound": self.is_bound,
            "bound_name": self.bound_name,
            "bound_user_id": self.bound_user_id,
        }


@dataclass(slots=True)
class UnoGame:
    """UNO 状态机。players 是 [UnoPlayer, ...]，seat 顺序即初始出牌顺序。"""

    players: list[UnoPlayer]
    deck: list[UnoCard] = field(default_factory=list)
    discard: list[UnoCard] = field(default_factory=list)
    current_seat: int = 0
    direction: int = 1  # 1=顺时针(seat 递增)，-1=逆时针
    winner_seat: int | None = None
    # 万能牌指定后的当前实际颜色
    active_color: str = ""
    # 最近一次抽牌后，玩家是否已在本回合抽过牌（用于简单规则：抽完即过）
    _drawn_this_turn: bool = False
    # +牌叠加状态：pending_draw 是累计待抽牌数，stack_kind 是叠加链类型。
    # 「被罚者」始终等于 current_seat（每次叠加后 _advance 已移到正确的人）。
    pending_draw: int = 0          # 累计待抽牌数
    stack_kind: str = ""           # 叠加链类型："+2" 或 "+4"（+4 后只能 +4）
    # skip 叠加状态：pending_skip 是连续 skip 次数（>0 表示有 skip 待响应）
    pending_skip: int = 0
    # 是否随机先手（默认 True：开局随机决定谁先出）
    random_first: bool = True

    # ------------------------------------------------------------------
    # 构建 / 发牌
    # ------------------------------------------------------------------
    @classmethod
    def new(cls, player_names: list[str], *, bot_seat: int = 1, bot_name: str = "达妮娅") -> "UnoGame":
        """创建一局。player_names 长度即玩家数（2~10）。bot_seat 是 agent 的席位。"""
        if not 2 <= len(player_names) <= 10:
            raise ValueError("UNO 需要 2~10 名玩家")
        players = []
        for seat, name in enumerate(player_names):
            is_bot = seat == bot_seat
            players.append(
                UnoPlayer(seat=seat, name=(bot_name if is_bot else name), is_bot=is_bot)
            )
        game = cls(players=players, deck=build_deck(shuffle=True))
        game._deal()
        game._flip_first()
        game._random_first()
        return game

    def _deal(self) -> None:
        for _ in range(7):
            for player in self.players:
                if self.deck:
                    player.hand.append(self.deck.pop())

    def _flip_first(self) -> None:
        """翻开首张「可用」牌到弃牌堆。

        规则：起始牌必须是数字牌（0-9）。翻到功能牌（+2/+4/skip/reverse/万能）
        时不生效，直接放入弃牌堆，继续翻下一张，直到翻到数字牌为止。
        这样首轮不会有任何强制效果，所有玩家从数字牌开始正常出牌。
        """
        while self.deck:
            card = self.deck.pop()
            self.discard.append(card)
            # 只有数字牌才能作为起始牌
            if card.card_type in NUMBER_TYPES:
                self.active_color = card.color
                # 起始是数字牌，无需任何首轮效果
                return
            # 功能牌：不生效，进弃牌堆，继续翻下一张
            continue
        raise RuntimeError("牌堆为空，无法开局")

    def reset(self) -> None:
        """重置牌局，保留玩家座位与绑定身份，重新发牌开局。

        用于「同房间再来一局」：清空所有牌局状态，但保留 players（含
        bound_user_id/bound_name）、方向恢复默认、current_seat 回到 0。
        """
        # 清空手牌
        for p in self.players:
            p.hand = []
        self.deck = build_deck(shuffle=True)
        self.discard = []
        self.current_seat = 0
        self.direction = 1
        self.winner_seat = None
        self.active_color = ""
        self._drawn_this_turn = False
        self.pending_draw = 0
        self.stack_kind = ""
        self.pending_skip = 0
        # 重新发牌 + 翻起始牌 + 随机先手
        self._deal()
        self._flip_first()
        self._random_first()

    def _random_first(self) -> None:
        """随机决定开局先手（谁先出）。"""
        if self.random_first and len(self.players) >= 2:
            self.current_seat = random.randint(0, len(self.players) - 1)

    def add_ai_player(self, name: str = "AI") -> int:
        """动态加入一个 AI 玩家（凑人头），补发 7 张牌，返回其 seat。

        仅能在对局未结束时调用。AI 玩家 is_bot=True，由上层决策出牌。
        """
        if self.is_over:
            raise ValueError("对局已结束，不能加入玩家")
        seat = len(self.players)
        p = UnoPlayer(seat=seat, name=name, is_bot=True)
        self.players.append(p)
        # 补发 7 张牌
        for _ in range(7):
            if not self.deck:
                self._recycle_discard()
            if not self.deck:
                break
            p.hand.append(self.deck.pop())
        return seat

    def add_human_player(self, name: str = "") -> int:
        """动态加入一个人类玩家，补发 7 张牌，返回其 seat。

        仅能在对局未结束时调用。人类玩家 is_bot=False，需后续绑定身份。
        """
        if self.is_over:
            raise ValueError("对局已结束，不能加入玩家")
        seat = len(self.players)
        p = UnoPlayer(seat=seat, name=name or f"玩家{seat + 1}", is_bot=False)
        self.players.append(p)
        for _ in range(7):
            if not self.deck:
                self._recycle_discard()
            if not self.deck:
                break
            p.hand.append(self.deck.pop())
        return seat

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    @property
    def top_card(self) -> UnoCard:
        return self.discard[-1]

    @property
    def is_over(self) -> bool:
        return self.winner_seat is not None

    def player(self, seat: int) -> UnoPlayer:
        return self.players[seat]

    def playable_indices(self, seat: int) -> list[int]:
        """返回某玩家当前可出的手牌下标列表。

        统一走 _is_playable 判断（含 +牌叠加、skip 叠加、颜色/符号匹配、
        出牌后保留数字牌规则）。
        """
        if self.is_over or seat != self.current_seat:
            return []
        p = self.player(seat)
        return [i for i, card in enumerate(p.hand) if self._is_playable(p, card, i)]

    # ------------------------------------------------------------------
    # 动作
    # ------------------------------------------------------------------
    def _advance(self, steps: int = 1) -> None:
        n = len(self.players)
        self.current_seat = (self.current_seat + self.direction * steps) % n

    def _draw_for_seat(self, seat: int, count: int) -> list[UnoCard]:
        drawn: list[UnoCard] = []
        for _ in range(count):
            if not self.deck:
                self._recycle_discard()
            if not self.deck:
                break
            card = self.deck.pop()
            self.player(seat).hand.append(card)
            drawn.append(card)
        return drawn

    def _recycle_discard(self) -> None:
        """牌堆空时，保留弃牌堆顶牌，其余洗回牌堆。"""
        if len(self.discard) <= 1:
            return
        top = self.discard.pop()
        remaining = self.discard
        self.discard = [top]
        random.shuffle(remaining)
        self.deck = remaining

    def draw(self, seat: int) -> dict[str, Any]:
        """玩家抽牌。

        - 有 +牌叠加：抽取累计张数并清空叠加，抽完跳过。
        - 有 skip 叠加：选择不叠 skip，则被真正跳过（清空 skip 状态，轮到自己下家）。
        - 否则普通抽一张，抽完即过（简单规则）。
        """
        if self.is_over:
            raise ValueError("游戏已结束")
        if seat != self.current_seat:
            raise ValueError("还没轮到你")
        # 有罚牌待抽：抽取累计张数
        if self.pending_draw > 0:
            return self.resolve_pending_draw(seat)
        # 有 skip 待响应：选择不叠，被跳过
        if self.pending_skip > 0:
            return self.resolve_pending_skip(seat)
        drawn = self._draw_for_seat(seat, 1)
        self._advance(1)
        winner = self._check_winner()
        return {
            "action": "draw",
            "seat": seat,
            "drawn": [c.as_dict() for c in drawn],
            "winner_seat": winner,
        }

    def play(self, seat: int, hand_index: int, chosen_color: str = "") -> dict[str, Any]:
        """玩家出牌。hand_index 是其手牌下标；万能牌需 chosen_color。

        规则要点：
        - 彩色牌（数字/skip/reverse/+2）出后，active_color 更新为该牌颜色，
          后续玩家可出同颜色牌或同符号牌。
        - +2/+4 支持叠加（+4 后只能 +4）。
        - skip 支持叠加：出 skip 后下家可出 skip 延续，否则被真正跳过。
        - +4/万能牌（wildcard）必须指定颜色，active_color 更新为指定颜色。
        """
        if self.is_over:
            raise ValueError("游戏已结束")
        if seat != self.current_seat:
            raise ValueError("还没轮到你")
        p = self.player(seat)
        if not 0 <= hand_index < len(p.hand):
            raise ValueError("手牌下标越界")
        card = p.hand[hand_index]
        # 用 play_block_reason 得到具体不能出的原因（友好提示）
        reason = self.play_block_reason(seat, hand_index)
        if reason:
            raise ValueError(reason)
        if card.is_wild and chosen_color not in COLORS:
            raise ValueError("万能牌需要指定 red/yellow/green/blue 之一")

        # 出牌
        played = p.hand.pop(hand_index)
        self.discard.append(played)

        effects: dict[str, Any] = {"action": "play", "seat": seat, "card": played.as_dict()}

        if played.is_wild:
            # +4 或普通万能牌：都必须指定颜色，active_color 更新为指定颜色
            self.active_color = chosen_color
            effects["new_color"] = chosen_color
            if played.card_type == "+4":
                # +4 叠加：进入/延续 +4 叠加链
                self._stack_penalty(seat, 4, "+4")
                effects["stacked"] = True
                effects["pending_draw"] = self.pending_draw
                self._advance(1)
            else:
                # 普通万能牌（wildcard）
                self._advance(1)
        elif played.card_type == "+2":
            # +2：更新颜色为该牌颜色，并叠加
            self.active_color = played.color
            effects["new_color"] = played.color
            self._stack_penalty(seat, 2, "+2")
            effects["stacked"] = True
            effects["pending_draw"] = self.pending_draw
            self._advance(1)
        elif played.card_type == "skip":
            # skip：更新颜色为该牌颜色，并叠加 skip
            self.active_color = played.color
            effects["new_color"] = played.color
            self.pending_skip += 1
            effects["skip_stacked"] = True
            effects["pending_skip"] = self.pending_skip
            self._advance(1)  # 移到下家，下家决定叠 skip 或被跳过
        elif played.card_type == "reverse":
            # reverse：更新颜色为该牌颜色
            self.active_color = played.color
            effects["new_color"] = played.color
            if len(self.players) == 2:
                self._advance(2)  # 双人反转=自己再出
            else:
                self.direction *= -1
                self._advance(1)
        else:
            # 数字牌
            self.active_color = played.color
            self._advance(1)

        winner = self._check_winner()
        effects["winner_seat"] = winner
        return effects

    def _stack_penalty(self, seat: int, amount: int, kind: str) -> None:
        """叠加 +牌。seat 是刚出 +牌的人，amount 是这次增加的罚抽数。

        叠加后 current_seat 由调用方 _advance(1) 移到「出牌者的下家」，
        即被罚者。因此这里只需累计张数和锁定链类型。
        """
        self.pending_draw += amount
        # 若叠加链从 +2 升级到 +4，锁定为 +4
        if kind == "+4":
            self.stack_kind = "+4"
        elif self.stack_kind == "":
            self.stack_kind = "+2"

    def resolve_pending_draw(self, seat: int) -> dict[str, Any]:
        """当前玩家（=被罚者，即 current_seat）选择不叠加，抽取累计罚牌数。

        抽完后清空叠加状态，轮到「抽牌者的下家」正常出牌（被罚者本回合结束）。
        """
        if self.pending_draw <= 0:
            raise ValueError("当前没有待抽的罚牌")
        if seat != self.current_seat:
            raise ValueError("还没轮到你")
        count = self.pending_draw
        drawn = self._draw_for_seat(seat, count)
        self.pending_draw = 0
        self.stack_kind = ""
        # 被罚者抽完，轮到下家
        self._advance(1)
        winner = self._check_winner()
        return {
            "action": "draw_penalty",
            "seat": seat,
            "count": count,
            "drawn": [c.as_dict() for c in drawn],
            "winner_seat": winner,
        }

    def resolve_pending_skip(self, seat: int) -> dict[str, Any]:
        """当前玩家（被 skip 者）选择不叠 skip，则被真正跳过。

        清空 skip 状态，轮到「被跳过者的下家」正常出牌。
        """
        if self.pending_skip <= 0:
            raise ValueError("当前没有待响应的 skip")
        if seat != self.current_seat:
            raise ValueError("还没轮到你")
        self.pending_skip = 0
        # 被跳过，轮到下家
        self._advance(1)
        winner = self._check_winner()
        return {
            "action": "skipped",
            "seat": seat,
            "winner_seat": winner,
        }

    def can_stack(self, seat: int) -> bool:
        """当前玩家（被罚者 = current_seat）能否叠 +牌。"""
        if self.pending_draw <= 0 or seat != self.current_seat:
            return False
        p = self.player(seat)
        return len(self.stackable_indices(seat)) > 0

    def stackable_indices(self, seat: int) -> list[int]:
        """被罚者（current_seat）可用来叠加的手牌下标。"""
        if self.pending_draw <= 0 or seat != self.current_seat:
            return []
        p = self.player(seat)
        allowed = ("+4",) if self.stack_kind == "+4" else ("+2", "+4")
        return [
            i for i, c in enumerate(p.hand)
            if c.card_type in allowed and self._keeps_number_after_play(p, i)
        ]

    def _is_playable(self, player: UnoPlayer, card: UnoCard, hand_index: int) -> bool:
        """判断出牌是否合法（含 +牌叠加、skip 叠加、颜色/符号匹配、保留数字牌）。"""
        # 若有待抽罚牌，只有当前玩家（被罚者）能叠 +牌，且不能出别的牌
        if self.pending_draw > 0:
            if player.seat != self.current_seat:
                return False
            allowed = ("+4",) if self.stack_kind == "+4" else ("+2", "+4")
            if card.card_type not in allowed:
                return False
            return self._keeps_number_after_play(player, hand_index)
        # 若有 skip 待响应，只有当前玩家能叠 skip（不能出别的牌）
        if self.pending_skip > 0:
            if player.seat != self.current_seat:
                return False
            if card.card_type != "skip":
                return False
            return self._keeps_number_after_play(player, hand_index)
        # 正常出牌：颜色或符号匹配，万能牌任意
        if not card.playable_on(self.active_color, self.top_card.card_type):
            return False
        # 保留数字牌规则
        return self._keeps_number_after_play(player, hand_index)

    def _keeps_number_after_play(self, player: UnoPlayer, hand_index: int) -> bool:
        """出牌后是否仍满足「保留数字牌」规则。

        规则：出牌后，如果手里还剩牌（非最后一张），则手里必须至少保留一张
        数字牌（0-9）。例外：如果出牌前手里本来就没有任何数字牌（全是功能牌），
        则任何牌都能出，避免死锁。

        目的：避免「最后一张手牌是功能牌」的尴尬局面（官方规则不允许以功能牌
        结束，但为简化，我们通过「非最后一张必须保留数字牌」来间接保证）。
        """
        hand = player.hand
        # 出这张牌后手里还剩几张
        remaining_count = len(hand) - 1
        # 如果这是最后一张（出完就赢），允许
        if remaining_count == 0:
            return True
        # 如果手里本来就没有数字牌，允许（避免死锁）
        has_number_now = any(c.card_type in NUMBER_TYPES for c in hand)
        if not has_number_now:
            return True
        # 出牌后，检查剩余手牌是否还有数字牌
        remaining = [c for i, c in enumerate(hand) if i != hand_index]
        has_number_after = any(c.card_type in NUMBER_TYPES for c in remaining)
        return has_number_after

    def play_block_reason(self, seat: int, hand_index: int) -> str:
        """返回「某张牌不能出的原因」，供前端显示友好提示。空字符串表示可出。"""
        if self.is_over:
            return "游戏已结束"
        if seat != self.current_seat:
            return "还没轮到你"
        p = self.player(seat)
        if not 0 <= hand_index < len(p.hand):
            return "手牌下标越界"
        card = p.hand[hand_index]
        # 叠加态
        if self.pending_draw > 0:
            if seat != self.current_seat:
                return "现在轮到别人响应罚牌"
            allowed = ("+4",) if self.stack_kind == "+4" else ("+2", "+4")
            if card.card_type not in allowed:
                return f"当前有 +牌叠加，只能出 {'+4' if self.stack_kind == '+4' else '+2 或 +4'} 或选择抽牌断掉"
            if not self._keeps_number_after_play(p, hand_index):
                return "出这张牌后手里没有数字牌了，请先保留一张数字牌"
            return ""
        if self.pending_skip > 0:
            if seat != self.current_seat:
                return "现在轮到别人响应 skip"
            if card.card_type != "skip":
                return "当前有 skip 待响应，只能出 skip 或选择被跳过（抽牌）"
            if not self._keeps_number_after_play(p, hand_index):
                return "出这张牌后手里没有数字牌了，请先保留一张数字牌"
            return ""
        # 正常匹配
        if not card.playable_on(self.active_color, self.top_card.card_type):
            top = self.top_card
            return (
                f"这张牌不能出：需要与当前牌（{top.symbol} {self.active_color}）"
                f"颜色相同或符号相同，万能牌除外"
            )
        if not self._keeps_number_after_play(p, hand_index):
            return "出这张牌后手里没有数字牌了，最后一张不能是功能牌"
        return ""

    def _peek(self, steps: int) -> int:
        n = len(self.players)
        return (self.current_seat + self.direction * steps) % n

    def _check_winner(self) -> int | None:
        """有人手牌打空则胜。"""
        for p in self.players:
            if len(p.hand) == 0:
                self.winner_seat = p.seat
                return p.seat
        return None

    # ------------------------------------------------------------------
    # 状态快照（供前端）
    # ------------------------------------------------------------------
    def snapshot(self, viewer_seat: int | None = None) -> dict[str, Any]:
        """返回对局状态。viewer_seat 指定可见手牌的视角（自己的手牌才返回）。"""
        return {
            "players": [
                p.as_public() | (
                    {"hand": [c.as_dict() for c in p.hand]}
                    if viewer_seat is not None and p.seat == viewer_seat
                    else {}
                )
                for p in self.players
            ],
            "current_seat": self.current_seat,
            "direction": self.direction,
            "active_color": self.active_color,
            "top_card": self.top_card.as_dict(),
            "winner_seat": self.winner_seat,
            "is_over": self.is_over,
            "deck_count": len(self.deck),
            "my_seat": viewer_seat,
            "playable": self.playable_indices(viewer_seat) if viewer_seat is not None else [],
            "pending_draw": self.pending_draw,
            "stack_kind": self.stack_kind,
            "pending_skip": self.pending_skip,
        }
