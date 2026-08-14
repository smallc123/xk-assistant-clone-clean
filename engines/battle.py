"""
竞技场自动化引擎
对应 base.apk 中 proxy.battle.* 路由和 7 个推送事件
包含：选星策略、自动下注、跳房、止损止盈、分笔提交

=== 协议 (APK 逆向 + 抓包实测确认, 2026-08-12 captureone.pcap) ===
推送事件为明文 protobuf (字段号 -> 值)，实测结构:
  onBattleNewRound:     {1: round_id, 2: round_id}
  onBattleRoomListPush: {2: round_id, 1: [5个房间] repeated}
                        房间 {1: 房间号(1-5), 2: 下注池(double), 3: [星球编号 repeated {2: 编号}], 4: 下注数}
                        顶层 field3 = 1(常量), field4 = 时间戳
  onBattleResult:       {1: 结算序号, 2: 结果房间号(bytes 1B), 7: 时间戳, 14: double, 15: double}
  onAssetChange:        {1: double, 2: double} (晶体余额)
  onBagItemChange:      {1: {1: 物品ID, 2: 数量}} (背包变化)

请求 body 为 protobuf (APK Lv2/g 编码器 + Lq1/j;->J0 下注流程 + 抓包实测):
  proxy.gamehall.gamelist:  空 body
  proxy.warship.list:       空 body
  proxy.gamehall.gameenter: {1: 1001}
  proxy.battle.switchroom:  {1: 房间号(1-5, varint)}
  proxy.battle.stakeratio:  {1: amount(double fixed64), 2: 房间号(1-5, varint)}
  proxy.battle.record:      空 body (开奖/下注池历史, capture4 实测: 响应内层
                            {1: 房间池[{1:房间,2:金额}], 2: 记录[{round_id, planets}]},
                            不含"我下注的星球")
  proxy.battle.recentrecord: 空 body ("我的下注历史"接口, capture4 实测: 响应信封
                            {1:序号, 3:code, 4:AES加密payload, 5:msg}; 客户端 request()
                            自动解密内层, 运行时打印结构; 不含"我下注的星球"——
                            下注星球由内存 bet_history 成交时记录, 不持久化)
  proxy.farm.overview:      空 body
  proxy.farm.harvest:       {1: 地块/作物ID(long)}
  proxy.farm.sow:           {1: long, 2: long}
进入竞技场流程 (APK E0 + 抓包实测): warship.list -> gamelist -> gameenter
下注流程 (J0 方法): 先 switchroom(若房间不同) -> 按 o() 方法拆单 [500,200,100,10,1] (单位:分)
逐笔 stakeratio，每笔间隔 sleep(成员变量 s) 毫秒，金额校验 0.1~1000 且最多 1 位小数。
"""

import os
import json
import time
import random
import threading
import logging
import random
from collections import defaultdict

from config import ROUTES, PLANETS, BATTLE_EVENTS
from .ai_advisor import AIBetAdvisor
from .pattern_model import PatternModel
from network.ws_client import WSClient, encode_protobuf
from utils.storage import LocalStorage

logger = logging.getLogger("xk.battle")


