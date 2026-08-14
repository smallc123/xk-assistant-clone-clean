"""
星空坤蛋会员版 — 脚本复刻主入口
base.apk 功能复刻: 农场自动化 + 竞技场下注 + 交易系统 + 萌宠生产线 + 会员系统

用法:
    python main.py                  # 交互式命令行
    python main.py gui              # 图形界面 (农场可视化 + 验证码 GUI)
    python main.py login            # 仅登录 (验证码用 GUI 显示)
    python main.py farm             # 仅运行农场自动化
    python main.py battle           # 仅运行竞技场自动化
    python main.py all              # 运行所有自动化
"""

import sys
import os
import time
import logging
import signal
import threading
from logging.handlers import RotatingFileHandler

from config import WS_URL, PLANETS, ROUTES
from network.ws_client import WSClient
from network.http_client import HTTPClient
from crypto.aes_cbc import AESCBCipher
from auth.login import AuthManager
from engines.farm import FarmEngine
from engines.battle import BattleEngine
from engines.exchange import ExchangeEngine
from engines.pet import PetEngine
from membership.api import MembershipAPI
from utils.storage import LocalStorage

# 日志配置: 控制台 + 文件 logs/xk.log (GUI 模式无控制台, 挂机断线需靠文件日志回溯根因)
_LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
os.makedirs(_LOG_DIR, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler(
            os.path.join(_LOG_DIR, "xk.log"),
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        ),
    ],
)
logger = logging.getLogger("xk.main")


