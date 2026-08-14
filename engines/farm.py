"""
农场自动化引擎
对应 base.apk 中 proxy.farm.* 系列路由的自动化编排
包含：播种、收割、施肥、除草、除虫、浇水、狗窝管理、神像激活、钻石兑换、种子抢购

=== 协议 (APK 逆向 + 抓包实测确认, 2026-08-12) ===
请求 body 均为 protobuf (APK Lv2/g 编码器), 字段号与类型已从 smali 确认:
  proxy.farm.overview:       空 body (APK Lq1/j;->N0)
  proxy.farm.sow:            {1: seed_id(varint), 2: plot_id(varint)}    (Lq1/j;->C)
  proxy.farm.harvest:        {1: crop_id(varint)} 参数为作物实例ID       (Lq1/j;->d)
  proxy.farm.clearplot:      {1: crop_id(varint)}                        (Lq1/j;->w)
  proxy.farm.usefertilizer:  {1: crop_id, 2: 1, 3: max(1, stage)}        (Lq1/j;->z)
  proxy.farm.usedisastertool:{1: crop_id(varint)}                        (Lq1/j;->l0)
  proxy.farm.upgradeplot:    {1: plot_id(varint)}                        (Lq1/j;->x0)
  proxy.farm.upgradehouse:   空 body                                      (Lq1/j;->i0)
  proxy.farm.feeddoghouse:   {1: fruit_id(varint)} 须为 2001/2002        (Lq1/j;->v0)
  proxy.farm.activatedogbuff:空 body                                      (Lq1/j;->m0)
  proxy.farm.activatestatue: {1: id(varint)}                             (Lq1/j;->O)
  proxy.farm.shopitem:       {1: item_id(varint), 2: max(1, qty)}        (Lq1/j;->b0)
  proxy.farm.convert:        {1: 1, 2: max(1, amount)}                   (Lq1/j;->p0)
概览响应结构 (APK t1/b;->z 逆向铁证 + 运行日志实测兼容, 2026-08-12):
  顶层: {1: 服务器时间戳, 2: 农场状态}
  农场状态: {2: 农场等级, 3: 经验/其他, 4: 房屋, 5: 狗窝数组, 6: 地块(容器/数组/单块), 7: 神像}
  房屋: {1: 等级, 3: 容量, 4: 到期时间, 5: 增益 {1:类型, 2:时长}, 6: 库存 [{1:物品id, 2:数量}]}
  狗窝元素: {1: 编号, 2: 投喂时间戳(可选), 3: 增益详情 {1:类型, 2:层数, 3:持续秒}}
  地块三种形态 (解析器兼容全部):
    A. APK 容器: field6 = {1: J, 2: I, 3: I, 4: [地块...]}
    B. repeated: field6 = [地块...]
    C. 单地块:   field6 = {1: plot_id, ...}
  地块 s1/c0 (APK 铁证): {1: 地块ID(J), 2: 状态(I), 3: 成熟时间戳(J), 4: 种子ID(I),
                           7: 作物 s1/e0, 8: 灾害 q1/i}
  包装 s1/f0: {1: J, 2: I, 3: 品质, 4: c0, 5: map {作物ID->总生长时长}}
  作物 s1/e0 (APK 铁证): {1: crop_id(实例ID), 2: 时间戳, 3: max(1, 已生长秒)}
  旧实测形态(兼容): 地块 {1,2,3,4:作物}, 作物 {1: crop_id, 2: 阶段, 3: 播种时间,
    4: 收获时间, 5: seed_id, 6: 状态码, 7: 施肥, 8: 灾害}
  成熟判定 (APK N() 方法): 已生长秒 >= 总时长 或 成熟时间戳 <= 服务器时间
  灾害类型: 2011=杂草, 2012=虫害, 2013=干旱/浇水
"""

import time
import threading
import logging

from config import ROUTES, PLANETS, SEED_NAMES, CROP_STAGES, DISASTER_NAMES
from network.ws_client import WSClient, encode_protobuf
from utils.storage import LocalStorage

logger = logging.getLogger("xk.farm")


