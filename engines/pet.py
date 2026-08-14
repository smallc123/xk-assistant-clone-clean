"""
萌宠生产线引擎 (base.apk 会员版特有)
对应 proxy.petprodline.* 系列路由
"""

import time
import threading
import logging

from config import ROUTES
from network.ws_client import WSClient
from utils.storage import LocalStorage

logger = logging.getLogger("xk.pet")


class PetEngine:
    """
    萌宠生产线引擎
    自动领取生产产出、查询总产量
    """

    def __init__(self, ws: WSClient, storage: LocalStorage):
        self.ws = ws
        self.storage = storage
        self._running = False
        self._thread = None
        self._stop_event = threading.Event()
        self.stats = {
            "total_production": 0,
            "claim_count": 0,
        }

    # ====== 萌宠 API ======

    def claim_production(self) -> dict:
        """领取生产产出"""
        self.stats["claim_count"] += 1
        return self.ws.request(ROUTES["pet_claim_production"])

    def get_total_production(self) -> dict:
        """查询总产量"""
        return self.ws.request(ROUTES["pet_total_production"])

    # ====== 自动化 ======

    def _automation_loop(self):
        """萌宠生产线自动化循环"""
        while self._running and not self._stop_event.is_set():
            try:
                # 查询总产量
                total = self.get_total_production()
                body = total.get("body", total)
                production = body.get("production", 0) or body.get("total", 0)
                self.stats["total_production"] = production

                # 领取产出
                if production > 0 or body.get("can_claim"):
                    result = self.claim_production()
                    logger.info(f"领取萌宠产出: {production}")
                    time.sleep(0.5)

            except Exception as e:
                logger.error(f"萌宠生产线异常: {e}")

            # 每 60 秒检查一次
            self._stop_event.wait(timeout=60)

    def start(self):
        """启动萌宠生产线自动化"""
        if self._running:
            return
        self._running = True
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._automation_loop, daemon=True)
        self._thread.start()
        logger.info("萌宠生产线已启动")

    def stop(self):
        """停止萌宠生产线"""
        self._running = False
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5)
        logger.info("萌宠生产线已停止")

    def is_running(self) -> bool:
        return self._running

    def get_stats(self) -> dict:
        return dict(self.stats)