"""
星空助手 — 全局配置
base.apk 复刻项目
"""

# ====== 服务器端点 ======
BASE_URL = "http://zangx.top/api/xk"
WS_URL = "ws://gameapi.xkpet.com:3250"  # 会员版 WebSocket
HTTP_BASE = BASE_URL

# ====== 应用信息 ======
APP_VERSION_CODE = 20
APP_VERSION_NAME = "1.2.3"
CHANNEL = "member"  # 会员版渠道标识
CLIENT_ID = "xk-assistant-clone"

# ====== API 路径 ======
API_VERSION = f"/public/app/android/version?version_code={APP_VERSION_CODE}&channel={CHANNEL}"
API_CONTROL = f"/public/app/control?version_code={APP_VERSION_CODE}"
API_BATTLE_RECORDS = "/public/battle/records?limit=100"
API_BATTLE_STATUS = "/public/battle/status"
API_BATTLE_STREAM = f"/public/battle/stream/v2?version_code={APP_VERSION_CODE}"

# 会员 API
API_MEMBERSHIP_ACTIVATE = "/public/membership/activate"
API_MEMBERSHIP_LEASE = "/public/membership/lease"
API_MEMBERSHIP_REDEEM = "/public/membership/redeem"
API_MEMBERSHIP_ME = "/public/membership/me"
API_MEMBERSHIP_SESSION_REFRESH = "/public/membership/session/refresh"
API_MEMBERSHIP_GAME_ACCOUNTS_BIND = "/public/membership/game-accounts/bind"

# ====== 自动化默认配置 ======
DEFAULT_CONFIG = {
    # 农场自动化
    "auto_run": False,
    "auto_seed": True,
    "auto_seed_target": 10,
    "auto_seed_time_seconds": 0,
    "auto_water": True,
    "auto_fertilize": True,
    "auto_weed": True,
    "auto_pest": True,
    "auto_dog_food": True,
    "auto_clear": True,
    "auto_diamond": False,
    "auto_diamond_target": 100,
    "fertilize_delay_minutes": 0,
    "fertilize_skip_under_two_hours": True,
    "fertilize_growth_stage": True,
    "fertilize_sprout_stage": True,
    "farm_check_interval_seconds": 5,

    # 竞技场下注
    "auto_bet_enabled": False,  # 自动下注总开关 (默认关闭: 未开启时 AI/固定策略均不自动下注)
    "battle_stake": 1.0,
    "battle_strategy": "pattern",  # pattern(本地学习算法,默认) / fixed / follow_dragon / follow_explosion / random
    "pattern_min_gap": 0.0,      # 学习算法置信度门槛 (0=每期必下统计最安全房间, 仅样本<3期跳过; >0 时把握不足可跳过, 可 GUI 调高)
    "pattern_max_same_rounds": 5,  # 防单调: 连续押同一房间超过该期数 → 轮换到次安全房间 (0=禁用轮换)
    "battle_fixed_planet": 0,    # 固定星球 ID
    "run_bet_request_interval_millis": 500,
    "run_profit_target": 0.0,
    "run_loss_target": 0.0,
    "run_consecutive_loss_enabled": True,
    "run_consecutive_loss_count": 3,
    "run_consecutive_loss_action": "stop",  # stop / pause
    "run_consecutive_win_enabled": False,
    # v7: 跳房功能已移除 (切换房间请求频繁+行为机械是风控判定特征)。
    # run_jump_room_enabled 保留仅为兼容旧 config.json, 代码不再读取;
    # run_jump_room_countdown 复用为"随机下注延迟上限(秒)": 每期下注前
    # 在 1~countdown 秒内随机延迟, 模拟真人犹豫 (config.json 可调, GUI 无控件)。
    "run_jump_room_enabled": False,
    "run_jump_room_countdown": 5,
    "run_exclude_mask": 0,
    # v5: 上期未中 → 随机跳过 1~3 个期数再自动下注 (GUI 设置页可调)
    "run_skip_after_loss_enabled": False,
    "run_skip_after_loss_min": 1,
    "run_skip_after_loss_max": 3,

    # AI 下注决策 (OpenAI 兼容接口, 由用户在 GUI 中填写)
    "ai_bet_enabled": False,          # 是否启用 AI 自动下注
    "ai_base_url": "https://api.openai.com/v1",  # OpenAI 兼容 base_url
    "ai_api_key": "",                 # API Key (用户填写)
    "ai_model": "gpt-4o-mini",        # 模型名
    "ai_stake": 1.0,                  # AI 下注金额 (AI 未指定时使用)
    "ai_advance_seconds": 5,          # 倒计时结束前 N 秒为决策截止 (超时则跳过)
    "ai_timeout": 40,                 # 单次请求超时 (秒)
    "ai_history_count": 20,           # 提供给 AI 的历史期数 (最近 N 期)
    "ai_max_tokens": 4096,            # 单次响应最大 token 数 (推理模型思考占 token 多, 需给足空间, 输出被截断时调大)
    "ai_retry": 2,                    # 网络异常 (连接中断/超时/5xx) 自动重试次数 (受决策截止时间约束)
    "ai_prompt": "",                  # 自定义提示词 (留空使用内置默认)

    # 交易系统 (会员版)
    "exchange_enabled": False,
    "exchange_fee_rate": 0.06,  # 6% 手续费

    # 萌宠生产线 (会员版)
    "pet_enabled": False,
}