class FarmEngine:
    """
    农场自动化引擎
    全自动管理：播种 → 施肥 → 除草除虫 → 收割 → 重复
    """

    def __init__(self, ws: WSClient, storage: LocalStorage):
        self.ws = ws
        self.storage = storage
        self._running = False
        self._thread = None
        self._stop_event = threading.Event()
        self.stats = {
            "harvest_count": 0,
            "sow_count": 0,
            "fertilize_count": 0,
            "water_count": 0,
            "weed_count": 0,
            "pest_count": 0,
            "errors": 0,
        }

    # ====== 农场 API ======

    def get_overview(self) -> dict:
        """获取农场概览 (APK N0: 空 body 请求 proxy.farm.overview)"""
        return self.ws.request(ROUTES["farm_overview"])

    # ====== 农场状态解析 (供 GUI / 自动化使用) ======

    def get_farm_state(self) -> dict:
        """
        拉取农场概览并解析为可读状态。
        返回: {
          "server_time": int, "user_id": str|None, "raw": dict,
          "farm": {"level": int, "plot_count": int, "house": {...},
                   "dog_houses": [{id, feed_time, buff}], "statue": {...}},
          "plots": [ {plot_id, plot_no, quality, status, crop: {...}} ],
          "error": str|None
        }
        """
        try:
            raw = self.get_overview()
        except TimeoutError:
            return {"error": "请求超时"}
        except Exception as e:
            return {"error": f"{type(e).__name__}: {e}"}
        return self.parse_overview(raw)

    @staticmethod
    def parse_overview(raw: dict) -> dict:
        """
        解析 farm.overview protobuf 响应为可读结构。
        真实结构 (2026-08-12 运行日志铁证):
          顶层 {1: 服务器时间戳, 2: 农场状态}
          农场状态 {2: 等级, 3: 其他, 4: 房屋, 5: 狗窝数组, 6: 地块(单个或数组), 7: 神像}
        """
        result = {"server_time": None, "user_id": None, "raw": raw, "farm": {}, "plots": [], "error": None}

        if not isinstance(raw, dict) or not isinstance(raw.get(2), dict):
            result["error"] = f"响应格式异常: {str(raw)[:200]}"
            return result

        result["server_time"] = raw.get(1)
        farm = raw.get(2)

        if isinstance(farm, dict):
            result["farm"]["level"] = farm.get(2)
            result["farm"]["extra"] = farm.get(3)

            # 房屋: field4
            house = farm.get(4)
            if isinstance(house, dict):
                result["farm"]["house"] = {
                    "level": house.get(1),
                    "capacity": house.get(3),
                    "expire_time": house.get(4),
                    "buff": house.get(5),        # {1: 类型, 2: 时长}
                    "inventory": house.get(6),   # [{1: 物品id, 2: 数量}]
                }

            # 狗窝: field5 数组 (实测确认), 兼容旧版单个 dict
            dog_houses = farm.get(5)
            if isinstance(dog_houses, dict):
                dog_houses = [dog_houses]
            if isinstance(dog_houses, list):
                parsed_dogs = []
                for d in dog_houses:
                    if isinstance(d, dict):
                        parsed_dogs.append({
                            "id": d.get(1),
                            "feed_time": d.get(2),
                            "buff": d.get(3),    # {1: 类型, 2: 层数, 3: 持续秒}
                        })
                result["farm"]["dog_houses"] = parsed_dogs
                if parsed_dogs:
                    result["farm"]["dog_house"] = parsed_dogs[0]  # 兼容旧字段名

            # 神像: field7
            statue = farm.get(7)
            if isinstance(statue, dict):
                result["farm"]["statue"] = statue

            # 地块: field6 支持三种形态 (APK t1/b;->z 逆向铁证 + 实测兼容)
            #   A. 容器形态: {1: J, 2: I, 3: I, 4: [地块...]}
            #   B. repeated 数组: [地块...]
            #   C. 单地块 dict: {1: plot_id, ...}
            plots = farm.get(6)
            plot_list = []
            if isinstance(plots, dict):
                inner = plots.get(4)
                if isinstance(inner, list):
                    plot_list = inner
                else:
                    plot_list = [plots]
            elif isinstance(plots, list):
                plot_list = plots
            for p in plot_list:
                if isinstance(p, dict):
                    result["plots"].append(FarmEngine._parse_plot(p, result["server_time"]))
            if plot_list:
                result["plots_raw"] = plot_list  # 调试用: 保留原始地块数据

            result["farm"]["plot_count"] = len(result["plots"]) if result["plots"] else farm.get(2)

        return result

    @staticmethod
    def _parse_plot(plot: dict, server_time: int) -> dict:
        """
        解析单个地块 → {plot_id, plot_no, quality, status, crop}

        APK 逆向铁证 (t1/b;->z 解析器 + Lq1/j;->N 渲染):
          地块 s1/c0 = {1: 地块ID(J), 2: 状态(I), 3: 成熟时间戳(J), 4: 种子ID(I),
                        7: 作物 s1/e0, 8: 灾害 q1/i}
          包装 s1/f0 = {1: J, 2: I, 3: 品质, 4: c0, 5: map {作物ID->总时长}}
          作物 s1/e0 = {1: crop_id(实例ID), 2: 时间戳, 3: max(1, 已生长秒)}
        旧实测形态(兼容): 地块 {1,2,3,4:作物}, 作物 {1: crop_id, 2: 阶段, 3: 播种,
          4: 收获时间, 5: seed_id, 6: 状态码, 7: 施肥, 8: 灾害}

        成熟判定: 作物没有收获时间字段, 依以下优先级:
          1. 地块 field3 成熟时间戳 / 作物 field4(旧) / 作物 field2 时间戳 - 服务器时间
          2. 地块 field5 时长map {crop_id: 总时长} - 作物 field3 已生长秒
          3. 无任何时间信息 → remaining=None (仍显示生长中, 不误判为空田)
        """
        # ---- 1. 定位地块详情 c0 与作物 ----
        c0 = plot
        f0_map = None
        crop_raw = None
        # f0 包装特征 (APK): field4=c0地块详情 + field5=时长map {作物ID->总时长}
        inner = plot.get(4)
        if isinstance(inner, dict) and isinstance(plot.get(5), dict):
            c0 = inner
            f0_map = plot.get(5)
            for k in (7, 6):
                v = inner.get(k)
                if isinstance(v, dict):
                    crop_raw = v
                    break
        # 直接形态: 地块 field7 (APK c0) / field4 (旧实测) / field6
        if crop_raw is None:
            for k in (7, 4, 6):
                v = plot.get(k)
                if isinstance(v, dict):
                    crop_raw = v
                    break

        # ---- 2. 解析作物字段 ----
        crop = None
        if isinstance(crop_raw, dict) and crop_raw:
            crop_id = crop_raw.get(1)
            if not isinstance(crop_id, (int, float)) or int(crop_id) <= 0:
                crop_id = None  # APK N(): 作物ID<=0 视为空田
            if crop_id is None:
                crop = None
            else:
                # 种子ID: 旧结构在作物 field5, APK 结构在地块 field4
                seed_id = crop_raw.get(5)
                if not isinstance(seed_id, int) or not (1000 <= seed_id <= 9999):
                    seed_id = c0.get(4)
                if not isinstance(seed_id, int) or not (1000 <= seed_id <= 9999):
                    seed_id = None

                # 阶段: 旧结构 field2 (1-5 小整数); APK 结构 field3 若为小整数也视为阶段
                stage = crop_raw.get(2)
                if not isinstance(stage, int) or not (1 <= stage <= 5):
                    stage = crop_raw.get(3)
                if not isinstance(stage, int) or not (1 <= stage <= 5):
                    stage = None

                # ---- 3. 成熟/收获时间戳候选 (仅接受合理秒级时间戳) ----
                # 注意: 作物 field2 是播种时间戳, 不是成熟时间, 不可作为成熟候选
                harvest_ts = None
                for cand in (crop_raw.get(4), c0.get(3)):
                    if isinstance(cand, (int, float)) and 1_000_000_000 < cand < 4_000_000_000:
                        harvest_ts = int(cand)
                        break

                remaining = None
                if harvest_ts and server_time:
                    remaining = harvest_ts - server_time
                # 兜底: 时长map + 已生长秒 (APK f0->e + e0->c 成熟判定)
                if remaining is None and f0_map and crop_id is not None:
                    total = f0_map.get(int(crop_id))
                    grown = crop_raw.get(3)
                    if isinstance(total, (int, float)) and isinstance(grown, (int, float)):
                        remaining = int(total) - int(grown)

                crop = {
                    "crop_id": int(crop_id),  # 收割/施肥/除虫参数
                    "stage": stage,
                    "stage_name": CROP_STAGES.get(stage, f"阶段{stage}") if stage else "生长中",
                    "sow_time": crop_raw.get(3) if isinstance(crop_raw.get(3), (int, float)) and crop_raw.get(3) > 1e9 else None,
                    "harvest_time": harvest_ts,
                    "remaining_seconds": remaining,
                    "seed_id": seed_id,            # 种子ID (2001-2006, 2008/2009)
                    "seed_name": SEED_NAMES.get(seed_id, f"种子{seed_id}") if seed_id else "未知作物",
                    "status_code": crop_raw.get(6),
                    "fertilizer": crop_raw.get(7),  # 施肥 {1:类型, 2:时长}
                    "disaster": crop_raw.get(8) or c0.get(8),  # 灾害: 旧结构在作物f8, APK在c0(f8)
                    "raw": crop_raw,                # 原始作物数据 (调试用)
                }
                disaster = crop["disaster"]
                if isinstance(disaster, dict):
                    crop["disaster_name"] = DISASTER_NAMES.get(disaster.get(1), f"灾害{disaster.get(1)}")

        # ---- 4. 状态判定 ----
        if crop is None:
            status = "idle"
        elif crop["remaining_seconds"] is not None and crop["remaining_seconds"] <= 0:
            status = "ready"
        else:
            status = "growing"

        # 品质: 旧结构 field3 为小整数; APK 结构品质在 f0.field3 (也是小整数)
        quality = plot.get(3)
        if not isinstance(quality, int) or not (1 <= quality <= 10):
            quality = None

        return {
            "plot_id": plot.get(1),
            "plot_no": plot.get(2),
            "quality": quality,
            "status": status,
            "crop": crop,
        }

    # ====== 操作接口 (APK 逆向确认的 protobuf body) ======

    def sow(self, seed_id: int, plot_id: int) -> dict:
        """
        播种 (APK Lq1/j;->C 确认: {1: seed_id, 2: plot_id})
        :param seed_id: 种子ID (2001-2006 水果, 2008/2009 自动化种子)
        :param plot_id: 地块ID (地块 field1)
        """
        body = encode_protobuf({1: int(seed_id), 2: int(plot_id)})
        return self.ws.request(ROUTES["farm_sow"], body)

    def harvest(self, crop_id: int) -> dict:
        """
        收割 (APK Lq1/j;->d 确认: {1: crop_id})
        :param crop_id: 作物实例ID (作物 field1, 非地块ID)
        """
        return self.ws.request(ROUTES["farm_harvest"], encode_protobuf({1: int(crop_id)}))

    def clear_plot(self, crop_id: int) -> dict:
        """
        铲除作物 (APK Lq1/j;->w 确认: {1: crop_id})
        :param crop_id: 作物实例ID
        """
        return self.ws.request(ROUTES["farm_clear"], encode_protobuf({1: int(crop_id)}))

    def fertilize(self, crop_id: int, stage: int = 1) -> dict:
        """
        施肥 (APK Lq1/j;->z 确认: {1: crop_id, 2: 1, 3: max(1, stage)})
        :param crop_id: 作物实例ID
        :param stage: 生长阶段 (1=发芽期, 2=生长期)
        """
        body = encode_protobuf({1: int(crop_id), 2: 1, 3: max(1, int(stage or 1))})
        return self.ws.request(ROUTES["farm_fertilize"], body)

    def use_disaster_tool(self, crop_id: int, tool_type: str = "water") -> dict:
        """
        使用灾害工具 (APK Lq1/j;->l0 确认: {1: crop_id})
        工具类型由服务器根据灾害自动匹配，此处仅用于日志
        :param crop_id: 作物实例ID
        :param tool_type: water / weed / pest (仅日志用)
        """
        return self.ws.request(ROUTES["farm_disaster_tool"], encode_protobuf({1: int(crop_id)}))

    def upgrade_plot(self, plot_id: int) -> dict:
        """升级田地 (APK x0 确认: {1: plot_id})"""
        return self.ws.request(ROUTES["farm_upgrade_plot"], encode_protobuf({1: int(plot_id)}))

    def upgrade_house(self) -> dict:
        """升级房屋 (APK i0 确认: 空 body)"""
        return self.ws.request(ROUTES["farm_upgrade_house"])

    def feed_dog_house(self, fruit_id: int = 2001) -> dict:
        """
        喂狗粮 (APK v0 确认: {1: fruit_id}, 仅允许 2001=苹果 / 2002=梨)
        :param fruit_id: 投喂水果ID
        """
        return self.ws.request(ROUTES["farm_feed_dog"], encode_protobuf({1: int(fruit_id)}))

    def activate_dog_buff(self) -> dict:
        """激活看护犬增益 (APK m0 确认: 空 body)"""
        return self.ws.request(ROUTES["farm_activate_dog_buff"])

    def activate_statue(self, statue_id: int = 1) -> dict:
        """激活神像 (APK O 确认: {1: id})"""
        return self.ws.request(ROUTES["farm_activate_statue"], encode_protobuf({1: int(statue_id)}))

    def get_shop_view(self) -> dict:
        """查看商店"""
        return self.ws.request(ROUTES["farm_shop_view"])

    def buy_shop_item(self, item_id: int, quantity: int = 1) -> dict:
        """
        购买商店物品 (APK b0 确认: {1: item_id, 2: max(1, qty)})
        :param item_id: 物品ID
        :param quantity: 数量
        """
        body = encode_protobuf({1: int(item_id), 2: max(1, int(quantity))})
        return self.ws.request(ROUTES["farm_shop_item"], body)

    def convert(self, amount: int, convert_type: int = 1) -> dict:
        """
        兑换资源 (APK p0 确认: {1: 1, 2: max(1, amount)}, 钻石兑换种子)
        :param amount: 兑换数量
        :param convert_type: 兑换类型 (保留)
        """
        body = encode_protobuf({1: int(convert_type), 2: max(1, int(amount))})
        return self.ws.request(ROUTES["farm_convert"], body)

    def get_convert_view(self) -> dict:
        """查看兑换选项"""
        return self.ws.request(ROUTES["farm_convert_view"])

    # ====== 背包/矿场/生产线接口 (capturetwo.pcap 抓包 + APK 逆向 + 运行日志实测, 2026-08-14) ======
    # 协议要点:
    #   proxy.farm.inventory:         空 body, 响应 {1: [{1: 物品ID, 2: 数量}...]}  (在线实测铁证)
    #   proxy.mine.list:              空 body, 响应 {1: [矿位...], 3: 服务器时间(ms)} (在线实测铁证)
    #     矿位 = {1: 矿物品ID, 2: 矿位索引, 3: 开矿时间, 4: 到期时间, 5: 状态,
    #             6: 容量, 7: 累计产量, 8: 单位产量速率}
    #     矿物品ID: 1001-1007=晶体矿(类型1), 2001-2007=钥匙矿(类型2) (APK s1/k0.f 铁证)
    #   proxy.mine.claimproduction:   {1: 127, 2: 矿类型(1=晶体, 2=钥匙)} (APK Lv2/g.h 铁证)
    #     响应 {1: {1: 领取数量 double}} → 领取生产线产量
    #   proxy.mine.opens:             {2: 矿物品ID} (APK Lv2/g.R 铁证)
    #     矿物品ID = 1001+档位索引(晶体) 或 2001+档位索引(钥匙)
    #     档位 e=[10,100,500,1000,5000,10000,100000] 索引 0-6, 产量倍率 f=[1.15,1.19,1.22,1.24,1.27,1.29,1.3]
    #   proxy.mine.claimkeys:         空 body, 响应 {1: 累计奖励 double, 2: 数量 int, 3: 新增 double}
    #     (APK 文案"领取晶体矿累计奖励失败" → 晶体矿专属)
    #   proxy.mine.leave:             空 body, 响应仅 {1: 序号, 3: 200, 5: 'success'} (抓包铁证)
    #   proxy.petprodline.totalproduction: 空 body, 响应 {1: [{1: 物品ID, 2: 已生产, 5: 总产量}],
    #     2: 时间戳, 4: 总速率} (在线实测铁证)
    #   proxy.petprodline.claimproduction: 空 body (APK new byte[0] 铁证), 响应 {1: {1: double}}

    MINE_TYPES = {1: "晶体矿", 2: "钥匙矿"}
    MINE_LEVELS = {10: 0, 100: 1, 500: 2, 1000: 3, 5000: 4, 10000: 5, 100000: 6}
    MINE_LEVEL_RATES = {10: 1.15, 100: 1.19, 500: 1.22, 1000: 1.24,
                        5000: 1.27, 10000: 1.29, 100000: 1.3}

    def get_inventory(self) -> list:
        """
        查看背包 (proxy.farm.inventory, 空 body)
        响应结构 (运行日志实测铁证, 2026-08-14):
          {1: [{1: 物品ID, 2: 数量}...]}
          物品ID 参考: 2001=苹果种子, 2002=梨种子, 2003/2004=其他水果种子,
                       2008/2009=自动种子, 2011-2020=灾害/道具
        :return: [{item_id, count, item_name}] 列表
        """
        data = self.ws.request(ROUTES["farm_inventory"])
        items = []
        raw_list = data.get(1) if isinstance(data, dict) else None
        if isinstance(raw_list, list):
            for it in raw_list:
                if not isinstance(it, dict):
                    continue
                item_id = it.get(1)
                count = it.get(2)
                try:
                    count = int(count)
                except (TypeError, ValueError):
                    count = count if isinstance(count, (int, float)) else None
                items.append({
                    "item_id": item_id,
                    "count": count,
                    "item_name": SEED_NAMES.get(item_id, f"物品{item_id}"),
                })
        return items

    @staticmethod
    def _mine_type_of(item_id) -> int:
        """矿物品ID → 矿类型: 1001-1007=1(晶体矿), 2001-2007=2(钥匙矿), 其他=0 (APK s1/k0.f)"""
        if isinstance(item_id, int):
            if 1001 <= item_id <= 1007:
                return 1
            if 2001 <= item_id <= 2007:
                return 2
        return 0

    def get_mine_list(self) -> dict:
        """
        查看开矿详情 (proxy.mine.list, 空 body)
        响应结构 (运行日志实测铁证, 2026-08-14):
          {1: [{1: 矿物品ID, 2: 矿位索引, 3: 开矿时间(s), 4: 到期时间(s), 5: 状态,
                6: 容量, 7: 累计产量, 8: 单位产量速率}...], 3: 服务器时间(ms)}
        矿物品ID: 1001-1007=晶体矿, 2001-2007=钥匙矿 → 通过 _mine_type_of 分类
        :return: {"server_time": ms, "mines": [{type, type_name, item_id, level, rate,
                  slot, opened_at, expires_at, status, capacity, produced, per_hour}],
                  "crystal": [...], "key": [...]}
        """
        data = self.ws.request(ROUTES["mine_list"])
        server_time = data.get(3) if isinstance(data, dict) else None
        mines = []
        raw_list = data.get(1) if isinstance(data, dict) else None
        if isinstance(raw_list, list):
            for m in raw_list:
                if not isinstance(m, dict):
                    continue
                item_id = m.get(1)
                m_type = self._mine_type_of(item_id)
                level = None
                if isinstance(item_id, int):
                    base = 1001 if m_type == 1 else 2001
                    if m_type:
                        level = 10 * (10 ** (item_id - base))  # 档位: 10,100,500,1000,...
                        for lv, idx in self.MINE_LEVELS.items():
                            if item_id - base == idx:
                                level = lv
                                break
                mines.append({
                    "type": m_type,
                    "type_name": self.MINE_TYPES.get(m_type, "未知矿") if m_type else "未知矿",
                    "item_id": item_id,
                    "level": level,
                    "rate": self.MINE_LEVEL_RATES.get(level, None),
                    "slot": m.get(2),
                    "opened_at": m.get(3),
                    "expires_at": m.get(4),
                    "status": m.get(5),
                    "capacity": m.get(6),
                    "produced": m.get(7),
                    "per_hour": m.get(8),
                    "raw": m,
                })
        return {
            "server_time": server_time,
            "mines": mines,
            "crystal": [m for m in mines if m["type"] == 1],
            "key": [m for m in mines if m["type"] == 2],
        }

    def claim_mine_production(self, mine_type: int = 1) -> dict:
        """
        领取矿山生产线产量 (proxy.mine.claimproduction)
        请求 = {1: 127, 2: 矿类型} (APK Lv2/g.h 铁证; 127=领取全部)
        :param mine_type: 1=晶体矿, 2=钥匙矿 (其余值报错)
        :return: {"claimed": float 领取数量, "raw": 响应}
        """
        mt = int(mine_type)
        if mt not in (1, 2):
            raise ValueError(f"矿类型必须为 1(晶体矿) 或 2(钥匙矿), 收到 {mt}")
        body = encode_protobuf({1: 127, 2: mt})
        data = self.ws.request(ROUTES["mine_claim_production"], body)
        claimed = None
        # 响应 {1: {1: double}} (APK Lv2/g.p 累加 field1 内的 field1)
        inner = data.get(1) if isinstance(data, dict) else None
        if isinstance(inner, dict):
            v = inner.get(1)
            if isinstance(v, (int, float)):
                claimed = float(v)
        if claimed is None and isinstance(data, dict):
            v = data.get(1)
            if isinstance(v, (int, float)):
                claimed = float(v)
        return {"claimed": claimed, "mine_type": mt, "mine_name": self.MINE_TYPES.get(mt), "raw": data}

    def open_mine(self, mine_type: int = 1, level: int = 100) -> dict:
        """
        开矿 (proxy.mine.opens)
        请求 = {2: 矿物品ID} (APK Lv2/g.R 铁证)
        :param mine_type: 1=晶体矿(base 1001), 2=钥匙矿(base 2001)
        :param level: 矿位档位, 可选 10/100/500/1000/5000/10000/100000 (APK s1/k0.e)
        :return: 服务器响应
        """
        mt = int(mine_type)
        if mt not in (1, 2):
            raise ValueError(f"矿类型必须为 1(晶体矿) 或 2(钥匙矿), 收到 {mt}")
        idx = self.MINE_LEVELS.get(int(level))
        if idx is None:
            raise ValueError(f"矿位档位必须为 {list(self.MINE_LEVELS)}, 收到 {level}")
        item_id = (1001 if mt == 1 else 2001) + idx
        body = encode_protobuf({2: item_id})
        return self.ws.request(ROUTES["mine_opens"], body)

    def claim_mine_keys(self) -> dict:
        """
        领取晶体矿累计奖励 (proxy.mine.claimkeys, 空 body)
        响应 = {1: 累计奖励 double, 2: 数量 int, 3: 新增 double} (APK Lv2/g.U/y/K 铁证)
        :return: {"total": 累计奖励, "count": 数量, "added": 新增, "raw": 响应}
        """
        data = self.ws.request(ROUTES["mine_claim_keys"])
        return {
            "total": data.get(1) if isinstance(data, dict) else None,
            "count": data.get(2) if isinstance(data, dict) else None,
            "added": data.get(3) if isinstance(data, dict) else None,
            "raw": data,
        }

    def leave_mine(self) -> dict:
        """
        离开矿场 (proxy.mine.leave, 空 body)
        抓包实测: 请求空 body, 响应仅 {1: 序号, 3: 200, 5: 'success'}
        """
        return self.ws.request(ROUTES["mine_leave"])

    def get_pet_production(self) -> dict:
        """
        查看宠物生产线总产量 (proxy.petprodline.totalproduction, 空 body)
        响应结构 (运行日志实测铁证, 2026-08-14):
          {1: [{1: 物品ID, 2: 已生产, 5: 总产量}...], 2: 时间戳(ms), 4: 总速率}
        :return: {"timestamp": ms, "total_rate": float, "lines": [{item_id, produced, total, raw}]}
        """
        data = self.ws.request(ROUTES["pet_total_production"])
        lines = []
        raw_list = data.get(1) if isinstance(data, dict) else None
        if isinstance(raw_list, list):
            for ln in raw_list:
                if not isinstance(ln, dict):
                    continue
                lines.append({
                    "item_id": ln.get(1),
                    "produced": ln.get(2),
                    "total": ln.get(5) if ln.get(5) is not None else ln.get(2),
                    "raw": ln,
                })
        return {
            "timestamp": data.get(2) if isinstance(data, dict) else None,
            "total_rate": data.get(4) if isinstance(data, dict) else None,
            "lines": lines,
        }

    def claim_pet_production(self) -> dict:
        """
        领取宠物生产线产量 (proxy.petprodline.claimproduction, 空 body — APK new byte[0] 铁证)
        响应 = {1: {1: double}} → 领取数量
        :return: {"claimed": float, "raw": 响应}
        """
        data = self.ws.request(ROUTES["pet_claim_production"])
        claimed = None
        inner = data.get(1) if isinstance(data, dict) else None
        if isinstance(inner, dict):
            v = inner.get(1)
            if isinstance(v, (int, float)):
                claimed = float(v)
        if claimed is None and isinstance(data, dict):
            v = data.get(1)
            if isinstance(v, (int, float)):
                claimed = float(v)
        return {"claimed": claimed, "raw": data}

    # ====== 推送事件解析 (capturetwo.pcap 抓包铁证) ======
    #   onMineProduction:   {1: {1: 矿物品ID, 2: 累计产量}}      (1002=晶体矿, 2002=钥匙矿)
    #   onBagItemChange:    {1: {1: 物品ID, 2: 数量}}            (2 为无符号大数时表示移除)
    #   onPetProdLineChange:{1: [{1: 物品ID, 2: 已生产, 3,4,5}...]}

    @staticmethod
    def parse_mine_production(data: dict) -> dict:
        """解析 onMineProduction 推送 → {item_id, mine_type, type_name, produced}"""
        inner = data.get(1) if isinstance(data, dict) else None
        item_id = inner.get(1) if isinstance(inner, dict) else None
        produced = inner.get(2) if isinstance(inner, dict) else None
        m_type = FarmEngine._mine_type_of(item_id)
        return {
            "item_id": item_id,
            "mine_type": m_type,
            "type_name": FarmEngine.MINE_TYPES.get(m_type, "未知矿") if m_type else "未知矿",
            "produced": produced,
        }

    @staticmethod
    def parse_bag_change(data: dict) -> dict:
        """解析 onBagItemChange 推送 → {item_id, item_name, count}"""
        inner = data.get(1) if isinstance(data, dict) else None
        item_id = inner.get(1) if isinstance(inner, dict) else None
        count = inner.get(2) if isinstance(inner, dict) else None
        # 服务器推送的 uint64 大数 (>= 2^63) 表示移除 (实际为无符号 -1)
        if isinstance(count, int) and count > 0x7FFFFFFFFFFFFFFF:
            count = count - (1 << 64)
        return {
            "item_id": item_id,
            "item_name": SEED_NAMES.get(item_id, f"物品{item_id}"),
            "count": count,
        }

    @staticmethod
    def parse_pet_prod_change(data: dict) -> list:
        """解析 onPetProdLineChange 推送 → [{item_id, produced, total, raw}]"""
        out = []
        raw_list = data.get(1) if isinstance(data, dict) else None
        if isinstance(raw_list, list):
            for ln in raw_list:
                if not isinstance(ln, dict):
                    continue
                out.append({
                    "item_id": ln.get(1),
                    "produced": ln.get(2),
                    "total": ln.get(5) if ln.get(5) is not None else ln.get(2),
                    "raw": ln,
                })
        return out

    # ====== 自动化循环 ======

    def start(self):
        """启动农场自动化"""
        if self._running:
            logger.warning("农场自动化已在运行")
            return

        self._running = True
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._automation_loop, daemon=True)
        self._thread.start()
        logger.info("农场自动化已启动")

    def stop(self):
        """停止农场自动化"""
        self._running = False
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5)
        logger.info("农场自动化已停止")

    def is_running(self) -> bool:
        return self._running

    def _automation_loop(self):
        """农场自动化主循环"""
        while self._running and not self._stop_event.is_set():
            try:
                self._tick()
            except Exception as e:
                logger.error(f"农场自动化异常: {e}")
                self.stats["errors"] += 1

            # 等待下一次检查
            interval = self.storage.get_int("farm_check_interval_seconds", 5)
            self._stop_event.wait(timeout=interval)

    def _tick(self):
        """单次农场检查周期 (使用 parse_overview 的可读结构)"""
        # 1. 获取并解析农场概览
        state = self.get_farm_state()
        if state.get("error"):
            logger.warning(f"农场概览失败: {state['error']}")
            return
        server_time = state.get("server_time")
        plots = state.get("plots") or []

        # 2. 遍历每块田地
        for plot in plots:
            if self._stop_event.is_set():
                break
            plot_id = plot.get("plot_id")
            crop = plot.get("crop")

            if crop is None:
                # 空田 → 播种 (种子 2009 优先, 同 APK 自动化逻辑)
                if self.storage.get_bool("auto_seed"):
                    logger.info(f"田地 {plot_id} 为空，播种 (种子 2009)")
                    self.sow(2009, plot_id)
                    self.stats["sow_count"] += 1
                    time.sleep(0.3)
                continue

            crop_id = crop.get("crop_id")

            # 2.1 灾害处理优先 (灾害类型: 2011=杂草, 2012=虫害, 2013=干旱)
            disaster = crop.get("disaster")
            if isinstance(disaster, dict):
                dtype = disaster.get(1)
                if dtype == 2011 and self.storage.get_bool("auto_weed"):
                    logger.info(f"田地 {plot_id} 有杂草，除草 (作物 {crop_id})")
                    self.use_disaster_tool(crop_id, "weed")
                    self.stats["weed_count"] += 1
                    time.sleep(0.3)
                elif dtype == 2012 and self.storage.get_bool("auto_pest"):
                    logger.info(f"田地 {plot_id} 有虫害，除虫 (作物 {crop_id})")
                    self.use_disaster_tool(crop_id, "pest")
                    self.stats["pest_count"] += 1
                    time.sleep(0.3)
                elif dtype == 2013 and self.storage.get_bool("auto_water"):
                    logger.info(f"田地 {plot_id} 缺水，浇水 (作物 {crop_id})")
                    self.use_disaster_tool(crop_id, "water")
                    self.stats["water_count"] += 1
                    time.sleep(0.3)

            # 2.2 成熟 → 收割
            remaining = crop.get("remaining_seconds")
            if remaining is not None and remaining <= 0:
                if self.storage.get_bool("auto_harvest"):
                    logger.info(f"田地 {plot_id} 成熟，收割 (作物 {crop_id})")
                    self.harvest(crop_id)
                    self.stats["harvest_count"] += 1
                    time.sleep(0.3)
                continue  # 收割后下一周期自动播种

            # 2.3 生长中 → 施肥 (未施过肥时)
            stage = crop.get("stage")
            if (stage is not None and self.storage.get_bool("auto_fertilize")
                    and not crop.get("fertilizer")):
                delay = self.storage.get_int("fertilize_delay_minutes", 0)
                if delay > 0:
                    self._stop_event.wait(timeout=delay * 60)
                    if self._stop_event.is_set():
                        break
                logger.info(f"田地 {plot_id} 施肥 (作物 {crop_id}, 阶段 {stage})")
                self.fertilize(crop_id, stage)
                self.stats["fertilize_count"] += 1
                time.sleep(0.3)

        # 3. 狗窝管理 (buff 过期则喂食并重新激活)
        dog_houses = state.get("farm", {}).get("dog_houses") or []
        if dog_houses and self.storage.get_bool("auto_dog_food"):
            for dh in dog_houses:
                if self._stop_event.is_set():
                    break
                feed_time = dh.get("feed_time")
                buff = dh.get("buff")
                # 增益到期 = 投喂时间 + buff 持续秒 <= 服务器时间
                expired = True
                if feed_time and isinstance(buff, dict):
                    duration = buff.get(3)
                    if duration and server_time:
                        expired = (feed_time + duration) <= server_time
                if expired:
                    logger.info(f"狗窝 {dh.get('id')} 增益过期，喂食苹果并激活增益")
                    self.feed_dog_house(2001)
                    time.sleep(0.3)
                    self.activate_dog_buff()
                    time.sleep(0.3)

        # 4. 神像激活
        statue = state.get("farm", {}).get("statue")
        if isinstance(statue, dict) and self.storage.get_bool("auto_statue"):
            logger.info("激活神像")
            self.activate_statue(1)
            time.sleep(0.3)

        # 5. 种子/钻石检查
        if self.storage.get_bool("auto_seed"):
            self._check_seed_purchase(state)
        if self.storage.get_bool("auto_diamond"):
            self._check_diamond_convert(state)

    def _check_seed_purchase(self, farm_data: dict):
        """检查是否需要抢购种子 (库存字段未完全确认, 数据缺失时跳过)"""
        seed_target = self.storage.get_int("auto_seed_target", 10)
        inventory = farm_data.get("inventory") or {}
        if not inventory:
            logger.debug("库存数据不可用，跳过种子检查")
            return
        current_seeds = (inventory.get(2008, 0) or 0) + (inventory.get(2009, 0) or 0)

        if current_seeds < seed_target:
            logger.info(f"种子不足 ({current_seeds}/{seed_target})，尝试购买")
            try:
                shop = self.get_shop_view()
                items = shop.get("body", shop).get("items", [])
                for item in items:
                    if item.get("type") == "seed" and item.get("stock", 0) > 0:
                        qty = min(seed_target - current_seeds, item.get("stock", 0))
                        self.buy_shop_item(item["id"], qty)
                        logger.info(f"购买种子 x{qty}")
                        break
            except Exception as e:
                logger.error(f"种子购买失败: {e}")

    def _check_diamond_convert(self, farm_data: dict):
        """检查是否需要兑换钻石 (库存字段未完全确认, 数据缺失时跳过)"""
        diamond_target = self.storage.get_int("auto_diamond_target", 100)
        inventory = farm_data.get("inventory") or {}
        if not inventory:
            logger.debug("库存数据不可用，跳过钻石兑换")
            return
        current_diamonds = inventory.get(3, 0) or 0

        if current_diamonds >= diamond_target:
            logger.info(f"钻石充足 ({current_diamonds})，尝试兑换")
            try:
                self.convert(current_diamonds)
            except Exception as e:
                logger.error(f"钻石兑换失败: {e}")

    def get_stats(self) -> dict:
        """获取统计信息"""
        return dict(self.stats)
