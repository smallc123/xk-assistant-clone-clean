# -*- coding: utf-8 -*-
"""
本地"持续学习"下注算法 (替代 AI 分析, 低延迟实时下注)。

核心思路:
1. 持续学习: 每期结算后把爆炸房间写入模型, 维护每个房间的总爆炸次数 /
   近期窗口爆炸次数 / 连续未爆炸期数 / 指数衰减爆炸计数 / 完整历史序列,
   无需网络, 零延迟。
2. 决策树学习: 从最近历史序列增量构建决策树 (每星球一棵), 学习
   "近期爆炸模式 → 该星球是否爆炸"的规律, 预测爆炸概率 (低→安全),
   而非单一奖励惩罚公式。
3. 条件规律: 统计"上期爆炸集合 → 各星球本期爆炸率", 自动发现
   "某两个星球爆炸后, 某个星球从不爆炸"这类关联规律。
4. 长龙吃龙: 检测各星球连续未爆炸长龙 (>=6期), 结合历史长龙延续率,
   长龙延续概率高时追押吃龙。
5. 多因子打分兜底: 冷启动/样本不足时, 回退"近期爆炸少 / 历史爆炸少 /
   连续安全期久"基础评分; 历史优势指数衰减 (半衰期约14期)。
6. 防单调内置惩罚: 每个房间累计被 decide 选中的次数会持续扣分,
   强制在各安全房间间轮换, 不会"永远押同一个"。
7. 把握不足时跳过: 最高分与次高分差距过小说明规律不明确, 宁可不下注,
   以保证胜率 (不下注不产生亏损)。
"""

import logging

from engines.rule_learner import build_tree, predict_proba

logger = logging.getLogger(__name__)

ROOM_COUNT = 5