# ====== Pomelo 路由 ======
ROUTES = {
    # 账号
    "key_exchange_start": "proxy.account.keyexchangestart",
    "key_exchange_finish": "proxy.account.keyexchangefinish",
    "get_captcha": "proxy.account.getimagecaptcha",
    "send_code": "proxy.account.sendverificationcode",
    "login": "proxy.account.login",
    "fast_login": "proxy.account.fastlogin",
    "user_info": "proxy.account.userinfo",
    "asset_record": "proxy.account.assetrecord",
    "gift": "proxy.account.gift",
    "gift_fee_rate": "proxy.account.giftfeerate",

    # 农场
    "farm_overview": "proxy.farm.overview",
    "farm_inventory": "proxy.farm.inventory",
    "farm_sow": "proxy.farm.sow",
    "farm_harvest": "proxy.farm.harvest",
    "farm_clear": "proxy.farm.clearplot",
    "farm_fertilize": "proxy.farm.usefertilizer",
    "farm_disaster_tool": "proxy.farm.usedisastertool",
    "farm_upgrade_plot": "proxy.farm.upgradeplot",
    "farm_upgrade_house": "proxy.farm.upgradehouse",
    "farm_feed_dog": "proxy.farm.feeddoghouse",
    "farm_activate_dog_buff": "proxy.farm.activatedogbuff",
    "farm_activate_statue": "proxy.farm.activatestatue",
    "farm_shop_view": "proxy.farm.shopview",
    "farm_shop_item": "proxy.farm.shopitem",
    "farm_convert": "proxy.farm.convert",
    "farm_convert_view": "proxy.farm.convertview",

    # 竞技场
    "battle_record": "proxy.battle.record",
    "battle_recent_record": "proxy.battle.recentrecord",
    "battle_stake_ratio": "proxy.battle.stakeratio",
    "battle_switch_room": "proxy.battle.switchroom",
    "warship_list": "proxy.warship.list",
    "battle_leave": "proxy.gamehall.gameleave",

    # 交易 (会员版)
    "exchange_create_order": "proxy.exchange.createorder",
    "exchange_cancel_order": "proxy.exchange.cancelorder",
    "exchange_take_order": "proxy.exchange.takeorder",
    "exchange_list_orders": "proxy.exchange.listorders",
    "exchange_my_trades": "proxy.exchange.mytrades",
    "exchange_order_detail": "proxy.exchange.orderdetail",
    "exchange_price_points": "proxy.exchange.pricepoints",
    "exchange_farm_board": "proxy.exchange.farmboard",

    # 萌宠生产线 (会员版)
    "pet_claim_production": "proxy.petprodline.claimproduction",
    "pet_total_production": "proxy.petprodline.totalproduction",

    # 其他
    "game_list": "proxy.gamehall.gamelist",
    "game_enter": "proxy.gamehall.gameenter",
    "bag_list": "proxy.bag.list",
    "mail_list": "proxy.mail.list",
    "mail_detail": "proxy.mail.detail",
    "mail_claim_all": "proxy.mail.claimall",
    "mine_list": "proxy.mine.list",
    "mine_leave": "proxy.mine.leave",
    "mine_opens": "proxy.mine.opens",
    "mine_claim_keys": "proxy.mine.claimkeys",
    "mine_claim_production": "proxy.mine.claimproduction",
}