class XKAssistant:
    """
    星空助手主类
    整合所有引擎模块
    """

    def __init__(self):
        self.storage = LocalStorage("xk_config.json")
        self.ws = WSClient(WS_URL)
        self.http = HTTPClient()
        self.auth = AuthManager(self.ws)
        self.farm = FarmEngine(self.ws, self.storage)
        self.battle = BattleEngine(self.ws, self.storage)
        self.exchange = ExchangeEngine(self.ws, self.storage)
        self.pet = PetEngine(self.ws, self.storage)
        self.membership = MembershipAPI(self.http)
        self._running = False

    # ====== 连接与登录 ======

    def connect_and_login(self, phone: str = None, sms_code: str = None) -> bool:
        """
        连接服务器并完成登录
        新协议流程 (2026-08-12 抓包实测): 连接 WebSocket → 登录 (消息明文 protobuf，无密钥交换/加密)
        :param phone: 手机号 (None 则尝试快速登录)
        :param sms_code: 短信验证码
        """
        # 1. 连接 WebSocket
        logger.info("正在连接服务器...")
        if not self.ws.connect(timeout=10):
            logger.error("连接服务器失败")
            return False

        # 2. 登录 (登录请求明文)
        logged_in = False
        if phone and sms_code:
            # 手机验证码登录
            logger.info("正在登录...")
            logged_in = self.auth.login(phone, sms_code)
        else:
            # 尝试快速登录
            if self.auth.load_session():
                logger.info("尝试快速登录...")
                logged_in = self.auth.fast_login()
                if not logged_in:
                    logger.warning("快速登录失败，需要手动登录")
            else:
                logger.info("无缓存会话，需要手动登录")

        if not logged_in:
            return False

        # 3. 密钥交换 (登录成功后，之后业务数据 AES 加密)
        if not self.auth.key_exchange():
            logger.warning("密钥交换失败，业务请求可能被服务器拒绝")
        return True

    def interactive_login(self):
        """交互式登录流程 — 验证码改用 GUI 显示 (不保存本地图片)"""
        # 1. 连接 WebSocket
        if not self.ws.is_connected():
            logger.info("正在连接服务器...")
            if not self.ws.connect(timeout=10):
                logger.error("连接服务器失败")
                return False

        # 2. 密钥交换 (新协议无加密，直接跳过)
        self.auth.key_exchange()

        # 3. 手机号 + 图片验证码 (GUI 显示)
        phone = input("请输入手机号: ").strip()
        if not self.ws.is_connected():
            logger.error("连接已被服务器关闭，登录失败 (请重新运行 login 重试)")
            return False

        from gui import CaptchaDialog, AsyncWorker
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        worker = AsyncWorker(root)
        dialog = CaptchaDialog(root, worker, self.auth)
        root.wait_window(dialog)
        root.destroy()
        if not dialog.result:
            logger.error("已取消图片验证码")
            return False
        captcha_id = dialog.result["captcha_id"]
        captcha_text = dialog.result["captcha_text"]

        if not self.auth.send_verification_code(phone, captcha_id, captcha_text):
            logger.error("发送验证码失败")
            return False

        sms_code = input("请输入短信验证码: ").strip()
        if self.auth.login(phone, sms_code):
            self.auth.save_session()
            # 登录成功后做密钥交换 (业务数据 AES 加密)
            self.auth.key_exchange()
            logger.info("登录成功!")
            return True
        else:
            logger.error("登录失败")
            return False

    # ====== 运行控制 ======

    def start_all(self):
        """启动所有自动化引擎"""
        self._running = True

        logger.info("=" * 50)
        logger.info("启动所有自动化引擎...")
        logger.info("=" * 50)

        # 农场自动化
        self.farm.start()
        logger.info("✓ 农场自动化")

        # 竞技场自动化
        self.battle.start()
        logger.info("✓ 竞技场自动化")

        # 交易系统 (会员版)
        if self.storage.get_bool("exchange_enabled"):
            self.exchange.start()
            logger.info("✓ 交易系统")

        # 萌宠生产线 (会员版)
        if self.storage.get_bool("pet_enabled"):
            self.pet.start()
            logger.info("✓ 萌宠生产线")

        logger.info("=" * 50)
        logger.info("所有引擎已启动，按 Ctrl+C 停止")
        logger.info("=" * 50)

    def start_farm_only(self):
        """仅启动农场自动化"""
        self._running = True
        self.farm.start()
        logger.info("农场自动化已启动，按 Ctrl+C 停止")

    def start_battle_only(self):
        """仅启动竞技场自动化"""
        self._running = True
        self.battle.start()
        logger.info("竞技场自动化已启动，按 Ctrl+C 停止")

    def stop_all(self):
        """停止所有引擎"""
        self._running = False
        self.farm.stop()
        self.battle.stop()
        self.exchange.stop()
        self.pet.stop()
        logger.info("所有引擎已停止")

    def print_status(self):
        """打印运行状态"""
        print("\n" + "=" * 50)
        print("  星空助手 — 运行状态")
        print("=" * 50)

        # 连接状态
        print(f"  WebSocket: {'已连接' if self.ws.is_connected() else '未连接'}")
        print(f"  用户 ID: {self.auth.user_id or '未登录'}")
        print(f"  手机号: {self.auth.phone or 'N/A'}")
        print()

        # 引擎状态
        print(f"  农场自动化: {'运行中' if self.farm.is_running() else '已停止'}")
        if self.farm.is_running():
            s = self.farm.get_stats()
            print(f"    收割: {s['harvest_count']} | 播种: {s['sow_count']} | "
                  f"施肥: {s['fertilize_count']} | 浇水: {s['water_count']}")

        print(f"  竞技场自动化: {'运行中' if self.battle.is_running() else '已停止'}")
        if self.battle.is_running():
            s = self.battle.get_stats()
            print(f"    总下注: {s['total_bets']} | 净盈亏: {s['net_profit']:.1f} | "
                  f"连胜: {s['consecutive_wins']} | 连亏: {s['consecutive_losses']}")

        print(f"  交易系统: {'运行中' if self.exchange.is_running() else '已停止'}")
        print(f"  萌宠生产线: {'运行中' if self.pet.is_running() else '已停止'}")
        print()

        # 会员状态
        if self.membership.lease_id:
            print(f"  会员等级: {self.membership.member_level or 'N/A'}")
            print(f"  租约 ID: {self.membership.lease_id}")
        else:
            print(f"  会员: 未激活")

        print("=" * 50)

    def print_help(self):
        """打印帮助信息"""
        print("""
星空助手 — 脚本复刻工具
================================

命令:
  gui            启动图形界面 (农场可视化 + 验证码 GUI 显示)
  login          交互式登录 (验证码用 GUI 窗口显示)
  status         查看运行状态
  farm           启动农场自动化
  battle         启动竞技场自动化
  exchange       启动交易系统 (会员版)
  pet            启动萌宠生产线 (会员版)
  all            启动所有自动化
  stop           停止所有自动化
  stats          显示统计信息
  config         查看/修改配置
  member         会员操作 (激活/兑换/查询)
  help           显示此帮助
  quit / exit    退出程序

示例:
  python main.py login      # 登录
  python main.py farm       # 仅运行农场
  python main.py all        # 运行所有功能
""")


