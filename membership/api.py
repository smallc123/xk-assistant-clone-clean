"""
会员 API 模块 (base.apk 会员版特有)
对应 /public/membership/* 系列 HTTP 端点
"""

import logging

from network.http_client import HTTPClient

logger = logging.getLogger("xk.membership")


class MembershipAPI:
    """
    会员系统 API 封装
    处理激活、租赁、兑换码兑换、会话管理
    """

    def __init__(self, http: HTTPClient):
        self.http = http
        self.lease_id = None
        self.lease_token = None
        self.session_token = None
        self.refresh_token = None
        self.member_level = None
        self.expire_time = None

    def activate(self, device_id: str, credential: str) -> bool:
        """
        激活会员
        :param device_id: 设备唯一标识
        :param credential: 凭证
        """
        try:
            result = self.http.membership_activate(device_id, credential)
            self._parse_member_info(result)
            logger.info(f"会员激活成功: level={self.member_level}")
            return True
        except Exception as e:
            logger.error(f"会员激活失败: {e}")
            return False

    def lease(self) -> bool:
        """
        获取会员租约
        返回 lease_id、lease_token、有效期
        """
        try:
            result = self.http.membership_lease()
            body = result.get("body", result)
            self.lease_id = body.get("lease_id")
            self.lease_token = body.get("lease_token")
            self.expire_time = body.get("expire_time") or body.get("expires_at")
            logger.info(f"会员租约获取成功: lease_id={self.lease_id}")
            return True
        except Exception as e:
            logger.error(f"会员租约获取失败: {e}")
            return False

    def redeem(self, code: str) -> bool:
        """
        兑换码兑换会员
        :param code: 兑换码
        """
        try:
            result = self.http.membership_redeem(code)
            self._parse_member_info(result)
            logger.info(f"兑换码兑换成功: level={self.member_level}")
            return True
        except Exception as e:
            logger.error(f"兑换码兑换失败: {e}")
            return False

    def get_member_info(self) -> dict:
        """查询当前会员状态"""
        try:
            result = self.http.membership_me()
            self._parse_member_info(result)
            return {
                "level": self.member_level,
                "expire_time": self.expire_time,
                "lease_id": self.lease_id,
            }
        except Exception as e:
            logger.error(f"查询会员信息失败: {e}")
            return {}

    def refresh_session(self) -> bool:
        """刷新会话令牌"""
        if not self.refresh_token:
            logger.error("无 refresh_token")
            return False
        try:
            result = self.http.membership_refresh_session(self.refresh_token)
            body = result.get("body", result)
            self.session_token = body.get("session_token")
            logger.info("会话令牌已刷新")
            return True
        except Exception as e:
            logger.error(f"会话刷新失败: {e}")
            return False

    def bind_game_account(self, account_info: dict) -> bool:
        """绑定游戏账号"""
        try:
            result = self.http.membership_bind_game_account(account_info)
            logger.info("游戏账号绑定成功")
            return True
        except Exception as e:
            logger.error(f"游戏账号绑定失败: {e}")
            return False

    def is_valid(self) -> bool:
        """检查会员是否有效"""
        if not self.lease_token:
            return False
        if self.expire_time:
            import time
            expire = float(self.expire_time)
            if expire < time.time():
                return False
        return True

    def _parse_member_info(self, result: dict):
        """解析会员信息"""
        body = result.get("body", result)
        self.member_level = body.get("level") or body.get("member_level")
        self.expire_time = body.get("expire_time") or body.get("expires_at")
        self.session_token = body.get("session_token")
        self.refresh_token = body.get("refresh_token")
        self.lease_id = body.get("lease_id")
        self.lease_token = body.get("lease_token")