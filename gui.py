# -*- coding: utf-8 -*-
"""
星空助手 — 图形界面 (Tkinter + PIL)

功能:
  1. 验证码对话框: 内存中显示验证码图片 (不保存本地文件)，支持"更换验证码"
  2. 农场状态视图: 地块列表、作物生长状态、剩余收获时间、狗窝/神像等
  3. 登录流程: 手机号 → 图片验证码 (GUI) → 短信验证码 → 登录 → 自动刷新农场

用法:
    python gui.py            # 启动图形界面
    python main.py gui       # 同上 (经 main.py 入口)
"""

import io
import sys
import os
import time
import queue
import logging
import threading
import datetime

# 允许从项目根目录导入 (双击运行时保证路径正确)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext, font as tkfont

try:
    from PIL import Image, ImageTk
    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False

from config import WS_URL, PLANETS
from network.ws_client import WSClient
from auth.login import AuthManager
from engines.farm import FarmEngine
from engines.battle import BattleEngine
from utils.storage import LocalStorage

logger = logging.getLogger("xk.gui")

# 中文界面字体 (Windows 可用微软雅黑)
FONT_FAMILY = "Microsoft YaHei UI"
FONT_SIZE = 10

# ====== 手机风浅色主题 (参考星空竞技场 UI) ======
BG = "#F4F6FB"       # 窗口背景 (浅灰蓝)
PANEL = "#EAEEF7"    # 次级面板 (浅蓝灰)
PANEL2 = "#FFFFFF"   # 卡片 (白)
BORDER = "#E5E8E8"   # 卡片边框 (浅灰)
TEXT = "#2C3E50"     # 主文字 (深蓝灰)
SUB = "#7F8C8D"      # 次要文字 (灰)
ACCENT = "#3498DB"   # 主蓝
OK = "#27AE60"       # 成功绿
BAD = "#C0392B"      # 警示红
WARN = "#D35400"     # 倒计时橙

# 星球 (房间1-5) 配色, 五行风 (游戏内顺序 金木水火土): 金星(金) 木星(木) 水星(水) 火星(火) 土星(土)
# 与 config.PLANETS / ai_advisor.ROOM_NAMES 保持一致: 房间号 = 星球编号 1-5
PLANET_NAMES = {1: "金星", 2: "木星", 3: "水星", 4: "火星", 5: "土星"}
PLANET_COLORS = {1: "#B7950B", 2: "#27AE60", 3: "#2980B9", 4: "#C0392B", 5: "#7F8C8D"}
PLANET_BG = {1: "#FFFBF0", 2: "#F0FFF4", 3: "#F0F8FF", 4: "#FDEDEC", 5: "#FDFEFE"}


def _round_rect(canvas, x1, y1, x2, y2, r, **kw):
    """canvas 圆角矩形 (平滑多边形近似)"""
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
           x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return canvas.create_polygon(pts, smooth=True, **kw)


class AsyncWorker:
    """
    后台线程执行网络任务，完成后回到主线程 (tk 线程) 回调。
    tkinter 只能在主线程操作 UI，所有网络请求必须放后台。
    """

    def __init__(self, root: tk.Tk):
        self.root = root

    def run(self, fn, on_done, on_error=None):
        def worker():
            try:
                result = fn()
                self.root.after(0, lambda: on_done(result))
            except Exception as e:  # noqa: BLE001
                logger.exception("后台任务异常")
                if on_error:
                    self.root.after(0, lambda: on_error(e))
                else:
                    self.root.after(0, lambda: messagebox.showerror("错误", f"{type(e).__name__}: {e}"))
        threading.Thread(target=worker, daemon=True).start()


class CaptchaDialog(tk.Toplevel):
    """
    验证码显示对话框 (模态)。
    - 图片在内存中显示，不写入本地文件
    - "更换验证码"按钮: 重新调用 getimagecaptcha (受 20 秒频率限制)
    - 确定: 返回 {"captcha_id": str, "captcha_text": str}
    """

    def __init__(self, master: tk.Tk, worker: AsyncWorker, auth: AuthManager):
        super().__init__(master)
        self.worker = worker
        self.auth = auth
        self.result = None          # {"captcha_id": ..., "captcha_text": ...}
        self._captcha_id = None
        self._photo = None          # 保持 PhotoImage 引用防 GC
        self._fetching = False

        self.title("图片验证码")
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()

        # --- 图片显示区 ---
        self.img_label = ttk.Label(self, text="正在获取验证码...", anchor="center",
                                   width=40, relief="groove", padding=8)
        self.img_label.grid(row=0, column=0, columnspan=3, padx=12, pady=(12, 6))

        # --- 提示文字 ---
        hint = ttk.Label(self, text="请输入图片中的验证码内容 (看不清可点\"更换验证码\")", foreground="#666")
        hint.grid(row=1, column=0, columnspan=3, pady=(0, 6))

        # --- 输入框 ---
        self.entry = ttk.Entry(self, font=(FONT_FAMILY, FONT_SIZE), width=24)
        self.entry.grid(row=2, column=0, columnspan=3, padx=12, pady=6)
        self.entry.bind("<Return>", lambda e: self._confirm())

        # --- 按钮 ---
        self.change_btn = ttk.Button(self, text="更换验证码", command=self._on_change)
        self.change_btn.grid(row=3, column=0, padx=(12, 4), pady=12)
        ttk.Button(self, text="取消", command=self.destroy).grid(row=3, column=1, padx=4)
        ttk.Button(self, text="确定", command=self._confirm).grid(row=3, column=2, padx=4)

        # 状态栏
        self.status_var = tk.StringVar(value="")
        ttk.Label(self, textvariable=self.status_var, foreground="#999").grid(row=4, column=0, columnspan=3, pady=(0, 8))

        # 居中于父窗口
        self.update_idletasks()
        x = master.winfo_rootx() + (master.winfo_width() - self.winfo_width()) // 2
        y = master.winfo_rooty() + (master.winfo_height() - self.winfo_height()) // 2
        self.geometry(f"+{max(x, 0)}+{max(y, 0)}")

        # 首次获取验证码
        self._fetch_captcha()

    # ====== 内部 ======

    def _fetch_captcha(self):
        """后台获取验证码并更新图片"""
        if self._fetching:
            return
        self._fetching = True
        self.change_btn.config(state="disabled")
        self.status_var.set("正在获取...")
        self.worker.run(self.auth.get_captcha, self._on_captcha,
                        on_error=lambda e: self._on_captcha({"error": f"{type(e).__name__}: {e}"}))

    def _on_captcha(self, result: dict):
        self._fetching = False
        self.change_btn.config(state="normal")
        if not isinstance(result, dict) or "error" in result:
            err = result.get("error", "未知错误") if isinstance(result, dict) else str(result)
            self.status_var.set(f"获取失败: {err}")
            messagebox.showwarning("获取验证码失败", f"{err}\n\n频繁获取需等待 20 秒后再试。", parent=self)
            return
        self._captcha_id = result["captcha_id"]
        self._show_image(result["image"])
        self.status_var.set(f"验证码 ID: {self._captcha_id[:8]}... (已获取)")

    def _show_image(self, image_bytes: bytes):
        """将验证码 PNG bytes 显示到界面 (纯内存，不落盘)"""
        if not PIL_AVAILABLE:
            self.img_label.config(text="缺少 Pillow 库，无法显示图片\n请执行: pip install Pillow")
            return
        try:
            img = Image.open(io.BytesIO(image_bytes))
            # 放大 1.5 倍便于辨认
            w, h = img.size
            img = img.resize((int(w * 1.5), int(h * 1.5)), Image.LANCZOS)
            self._photo = ImageTk.PhotoImage(img)
            self.img_label.config(image=self._photo, text="")
            self.entry.focus_set()
        except Exception as e:  # noqa: BLE001
            self.img_label.config(text=f"图片解析失败: {e}")

    def _on_change(self):
        """更换验证码: 重新获取"""
        if self._fetching:
            return
        self.entry.delete(0, "end")
        self._captcha_id = None
        self._fetch_captcha()

    def _confirm(self):
        text = self.entry.get().strip()
        if not self._captcha_id:
            messagebox.showwarning("提示", "验证码尚未获取成功，请稍候或更换。", parent=self)
            return
        if not text:
            messagebox.showwarning("提示", "请输入图片验证码内容。", parent=self)
            return
        self.result = {"captcha_id": self._captcha_id, "captcha_text": text}
        self.destroy()


class LoginDialog(tk.Toplevel):
    """
    登录对话框: 手机号 → 图片验证码 (CaptchaDialog) → 短信验证码 → 登录
    """

    def __init__(self, master: tk.Tk, worker: AsyncWorker, auth: AuthManager):
        super().__init__(master)
        self.master_root = master
        self.worker = worker
        self.auth = auth
        self._login_ok = False
        self._sms_sent = False

        self.title("登录")
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()

        frame = ttk.Frame(self, padding=16)
        frame.pack(fill="both", expand=True)

        ttk.Label(frame, text="手机号:").grid(row=0, column=0, sticky="e", pady=4)
        self.phone_var = tk.StringVar()
        ttk.Entry(frame, textvariable=self.phone_var, width=24,
                  font=(FONT_FAMILY, FONT_SIZE)).grid(row=0, column=1, columnspan=2, pady=4)

        ttk.Label(frame, text="短信验证码:").grid(row=1, column=0, sticky="e", pady=4)
        self.sms_var = tk.StringVar()
        sms_entry = ttk.Entry(frame, textvariable=self.sms_var, width=18,
                              font=(FONT_FAMILY, FONT_SIZE))
        sms_entry.grid(row=1, column=1, pady=4)
        self.send_btn = ttk.Button(frame, text="发送验证码", command=self._send_code)
        self.send_btn.grid(row=1, column=2, padx=(6, 0), pady=4)

        self.status_var = tk.StringVar(value="请输入手机号，点击\"发送验证码\"")
        ttk.Label(frame, textvariable=self.status_var, foreground="#666").grid(row=2, column=0, columnspan=3, pady=6)

        btns = ttk.Frame(frame)
        btns.grid(row=3, column=0, columnspan=3, pady=(6, 0))
        ttk.Button(btns, text="取消", command=self.destroy).pack(side="left", padx=6)
        self.login_btn = ttk.Button(btns, text="登录", command=self._do_login, state="disabled")
        self.login_btn.pack(side="left", padx=6)

        self.center()

    def center(self):
        self.update_idletasks()
        x = self.master_root.winfo_rootx() + (self.master_root.winfo_width() - self.winfo_width()) // 2
        y = self.master_root.winfo_rooty() + (self.master_root.winfo_height() - self.winfo_height()) // 2
        self.geometry(f"+{max(x, 0)}+{max(y, 0)}")

    # ====== 步骤 1: 发送短信验证码 (先过图片验证码) ======

    def _send_code(self):
        phone = self.phone_var.get().strip()
        if len(phone) != 11 or not phone.isdigit():
            messagebox.showwarning("提示", "请输入 11 位手机号。", parent=self)
            return

        self.status_var.set("正在获取图片验证码...")
        self.send_btn.config(state="disabled")

        # 在主线程弹出验证码对话框 (CaptchaDialog 内部用后台线程获取图片并更新)
        dialog = CaptchaDialog(self.master_root, self.worker, self.auth)
        self.master_root.wait_window(dialog)

        self.send_btn.config(state="normal")
        if not dialog.result:
            self.status_var.set("已取消图片验证码")
            return
        self._captcha = dialog.result
        # 发送短信验证码 (网络请求放后台)
        self.status_var.set("正在发送短信验证码...")
        self.worker.run(
            lambda: self.auth.send_verification_code(phone, dialog.result["captcha_id"], dialog.result["captcha_text"]),
            lambda ok: self._on_sms_sent(phone, ok),
        )

    def _on_sms_sent(self, phone, ok: bool):
        if ok:
            self._sms_sent = True
            self.phone = phone
            self.login_btn.config(state="normal")
            self.status_var.set(f"短信验证码已发送至 {phone}，请输入后登录")
            self.sms_var.set("")
        else:
            self.status_var.set("短信验证码发送失败，请重试")

    # ====== 步骤 2: 登录 ======

    def _do_login(self):
        sms = self.sms_var.get().strip()
        if not self._sms_sent:
            messagebox.showwarning("提示", "请先发送短信验证码。", parent=self)
            return
        if not sms:
            messagebox.showwarning("提示", "请输入短信验证码。", parent=self)
            return

        self.status_var.set("正在登录...")
        self.login_btn.config(state="disabled")

        def task():
            return self.auth.login(self.phone, sms)

        def done(ok):
            self.login_btn.config(state="normal")
            if ok:
                self.auth.save_session()
                self._login_ok = True
                self.status_var.set("登录成功! 正在密钥交换...")

                def kx():
                    return self.auth.key_exchange()

                def kx_done(kok):
                    if kok:
                        self.status_var.set("登录成功!")
                    else:
                        self.status_var.set("登录成功但密钥交换失败")
                    self.after(200, self.destroy)

                self.worker.run(kx, kx_done)
            else:
                self.status_var.set("登录失败 (验证码错误或已过期)")

        self.worker.run(task, done)

    def show(self):
        self.deiconify()
        self.wait_window(self)