def main():
    app = XKAssistant()

    # 命令行模式
    if len(sys.argv) > 1:
        cmd = sys.argv[1].lower()

        if cmd == "login":
            app.interactive_login()
            app.ws.disconnect()

        elif cmd == "gui":
            # 启动图形界面 (农场可视化 + 验证码 GUI)
            from gui import main as gui_main
            gui_main()
            return

        elif cmd == "farm":
            if app.connect_and_login():
                app.start_farm_only()
                try:
                    while app._running:
                        time.sleep(1)
                except KeyboardInterrupt:
                    app.stop_all()

        elif cmd == "battle":
            if app.connect_and_login():
                app.start_battle_only()
                try:
                    while app._running:
                        time.sleep(1)
                except KeyboardInterrupt:
                    app.stop_all()

        elif cmd == "all":
            if app.connect_and_login():
                app.start_all()
                try:
                    while app._running:
                        time.sleep(1)
                except KeyboardInterrupt:
                    app.stop_all()

        elif cmd == "status":
            if app.connect_and_login():
                app.print_status()
            app.ws.disconnect()

        elif cmd == "help":
            app.print_help()

        else:
            print(f"未知命令: {cmd}")
            app.print_help()

        return

    # 交互式模式
    app.print_help()

    while True:
        try:
            cmd = input("\n> ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\n再见!")
            break

        if not cmd:
            continue

        if cmd in ("quit", "exit"):
            app.stop_all()
            app.ws.disconnect()
            print("再见!")
            break

        elif cmd == "help":
            app.print_help()

        elif cmd == "login":
            app.interactive_login()

        elif cmd == "status":
            app.print_status()

        elif cmd == "stats":
            app.print_status()

        elif cmd == "farm":
            if not app.ws.is_connected():
                if not app.connect_and_login():
                    continue
            app.start_farm_only()

        elif cmd == "battle":
            if not app.ws.is_connected():
                if not app.connect_and_login():
                    continue
            app.start_battle_only()

        elif cmd == "all":
            if not app.ws.is_connected():
                if not app.connect_and_login():
                    continue
            app.start_all()

        elif cmd == "stop":
            app.stop_all()

        elif cmd == "config":
            print("\n当前配置:")
            for k, v in app.storage.all().items():
                if not k.startswith("_"):
                    print(f"  {k}: {v}")
            print("\n修改配置: config set <key> <value>")
            print("示例: config set battle_stake 2.0")

        elif cmd.startswith("config set"):
            parts = cmd.split()
            if len(parts) >= 4:
                key = parts[2]
                value = parts[3]
                # 尝试转换类型
                try:
                    if "." in value:
                        value = float(value)
                    else:
                        value = int(value)
                except ValueError:
                    pass
                app.storage.set(key, value)
                print(f"  {key} = {value}")

        elif cmd == "member":
            print("\n会员操作:")
            print("  member activate <device_id> <credential>  — 激活会员")
            print("  member lease                           — 获取租约")
            print("  member redeem <code>                    — 兑换码兑换")
            print("  member info                             — 查看会员信息")

        elif cmd.startswith("member activate"):
            parts = cmd.split()
            if len(parts) >= 4:
                app.membership.activate(parts[2], parts[3])

        elif cmd.startswith("member redeem"):
            parts = cmd.split()
            if len(parts) >= 3:
                app.membership.redeem(parts[2])

        elif cmd == "member lease":
            app.membership.lease()

        elif cmd == "member info":
            info = app.membership.get_member_info()
            print(f"  会员信息: {info}")

        elif cmd == "exchange":
            if not app.ws.is_connected():
                if not app.connect_and_login():
                    continue
            app.exchange.start()
            print("交易系统已启动")

        elif cmd == "pet":
            if not app.ws.is_connected():
                if not app.connect_and_login():
                    continue
            app.pet.start()
            print("萌宠生产线已启动")

        else:
            print(f"未知命令: {cmd} (输入 help 查看帮助)")


if __name__ == "__main__":
    main()