# ====== 竞技场推送事件 ======
BATTLE_EVENTS = [
    "onBattleNewRound",
    "onBattleResult",
    "onBattleRoomListPush",
    "onBattleRoomUpdate",
    "onBattleStakeBet",
    "onBattleStakeRoomDetail",
    "onBattleSwitchRoom",
]

# ====== 星球列表 ======
# 竞技场房间命名: 按游戏内实际顺序 金木水火土 (金星/木星/水星/火星/土星)
# 实测修正 (2026-08-14): 房间1=金星, 房间2=木星, 房间3=水星, 房间4=火星, 房间5=土星
# (此前误写为 水金火木土; 房间ID 1-5 = 本数组下标+1)
PLANETS = [
    {"id": 0, "name": "金星", "en": "Venus"},
    {"id": 1, "name": "木星", "en": "Jupiter"},
    {"id": 2, "name": "水星", "en": "Mercury"},
    {"id": 3, "name": "火星", "en": "Mars"},
    {"id": 4, "name": "土星", "en": "Saturn"},
]

# ====== 种子/作物名称 (seed_id -> 名称, 客户端本地映射) ======
# APK 权威映射 (s1/h0;->d() packed-switch 7d1..7d6):
# 2001=苹果、2002=香梨、2003=香蕉、2004=西瓜、2005=葡萄、2006=草莓
# (注意: case 物理顺序与 key 顺序相反; k(I) 校验狗窝投喂 2001/2002 = 苹果/香梨)
SEED_NAMES = {
    2001: "苹果",
    2002: "香梨",
    2003: "香蕉",
    2004: "西瓜",
    2005: "葡萄",
    2006: "草莓",
    2008: "自动种子",
    2009: "自动种子",
}

# ====== 作物生长阶段 (stage -> 中文名) ======
CROP_STAGES = {
    1: "种子期",
    2: "发芽期",
    3: "成长期",
    4: "成熟期",
}

# ====== 灾害类型 (disaster field1 -> 名称) ======
DISASTER_NAMES = {
    2011: "杂草",
    2012: "虫害",
    2013: "缺水",
}

# ====== 竞技场房间晶体池 (房间ID 1-5 = PLANETS 下标+1) ======
# 抓包实测 (2026-08-12 captureone.pcap):
#   onBattleRoomListPush = {1: [5个房间], 2: 期数, 3: 1, 4: 时间戳}
#   房间 = {1: 房间号(1-5), 2: 下注池(double), 3: [星球编号(repeated {2: 编号})], 4: 下注数}
#   onBattleResult = {1: 结算序号, 2: 结果房间号(bytes), 7: 时间戳, 14/15: double}
#   onBattleNewRound = {1: 期, 2: 期}; onAssetChange = {1: double, 2: double}
# 请求: switchroom = {1: 房间号}, stakeratio = {1: double金额, 2: 房间号}, record/gamelist/overview 空 body