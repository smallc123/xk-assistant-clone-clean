"""
交易系统引擎 (base.apk 会员版特有)
对应 proxy.exchange.* 系列路由
P2P 交易市场：挂单买入/卖出、吃单、价格监控、自动抢购
"""

import time
import threading
import logging

from config import ROUTES
from network.ws_client import WSClient
from utils.storage import LocalStorage

logger = logging.getLogger("xk.exchange")


class ExchangeEngine:
    """
    P2P 交易系统引擎
    支持挂单买卖、自动抢购种子、自动兑换钻石
    手续费: 6%
    """

    FEE_RATE = 0.06

    def __init__(self, ws: WSClient, storage: LocalStorage):
        self.ws = ws
        self.storage = storage
        self._running = False
        self._thread = None
        self._stop_event = threading.Event()
        self.stats = {
            "orders_created": 0,
            "orders_cancelled": 0,
            "trades_completed": 0,
            "total_fees": 0.0,
        }

    # ====== 交易 API ======

    def create_order(self, item_type: str, quantity: int, price: float, direction: str) -> dict:
        """
        创建挂单
        :param item_type: 物品类型 (seed / diamond / crystal)
        :param quantity: 数量
        :param price: 一手价 (单价)
        :param direction: buy / sell
        :return: 订单信息
        """
        # 价格校验: 一手价必须大于 0
        if price <= 0:
            raise ValueError("一手价必须大于 0")

        # 价格需在指导价 ±10% 范围内
        # (实际校验由服务端完成)

        logger.info(f"创建挂单: {direction} {item_type} x{quantity} @{price}")
        return self.ws.request(ROUTES["exchange_create_order"], {
            "item_type": item_type,
            "quantity": quantity,
            "price": price,
            "direction": direction,
        })

    def cancel_order(self, order_id: str) -> dict:
        """取消挂单"""
        logger.info(f"取消挂单: {order_id}")
        self.stats["orders_cancelled"] += 1
        return self.ws.request(ROUTES["exchange_cancel_order"], {
            "order_id": order_id,
        })

    def take_order(self, order_id: str, quantity: int = None) -> dict:
        """
        吃单 (成交对方挂单)
        :param order_id: 订单 ID
        :param quantity: 购买数量 (None 表示全部)
        """
        body = {"order_id": order_id}
        if quantity:
            body["quantity"] = quantity
        logger.info(f"吃单: {order_id}")
        self.stats["trades_completed"] += 1
        return self.ws.request(ROUTES["exchange_take_order"], body)

    def list_orders(self, item_type: str = None, sort_by: str = "price_asc",
                    page: int = 1, page_size: int = 20) -> dict:
        """
        查询挂单列表
        :param item_type: 物品类型
        :param sort_by: price_asc / price_desc / time_desc
        :param page: 页码
        :param page_size: 每页数量
        """
        body = {
            "sort_by": sort_by,
            "page": page,
            "page_size": page_size,
        }
        if item_type:
            body["item_type"] = item_type
        return self.ws.request(ROUTES["exchange_list_orders"], body)

    def my_trades(self, page: int = 1, page_size: int = 20) -> dict:
        """查询我的交易记录"""
        return self.ws.request(ROUTES["exchange_my_trades"], {
            "page": page,
            "page_size": page_size,
        })

    def order_detail(self, order_id: str) -> dict:
        """查询订单详情"""
        return self.ws.request(ROUTES["exchange_order_detail"], {
            "order_id": order_id,
        })

    def price_points(self, item_type: str) -> dict:
        """查询价格点位"""
        return self.ws.request(ROUTES["exchange_price_points"], {
            "item_type": item_type,
        })

    def farm_board(self) -> dict:
        """农场交易看板 (综合行情)"""
        return self.ws.request(ROUTES["exchange_farm_board"])

    # ====== 自动化策略 ======

    def auto_buy_seeds(self, target_quantity: int, max_price: float = None):
        """
        自动买入种子 (吃最低价挂单)
        :param target_quantity: 目标数量
        :param max_price: 最高接受价格
        """
        try:
            orders = self.list_orders(item_type="seed", sort_by="price_asc")
            items = orders.get("body", orders).get("items", []) or orders.get("body", orders).get("orders", [])

            bought = 0
            for order in items:
                if bought >= target_quantity:
                    break
                if self._stop_event.is_set():
                    break

                price = order.get("price", 0)
                if max_price and price > max_price:
                    continue

                available = order.get("quantity", 0) or order.get("remaining", 0)
                qty = min(target_quantity - bought, available)
                if qty > 0:
                    self.take_order(order["id"], qty)
                    bought += qty
                    logger.info(f"买入种子 x{qty} @{price} (总费用: {qty * price * (1 + self.FEE_RATE):.2f})")
                    time.sleep(0.3)

            logger.info(f"种子购买完成: {bought}/{target_quantity}")
        except Exception as e:
            logger.error(f"种子自动购买失败: {e}")

    def auto_sell(self, item_type: str, quantity: int, price: float):
        """
        自动挂单卖出
        :param item_type: 物品类型
        :param quantity: 数量
        :param price: 单价
        """
        try:
            result = self.create_order(item_type, quantity, price, "sell")
            self.stats["orders_created"] += 1
            logger.info(f"挂单卖出: {item_type} x{quantity} @{price}")
            return result
        except Exception as e:
            logger.error(f"挂单卖出失败: {e}")

    def get_market_price(self, item_type: str) -> dict:
        """
        获取市场行情
        :return: {"lowest_ask": 最低卖价, "highest_bid": 最高买价, "last_price": 最新成交价}
        """
        try:
            board = self.farm_board()
            body = board.get("body", board)
            return {
                "lowest_ask": body.get("lowest_ask", 0),
                "highest_bid": body.get("highest_bid", 0),
                "last_price": body.get("last_price", 0),
                "volume": body.get("volume", 0),
            }
        except Exception as e:
            logger.error(f"获取行情失败: {e}")
            return {}

    # ====== 生命周期 ======

    def start(self):
        """启动交易系统"""
        if self._running:
            return
        self._running = True
        self._stop_event.clear()
        logger.info("交易系统已启动")

    def stop(self):
        """停止交易系统"""
        self._running = False
        self._stop_event.set()
        logger.info("交易系统已停止")

    def is_running(self) -> bool:
        return self._running

    def get_stats(self) -> dict:
        return dict(self.stats)