class FarmGUI(tk.Tk):
    """
    主窗口: 连接/登录 → 农场状态可视化
    """

    def __init__(self):
        super().__init__()
        self.title("星空助手")
        self.geometry("414x896")   # 竖屏手机比例 (与参考 UI 一致)
        self.minsize(380, 720)
        self.configure(bg=BG)
        self._apply_theme()

        self.worker = AsyncWorker(self)
        self.ws = WSClient(WS_URL)
        self.auth = AuthManager(self.ws)
        self.farm = FarmEngine(self.ws, None)
        # 竞技场引擎持有真实 storage: AI 下注配置 / 历史持久化写 config.json
        self.storage = LocalStorage(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json"))
        self.battle = BattleEngine(self.ws, self.storage)
        # 注入余额提供者 (AuthManager): 自动下注成交后可用 fast_login 对比余额
        # 是否扣减, 判断"是否真实下注成功", 避免把未成交误记为成功
        self.battle._balance_provider = self.auth
        self._logged_in = False
        self._auto_refresh = True
        # v4 风控修复: 当前底部导航页面 (0=农场 1=竞技场 2=设置 3=日志).
        # 竞技场界面时禁止调用农场接口 (农场多接口 + 断线重连是断流/限流嫌疑点).
        self._current_page = 1
        self._last_server_time = None
        # v6 风控修复: 断线重连退避冷却 (45s→90s→180s→300s 封顶).
        # 风控踢线后, 30s 定时刷新无条件 ws.connect+fast_login 会形成重连风暴,
        # 高频快速登录是服务器风控最典型的机器人特征, 会拉长风控冷却时间.
        self._reconnect_ts = 0.0
        self._reconnect_delay = 45.0

        self._build_ui()
        self._log(f"连接服务器: {WS_URL}")

        # 竞技场房间推送 -> 实时更新晶体池 (处理器运行在接收线程, 用 after 回到主线程)
        self.ws.on("onBattleRoomListPush", self._on_room_push)
        self.ws.on("onBattleRoomUpdate", self._on_room_push)
        # 开奖结算推送 -> 更新盈亏显示 (battle._on_result 计算 settlements)
        self.ws.on("onBattleResult", self._on_result_push)
        # 晶体余额变化推送 -> 更新工具栏余额
        self.ws.on("onAssetChange", self._on_asset_change)

        # 启动后自动连接登录
        self.after(200, self._auto_connect)
        # 启动即显示本地历史记录 (无需登录, 数据来自本地持久化文件)
        self.after(150, self._refresh_current_view)
        self.after(200, self._switch_view)  # 初始显示默认视图 (实时走势)
        # 默认显示竞技场主页 (参考风: 首页)
        self._switch_page(1)
        # 竞技场实时倒计时 (每秒刷新)
        self.after(1000, self._update_countdown)

    # ====== UI 构建 ======

    def _apply_theme(self):
        """手机风浅色主题: clam 主题下统一配置全部 ttk 控件配色"""
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(".", background=BG, foreground=TEXT, fieldbackground=PANEL2,
                        bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER,
                        font=(FONT_FAMILY, FONT_SIZE))
        style.configure("TFrame", background=BG)
        style.configure("TLabel", background=BG, foreground=TEXT)
        style.configure("TLabelframe", background=BG, bordercolor=BORDER, relief="flat")
        style.configure("TLabelframe.Label", background=BG, foreground=TEXT,
                        font=(FONT_FAMILY, FONT_SIZE, "bold"))
        style.configure("TNotebook", background=BG, borderwidth=0)
        style.configure("TNotebook.Tab", background=PANEL, foreground=SUB,
                        padding=(16, 7), font=(FONT_FAMILY, FONT_SIZE))
        style.map("TNotebook.Tab", background=[("selected", ACCENT)],
                  foreground=[("selected", "#ffffff")])
        style.configure("TButton", background=PANEL2, foreground=TEXT,
                        bordercolor=BORDER, padding=(10, 5), focuscolor=BG)
        style.map("TButton", background=[("active", "#EAF2FB"), ("pressed", "#D6E6F6")],
                  foreground=[("disabled", SUB)])
        style.configure("Accent.TButton", background=ACCENT, foreground="#ffffff",
                        font=(FONT_FAMILY, FONT_SIZE, "bold"))
        style.map("Accent.TButton", background=[("active", "#2E86C1"), ("pressed", "#2874A6")])
        style.configure("Danger.TButton", background=BAD, foreground="#ffffff",
                        font=(FONT_FAMILY, FONT_SIZE, "bold"))
        style.map("Danger.TButton", background=[("active", "#A93226"), ("pressed", "#922B21")])
        style.configure("Success.TButton", background=OK, foreground="#ffffff",
                        font=(FONT_FAMILY, FONT_SIZE, "bold"))
        style.map("Success.TButton", background=[("active", "#229954"), ("pressed", "#1E8449")])
        style.configure("TEntry", fieldbackground=PANEL2, foreground=TEXT,
                        insertcolor=TEXT, bordercolor=BORDER)
        style.configure("TCombobox", fieldbackground=PANEL2, foreground=TEXT,
                        arrowcolor=ACCENT, bordercolor=BORDER)
        style.map("TCombobox", fieldbackground=[("readonly", PANEL2)],
                  foreground=[("readonly", TEXT)])
        style.configure("TProgressbar", background=ACCENT, troughcolor="#E8ECF4",
                        bordercolor=BORDER)
        style.configure("TCheckbutton", background=BG, foreground=TEXT)
        style.map("TCheckbutton", background=[("active", BG)])
        style.configure("TRadiobutton", background=BG, foreground=TEXT)
        style.map("TRadiobutton", background=[("active", BG)])
        style.configure("Vertical.TScrollbar", background=PANEL2, troughcolor=PANEL,
                        bordercolor=BORDER, arrowcolor=SUB)

    def _build_ui(self):
        # --- 顶部标题栏 (参考风: 🏆 标题 + 同步状态 + 右侧操作) ---
        toolbar = ttk.Frame(self, padding=(10, 6))
        toolbar.pack(fill="x")

        ttk.Label(toolbar, text="🏆", font=(FONT_FAMILY, 15)).pack(side="left")
        title = ttk.Label(toolbar, text="星空助手", font=(FONT_FAMILY, 15, "bold"),
                          foreground=TEXT)
        title.pack(side="left", padx=(4, 0))
        # 本地同步绿点状态 (登录后变绿) + 用户信息
        self.sync_lbl = ttk.Label(toolbar, text="● 本地同步", foreground=SUB,
                                  font=(FONT_FAMILY, 8))
        self.sync_lbl.pack(side="left", padx=(8, 0), pady=(3, 0))
        self.user_var = tk.StringVar(value="未登录")
        ttk.Label(toolbar, textvariable=self.user_var, foreground=SUB,
                  font=(FONT_FAMILY, 8)).pack(side="left", padx=4, pady=(3, 0))

        # 右侧: 晶体余额(短) / 停止 / 刷新 / 登录
        self.crystal_var = tk.StringVar(value="💎 --")
        ttk.Label(toolbar, textvariable=self.crystal_var, foreground=ACCENT,
                  font=(FONT_FAMILY, 9, "bold")).pack(side="right", padx=4, pady=(3, 0))

        self.stop_btn = ttk.Button(toolbar, text="停止", command=self._stop_auto_bet,
                                   style="Danger.TButton", width=5)
        self.stop_btn.pack(side="right", padx=2)

        self.login_btn = ttk.Button(toolbar, text="登录", command=self._open_login,
                                    style="Accent.TButton", width=5)
        self.login_btn.pack(side="right", padx=2)

        # 刷新按钮 (登录后启用) 保留属性引用; v4: 按当前页面分发 (竞技场页刷竞技场, 不调农场接口)
        self.refresh_btn = ttk.Button(toolbar, text="刷新", command=self._smart_refresh,
                                      width=4)
        self.refresh_btn.pack(side="right", padx=2)
        self.refresh_btn.config(state="disabled")

        # --- 公告跑马灯 (白卡) ---
        self._announce_text = "欢迎使用星空助手 · 登录后自动获取系统公告"
        self._announce_offset = 0
        announce_bar = tk.Frame(self, bg=PANEL2, highlightbackground=BORDER,
                                highlightthickness=1, bd=0, padx=4)
        announce_bar.pack(fill="x", padx=8, pady=(2, 0))
        tk.Label(announce_bar, text="📢", bg=PANEL2, font=(FONT_FAMILY, 10)).pack(side="left", padx=(4, 2))
        self.announce_canvas = tk.Canvas(announce_bar, height=22, bg=PANEL2,
                                         highlightthickness=0)
        self.announce_canvas.pack(fill="x", side="left", expand=True, padx=(0, 4))
        self._announce_id = None
        self._draw_announce()
        self.after(80, self._scroll_announce)

        # --- 页面容器 (无顶部标签, 参考风: 纯页面 + 底部导航切换) ---
        self.pages = ttk.Frame(self)
        self.pages.pack(fill="both", expand=True, padx=8, pady=(4, 4))

        self.farm_tab = ttk.Frame(self.pages)
        self.battle_tab = ttk.Frame(self.pages)
        self.settings_tab = ttk.Frame(self.pages)
        self.log_tab = ttk.Frame(self.pages)

        self._build_farm_tab()
        self._build_battle_tab()
        self._build_settings_tab()
        self._build_log_tab()

        # --- 底部导航栏 (参考风: 首页/自动化/数据/我的) ---
        self._nav_btns = []
        nav_bar = tk.Frame(self, bg=PANEL2, highlightbackground=BORDER,
                           highlightthickness=1, bd=0)
        nav_bar.pack(fill="x", side="bottom")
        for icon, name, page_idx in (("🏠", "首页", 1), ("⚙️", "自动化", 2),
                                     ("📊", "数据", 3), ("👤", "我的", 0)):
            cell = tk.Frame(nav_bar, bg=PANEL2)
            cell.pack(side="left", expand=True, fill="x", pady=4)
            icon_lbl = tk.Label(cell, text=icon, bg=PANEL2, fg=SUB, font=(FONT_FAMILY, 11))
            icon_lbl.pack()
            name_lbl = tk.Label(cell, text=name, bg=PANEL2, fg=SUB, font=(FONT_FAMILY, 8))
            name_lbl.pack()
            cell.bind("<Button-1>", lambda e, i=page_idx: self._switch_page(i))
            icon_lbl.bind("<Button-1>", lambda e, i=page_idx: self._switch_page(i))
            name_lbl.bind("<Button-1>", lambda e, i=page_idx: self._switch_page(i))
            self._nav_btns.append((cell, icon_lbl, name_lbl, page_idx))

        # --- 底部状态栏 (参考风: 白底顶边框) ---
        self.status_var = tk.StringVar(value="就绪")
        status_bar = tk.Frame(self, bg=PANEL2, highlightbackground=BORDER,
                              highlightthickness=1, bd=0)
        status_bar.pack(fill="x", side="bottom")
        tk.Label(status_bar, textvariable=self.status_var, bg=PANEL2, fg=SUB,
                 anchor="w", padx=10, pady=3).pack(fill="x")

    def _build_farm_tab(self):
        # 整页滚动容器 (移动端风格: 概览/矿场/生产线/背包/地块 从上到下, 内容多时可下滑)
        farm_scroll = tk.Frame(self.farm_tab)
        farm_scroll.pack(fill="both", expand=True)
        self.farm_canvas = tk.Canvas(farm_scroll, highlightthickness=0)
        vsb = ttk.Scrollbar(farm_scroll, orient="vertical", command=self.farm_canvas.yview)
        self.farm_inner = ttk.Frame(self.farm_canvas)
        self.farm_inner.bind(
            "<Configure>",
            lambda e: self.farm_canvas.configure(scrollregion=self.farm_canvas.bbox("all")))
        self.farm_canvas.create_window((0, 0), window=self.farm_inner, anchor="nw")
        self.farm_canvas.configure(yscrollcommand=vsb.set)
        self.farm_canvas.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        # 滚动跟随鼠标 (仅农场页生效, 不干扰竞技场/日志页自带滚动)
        self.bind_all("<MouseWheel>", self._on_farm_wheel)

        # 概览行
        overview = ttk.Frame(self.farm_inner, padding=(8, 6))
        overview.pack(fill="x")
        self.farm_info_var = tk.StringVar(value="--")
        ttk.Label(overview, textvariable=self.farm_info_var,
                  font=(FONT_FAMILY, FONT_SIZE, "bold")).pack(side="left")

        # --- 矿场面板 (晶体矿 / 钥匙矿, 单列条目) ---
        mine_card = tk.Frame(self.farm_inner, bg=PANEL2, highlightbackground=BORDER,
                             highlightthickness=1, bd=0, padx=8, pady=6)
        mine_card.pack(fill="x", padx=8, pady=(0, 4))
        mine_head = tk.Frame(mine_card, bg=PANEL2)
        mine_head.pack(fill="x")
        tk.Label(mine_head, text="⛏️ 矿场", bg=PANEL2, fg=TEXT,
                 font=(FONT_FAMILY, FONT_SIZE, "bold")).pack(side="left")
        self.mine_info_var = tk.StringVar(value="--")
        tk.Label(mine_head, textvariable=self.mine_info_var, bg=PANEL2, fg=SUB,
                 font=(FONT_FAMILY, 8)).pack(side="right")
        self.mine_body = tk.Frame(mine_card, bg=PANEL2)
        self.mine_body.pack(fill="x", pady=(4, 0))

        # --- 宠物生产线面板 ---
        prod_card = tk.Frame(self.farm_inner, bg=PANEL2, highlightbackground=BORDER,
                             highlightthickness=1, bd=0, padx=8, pady=6)
        prod_card.pack(fill="x", padx=8, pady=(0, 4))
        prod_head = tk.Frame(prod_card, bg=PANEL2)
        prod_head.pack(fill="x")
        tk.Label(prod_head, text="🏭 宠物生产线", bg=PANEL2, fg=TEXT,
                 font=(FONT_FAMILY, FONT_SIZE, "bold")).pack(side="left")
        self.prod_info_var = tk.StringVar(value="--")
        tk.Label(prod_head, textvariable=self.prod_info_var, bg=PANEL2, fg=SUB,
                 font=(FONT_FAMILY, 8)).pack(side="right")
        self.prod_claim_btn = ttk.Button(prod_card, text="领取产量", width=8,
                                         command=self._prod_claim)
        self.prod_claim_btn.pack(anchor="e", pady=(4, 0))

        # --- 背包面板 ---
        bag_card = tk.Frame(self.farm_inner, bg=PANEL2, highlightbackground=BORDER,
                            highlightthickness=1, bd=0, padx=8, pady=6)
        bag_card.pack(fill="x", padx=8, pady=(0, 4))
        bag_head = tk.Frame(bag_card, bg=PANEL2)
        bag_head.pack(fill="x")
        tk.Label(bag_head, text="🎒 背包", bg=PANEL2, fg=TEXT,
                 font=(FONT_FAMILY, FONT_SIZE, "bold")).pack(side="left")
        self.bag_info_var = tk.StringVar(value="--")
        tk.Label(bag_head, textvariable=self.bag_info_var, bg=PANEL2, fg=SUB,
                 font=(FONT_FAMILY, 8)).pack(side="right")
        self.bag_tree = ttk.Treeview(bag_card, columns=("name", "count"),
                                     show="headings", height=5)
        self.bag_tree.heading("name", text="物品")
        self.bag_tree.heading("count", text="数量")
        self.bag_tree.column("name", width=230, anchor="w")
        self.bag_tree.column("count", width=70, anchor="e")
        self.bag_tree.pack(fill="x", pady=(4, 0))

        # 地块容器 (随整页滚动)
        self.plots_frame = ttk.Frame(self.farm_inner)
        self.plots_frame.pack(fill="x", padx=8, pady=(0, 8))

    def _build_log_tab(self):
        self.log_text = scrolledtext.ScrolledText(self.log_tab, height=18, state="disabled",
                                                  font=("Consolas", 9), bg=PANEL2, fg=TEXT,
                                                  insertbackground=TEXT, selectbackground="#d5dcf0")
        self.log_text.pack(fill="both", expand=True, padx=8, pady=8)

    def _build_battle_tab(self):
        """竞技场 tab (参考风布局): 期号倒计时 → 参与人数 → 五行星球卡 → AI条 → 盈亏卡 → 结算 → 100期统计 → Tab+内容"""
        # --- 1. 期号 + 倒计时 (大号加粗 + 橙色) ---
        info_row = ttk.Frame(self.battle_tab)
        info_row.pack(fill="x", padx=12, pady=(8, 0))
        self.room_round_var = tk.StringVar(value="第 -- 期")
        ttk.Label(info_row, textvariable=self.room_round_var, foreground=TEXT,
                  font=(FONT_FAMILY, 16, "bold")).pack(side="left")
        # 竞技场刷新按钮 (卡住时重新进入竞技场, 拉取期号/倒计时/房间池/记录)
        self.arena_refresh_btn = ttk.Button(info_row, text="⟳ 刷新",
                                            command=self._refresh_arena, width=6)
        self.arena_refresh_btn.pack(side="right", padx=(6, 0))
        self.countdown_var = tk.StringVar(value="等待本期数据...")
        ttk.Label(info_row, textvariable=self.countdown_var, foreground=WARN,
                  font=(FONT_FAMILY, 12, "bold")).pack(side="right")

        # --- 2. 参与人数行 (实时下注数) ---
        join_row = ttk.Frame(self.battle_tab)
        join_row.pack(fill="x", padx=12, pady=(4, 0))
        ttk.Label(join_row, text="参与人数", foreground=TEXT,
                  font=(FONT_FAMILY, 11, "bold")).pack(side="left")
        self.join_count_var = tk.StringVar(value="--")
        ttk.Label(join_row, textvariable=self.join_count_var, foreground=OK,
                  font=(FONT_FAMILY, 13, "bold")).pack(side="left", padx=(6, 0))
        ttk.Label(join_row, text="实时", foreground=SUB,
                  font=(FONT_FAMILY, 8)).pack(side="left", padx=(3, 0))
        self.join_detail_var = tk.StringVar(value="")
        ttk.Label(join_row, textvariable=self.join_detail_var, foreground=SUB,
                  font=(FONT_FAMILY, 8)).pack(side="right")

        # --- 3. 五行星球卡片 (5张, 参考风底色) ---
        card_row = ttk.Frame(self.battle_tab)
        card_row.pack(fill="x", padx=8, pady=(6, 0))
        self.room_cards = []
        for i in range(5):
            self.room_cards.append(self._build_planet_card(card_row, i))

        self.countdown_bar = ttk.Progressbar(self.battle_tab, mode="determinate", maximum=100)
        self.countdown_bar.pack(fill="x", padx=12, pady=(6, 0))

        # --- 4. 自动下注总开关 (默认关闭: 未打开时 AI/固定策略均不自动下注) ---
        auto_bet_bar = tk.Frame(self.battle_tab, bg=PANEL2, highlightbackground=OK,
                                highlightthickness=1, bd=0, padx=10, pady=5)
        auto_bet_bar.pack(fill="x", padx=10, pady=(6, 0))
        self.auto_bet_enabled_var = tk.BooleanVar(
            value=self.storage.get_bool("auto_bet_enabled", False))
        self.auto_bet_btn = tk.Button(
            auto_bet_bar, relief="flat", bd=0, padx=14, pady=4,
            font=(FONT_FAMILY, 9, "bold"), cursor="hand2",
            command=self._toggle_auto_bet)
        self.auto_bet_btn.pack(side="left")
        ttk.Label(auto_bet_bar, text="自动下注 (本地算法/AI/固定策略, 默认关闭)",
                  foreground=SUB, font=(FONT_FAMILY, 8)).pack(side="left", padx=(8, 0))
        # 策略快捷切换: 算法(pattern) <-> 随机(random), 点击即生效并写配置
        self.strategy_btn = tk.Button(
            auto_bet_bar, relief="flat", bd=0, padx=10, pady=4,
            font=(FONT_FAMILY, 8, "bold"), cursor="hand2",
            command=self._toggle_bet_strategy)
        self.strategy_btn.pack(side="right")
        self._sync_auto_bet_btn()
        self._sync_strategy_btn()

        # --- 4. AI 自动下注条 (紧凑单行) ---
        ai_bar = tk.Frame(self.battle_tab, bg=PANEL2, highlightbackground=BORDER,
                          highlightthickness=1, bd=0, padx=10, pady=5)
        ai_bar.pack(fill="x", padx=10, pady=(6, 0))
        self.ai_enabled_var = tk.BooleanVar(
            value=self.storage.get_bool("ai_bet_enabled", False)
            and self.storage.get_bool("auto_bet_enabled", False))
        self.ai_bet_btn = tk.Button(
            ai_bar, relief="flat", bd=0, padx=14, pady=4,
            font=(FONT_FAMILY, 9, "bold"), cursor="hand2",
            command=self._toggle_ai_bet)
        self.ai_bet_btn.pack(side="left")
        self.ai_last_var = tk.StringVar(value="最近决策: 无")
        ttk.Label(ai_bar, textvariable=self.ai_last_var, foreground=ACCENT,
                  font=(FONT_FAMILY, 8, "bold")).pack(side="left", padx=(10, 0))
        ttk.Label(ai_bar, text="⚙️ 配置在设置页", foreground=SUB,
                  font=(FONT_FAMILY, 8)).pack(side="right")
        self._sync_ai_bet_btn()

        # --- 4.5 最近下注即时提示 (固定/AI/手动下注动作发生即显示) ---
        bet_notify_row = tk.Frame(self.battle_tab, bg=PANEL2, highlightbackground=OK,
                                  highlightthickness=1, bd=0, padx=10, pady=4)
        bet_notify_row.pack(fill="x", padx=10, pady=(6, 0))
        ttk.Label(bet_notify_row, text="最近下注", foreground=SUB,
                  font=(FONT_FAMILY, 8)).pack(side="left")
        self.bet_notify_var = tk.StringVar(value="--")
        self.bet_notify_lbl = tk.Label(bet_notify_row, textvariable=self.bet_notify_var,
                                       bg=PANEL2, fg=OK, font=(FONT_FAMILY, 9, "bold"))
        self.bet_notify_lbl.pack(side="left", padx=(6, 0))
        self._last_bet_notify_ts = None

        # --- 5. 盈亏余额卡 (参考风: 白卡三列) ---
        balance_card = tk.Frame(self.battle_tab, bg=PANEL2, highlightbackground=BORDER,
                                highlightthickness=1, bd=0, padx=10, pady=7)
        balance_card.pack(fill="x", padx=10, pady=(6, 0))
        self.balance_crystal_var = tk.StringVar(value="--")
        self.balance_profit_var = tk.StringVar(value="--")
        self.balance_auto_var = tk.StringVar(value="--")
        self._balance_profit_label = None
        self._balance_auto_label = None
        for i, (title, var, color) in enumerate([
                ("晶体余额", self.balance_crystal_var, ACCENT),
                ("今日总盈亏", self.balance_profit_var, OK),
                ("本次自动盈亏", self.balance_auto_var, OK)]):
            col = tk.Frame(balance_card, bg=PANEL2)
            col.pack(side="left", expand=True, fill="x")
            tk.Label(col, text=title, bg=PANEL2, fg=SUB,
                     font=(FONT_FAMILY, 9)).pack()
            lbl = tk.Label(col, textvariable=var, bg=PANEL2, fg=color,
                           font=(FONT_FAMILY, 12, "bold"))
            lbl.pack(pady=(2, 0))
            if i == 0:
                # 晶体列下方补充钥匙小字
                self.balance_key_var = tk.StringVar(value="")
                tk.Label(col, textvariable=self.balance_key_var, bg=PANEL2, fg=SUB,
                         font=(FONT_FAMILY, 8)).pack(pady=(1, 0))
            if i == 1:
                self._balance_profit_label = lbl
            elif i == 2:
                self._balance_auto_label = lbl

        # 结算横幅 (开奖后变色, 紧凑单行)
        self.settle_banner = tk.Frame(balance_card, bg=PANEL2, bd=0)
        self.settle_banner.pack(fill="x", pady=(4, 0))
        self.settle_var = tk.StringVar(value="等待开奖结算...")
        self.settle_var_label = tk.Label(self.settle_banner, textvariable=self.settle_var,
                                         bg=PANEL2, fg=SUB, font=(FONT_FAMILY, 9, "bold"))
        self.settle_var_label.pack(anchor="w")
        # 结算统计 (小字)
        self.balance_summary_var = tk.StringVar(value="")
        tk.Label(balance_card, textvariable=self.balance_summary_var, bg=PANEL2, fg=SUB,
                 font=(FONT_FAMILY, 8)).pack(anchor="w", pady=(2, 0))

        # --- 6. 100期爆炸统计 (参考风: 标题 + 5星球统计盒) ---
        self.boom_card = tk.Frame(self.battle_tab, bg=PANEL2, highlightbackground=BORDER,
                                  highlightthickness=1, bd=0, padx=8, pady=6)
        self.boom_card.pack(fill="x", padx=10, pady=(6, 0))
        tk.Label(self.boom_card, text="100期\n爆炸统计", bg=PANEL2, fg=TEXT,
                 font=(FONT_FAMILY, 9, "bold")).pack(side="left", padx=(2, 8))
        self.boom_labels = {}
        for pid in range(1, 6):
            box = tk.Frame(self.boom_card, bg="#F8F9F9", highlightbackground=BORDER,
                           highlightthickness=1, bd=0)
            box.pack(side="left", expand=True, fill="x", padx=2)
            tk.Label(box, text=PLANET_NAMES[pid], bg="#F8F9F9", fg=SUB,
                     font=(FONT_FAMILY, 8)).pack()
            v = tk.StringVar(value="--")
            tk.Label(box, textvariable=v, bg="#F8F9F9", fg=PLANET_COLORS[pid],
                     font=(FONT_FAMILY, 10, "bold")).pack()
            self.boom_labels[pid] = v

        # --- 7. 胶囊 Tab (参考风: 实时走势/参与记录/手动下注/盈亏统计) ---
        btn_row = ttk.Frame(self.battle_tab)
        btn_row.pack(fill="x", padx=10, pady=(6, 2))
        self._view_var = tk.StringVar(value="live")
        self._capsule_tabs = []
        for label, val in (("实时走势", "live"), ("参与记录", "history"),
                           ("手动下注", "bet"), ("盈亏统计", "stats")):
            cv = self._make_capsule_tab(btn_row, label, selected=(val == "live"),
                                        command=lambda v=val: (self._view_var.set(v), self._switch_view()))
            cv.pack(side="left", padx=2)
            self._capsule_tabs.append((cv, val))
        self.record_status_var = tk.StringVar(value="")
        ttk.Label(btn_row, textvariable=self.record_status_var, foreground=SUB,
                  font=(FONT_FAMILY, 8)).pack(side="right", padx=4)

        # --- 8. 内容区: 实时走势(live) / 参与记录(history 6列) / 手动下注(bet) / 盈亏统计(stats) ---
        content = ttk.Frame(self.battle_tab)
        content.pack(fill="both", expand=True, padx=10, pady=(2, 6))

        # 内容区顶部操作行 (刷新历史/刷新流水, 手机风紧凑按钮)
        op_row = ttk.Frame(content)
        op_row.pack(fill="x", pady=(0, 4))
        self.record_btn = ttk.Button(op_row, text="刷新历史", command=self._refresh_records,
                                     state="disabled", width=8)
        self.record_btn.pack(side="left", padx=(0, 4))
        self.asset_btn = ttk.Button(op_row, text="刷新流水", command=self._refresh_asset_records,
                                    state="disabled", width=8)
        self.asset_btn.pack(side="left")
        self.bets_btn = ttk.Button(op_row, text="我的下注", command=self._refresh_my_bets,
                                   state="disabled", width=8)
        self.bets_btn.pack(side="left", padx=(4, 0))

        # 视图A: 手动下注面板 (Tab 内容, 参考风白卡)
        self.view_bet = ttk.Frame(content)
        bet_card = tk.Frame(self.view_bet, bg=PANEL2, highlightbackground=BORDER,
                            highlightthickness=1, bd=0, padx=10, pady=10)
        bet_card.pack(fill="x")
        row0 = tk.Frame(bet_card, bg=PANEL2)
        row0.pack(fill="x")
        ttk.Label(row0, text="星球:").pack(side="left", padx=(0, 4))
        self.bet_planet_var = tk.StringVar(value="水星")
        planet_names = [p["name"] for p in PLANETS]
        ttk.Combobox(row0, textvariable=self.bet_planet_var, values=planet_names,
                     width=8, state="readonly").pack(side="left")
        ttk.Label(row0, text="金额:").pack(side="left", padx=(10, 4))
        self.bet_amount_var = tk.StringVar(value="1.0")
        ttk.Entry(row0, textvariable=self.bet_amount_var, width=8).pack(side="left")
        self.bet_btn = ttk.Button(row0, text="下注", command=self._place_bet,
                                  state="disabled", style="Accent.TButton")
        self.bet_btn.pack(side="left", padx=(12, 0))
        self.bet_result_var = tk.StringVar(value="登录后可用")
        ttk.Label(bet_card, textvariable=self.bet_result_var, foreground=SUB,
                  font=(FONT_FAMILY, 9)).pack(anchor="w", pady=(6, 0))
        ttk.Label(bet_card, text="提示: 下注金额为晶体, 开奖后自动结算",
                  foreground=SUB, font=(FONT_FAMILY, 8)).pack(anchor="w")

        # 视图B: 参与记录 (6列表格, 参考风)
        self.view_history = ttk.Frame(content)
        self.record_tree = ttk.Treeview(
            self.view_history, columns=("period", "bet", "boom", "join", "gain", "result"),
            show="headings", height=14, selectmode="browse")
        vsb = ttk.Scrollbar(self.view_history, orient="vertical", command=self.record_tree.yview)
        self.record_tree.configure(yscrollcommand=vsb.set)
        heads = [("period", "期号"), ("bet", "下注"), ("boom", "爆炸"),
                 ("join", "参与"), ("gain", "获得"), ("result", "结果")]
        for cid, txt in heads:
            self.record_tree.heading(cid, text=txt)
            self.record_tree.column(cid, width=56, anchor="center", stretch=True)
        self.record_tree.column("boom", width=74, anchor="center")
        for pid in range(1, 6):
            self.record_tree.tag_configure(f"planet_{pid}", foreground=PLANET_COLORS[pid])
        self.record_tree.tag_configure("muted", foreground=SUB)
        self.record_tree.tag_configure("won", foreground=OK)
        self.record_tree.tag_configure("lost", foreground=BAD)
        self.record_tree.tag_configure("running", foreground=ACCENT)
        self.record_tree.tag_configure("skipped", foreground="#E6A23C")  # 跳过下注 (橙色醒目)
        self.record_tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self._records_mode = "history"

        # 视图C: 实时走势 (每期大色块, 最新在顶部, 可滚动)
        self.view_live = ttk.Frame(content)
        self.live_canvas = tk.Canvas(self.view_live, bg=PANEL2, highlightthickness=1,
                                     highlightbackground=BORDER)
        self.live_vsb = ttk.Scrollbar(self.view_live, orient="vertical", command=self.live_canvas.yview)
        self.live_canvas.configure(yscrollcommand=self.live_vsb.set)
        self.live_canvas.pack(side="left", fill="both", expand=True)
        self.live_vsb.pack(side="right", fill="y")
        self.live_canvas.bind("<MouseWheel>",
                              lambda e: self.live_canvas.yview_scroll(-int(e.delta / 120), "units"))
        self._live_items = []  # [(round_id, rooms, canvas_rect_ids)]

        # 视图D: 盈亏统计 (各星球次数/频率/占比, 可滚动)
        self.view_stats = ttk.Frame(content)
        self.stats_canvas = tk.Canvas(self.view_stats, bg=PANEL2, highlightthickness=1,
                                      highlightbackground=BORDER)
        self.stats_vsb = ttk.Scrollbar(self.view_stats, orient="vertical", command=self.stats_canvas.yview)
        self.stats_canvas.configure(yscrollcommand=self.stats_vsb.set)
        self.stats_canvas.pack(side="left", fill="both", expand=True)
        self.stats_vsb.pack(side="right", fill="y")
        self.stats_canvas.bind("<MouseWheel>",
                               lambda e: self.stats_canvas.yview_scroll(-int(e.delta / 120), "units"))

    def _build_settings_tab(self):
        """设置页: AI 自动下注的接口/参数/提示词配置 (启用开关在竞技场页)"""
        cfg = self.storage

        # --- 顶部说明 ---
        tip = ttk.Frame(self.settings_tab, padding=(10, 6))
        tip.pack(fill="x")
        ttk.Label(tip, text="AI 自动下注的启用开关在「竞技场」页，本页配置接口与下注参数。",
                  foreground=SUB, font=(FONT_FAMILY, 9)).pack(anchor="w")

        # --- 接口配置 ---
        api_frame = ttk.LabelFrame(self.settings_tab, text="接口配置 (OpenAI 兼容)", padding=(10, 8))
        api_frame.pack(fill="x", padx=10, pady=4)
        api_frame.columnconfigure(1, weight=1)

        self.ai_base_url_var = tk.StringVar(value=cfg.get("ai_base_url", "https://api.openai.com/v1"))
        ttk.Label(api_frame, text="API 地址:").grid(row=0, column=0, sticky="e", padx=(0, 8), pady=3)
        ttk.Entry(api_frame, textvariable=self.ai_base_url_var).grid(
            row=0, column=1, columnspan=3, sticky="ew", pady=3)

        self.ai_api_key_var = tk.StringVar(value=cfg.get("ai_api_key", ""))
        ttk.Label(api_frame, text="API Key:").grid(row=1, column=0, sticky="e", padx=(0, 8), pady=3)
        ttk.Entry(api_frame, textvariable=self.ai_api_key_var, show="*").grid(
            row=1, column=1, columnspan=3, sticky="ew", pady=3)

        self.ai_model_var = tk.StringVar(value=cfg.get("ai_model", "gpt-4o-mini"))
        ttk.Label(api_frame, text="模型:").grid(row=2, column=0, sticky="e", padx=(0, 8), pady=3)
        ttk.Entry(api_frame, textvariable=self.ai_model_var, width=24).grid(
            row=2, column=1, sticky="w", pady=3)
        ttk.Button(api_frame, text="测试连接", command=self._test_ai_conn).grid(
            row=2, column=2, padx=8)
        ttk.Label(api_frame, text="兼容 OpenAI/DeepSeek/通义/Moonshot 等",
                  foreground=SUB, font=(FONT_FAMILY, 8)).grid(
            row=2, column=3, sticky="w")

        self.ai_max_tokens_var = tk.StringVar(value=str(cfg.get_int("ai_max_tokens", 4096)))
        ttk.Label(api_frame, text="Max Tokens:").grid(row=3, column=0, sticky="e", padx=(0, 8), pady=3)
        ttk.Entry(api_frame, textvariable=self.ai_max_tokens_var, width=10).grid(
            row=3, column=1, sticky="w", pady=3)
        ttk.Label(api_frame, text="单次响应上限; 推理模型思考占 token 多, 输出被截断时调大",
                  foreground=SUB, font=(FONT_FAMILY, 8)).grid(
            row=3, column=2, columnspan=2, sticky="w", pady=3)

        self.ai_retry_var = tk.StringVar(value=str(cfg.get_int("ai_retry", 2)))
        ttk.Label(api_frame, text="网络重试:").grid(row=4, column=0, sticky="e", padx=(0, 8), pady=3)
        ttk.Entry(api_frame, textvariable=self.ai_retry_var, width=6).grid(
            row=4, column=1, sticky="w", pady=3)
        ttk.Label(api_frame, text="连接中断/超时/5xx 自动重试次数 (0=不重试)",
                  foreground=SUB, font=(FONT_FAMILY, 8)).grid(
            row=4, column=2, columnspan=2, sticky="w", pady=3)

        # --- 下注参数 ---
        bet_cfg = ttk.LabelFrame(self.settings_tab, text="下注参数", padding=(10, 8))
        bet_cfg.pack(fill="x", padx=10, pady=4)

        self.ai_stake_var = tk.StringVar(value=str(cfg.get_float("ai_stake", 1.0)))
        ttk.Label(bet_cfg, text="下注金额:").pack(side="left")
        ttk.Entry(bet_cfg, textvariable=self.ai_stake_var, width=8).pack(side="left", padx=(2, 4))
        ttk.Label(bet_cfg, text="AI 只选房间, 金额以此处为准",
                  foreground=SUB, font=(FONT_FAMILY, 8)).pack(side="left", padx=(0, 8))

        self.ai_advance_var = tk.StringVar(value=str(cfg.get_int("ai_advance_seconds", 5)))
        ttk.Label(bet_cfg, text="截止提前(秒):").pack(side="left")
        ttk.Entry(bet_cfg, textvariable=self.ai_advance_var, width=6).pack(side="left", padx=(2, 14))

        self.ai_history_var = tk.StringVar(value=str(cfg.get_int("ai_history_count", 20)))
        ttk.Label(bet_cfg, text="历史期数:").pack(side="left")
        ttk.Entry(bet_cfg, textvariable=self.ai_history_var, width=6).pack(side="left", padx=(2, 14))

        self.ai_timeout_var = tk.StringVar(value=str(cfg.get_int("ai_timeout", 40)))
        ttk.Label(bet_cfg, text="请求超时(秒):").pack(side="left")
        ttk.Entry(bet_cfg, textvariable=self.ai_timeout_var, width=6).pack(side="left", padx=(2, 0))

        # --- 下注策略 (AI 关闭时生效; pattern=本地学习算法, 默认) ---
        fixed_cfg = ttk.LabelFrame(self.settings_tab, text="下注策略 (AI 关闭时生效)", padding=(10, 8))
        fixed_cfg.pack(fill="x", padx=10, pady=4)
        strategy_val = cfg.get_str("battle_strategy", "pattern")
        if strategy_val not in ("pattern", "fixed", "follow_dragon", "follow_explosion", "random"):
            strategy_val = "pattern"
        self.bet_strategy_var = tk.StringVar(value=strategy_val)
        ttk.Label(fixed_cfg, text="策略:").pack(side="left")
        ttk.Combobox(fixed_cfg, textvariable=self.bet_strategy_var, state="readonly",
                     values=["pattern", "fixed", "follow_dragon", "follow_explosion", "random"],
                     width=15).pack(side="left", padx=(2, 14))
        fp_id = cfg.get_int("battle_fixed_planet", 0)
        fp_name = PLANETS[fp_id]["name"] if 0 <= fp_id < len(PLANETS) else PLANETS[0]["name"]
        self.bet_fixed_planet_var = tk.StringVar(value=fp_name)
        ttk.Label(fixed_cfg, text="固定星球:").pack(side="left")
        ttk.Combobox(fixed_cfg, textvariable=self.bet_fixed_planet_var, state="readonly",
                     values=[p["name"] for p in PLANETS], width=6).pack(side="left", padx=(2, 14))
        self.bet_fixed_stake_var = tk.StringVar(value=str(cfg.get_float("battle_stake", 1.0)))
        ttk.Label(fixed_cfg, text="下注金额:").pack(side="left")
        ttk.Entry(fixed_cfg, textvariable=self.bet_fixed_stake_var, width=8).pack(side="left", padx=(2, 14))
        self.pattern_min_gap_var = tk.StringVar(value=str(cfg.get_float("pattern_min_gap", 0.0)))
        ttk.Label(fixed_cfg, text="算法最小差距:").pack(side="left")
        ttk.Entry(fixed_cfg, textvariable=self.pattern_min_gap_var, width=5).pack(side="left", padx=(2, 14))
        ttk.Label(fixed_cfg,
                  text="pattern=本地持续学习算法, 从历史规律实时选最安全房间, 零延迟; 最小差距设0=每期必下, 设大则把握不足时跳过",
                  foreground=SUB, font=(FONT_FAMILY, 8)).pack(side="left")

        # --- 未中跳期 (v5): 上期未中 → 随机跳过 1~3 个期数再自动下注 ---
        skip_cfg = ttk.LabelFrame(self.settings_tab, text="未中跳期 (上期未中自动跳过随机期数再下注)",
                                  padding=(10, 8))
        skip_cfg.pack(fill="x", padx=10, pady=4)
        self.skip_after_loss_var = tk.BooleanVar(
            value=cfg.get_bool("run_skip_after_loss_enabled", False))
        ttk.Checkbutton(skip_cfg, text="启用",
                        variable=self.skip_after_loss_var).pack(side="left")
        ttk.Label(skip_cfg, text="随机跳过期数:").pack(side="left", padx=(14, 2))
        self.skip_after_loss_min_var = tk.StringVar(
            value=str(cfg.get_int("run_skip_after_loss_min", 1)))
        ttk.Spinbox(skip_cfg, from_=1, to=5, textvariable=self.skip_after_loss_min_var,
                    width=4).pack(side="left")
        ttk.Label(skip_cfg, text="~").pack(side="left", padx=2)
        self.skip_after_loss_max_var = tk.StringVar(
            value=str(cfg.get_int("run_skip_after_loss_max", 3)))
        ttk.Spinbox(skip_cfg, from_=1, to=5, textvariable=self.skip_after_loss_max_var,
                    width=4).pack(side="left")
        ttk.Label(skip_cfg,
                  text="期 (每期未中后从范围内随机取一个数, 期间自动不下注)",
                  foreground=SUB, font=(FONT_FAMILY, 8)).pack(side="left", padx=(10, 0))

        # --- 提示词模板 (可选) ---
        prompt_frame = ttk.LabelFrame(self.settings_tab, text="提示词模板 (可选, 留空使用内置)", padding=(10, 8))
        prompt_frame.pack(fill="both", expand=True, padx=10, pady=4)
        self.ai_prompt_text = scrolledtext.ScrolledText(
            prompt_frame, height=7, font=("Consolas", 9), bg=PANEL2, fg=TEXT,
            insertbackground=TEXT, selectbackground="#d5dcf0")
        self.ai_prompt_text.pack(fill="both", expand=True)
        self.ai_prompt_text.insert("1.0", cfg.get("ai_prompt", ""))
        ttk.Label(prompt_frame,
                  text="内置模板会自动注入 {history} 与 {pools} 占位; 自定义模板需保留这两个占位符",
                  foreground=SUB, font=(FONT_FAMILY, 8)).pack(anchor="w", pady=(4, 0))

        # --- 底部: 保存 + 状态 + 说明 ---
        bottom = ttk.Frame(self.settings_tab, padding=(10, 6))
        bottom.pack(fill="x")
        ttk.Button(bottom, text="保存配置", command=self._save_ai_config,
                   style="Accent.TButton").pack(side="left")
        self.ai_status_var = tk.StringVar(value="")
        ttk.Label(bottom, textvariable=self.ai_status_var, foreground=SUB).pack(side="left", padx=8)
        ttk.Label(bottom,
                  text="每期开始自动把最近N期历史+各房间池发给 AI; 倒计时结束前未返回则跳过本期",
                  foreground=SUB, font=(FONT_FAMILY, 8)).pack(side="right")

        self.after(2000, self._refresh_ai_status)
        self.after(1000, self._poll_bet_notify)

    def _sync_auto_bet_btn(self):
        """自动下注开关按钮样式: 绿=已开启, 灰=已关闭"""
        try:
            on = bool(self.auto_bet_enabled_var.get())
            self.auto_bet_btn.config(
                text="自动下注: 已开启 ●" if on else "自动下注: 已关闭 ○",
                bg=OK if on else "#7F8C8D",
                fg="white", activebackground=OK if on else "#7F8C8D", activeforeground="white")
        except Exception:  # noqa: BLE001
            pass

    def _toggle_bet_strategy(self):
        """自动下注策略快捷切换: 算法(pattern) <-> 随机(random), 点击即生效并写配置"""
        try:
            cur = self.storage.get_str("battle_strategy", "pattern")
            nxt = "random" if cur == "pattern" else "pattern"
            self.storage.set("battle_strategy", nxt)
            # 同步设置页策略下拉框显示
            try:
                if hasattr(self, "bet_strategy_var") and self.bet_strategy_var.get() != nxt:
                    self.bet_strategy_var.set(nxt)
            except Exception:  # noqa: BLE001
                pass
            self._log(f"自动下注策略切换: {cur} -> {nxt}")
            self.status_var.set(f"策略已切换: {nxt}")
            self._sync_strategy_btn()
        except Exception as e:  # noqa: BLE001
            logger.warning("切换策略失败: %s", e)

    def _sync_strategy_btn(self):
        """策略按钮样式与文案: 蓝=算法(pattern), 橙=随机(random)"""
        try:
            cur = self.storage.get_str("battle_strategy", "pattern")
            is_alg = cur == "pattern"
            self.strategy_btn.config(
                text="策略: 算法" if is_alg else "策略: 随机",
                bg=ACCENT if is_alg else "#E67E22",
                fg="white", activebackground=ACCENT if is_alg else "#E67E22",
                activeforeground="white")
        except Exception:  # noqa: BLE001
            pass

    def _sync_ai_bet_btn(self):
        """AI 分析开关按钮样式: 蓝=已开启, 灰=已关闭"""
        try:
            on = bool(self.ai_enabled_var.get())
            self.ai_bet_btn.config(
                text="AI分析: 已开启 ●" if on else "AI分析: 已关闭 ○",
                bg=ACCENT if on else "#7F8C8D",
                fg="white", activebackground=ACCENT if on else "#7F8C8D", activeforeground="white")
        except Exception:  # noqa: BLE001
            pass

    def _stop_auto_bet(self):
        """「停止」按钮: 关闭自动下注总开关 + AI 开关 (下一期生效)"""
        try:
            self.auto_bet_enabled_var.set(False)
            self.storage.set("auto_bet_enabled", False)
            self.ai_enabled_var.set(False)
            self.storage.set("ai_bet_enabled", False)
            self.battle._auto_bet_stopped = True
            self.ai_status_var.set("已手动停止自动下注")
            self._log("已手动停止自动下注 (下一期不再自动下注)")
            self.status_var.set("已停止自动下注")
            self._sync_auto_bet_btn()
            self._sync_ai_bet_btn()
        except Exception:  # noqa: BLE001
            pass

    def _toggle_auto_bet(self):
        """自动下注总开关按钮: 开启=按当前策略自动下注 (默认本地学习算法, AI 可选), 关闭=全部暂停"""
        enabled = not bool(self.auto_bet_enabled_var.get())
        self.auto_bet_enabled_var.set(enabled)
        self.storage.set("auto_bet_enabled", enabled)
        if enabled:
            self.battle._auto_bet_stopped = False  # 解除「停止」按钮的临时停止
            if not self.battle._running:
                self.battle.start()
            # AI 开关由用户单独控制, 不再强制联动; 默认走本地学习算法 (pattern)
            if self.storage.get_bool("ai_bet_enabled"):
                self.ai_status_var.set("自动下注已开启 (AI 分析, 下期生效)")
            else:
                strategy = self.storage.get_str("battle_strategy", "pattern")
                self.ai_status_var.set(f"自动下注已开启 (策略: {strategy}, 下期生效)")
            self._log(f"自动下注总开关已开启 (strategy={self.storage.get_str('battle_strategy', 'pattern')})")
        else:
            self.ai_status_var.set("自动下注已关闭 (AI/固定策略均暂停)")
            self._log("自动下注总开关已关闭 (AI/固定策略均暂停自动下注)")
        self._sync_auto_bet_btn()
        self._sync_ai_bet_btn()

    def _toggle_ai_bet(self):
        """AI 分析开关按钮: 立即保存并确保竞技场推送监听已注册"""
        enabled = not bool(self.ai_enabled_var.get())
        self.ai_enabled_var.set(enabled)
        self.storage.set("ai_bet_enabled", enabled)
        if enabled:
            # AI 自动下注依赖「自动下注」总开关: 未开启时自动打开
            if not self.storage.get_bool("auto_bet_enabled"):
                self.auto_bet_enabled_var.set(True)
                self.storage.set("auto_bet_enabled", True)
                self.battle._auto_bet_stopped = False
                self._log("已自动开启「自动下注」总开关 (AI 自动下注的前置条件)")
            # 确保事件监听已注册 (登录成功已调用, 这里兜底)
            if not self.battle._running:
                self.battle.start()
            self.ai_status_var.set("AI 自动下注已启用 (下期生效)")
            self._log("AI 自动下注已启用 (每期自动决策)")
        else:
            self.ai_status_var.set("AI 自动下注已停用")
            self._log("AI 自动下注已停用")
        self._sync_auto_bet_btn()
        self._sync_ai_bet_btn()

    def _save_ai_config(self):
        """保存 AI 下注配置到 config.json (立即生效, 下期决策读取最新配置)"""
        try:
            stake = float(self.ai_stake_var.get())
            advance = int(self.ai_advance_var.get())
            history = int(self.ai_history_var.get())
            timeout = int(self.ai_timeout_var.get())
            max_tokens = int(self.ai_max_tokens_var.get())
            retry = int(self.ai_retry_var.get())
            fixed_stake = float(self.bet_fixed_stake_var.get())
            min_gap = float(self.pattern_min_gap_var.get())
            if not (0.1 <= stake <= 1000) or not (0.1 <= fixed_stake <= 1000):
                raise ValueError("金额需在 0.1~1000")
            if advance < 0 or history < 1 or timeout < 1:
                raise ValueError("参数需为正数")
            if max_tokens < 256:
                raise ValueError("Max Tokens 不能小于 256")
            if retry < 0 or retry > 5:
                raise ValueError("网络重试次数需在 0~5")
            if not (0.0 <= min_gap <= 1.0):
                raise ValueError("算法最小差距需在 0~1")
        except ValueError as e:
            messagebox.showerror("配置错误", f"{e}")
            return
        fixed_planet = next((p["id"] for p in PLANETS if p["name"] == self.bet_fixed_planet_var.get()), 0)
        self.storage.update({
            "ai_bet_enabled": bool(self.ai_enabled_var.get()),
            "ai_base_url": self.ai_base_url_var.get().strip(),
            "ai_api_key": self.ai_api_key_var.get().strip(),
            "ai_model": self.ai_model_var.get().strip(),
            "ai_stake": stake,
            "ai_advance_seconds": advance,
            "ai_history_count": history,
            "ai_timeout": timeout,
            "ai_max_tokens": max_tokens,
            "ai_retry": retry,
            "ai_prompt": self.ai_prompt_text.get("1.0", "end").strip(),
            "battle_strategy": self.bet_strategy_var.get().strip() or "pattern",
            "pattern_min_gap": min_gap,
            "battle_fixed_planet": fixed_planet,
            "battle_stake": fixed_stake,
            # v5: 未中跳期
            "run_skip_after_loss_enabled": bool(self.skip_after_loss_var.get()),
            "run_skip_after_loss_min": max(1, int(self.skip_after_loss_min_var.get() or 1)),
            "run_skip_after_loss_max": max(1, int(self.skip_after_loss_max_var.get() or 3)),
        })
        # 若已启用且监听未注册则注册 (兜底, 确保自动下注触发)
        if self.ai_enabled_var.get() and not self.battle._running:
            self.battle.start()
        self.ai_status_var.set("配置已保存 (下期决策生效)")
        self._log("AI 下注配置已保存")

    def _test_ai_conn(self):
        """后台线程测试 OpenAI 兼容接口连通性"""
        self._save_ai_config()
        self.ai_status_var.set("测试中...")
        self._log("AI 接口测试中...")

        def worker():
            result = self.battle.ai_advisor.test_connection()
            self.after(0, lambda: self._show_ai_test(result))

        threading.Thread(target=worker, daemon=True).start()

    def _show_ai_test(self, result: dict):
        if result.get("ok"):
            self.ai_status_var.set(f"连接成功: {result['reply']}")
            self._log(f"AI 接口测试成功: {result['reply']}")
        else:
            self.ai_status_var.set(f"连接失败: {result.get('error')}")
            self._log(f"AI 接口测试失败: {result.get('error')}")

    def _refresh_ai_status(self):
        """每 2 秒刷新最近一次 AI 决策状态"""
        try:
            if not self.winfo_exists():
                return
            if not self.storage.get_bool("auto_bet_enabled"):
                self.ai_last_var.set("自动下注未开启 (请先打开「自动下注」开关)")
            else:
                d = getattr(self.battle, "ai_last_decision", None)
                if d:
                    if d.get("skipped"):
                        self.ai_last_var.set(f"最近决策: 跳过 ({d.get('reason')})")
                    else:
                        rid = d.get("room")
                        name = PLANET_NAMES.get(rid, rid)
                        self.ai_last_var.set(
                            f"最近决策: 房间{rid} {name} · 金额{d.get('amount')} · {d.get('reason')}")
            self.after(2000, self._refresh_ai_status)
        except Exception:  # noqa: BLE001
            pass

    def _poll_bet_notify(self):
        """每 1 秒轮询最近下注, 下注动作发生即显示星球+金额 (固定/AI/手动统一)"""
        try:
            if not self.winfo_exists():
                return
            n = getattr(self.battle, "last_bet_notify", None)
            if isinstance(n, dict):
                ts = n.get("ts")
                if ts != getattr(self, "_last_bet_notify_ts", None):
                    self._last_bet_notify_ts = ts
                    if n.get("ok") is False:
                        self.bet_notify_var.set(f"下注被拒: {n.get('msg', '')}")
                        self.bet_notify_lbl.config(fg="#E74C3C")
                    elif n.get("ok") is None:
                        # 请求已发出但服务器未确认 (超时/结算中): 明确提示, 不谎报成交
                        self.bet_notify_var.set(f"下注未确认: {n.get('msg', '')}")
                        self.bet_notify_lbl.config(fg="#E67E22")
                    else:
                        pid = n.get("planet_id")
                        name = n.get("name") or PLANET_NAMES.get(
                            (pid + 1) if isinstance(pid, int) else None, "--")
                        amt = n.get("amount")
                        amt_txt = f"{amt:g}" if isinstance(amt, (int, float)) else "--"
                        rnd = n.get("round")
                        if rnd is not None:
                            self.bet_notify_var.set(f"{name} x{amt_txt} · 第{rnd}期")
                        else:
                            self.bet_notify_var.set(f"{name} x{amt_txt}")
                        self.bet_notify_lbl.config(fg=OK)
                    # 本期下注 → 立即刷新下注历史表格 (显示本期下注星球+金额)
                    try:
                        if getattr(self, "_view_var", None) and self._view_var.get() == "history":
                            self._fill_records_text()
                    except Exception:  # noqa: BLE001
                        pass
                self.after(1000, self._poll_bet_notify)
        except Exception:  # noqa: BLE001
            pass

    def _build_planet_card(self, parent, idx: int) -> dict:
        """Canvas 星球卡片 (参考风竖屏小卡): 五行底色 + 星球名 + 池金额 + 注数, 当前房间高亮描边"""
        name = PLANETS[idx]["name"]
        pid = idx + 1
        color = PLANET_COLORS.get(pid, SUB)
        bg_color = PLANET_BG.get(pid, PANEL2)
        w, h = 74, 72
        cv = tk.Canvas(parent, width=w, height=h, bg=BG, highlightthickness=0)
        cv.grid(row=0, column=idx, padx=3)
        _round_rect(cv, 2, 2, w - 2, h - 2, 10, fill=bg_color, outline=BORDER, width=1)
        # 星球名 (五行色)
        cv.create_text(w // 2, 17, text=name, fill=color,
                       font=(FONT_FAMILY, 10, "bold"))
        # 池金额 (大字)
        pool_id = cv.create_text(w // 2, 39, text="--", fill=TEXT,
                                 font=(FONT_FAMILY, 12, "bold"))
        # 注数 (小字)
        sub_id = cv.create_text(w // 2, 57, text="", fill=SUB, font=(FONT_FAMILY, 7))
        ring_id = cv.create_rectangle(2, 2, w - 2, h - 2, outline=color, width=2,
                                      state="hidden")
        return {"canvas": cv, "pool_id": pool_id, "sub_id": sub_id,
                "ring_id": ring_id, "room_id": pid, "name": name}

    def _history_entries(self) -> list:
        """合并本地实时结果 + 服务器记录, 按期数去重, 返回旧→新列表"""
        merged = {}
        for r in (getattr(self.battle, "result_history", []) or []):
            if not isinstance(r, dict):
                continue
            rid = r.get("round")
            if rid is None:
                continue
            merged[int(rid)] = r  # 本地结果信息更全, 优先
        for r in (getattr(self.battle, "record_history", []) or []):
            if not isinstance(r, dict):
                continue
            rid = r.get("round_id")
            if rid is None:
                continue
            rid = int(rid)
            if rid not in merged:
                merged[rid] = {"round": rid, "result_rooms": r.get("planets") or []}
        # v8: 服务器"我的下注" (battle.recentrecord) 按期号合并补全爆炸结果。
        # record 接口只返回最近 10 期且部分期爆炸为空 (服务器无该期记录);
        # recentrecord 覆盖最近 ~30 条下注, field8 含该期爆炸结果 → 补全"无数据"期。
        for r in (getattr(self.battle, "recent_records", []) or []):
            if not isinstance(r, dict):
                continue
            rid = r.get("round")
            if rid is None:
                continue
            rid = int(rid)
            boom = r.get("boom_rooms") or []
            if rid in merged:
                entry = merged[rid]
                if not (entry.get("result_rooms") or entry.get("result_room")):
                    if boom:
                        entry["result_rooms"] = list(boom)
            else:
                merged[rid] = {"round": rid, "result_rooms": list(boom)}
        items = sorted(merged.items(), key=lambda kv: kv[0])
        return [v for _, v in items][-100:]

    def _make_capsule_tab(self, parent, text, selected=False, command=None):
        """胶囊 Tab (参考风: 选中蓝底白字圆角, 未选透明灰字)"""
        font = (FONT_FAMILY, 9, "bold")
        w = tkfont.Font(font=font).measure(text) + 24
        cv = tk.Canvas(parent, width=w, height=26, bg=BG, highlightthickness=0)
        rect = _round_rect(cv, 1, 1, w - 1, 25, 12,
                           fill=ACCENT if selected else BG, outline="")
        txt = cv.create_text(w // 2, 13, text=text,
                             fill="#ffffff" if selected else SUB, font=font)
        cv.rect_id = rect
        cv.txt_id = txt

        def _set_state(on):
            cv.itemconfig(cv.rect_id, fill=ACCENT if on else BG)
            cv.itemconfig(cv.txt_id, fill="#ffffff" if on else SUB)

        def _click(e):
            if command:
                command()

        cv.bind("<Button-1>", _click)
        cv._set_state = _set_state
        return cv

    def _switch_page(self, idx: int):
        """底部导航切换页面: 0=我的(农场) 1=首页(竞技场) 2=自动化(设置) 3=数据(日志)"""
        pages = [self.farm_tab, self.battle_tab, self.settings_tab, self.log_tab]
        for p in pages:
            p.pack_forget()
        if 0 <= idx < len(pages):
            pages[idx].pack(fill="both", expand=True)
        # v4 风控修复: 记录当前页面 (竞技场页时 _refresh_farm 将直接跳过)
        self._current_page = idx
        # 导航高亮: 选中项图标+文字变主蓝
        for cell, icon_lbl, name_lbl, pid in self._nav_btns:
            active = (pid == idx)
            icon_lbl.config(fg=ACCENT if active else SUB)
            name_lbl.config(fg=ACCENT if active else SUB)
        if idx == 0:
            self._refresh_farm()

    def _switch_view(self):
        """切换内容区视图: live(实时走势) / history(参与记录) / bet(手动下注) / stats(盈亏统计)"""
        v = self._view_var.get()
        self.view_history.pack_forget()
        self.view_live.pack_forget()
        self.view_bet.pack_forget()
        self.view_stats.pack_forget()
        for cv, val in self._capsule_tabs:
            cv._set_state(val == v)
        if v == "history":
            self.view_history.pack(fill="both", expand=True)
            self._fill_records_text()
        elif v == "live":
            self.view_live.pack(fill="both", expand=True)
            self._render_live_view()
        elif v == "bet":
            self.view_bet.pack(fill="both", expand=True)
        elif v == "stats":
            self.view_stats.pack(fill="both", expand=True)
            self._render_stats_view()

    def _refresh_current_view(self):
        """根据当前选中视图刷新内容"""
        v = self._view_var.get()
        if v == "history":
            self._fill_records_text()
        elif v == "live":
            self._render_live_view()
        elif v == "stats":
            self._render_stats_view()

    def _render_live_view(self):
        """实时统计: 每期一个大色块, 最新在顶部, 星球名+期数明显标注, 可滚动查看全部"""
        cv = self.live_canvas
        cv.delete("all")
        cv.yview_moveto(0)
        entries = self._history_entries()
        if not entries:
            cv.create_text(200, 100, text="暂无数据 · 登录后点「刷新历史记录」",
                           fill=SUB, font=(FONT_FAMILY, 11))
            cv.configure(scrollregion=(0, 0, 400, 200))
            return
        rev = list(reversed(entries))  # 新→旧
        w = cv.winfo_width() or 600
        row_h = 34
        n = len(rev)
        for i, e in enumerate(rev):
            rid = e.get("round")
            rooms = [p for p in (e.get("result_rooms") or []) if 1 <= p <= 5]
            if not rooms and isinstance(e.get("result_room"), int) and 1 <= e["result_room"] <= 5:
                rooms = [e["result_room"]]
            y = 4 + i * row_h
            if rooms:
                seg_w = (w - 140) / len(rooms)
                for j, p in enumerate(rooms):
                    x0 = 130 + j * seg_w
                    cv.create_rectangle(x0, y, x0 + seg_w - 2, y + row_h - 4,
                                        fill=PLANET_COLORS.get(p, SUB), outline=PANEL2)
                    cv.create_text(x0 + seg_w / 2, y + row_h / 2 - 2,
                                   text=PLANET_NAMES.get(p, str(p)), fill="#ffffff",
                                   font=(FONT_FAMILY, 10, "bold"))
            else:
                cv.create_rectangle(130, y, w - 4, y + row_h - 4,
                                    fill="#e0e0e0", outline=PANEL2)
                cv.create_text((130 + w - 4) / 2, y + row_h / 2 - 2,
                               text="(无数据)", fill=SUB, font=(FONT_FAMILY, 9))
            cv.create_text(8, y + row_h / 2 - 2, text=f"第{rid}期",
                           fill=TEXT, font=(FONT_FAMILY, 9), anchor="w")
        total_h = 4 + n * row_h + 24
        cv.create_text(w / 2, total_h - 14,
                       text=f"最新在顶部 · 共 {n} 期 · 滚轮查看全部",
                       fill=SUB, font=(FONT_FAMILY, 8))
        cv.configure(scrollregion=(0, 0, w, total_h))

    def _render_stats_view(self):
        """近100期统计: 各星球出现次数/频率/占比, 彩色进度条, 可滚动"""
        cv = self.stats_canvas
        cv.delete("all")
        cv.yview_moveto(0)
        entries = self._history_entries()
        if not entries:
            cv.create_text(200, 100, text="暂无数据 · 登录后点「刷新历史记录」",
                           fill=SUB, font=(FONT_FAMILY, 11))
            cv.configure(scrollregion=(0, 0, 400, 200))
            return
        total_rounds = len(entries)
        # 统计各星球出现次数 (一期多星球各计1次)
        counts = {p: 0 for p in range(1, 6)}
        no_data = 0
        for e in entries:
            rooms = [p for p in (e.get("result_rooms") or []) if 1 <= p <= 5]
            if not rooms and isinstance(e.get("result_room"), int) and 1 <= e["result_room"] <= 5:
                rooms = [e["result_room"]]
            if rooms:
                for p in rooms:
                    counts[p] += 1
            else:
                no_data += 1
        total_hits = sum(counts.values()) or 1

        w = cv.winfo_width() or 600
        # 标题
        cv.create_text(w / 2, 18, text=f"近 {total_rounds} 期爆炸星球统计",
                       fill=TEXT, font=(FONT_FAMILY, 13, "bold"))
        # 各星球统计行
        bar_x = 90
        bar_w = w - bar_x - 90
        row_h = 46
        for i, pid in enumerate(range(1, 6)):
            y = 46 + i * row_h
            cnt = counts[pid]
            freq = cnt / total_rounds * 100 if total_rounds else 0
            ratio = cnt / total_hits
            # 星球名
            cv.create_text(10, y + 14, text=PLANET_NAMES[pid], fill=PLANET_COLORS[pid],
                           font=(FONT_FAMILY, 11, "bold"), anchor="w")
            # 进度条背景
            cv.create_rectangle(bar_x, y + 2, bar_x + bar_w, y + 28, fill="#e8ecf4", outline=BORDER)
            # 进度条填充
            fill_w = int(bar_w * ratio)
            if fill_w > 0:
                cv.create_rectangle(bar_x, y + 2, bar_x + fill_w, y + 28,
                                    fill=PLANET_COLORS[pid], outline="")
            # 文字: 次数 + 频率 + 占比
            cv.create_text(bar_x + bar_w + 10, y + 16,
                           text=f"{cnt}次 · 频率 {freq:.1f}% · 占比 {ratio * 100:.0f}%",
                           fill=TEXT, font=(FONT_FAMILY, 10), anchor="w")
        # 底部汇总
        y_bot = 46 + 5 * row_h + 16
        cv.create_text(w / 2, y_bot,
                       text=f"共 {total_rounds} 期 · 爆炸 {total_hits} 次 · 无数据 {no_data} 期",
                       fill=SUB, font=(FONT_FAMILY, 9))
        cv.configure(scrollregion=(0, 0, w, y_bot + 30))

    def _fill_records_text(self):
        """参与记录表格 (参考风 6 列): 期号/下注/爆炸/参与/获得/结果"""
        # 恢复 6 列配置 (流水模式会切换为 4 列)
        self.record_tree.configure(columns=("period", "bet", "boom", "join", "gain", "result"))
        heads = [("period", "期号"), ("bet", "下注"), ("boom", "爆炸"),
                 ("join", "参与"), ("gain", "获得"), ("result", "结果")]
        for cid, txt in heads:
            self.record_tree.heading(cid, text=txt)
            self.record_tree.column(cid, width=56, anchor="center", stretch=True)
        self.record_tree.column("boom", width=74, anchor="center")
        self.record_tree.delete(*self.record_tree.get_children())
        self._records_mode = "history"
        entries = self._history_entries()
        if not entries:
            self.record_tree.insert("", "end",
                                    values=("--", "--", "暂无历史记录 · 登录后刷新拉取", "--", "--", ""),
                                    tags=("muted",))
            return
        def _nint(v):
            try:
                return int(v)
            except (TypeError, ValueError):
                return v
        bet_map = {_nint(b.get("round")): b for b in getattr(self.battle, "bet_history", [])}
        settle_map = {_nint(s.get("round")): s for s in getattr(self.battle, "settlements", [])}
        # v8: 服务器"我的下注" (recentrecord) 按期号对应 — 内存 bet_history 重启即丢,
        # 用接口返回的下注星球/金额/中奖状态补全参与记录 (星球编号 1-5, 与 APK n0 枚举一致)
        recent_map = {_nint(r.get("round")): r for r in
                      (getattr(self.battle, "recent_records", []) or [])}
        # 已下注但未开奖的期 (如本期) → 也要显示在下注历史中 (结果列保持"进行中")
        bet_list = getattr(self.battle, "bet_history", []) or []
        skip_map = {_nint(s.get("round")): s.get("reason", "跳过")
                    for s in getattr(self.battle, "skip_history", [])}
        known = {_nint(e.get("round")) for e in entries}
        for b in reversed(bet_list):
            r = _nint(b.get("round"))
            if r is not None and r not in known:
                entries.append({"round": r, "result_rooms": []})
                known.add(r)
        # 算法/AI 跳过下注的期 → 也显示出来 (让用户明确知道本期未下注及原因)
        for s in reversed(getattr(self.battle, "skip_history", []) or []):
            r = _nint(s.get("round"))
            if r is not None and r not in known:
                entries.append({"round": r, "result_rooms": [], "skipped": True,
                                "skip_reason": s.get("reason", "跳过")})
                known.add(r)
        for e in reversed(entries[-30:]):  # 新→旧
            rid = _nint(e.get("round"))
            # 跳过下注的期: 显式显示"跳过"及原因 (橙色)
            skip_reason = skip_map.get(rid)
            if skip_reason and not bet_map.get(rid) and not recent_map.get(rid):
                boom_txt = (skip_reason[:7] + "…") if len(skip_reason) > 7 else skip_reason
                self.record_tree.insert("", "end",
                                        values=(rid, "--", boom_txt, "--", "--", "跳过"),
                                        tags=("skipped",))
                continue
            rooms = [p for p in (e.get("result_rooms") or []) if 1 <= p <= 5]
            if not rooms and isinstance(e.get("result_room"), int) and 1 <= e["result_room"] <= 5:
                rooms = [e["result_room"]]
            boom = " / ".join(PLANET_NAMES.get(p, str(p)) for p in rooms) or "--"
            bet = bet_map.get(rid)
            settle = settle_map.get(rid)
            recent = recent_map.get(rid)
            if not bet and recent:
                # v8: 内存 bet_history 缺失 (重启/非本会话下注) → 用服务器下注记录补,
                # 星球编号 1-5 (APK n0 枚举) 转 0-4 下标与 bet_history 一致
                rpid = recent.get("planet_id")
                bet = {"round": rid,
                       "planet_id": (rpid - 1) if isinstance(rpid, int) else None,
                       "amount": recent.get("amount"),
                       "won": recent.get("won"),
                       "multiplier": recent.get("multiplier"),
                       "from_recent": True}
            # bet_history 的 planet_id 是 0-4 (星球下标), 房间号 = +1 (1-5)
            bet_room = (bet.get("planet_id") + 1) if bet and isinstance(bet.get("planet_id"), int) else None
            bet_name = PLANET_NAMES.get(bet_room, "--") if bet_room else "--"
            # 下注列显示 星球+金额 (如 "金星 1.2")
            if bet and bet_room:
                bet_amt = bet.get("amount")
                bet_txt = f"{bet_name} {bet_amt:g}" if isinstance(bet_amt, (int, float)) else bet_name
            else:
                bet_txt = "--"
            join = str(len(rooms)) if rooms else "--"
            has_boom = bool(rooms)  # 该期是否已有开奖结果
            # 有真实下注的结算才展示盈亏; stake<=0 的旧脏结算与无结算的历史
            # 遗留期数统一视为"未参与", 不再误显示"进行中"
            has_stake = bool(settle) and (settle.get("stake") or 0) > 0
            if has_stake:
                # estimated=True 表示无个人明细的推算值 (f15 语义未确认), 加 ~ 提示
                tilde = "~" if settle.get("estimated") else ""
                gain = f"{tilde}{settle['profit']:+.4g}"
                result = "中奖" if settle["won"] else "未中"
                tag = "won" if settle["won"] else "lost"
            elif recent and isinstance(recent.get("won"), bool):
                # v8: 重启后本地结算缺失 → 用服务器下注记录的中奖状态/倍数展示
                m, amt = recent.get("multiplier"), recent.get("amount")
                if recent["won"]:
                    if isinstance(m, (int, float)) and isinstance(amt, (int, float)):
                        gain = f"+{amt * (m - 1):.4g}"
                    else:
                        gain = "+"
                    result, tag = "中奖", "won"
                else:
                    gain = f"-{amt:g}" if isinstance(amt, (int, float)) else "--"
                    result, tag = "未中", "lost"
            elif has_boom:
                gain = "--"
                result = "未参与"
                tag = "muted"
            else:
                gain = "--"
                result = "进行中"
                tag = "running"
            self.record_tree.insert("", "end",
                                    values=(rid, bet_txt, boom, join, gain, result),
                                    tags=(tag,))

    def _update_boom_stats(self):
        """刷新 100期爆炸统计横条 (5 星球次数)"""
        try:
            entries = self._history_entries()
            counts = {p: 0 for p in range(1, 6)}
            for e in entries:
                rooms = [p for p in (e.get("result_rooms") or []) if 1 <= p <= 5]
                if not rooms and isinstance(e.get("result_room"), int) and 1 <= e["result_room"] <= 5:
                    rooms = [e["result_room"]]
                for p in rooms:
                    counts[p] += 1
            for pid, var in self.boom_labels.items():
                var.set(str(counts[pid]) if counts[pid] else "--")
        except Exception:  # noqa: BLE001
            pass

    # ====== 竞技场操作 ======

    def _on_room_push(self, data: dict):
        """房间推送 (接收线程) -> 解析房间池 -> 主线程更新显示"""
        try:
            self.battle._on_room_list_push(data)
            self.after(0, lambda: self._render_room_pools())
        except Exception:  # noqa: BLE001
            pass

    def _on_asset_change(self, data: dict):
        """晶体/钥匙余额变化推送 (接收线程) -> 主线程更新余额显示
        抓包实测: field1=晶体余额, field2=钥匙余额 (与登录响应 field13/14 对应)
        同时同步到 auth 余额缓存: battle 余额校验直接读这里,
        避免自动流程主动调 fast_login (服务器风控踢线)。"""
        try:
            crystal = data.get(1) if isinstance(data, dict) else None
            key = data.get(2)
            if isinstance(crystal, (int, float)):
                try:
                    self.auth.balance_crystal = crystal
                    if isinstance(key, (int, float)):
                        self.auth.balance_key = key
                except Exception:  # noqa: BLE001
                    pass
                self.after(0, lambda: self._set_balance(crystal, key))
        except Exception:  # noqa: BLE001
            pass

    def _set_balance(self, crystal, key=None):
        """更新余额显示: 顶部栏晶体短格式 + 盈亏卡完整金额"""
        try:
            self._crystal_amount = crystal
            self._key_amount = key
            c_txt = f"{crystal:g}" if isinstance(crystal, (int, float)) else "--"
            k_txt = f"{key:g}" if isinstance(key, (int, float)) else "--"
            self.crystal_var.set(f"💎 {c_txt}")
            if hasattr(self, "balance_key_var"):
                self.balance_key_var.set(f"钥匙 {k_txt}")
            self._update_balance_card()
        except Exception:  # noqa: BLE001
            pass

    def _update_balance_card(self):
        """刷新盈亏余额卡: 晶体余额 / 今日总盈亏 / 本次自动盈亏 + 结算统计"""
        try:
            crystal = getattr(self, "_crystal_amount", None)
            if isinstance(crystal, (int, float)):
                self.balance_crystal_var.set(f"{crystal:g}")
            st = self.battle.get_settlement_stats()
            net = st.get("total_profit", 0)
            self.balance_profit_var.set(f"{net:+.4g}")
            color = OK if net > 0 else (BAD if net < 0 else SUB)
            if self._balance_profit_label:
                self._balance_profit_label.config(fg=color)
            if st["rounds"]:
                self.balance_auto_var.set(
                    f"{st['rounds']}期·胜率{st['win_rate'] * 100:.0f}%")
                if self._balance_auto_label:
                    self._balance_auto_label.config(fg=TEXT)
            else:
                self.balance_auto_var.set("--")
            self.balance_summary_var.set(
                f"结算 {st['rounds']} 期 · 总盈亏 {net:+.4g} · 胜率 {st['win_rate'] * 100:.0f}%")
        except Exception:  # noqa: BLE001
            pass

    def _fetch_balance(self, force: bool = False):
        """显示登录响应返回的晶体/钥匙余额 (抓包实测 login field13/14);
        force=True 时强制重新快速登录, 从服务器拉取最新余额 (每期结算后校准用)"""
        crystal = getattr(self.auth, "balance_crystal", None)
        key = getattr(self.auth, "balance_key", None)

        def done(result: dict):
            if result.get("error"):
                self._log(f"获取余额失败: {result['error']}")
                return
            c = result.get("crystal")
            k = result.get("key")
            if c is None and crystal is not None:
                c, k = crystal, key
            self._set_balance(c, k)
            self._log(f"晶体余额: {c if c is not None else '--'} · 钥匙: {k if k is not None else '--'}")

        # 非强制刷新: 登录响应的缓存即最新, 直接显示; 强制刷新: 重新快速登录拉服务器权威值
        if crystal is not None and not force:
            done({"crystal": crystal, "key": key})
            return

        def task():
            if not self.ws.is_connected():
                return {"error": "未连接"}
            if not self.auth.session_key_b64:
                return {"error": "未完成密钥交换"}
            if self.auth.fast_login():
                return {"crystal": self.auth.balance_crystal, "key": self.auth.balance_key}
            reason = self.auth.last_fast_login_error or "未知原因"
            # 客户端限频拦截不是服务器故障: 用缓存余额展示, 提示稍后自动刷新
            if "限频" in reason:
                logger.warning(f"余额刷新被限频拦截, 使用缓存值: {reason}")
                return {"crystal": crystal, "key": key, "limited": True}
            return {"error": f"快速登录失败: {reason}"}

        self.worker.run(task, done)

    def _draw_announce(self):
        """绘制公告跑马灯文字"""
        cv = self.announce_canvas
        cv.delete("all")
        w = cv.winfo_width() or 400
        text = self._announce_text
        x = w - self._announce_offset
        self._announce_id = cv.create_text(x, 11, text=text, anchor="w",
                                           fill=TEXT, font=(FONT_FAMILY, 9))

    def _scroll_announce(self):
        """跑马灯滚动 (每 80ms 左移 2px, 循环)"""
        cv = self.announce_canvas
        if cv.winfo_ismapped():
            text = self._announce_text
            text_w = cv.bbox(self._announce_id)
            tw = (text_w[2] - text_w[0]) if text_w else 300
            self._announce_offset += 2
            if self._announce_offset > tw + 60:
                self._announce_offset = 0
            x = (cv.winfo_width() or 400) - self._announce_offset
            cv.coords(self._announce_id, x, 11)
        self.after(80, self._scroll_announce)

    def _fetch_announce(self):
        """登录后获取系统邮件/公告 (proxy.mail.list)"""
        def task():
            if not self.ws.is_connected():
                return {"error": "未连接"}
            if not self.auth.session_key_b64:
                return {"error": "未完成密钥交换"}
            from config import ROUTES
            data = self.ws.request(ROUTES["mail_list"], timeout=8)
            mails = []
            raw = data.get("raw", data) if isinstance(data, dict) else data
            lst = raw.get(1) if isinstance(raw, dict) else None
            if isinstance(lst, list):
                for it in lst:
                    if isinstance(it, dict):
                        title = it.get(2) or it.get(3) or ""
                        if title:
                            mails.append(str(title))
            return {"mails": mails}

        def done(result: dict):
            if result.get("mails"):
                self._announce_text = "  ·  ".join(result["mails"][:5])
                self._announce_offset = 0
                self._draw_announce()
                self._log(f"获取公告 {len(result['mails'])} 条")

        self.worker.run(task, done)

    def _on_result_push(self, data: dict):
        """开奖结算推送 (接收线程) -> battle 计算盈亏 -> 主线程刷新结算/当前视图
        注意: 不再在结算后强制 fast_login 校准余额。余额由服务器 onAssetChange 推送
        实时维护 (下注/结算后都会主动推), 每期主动快速登录会被服务器判为异常登录
        风控踢线 (2026-08-14 实测: 每期 1 次 → 连接被踢 → 下注几期后卡住)。"""
        try:
            self.battle._on_result(data)
            self.after(0, self._render_settlement)
            self.after(0, self._refresh_current_view)
        except Exception:  # noqa: BLE001
            pass

    def _render_settlement(self):
        """渲染开奖结算横幅: 本期盈亏 + 累计统计 (battle.settlements)"""
        settlements = getattr(self.battle, "settlements", []) or []
        banner = self.settle_banner
        label = self.settle_var_label
        if not settlements:
            # 本期跳过下注 → 横幅显式提示 (让用户知道算法跳过了, 而非无结算)
            skips = getattr(self.battle, "skip_history", []) or []
            cur_round = getattr(self.battle, "current_round", None)

            def _nint(v):
                try:
                    return int(v)
                except (TypeError, ValueError):
                    return v
            if skips and cur_round is not None and _nint(skips[-1].get("round")) == _nint(cur_round):
                reason = skips[-1].get("reason", "跳过")
                self.settle_var.set(f"第{cur_round}期: 本次跳过下注 ({reason})")
                banner.config(bg="#fdf3e0")
                label.config(bg=banner.cget("bg"), fg="#E6A23C")
                return
            banner.config(bg=PANEL2)
            label.config(bg=PANEL2, fg=SUB)
            self.settle_var.set("等待开奖结算...")
            return
        last = settlements[-1]
        rrs = last.get("result_rooms") or []
        if rrs:
            result_name = "、".join(PLANET_NAMES.get(r, str(r)) for r in rrs)
        else:
            result_name = PLANET_NAMES.get(last.get("result_room"), str(last.get("result_room")))
        won = last.get("won")
        profit = last.get("profit", 0)
        stake = last.get("stake", 0)
        key_reward = last.get("key_reward")
        status = "中奖" if won else "未中"
        tilde = "~" if last.get("estimated") else ""
        color = OK if profit > 0 else (BAD if profit < 0 else SUB)
        key_txt = f" · 钥匙+{key_reward:g}" if isinstance(key_reward, (int, float)) and key_reward else ""
        # 下注星球: 从 bet_history 按期号匹配 (planet_id 0-4 -> 房间号 1-5)
        def _nint(v):
            try:
                return int(v)
            except (TypeError, ValueError):
                return v
        bet_name = "--"
        rnd = _nint(last.get("round"))
        for b in (getattr(self.battle, "bet_history", []) or []):
            if _nint(b.get("round")) == rnd and isinstance(b.get("planet_id"), int):
                bet_name = PLANET_NAMES.get(b["planet_id"] + 1, "--")
                break
        self.settle_var.set(
            f"第{rnd}期结算: 爆炸{result_name} {status} · "
            f"下注{bet_name} {stake:g} · 盈亏 {tilde}{profit:+.4g}{key_txt}")
        banner.config(bg="#e2f3e2" if profit > 0 else ("#fbe6e5" if profit < 0 else PANEL2))
        label.config(bg=banner.cget("bg"), fg=color)
        # 累计统计追加到历史记录区上方状态栏
        st = self.battle.get_settlement_stats()
        if st["rounds"]:
            self.record_status_var.set(
                f"结算 {st['rounds']} 期 · 总盈亏 {st['total_profit']:+.4g} · "
                f"胜率 {st['win_rate'] * 100:.0f}%")
        self._update_balance_card()
        self._update_boom_stats()  # 刷新 100期爆炸统计横条

    def _refresh_asset_records(self):
        """拉取服务器资产流水 (battle_stake/battle_reward) 校准盈亏"""
        if not self._logged_in:
            return
        self.asset_btn.config(state="disabled")
        self.record_status_var.set("正在获取流水...")

        def task():
            if not self.ws.is_connected():
                if not self.ws.connect(timeout=10):
                    return {"error": "连接服务器失败"}
                if not self.auth.load_session():
                    return {"error": "无缓存会话文件, 请重新登录"}
                if not self.auth.fast_login():
                    return {"error": f"快速登录失败: {self.auth.last_fast_login_error or '未知原因'}"}
            if not self.auth.session_key_b64:
                if not self.auth.key_exchange():
                    return {"error": "密钥交换失败"}
            return self.battle.get_asset_records(limit=30)

        def done(result: dict):
            self.asset_btn.config(state="normal")
            if result.get("error"):
                self.record_status_var.set(f"获取失败: {result['error']}")
                return
            recs = result.get("records", [])
            if not recs:
                self.record_status_var.set("无可显示的竞技场流水")
                return
            # 汇总: 下注支出 / 开奖奖励 / 钥匙奖励
            stake = sum(r["amount"] for r in recs if r["type"] == "battle_stake")
            reward = sum(r["amount"] for r in recs if r["type"] == "battle_reward")
            key_reward = sum(r["amount"] for r in recs if r["type"] == "battle_key_reward")
            profit = round(reward + key_reward + stake, 4)
            self.record_status_var.set(
                f"流水 {len(recs)} 条: 下注 {stake:.4g} · 奖励 {reward + key_reward:.4g} · "
                f"净盈亏 {profit:+.4g}")
            rows = []
            for r in recs:
                import datetime
                ts = r.get("ts")
                ts_txt = datetime.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M") if isinstance(ts, (int, float)) and ts > 1000000000 else ""
                typ_txt = {"battle_stake": "下注", "battle_reward": "开奖奖励",
                           "battle_key_reward": "钥匙奖励"}.get(r["type"], r["type"])
                rows.append((ts_txt, typ_txt, f"{r['amount']:+.4g}", f"{r.get('ref')}"))
            # 切换为流水模式列
            self.record_tree.configure(columns=("ts", "type", "amount", "ref"))
            for col, txt in (("ts", "时间"), ("type", "类型"), ("amount", "金额"), ("ref", "关联")):
                self.record_tree.heading(col, text=txt)
            self.record_tree.column("ts", width=100, anchor="center", stretch=False)
            self.record_tree.column("type", width=90, anchor="center", stretch=False)
            self.record_tree.column("amount", width=90, anchor="center", stretch=False)
            self.record_tree.column("ref", width=150, anchor="w")
            self.record_tree.delete(*self.record_tree.get_children())
            for row in rows:
                self.record_tree.insert("", "end", values=row)
            self._records_mode = "asset"

        self.worker.run(task, done)

    def _refresh_my_bets(self):
        """拉取服务器下注历史 (proxy.battle.recentrecord, 官方"我的下注历史"接口)。
        不持久化本地: 每次直接调用接口实时获取; 接口不含下注星球, 星球由内存
        bet_history 在下注成交时记录, 展示时按期号合并补齐"""
        if not self._logged_in:
            return
        self.bets_btn.config(state="disabled")
        self.record_status_var.set("正在获取下注历史...")

        def task():
            if not self.ws.is_connected():
                if not self.ws.connect(timeout=10):
                    return {"error": "连接服务器失败"}
                if not (self.auth.load_session() and self.auth.fast_login()):
                    return {"error": "快速登录失败，请重新登录"}
            if not self.auth.session_key_b64:
                if not self.auth.key_exchange():
                    return {"error": "密钥交换失败"}
            return self.battle.get_recent_records()

        def done(result: dict):
            self.bets_btn.config(state="normal")
            if result.get("error"):
                self.record_status_var.set(f"获取失败: {result['error']}")
                return
            if not result.get("ok"):
                self.record_status_var.set(f"获取失败: {result.get('msg')}")
                return
            recs = result.get("records", [])
            if not recs:
                raw = result.get("raw")
                if raw:
                    # 启发式解析未命中 → 直接把接口原始结构展示出来, 便于核对字段布局
                    self._show_raw_structure(raw)
                    self.record_status_var.set(
                        "接口已返回数据但未解析出记录, 已显示原始结构 (字段布局见日志)")
                else:
                    self.record_status_var.set("下注历史为空")
                return
            # 星球优先用接口返回的 planet_id (field 3 = 1-5 星球编号, 与 APK n0 枚举一致:
            # 1金星 2木星 3水星 4火星 5土星; 旧代码按 0-4 下标渲染导致整体偏移 +1);
            # 接口星球字段缺失时回退内存 bet_history 按期号合并 (成交时记录 0-4)
            by_round = {}
            bh = getattr(self.battle, "bet_history", None)
            if isinstance(bh, list):
                for b in bh:
                    by_round.setdefault(str(b.get("round")), []).append(b)
            rows = []
            for r in recs:
                rnd = r.get("round")
                pid = r.get("planet_id")
                planet = ""
                if isinstance(pid, int):
                    # field3 = 1-5 编号 (金星1..土星5), 与 PLANET_NAMES/APK 一致
                    if 1 <= pid <= len(PLANETS):
                        planet = PLANETS[pid - 1]["name"]
                    elif 0 <= pid < len(PLANETS):
                        planet = PLANETS[pid]["name"]
                if not planet:
                    for b in by_round.get(str(rnd), []):
                        bpid = b.get("planet_id")
                        if isinstance(bpid, int) and 0 <= bpid < len(PLANETS):
                            planet += PLANETS[bpid]["name"]
                planet = planet or "-"
                amount, mult, won, ts = r.get("amount"), r.get("multiplier"), r.get("won"), r.get("time")
                ts_txt = (datetime.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")
                          if isinstance(ts, (int, float)) and ts > 1000000000 else "")
                if won:
                    profit_txt = (f"+{amount * (mult - 1):.4g}"
                                  if isinstance(amount, (int, float)) and isinstance(mult, (int, float))
                                  else "+")
                    mult_txt = f"x{mult:g}" if isinstance(mult, (int, float)) else "-"
                else:
                    profit_txt = f"-{amount:g}" if isinstance(amount, (int, float)) else "-"
                    mult_txt = "-"
                rows.append((
                    str(rnd),
                    planet,
                    f"{amount:g}" if isinstance(amount, (int, float)) else "-",
                    profit_txt,
                    mult_txt,
                    {True: "赢", False: "输"}.get(won, "输"),
                    ts_txt,
                ))
            self.record_tree.configure(columns=("round", "planet", "amount", "profit", "mult", "result", "ts"))
            for col, txt in (("round", "期号"), ("planet", "星球"), ("amount", "金额"),
                             ("profit", "盈亏"), ("mult", "倍数"), ("result", "结果"), ("ts", "时间")):
                self.record_tree.heading(col, text=txt)
            self.record_tree.column("round", width=60, anchor="center", stretch=False)
            self.record_tree.column("planet", width=70, anchor="center", stretch=False)
            self.record_tree.column("amount", width=60, anchor="center", stretch=False)
            self.record_tree.column("profit", width=70, anchor="center", stretch=False)
            self.record_tree.column("mult", width=70, anchor="center", stretch=False)
            self.record_tree.column("result", width=50, anchor="center", stretch=False)
            self.record_tree.column("ts", width=100, anchor="center")
            self.record_tree.delete(*self.record_tree.get_children())
            for row in rows:
                self.record_tree.insert("", "end", values=row)
            self.record_status_var.set(f"下注历史 {len(rows)} 条 (接口实时拉取, 不持久化)")
            self._records_mode = "mybets"

        self.worker.run(task, done)

    def _show_raw_structure(self, raw, max_rows: int = 80):
        """把接口返回的原始结构 (dict/list) 展平为 字段路径→值 两列, 渲染到记录表格,
        用于解析规则未命中时核对真实字段布局。"""
        self.record_tree.configure(columns=("path", "value"))
        self.record_tree.heading("path", text="字段路径")
        self.record_tree.heading("value", text="值")
        self.record_tree.column("path", width=170, anchor="w", stretch=False)
        self.record_tree.column("value", width=430, anchor="w")
        self.record_tree.delete(*self.record_tree.get_children())

        def walk(obj, prefix):
            if len(self.record_tree.get_children()) >= max_rows:
                return
            if isinstance(obj, dict):
                for k, v in obj.items():
                    walk(v, f"{prefix}[{k}]")
            elif isinstance(obj, list):
                shown = 0
                for i, v in enumerate(obj):
                    if shown >= 10:
                        self.record_tree.insert("", "end", values=(prefix, f"...共{len(obj)}项, 已截断"))
                        break
                    walk(v, f"{prefix}[{i}]")
                    shown += 1
            else:
                self.record_tree.insert("", "end", values=(prefix, str(obj)))

        walk(raw, "$")
        self._records_mode = "raw"

    def _render_room_pools(self):
        """渲染房间晶体池 (从 battle.room_pools 读取最新推送数据, 星球卡片)"""
        pools = getattr(self.battle, "room_pools", {}) or {}
        cur = getattr(self.battle, "current_room", None)
        cur_room_id = None
        if isinstance(cur, dict):
            cur_room_id = cur.get("1") or cur.get(1)
        for card in self.room_cards:
            cv, info = card["canvas"], pools.get(card["room_id"])
            if info and info.get("pool") is not None:
                cv.itemconfig(card["pool_id"], text=f"{float(info['pool']):,.1f}")
            else:
                cv.itemconfig(card["pool_id"], text="--")
            parts = []
            if info and info.get("bet_count") is not None:
                parts.append(f"{info['bet_count']}注")
            if info and info.get("player_count"):
                parts.append(f"{info['player_count']}人")
            cv.itemconfig(card["sub_id"], text=" · ".join(parts))
            # 当前所在房间高亮描边
            if cur_room_id is not None and int(cur_room_id) == card["room_id"]:
                cv.itemconfig(card["ring_id"], state="normal")
            else:
                cv.itemconfig(card["ring_id"], state="hidden")
        round_id = getattr(self.battle, "current_round", None)
        if round_id is not None:
            self.room_round_var.set(f"第 {round_id} 期")
        # 参与人数汇总 (各房间玩家数/注数)
        players = sum(int(info.get("player_count") or 0) for info in pools.values())
        bets = sum(int(info.get("bet_count") or 0) for info in pools.values())
        self.join_count_var.set(str(players) if players else str(bets) if bets else "--")
        self.join_detail_var.set(f"{bets}注" if bets else "")
        # 下注按钮可用性
        if self._logged_in and self.bet_btn:
            self.bet_btn.config(state="normal")

    def _update_countdown(self):
        """每秒刷新竞技场倒计时 (优先 gameenter 下发的开奖结束时间戳) + 进度条
        + 断线检测: 连接断开时提示 (自动重连由轮询线程统一负责, 内部指数退避
        30s→60s→120s→240s→300s, 风控踢线后不高频重连, 等待风控冷却)"""
        try:
            if not self.winfo_exists():
                return
            battle = self.battle
            # 断线检测 + 恢复提示 (自动重连由轮询线程统一负责, 避免多线程
            # 并发重连触发密钥交换竞态; 轮询线程 5 秒一轮 + 指数退避节流,
            # 断开后自动恢复, 风控期内退避等待不加剧风控)
            ws = getattr(battle, "ws", None)
            if ws is not None:
                if ws.is_connected():
                    # 从断开恢复 → 更新连接状态
                    if getattr(self, "_was_disconnected", False):
                        self._was_disconnected = False
                        self.sync_lbl.config(text="● 已连接", foreground=OK)
                        self.status_var.set("自动重连成功，竞技场已恢复")
                else:
                    self._was_disconnected = True
                    now = time.time()
                    if now - getattr(self, "_last_dconn_hint", 0) > 3:
                        self._last_dconn_hint = now
                        self.status_var.set("⚠ 连接断开，正在自动重连...")
                        self.sync_lbl.config(text="● 重连中", foreground=WARN)
            round_id = getattr(battle, "current_round", None)
            end = getattr(battle, "round_end_local", None)
            start = getattr(battle, "round_start_local", None)
            # 盈亏卡随倒计时节流刷新 (5s 一次)
            if int(time.time()) % 5 == 0:
                self._update_balance_card()
            if round_id is None or (end is None and not start):
                self.countdown_var.set("等待本期数据...")
                self.countdown_bar["value"] = 0
            elif end is not None:
                # gameenter field6 / 推送 field4 解析出的开奖结束时间戳
                secs = int(end - time.time())
                if secs <= 0:
                    # 开奖时间已到 → 等待结算 (onBattleResult / 新一期推送到来前)
                    self.countdown_var.set(f"第 {round_id} 期 · 等待结算")
                    self.countdown_bar["value"] = 100
                else:
                    m, s = divmod(secs, 60)
                    self.countdown_var.set(f"第 {round_id} 期 · 距下期开奖 {m:02d}:{s:02d}")
                    # 一期约 60 秒, 按剩余比例填充进度条
                    self.countdown_bar["value"] = max(0, min(100, 100.0 * (60 - secs) / 60))
            else:
                # 无 gameenter 数据时的兜底: 按开奖开始时间戳显示已进行时长
                elapsed = max(0, int(time.time() - start))
                m, s = divmod(elapsed, 60)
                self.countdown_var.set(f"第 {round_id} 期 · 已进行 {m:02d}:{s:02d} · 等待结算")
                self.countdown_bar["value"] = min(100, 100.0 * (elapsed % 60) / 60)
            self.after(1000, self._update_countdown)
        except Exception:  # noqa: BLE001
            pass

    def _place_bet(self):
        """手动下注 (后台线程执行，避免阻塞 UI)"""
        if not self._logged_in:
            messagebox.showwarning("提示", "请先登录。", parent=self)
            return
        name = self.bet_planet_var.get()
        planet_id = next((p["id"] for p in PLANETS if p["name"] == name), 0)
        try:
            amount = float(self.bet_amount_var.get())
        except ValueError:
            messagebox.showwarning("提示", "金额格式错误。", parent=self)
            return

        self.bet_result_var.set(f"正在下注 {name} x{amount} ...")
        self.bet_btn.config(state="disabled")

        def task():
            try:
                # force=True: 手动下注是用户显式操作, 不受引擎"本期已下注"防重复限制
                req_id = self.battle.place_bet(planet_id, amount, wait_response=True, force=True)
                return {"ok": True, "req_id": req_id}
            except Exception as e:  # noqa: BLE001
                return {"error": f"{type(e).__name__}: {e}"}

        def done(result: dict):
            self.bet_btn.config(state="normal")
            if result.get("error"):
                self.bet_result_var.set(f"下注失败: {result['error']}")
                self._log(f"下注失败: {result['error']}")
                return
            # 服务器明确响应 (wait_response=True 时 place_bet 已解析)
            lr = getattr(self.battle, "last_bet_result", None)
            if isinstance(lr, dict) and lr.get("ok") is False:
                self.bet_result_var.set(f"下注被拒: {lr.get('msg')}")
                self._log(f"下注被拒: {lr.get('msg')} (原始响应: {lr.get('data')})")
                return
            if isinstance(lr, dict) and lr.get("ok") is None:
                # 请求已发出但服务器未确认 (超时/结算中): 明确提示, 不谎报成交
                self.bet_result_var.set(f"已发送 {name} x{amount}, 等待服务器确认")
                self._log(f"下注未确认: {lr.get('msg')}")
                return
            # 下注成功 → 写入 bet_history (内存, 含下注星球; 官方 record/recentrecord
            # 接口无"当前下注的星球", 不持久化,"我的下注历史"由 recentrecord 接口获取)
            bh = getattr(self.battle, "bet_history", None)
            if isinstance(bh, list):
                bh.append({"round": getattr(self.battle, "current_round", None),
                           "planet_id": planet_id, "amount": amount, "source": "manual"})
            if isinstance(lr, dict) and lr.get("ok") is True and lr.get("data") is not None:
                self.bet_result_var.set(f"下注成交: {name} x{amount} (服务器确认)")
                self._log(f"下注成交: {name} x{amount}, req_id={result.get('req_id')}")
                return
            self.bet_result_var.set(f"已提交 {name} x{amount} (拆单发送完成)")
            self._log(f"下注成功: {name} x{amount}, req_id={result.get('req_id')}")

        self.worker.run(task, done)

    def _refresh_records(self):
        """拉取历史爆炸星球记录 (battle.record)"""
        if not self._logged_in:
            return
        self.record_btn.config(state="disabled")
        self.record_status_var.set("正在获取...")

        def task():
            # 服务器响应后可能主动断开，需自动重连 — v6: 统一走退避冷却入口
            if not self.ws.is_connected():
                err = self._reconnect_throttled()
                if err:
                    return err
            # 确保密钥交换完成 (业务请求需要 AES 加密，否则 record 响应无法解密)
            if not self.auth.session_key_b64:
                if not self.auth.key_exchange():
                    return {"error": "密钥交换失败"}
            # 按 APK E0 流程: 先 warship.list -> gamelist -> gameenter 进入竞技场,
            # 服务器才会初始化会话并返回 record 数据 (battle.enter_game 内部按此顺序)。
            # v3 风控修复: 已进入竞技场(期号已知)且连接正常 → 查记录无需重复三连发
            # (真实客户端只在"进入竞技场"时调 gameenter, 反复进入会被服务器限流踢线;
            # enter_game 内部另有 10s 节流兜底)。仅期号未知时才重新进入竞技场。
            if getattr(self.battle, "current_round", None):
                enter = {"raw": None}
            else:
                enter = self.battle.enter_game()
            enter_err = enter.get("error") if isinstance(enter, dict) else None
            result = self.battle.get_battle_records()
            if enter_err:
                result["enter_error"] = enter_err
            if isinstance(enter, dict):
                result["enter_raw"] = enter.get("raw")
            # v8: 顺带拉"我的下注" (battle.recentrecord) — record 只返回最近 10 期且
            # 部分期爆炸为空; recentrecord 覆盖最近 ~30 条下注且 field8 含该期爆炸结果,
            # GUI 参与记录据此按期号补全"无数据"期 (下注星球/金额/中奖状态/爆炸结果)。
            try:
                recent = self.battle.get_recent_records()
                if isinstance(recent, dict) and recent.get("records"):
                    result["recent_count"] = len(recent["records"])
            except Exception as e:
                self._log(f"拉取下注记录失败: {e}")
            return result

        def done(result: dict):
            self.record_btn.config(state="normal")
            self._render_room_pools()  # gameenter 解析出的房间池/期数/倒计时同步到界面
            if result.get("error"):
                self.record_status_var.set(f"获取失败: {result['error']}")
                return
            if result.get("enter_error"):
                self._log(f"进入竞技场失败: {result['enter_error']}")
            # 调试: 输出 gameenter 原始响应键摘要, 便于核对解析
            enter_raw = result.get("enter_raw")
            if enter_raw is not None:
                self._log(f"gameenter 原始响应: {type(enter_raw).__name__} 键={list(enter_raw) if isinstance(enter_raw, dict) else enter_raw}")
            records = result.get("records", [])
            recent_count = result.get("recent_count")
            if recent_count is not None:
                self.record_status_var.set(f"共 {len(records)} 条记录 · 下注 {recent_count} 条")
            else:
                self.record_status_var.set(f"共 {len(records)} 条记录")
            if not records:
                raw = result.get("raw")
                if raw is None or raw == {}:
                    self._log("服务器未返回记录，可能尚未开奖")
                else:
                    self._log(f"响应无匹配结构: {str(raw)[:200]}")
            self._refresh_current_view()  # 统一刷新当前选中视图 (服务器记录已持久化)

        self.worker.run(task, done)

    def _refresh_arena(self):
        """竞技场刷新按钮: 卡住时重新进入竞技场, 拉取期号/倒计时/房间池/开奖记录 + 校准余额"""
        if not self._logged_in:
            messagebox.showwarning("提示", "请先登录。", parent=self)
            return
        self.status_var.set("正在刷新竞技场...")
        self._log("手动刷新竞技场: 重新进入 + 拉取记录 + 校准余额")
        self._refresh_records()          # 重连 → 快速登录 → 密钥交换 → 进入竞技场 → 拉记录 → 渲染房间池
        self._fetch_balance(force=True)  # 顺带校准服务器权威余额

    # ====== 连接与登录 ======

    def _auto_connect(self):
        """自动连接 + 快速登录 (有缓存 JWT 时)"""
        self._log("正在连接并尝试快速登录...")
        self.status_var.set("连接中...")
        self.worker.run(self._connect_and_fastlogin, self._on_auto_connect)

    def _connect_and_fastlogin(self) -> dict:
        # v6 风控修复: 统一走退避冷却入口, 启动连接失败时不再立即重试风暴
        err = self._reconnect_throttled()
        if err:
            if "无缓存会话文件" in err.get("error", ""):
                return {"need_login": True, "reason": "无缓存会话文件"}
            return {"error": err["error"]}
        return {"ok": True, "user_id": self.auth.user_id, "phone": self.auth.phone}

    def _on_auto_connect(self, result: dict):
        if result.get("error"):
            self.sync_lbl.config(text="● 连接失败", foreground=BAD)
            self._log(f"连接失败: {result['error']}")
            self.status_var.set(result["error"])
            return
        self.sync_lbl.config(text="● 已连接", foreground=OK)
        if result.get("need_login"):
            reason = result.get("reason") or "无有效会话"
            self._log(f"快速登录未通过: {reason}")
            self.user_var.set("未登录")
            self.login_btn.config(state="normal")
            self.status_var.set(f"需要登录 ({reason})")
            return
        self._logged_in = True
        self.login_btn.config(state="disabled")
        self.refresh_btn.config(state="normal")
        self.record_btn.config(state="normal")
        self.asset_btn.config(state="normal")
        self.bets_btn.config(state="normal")
        self.bet_btn.config(state="normal")
        self.user_var.set(f"用户: {result.get('user_id')} {result.get('phone') or ''}")
        self._log(f"快速登录成功: user_id={result.get('user_id')}")
        self.status_var.set("已登录，正在加载农场...")
        self.battle.start()  # 注册竞技场推送监听 (onBattleNewRound 等, AI 下注依赖)
        self._refresh_current_view()  # 本地已加载的历史立即显示
        self._refresh_farm()
        self._refresh_records()
        self._fetch_balance()  # 获取晶体余额
        self._fetch_announce()  # 获取系统公告

    def _open_login(self):
        """打开登录对话框 (模态)"""
        if not self.ws.is_connected():
            self.status_var.set("未连接，正在连接...")
            self.worker.run(lambda: self.ws.connect(timeout=10), self._on_reconnect_for_login)
            return

        dialog = LoginDialog(self, self.worker, self.auth)
        self.wait_window(dialog)
        if dialog._login_ok:
            self._logged_in = True
            self.login_btn.config(state="disabled")
            self.refresh_btn.config(state="normal")
            self.record_btn.config(state="normal")
            self.bets_btn.config(state="normal")
            self.bet_btn.config(state="normal")
            self.user_var.set(f"用户: {self.auth.user_id} {self.auth.phone or ''}")
            self._log(f"登录成功: user_id={self.auth.user_id}")
            self.status_var.set("登录成功，正在加载农场...")
            self.battle.start()  # 注册竞技场推送监听 (onBattleNewRound 等, AI 下注依赖)
            self._refresh_current_view()  # 本地已加载的历史立即显示
            self._refresh_farm()
            self._refresh_records()
            self._fetch_balance()  # 获取晶体余额
            self._fetch_announce()  # 获取系统公告
        else:
            self.status_var.set("登录未完成")

    def _on_reconnect_for_login(self, ok: bool):
        if ok:
            self.sync_lbl.config(text="● 已连接", foreground=OK)
            self._open_login()
        else:
            messagebox.showerror("连接失败", "无法连接服务器。")

    # ====== 农场刷新 ======

    def _reconnect_throttled(self):
        """v6 风控修复: 统一断线重连入口 — 退避冷却, 禁止高频重连风暴.
        返回 None=已就绪; {"error": ...}=失败/冷却中 (冷却期不打任何网络请求).
        所有断线重连点 (定时刷新/手动刷新/自动连接) 必须走此入口,
        不可自行无条件 ws.connect+fast_login (风控踢线后高频重连会加剧风控)."""
        if self.ws.is_connected():
            if not self.auth.session_key_b64:
                if not self.auth.key_exchange():
                    return {"error": "密钥交换失败"}
            return None
        now = time.time()
        if now - self._reconnect_ts < self._reconnect_delay:
            return {"error": f"重连冷却中 ({int(self._reconnect_delay)}s 后自动重试)"}
        self._reconnect_ts = now
        if not self.ws.connect(timeout=10):
            self._reconnect_delay = min(self._reconnect_delay * 2, 300.0)
            return {"error": "连接服务器失败"}
        if not self.auth.load_session():
            return {"error": "无缓存会话文件, 请重新登录"}
        if not self.auth.fast_login():
            why = self.auth.last_fast_login_error or "未知原因"
            if "限频" in why:
                # 本地限频窗口自然冷却, 不翻倍退避
                return {"error": f"快速登录被限频拦截: {why}"}
            self._reconnect_delay = min(self._reconnect_delay * 2, 300.0)
            return {"error": f"快速登录失败: {why}"}
        if not self.auth.key_exchange():
            self._reconnect_delay = min(self._reconnect_delay * 2, 300.0)
            return {"error": "密钥交换失败"}
        self._reconnect_delay = 45.0
        return None

    def _ensure_online(self):
        """确保连接+登录+密钥交换; 返回 None 表示就绪, 否则返回 {"error": ...}.
        v6 风控修复: 断线重连统一走 _reconnect_throttled (退避冷却)."""
        return self._reconnect_throttled()

    def _smart_refresh(self):
        """顶部刷新按钮: 按当前页面分发 — 农场页刷农场, 其他页面(含竞技场)刷竞技场。
        v4 风控修复: 竞技场界面绝不调农场接口, 避免多余业务请求触发服务器限流断流。"""
        if getattr(self, "_current_page", 1) == 0:
            self._refresh_farm()
        else:
            self._refresh_arena()

    def _refresh_farm(self):
        if not self._logged_in:
            return
        # v4 风控修复: 不在农场页 (竞技场/设置/日志) 时跳过农场接口 —
        # 农场 4 个业务接口 + _ensure_online 可能的断线重连, 在竞技场挂机
        # 期间每 30s 调用会引入多余请求/重连, 是断流与限流的嫌疑点。
        if getattr(self, "_current_page", 1) != 0:
            return
        # v6 风控修复: 重连冷却期静默跳过本轮刷新, 不打任何请求 —
        # 避免每 30s 定时器在断线状态反复触发 ws.connect+fast_login 的风暴。
        if not self.ws.is_connected() and time.time() - self._reconnect_ts < self._reconnect_delay:
            return
        self.refresh_btn.config(state="disabled")
        self.status_var.set("正在获取农场数据...")

        def task():
            err = self._ensure_online()
            if err:
                return err
            result = self.farm.get_farm_state()
            if result.get("error"):
                return result
            # 矿场 / 生产线 / 背包: 各自降级, 单接口失败不影响整体
            for key, fn in (("mine", self.farm.get_mine_list),
                            ("prod", self.farm.get_pet_production),
                            ("bag", self.farm.get_inventory)):
                try:
                    result[key] = fn()
                except Exception as e:  # noqa: BLE001
                    logger.warning("获取%s失败: %s", key, e)
                    result[key] = {"error": str(e)} if key != "bag" else None
            return result

        self.worker.run(task, self._on_farm_state)

    def _on_farm_state(self, state: dict):
        self.refresh_btn.config(state="normal")
        if state.get("error"):
            self.status_var.set(f"获取农场失败: {state['error']}")
            self._log(f"农场数据获取失败: {state['error']}")
            if "未登录" in str(state["error"]):
                self._logged_in = False
                self.login_btn.config(state="normal")
            return

        self._last_server_time = state.get("server_time")
        self._render_farm(state)
        self._render_mine_panel(state.get("mine"))
        self._render_prod_panel(state.get("prod"))
        self._render_bag_panel(state.get("bag"))
        self.status_var.set("农场数据已刷新")
        # 调试: 输出原始地块结构摘要, 便于核对解析 (用户反馈后可据此精确修正)
        summary = self._summarize_farm_raw(state)
        if summary:
            self._log(summary)

    def _summarize_farm_raw(self, state: dict):
        """压缩输出农场原始响应结构, 如: 地块#0 键=[1,2,3,4] 作物@f4=[1,2,3]"""
        raws = state.get("plots_raw")
        if not raws:
            return None
        parts = []
        for i, p in enumerate(raws[:5]):
            crop_cands = [k for k in (7, 4, 6) if isinstance(p.get(k), dict)]
            crop_k = crop_cands[0] if crop_cands else None
            crop = p.get(crop_k) if crop_k is not None else None
            crop_keys = sorted(crop) if isinstance(crop, dict) else None
            parts.append(f"地块#{i} 键={sorted(p)} 作物@f{crop_k}={crop_keys}")
        return "农场原始结构: " + " | ".join(parts)

    def _render_farm(self, state: dict):
        # 清空旧地块
        for child in self.plots_frame.winfo_children():
            child.destroy()

        server_time = state.get("server_time")
        ts_text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(server_time)) if server_time else "--"
        farm = state.get("farm", {})
        dog_houses = farm.get("dog_houses") or []
        dog_txt = ""
        if dog_houses:
            parts = []
            for dh in dog_houses:
                buff = dh.get("buff") or {}
                duration = buff.get(3) or 0
                feed_time = dh.get("feed_time")
                expire = (feed_time or 0) + duration
                if feed_time and expire:
                    rem = expire - (server_time or 0)
                    parts.append(f"犬{dh.get('id')} {max(rem, 0) // 3600}h{max(rem, 0) % 3600 // 60}m")
                else:
                    parts.append(f"犬{dh.get('id')} 未喂")
            dog_txt = "  |  " + "  ".join(parts)
        self.farm_info_var.set(f"服务器时间: {ts_text}   地块数: {len(state.get('plots', []))}{dog_txt}")

        plots = state.get("plots", [])
        if not plots:
            empty = ttk.Label(self.plots_frame, text="(暂无地块数据)", foreground=SUB, padding=12)
            empty.pack(anchor="w")
            return

        # 每个地块一张卡片
        for plot in plots:
            self._render_plot_card(self.plots_frame, plot, server_time)

    def _render_plot_card(self, parent, plot: dict, server_time):
        status = plot.get("status", "unknown")
        crop = plot.get("crop")
        plot_id = plot.get("plot_id", "?")

        colors = {
            "idle": (PANEL2, "空闲"),
            "growing": ("#e8f4e8", "生长中"),
            "ready": ("#fdf3d9", "可收获"),
        }
        bg, status_cn = colors.get(status, (PANEL2, status))
        status_fg = {"ready": WARN, "growing": ACCENT, "idle": SUB}.get(status, SUB)

        card = tk.Frame(parent, bg=bg, bd=0, padx=10, pady=8)
        card.pack(fill="x", pady=4)

        head = tk.Frame(card, bg=bg)
        head.pack(fill="x")
        tk.Label(head, text=f"地块 #{plot_id}", font=(FONT_FAMILY, FONT_SIZE, "bold"),
                 bg=bg, fg=TEXT).pack(side="left")
        tk.Label(head, text=status_cn, font=(FONT_FAMILY, FONT_SIZE, "bold"),
                 fg=status_fg, bg=bg).pack(side="right")

        if not crop:
            tk.Label(card, text="(空地块，未种植)", bg=bg, fg=SUB).pack(anchor="w", pady=(4, 0))
            return

        def fmt_ts(ts):
            return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "--"

        line1 = f"作物: {crop.get('seed_name', crop.get('seed_id'))}   阶段: {crop.get('stage_name', crop.get('stage'))}"
        tk.Label(card, text=line1, bg=bg, fg=TEXT, font=(FONT_FAMILY, FONT_SIZE, "bold")).pack(anchor="w", pady=(4, 0))

        harvest = crop.get("harvest_time")
        if harvest:
            rem = harvest - (server_time or 0)
            rem_txt = "--"
            if rem is not None:
                if rem <= 0:
                    rem_txt = "已成熟，可收获!"
                else:
                    h, m, s = rem // 3600, (rem % 3600) // 60, rem % 60
                    rem_txt = f"{int(h)}小时{int(m)}分{int(s)}秒"
            ttk.Label(card,
                      text=f"种植: {fmt_ts(crop.get('sow_time'))}   预计收获: {fmt_ts(harvest)}   剩余: {rem_txt}",
                      background=bg).pack(anchor="w", pady=(2, 0))

        fert = crop.get("fertilizer")
        dis = crop.get("disaster")
        extras = []
        if isinstance(fert, dict):
            extras.append(f"施肥: 剩余{fert.get(2, '?')}秒")
        if isinstance(dis, dict) and dis.get(2):
            extras.append(f"灾害: {crop.get('disaster_name', dis.get(1))}")
        if extras:
            tk.Label(card, text="  |  ".join(extras), bg=bg,
                     fg=SUB).pack(anchor="w", pady=(2, 0))

        # --- 操作按钮 (收获/施肥/除害/铲除) ---
        crop_id = crop.get("crop_id")
        if crop_id:
            actions = tk.Frame(card, bg=bg)
            actions.pack(fill="x", pady=(6, 0))
            has_disaster = isinstance(dis, dict) and bool(dis.get(2))
            # 收获按钮始终显示; 未成熟时置灰 (服务器拒绝未成熟收割)
            harvest_btn = ttk.Button(actions, text="收获", width=8,
                                     command=lambda cid=crop_id: self._farm_action("harvest", cid))
            harvest_btn.pack(side="left", padx=(0, 4))
            if status != "ready":
                harvest_btn.config(state="disabled")
            if has_disaster:
                ttk.Button(actions, text="除害", width=8,
                           command=lambda cid=crop_id: self._farm_action("disaster", cid)).pack(side="left", padx=(0, 4))
            else:
                ttk.Button(actions, text="施肥", width=8,
                           command=lambda cid=crop_id: self._farm_action("fertilize", cid)).pack(side="left", padx=(0, 4))
            ttk.Button(actions, text="铲除", width=8,
                       command=lambda cid=crop_id: self._farm_action("clear", cid)).pack(side="left", padx=(0, 4))

    # ====== 矿场 / 生产线 / 背包渲染 (capturetwo.pcap 解析实现) ======

    def _on_farm_wheel(self, event):
        """农场页整页滚动: 仅当农场页可见时接管滚轮 (竞技场/日志页自带滚动不受影响)"""
        try:
            if self.farm_tab.winfo_ismapped():
                self.farm_canvas.yview_scroll(int(-event.delta / 120), "units")
        except tk.TclError:
            pass

    def _render_mine_panel(self, mine: dict):
        for w in self.mine_body.winfo_children():
            w.destroy()
        if not mine or mine.get("error"):
            self.mine_info_var.set(mine.get("error") if mine else "获取失败")
            tk.Label(self.mine_body, text="(获取失败)", bg=PANEL2, fg=SUB,
                     font=(FONT_FAMILY, 8)).pack(anchor="w")
            return
        mines = mine.get("mines") or []
        crystal = [m for m in mines if m["type"] == 1]
        key = [m for m in mines if m["type"] == 2]
        self.mine_info_var.set(f"晶体 {len(crystal)} 座 · 钥匙 {len(key)} 座")
        status_cn = {0: "空闲", 1: "进行中", 2: "已到期"}
        # 移动端风格: 单列条目, 每座矿一行 (名称/等级/状态 + 时产/已产 + 领取按钮)
        for title, items, mtype in (("晶体矿", crystal, 1), ("钥匙矿", key, 2)):
            tk.Label(self.mine_body, text=title, bg=PANEL2, fg=ACCENT,
                     font=(FONT_FAMILY, 9, "bold")).pack(anchor="w", pady=(4, 0))
            if not items:
                tk.Label(self.mine_body, text="(未开矿)", bg=PANEL2, fg=SUB,
                         font=(FONT_FAMILY, 8)).pack(anchor="w", pady=1)
            for m in items:
                row = tk.Frame(self.mine_body, bg=PANEL2)
                row.pack(fill="x", pady=1)
                level = m.get("level")
                rate = m.get("rate")
                per_hour = m.get("per_hour")
                produced = m.get("produced")
                capacity = m.get("capacity")
                st = status_cn.get(m.get("status"), f"状态{m.get('status')}")
                head_txt = f"Lv{level} ×{rate} · {st}" if rate else f"Lv{level} · {st}"
                tk.Label(row, text=head_txt, bg=PANEL2, fg=TEXT,
                         font=(FONT_FAMILY, 8, "bold")).pack(side="left")
                sub_txt = f"时产 {per_hour or 0}/h"
                if produced is not None:
                    sub_txt += f" · 已产 {produced} / 容量 {capacity or '--'}"
                tk.Label(row, text=sub_txt, bg=PANEL2, fg=SUB,
                         font=(FONT_FAMILY, 8)).pack(side="left", padx=(8, 0))
                ttk.Button(row, text="领取", width=5,
                           command=lambda t=mtype: self._mine_claim(t)).pack(side="right")
            if mtype == 1 and crystal:
                ttk.Button(self.mine_body, text="领取钥匙矿累计奖励", width=18,
                           command=self._mine_keys_claim).pack(anchor="w", pady=(3, 0))

    def _render_prod_panel(self, prod: dict):
        if not prod or prod.get("error"):
            self.prod_info_var.set(prod.get("error") if prod else "获取失败")
            return
        rate = prod.get("total_rate")
        lines = prod.get("lines") or []
        if lines:
            parts = [f"{l.get('item_id')}: {l.get('produced', 0)}/{l.get('total', 0)}"
                     for l in lines[:3]]
            txt = f"总速率 {rate or 0}/h · " + " ".join(parts)
        else:
            txt = f"总速率 {rate or 0}/h"
        self.prod_info_var.set(txt)

    def _render_bag_panel(self, bag: list):
        for iid in self.bag_tree.get_children():
            self.bag_tree.delete(iid)
        if not bag:
            self.bag_info_var.set("(空)")
            return
        self.bag_info_var.set(f"{len(bag)} 种")
        for it in bag[:30]:
            self.bag_tree.insert("", "end",
                                 values=(it.get("item_name"), it.get("count")))

    def _farm_action(self, action: str, crop_id: int):
        """农场操作按钮回调 (后台线程执行，完成后刷新农场)"""
        if not self._logged_in:
            messagebox.showwarning("提示", "请先登录。", parent=self)
            return
        names = {"harvest": "收获", "fertilize": "施肥", "disaster": "除害", "clear": "铲除"}
        label = names.get(action, action)
        self.status_var.set(f"正在{label} #{crop_id} ...")

        def task():
            if not self.ws.is_connected():
                if not self.ws.connect(timeout=10):
                    return {"error": "连接服务器失败"}
                if not (self.auth.load_session() and self.auth.fast_login()):
                    return {"error": "快速登录失败，请重新登录"}
            if not self.auth.session_key_b64:
                if not self.auth.key_exchange():
                    return {"error": "密钥交换失败"}
            if action == "harvest":
                return self.farm.harvest(crop_id)
            if action == "fertilize":
                return self.farm.fertilize(crop_id)
            if action == "disaster":
                return self.farm.use_disaster_tool(crop_id)
            if action == "clear":
                return self.farm.clear_plot(crop_id)
            return {"error": f"未知操作: {action}"}

        def done(result: dict):
            if result.get("error"):
                self.status_var.set(f"{label}失败: {result['error']}")
                self._log(f"农场操作失败 [{action} #{crop_id}]: {result['error']}")
            else:
                self.status_var.set(f"{label}成功")
                self._log(f"农场操作成功 [{action} #{crop_id}]")
            self._refresh_farm()

        self.worker.run(task, done)

    # ====== 矿场 / 生产线领取 (capturetwo.pcap 解析实现) ======

    def _mine_claim(self, mine_type: int):
        """领取矿山生产线产量 (1=晶体矿, 2=钥匙矿)"""
        if not self._logged_in:
            messagebox.showwarning("提示", "请先登录。", parent=self)
            return
        name = {1: "晶体矿", 2: "钥匙矿"}.get(mine_type, "矿")
        self.status_var.set(f"正在领取{name}产量...")

        def task():
            err = self._ensure_online()
            if err:
                return err
            return self.farm.claim_mine_production(mine_type)

        def done(result: dict):
            if result.get("error"):
                self.status_var.set(f"领取{name}产量失败: {result['error']}")
                self._log(f"领取{name}产量失败: {result['error']}")
            else:
                self.status_var.set(f"领取{name}产量成功 +{result.get('claimed')}")
                self._log(f"领取{name}产量 +{result.get('claimed')}")
            self._refresh_farm()

        self.worker.run(task, done)

    def _mine_keys_claim(self):
        """领取晶体矿累计奖励 (proxy.mine.claimkeys)"""
        if not self._logged_in:
            messagebox.showwarning("提示", "请先登录。", parent=self)
            return
        self.status_var.set("正在领取晶体矿累计奖励...")

        def task():
            err = self._ensure_online()
            if err:
                return err
            return self.farm.claim_mine_keys()

        def done(result: dict):
            if result.get("error"):
                self.status_var.set(f"领取累计奖励失败: {result['error']}")
                self._log(f"领取累计奖励失败: {result['error']}")
            else:
                self.status_var.set(f"领取累计奖励成功 +{result.get('added')}")
                self._log(f"领取累计奖励: 新增 {result.get('added')}, 累计 {result.get('total')}, 次数 {result.get('count')}")
            self._refresh_farm()

        self.worker.run(task, done)

    def _prod_claim(self):
        """领取宠物生产线产量 (proxy.petprodline.claimproduction)"""
        if not self._logged_in:
            messagebox.showwarning("提示", "请先登录。", parent=self)
            return
        self.status_var.set("正在领取生产线产量...")

        def task():
            err = self._ensure_online()
            if err:
                return err
            return self.farm.claim_pet_production()

        def done(result: dict):
            if result.get("error"):
                self.status_var.set(f"领取生产线产量失败: {result['error']}")
                self._log(f"领取生产线产量失败: {result['error']}")
            else:
                self.status_var.set(f"领取生产线产量成功 +{result.get('claimed')}")
                self._log(f"领取生产线产量 +{result.get('claimed')}")
            self._refresh_farm()

        self.worker.run(task, done)

    # ====== 日志与自动刷新 ======

    def _log(self, msg: str):
        self.log_text.config(state="normal")
        self.log_text.insert("end", f"[{time.strftime('%H:%M:%S')}] {msg}\n")
        self.log_text.see("end")
        self.log_text.config(state="disabled")
        logger.info(msg)

    def _toggle_auto_refresh(self):
        # 简单处理: 重新调度刷新定时器 (由 _schedule_auto_refresh 统一管理)
        pass

    def _schedule_auto_refresh(self):
        if self._auto_refresh and self._logged_in:
            self._refresh_farm()
        self.after(30000, self._schedule_auto_refresh)

    def on_close(self):
        try:
            self.ws.disconnect()
        except Exception:  # noqa: BLE001
            pass
        self.destroy()


def _setup_file_logging():
    """GUI 模式日志落盘: logs/xk_gui_YYYYMMDD.log。
    直接运行 python gui.py 时生效; python main.py gui 入口已由 main.py 配置 logs/xk.log
    (RotatingFileHandler 是 FileHandler 子类, 检查到已有文件日志则不重复添加)。"""
    root = logging.getLogger()
    if any(isinstance(h, logging.FileHandler) for h in root.handlers):
        return
    log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
    try:
        os.makedirs(log_dir, exist_ok=True)
        fh = logging.FileHandler(
            os.path.join(log_dir, f"xk_gui_{datetime.date.today():%Y%m%d}.log"),
            encoding="utf-8")
        fh.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%H:%M:%S"))
        root.addHandler(fh)
        logger.info(f"文件日志已开启: {fh.baseFilename}")
    except Exception:  # noqa: BLE001
        logger.warning("开启文件日志失败, 仅控制台输出", exc_info=True)


def main():
    _setup_file_logging()
    if not PIL_AVAILABLE:
        print("警告: 未安装 Pillow，验证码图片将无法显示。请执行: pip install Pillow")
    root = FarmGUI()
    root.after(30000, root._schedule_auto_refresh)
    root.protocol("WM_DELETE_WINDOW", root.on_close)
    root.mainloop()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%H:%M:%S")
    main()
