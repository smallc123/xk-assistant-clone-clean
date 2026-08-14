# 星空助手 (xk-assistant-clone)

星空坤蛋会员版 — 基于抓包协议复刻的自动化助手：农场自动化、竞技场自动下注、交易系统与萌宠生产线，提供完整图形界面。

> 仅供学习与协议研究使用，请遵守游戏用户协议与服务条款。

## 功能特性

- **农场自动化**：自动播种 / 浇水 / 施肥 / 除草 / 除虫 / 收割 / 清理 / 狗粮投喂，支持目标数量、作物阶段判断与灾害处理
- **竞技场自动下注**：5 种策略（pattern 学习算法 / 固定星球 / 跟龙 / 反爆 / 随机），随机下注时间模拟真人，参与记录按「期号」自动关联补全爆炸结果
- **盈亏风控**：连胜连亏控制、未中跳期、止盈止损、排除掩码
- **AI 下注决策**：接入任意 OpenAI 兼容接口，由大模型参考历史开奖决定下注
- **会员功能**：交易系统（买卖订单撮合）、萌宠生产线
- **图形界面**：实时房间 / 余额 / 下注历史可视化，验证码窗口内显示，无需手动保存图片

## 快速开始

### 方式一：直接运行（Windows）

下载最新 Release 中的 `XKAssistant.exe`，双击即可运行（已内置全部依赖，无需安装 Python）。

### 方式二：源码运行

```bash
# 1. 克隆仓库
git clone https://github.com/smallc123/xk-assistant-clone-clean.git
cd xk-assistant-clone-clean

# 2. 安装依赖（Python 3.10+）
pip install -r requirements.txt
# 可选：验证码图片显示需要 Pillow
pip install Pillow

# 3. 启动图形界面
python main.py gui
```

命令行模式：`python main.py login`（登录）/ `farm` / `battle` / `all`（启动全部）/ `status`（查看状态）等，输入 `help` 查看完整命令。

## 使用说明

1. 启动后先连接并登录：手机号 + 短信验证码（验证码图片直接在窗口内显示）
2. 登录成功后进入「设置」页配置下注策略、金额与风控参数
3. 开启自动下注 / 农场自动化，程序按每期开奖自动运行
4. 「参与记录」页按期号关联服务器「我的下注」与开奖历史，自动补全爆炸结果与盈亏（最近约 30 期）

## 配置说明

`config.json` 在首次运行时自动生成（默认值见 `config.py` 的 `DEFAULT_CONFIG`），GUI 中大部分项可直接修改。

### 农场

| 配置项 | 默认 | 说明 |
| --- | --- | --- |
| `auto_run` | false | 农场自动化总开关 |
| `auto_seed` / `auto_seed_target` | true / 10 | 自动播种 / 目标地块数 |
| `auto_water` / `auto_fertilize` | true / true | 自动浇水 / 施肥 |
| `auto_weed` / `auto_pest` | true / true | 自动除草 / 除虫 |
| `auto_dog_food` / `auto_clear` | true / true | 狗粮投喂 / 成熟清理 |
| `fertilize_delay_minutes` | 0 | 施肥后延迟（分钟） |
| `farm_check_interval_seconds` | 5 | 农场巡检间隔（秒） |

### 竞技场

| 配置项 | 默认 | 说明 |
| --- | --- | --- |
| `auto_bet_enabled` | false | 自动下注总开关 |
| `battle_stake` | 1.0 | 单笔下注金额 |
| `battle_strategy` | pattern | 下注策略：pattern / fixed / follow_dragon / follow_explosion / random |
| `battle_fixed_planet` | 0 | 固定策略星球（0=金星 … 4=土星） |
| `run_jump_room_countdown` | 5 | 随机下注延迟上限（秒），每期下注前在 1~N 秒内随机延迟 |
| `run_skip_after_loss_enabled` | false | 上期未中 → 随机跳过若干期再下注 |
| `run_skip_after_loss_min/max` | 1 / 3 | 跳期范围（期） |
| `run_consecutive_loss_enabled` | true | 连亏控制开关 |
| `run_consecutive_loss_count` | 3 | 连续亏损达到该次数触发动作 |
| `run_consecutive_loss_action` | stop | stop=停止自动下注 / pause=暂停若干期 |
| `run_profit_target` / `run_loss_target` | 0.0 | 止盈 / 止损目标 |
| `run_exclude_mask` | 0 | 排除星球掩码（位运算，bit0~bit4 对应金木水火土） |
| `run_bet_request_interval_millis` | 500 | 下注请求间隔（毫秒） |

### 下注策略说明

| 策略 | 说明 |
| --- | --- |
| `pattern` | 本地学习算法（默认），统计历史开奖选最安全房间，置信度不足可跳过 |
| `fixed` | 固定押指定星球 |
| `follow_dragon` | 跟龙：押连续未爆炸局数最长的星球（阈值 `run_dragon_threshold`，默认 3 期） |
| `follow_explosion` | 反爆：押最近 20 期爆炸次数最少的星球（避开炸弹房） |
| `random` | 随机星球，有下注额分布时优先押下注额最少的房间 |

### AI 下注

| 配置项 | 默认 | 说明 |
| --- | --- | --- |
| `ai_bet_enabled` | false | 启用 AI 自动下注 |
| `ai_base_url` | api.openai.com | OpenAI 兼容接口地址 |
| `ai_api_key` | 空 | 在 GUI 中填写 |
| `ai_model` | gpt-4o-mini | 模型名 |
| `ai_stake` | 1.0 | AI 下注金额 |
| `ai_advance_seconds` | 5 | 开奖前 N 秒为决策截止，超时跳过 |
| `ai_history_count` | 20 | 提供给 AI 的最近历史期数 |
| `ai_max_tokens` | 4096 | 响应最大 token 数 |

### 交易 / 宠物（会员版）

| 配置项 | 默认 | 说明 |
| --- | --- | --- |
| `exchange_enabled` | false | 交易系统开关（手续费 6%） |
| `pet_enabled` | false | 萌宠生产线开关 |

## 项目结构

```
xk-assistant-clone-clean/
├── main.py               # 主入口（命令行 / GUI）
├── gui.py                # 图形界面
├── config.py             # 全局配置、路由、星球映射
├── auth/                 # 登录与会话管理
├── crypto/               # AES 加密与密钥交换
├── network/              # WebSocket / HTTP 客户端
├── engines/
│   ├── farm.py           # 农场自动化
│   ├── battle.py         # 竞技场下注（策略 + 风控）
│   ├── exchange.py       # 交易系统
│   ├── pet.py            # 萌宠生产线
│   ├── pattern_model.py  # 学习算法
│   ├── ai_advisor.py     # AI 下注决策
│   └── rule_learner.py   # 规则学习
├── membership/           # 会员 API
└── utils/storage.py      # 本地配置持久化
```

## 免责声明

本项目仅用于学习与技术研究，基于公开协议的自动化复刻。使用本工具产生的任何后果（包括账号异常、封禁等）由使用者自行承担，请合理合规使用。