class PatternModel:
    """本地学习模型: 统计每个房间的爆炸规律并给出安全度评分"""

    def __init__(self, recent_window: int = 20, min_gap: float = 0.0):
        """
        :param recent_window: 近期统计窗口期数 (最近 N 期爆炸次数)
        :param min_gap: 置信度门槛 (0=始终下注): 最高分与次高分的差距小于
                        该值时不下注。开奖接近随机时差距通常很小, 设 0 可保证
                        每期都按"统计最安全"房间下注; 调大则更保守 (可能经常跳过)。
        """
        self.recent_window = max(3, int(recent_window))
        self.min_gap = float(min_gap)
        # 学习状态
        self.explode_counts = [0] * ROOM_COUNT   # 历史总爆炸次数
        self.recent_counts = [0] * ROOM_COUNT    # 近期窗口内爆炸次数
        self.safe_streak = [0] * ROOM_COUNT      # 当前连续未爆炸期数
        self.rounds = 0                          # 已学习期数
        self._window: list = []                  # 窗口内每期的爆炸房间集合
        # 历史优势衰减: 每期全体 ×decay_factor, 爆炸房间 +1 → 久远爆炸影响力
        # 指数衰减 (0.95^n 半衰期约14期), "近100期爆得少"不会成为永久优势
        self.decay_counts = [0.0] * ROOM_COUNT   # 指数衰减爆炸计数
        self.decay_factor = 0.95                 # 每期衰减因子
        # 防单调内置惩罚: 房间被 decide 选中的累计次数 → 持续扣分强制轮换
        self._pick_count = [0] * ROOM_COUNT      # 累计被选中次数
        self.pick_penalty = 0.10                 # 每被选中一次扣分

        # ====== 决策树 / 规律学习状态 (持续学习) ======
        self._history: list = []                 # 每期爆炸集合 (最近 history_limit 期)
        self.history_limit = 200                 # 历史序列上限
        self.tree_lookback = 3                   # 决策树特征回看期数 L
        self.tree_min_samples = 15               # 建树最少样本数 (rounds-L)
        self.tree_max_depth = 4                  # 树最大深度
        self.tree_min_leaf = 2                   # 叶子最少样本
        self.tree_weight = 0.30                  # 决策树安全度权重 (±0.3)
        self._trees = None                       # [5棵树的根] 或 None
        self._tree_built_at = 0                  # 上次建树时的 history 长度
        # 条件规律: "上期爆炸集合 → 各星球本期爆炸次数"
        self._cond_total: dict = {}              # key=上期集合tuple → 出现次数
        self._cond_explode: dict = {}            # key=(上期集合tuple, 星球0-4) → 爆炸次数
        self.cond_min_samples = 3                # 条件规律最少样本 (不足则该条件不生效)
        self.cond_weight = 0.30                  # 条件规律安全度权重 (±0.3)
        # 长龙吃龙: 连安全期 >= dragon_threshold 时统计后续延续/断裂
        self.dragon_threshold = 6                # 长龙判定阈值 (连安全期数)
        self.dragon_min_samples = 3              # 长龙统计最少样本
        self.dragon_require_rate = 0.60          # 长龙延续率门槛 (>= 则吃龙)
        self.dragon_bonus = 0.15                 # 吃龙加分
        self._dragon_cont = [0] * ROOM_COUNT     # 长龙后续继续安全次数
        self._dragon_break = [0] * ROOM_COUNT    # 长龙后续爆炸 (断龙) 次数

    # ====== 学习 ======

    def learn(self, exploded_rooms) -> None:
        """结算后学习一期: exploded_rooms 为本期爆炸的房间号列表 (1-5)"""
        exploded = {int(r) for r in exploded_rooms if isinstance(r, (int, float))}
        # —— 长龙统计: 用更新前的旧 streak 判断"长龙中"的星球本期是否延续 ——
        old_streaks = list(self.safe_streak)
        for i in range(ROOM_COUNT):
            if old_streaks[i] >= self.dragon_threshold:
                if (i + 1) in exploded:
                    self._dragon_break[i] += 1    # 长龙断裂
                else:
                    self._dragon_cont[i] += 1     # 长龙延续
        # —— 条件规律: 上期爆炸集合 → 本期各星球爆炸 (关联规律挖掘) ——
        if self._history:
            prev_key = tuple(sorted(self._history[-1]))
            self._cond_total[prev_key] = self._cond_total.get(prev_key, 0) + 1
            for r in exploded:
                if 1 <= r <= ROOM_COUNT:
                    k = (prev_key, r - 1)
                    self._cond_explode[k] = self._cond_explode.get(k, 0) + 1
        # —— 追加本期爆炸集合到历史序列 (决策树/规律学习的数据源) ——
        self._history.append(exploded)
        if len(self._history) > self.history_limit:
            self._history.pop(0)
        # 历史优势衰减: 全体计数每期 ×decay_factor (久远爆炸影响力指数衰减)
        for i in range(ROOM_COUNT):
            self.decay_counts[i] *= self.decay_factor
        # 更新连续未爆炸期数 (爆炸→归零, 未爆炸→+1)
        for i in range(ROOM_COUNT):
            self.safe_streak[i] = 0 if (i + 1) in exploded else self.safe_streak[i] + 1
        # 更新近期窗口统计
        self._window.append(exploded)
        if len(self._window) > self.recent_window:
            old = self._window.pop(0)
            for r in old:
                if 1 <= r <= ROOM_COUNT:
                    self.recent_counts[r - 1] = max(0, self.recent_counts[r - 1] - 1)
        for r in exploded:
            if 1 <= r <= ROOM_COUNT:
                self.explode_counts[r - 1] += 1
                self.recent_counts[r - 1] += 1
                self.decay_counts[r - 1] += 1.0
        self.rounds += 1

    def rebuild_from_history(self, records: list) -> None:
        """启动时用持久化开奖历史重建模型 (持续学习跨重启保留)"""
        self.explode_counts = [0] * ROOM_COUNT
        self.recent_counts = [0] * ROOM_COUNT
        self.safe_streak = [0] * ROOM_COUNT
        self.decay_counts = [0.0] * ROOM_COUNT
        self._pick_count = [0] * ROOM_COUNT
        self._history = []
        self._cond_total = {}
        self._cond_explode = {}
        self._dragon_cont = [0] * ROOM_COUNT
        self._dragon_break = [0] * ROOM_COUNT
        self._trees = None
        self._tree_built_at = 0
        self.rounds = 0
        self._window = []
        for record in records:
            rooms = record.get("result_rooms")
            if isinstance(rooms, list) and rooms:
                self.learn(rooms)
                continue
            r = record.get("result_room")
            if isinstance(r, (int, float)) and r >= 1:
                self.learn([r])

    # ====== 打分 ======

    def score(self) -> list:
        """每个房间的安全度评分 (0-4 索引), 分数越高越安全。

        归一化修正 (修复"永远押同一房间/锁金星"问题):
        1. 近期爆炸频率 freq 用实际窗口期数 w = min(recent_window, rounds) 作分母。
           旧版误用全局期数 rounds 作分母 (rounds=91 时 recent_counts 最大 20
           被稀释到 ~0.2), 导致近期爆多爆少几乎无区分度, 历史爆得少的房间
           分数被永久垫高;
        2. 连续安全期加分饱和封顶 (5 期后不再增长)。旧版 min(streak/10, 1)
           随连安全期单调逼近 1.0, 某房间一旦领先且一直不爆, 分数只增不减
           永久霸榜; 封顶后一旦该房间爆炸 (streak 归零 + 近期频率上升),
           分数自然回落, 排名随之轮换。
        3. 历史项用指数衰减计数占比 decay_counts[i]/Σdecay_counts (而非全局
           频率 explode_counts/rounds): 每期全体 ×0.95 再给爆炸房间 +1,
           半衰期约14期 → "近100期爆得少"的优势随时间自然失效, 由近期动态
           主导, 避免某星球仅凭历史统计少爆而永久霸榜。衰减计数未学习时
           (直接构造字段/测试) 回退全局频率, 保持等价行为。
        4. 防单调惩罚: 每个房间累计被 decide 选中一次扣 pick_penalty 分,
           被选中越多分数越低, 强制在各安全房间间轮换 (算法层兜底, 与
           battle.py 外部防单调轮换双保险), 不会"永远押同一个"。
        """
        n = max(1, self.rounds)
        w = max(1, min(self.recent_window, self.rounds))  # 近期窗口实际期数 (分母)
        d = sum(self.decay_counts)                        # 衰减计数总和
        scores = []
        for i in range(ROOM_COUNT):
            freq = self.recent_counts[i] / w              # 近期爆炸频率 (窗口占比, 低→安全)
            if d > 0:
                total = self.decay_counts[i] / d          # 衰减占比 (近期加权, 低→安全)
            else:
                total = self.explode_counts[i] / n        # 回退: 全局历史频率
            streak = min(self.safe_streak[i] / 5.0, 1.0)  # 连安全期加分, 5期封顶防单调累积
            penalty = self.pick_penalty * self._pick_count[i]  # 防单调: 被选中越多扣分越多
            s = (1 - freq) * 1.0 + (1 - total) * 0.5 + streak * 0.3 - penalty
            scores.append(round(s, 4))
        return scores

    # ====== 决策树 / 规律学习 ======

    def _maybe_rebuild_trees(self) -> None:
        """历史序列有新样本时惰性重建决策树 (持续学习)"""
        if len(self._history) < self.tree_lookback:
            self._trees = None
            return
        if (len(self._history) - self.tree_lookback >= self.tree_min_samples
                and len(self._history) != self._tree_built_at):
            self._rebuild_trees()

    def _rebuild_trees(self) -> None:
        """从最近历史序列构建 5 棵二分类树 (每星球一棵, 预测爆炸概率)。

        特征 (21 维): 最近 L 期各星球爆炸 one-hot (5L) + 各星球连安全期
        归一化 (5) + 上期爆炸数归一化 (1)。样本 p 期标签 = 该期各星球是否爆炸。
        """
        h = self._history
        L = self.tree_lookback
        X, ys = [], [[] for _ in range(ROOM_COUNT)]
        for p in range(L, len(h)):
            row = []
            for t in range(p - L, p):
                rset = h[t]
                row += [1.0 if (j + 1) in rset else 0.0 for j in range(ROOM_COUNT)]
            # p-1 期时点各星球连安全期
            streaks = [0] * ROOM_COUNT
            for t in range(p - 1, -1, -1):
                for j in range(ROOM_COUNT):
                    if streaks[j] >= 0:
                        if (j + 1) in h[t]:
                            streaks[j] = -1
                        else:
                            streaks[j] += 1
            row += [min(max(s, 0) / 10.0, 1.0) for s in streaks]
            row += [len(h[p - 1]) / float(ROOM_COUNT)]
            X.append(row)
            for j in range(ROOM_COUNT):
                ys[j].append(1.0 if (j + 1) in h[p] else 0.0)
        if len(X) < self.tree_min_samples:
            self._trees = None
            self._tree_built_at = len(h)
            return
        self._trees = [
            build_tree(X, ys[j], max_depth=self.tree_max_depth,
                       min_samples_leaf=self.tree_min_leaf)
            for j in range(ROOM_COUNT)]
        self._tree_built_at = len(h)
        logger.info(f"[学习算法] 决策树已重建: 样本{len(X)}期×5棵, 深度≤{self.tree_max_depth}")

    def _current_features(self) -> list:
        """当前待预测期 (下一期) 的特征向量"""
        h = self._history
        L = self.tree_lookback
        row = []
        for t in range(len(h) - L, len(h)):
            rset = h[t]
            row += [1.0 if (j + 1) in rset else 0.0 for j in range(ROOM_COUNT)]
        row += [min(s / 10.0, 1.0) for s in self.safe_streak]
        row += [len(h[-1]) / float(ROOM_COUNT)]
        return row

    def _combined_scores(self) -> list:
        """综合评分 = 基础分 (含防单调惩罚) + 决策树 + 条件规律 + 长龙吃龙。
        冷启动/样本不足时自动退化为基础分, 行为与旧版一致。"""
        scores = self.score()
        self._maybe_rebuild_trees()
        # 1) 决策树: 预测爆炸概率越低 → 越安全 → 加分
        if self._trees is not None:
            x = self._current_features()
            for j in range(ROOM_COUNT):
                prob = predict_proba(self._trees[j], x)
                scores[j] += self.tree_weight * (0.5 - prob) * 2.0
        # 2) 条件规律: 上期爆炸集合 → 各星球本期爆炸率 (低→安全)
        if self._history:
            key = tuple(sorted(self._history[-1]))
            ctot = self._cond_total.get(key, 0)
            if ctot >= self.cond_min_samples:
                for j in range(ROOM_COUNT):
                    ce = self._cond_explode.get((key, j), 0)
                    prob = (ce + 1.0) / (ctot + 2.0)   # 拉普拉斯平滑
                    scores[j] += self.cond_weight * (0.5 - prob) * 2.0
        # 3) 长龙吃龙: 连安全期达到阈值且历史延续率达标 → 追押
        for j in range(ROOM_COUNT):
            if self.safe_streak[j] >= self.dragon_threshold:
                cont, brk = self._dragon_cont[j], self._dragon_break[j]
                if cont + brk >= self.dragon_min_samples:
                    rate = cont / (cont + brk)
                    if rate >= self.dragon_require_rate:
                        scores[j] += self.dragon_bonus
        return [round(s, 4) for s in scores]

    def _rule_hits(self, top: int) -> list:
        """决策理由中附加命中的规律描述 (供日志/GUI 展示)"""
        hits = []
        if self._trees is not None:
            x = self._current_features()
            prob = predict_proba(self._trees[top], x)
            if prob <= 0.35:
                hits.append(f"决策树预测爆炸率{prob:.0%}")
        if self._history:
            key = tuple(sorted(self._history[-1]))
            ctot = self._cond_total.get(key, 0)
            if ctot >= self.cond_min_samples:
                ce = self._cond_explode.get((key, top), 0)
                prob = (ce + 1.0) / (ctot + 2.0)
                if prob <= 0.35:
                    hits.append(f"条件规律[{'、'.join(map(str, key))}爆后]爆炸率{prob:.0%}")
        if self.safe_streak[top] >= self.dragon_threshold:
            cont, brk = self._dragon_cont[top], self._dragon_break[top]
            if cont + brk >= self.dragon_min_samples:
                rate = cont / (cont + brk)
                if rate >= self.dragon_require_rate:
                    hits.append(f"长龙{self.safe_streak[top]}期吃龙(延续率{rate:.0%})")
        return hits

    # ====== 决策 ======

    def decide(self):
        """
        返回 (room_id, reason, gap): room_id 为 1-5 最安全房间。
        综合评分 = 基础分 + 决策树 + 条件规律 + 长龙吃龙 (持续学习)。
        默认 (min_gap=0) 只要样本 >=3 期就始终下注统计最安全房间,
        仅在用户配置了 min_gap>0 且把握不足时才跳过 (保守模式)。
        """
        if self.rounds < 3:
            return None, f"学习样本不足({self.rounds}期<3), 本期不下注", 0.0
        scores = self._combined_scores()
        order = sorted(range(ROOM_COUNT), key=lambda i: (-scores[i], i))
        top, second = order[0], order[1]
        gap = round(scores[top] - scores[second], 4)
        confidence = "高" if gap >= 0.05 else ("中" if gap >= 0.02 else "低")
        if self.min_gap > 0 and gap < self.min_gap:
            return None, (
                f"规律不明确(最高分房间{top + 1}={scores[top]} 与次高"
                f"房间{second + 1}={scores[second]} 差距{gap}<{self.min_gap}), 本期不下注"), gap
        # 防单调: 累计被选中次数 (评分时持续扣分 → 强制在各安全房间间轮换,
        # 不会因为历史爆得少而"永远押同一个")
        self._pick_count[top] += 1
        reason = (f"评分最高房间{top + 1}({scores[top]}, 把握{confidence}): 近期爆炸"
                  f"{self.recent_counts[top]}次/历史{self.explode_counts[top]}次/"
                  f"连安全{self.safe_streak[top]}期, 领先次高房间{second + 1}差距{gap})")
        hits = self._rule_hits(top)
        if hits:
            reason += " 规律: " + "、".join(hits)
        return top + 1, reason, gap

    def decide_rank(self, k: int = 2):
        """返回第 k 安全的房间号 (1-5, k=1 最安全)。

        供防单调轮换使用: 连续押同一房间过多期后, 改押次安全房间 (k=2),
        仍保证安全优先, 只是不永远押同一个。样本不足返回 None。
        """
        if self.rounds < 3:
            return None
        scores = self._combined_scores()
        order = sorted(range(ROOM_COUNT), key=lambda i: (-scores[i], i))
        if 1 <= k <= ROOM_COUNT:
            return order[k - 1] + 1
        return None

    def summary(self) -> str:
        """模型状态摘要 (供日志/GUI 展示)"""
        parts = []
        for i in range(ROOM_COUNT):
            parts.append(
                f"{i + 1}号:爆{self.explode_counts[i]}/近{self.recent_counts[i]}/"
                f"连{self.safe_streak[i]}")
        extra = ""
        if self._trees is not None:
            extra += f" 树已学{len(self._history)}期"
        if self._cond_total:
            extra += f" 条件规律{len(self._cond_total)}条"
        dragons = [i + 1 for i in range(ROOM_COUNT)
                   if self.safe_streak[i] >= self.dragon_threshold]
        if dragons:
            extra += " 长龙: " + "+".join(str(d) for d in dragons)
        return f"已学{self.rounds}期 | " + " ".join(parts) + extra
