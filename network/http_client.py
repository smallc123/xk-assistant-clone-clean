"""
HTTP REST API 客户端
对应 base.apk 中 Lt1/a 和 Lt1/c 类
"""

import json
import time
import base64
import logging
import requests

from config import HTTP_BASE, APP_VERSION_CODE, CLIENT_ID
from crypto.aes_cbc import AESCBCipher

logger = logging.getLogger("xk.http")


class HTTPClient:
    """
    HTTP API 客户端
    支持自定义 X-XK-* 请求头和加密请求体
    """

    def __init__(self):
        self.session = requests.Session()
        self.cipher: AESCBCipher = None
        self.session_key_b64: str = None  # RSA 加密后的 sessionKey (Base64)
        self._client_id = CLIENT_ID

    def set_crypto(self, cipher: AESCBCipher, encrypted_key_b64: str):
        """设置加密器 (密钥交换完成后调用)"""
        self.cipher = cipher
        self.session_key_b64 = encrypted_key_b64

    # ====== 自定义请求头 ======

    def _build_headers(self, encrypt: bool = False) -> dict:
        """构建 X-XK-* 自定义请求头"""
        headers = {
            "X-XK-App-Version": str(APP_VERSION_CODE),
            "X-XK-Client-Id": self._client_id,
            "X-XK-Crypto-Version": "1",
            "X-XK-Timestamp": str(int(time.time() * 1000)),
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        if encrypt and self.cipher and self.session_key_b64:
            headers["X-XK-Encrypted"] = "true"
            headers["X-XK-Key"] = self.session_key_b64
            headers["X-XK-Nonce"] = base64.b64encode(
                str(int(time.time() * 1000000)).encode()
            ).decode()[:16]

        return headers

    # ====== HTTP 方法 ======

    def get(self, path: str, params: dict = None, encrypt: bool = False) -> dict:
        """GET 请求"""
        url = f"{HTTP_BASE}{path}"
        headers = self._build_headers(encrypt)
        try:
            resp = self.session.get(url, headers=headers, params=params, timeout=15)
            resp.raise_for_status()
            return self._parse_response(resp, encrypt)
        except requests.RequestException as e:
            logger.error(f"GET {path} 失败: {e}")
            raise

    def post(self, path: str, data: dict = None, encrypt: bool = False) -> dict:
        """POST 请求"""
        url = f"{HTTP_BASE}{path}"
        headers = self._build_headers(encrypt)

        if encrypt and self.cipher:
            # 加密请求体
            encrypted = self.cipher.encrypt_json(data or {})
            body = json.dumps(encrypted)
        else:
            body = json.dumps(data or {}, ensure_ascii=False)

        try:
            resp = self.session.post(url, headers=headers, data=body, timeout=15)
            resp.raise_for_status()
            return self._parse_response(resp, encrypt)
        except requests.RequestException as e:
            logger.error(f"POST {path} 失败: {e}")
            raise

    def get_stream(self, path: str, on_event: callable, params: dict = None):
        """
        SSE 流式请求 (用于战斗实时流)
        :param path: API 路径
        :param on_event: 事件回调函数 on_event(event_data: dict)
        :param params: 查询参数
        """
        url = f"{HTTP_BASE}{path}"
        headers = self._build_headers()
        headers["Accept"] = "text/event-stream"
        headers["Cache-Control"] = "no-cache"

        try:
            resp = self.session.get(url, headers=headers, params=params, stream=True, timeout=30)
            resp.raise_for_status()

            for line in resp.iter_lines(decode_unicode=True):
                if not line:
                    continue
                if line.startswith("data: "):
                    data_str = line[6:]
                    try:
                        event_data = json.loads(data_str)
                        # 尝试解密 SSE 事件
                        if self.cipher and "ciphertext" in event_data:
                            event_data = self.cipher.decrypt_json(event_data)
                        on_event(event_data)
                    except json.JSONDecodeError:
                        logger.warning(f"SSE 数据解析失败: {data_str[:100]}")
                    except Exception as e:
                        logger.error(f"SSE 事件处理异常: {e}")
        except requests.RequestException as e:
            logger.error(f"SSE 流连接失败: {e}")
            raise

    def _parse_response(self, resp: requests.Response, encrypted: bool) -> dict:
        """解析响应"""
        # 获取服务器时间
        server_time = resp.headers.get("X-XK-Server-Time")
        if server_time:
            logger.debug(f"服务器时间: {server_time}")

        try:
            data = resp.json()
        except json.JSONDecodeError:
            return {"raw": resp.text}

        # 解密响应
        if encrypted and self.cipher and isinstance(data, dict) and "ciphertext" in data:
            try:
                data = self.cipher.decrypt_json(data)
            except Exception as e:
                logger.error(f"响应解密失败: {e}")

        return data

    # ====== 业务 API ======

    def check_version(self) -> dict:
        """检查应用版本更新"""
        from config import API_VERSION
        return self.get(API_VERSION)

    def get_control(self) -> dict:
        """获取服务端控制配置"""
        from config import API_CONTROL
        return self.get(API_CONTROL)

    def get_battle_records(self, limit: int = 100) -> dict:
        """获取战斗历史记录"""
        from config import API_BATTLE_RECORDS
        return self.get(API_BATTLE_RECORDS)

    def get_battle_status(self) -> dict:
        """获取当前战斗状态"""
        from config import API_BATTLE_STATUS
        return self.get(API_BATTLE_STATUS)

    def get_battle_stream(self, on_event: callable):
        """获取战斗 SSE 实时流"""
        from config import API_BATTLE_STREAM
        return self.get_stream(API_BATTLE_STREAM, on_event)

    # ====== 会员 API (base.apk 特有) ======

    def membership_activate(self, device_id: str, credential: str) -> dict:
        """激活会员"""
        from config import API_MEMBERSHIP_ACTIVATE
        return self.post(API_MEMBERSHIP_ACTIVATE, {
            "device_id": device_id,
            "credential": credential,
        }, encrypt=True)

    def membership_lease(self) -> dict:
        """获取会员租约"""
        from config import API_MEMBERSHIP_LEASE
        return self.post(API_MEMBERSHIP_LEASE, encrypt=True)

    def membership_redeem(self, code: str) -> dict:
        """兑换码兑换会员"""
        from config import API_MEMBERSHIP_REDEEM
        return self.post(API_MEMBERSHIP_REDEEM, {"code": code}, encrypt=True)

    def membership_me(self) -> dict:
        """查询当前会员信息"""
        from config import API_MEMBERSHIP_ME
        return self.get(API_MEMBERSHIP_ME, encrypt=True)

    def membership_refresh_session(self, refresh_token: str) -> dict:
        """刷新会员会话"""
        from config import API_MEMBERSHIP_SESSION_REFRESH
        return self.post(API_MEMBERSHIP_SESSION_REFRESH, {
            "refresh_token": refresh_token,
        }, encrypt=True)

    def membership_bind_game_account(self, account_info: dict) -> dict:
        """绑定游戏账号"""
        from config import API_MEMBERSHIP_GAME_ACCOUNTS_BIND
        return self.post(API_MEMBERSHIP_GAME_ACCOUNTS_BIND, account_info, encrypt=True)

    def close(self):
        """关闭会话"""
        self.session.close()