class BattleEngine:
    """
    竞技场自动下注引擎
    支持多种下注策略：固定星球、跟龙、跟爆、倍投、滚雪球
    """

    def __init__(self, ws: WSClient, storage: LocalStorage):
        self.ws = ws
        self.storage = storage
        self._running = False
        self._thread = None
        self._stop_event = threading.Event()

        # 状态跟踪
        self.current_round = None
        self.current_room = None
        self.bet_history = []  # 下注历史
        self.last_bet_result = None  # 最近一次下注结果 {"ok", "msg", "data"} (wait_response 时有效)
        self.last_bet_notify = None  # 最近一次下注通知 {"round", "planet_id", "amount", "name", "ts"} (GUI 轮询显示)
        self.settlements = []  # 开奖结算记录 [{round, result_room, stake, odds, profit, won}]
        self.result_history = []  # 开奖结果历史
        self.record_history = []  # 历史爆炸星球记录 (battle.record 解析结果)
        self.recent_records = []  # "我的下注历史" (battle.recentrecord 解析结果, 供 GUI 期号合并补全)
        self.room_pools = {}  # 房间ID -> {pool, bet_count, player_count, round_id} (实时推送)
        self.stake_room_detail = {}  # 房间ID -> 下注额 (onBattleStakeRoomDetail 推送)
        self.round_start_local = None  # 收到本期推送的本地时间 (epoch, 用于倒计时)
        self.round_end_local = None  # 本期开奖结束时间戳 (gameenter field7/field8, 用于倒计时)
        self.total_pool = 0  # 本期总下注池金额 (各房间 pool 之和)
        self.total_bet_count = 0  # 本期总下注笔数 (gameenter field10 实测 = 笔数)
        self.consecutive_wins = 0
        self.consecutive_losses = 0
        self.total_profit = 0.0
        self.total_loss = 0.0
        self._last_bet_round = None  # 防重复下注
        self._auto_bet_stopped = False  # GUI「停止」按钮: 完全停止自动下注
        self._pattern_last_room = None  # 学习算法上次押注房间 (防单调轮换统计)
        self._pattern_same_count = 0    # 连续押同一房间期数
        self._bet_lock = threading.Lock()
        self._balance_provider = None  # 可选: AuthManager 引用 (GUI 注入), 用于成交后余额校验
        self._balance_check_lock = threading.Lock()  # 串行化 fast_login 余额刷新
        self._last_reconnect_ts = 0.0  # 自动重连节流时间戳
        self._reconnect_delay = 45.0   # 重连指数退避: 45s → 90s → 180s → 300s 封顶
        #    (2026-08-14 风控修复: 服务器风控踢线后 10 秒一次疯狂重连只会加剧风控,
        #     退避期间少打扰服务器, 等风控冷却后再恢复;
        #     2026-08-14 v2: 起始 30s→45s, 必须 > fast_login 30s 限频窗口,
        #     否则重连后快速登录被本地限频拦截 → 错过认证窗口被服务器踢线 → 死循环)
        self._reconnect_lock = threading.Lock()  # 串行化自动重连, 防多线程并发重连
        self._balance_cache = None  # 余额缓存 {"val": float, "ts": float}: 下注前快照复用,
        #                                避免每期多次 fast_login 被服务器视为异常登录踢线
        self._load_history()  # 启动时恢复本地开奖历史 (最近100期)
        self._load_records()  # 启动时恢复服务器历史记录 (最近100期)

        # 本地"持续学习"下注模型 (替代 AI 分析: 低延迟, 从历史规律实时决策)
        # min_gap=0 默认始终下注统计最安全房间 (开奖接近随机时差距很小,
        # 门槛过高会导致经常跳过不下注); 用户可调高走保守跳过模式
        self.pattern = PatternModel(min_gap=self.storage.get_float("pattern_min_gap", 0.0))
        self.pattern.rebuild_from_history(self.result_history)
        # GUI 的"100期统计"来自服务器历史 (record_history, 100期), 也必须喂给算法:
        # 否则算法以为样本很少, 开局一直"样本不足"不下注
        self._sync_pattern_from_records()
        logger.info(f"学习算法模型初始化: {self.pattern.summary()}")

        # AI 下注决策 (OpenAI 兼容, 可选用)
        self.ai_advisor = AIBetAdvisor(self.storage)
        self.ai_last_decision = None   # 最近一次 AI/算法 决策或跳过原因 (供 GUI 展示)
        self.skip_history = []         # 跳过下注记录 (round, reason) 供 GUI 参与记录展示
        self._ai_bet_pending = False   # 本期 AI 决策是否进行中 (防重复)
        self._ai_bet_lock = threading.Lock()

        # 每期轮询监测 (兜底: 服务器可能不推 onBattleNewRound, 只推房间列表/甚至无推送;
        # 按"倒计时结束 = 新一期"主动轮询 gameenter 期号, 期号变化即触发下注)
        self._round_poll_thread = None
        self._round_poll_stop = threading.Event()
        # v2 (2026-08-14): 5s→15s. 抓包实测真实客户端 gameenter 只在"进入竞技场"时
        # 请求一次, 每 5 秒高频轮询易被服务器限流 → 表现为"TCP 超时/踢线"。
        # 一期约 60 秒, 15 秒间隔仍足够及时发现新一期 (防重保证每期只决策一次)。
        self._round_poll_interval = 15.0
        self._last_poll_round = None     # 上次轮询到的期号 (变化 = 新一期)
        self._poll_timeouts = 0          # gameenter 连续失败计数 (≥3 判定连接假死 → 强制重连)
        # v3 (2026-08-14) 风控修复: 真实客户端 gameenter 只在"进入竞技场"时请求一次,
        # 每 15 秒主动轮询 = 反复进入竞技场 → 服务器限流 (PIT-500 no servers available) 踢线。
        # 改为: 推送 (onBattleNewRound/onBattleRoomListPush) 正常时零主动请求,
        # 仅当推送静默超过 _poll_idle_interval 才兜底发一次 gameenter;
        # 收到限流信号 (PIT-500 / 缺期号异常响应) 后 _poll_suppressed 抑制轮询, 靠推送恢复。
        self._last_push_ts = time.time()   # 最近一次竞技场推送时间
        self._poll_idle_interval = 90.0    # 推送静默超过该秒数才允许轮询兜底
        self._abnormal_enter_count = 0     # gameenter 异常响应(缺期号)连续计数
        self._poll_suppressed = False      # True=服务器限流/降级, 禁止主动 gameenter 请求
        # v5: 上期未中 → 随机跳过 N 期 (run_skip_after_loss_* 配置, GUI 设置页可调)
        self._skip_remaining = 0           # 剩余要跳过的期数 (>0 时自动下注停手)
        self._skip_history = []            # 跳期记录 [{round, skip}] 供 GUI 展示

    # ====== 历史持久化 (最近 100 期, 落盘 battle_history.json) ======

    def _sync_pattern_from_records(self):
        """
        把服务器历史 (record_history: [{round_id, planets}]) 喂给学习模型。
        本地 result_history 用 result_rooms 字段重建, 服务器记录用 planets 字段,
        两者按期号去重 (服务器 100 期可能包含本地已有的期)。
        """
        if not hasattr(self, "pattern"):
            return

        def _nint(v):
            try:
                return int(v)
            except (TypeError, ValueError):
                return None

        known = set()
        for r in self.result_history:
            rid = _nint(r.get("round"))
            if rid is not None:
                known.add(rid)
        added = 0
        for rec in self.record_history:
            rid = _nint(rec.get("round_id"))
            if rid is None or rid in known:
                continue
            planets = rec.get("planets")
            if isinstance(planets, list) and planets:
                self.pattern.learn(planets)
                known.add(rid)
                added += 1
        if added:
            logger.info(f"学习模型补充服务器历史 {added} 期: {self.pattern.summary()}")

    def _history_path(self) -> str:
        """历史开奖记录文件路径 (与 config.json 同目录, 便于随配置一起分发)"""
        base = os.path.dirname(os.path.abspath(self.storage.filepath)) if self.storage else "."
        return os.path.join(base, "battle_history.json")

    def _load_history(self):
        """启动时从本地文件恢复开奖记录 → result_history (含多星球/赔率/结算)"""
        try:
            path = self._history_path()
            if not os.path.exists(path):
                return
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                self.result_history = [d for d in data if isinstance(d, dict)][-100:]
                logger.info(f"已加载本地开奖历史 {len(self.result_history)} 期: {path}")
        except Exception:  # noqa: BLE001
            logger.warning("加载开奖历史失败", exc_info=True)

    def _save_history(self):
        """持久化开奖记录 (每次 onBattleResult 后调用, 只保留最近 100 期)"""
        try:
            path = self._history_path()
            with open(path, "w", encoding="utf-8") as f:
                json.dump(self.result_history[-100:], f, ensure_ascii=False, default=str)
        except Exception:  # noqa: BLE001
            logger.warning("保存开奖历史失败", exc_info=True)

    def _records_path(self) -> str:
        """服务器历史记录文件路径 (与 config.json 同目录)"""
        base = os.path.dirname(os.path.abspath(self.storage.filepath)) if self.storage else "."
        return os.path.join(base, "battle_records.json")

    def _load_records(self):
        """启动时从本地文件恢复服务器历史记录 → record_history (round_id + planets)"""
        try:
            path = self._records_path()
            if not os.path.exists(path):
                return
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                self.record_history = [d for d in data if isinstance(d, dict)][-100:]
                logger.info(f"已加载服务器历史 {len(self.record_history)} 期: {path}")
        except Exception:  # noqa: BLE001
            logger.warning("加载服务器历史失败", exc_info=True)

    def _save_records(self):
        """持久化服务器历史记录 (get_battle_records 成功后调用)"""
        try:
            path = self._records_path()
            with open(path, "w", encoding="utf-8") as f:
                json.dump(self.record_history[-100:], f, ensure_ascii=False, default=str)
        except Exception:  # noqa: BLE001
            logger.warning("保存服务器历史失败", exc_info=True)

    # ====== 竞技场 API ======

    def get_battle_records(self, limit: int = 100) -> dict:
        """获取战斗记录 (body 为空, APK 逆向确认)，并解析为爆炸星球历史列表"""
        data = self.ws.request(ROUTES["battle_record"])
        records = self.parse_records(data)
        if records:
            self.record_history = records[-limit:] if limit else records
            self._save_records()  # 持久化服务器历史, 重启不丢
            # 拉取到新服务器历史 → 立即喂给学习模型 (启动时已喂过一次, 这里增量补齐)
            self._sync_pattern_from_records()
        elif not data:
            logger.warning("battle.record 响应为空: 服务器未返回记录 (可能尚未开奖或未进入竞技场)")
        else:
            logger.warning(f"battle.record 响应无匹配结构, 原始字段: {list(data.keys()) if isinstance(data, dict) else type(data)}")
        # 实测 (2026-08-13): record 响应顶层 field1 = 各房间下注池
        #   [{1: 房间号(1-5), 2: 池金额(double)}, ...] 即"返回下注的房间"数据。
        # 解析后填充 room_pools, 解决 AI 下注常因"房间池数据为空"跳过的问题。
        if isinstance(data, dict) and data.get(1):
            try:
                self._parse_rooms(data.get(1), self.current_round)
            except Exception:  # noqa: BLE001
                logger.warning("解析 record 房间池失败", exc_info=True)
        return {"raw": data, "records": self.record_history}

    def get_recent_records(self) -> dict:
        """获取"我的下注历史" (官方下注历史接口, capture4 实测 2026-08-14 新路由
        proxy.battle.recentrecord, 手机"下注记录"页面触发)。
        请求: 空 body; 响应信封 {1: 序号, 3: code(200), 4: AES(CryptoJS Salted__)加密payload,
        5: "success"}。业务字段需会话密钥解密 (客户端 request() 已自动解密), 离线抓包
        无密钥仅能拆出信封; capture4 实测响应长度随新一期结算增长 124B→189B (列表新增记录)。
        与 battle.record 互补 (record=开奖/下注池历史), 均不含"我下注的星球"——
        下注星球由内存 bet_history 在下注成交时记录 (不持久化), GUI 合并展示。
        返回: {ok, raw(解密后完整数据), records(尽力提取的记录列表, 字段结构以运行时日志为准)}"""
        try:
            data = self.ws.request(ROUTES["battle_recent_record"])
        except Exception as e:  # noqa: BLE001
            logger.warning("battle.recentrecord 请求失败: %s", e)
            return {"ok": False, "raw": None, "records": [], "msg": str(e)}
        # 运行时结构探测: 内层解密后的字段布局每次打印, 便于确认/迭代
        logger.info(f"battle.recentrecord 解密后结构: {data}")
        records = self._extract_recent_records(data)
        if records:
            logger.info(f"battle.recentrecord 解析出 {len(records)} 条下注记录: "
                        f"{records[:3]}{'...' if len(records) > 3 else ''}")
        # v8: 缓存解析结果, 供 GUI 按期号合并补全"无数据"期 (record 只返回最近 10 期
        # 且部分期爆炸为空; recentrecord 覆盖最近 ~30 条下注, field8 含该期爆炸结果)
        self.recent_records = records
        return {"ok": True, "raw": data, "records": records}

    def _extract_recent_records(self, data) -> list:
        """从 recentrecord 解密数据中提取下注记录列表。
        真实字段布局 (2026-08-14 运行时实测, 见 battle.recentrecord 解密后结构日志):
          每条 {1: 期号, 2: 下注时间(unix秒), 3: 星球ID, 4: 下注金额,
                5: 中奖倍数(未中奖无此字段), 6: 是否中奖(1=中, 缺失=未中奖), 8: 其他}
        探测: 顶层 repeated 列表 (字段 1..8) / 嵌套一层后的列表 / 解密结果直接是列表。
        每条规整为 {round, time, planet_id, amount, multiplier, won} 供 GUI 展示。"""
        if isinstance(data, list):
            # 解密结果直接是列表 (少见但可能) → 包一层按 repeated 处理
            data = {1: data}
        if not isinstance(data, dict):
            return []
        lst = None
        # 1) 顶层某 repeated 字段为列表 (字段号 1..8 宽容探测)
        for field in range(1, 9):
            v = data.get(field)
            if isinstance(v, list) and v and isinstance(v[0], (dict, int, float)):
                lst = v
                break
        # 2) 嵌套一层: 顶层字段为 dict, 其内某字段为列表 (如 {1: {2: [...]}})
        if lst is None:
            for field in range(1, 9):
                v = data.get(field)
                if isinstance(v, dict):
                    for sub in range(1, 9):
                        sv = v.get(sub)
                        if isinstance(sv, list) and sv and isinstance(sv[0], (dict, int, float)):
                            lst = sv
                            break
                    if lst is not None:
                        break
        if lst is None:
            # 单条记录或非列表结构 → 先原样返回, 等运行时确认字段
            return [data] if data else []
        out = []
        for it in lst:
            if isinstance(it, dict):
                row = {"raw": it}
                if 1 in it:
                    row["round"] = it[1]
                if 2 in it:
                    row["time"] = it[2]
                if 3 in it:
                    row["planet_id"] = it[3]
                if 4 in it:
                    row["amount"] = it[4]
                if 5 in it:
                    row["multiplier"] = it[5]
                if isinstance(it.get(6), (int, float)):
                    row["won"] = it[6] == 1
                # v8: field8 = 该期爆炸结果 (packed varints, 抓包/日志实测:
                #   '\x04\x05'->[4,5], '\x01'->[1], {0: ''}->[] 该期无记录)
                # GUI 参与记录据此按期号补全爆炸列, 解决 record 缺失期"无数据"
                if 8 in it:
                    row["boom_rooms"] = BattleEngine._extract_planets(it[8])
                out.append(row)
            elif isinstance(it, (int, float)):
                out.append({"amount": it})
        return out

    def get_settlement_stats(self) -> dict:
        """结算统计 (基于本地 onBattleResult 累积): 期数/总下注/总盈亏/胜率"""
        total_stake = round(sum(s.get("stake", 0) for s in self.settlements), 4)
        total_profit = round(sum(s.get("profit", 0) for s in self.settlements), 4)
        won = sum(1 for s in self.settlements if s.get("won"))
        n = len(self.settlements)
        return {
            "rounds": n,
            "total_stake": total_stake,
            "total_profit": total_profit,
            "won": won,
            "win_rate": round(won / n, 4) if n else 0.0,
        }

    def get_asset_records(self, limit: int = 50) -> dict:
        """拉取资产流水 (proxy.account.assetrecord, 空 body)。
        实测 (2026-08-13): 顶层 field1 = repeated 流水;
          每条 {1: 流水ID, 2: 金额double(负=支出), 3: 类型字符串, 4: 关联ID, 6: 时间戳}
        类型: battle_stake=下注支出, battle_reward=开奖奖励, battle_key_reward=钥匙奖励。
        返回服务器权威的下注/结算入账流水, 用于校准本地盈亏统计。"""
        data = self.ws.request(ROUTES["asset_record"], timeout=8)
        raw = data.get("raw", data) if isinstance(data, dict) else data
        records = []
        lst = raw.get(1) if isinstance(raw, dict) else None
        if isinstance(lst, list):
            for it in lst:
                if not isinstance(it, dict):
                    continue
                typ = it.get(3)
                if not isinstance(typ, str) or typ not in (
                        "battle_stake", "battle_reward", "battle_key_reward"):
                    continue
                amt = it.get(2)
                records.append({
                    "type": typ,
                    "amount": round(amt, 4) if isinstance(amt, (int, float)) else 0.0,
                    "ref": it.get(4),
                    "ts": it.get(6),
                })
        return {"raw": raw, "records": records[:limit] if limit else records}

    def enter_game(self) -> dict:
        """
        进入竞技场游戏 (APK Lq1/j;->E0 流程 + 抓包实测 2026-08-12)。
        抓包实测真实调用序列 (captureone.pcap):
          proxy.warship.list (空 body)  -> 房间/星球列表初始化
          proxy.gamehall.gamelist (空 body) -> 服务器侧初始化(响应丢弃)
          proxy.gamehall.gameenter ({1: 1001}) -> A0 解析本期状态
        必须先完成该流程, 服务器才会推送房间列表与返回 record 数据。
        v3 风控修复: 10 秒节流 — 距上次成功进入 < 10s 且期号已知时直接复用当前
        状态, 不重复三连发 (真实客户端每次会话只进一次竞技场, 反复进入会被限流)。
        """
        now = time.time()
        if (getattr(self, "_last_enter_ts", 0)
                and now - self._last_enter_ts < 10.0 and self.current_round):
            return {"raw": None, "room_pools": self.room_pools, "cached": True}
        self._last_enter_ts = now
        try:
            # 1) warship.list: 房间/星球列表初始化 (抓包实测在 gamelist 之前)
            try:
                wl = self.ws.request(ROUTES["warship_list"], timeout=10)
                if wl and "error" in str(wl).lower():
                    logger.warning(f"warship.list 返回异常: {wl}")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"warship.list 请求失败(继续): {e}")
            # 2) gamelist: 游戏会话初始化 (空 body, APK 中不解析响应)
            try:
                gl = self.ws.request(ROUTES["game_list"], timeout=10)
                if not gl:
                    logger.warning("gamelist 响应为空 (继续尝试 gameenter)")
                elif "error" in str(gl).lower():
                    logger.warning(f"gamelist 返回异常: {gl}")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"gamelist 请求失败(继续): {e}")
            # 3) gameenter: 进入本期并解析状态
            data = self.ws.request(ROUTES["game_enter"], encode_protobuf({1: 1001}))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"gameenter 请求失败: {e}")
            return {"error": f"gameenter 失败: {e}"}
        self.parse_game_enter(data)
        # 进入竞技场即触发一次下注决策 (当前期)。防重由 _maybe_auto_bet 的
        # _auto_bet_round_done 保证: 每期只决策一次, 推送触发与 gameenter 触发互斥。
        # 这样即使 onBattleNewRound/onBattleRoomListPush 推送缺失, 也能真正下注。
        if self.current_round:
            self._maybe_auto_bet("gameenter")
        return {"raw": data, "room_pools": self.room_pools}

    def parse_game_enter(self, data) -> None:
        """
        解析 gameenter 响应 (APK Lq1/j;->A0 复刻):
          顶层: field1/field2 = 房间列表(repeated), field4 = 当前期数,
                field10 = 本期总下注笔数 (实测 = 各房间 bet_count 之和),
                field7/field8 = 开奖倒计时
                (值 1-300 为剩余秒数; 未来 1 小时内为结束时间戳),
                field3 = 服务器时间标志
          房间: {1: 星球编号(1-5), 2: 赔率(double), 3: repeated {1: 下注数量}}
        """
        if not isinstance(data, dict):
            logger.warning(f"gameenter 响应格式异常: {data!r}")
            return
        # v3 风控修复: 正常响应必须含 field4(期号). 缺期号 = 服务器限流/降级响应
        # (实测限流前键从 11 个骤变 [1,3,5], field4/field2 全缺) → 不更新任何状态,
        # 连续 3 次判定降级, 抑制主动轮询 (避免继续打已降级的服务器被踢线)。
        if not data.get(4):
            self._abnormal_enter_count = getattr(self, "_abnormal_enter_count", 0) + 1
            if self._abnormal_enter_count >= 3:
                logger.warning("gameenter 连续 %d 次缺期号, 判定服务器限流降级, 暂停主动轮询",
                               self._abnormal_enter_count)
                self._abnormal_enter_count = 0
                self._poll_suppressed = True
            return
        self._abnormal_enter_count = 0
        # 1. 当前期数
        round_id = data.get(4)
        if round_id:
            self.current_round = int(round_id)
        # 2. 开奖倒计时: 实测 (2026-08-13) gameenter 结束时间戳在 field6,
        #     field7/field8 为 0; 兼容旧版本继续检查 field7/8
        now = int(time.time())
        end_ts = None
        for k in (6, 7, 8):
            v = data.get(k)
            if not isinstance(v, (int, float)) or v <= 0:
                continue
            v = int(v)
            if v <= 300:
                end_ts = now + v  # 剩余秒数 → 结束时间戳
                break
            if now < v <= now + 3600:
                end_ts = v  # 未来 1 小时内的结束时间戳
                break
        self.round_end_local = end_ts
        self.round_start_local = now - (end_ts - now) if end_ts else now  # 估算本期开始时间
        # 3. 房间列表 (APK A0: field2 = 房间池(赔率+下注数), field1 = 星球编号列表)
        rooms = data.get(2)
        if not isinstance(rooms, (list, dict)):
            rooms = data.get(1)
        self._parse_rooms(rooms, round_id)
        # 4. 总下注笔数 + 总池 (实测 2026-08-13: field10=171 = 各房间 bet_count 之和
        #    41+42+25+31+32, 是"总下注笔数"而非池金额; 总池 = 各房间 pool 之和)
        total = data.get(10)
        if isinstance(total, (int, float)) and total > 0:
            self.total_bet_count = int(total)  # 实测 field10 = 总下注笔数
        if self.room_pools:
            self.total_pool = sum(v.get("pool") or 0 for v in self.room_pools.values())
        logger.info(
            f"进入竞技场: 第{self.current_round}期, 房间{len(self.room_pools)}个, "
            f"总池={self.total_pool}, 结束时间戳={end_ts}"
        )

    def _parse_rooms(self, rooms, round_id=None):
        """解析房间列表 → room_pools (抓包实测结构):
        房间 = {1: 房间号(1-5), 2: 下注池(double), 3: [明细], 4: 下注数}
        - 推送形态 field3: repeated {2: 玩家ID} (玩家列表, 10位数字, 如 725214707)
        - gameenter 形态 field3: repeated {1: 玩家ID, 3: 下注金额} (下注明细)
        - 房间号 1-5 本身即星球编号 (星球不再单独出现在房间数据中)
        - 池 = field2, 下注笔数 = field4; field3 仅用于统计下注人数
        旧形态兼容: field3 = repeated {1: 小整数数量} → 累加为池"""
        if isinstance(rooms, dict):
            rooms = [rooms]
        if not isinstance(rooms, list):
            return
        pools = {}
        for room in rooms:
            if not isinstance(room, dict):
                continue
            room_id = room.get(1)
            if not isinstance(room_id, (int, float)) or not (1 <= int(room_id) <= 5):
                continue
            room_id = int(room_id)
            pool_amount = room.get(2)  # double 下注池 (抓包实测)
            bet_count = room.get(4) if isinstance(room.get(4), (int, float)) else 0
            player_count = 0
            details = room.get(3)
            if isinstance(details, list):
                for item in details:
                    if not isinstance(item, dict):
                        continue
                    if isinstance(item.get(2), (int, float)):
                        # 推送形态 (实测): {2: 玩家ID} → 玩家列表, 与星球无关
                        player_count += 1
                    elif isinstance(item.get(3), (int, float)):
                        # gameenter 形态 (实测): {1: 玩家ID, 3: 下注金额} → 下注明细
                        # 池由 field2 提供、下注数由 field4 提供，不重复累加
                        player_count += 1
                    elif isinstance(item.get(1), (int, float)):
                        q = int(item.get(1))
                        if 0 < q <= 999:
                            # 旧形态: field3 = [{1: 下注数量}] → 累加为池
                            if not isinstance(pool_amount, (int, float)):
                                pool_amount = 0
                            pool_amount += q
                        else:
                            # 仅 {1: 玩家ID} 的明细 (金额为0被省略) → 计为玩家
                            player_count += 1
            elif isinstance(details, dict):
                if isinstance(details.get(2), (int, float)):
                    player_count = 1
                elif isinstance(details.get(1), (int, float)) and 0 < int(details[1]) <= 999:
                    pool_amount = details.get(1)
            if pool_amount is None and isinstance(room.get(3), (int, float)):
                pool_amount = room.get(3)
            pools[room_id] = {
                "room_id": room_id,
                "pool": pool_amount,
                "bet_count": bet_count,
                "player_count": player_count,
                "round_id": round_id or self.current_round,
            }
            logger.info(
                f"房间{room_id}: 池={pool_amount}, 下注笔数={bet_count}, "
                f"玩家人数={player_count}")
        if pools:
            self.room_pools = pools

    @staticmethod
    def _to_bytes(v) -> bytes:
        """兼容 parse_protobuf 可能把 packed bytes 解码为 utf-8 字符串的情况"""
        if isinstance(v, bytes):
            return v
        if isinstance(v, str):
            return v.encode("utf-8")
        return b""

    @staticmethod
    def _decode_packed_varints(v) -> list:
        """
        解析 packed varint 数组 (record 响应 field3, APK z0 中 X([B [I)J 循环读取)。
        每个元素为 varint 编码的星球编号 (1-5)。
        """
        raw = BattleEngine._to_bytes(v)
        if not raw:
            return []
        vals = []
        offset = 0
        while offset < len(raw):
            value = 0
            shift = 0
            while offset < len(raw):
                byte = raw[offset]
                value |= (byte & 0x7F) << shift
                offset += 1
                if (byte & 0x80) == 0:
                    break
                shift += 7
                if shift > 63:
                    break
            vals.append(value)
        return vals

    @staticmethod
    def _extract_planets(v) -> list:
        """
        从任意形态提取星球编号 (1-5)，兼容 record 响应的各种解析结果:
          - packed varints bytes / str (如 '\\x04\\x05' -> [4,5])
          - 嵌套 protobuf dict (如 {1: 5} / {1: [5, 3]} / {2: [...]})
          - 单 int (如 5)
          - 列表 (递归展开)
        抓包实测 (2026-08-13): record field2 可能被 parse_protobuf 解析为 dict 形态,
        旧代码只认 bytes/str 导致部分期 planets 为空 → 界面"无数据"。
        """
        if isinstance(v, dict):
            out = []
            # protobuf 字段号顺序: 1=编号(varint), 2=packed/repeated, 3=时间戳(跳过)
            for key in (1, 2):
                if key in v:
                    out.extend(BattleEngine._extract_planets(v[key]))
            return out
        if isinstance(v, (list, tuple)):
            out = []
            for item in v:
                out.extend(BattleEngine._extract_planets(item))
            return out
        if isinstance(v, bool):
            return []
        if isinstance(v, int) and 1 <= v <= 5:
            return [v]
        vals = BattleEngine._decode_packed_varints(v)
        return [int(x) for x in vals if isinstance(x, (int, float)) and 1 <= int(x) <= 5]

    @staticmethod
    def parse_records(data) -> list:
        """
        解析 battle.record 响应 → [{round_id, planets: [1-5]}]
        实测结构 (2026-08-13 全链路验证): 顶层 field2 = repeated 记录;
          每条 {1: round_id, 2: packed varints(星球编号 1-5), 3: 时间戳}
        兼容旧版 field3 位置与多种容器形态: {2: [...]} / {1: [...]} / 顶层直接含列表字段。
        """
        records = []
        if not isinstance(data, dict):
            return records
        # 优先 field2 (实测), 其次 field1 (部分服务器版本)
        raw_records = data.get(2)
        if raw_records is None:
            raw_records = data.get(1)
        if isinstance(raw_records, dict):
            raw_records = [raw_records]
        if isinstance(raw_records, list):
            for rec in raw_records:
                if not isinstance(rec, dict):
                    continue
                # 星球 packed varints 实测在 field2 (bytes 可能被解析为 str/嵌套)
                planets_raw = rec.get(2)
                if planets_raw is None:
                    planets_raw = rec.get(3)  # 兼容旧版位置
                planets = BattleEngine._extract_planets(planets_raw)
                records.append({
                    "round_id": rec.get(1),
                    "planets": planets,
                })
        return records

    def get_stake_ratio(self) -> dict:
        """获取下注赔率 (无 body 请求 stakeratio)"""
        return self.ws.request(ROUTES["battle_stake_ratio"])

    def switch_room(self, room_id: int) -> dict:
        """
        切换房间 (APK Lq1/j;->X0 确认)
        :param room_id: 房间 ID = 星球编号 (1-5, 即 PLANETS 下标+1)
        """
        body = encode_protobuf({1: int(room_id)})
        return self.ws.request(ROUTES["battle_switch_room"], body)

    def _record_skip(self, round_id, reason: str):
        """记录一次"跳过下注" (供 GUI 参与记录显式展示, 让用户知道算法跳过了本期)"""
        self.skip_history.append({"round": round_id, "reason": reason, "time": time.time()})
        if len(self.skip_history) > 50:
            self.skip_history = self.skip_history[-50:]

    def should_skip_due_to_countdown(self, min_seconds: float = 5.0) -> bool:
        """
        开奖倒计时不足 min_seconds 秒时跳过自动下注 (避免刚下注就开奖/结算:
        此时服务器常拒绝请求或下注来不及生效, 白白浪费)。
        无结束时间戳时返回 False (不拦截, 交给其他兜底逻辑)。
        """
        end = self.round_end_local
        if end is None or not isinstance(end, (int, float)):
            return False
        # 数据新鲜度: 结束时间戳早于当前时间 60 秒以上 → 断线遗留的过期数据,
        # 视为无倒计时 (不拦截, 交由轮询/重连恢复本期数据)
        if end < time.time() - 60:
            return False
        remain = end - time.time()
        # 仅在"即将开奖"窗口内拦截 (0 < remain < min_seconds):
        # remain <= 0 说明开奖已过 / 新一期推送刚到达但 round_end_local 仍是上一期的
        # (onBattleNewRound 不携带结束时间戳, 只有稍后的 roomlist 推送/轮询才更新)。
        # 旧实现 remain<0 也拦截, 导致每期都被上一期的旧时间戳误判"即将开奖"跳过,
        # 之后所有触发又被期级防重挡住 → "只下一次, 一直跳过"。
        if 0 < remain < min_seconds:
            self._record_skip(
                self.current_round,
                f"开奖倒计时不足{max(0, int(remain))}秒(<{min_seconds:g}秒), 本期不下注")
            logger.info(f"开奖倒计时仅剩 {remain:.1f}s (<{min_seconds:g}s), 本期跳过自动下注")
            return True
        return False

    def _mark_bet_failed(self, planet_id: int, amount: float, msg: str):
        """记录下注失败通知 (GUI 显示"下注被拒", 明确不是成功提交)"""
        self.last_bet_result = {"ok": False, "msg": msg, "data": None}
        planet = PLANETS[planet_id] if 0 <= planet_id < len(PLANETS) else {"name": f"房间{planet_id + 1}"}
        self.last_bet_notify = {"ok": False, "msg": msg, "round": self.current_round,
                                "planet_id": planet_id, "amount": amount,
                                "name": planet["name"], "ts": time.time()}
        logger.warning(f"下注失败: {msg}")

    def _bet_fixed_round(self, planet_id: int, amount: float, source: str = "pattern"):
        """
        学习算法/固定策略下注 (统一流程, 由 _maybe_auto_bet 在独立后台线程执行):
        随机下注时间 → 排除掩码 → 盈亏控制 → 下注间隔 → place_bet (wait_response=True
        获取服务器确认/拒绝, 不阻塞接收与轮询线程) → 依据服务器响应决定是否记录成交。
        """
        # v7: 随机下注时间 — 每期在开奖倒计时窗口内随机延迟再下注, 模拟真人犹豫
        # (替代原"倒计时自动跳房": 跳房每期固定 sleep 5s + 切换房间请求, 行为机械且
        #  请求频繁, 是服务器风控判定特征; 随机化下注时刻后行为更接近真实玩家)
        self._random_bet_delay()
        # 检查排除掩码
        exclude_mask = self.storage.get_int("run_exclude_mask", 0)
        if (exclude_mask >> planet_id) & 1:
            logger.info(f"星球 {PLANETS[planet_id]['name']} 在排除列表中，跳过")
            self._record_skip(self.current_round, f"星球{PLANETS[planet_id]['name']}在排除列表中")
            return
        # 检查盈亏控制
        if self._check_profit_loss_control():
            return
        # 下注间隔
        interval = (self.storage.get_int("run_bet_request_interval_millis", 500)
                    if self.storage else 500) / 1000.0
        time.sleep(interval)
        # 下注前余额快照 (成交后对比校验; 无 provider 时返回 None, 跳过校验)
        balance_before = self._snapshot_balance()
        logger.info(f"[下注流程] 第{self.current_round}期 来源={source} "
                    f"押{PLANETS[planet_id]['name']} 金额={amount:g} "
                    f"余额快照={balance_before if balance_before is not None else '无(跳过校验)'}")
        try:
            self.place_bet(planet_id, amount, wait_response=True)
        except ValueError as e:
            logger.error(f"下注金额校验失败: {e}")
            return
        except ConnectionError as e:
            logger.error(f"下注未发送 (连接断开): {e}")
            return
        # 依据服务器明确响应判定成交/被拒/未确认 (place_bet 已设置 last_bet_result)
        lr = getattr(self, "last_bet_result", None)
        logger.info(f"[下注流程] 第{self.current_round}期 place_bet 响应: {lr}")
        if isinstance(lr, dict) and lr.get("ok") is False:
            logger.warning(f"下注被拒 [{source}]: {lr.get('msg')}")
            return
        if isinstance(lr, dict) and lr.get("ok") is None:
            logger.warning(f"下注未确认 [{source}]: {lr.get('msg')}")
            return
        # 余额校验: 服务器可能接受请求但实际未成交 (无错误返回), 延迟对比余额
        # 是否扣减来判定"真实成交"; 校验失败 → 不记录 bet_history, 并降级提示
        if not self._verify_bet_balance(planet_id, amount, balance_before):
            return
        # 下注成交 (内存记录星球, 供 GUI 下注历史展示; 官方 record/recentrecord 无此字段,
        # 不做持久化, "我的下注历史"由 recentrecord 接口运行时获取)
        self.bet_history.append({
            "round": self.current_round,
            "planet_id": planet_id,
            "amount": amount,
            "time": time.time(),
            "source": source,
        })
        logger.info(f"下注完成 [{source}]: {PLANETS[planet_id]['name']} x{amount}")

    # ====== 余额校验 (真实成交判定) ======

    def _snapshot_balance(self, force: bool = False):
        """读服务器权威余额 (登录响应 / onAssetChange 推送实时维护, 不发起 fast_login)。

        频率控制: 快速登录接口正常仅启动时调用一次, 自动流程每期调用会被服务器
        视为异常登录风控 (实测: 每期 1 次 → "只下第一次后面没动静", 连接被踢)。
        余额由服务器 onAssetChange 推送 (field1=晶体) 维护 auth.balance_crystal,
        下注成交/结算后服务器都会主动推送, 无需本地发起任何请求。
        force 参数保留仅为兼容旧签名 (成交校验读最新推送值, 同样不调 fast_login)。
        未注入 provider / 无余额时返回 None (调用方跳过校验)。
        """
        provider = getattr(self, "_balance_provider", None)
        if provider is None:
            logger.info("[余额快照] 未注入 balance_provider, 返回 None (调用方跳过余额校验)")
            return None
        val = getattr(provider, "balance_crystal", None)
        if not isinstance(val, (int, float)):
            logger.warning(f"[余额快照] balance_crystal 非数值: {val!r}, 返回 None")
            return None
        self._balance_cache = {"val": val, "ts": time.time()}
        logger.info(f"[余额快照] 读推送余额 {val:g} 晶体 (快照时间 {time.time():.3f})")
        return val

    def _verify_bet_balance(self, planet_id: int, amount: float, before,
                            delay: float = 2.0) -> bool:
        """
        成交后等待服务器推送余额变化 (onAssetChange field1=晶体), 对比是否实际扣减。
        余额未减少 → 判定"疑似未成交" (服务器接受了请求但没真正下注),
        降级 last_bet_result/notify 为 ok=None, 且不写入 bet_history。
        连接已断开 → 直接降级 (此时下注本身大概率也未成交, 且不发起任何额外请求)。
        不发起 fast_login: 自动流程严禁高频快速登录 (服务器风控踢线)。
        :param before: 下注前余额 (None=无法校验, 直接视为成交)
        :param delay: 等待余额推送的起始等待秒数 (delay<=0 表示不等待, 直接读当前值)
        :return: True=真实成交或无法校验; False=疑似未成交
        """
        if before is None:
            logger.info(f"[余额校验] 第{self.current_round}期 金额={amount:g} before=None, 无法校验, 视为成交")
            return True  # 无 provider 或快照失败: 不做余额校验
        # 连接断开: 下注未成交概率高, 保守降级且不再发起 fast_login
        if not (self.ws and self.ws.is_connected()):
            planet = PLANETS[planet_id] if 0 <= planet_id < len(PLANETS) else {"name": f"房间{planet_id + 1}"}
            msg = "连接已断开, 成交结果未知, 保守视为未成交"
            self.last_bet_result = {"ok": None, "msg": msg, "data": None}
            self.last_bet_notify = {"ok": None, "msg": msg, "round": self.current_round,
                                    "planet_id": planet_id, "amount": amount,
                                    "name": planet["name"], "ts": time.time()}
            logger.warning(f"[余额校验] 第{self.current_round}期 连接断开, 降级未成交 "
                           f"({planet['name']} 金额={amount:g} before={before:g})")
            return False
        provider = getattr(self, "_balance_provider", None)
        after = before
        _t0 = time.time()
        if delay <= 0:
            # 不等待: 直接读当前推送值 (测试/快速判定用)
            v = getattr(provider, "balance_crystal", None) if provider else None
            if isinstance(v, (int, float)):
                after = v
            logger.info(f"[余额校验] 第{self.current_round}期 即时读取: "
                       f"下注前={before:g} 当前={after:g} 判定金额={amount:g}")
        else:
            # 等待服务器 onAssetChange 推送更新余额 (下注成交后通常立即推送):
            # 期间轮询 auth.balance_crystal (推送写入, 本地零请求), 最长 delay+2.5 秒
            deadline = time.time() + delay + 2.5
            while time.time() < deadline:
                time.sleep(0.4)
                v = getattr(provider, "balance_crystal", None) if provider else None
                if isinstance(v, (int, float)):
                    after = v
                    if abs(before - v) > 1e-6:
                        break  # 推送已更新 → 可判定
            logger.info(f"[余额校验] 第{self.current_round}期 等待推送结束: "
                       f"下注前={before:g} 等待后={after:g} 耗时{time.time() - _t0:.1f}s "
                       f"(delay={delay:g}, 上限{delay + 2.5:g}s, 判定金额={amount:g})")
        spent = before - after
        if spent < 1e-6:
            planet = PLANETS[planet_id] if 0 <= planet_id < len(PLANETS) else {"name": f"房间{planet_id + 1}"}
            msg = f"余额未扣减({before:g}->{after:g}), 疑似未成交"
            self.last_bet_result = {"ok": None, "msg": msg, "data": None}
            self.last_bet_notify = {"ok": None, "msg": msg, "round": self.current_round,
                                    "planet_id": planet_id, "amount": amount,
                                    "name": planet["name"], "ts": time.time()}
            logger.warning(f"[余额校验] 第{self.current_round}期 疑似未成交: {msg} "
                           f"({planet['name']} 金额={amount:g})")
            return False
        logger.info(f"[余额校验] 第{self.current_round}期 成交确认: "
                    f"扣减 {spent:g} 晶体 ({before:g}->{after:g}, 判定金额={amount:g})")
        return True

    def _split_bet(self, amount: float) -> list:
        """
        按 APK Lq1/j;->o() 拆单规则拆分下注金额:
          金额*100 取整(分) 后按面额 [500,200,100,10,1] 贪心拆分，
          每笔金额除以 100 还原为元。
        例: 12.3 元 → 1230分 → [5.0, 5.0, 2.0, 0.1, 0.1, 0.1]
        """
        cents = int(round(amount * 100))
        bets = []
        for unit in (500, 200, 100, 10, 1):
            while cents >= unit:
                bets.append(unit / 100.0)
                cents -= unit
        return bets

    def _current_room_id(self):
        """从 current_room 提取房间 ID (1-5); 无法确定时返回 None"""
        room = self.current_room
        if isinstance(room, dict):
            v = room.get(1)
            if v is None:
                v = room.get("1")  # 兼容 str key (旧代码 place_bet 曾写入 {"1": id})
            if isinstance(v, int):
                return v
            if isinstance(v, float) and v == int(v):
                return int(v)
        elif isinstance(room, int):
            return room
        return None

    def place_bet(self, planet_id: int, amount: float, wait_response: bool = False,
                  force: bool = False):
        """
        提交下注 (拆单逐笔发送)
        注意: 自动下注路径 (_on_new_round, 运行在接收线程) 必须保持异步 send(),
        否则同步 request() 会阻塞接收循环导致死锁。GUI 手动下注在后台线程,
        可传 wait_response=True 同步获取服务器响应 (如 "battle settlement in progress")。
        :param planet_id: 星球 ID (0-4)
        :param amount: 下注金额 (0.1-1000, 最多 1 位小数)
        :param wait_response: 是否等待服务器响应 (仅限非接收线程调用)
        :param force: 手动下注时 True, 绕过引擎"本期已下注"防重复 (用户显式操作不受限)
        :return: 最后一笔请求 ID; 被防重复拦截时返回 None
        """
        # 金额校验 (APK o() 方法: 0.1~1000, 最多 1 位小数)
        if amount < 0.1 or amount > 1000:
            raise ValueError(f"下注金额须在 0.1~1000 之间: {amount}")
        cents = round(amount * 100)
        if abs(amount * 100 - cents) > 1e-6:
            raise ValueError("下注金额最多只能保留 1 位小数")
        amount = cents / 100.0  # 规整金额，避免浮点误差影响拆单

        # 房间 ID = 星球编号 (1-5)
        room_id = planet_id + 1

        # 防重复下注 (手动 force=True 时绕过, 用户显式操作不受引擎限制)
        with self._bet_lock:
            if not force and self._last_bet_round == self.current_round:
                logger.warning(f"本期已下注，跳过")
                self.last_bet_result = {"ok": False, "msg": "本期已下注，已跳过", "data": None}
                return None
            self._last_bet_round = self.current_round

        planet = PLANETS[planet_id] if planet_id < len(PLANETS) else {"id": planet_id, "name": f"星球{planet_id}"}
        logger.info(f"下注: {planet['name']} x{amount} (第{self.current_round}期, 房间{room_id})")

        # 若未进过房间或当前房间不同 → 先切换房间 (实测: 未切房间直接下注会被拒
        # "not in any room, switch room first")
        cur_room = self._current_room_id()
        if cur_room != room_id:
            if not self.ws.is_connected():
                self._mark_bet_failed(planet_id, amount, "WebSocket 连接已断开, 无法切换房间")
                raise ConnectionError("WebSocket 连接已断开, 下注未发送")
            logger.info(f"切换房间: {cur_room} -> {room_id}")
            rid = self.ws.send(ROUTES["battle_switch_room"], encode_protobuf({1: int(room_id)}))
            if rid is None:
                self._mark_bet_failed(planet_id, amount, "切换房间请求发送失败 (连接已断开)")
                raise ConnectionError("切换房间请求发送失败 (连接已断开), 下注未发送")
            time.sleep(0.6)  # 等待服务器处理切换
            self.current_room = {1: room_id}  # 本地状态更新, 避免重复切换 (int key, 与 _current_room_id 一致)

        # 拆单逐笔提交 stakeratio (APK J0 流程: 每笔间 sleep)
        bets = self._split_bet(amount)
        interval = (self.storage.get_int("run_bet_request_interval_millis", 500) if self.storage else 500) / 1000.0
        req_id = None
        resp = None
        for i, bet in enumerate(bets):
            if i > 0 and interval > 0:
                time.sleep(interval)
            body = encode_protobuf({1: float(bet), 2: int(room_id)})
            if wait_response and i == len(bets) - 1:
                # 最后一笔同步等响应, 确认成交/被拒
                try:
                    resp = self.ws.request(ROUTES["battle_stake_ratio"], body, timeout=10)
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"下注响应获取失败: {e}")
                req_id = getattr(self, "_bet_req_counter", 0) + 1
                self._bet_req_counter = req_id
            else:
                req_id = self.ws.send(ROUTES["battle_stake_ratio"], body)
                if req_id is None:
                    # 发送失败 (连接断开) → 明确提示, 不允许"假装已下注"
                    with self._bet_lock:
                        self._last_bet_round = None  # 被拒/失败 → 重置防重复标记, 允许重试
                    self._mark_bet_failed(planet_id, amount, "下注请求发送失败 (连接已断开)")
                    raise ConnectionError("下注请求发送失败 (连接已断开), 下注未发出")

        # 解析服务器响应: 错误消息在字符串字段 (实测 field5 = 'battle settlement in progress')
        if wait_response and resp is None:
            # 请求已发出但服务器无响应/超时: 明确标记"未确认", 不能当成"已成交"。
            # 同时重置防重复标记, 允许用户手动重试。
            with self._bet_lock:
                self._last_bet_round = None
            self.last_bet_result = {"ok": None, "msg": "服务器未确认 (超时/结算中)", "data": None}
            self.last_bet_notify = {"ok": None, "msg": "下注已发送, 服务器未确认",
                                    "round": self.current_round, "planet_id": planet_id,
                                    "amount": amount, "name": planet["name"], "ts": time.time()}
            logger.warning(f"下注未确认: 请求已发送但服务器无响应 (第{self.current_round}期 {planet['name']} x{amount})")
            return req_id
        self.last_bet_result = {"ok": True, "msg": "已提交", "data": resp}
        if isinstance(resp, dict):
            err = resp.get(5) or resp.get(4) or resp.get(3)
            if isinstance(err, str) and err.strip():
                self.last_bet_result = {"ok": False, "msg": err, "data": resp}
                with self._bet_lock:
                    self._last_bet_round = None  # 被拒 → 重置防重复标记, 允许下期/重试
                logger.warning(f"下注被拒: {err} (原始响应: {resp})")
                self.last_bet_notify = {"ok": False, "msg": err, "round": self.current_round,
                                        "planet_id": planet_id, "amount": amount, "ts": time.time()}
                return req_id
            else:
                logger.info(f"下注确认: 服务器响应 {resp}")
        # 下注已提交/成交 → 通知 GUI 显示下注星球+金额 (固定/AI/手动统一走这里)
        self.last_bet_notify = {"round": self.current_round, "planet_id": planet_id,
                                "amount": amount, "name": planet["name"], "ts": time.time()}
        logger.debug(f"下注完成: 拆 {len(bets)} 笔 {bets} [{req_id}]")
        return req_id

    # ====== 策略选择 ======

    def select_planet(self, history: list) -> int:
        """
        根据策略选择星球
        :param history: 历史开奖结果列表
        :return: 星球 ID (0-4)
        """
        strategy = self.storage.get_str("battle_strategy", "fixed")

        if strategy == "fixed":
            return self.storage.get_int("battle_fixed_planet", 0)

        elif strategy == "follow_dragon":
            return self._select_follow_dragon(history)

        elif strategy == "follow_explosion":
            return self._select_follow_explosion(history)

        elif strategy == "random":
            exclude = self.storage.get_int("run_exclude_mask", 0)
            available = [i for i in range(5) if not (exclude >> i) & 1]
            if not available:
                return 0
            # 有 onBattleStakeRoomDetail 下注额分布时: 优先选下注额最少的房间 (更安全)
            if self.stake_room_detail:
                ranked = sorted(
                    (p for p in available if (p + 1) in self.stake_room_detail),
                    key=lambda p: self.stake_room_detail[p + 1])
                if ranked:
                    return ranked[0]
            return random.choice(available)

        elif strategy == "pattern":
            # 学习算法: 直接取最高分 (最安全) 房间; 把握判断由 _on_new_round 的 decide() 负责
            room, _reason, _gap = self.pattern.decide()
            return (room - 1) if room is not None else 0

        else:
            return self.storage.get_int("battle_fixed_planet", 0)

    def _select_follow_dragon(self, history: list) -> int:
        """
        跟龙策略：选择连续未爆炸局数最长的星球
        只在连续未爆达到阈值时触发
        """
        threshold = self.storage.get_int("run_dragon_threshold", 3)
        upper_limit = self.storage.get_int("run_dragon_upper_limit", 10)

        # 统计每个星球连续未爆次数
        streaks = defaultdict(int)
        for record in reversed(history):
            exploded = record.get("exploded_planet") or record.get("result", -1)
            for pid in range(5):
                if pid != exploded:
                    streaks[pid] += 1
                else:
                    if streaks[pid] == 0:
                        streaks[pid] = 0  # 重置

        # 找到连续未爆最长的星球
        best_planet = max(streaks, key=streaks.get)
        best_streak = streaks[best_planet]

        if best_streak >= threshold and best_streak <= upper_limit:
            logger.info(f"跟龙策略: 选择 {PLANETS[best_planet]['name']} (连续未爆 {best_streak} 期)")
            return best_planet
        else:
            logger.info(f"跟龙策略: 无合适目标 (最长 {best_streak} 期)")
            return self.storage.get_int("battle_fixed_planet", 0)

    def _select_follow_explosion(self, history: list) -> int:
        """
        反爆策略: 选择最近 N 期爆炸次数最少的星球 (避开炸弹房, 押安全房)。
        游戏规则: 爆炸的房间没有奖励, 押中"不爆炸"的房间才赢。
        """
        recent = list(history)[-20:] if history else []
        counts = [0] * 5
        for record in recent:
            exploded = record.get("exploded_planet") or record.get("result", -1)
            if isinstance(exploded, int) and 0 <= exploded < 5:
                counts[exploded] += 1
        # 选最近爆炸次数最少的星球; 平局取房间号较小者
        min_count = min(counts) if recent else 0
        candidates = [i for i, c in enumerate(counts) if c == min_count]
        best = candidates[0] if candidates else 0
        logger.info(f"反爆策略: 选择 {PLANETS[best]['name']} (最近{len(recent)}期爆炸{min_count}次最少)")
        return best

    def calculate_bet_amount(self) -> float:
        """
        计算下注金额
        支持：固定金额、倍投 (martingale)、滚雪球 (snowball)
        """
        base_amount = self.storage.get_float("battle_stake", 1.0)
        strategy = self.storage.get_str("battle_strategy", "fixed")

        if strategy == "martingale":
            # 倍投: 按序列递增
            sequence_str = self.storage.get_str("run_martingale_sequence", "1-2-3-4")
            try:
                sequence = [float(x) for x in sequence_str.split("-")]
                idx = self.consecutive_losses % len(sequence)
                return base_amount * sequence[idx]
            except ValueError:
                return base_amount

        elif strategy == "snowball":
            # 滚雪球: 盈利后追加，失败后重置
            if self.consecutive_wins > 0:
                multiplier = 2 ** (self.consecutive_wins - 1)
                return base_amount * multiplier
            return base_amount

        return base_amount

    # ====== 事件处理 ======

    def _on_server_throttled(self, data=None):
        """服务器限流信号 (PIT-500 no servers available, ws_client 解码失败时触发):
        立即停止一切主动 gameenter 请求 (轮询/进入竞技场), 等待推送恢复连接。"""
        self._poll_suppressed = True
        self._abnormal_enter_count = 0
        self._poll_timeouts = 0
        logger.error("收到服务器限流信号 (PIT-xxx): 暂停主动轮询/进入竞技场, 等待推送恢复")

    def _on_new_round(self, data: dict):
        """新一期开始 (抓包实测: {1: round_id, 2: round_id})"""
        round_id = data.get(1) or data.get(2)
        if not round_id:
            logger.warning(f"onBattleNewRound 缺少 round_id: {data}")
            return
        # v3: 推送正常 = 连接未被限流 → 刷新推送时间戳并解除轮询抑制
        self._last_push_ts = time.time()
        self._poll_suppressed = False
        try:
            self.current_round = int(round_id)  # 统一 int, 避免 str/int 混用导致显示匹配失败
        except (TypeError, ValueError):
            self.current_round = round_id
        self.round_start_local = time.time()  # 记录本期开始时间 (倒计时基准)
        self.stake_room_detail = {}  # 新一期: 清空上一期的房间下注额快照
        logger.info(f"=== 新一期: {self.current_round} ===")
        self._maybe_auto_bet("onBattleNewRound")

    def _maybe_auto_bet(self, source: str):
        """
        新一期自动下注统一入口 (onBattleNewRound 推送 / onBattleRoomListPush 期数变化共用)。
        期级防重: 同一期只决策一次 (已下注/已跳过均记录), 避免两个推送都触发时双注。
        """
        if getattr(self, "_auto_bet_round_done", None) == self.current_round:
            logger.debug(f"[{source}] 本期已决策过, 跳过重复触发 (第{self.current_round}期)")
            return
        self._auto_bet_round_done = self.current_round
        self._last_bet_round = None  # 新一期重置防重复下注标记

        # —— 决策上下文日志 (每期一条, 便于观察挂机时判断依据与实际参数) ——
        _remain = None
        _end = getattr(self, "round_end_local", None)
        if isinstance(_end, (int, float)):
            _remain = max(0, int(_end - time.time()))
        _st = self.storage
        logger.info(
            f"[下注决策] 第{self.current_round}期 触发源={source} "
            f"倒计时剩{_remain if _remain is not None else '无数据'}s "
            f"auto_bet={(_st.get_bool('auto_bet_enabled') if _st else False)} "
            f"ai_bet={(_st.get_bool('ai_bet_enabled') if _st else False)} "
            f"strategy={(_st.get_str('battle_strategy', 'pattern') if _st else '?')}")

        # 自动下注总开关 (GUI「自动下注」开关, 默认关闭):
        # 未开启时 AI / 固定策略均不自动下注 (手动下注不受影响)
        if not self.storage.get_bool("auto_bet_enabled"):
            logger.info("自动下注未开启 (auto_bet_enabled=false), 本期跳过")
            return

        # v5: 上期未中 → 跳过剩余期数 (run_skip_after_loss_* 配置, GUI 设置页可调)。
        # 每期决策一次入口, 这里递减计数, 期间自动下注停手 (手动下注不受影响)。
        if getattr(self, "_skip_remaining", 0) > 0:
            self._skip_remaining -= 1
            logger.info(f"未中跳期中: 跳过本期(第{self.current_round}期)自动下注, 剩余 {self._skip_remaining} 期")
            return

        # 手动停止 (GUI「停止」按钮): 本期不自动下注
        if self._auto_bet_stopped:
            logger.info("自动下注已被手动停止, 本期跳过")
            return

        # 开奖倒计时 <5 秒: 刚下注就开奖/结算, 服务器大概率拒绝或来不及, 本期跳过
        if self.should_skip_due_to_countdown():
            return

        # AI 下注模式: 最近N期历史 + 房间池交给 AI 决策, 异步不阻塞接收线程
        if self.storage and self.storage.get_bool("ai_bet_enabled"):
            self._start_ai_bet()
            return

        # 本地"持续学习"算法 (strategy=pattern): 多因子打分选最安全房间,
        # 把握不足时不下注 (保证胜率); 纯本地零延迟, 替代 AI 分析
        if self.storage.get_str("battle_strategy", "pattern") == "pattern":
            # —— 学习算法决策日志: 各房间安全分 (越高=近期爆炸越少=越安全) ——
            if hasattr(self.pattern, "score"):
                try:
                    _scores = self.pattern.score()
                    logger.info("[学习算法] 各房间安全分: " + ", ".join(
                        f"{PLANETS[i]['name']}={s:.4f}" for i, s in enumerate(_scores)))
                except Exception:  # noqa: BLE001
                    pass
            room, reason, _gap = self.pattern.decide()
            logger.info(f"[学习算法] decide() → 房间{room} 理由={reason!r} gap={_gap}")
            if room is None:
                self.ai_last_decision = {"skipped": True, "reason": reason}
                self._record_skip(self.current_round, reason)
                logger.info(f"学习算法选择不下注: {reason}")
                return
            picked = room
            picked_reason = reason
            # 防单调: 连续押同一房间超过 pattern_max_same_rounds 期 → 轮换到次安全房间
            # (仍是安全房间, 避免"永远押金星/永远押同一个"的单调观感与风险集中;
            #  允许连续押 max_same 期, 第 max_same+1 期起轮换一次再重新计数)
            max_same = self.storage.get_int("pattern_max_same_rounds", 5)
            if max_same > 0:
                last = getattr(self, "_pattern_last_room", None)
                cnt = getattr(self, "_pattern_same_count", 0)
                logger.info(f"[学习算法] 防单调状态: 上次房间={last} 连续期数={cnt} 阈值={max_same}")
                if last == room:
                    cnt += 1
                else:
                    last = room
                    cnt = 1
                if cnt > max_same and hasattr(self.pattern, "decide_rank"):
                    alt = self.pattern.decide_rank(2)  # 次安全房间
                    if alt is not None and alt != room:
                        picked = alt
                        cnt = 0  # 轮换后重新计数
                        picked_reason = (f"连续{max_same + 1}期押{PLANETS[room - 1]['name']}, "
                                         f"防单调轮换到次安全房间{alt}")
                        logger.info(f"[学习算法] 触发防单调轮换: "
                                    f"{PLANETS[room - 1]['name']} → 次安全房间{alt}")
                self._pattern_last_room = last
                self._pattern_same_count = cnt
            planet_id = picked - 1
            amount = self.calculate_bet_amount()
            logger.info(f"[学习算法] 决策结果: 押{PLANETS[planet_id]['name']} (房间{picked}) "
                        f"金额={amount} 理由={picked_reason}")
            logger.info(f"学习算法下注: {PLANETS[planet_id]['name']} x{amount} ({picked_reason})")
            # 独立线程执行 (内部 wait_response=True 等服务器确认, 不阻塞接收/轮询线程)
            threading.Thread(target=self._bet_fixed_round, args=(planet_id, amount),
                             kwargs={"source": "pattern"}, daemon=True).start()
            return

        # 固定策略: 跳房检查 → 选择星球 → 独立线程下注 (跳房含倒计时, 不阻塞接收线程)
        threading.Thread(target=self._fixed_strategy_bet, daemon=True).start()

    def _fixed_strategy_bet(self):
        """固定策略下注 (独立后台线程): 选星球 → 统一下注流程 (含随机下注时间)"""
        planet_id = self.select_planet(self.result_history)
        amount = self.calculate_bet_amount()
        # 排查: 明确标注下注来源 (当前 AI 未启用时是固定策略在下注, 非 AI 决策)
        logger.info(f"固定策略下注: {PLANETS[planet_id]['name']} x{amount} "
                    f"(strategy={self.storage.get_str('battle_strategy', 'fixed')}, "
                    f"fixed_planet={self.storage.get_int('battle_fixed_planet', 0)})")
        self._bet_fixed_round(planet_id, amount, source="fixed")

    # ====== AI 下注决策 ======

    def _start_ai_bet(self):
        """新一期触发: 启动 AI 决策线程 (每期一次, 防重复)"""
        with self._ai_bet_lock:
            if self._ai_bet_pending:
                logger.debug("AI 决策已在进行中, 跳过重复启动")
                return
            self._ai_bet_pending = True
        threading.Thread(target=self._ai_bet_round, daemon=True).start()

    def _ai_bet_round(self):
        """
        AI 决策并下注 (后台线程)。
        上下文 = 最近 N 期开奖历史 + 当前各房间池 → OpenAI 兼容接口判断下注房间。
        决策必须在开奖前 ai_advance_seconds 秒返回, 超时/失败则跳过本期。
        """
        try:
            # 决策截止时间: 本期开奖时刻 - 提前秒数 (开奖时刻优先用房间推送的
            # 结束时间戳, 未更新时按本期开始 + 60 秒兜底)
            start = self.round_start_local or time.time()
            end = self.round_end_local if (self.round_end_local and self.round_end_local > start) \
                else start + 60
            advance = self.storage.get_int("ai_advance_seconds", 5) if self.storage else 5
            deadline = end - advance

            # 盈亏目标/止损上限触发则本期不投
            if self._check_profit_loss_control():
                self.ai_last_decision = {"skipped": True, "reason": "盈亏控制触发, 跳过"}
                return

            # 收集上下文
            history = self.result_history[-20:] if self.result_history else []
            pools = self.room_pools or {}
            if not pools:
                self.ai_last_decision = {"skipped": True, "reason": "房间池数据为空, 跳过"}
                logger.warning("AI 下注: 房间池数据为空, 跳过本期")
                return

            # AI 决策 (内部带截止时间; 超时抛 AIBetError)
            # 当前战绩 (期数/胜率/总盈亏) 一并发给 AI 参考, AI 无法推算时可选择不下注
            stats = self.get_settlement_stats()
            decision = self.ai_advisor.advise(history, pools, deadline, stats)

            # AI 选择不下注: 本期跳过, 不留下注记录 (无把握时宁可不投, 保证胜率)
            if decision.get("skip"):
                reason = decision.get("reason", "AI 选择不下注")
                self.ai_last_decision = {"skipped": True, "reason": reason}
                self._record_skip(self.current_round, reason)
                logger.info(f"AI 选择不下注: {reason} 本期跳过")
                return

            room = decision["room"]
            planet_id = room - 1  # 房间号1-N → 星球ID 0-(N-1)
            if not (0 <= planet_id < len(PLANETS)):
                # 房间号超出星球列表 (如第 6 房间) 时直接按房间号下注
                planet_id = room - 1
            planet_name = PLANETS[planet_id]["name"] if 0 <= planet_id < len(PLANETS) \
                else f"房间{room}"
            # 金额由本地配置 (ai_stake) 统一控制, 不使用 AI 返回的金额
            amount = (self.storage.get_float("ai_stake", 1.0) if self.storage else 1.0)

            # 截止时间双重校验 (advise 已查, 防止请求返回瞬间已过点)
            if time.time() >= deadline:
                self.ai_last_decision = {"skipped": True, "reason": "AI 返回时已过截止时间"}
                logger.warning("AI 下注: 返回时已过截止时间, 本期跳过")
                return

            # 下注间隔 (与固定策略一致, 避免与推送风暴撞车)
            interval = (self.storage.get_int("run_bet_request_interval_millis", 500)
                        if self.storage else 500) / 1000.0
            time.sleep(interval)
            self.place_bet(planet_id, amount, wait_response=True)  # 独立线程, 可同步等服务器确认

            # 依据服务器明确响应判定成交/被拒/未确认 (place_bet 已设置 last_bet_result)
            lr = getattr(self, "last_bet_result", None)
            if isinstance(lr, dict) and lr.get("ok") is False:
                logger.warning(f"AI 下注被拒: {lr.get('msg')}")
                return
            if isinstance(lr, dict) and lr.get("ok") is None:
                logger.warning(f"AI 下注未确认: {lr.get('msg')}")
                return

            self.ai_last_decision = {"room": room, "amount": amount,
                                     "reason": decision.get("reason", "")}
            # 下注成交 (内存记录星球; 官方 record/recentrecord 无此字段, 不持久化)
            self.bet_history.append({
                "round": self.current_round,
                "planet_id": planet_id,
                "amount": amount,
                "time": time.time(),
                "source": "ai",
            })
            logger.info(f"AI 下注完成: 房间{room} {planet_name} 金额={amount}")
        except Exception as e:  # noqa: BLE001 (超时/网络/解析错误统一跳过)
            logger.warning(f"AI 下注本期跳过: {e}", exc_info=True)
            self.ai_last_decision = {"skipped": True, "reason": str(e)}
        finally:
            with self._ai_bet_lock:
                self._ai_bet_pending = False

    def _on_result(self, data: dict):
        """
        开奖结果公布 (抓包实测 2026-08-13):
        {1: 结算序号, 2: 结果房间号(bytes/str, 值=1-5), 7: 时间戳,
         14: double(奖金池), 15: double(倍率)}
        带个人明细时: 3: 我的下注额, 4: 返还金额, 5: 钥匙奖励, 13: 净盈亏
        个人明细优先用于结算 (不依赖 bet_history, 手动/自动下注均准确)。
        """
        settle_seq = data.get(1)
        ts = data.get(7)
        v2 = data.get(2)
        # field2 可能是多字节 (一场爆炸多个星球, 实测 '\x01\x02' = 星球1、2),
        # 也可能是单值 varint (int, 单个星球爆炸时 protobuf 会直接编码为 varint)
        result_rooms = []
        if isinstance(v2, int) and v2 > 0:
            result_rooms = [v2]
        elif isinstance(v2, bytes):
            result_rooms = [int(b) for b in v2 if b]
        elif isinstance(v2, str):
            result_rooms = [ord(c) for c in v2 if c and ord(c) >= 1]
        result_room = result_rooms[0] if result_rooms else None
        f14 = data.get(14)
        f15 = data.get(15)
        logger.info(
            f"=== 开奖结算: 序号={settle_seq}, 结果房间={result_rooms}, "
            f"f14={f14}, f15={f15}, 第{self.current_round}期, 原始={data} ===")
        logger.info(
            f"--- 个人明细字段: f3(我的下注)={data.get(3)!r} 类型={type(data.get(3)).__name__}, "
            f"f4(返还)={data.get(4)!r}, f5(钥匙)={data.get(5)!r}, f13(净盈亏)={data.get(13)!r} ---")

        # 幂等: GUI 与 start() 各注册一次 onBattleResult, 同一推送可能处理两次
        if settle_seq is not None and self.result_history and \
                self.result_history[-1].get("settle_seq") == settle_seq:
            logger.debug(f"重复开奖推送已忽略: settle_seq={settle_seq}")
            return
        self.result_history.append({
            "round": self.current_round,
            "settle_seq": settle_seq,
            "result_room": result_room,
            "result_rooms": result_rooms,
            "amount_14": f14,
            "amount_15": f15,
            "raw": data,
            "time": time.time(),
        })
        # 持续学习: 每期结算后用爆炸房间更新本地模型 (低延迟实时决策)
        if result_rooms:
            self.pattern.learn(result_rooms)

        round_id = self.current_round

        # 个人结算明细优先 (实测: field3=我的下注, field4=返还, field5=钥匙奖励, field13=净盈亏)
        my_stake = data.get(3)
        my_return = data.get(4)
        my_key = data.get(5)
        my_profit = data.get(13)
        if isinstance(my_stake, (int, float)):
            stake_total = round(float(my_stake), 4)
            if isinstance(my_profit, (int, float)):
                profit = round(float(my_profit), 4)
            elif isinstance(my_return, (int, float)):
                profit = round(float(my_return) - stake_total, 4)
            else:
                profit = round(-stake_total, 4)
            won = profit > 0
            self.settlements.append({
                "round": round_id,
                "settle_seq": settle_seq,
                "result_room": result_room,
                "stake": stake_total,
                "profit": profit,
                "key_reward": my_key,
                "won": won,
                "odds": f15,
                "time": time.time(),
            })
            logger.info(
                f"=== 我的结算: 第{round_id}期 下注{stake_total} 返还{my_return} "
                f"净盈亏{profit:+.4g} 钥匙奖励{my_key} {'中奖' if won else '未中'} ===")
            if len(self.settlements) > 100:
                self.settlements = self.settlements[-100:]
            if len(self.result_history) > 100:
                self.result_history = self.result_history[-100:]
            self._save_history()  # 持久化开奖记录 (最近100期)
            return

        # 无个人明细 → 用 bet_history 推算; bet_history 无该期记录 = 本期未下注
        # (AI 超时/失败/空池跳过时不留任何记录), 不生成结算, 避免参与记录
        # 凭空出现"金额0/随机房间"干扰项
        round_bets = [b for b in self.bet_history if b.get("round") == round_id]
        stake_total = round(sum(b.get("amount", 0) for b in round_bets), 4)
        if not round_bets or stake_total <= 0:
            logger.info(f"=== 第{round_id}期无下注记录, 跳过结算 ===")
            if len(self.result_history) > 100:
                self.result_history = self.result_history[-100:]
            self._save_history()  # 持久化开奖记录 (本期结果已记录, 无结算)
            return
        # 游戏规则: 爆炸的房间没有奖励, 押中"不爆炸"的房间才赢 (瓜分爆炸房间的奖金)。
        # 多房间爆炸时: 只要下注房间不在爆炸列表里即为安全。
        exploded = {r for r in result_rooms if isinstance(r, int)}
        hit = bool(exploded) and any(
            int(b.get("planet_id", -1)) + 1 not in exploded for b in round_bets)
        # 无个人明细时, f15 的语义未完全确认(协议只标注 double), 用它推算的盈亏只能作估算,
        # 实际入账以服务器流水 (assetrecord battle_reward) 为准。
        estimated = True
        if hit and isinstance(f15, (int, float)):
            profit = round(stake_total * float(f15) - stake_total, 4)
        else:
            profit = round(-stake_total, 4)
        self.settlements.append({
            "round": round_id,
            "settle_seq": settle_seq,
            "result_room": result_room,
            "stake": stake_total,
            "odds": f15 if isinstance(f15, (int, float)) else None,
            "profit": profit,
            "won": hit,
            "estimated": estimated,
            "time": time.time(),
        })
        logger.info(
            f"=== 我的结算(估算): 第{round_id}期 下注={stake_total} 中奖={hit} "
            f"盈亏约={profit:+} (无个人明细, 以服务器流水为准) ===")
        # v5: 未中 → 随机跳过 1~3 期再自动下注 (配置 run_skip_after_loss_*)
        self._maybe_schedule_skip_after_loss(hit)
        if len(self.settlements) > 100:
            self.settlements = self.settlements[-100:]

        # 只保留最近 100 条历史
        if len(self.result_history) > 100:
            self.result_history = self.result_history[-100:]
        self._save_history()  # 持久化开奖记录 (最近100期)

    def _on_room_list_push(self, data: dict):
        """房间列表推送 (抓包实测 2026-08-12):
        {1: [5个房间 repeated], 2: 期数, 3: 1(常量), 4: 时间戳}
        房间 = {1: 房间号(1-5), 2: 下注池(double), 3: [{2: 玩家ID}], 4: 下注数}
        重要: 某些服务器版本不推 onBattleNewRound, 只推本事件 → 期数变化
        同样代表"新一期开始", 必须触发自动下注 (否则一直不下注)。"""
        # v3: 推送正常 → 刷新推送时间戳并解除轮询抑制
        self._last_push_ts = time.time()
        self._poll_suppressed = False
        old_round = self.current_round
        round_id = data.get(2)
        if round_id:
            try:
                self.current_round = int(round_id)  # 统一 int, 避免 str/int 混用
            except (TypeError, ValueError):
                self.current_round = round_id
        self.round_start_local = time.time()  # 推送到达时间作为本期计时基准
        if old_round != self.current_round:
            self.stake_room_detail = {}  # 期数变化: 清空上一期快照
        # 实测 (2026-08-13): 推送 field4 = 本期开奖结束时间戳 (与 gameenter field6 一致)
        ts = data.get(4)
        if isinstance(ts, (int, float)) and ts > 0:
            ts = int(ts)
            now = int(time.time())
            if ts <= 300:
                self.round_end_local = now + ts
            elif now < ts <= now + 3600:
                self.round_end_local = ts
        rooms = data.get(1)
        self._parse_rooms(rooms, round_id or self.current_round)
        if isinstance(rooms, list) and rooms:
            self.current_room = rooms[-1]
        # 期数变化 = 新一期开始 → 自动下注 (onBattleNewRound 可能不推送, 这里兜底)
        if old_round != self.current_round:
            logger.info(f"=== 新一期 (房间推送): {self.current_round} ===")
            self._maybe_auto_bet("onBattleRoomListPush")

    # ====== 每期轮询监测 (兜底, 按"倒计时结束 = 新一期"触发下注) ======

    def _start_round_poll(self):
        """启动轮询线程: 定期查询 gameenter 的当前期号, 期号变化 → 触发自动下注。
        用于服务器不推送 onBattleNewRound / onBattleRoomListPush 时也能真正下注。"""
        if self._round_poll_thread and self._round_poll_thread.is_alive():
            return
        self._round_poll_stop.clear()
        self._round_poll_thread = threading.Thread(target=self._round_poll_loop, daemon=True)
        self._round_poll_thread.start()
        logger.info(f"已启动每期轮询监测 (间隔 {self._round_poll_interval}s, gameenter 期号变化触发下注)")

    def _stop_round_poll(self):
        """停止轮询线程"""
        self._round_poll_stop.set()
        if self._round_poll_thread:
            self._round_poll_thread = None

    def _round_poll_loop(self):
        """轮询循环 (v3 风控修复): 纯兜底, 推送正常时零主动请求。
        推送 (onBattleNewRound/onBattleRoomListPush) 每期都在推 → 期号/下注全由
        推送驱动; 仅当推送静默超过 _poll_idle_interval (90s) 才发一次 gameenter
        兜底 (期号变化 → 触发 _maybe_auto_bet, 防重保证每期只决策一次)。
        静默解析 (不打"进入竞技场"日志): 只更新期号/倒计时/房间池。
        限流抑制: _poll_suppressed=True (PIT-500 / 缺期号异常响应) 时停止一切
        主动 gameenter; 连续 3 次请求失败判定连接假死 → 强制断开由 ensure_connection 拉起。"""
        while not self._round_poll_stop.is_set():
            time.sleep(self._round_poll_interval)
            if not self._running:
                continue
            if not self.ws or not self.ws.is_connected():
                # 断线自动重连 (内部 10 秒节流, 成功后可恢复竞技场会话):
                # 旧实现直接 continue 死等, 连接断开后期号/倒计时/自动下注全部
                # 冻结, 表现为"运行一会就卡住不刷新"。
                self.ensure_connection()
                continue
            # v3 风控修复: 收到限流信号后禁止主动 gameenter (靠推送恢复)
            if self._poll_suppressed:
                continue
            # 推送静默不足阈值 → 视为推送正常, 零主动请求 (避免反复"进入竞技场"被限流)
            if time.time() - self._last_push_ts < self._poll_idle_interval:
                continue
            try:
                data = self.ws.request(ROUTES["game_enter"], encode_protobuf({1: 1001}), timeout=8)
                self._poll_timeouts = 0  # 请求成功, 清零连续失败计数
            except Exception as e:  # noqa: BLE001
                self._poll_timeouts = getattr(self, "_poll_timeouts", 0) + 1
                if self._poll_timeouts == 1:
                    logger.warning("轮询 gameenter 失败 (%s), 累计 %d 次后强制重连", e, 3)
                logger.debug(f"轮询查询当前期失败: {e}")
                if self._poll_timeouts >= 3:
                    logger.warning("gameenter 连续 %d 次失败, 判定连接假死, 强制断开重连",
                                   self._poll_timeouts)
                    self._poll_timeouts = 0
                    try:
                        self.ws.disconnect()
                    except Exception:  # noqa: BLE001
                        pass
                    self.ensure_connection()
                continue
            if not isinstance(data, dict) or not data:
                continue
            rid = data.get(4)
            if not rid:
                # v3 风控修复: 缺期号 = 服务器限流/降级响应 (实测限流前键从 11 个骤变
                # 为 [1,3,5], field4 消失). 连续 3 次 → 抑制轮询, 不再打已降级的服务器.
                self._abnormal_enter_count = getattr(self, "_abnormal_enter_count", 0) + 1
                if self._abnormal_enter_count >= 3:
                    logger.warning("gameenter 连续 %d 次无期号响应, 判定服务器限流降级, 暂停主动轮询",
                                   self._abnormal_enter_count)
                    self._abnormal_enter_count = 0
                    self._poll_suppressed = True
                continue
            self._abnormal_enter_count = 0
            try:
                rid = int(rid)
            except (TypeError, ValueError):
                continue
            if rid != self._last_poll_round:
                self._last_poll_round = rid
                if rid != self.current_round:
                    logger.info(f"=== 新一期 (轮询监测): {rid} ===")
                    self.current_round = rid
                    self.round_start_local = time.time()
                    # 静默更新倒计时 (gameenter field6 结束时间戳, 兼容 field7/8)
                    now = int(time.time())
                    for k in (6, 7, 8):
                        v = data.get(k)
                        if isinstance(v, (int, float)) and v > 0:
                            v = int(v)
                            if v <= 300:
                                self.round_end_local = now + v
                            elif now < v <= now + 3600:
                                self.round_end_local = v
                            break
                self._maybe_auto_bet("round_poll")

    def _on_room_update(self, data: dict):
        """房间数据更新"""
        logger.debug(f"房间更新: {data}")

    def _on_stake_bet(self, data: dict):
        """下注回调"""
        logger.info(f"下注确认推送: {data}")

    def _on_stake_room_detail(self, data: dict):
        """房间下注详情推送 (capture3 实测 2026-08-14):
        {1: [5个房间 repeated {1: 房间号, 2: 下注额(double)}]}
        → self.stake_room_detail = {房间号: 下注额}, 供选房间参考 (下注少的房间更安全)"""
        rooms = data.get(1) or (data if isinstance(data, list) else None)
        detail = {}
        if isinstance(rooms, list):
            for item in rooms:
                if not isinstance(item, dict):
                    continue
                rid = item.get(1)
                stake = item.get(2)
                if rid is not None and isinstance(stake, (int, float)):
                    detail[int(rid)] = round(float(stake), 2)
        if detail:
            self.stake_room_detail = detail
            order = ", ".join(f"房间{r}:{v}" for r, v in sorted(detail.items()))
            logger.info(f"房间下注额分布: {order}")
        elif rooms:
            self.current_room = rooms
            logger.debug(f"房间详情: {rooms}")

    def _on_switch_room(self, data: dict):
        """切换房间回调"""
        logger.info(f"房间切换结果: {data}")

    # ====== 盈亏控制 ======

    def _check_profit_loss_control(self) -> bool:
        """
        检查盈亏目标控制
        :return: True 表示应该停止下注
        """
        profit_target = self.storage.get_float("run_profit_target", 0)
        loss_target = self.storage.get_float("run_loss_target", 0)

        if profit_target > 0 and self.total_profit >= profit_target:
            action = self.storage.get_str("run_profit_action", "stop")
            logger.info(f"盈利目标达成 ({self.total_profit} >= {profit_target}), 执行: {action}")
            if action == "stop":
                self.stop()
            return True

        if loss_target > 0 and self.total_loss >= loss_target:
            action = self.storage.get_str("run_loss_action", "stop")
            logger.info(f"亏损上限触发 ({self.total_loss} >= {loss_target}), 执行: {action}")
            if action == "stop":
                self.stop()
            return True

        return False

    def _maybe_schedule_skip_after_loss(self, won: bool):
        """v5: 上期未中 → 随机跳过 run_skip_after_loss_min~max 期再恢复自动下注。
        配置项在 GUI 设置页「未中跳期」可调; 命中跳过时记入 _skip_history。"""
        if won:
            return
        if not self.storage or not self.storage.get_bool("run_skip_after_loss_enabled", False):
            return
        _min = max(1, self.storage.get_int("run_skip_after_loss_min", 1))
        _max = self.storage.get_int("run_skip_after_loss_max", 3)
        if _max < _min:
            _max = _min
        self._skip_remaining = random.randint(_min, _max)
        self._skip_history.append({
            "round": getattr(self, "current_round", None),
            "skip": self._skip_remaining,
            "time": time.time(),
        })
        if len(self._skip_history) > 20:
            self._skip_history = self._skip_history[-20:]
        logger.info(f"上期未中 → 随机跳过 {self._skip_remaining} 期后自动下注 (范围 {_min}~{_max})")

    def _check_consecutive_control(self):
        """检查连续盈亏控制"""
        # 连续亏损
        if self.storage.get_bool("run_consecutive_loss_enabled"):
            loss_limit = self.storage.get_int("run_consecutive_loss_count", 3)
            if self.consecutive_losses >= loss_limit:
                action = self.storage.get_str("run_consecutive_loss_action", "stop")
                logger.info(f"连续亏损 {self.consecutive_losses} 期 >= {loss_limit}, 执行: {action}")
                if action == "stop":
                    self.stop()
                elif action == "pause":
                    pause_rounds = self.storage.get_int("run_consecutive_loss_pause_rounds", 5)
                    logger.info(f"暂停 {pause_rounds} 期")
                    self.consecutive_losses = 0

        # 连续盈利
        if self.storage.get_bool("run_consecutive_win_enabled"):
            win_limit = self.storage.get_int("run_consecutive_win_count", 5)
            if self.consecutive_wins >= win_limit:
                action = self.storage.get_str("run_consecutive_win_action", "pause")
                logger.info(f"连续盈利 {self.consecutive_wins} 期 >= {win_limit}, 执行: {action}")
                if action == "stop":
                    self.stop()
                elif action == "pause":
                    pause_rounds = self.storage.get_int("run_consecutive_win_pause_rounds", 5)
                    logger.info(f"暂停 {pause_rounds} 期")
                    self.consecutive_wins = 0

    def _random_bet_delay(self):
        """v7: 随机下注时间 — 开奖倒计时窗口内随机延迟 1~countdown 秒再下注,
        模拟真人犹豫片刻 (每期下注时刻随机分布, 不再固定时刻下注).
        替代原"倒计时自动跳房": 跳房每期固定 sleep 5s + battle_switch_room 请求,
        切换房间请求频繁且行为机械, 是服务器风控判定特征.
        countdown 复用 run_jump_room_countdown 配置 (默认 5s, GUI 无控件, 可在 config.json 调)."""
        countdown = max(1, self.storage.get_int("run_jump_room_countdown", 5))
        delay = random.randint(1, countdown)
        logger.info(f"随机下注延迟 {delay}s (开奖倒计时内随机时刻下注)...")
        time.sleep(delay)

    # ====== 断线自动重连 ======

    def ensure_connection(self, timeout: int = 10) -> bool:
        """
        检测连接; 断开时自动重连并恢复竞技场会话 (由轮询线程保活调用)。
        重连流程与登录一致: ws.connect → 快速登录 → 密钥交换 → enter_game
        (恢复期号/倒计时/房间池, 内部会触发当期下注决策)。
        退避节流 (30s→60s→120s→240s→300s 封顶): 连接被服务器风控踢线后,
        高频重连只会加剧风控 (fast_login 也被服务器判异常), 退避等待风控冷却。
        :return: True=已连接 (或重连成功); False=仍断开
        """
        if self.ws and self.ws.is_connected():
            return True
        now = time.time()
        with self._reconnect_lock:
            if now - self._last_reconnect_ts < self._reconnect_delay:
                logger.debug(f"自动重连节流中 (退避 {self._reconnect_delay:.0f}s, "
                             f"已过 {now - self._last_reconnect_ts:.0f}s)")
                return False  # 退避期内不重复尝试
            self._last_reconnect_ts = now
            try:
                logger.warning("检测到连接断开, 尝试自动重连...")
                if not self.ws.connect(timeout=timeout):
                    logger.error("自动重连失败: 无法建立 WebSocket 连接")
                    self._reconnect_delay = min(self._reconnect_delay * 2, 300.0)
                    return False
                auth = getattr(self, "_balance_provider", None)
                if auth is None or not callable(getattr(auth, "load_session", None)):
                    logger.error("自动重连失败: 未注入认证提供者 (auth)")
                    self._reconnect_delay = min(self._reconnect_delay * 2, 300.0)
                    return False
                if not auth.load_session():
                    logger.error("自动重连失败: 无缓存会话 (session 文件缺失)")
                    self._reconnect_delay = min(self._reconnect_delay * 2, 300.0)
                    return False
                if not auth.fast_login():
                    _why = getattr(auth, "last_fast_login_error", None) or "未知原因"
                    # 客户端限频拦截 ≠ 服务器故障: 连接刚建好, 只是 fast_login 30s
                    # 限频窗口未过 (重连退避 45s 起步后本不应出现, 但余额刷新等
                    # 其他路径可能刚调用过 fast_login)。此时原地等剩余窗口后重试,
                    # 而不是断开重建连接 (重建只会再触发一次握手/风控探测)。
                    if "客户端限频拦截" in _why:
                        _auth = auth
                        _min_int = getattr(_auth, "_fast_login_min_interval", 30.0)
                        _last_ts = getattr(_auth, "_last_fast_login_ts", 0.0)
                        wait = max(0.0, _min_int - (time.time() - _last_ts)) + 0.5
                        logger.warning(f"快速登录被本地限频拦截, 等待 {wait:.0f}s 后原地重试...")
                        time.sleep(wait)
                        if _auth.fast_login():
                            logger.info("等待限频窗口后快速登录成功")
                        else:
                            _why = getattr(_auth, "last_fast_login_error", None) or "未知原因"
                            logger.error(f"自动重连失败: 快速登录未通过 ({_why})")
                            self._reconnect_delay = min(self._reconnect_delay * 2, 300.0)
                            return False
                    else:
                        logger.error(f"自动重连失败: 快速登录未通过 ({_why})")
                        self._reconnect_delay = min(self._reconnect_delay * 2, 300.0)
                        return False
                if callable(getattr(auth, "key_exchange", None)) and not auth.key_exchange():
                    logger.error("自动重连失败: 密钥交换未通过")
                    self._reconnect_delay = min(self._reconnect_delay * 2, 300.0)
                    return False
                self.enter_game()  # 恢复竞技场会话 (期号/倒计时/房间池), 内部触发当期下注决策
                self._reconnect_delay = 45.0  # 重连成功 → 退避重置为初始值 (45s, 需 > 30s 限频窗口)
                logger.info("自动重连成功, 竞技场会话已恢复")
                return True
            except Exception as e:  # noqa: BLE001
                logger.error(f"自动重连异常: {e}")
                self._reconnect_delay = min(self._reconnect_delay * 2, 300.0)
                return False

    # ====== 生命周期 ======

    def start(self):
        """启动竞技场自动化"""
        if self._running:
            logger.warning("竞技场自动化已在运行")
            return

        self._running = True
        self._stop_event.clear()

        # 注册事件监听
        self.ws.on("onBattleNewRound", self._on_new_round)
        self.ws.on("onBattleResult", self._on_result)
        self.ws.on("onBattleRoomListPush", self._on_room_list_push)
        self.ws.on("onBattleRoomUpdate", self._on_room_update)
        self.ws.on("onBattleStakeBet", self._on_stake_bet)
        self.ws.on("onBattleStakeRoomDetail", self._on_stake_room_detail)
        self.ws.on("onBattleSwitchRoom", self._on_switch_room)
        self.ws.on("onServerThrottled", self._on_server_throttled)

        # 每期轮询监测 (兜底下注触发, 不依赖推送)
        self._start_round_poll()

        logger.info("竞技场自动化已启动 (等待推送事件/轮询监测)")

    def stop(self):
        """停止竞技场自动化"""
        self._running = False
        self._stop_event.set()
        self._stop_round_poll()

        # 移除事件监听
        self.ws.off("onBattleNewRound", self._on_new_round)
        self.ws.off("onBattleResult", self._on_result)
        self.ws.off("onBattleRoomListPush", self._on_room_list_push)
        self.ws.off("onBattleRoomUpdate", self._on_room_update)
        self.ws.off("onBattleStakeBet", self._on_stake_bet)
        self.ws.off("onBattleStakeRoomDetail", self._on_stake_room_detail)
        self.ws.off("onBattleSwitchRoom", self._on_switch_room)
        self.ws.off("onServerThrottled", self._on_server_throttled)

        logger.info("竞技场自动化已停止")

    def is_running(self) -> bool:
        return self._running

    def get_stats(self) -> dict:
        """获取统计信息"""
        return {
            "total_bets": len(self.bet_history),
            "total_profit": self.total_profit,
            "total_loss": self.total_loss,
            "net_profit": self.total_profit - self.total_loss,
            "consecutive_wins": self.consecutive_wins,
            "consecutive_losses": self.consecutive_losses,
            "current_round": self.current_round,
            "current_room": self.current_room,
        }
