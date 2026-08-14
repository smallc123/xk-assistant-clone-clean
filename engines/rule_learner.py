# -*- coding: utf-8 -*-
"""简化决策树 (CART 风格二分裂, 基尼不纯度) — PatternModel 持续学习用。

从历史开奖序列中学习"近期爆炸模式 → 某星球是否爆炸"的规律:
- 特征: 最近 L 期各星球爆炸 one-hot + 各星球连安全期 + 上期爆炸数
- 标签: 目标星球本期是否爆炸 (0/1)
- 输出: predict_proba() 返回 [0,1] 爆炸概率, 概率越低该星球越安全

零依赖纯 Python 实现, 样本量小 (≤几百), 构建毫秒级, 每期可增量重建。
"""


def _gini(labels) -> float:
    """基尼不纯度: 0=纯 (全同类), 0.5=完全随机"""
    n = len(labels)
    if n == 0:
        return 0.0
    pos = sum(1 for v in labels if v)
    p = pos / n
    return 1.0 - p * p - (1.0 - p) * (1.0 - p)


class _Node:
    """决策树节点: 内部节点存分裂 (feature, threshold), 叶子存 prob"""
    __slots__ = ("feature", "threshold", "left", "right", "prob", "count")

    def __init__(self):
        self.feature = None    # 分裂特征索引 (None=叶子)
        self.threshold = None  # 分裂阈值: 特征值 <= threshold 走 left
        self.left = None
        self.right = None
        self.prob = 0.0        # 叶子: 正例 (爆炸) 比例
        self.count = 0         # 叶子样本数


def build_tree(X, y, max_depth: int = 4, min_samples_leaf: int = 2):
    """构建二分类决策树。
    :param X: list[list[float]] 特征矩阵
    :param y: list[0/1] 标签 (1=爆炸)
    :param max_depth: 最大深度 (防过拟合)
    :param min_samples_leaf: 叶子最少样本数
    :return: 根节点
    """
    def _build(xs, ys, depth):
        node = _Node()
        node.count = len(ys)
        node.prob = sum(1 for v in ys if v) / len(ys) if ys else 0.0
        if depth >= max_depth or len(ys) < min_samples_leaf * 2:
            return node
        parent_gini = _gini(ys)
        best = (0.0, None, None)
        n_feat = len(xs[0])
        for f in range(n_feat):
            seen = set()
            for row in xs:
                v = row[f]
                if v in seen:
                    continue
                seen.add(v)
                lv, rv = [], []
                for row2, y2 in zip(xs, ys):
                    (lv if row2[f] <= v else rv).append(y2)
                if len(lv) < min_samples_leaf or len(rv) < min_samples_leaf:
                    continue
                gain = parent_gini - (len(lv) * _gini(lv) + len(rv) * _gini(rv)) / len(ys)
                if gain > best[0]:
                    best = (gain, f, v)
        if best[0] < 1e-6 or best[1] is None:
            return node
        node.feature, node.threshold = best[1], best[2]
        node.left = _build(
            [r for r in xs if r[node.feature] <= node.threshold],
            [y2 for r, y2 in zip(xs, ys) if r[node.feature] <= node.threshold],
            depth + 1)
        node.right = _build(
            [r for r in xs if r[node.feature] > node.threshold],
            [y2 for r, y2 in zip(xs, ys) if r[node.feature] > node.threshold],
            depth + 1)
        return node

    return _build(X, y, 0)


def predict_proba(node, x) -> float:
    """预测单样本 x 的正类 (爆炸) 概率 [0,1]"""
    while node.feature is not None:
        node = node.left if x[node.feature] <= node.threshold else node.right
    return node.prob
