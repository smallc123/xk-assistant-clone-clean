"""
AI 下注决策模块 (OpenAI 兼容接口)
- 通过 requests 直接调用 {base_url}/chat/completions, 不依赖 openai 库,
  兼容 OpenAI / DeepSeek / 通义 / Moonshot 等任何 OpenAI 兼容服务
- 输入: 最近 N 期开奖历史 + 当前各房间下注池 → 由 AI 判断本期下哪个房间
- 约束: 必须在下注截止时间 (倒计时结束 - 提前秒数) 前返回, 否则跳过本期
"""

import json
import time
import logging

import requests

logger = logging.getLogger("xk.ai")

# 房间号 (1-5) -> 星球名 (与 config.PLANETS 对齐: 游戏内顺序 金木水火土; 房间号 = 下标+1)
ROOM_NAMES = {1: "金星", 2: "木星", 3: "水星", 4: "火星", 5: "土星"}

DEFAULT_PROMPT = """你是竞技场下注分析师。下面提供最近{history_count}期的开奖历史(每期爆炸的星球, 可能一场爆多个星球)、当前各房间的下注池数据和你自己的历史战绩, 供你分析参考。

游戏规则(重要): 每期会爆炸 1 个或多个星球(房间)。爆炸的房间没有奖励, 押中"不爆炸"的房间才赢(不爆炸的房间瓜分爆炸房间的奖金)。所以你要预测的是"哪个房间最不可能爆炸(最安全)", 然后押注该房间。

房间号含义: 1=金星 2=木星 3=水星 4=火星 5=土星

【你的历史战绩】
{stats}

【历史开奖(旧→新, 最近{history_count}期)】
{history}

【当前各房间下注池】
{pools}

决策规则(重要):
1. 有把握时: 结合以上数据判断本期哪个房间最安全(最不可能爆炸), 给出下注建议;
2. 无法推算时: 如果数据不足、规律不明或没有把握, 选择不下注(跳过本期)。宁可不下注也不乱猜, 不下注不会产生任何亏损, 这是保证胜率的关键。

请以JSON格式返回结果(二选一):
{{"room": 房间号(1-5), "reason": "一句话理由"}}   ← 有把握时用这个
{{"skip": true, "reason": "不下注理由"}}          ← 无把握/无法推算时用这个

下注金额由本地程序决定, 你不需要返回 amount/金额 字段, 也不要编造金额。"""


class AIBetError(Exception):
    """AI 决策失败 (网络/解析/超时)"""


class AIBetAdvisor:
    """OpenAI 兼容下注决策器, 配置实时从 storage 读取"""

    def __init__(self, storage):
        self.storage = storage
        self.last_error = None  # 最近一次错误信息 (供 GUI 显示)

    # ====== 配置 ======

    def enabled(self) -> bool:
        return bool(self.storage) and self.storage.get_bool("ai_bet_enabled", False)

    def _cfg(self, key, default=None):
        if not self.storage:
            return default
        return self.storage.get(key, default)

    def _cfg_int(self, key, default):
        if not self.storage:
            return default
        return self.storage.get_int(key, default)

    def _cfg_float(self, key, default):
        if not self.storage:
            return default
        return self.storage.get_float(key, default)

    # ====== 上下文构建 ======

    @staticmethod
    def _format_history(history: list) -> str:
        """历史记录 → 文本行: 第X期: 爆炸 金星、火星 (不显示赔率)"""
        lines = []
        for r in history:
            rid = r.get("round") or r.get("round_id")
            rooms = r.get("result_rooms") or []
            if not rooms and isinstance(r.get("result_room"), int):
                rooms = [r["result_room"]]
            names = "、".join(ROOM_NAMES.get(x, str(x)) for x in rooms if 1 <= x <= 5)
            lines.append(f"第{rid}期: 爆炸 {names or '(无数据)'}")
        return "\n".join(lines)

    @staticmethod
    def _format_pools(pools: dict) -> str:
        """房间池 → 文本行: 房间1 金星: 池=311.1 注数=33 人数=33
        房间数量动态化: 以 pools 实际键为准 (支持 5/6 个房间)"""
        lines = []
        for rid in sorted(pools.keys()):
            if not isinstance(rid, int):
                continue
            p = pools.get(rid) or {}
            pool = p.get("pool")
            pool_txt = f"{float(pool):,.1f}" if isinstance(pool, (int, float)) else "--"
            bets = p.get("bet_count") if p.get("bet_count") is not None else "?"
            players = p.get("player_count") if p.get("player_count") else "?"
            name = ROOM_NAMES.get(rid, f"房间{rid}")
            lines.append(f"房间{rid} {name}: 池={pool_txt} 注数={bets} 人数={players}")
        return "\n".join(lines)

    @staticmethod
    def _format_stats(stats: dict) -> str:
        """当前结算统计 → 文本行 (已结算期数/中奖/胜率/总盈亏, 供 AI 参考是否出手)"""
        if not stats or not stats.get("rounds"):
            return "尚无已结算期数(本期为开局, 无战绩参考)"
        rounds = stats.get("rounds", 0)
        won = stats.get("won", 0)
        win_rate = stats.get("win_rate", 0)
        profit = stats.get("total_profit", 0)
        return (f"已结算 {rounds} 期, 中奖 {won} 期, 胜率 {win_rate * 100:.1f}%, "
                f"总盈亏 {profit:+.4g}")

    def build_prompt(self, history: list, pools: dict, stats: dict = None) -> str:
        """生成发送给 AI 的完整提示词 (支持自定义模板, {history}/{pools}/{stats} 占位)"""
        history_count = self._cfg_int("ai_history_count", 20)
        history_txt = self._format_history(history[-history_count:] if history_count else history)
        pools_txt = self._format_pools(pools)
        stats_txt = self._format_stats(stats)
        template = self._cfg("ai_prompt", "") or DEFAULT_PROMPT
        # 自定义模板必须包含 {history}/{pools} 关键占位符, 否则回退内置
        if template != DEFAULT_PROMPT and ("{history}" not in template or "{pools}" not in template):
            logger.warning("自定义提示词缺少 {history}/{pools} 占位符, 回退内置模板")
            template = DEFAULT_PROMPT
        try:
            return template.format(history_count=history_count, history=history_txt,
                                   pools=pools_txt, stats=stats_txt)
        except (KeyError, IndexError, ValueError):
            # 占位符不完整 → 回退内置模板
            return DEFAULT_PROMPT.format(history_count=history_count, history=history_txt,
                                         pools=pools_txt, stats=stats_txt)

    # ====== OpenAI 兼容调用 ======

    def _call_api(self, prompt: str, timeout: float, deadline: float = None) -> str:
        """调用 chat/completions, 返回响应文本; 失败抛 AIBetError。
        网络异常 (连接中断/超时/5xx) 自动重试 ai_retry 次, 且不超出 deadline。"""
        base_url = (self._cfg("ai_base_url") or "https://api.openai.com/v1").strip().rstrip("/")
        api_key = self._cfg("ai_api_key") or ""
        model = self._cfg("ai_model") or "gpt-4o-mini"
        if not api_key:
            raise AIBetError("未配置 API Key (请先在 AI 下注页填写)")
        # 兼容两种填法: base 地址 (https://xxx/v1) 或完整地址 (https://xxx/v1/chat/completions)
        if base_url.endswith("/chat/completions"):
            url = base_url
        else:
            url = base_url + "/chat/completions"
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": "你是下注分析助手, 只输出 JSON。"},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.7,
            # 推理模型 (deepseek-v4/reasoner 等) 会先输出 reasoning_content 占掉大量 token,
            # 默认给足 4096; 若仍出现"输出被截断"可到设置页调大 ai_max_tokens
            "max_tokens": self._cfg_int("ai_max_tokens", 4096),
        }
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        retries = max(0, self._cfg_int("ai_retry", 2))
        last_err = ""
        for attempt in range(retries + 1):
            if attempt > 0:
                # 重试退避: 1s, 2s, 3s ... 且不超过截止时间
                wait = min(attempt, 3)
                if deadline is not None:
                    remain = deadline - time.time()
                    if remain <= wait + 1:
                        raise AIBetError(f"网络重试时已到截止时间, 本期跳过 (最后一次错误: {last_err})")
                time.sleep(wait)
            try:
                resp = requests.post(url, json=payload, headers=headers, timeout=timeout)
            except requests.exceptions.Timeout:
                last_err = "请求超时"
                if attempt < retries:
                    continue
                raise AIBetError("请求超时 (已自动重试, 请检查网络或增大请求超时)") from None
            except requests.exceptions.RequestException as e:  # noqa: BLE001
                last_err = f"网络错误: {e}"
                if attempt < retries:
                    continue
                raise AIBetError(f"网络错误 (已自动重试{retries}次): {e}") from None
            if resp.status_code != 200:
                # 5xx/429 属于服务端瞬时问题, 可重试; 4xx (鉴权/参数) 重试无意义
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                    last_err = f"HTTP {resp.status_code}"
                    continue
                raise AIBetError(f"HTTP {resp.status_code}: {resp.text[:200]}")
            try:
                data = resp.json()
                choice = data["choices"][0]
                content = (choice.get("message") or {}).get("content") or ""
                if not content.strip():
                    reason = choice.get("finish_reason")
                    if reason == "length":
                        raise AIBetError(
                            "输出被截断 (思考过长或正文未输出完), "
                            f"请到设置页调大 Max Tokens (当前 {self._cfg_int('ai_max_tokens', 4096)}) 或换用非推理模型")
                    raise AIBetError("模型返回空内容")
                return content
            except (ValueError, KeyError, IndexError, TypeError):
                raise AIBetError("响应格式异常") from None
        raise AIBetError(f"请求失败: {last_err}") from None

    @staticmethod
    def _extract_json(text: str) -> dict:
        """从模型输出中提取 JSON (兼容 ```json 包裹 / 前后夹杂文字)"""
        text = text.strip()
        # 去掉 ```json ... ``` 代码块
        if text.startswith("```"):
            text = text.split("```", 2)[1] if "```" in text[3:] else text
            text = text.strip()
        # 尝试整体解析
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return obj
        except (ValueError, TypeError):
            pass
        # 正则找第一个 {...}
        import re
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                obj = json.loads(m.group(0))
                if isinstance(obj, dict):
                    return obj
            except (ValueError, TypeError):
                pass
        raise AIBetError(f"无法解析 AI 输出: {text[:120]!r}")

    @staticmethod
    def _parse_choice(obj: dict, valid_rooms=None) -> dict:
        """
        校验/规整 AI 决策 → {"room": 1-N, "amount": None, "reason": str, "skip": bool}
        - 支持跳过: {"skip": true} / {"action": "skip"} / 无有效房间 → {"skip": True}
          (无法推算时宁可不下注也不乱猜, 保证胜率)
        :param valid_rooms: 允许的房间号集合 (来自实际房间池, 默认 {1..5})
        """
        if not valid_rooms:
            valid_rooms = set(range(1, 6))
        reason = str(obj.get("reason") or obj.get("原因") or "")
        # 显式跳过标志: skip/pass/abstain/hold = true
        for k in ("skip", "pass", "abstain", "hold"):
            v = obj.get(k)
            if isinstance(v, bool) and v:
                return {"room": None, "amount": None,
                        "reason": reason or "AI 选择不下注", "skip": True}
            if isinstance(v, str) and v.strip().lower() in ("true", "yes", "1", "是", "对"):
                return {"room": None, "amount": None,
                        "reason": reason or "AI 选择不下注", "skip": True}
        # action 字段: skip/pass/no_bet 等
        action = obj.get("action")
        if isinstance(action, str) and action.strip().lower() in (
                "skip", "pass", "abstain", "hold", "none", "no_bet", "not_bet"):
            return {"room": None, "amount": None,
                    "reason": reason or "AI 选择不下注", "skip": True}
        room = None
        for k in ("room", "房间", "room_id", "planet"):
            v = obj.get(k)
            if isinstance(v, (int, float)):
                room = int(v)
                break
            if isinstance(v, str) and v.strip().isdigit():
                room = int(v.strip())
                break
        if room is None:
            # 星球名 -> 房间号 (如 "金星" -> 1, 顺序: 金木水火土)
            name = obj.get("planet_name") or obj.get("星球")
            if isinstance(name, str):
                for rid, nm in ROOM_NAMES.items():
                    if name.strip() in (nm, f"{nm}星"):
                        room = rid
                        break
        if not isinstance(room, int) or room not in valid_rooms:
            # 无法给出有效房间 → 视为选择不下注 (不报错, 安全跳过本期)
            return {"room": None, "amount": None,
                    "reason": reason or "AI 未给出有效房间, 选择不下注", "skip": True}
        # 金额由本地配置 (ai_stake) 统一控制, AI 只负责选房间, 返回的金额一律忽略
        return {"room": room, "amount": None, "reason": reason, "skip": False}

    # ====== 决策入口 (阻塞, 带截止时间) ======

    def advise(self, history: list, pools: dict, deadline: float, stats: dict = None) -> dict:
        """
        生成下注决策 (阻塞调用)。
        :param history: 开奖历史 (旧→新)
        :param pools: 房间池 {room_id: {...}}
        :param deadline: 决策截止时间戳; 超时抛 AIBetError("截止时间已到")
        :param stats: 当前结算统计 {rounds, won, win_rate, total_profit} (发给 AI 参考胜率)
        :return: {"room": 1-5, "amount": None, "reason": str, "skip": bool}
                 skip=True 表示 AI 选择不下注 (无把握/无法推算, 保证胜率)
        """
        self.last_error = None
        prompt = self.build_prompt(history, pools, stats)
        timeout = self._cfg_int("ai_timeout", 40)
        # 剩余时间不足时按剩余时间缩减请求超时 (至少 1 秒)
        remain = deadline - time.time()
        if remain <= 1:
            raise AIBetError("剩余时间不足, 跳过 AI 决策")
        timeout = max(1, min(timeout, remain - 1))
        content = self._call_api(prompt, timeout, deadline)
        obj = self._extract_json(content)
        valid_rooms = {r for r in pools.keys() if isinstance(r, int) and r >= 1} or set(range(1, 6))
        decision = self._parse_choice(obj, valid_rooms)
        if time.time() >= deadline:
            raise AIBetError("AI 已返回但超过截止时间, 本期跳过")
        # 排查: 打印 AI 原始返回与解析结果 (确认 AI 到底选了什么房间/金额/理由)
        logger.info(f"AI 原始返回: {content[:600]}")
        logger.info(f"AI 解析对象: {obj}")
        if decision.get("skip"):
            logger.info(f"AI 决策: 选择不下注 (理由={decision['reason']})")
        else:
            logger.info(f"AI 决策: 房间{decision['room']} {ROOM_NAMES.get(decision['room'], '')} "
                        f"金额={decision['amount']} 理由={decision['reason']}")
        return decision

    def test_connection(self) -> dict:
        """测试配置连通性 (GUI 测试按钮用): 用最小请求验证 API Key/地址可用"""
        try:
            # 推理模型思考较长, 用不含冲突的简短指令避免 max_tokens 被思考占满
            content = self._call_api("直接回复两个字: 正常", 30)
            return {"ok": True, "reply": content.strip()[:50]}
        except AIBetError as e:
            return {"ok": False, "error": str(e)}
