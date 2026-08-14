"""
认证流程 — 基于 2026-08-12 新抓包 (capture.pcap) + base.apk 反编译适配

=== 协议事实 (抓包实测 + APK 逆向) ===
  1. 连接后先发 Pomelo JSON 握手 (pkg 0x01) → 服务器回 code=200 → ACK (pkg 0x02)
  2. 请求格式: [flag=0x00][id 1B][route_len][route][protobuf payload]
  3. 所有请求带设备标识 device_id (32 位 hex，protobuf field3)
  4. 登录流程 (getimagecaptcha → sendverificationcode → login) 均为明文 protobuf
  5. getimagecaptcha 响应 field4: {field1: captcha_id, field2: PNG 图片字节}
  6. sendverificationcode 请求 field2: {field1: 手机号, field2: captcha_id, field3: 图片验证码内容}
  7. login 请求 field2: {field1: 手机号, field2: 短信验证码}，响应 field4 = JWT
  8. 有 20 秒验证码获取频率限制 (频繁请求报 "please wait 20 seconds")

=== 登录后密钥交换 (反编译 Lq1/m;->h 确认) ===
  1. keyexchangestart 请求 {3: device_id}
     → 响应外层 {4: 内层}，内层 = {1: RSA公钥 PEM, 2: key_id(22字符), 3: key_extra(32字符), 4: server_ts}
  2. sessionKey = base64(SecureRandom 32 字节)  [Base64.NO_WRAP]
  3. JSON = {"sessionKey": b64, "nonce": key_extra, "uid": uid, "timestamp": now/1000}
  4. RSA 加密 JSON (RSA/ECB/PKCS1Padding，4096 位公钥)
  5. keyexchangefinish 请求:
       inner = {1: key_id, 2: RSA密文原始字节, 3: base64(RSA密文)}
       body  = {2: inner, 3: device_id}
     → 成功响应 {1: 82, 3: 200, 4: {1:1, 2:uid, 3:ts}, 5: 'success'} (field1 != 0 即成功)
  6. 之后业务请求加密: body = {2: base64(Salted__ AES 密文), 3: device_id}
     AES 密钥 = sessionKey base64 字符串的 UTF-8 字节 (OpenSSL EVP_BytesToKey MD5 派生 key+IV)
"""

import base64
import json
import logging
import os
import secrets
import threading
import time

from Crypto.Cipher import PKCS1_v1_5
from Crypto.PublicKey import RSA

from config import ROUTES
from network.ws_client import WSClient, encode_protobuf, parse_protobuf, _parse_protobuf, _read_varint

logger = logging.getLogger("xk.auth")

# 设备标识文件名 (32 位 hex，与 App 的 SharedPreferences device_id 一致)
# 使用基于项目目录的绝对路径，避免从其他目录启动脚本时生成新的 device_id
_PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEVICE_ID_FILE = os.path.join(_PROJECT_DIR, "device_id.txt")
SESSION_FILE = os.path.join(_PROJECT_DIR, "session.json")


def load_or_create_device_id(filepath: str = DEVICE_ID_FILE) -> str:
    """
    加载或生成设备标识 device_id (32 位 hex = 16 字节随机数 hex 编码)。
    APK 逆向: App 用 [0-9a-fA-F]{32} + %02x 格式生成并存入 SharedPreferences。
    抓包中所有请求的 protobuf field3 即为该值。
    """
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                did = f.read().strip()
            if did and len(did) == 32 and all(c in "0123456789abcdefABCDEF" for c in did):
                return did.lower()
        except OSError:
            pass
    import secrets
    did = secrets.token_hex(16)
    try:
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(did)
    except OSError as e:
        logger.warning(f"保存 device_id 失败: {e}")
    logger.info(f"已生成新设备标识 device_id: {did}")
    return did


class AuthManager:
    """
    认证管理器 — 新协议 (抓包实测):
    验证码登录阶段消息为明文 protobuf，无需密钥交换/加密。
    保留属性 (cipher/session_key_b64) 仅为兼容 HTTP 客户端接口，均为 None。
    """

    def __init__(self, ws_client: WSClient):
        self.ws = ws_client
        self.device_id: str = load_or_create_device_id()
        self.cipher = None            # 验证码阶段无加密，保留属性兼容 HTTP 层
        self.session_key_b64: str = None
        self.login_token: str = None          # JWT (login 响应 field4)
        self.login_token_encrypted: str = None
        self.user_id: str = None
        self.phone: str = None
        self.token_md5: str = None
        self.balance_crystal: float = None   # 晶体余额 (login/fastlogin 响应 field13)
        self.balance_key: float = None       # 钥匙余额 (login/fastlogin 响应 field14)
        # 风控保护 (2026-08-14): 挂机期间周期性 fast_login 会被服务器判为异常登录并踢线,
        # 实测每期 1 次 → 连接被踢 → "下注几期后卡住"。互斥 + 限频: 同一时间只允许
        # 一次调用, min_interval 秒内重复调用直接拒绝 (登录/重连等必要路径不受影响,
        # 配合重连指数退避, 风控冷却期内不会疯狂重连把账号越拉越黑)。
        self._fast_login_lock = threading.Lock()
        self._last_fast_login_ts = 0.0
        self._fast_login_min_interval = 30.0
        self.last_fast_login_error: str = None  # 最近一次 fast_login 失败原因 (供 GUI 展示)

    # ====== 密钥交换 (登录成功后调用，之后业务数据 AES 加密) ======

    @staticmethod
    def _parse_top(data: bytes) -> dict:
        """解析 protobuf 顶层字段，返回 {field: (wire_type, value)}"""
        out = {}
        off = 0
        while off < len(data):
            try:
                tag, off = _read_varint(data, off)
            except IndexError:
                break
            if tag == 0:
                break
            fn, wt = tag >> 3, tag & 7
            if wt == 0:
                v, off = _read_varint(data, off)
                out[fn] = ("varint", v)
            elif wt == 2:
                ln, off = _read_varint(data, off)
                v = data[off:off + ln]
                off += ln
                out[fn] = ("bytes", v)
            else:
                break
        return out

    def key_exchange(self) -> bool:
        """
        完整密钥交换 (登录成功后调用，抓包 + base.apk 反编译确认的流程):
          keyexchangestart → 解析 RSA 公钥/key_id/key_extra
          sessionKey = base64(32B SecureRandom)，RSA 加密 {"sessionKey", "nonce", "uid", "timestamp"}
          keyexchangefinish → {2: {1: key_id, 2: RSA密文, 3: base64(RSA密文)}, 3: device_id}
        成功后设置 self.session_key_b64 / self.cipher，并在 WSClient 注册加解密钩子。
        """
        if self.session_key_b64:
            return True
        try:
            # 1. keyexchangestart
            raw = self.ws.request_raw(
                ROUTES["key_exchange_start"], encode_protobuf({3: self.device_id}), timeout=8)
            f = self._parse_top(raw)
            if 4 not in f:
                logger.error(f"keyexchangestart 响应无 field4: {sorted(f.keys())}")
                return False
            inner = self._parse_top(f[4][1])
            pem = inner[1][1].decode("utf-8")
            key_id = inner[2][1].decode("utf-8")
            key_extra = inner[3][1].decode("utf-8")

            # 2. sessionKey + JSON + RSA 加密
            session_key_b64 = base64.b64encode(secrets.token_bytes(32)).decode()
            json_obj = {
                "sessionKey": session_key_b64,
                "nonce": key_extra,
                "uid": int(self.user_id or 0),
                "timestamp": int(time.time()),
            }
            public_key = RSA.import_key(pem)
            rsa_ct = PKCS1_v1_5.new(public_key).encrypt(
                json.dumps(json_obj, separators=(",", ":")).encode("utf-8"))
            b64_ct = base64.b64encode(rsa_ct).decode()

            # 3. keyexchangefinish
            inner_body = encode_protobuf({1: key_id, 2: rsa_ct, 3: b64_ct})
            body = encode_protobuf({2: inner_body, 3: self.device_id})
            raw2 = self.ws.request_raw(ROUTES["key_exchange_finish"], body, timeout=8)
            f2 = self._parse_top(raw2)
            f1 = f2.get(1)
            ok = f1 is not None and f1[0] == "varint" and f1[1] != 0
            if not ok:
                err = f2.get(5)
                logger.error(f"keyexchangefinish 失败: field5={err[1] if err else f2}")
                return False

            self.session_key_b64 = session_key_b64
            from crypto.aes_cbc import AESCBCipher
            self.cipher = AESCBCipher(session_key_b64.encode())
            self._register_crypto_hooks()
            logger.info(f"密钥交换成功 session_key={session_key_b64[:12]}...")
            return True
        except Exception as e:
            logger.error(f"密钥交换异常: {type(e).__name__}: {e}")
            return False

    def _register_crypto_hooks(self):
        """在 WSClient 注册自动加解密钩子 (登录后业务请求自动 AES 加密)"""
        from crypto.aes_cbc import AESCBCipher
        cipher = self.cipher
        device_id = self.device_id

        def encrypt_body(plain_body: bytes) -> bytes:
            # 抓包实测 (captureone.pcap): 加密明文 = base64(protobuf bytes),
            # 而非裸 protobuf —— stakeratio 11B protobuf → base64 16 字符 → pad 32B 密文 64 字符
            b64 = base64.b64encode(plain_body).decode("utf-8")
            enc = cipher.encrypt(b64)
            return encode_protobuf({2: enc["ciphertext"], 3: device_id})

        def decrypt_response(payload: bytes):
            """解密响应: field4 = base64(Salted__密文) → protobuf 字节；非加密响应返回 None。
            实测 (test_keyfinish_correct 2026-08-13): 服务器响应明文 = base64(protobuf)，
            AES 解密后须再 base64 解码才得到 protobuf (与请求方向一致)。
            注意: 不能用 _parse_protobuf 完整消费校验，protobuf 含 group(3/4) 等
            未知 wire_type 时会提前中断导致误判为裸 protobuf。"""
            try:
                f = self._parse_top(payload)
                if 4 in f and f[4][0] == "bytes":
                    s = f[4][1].decode("utf-8")
                    if s.startswith("U2FsdGVkX1"):
                        pt = cipher.decrypt_bytes({"ciphertext": s})
                        try:
                            decoded = base64.b64decode(pt, validate=True)
                            if decoded:
                                return decoded
                        except Exception:
                            pass
                        return pt
            except Exception:
                pass
            return None

        self.ws.crypto = {"encrypt": encrypt_body, "decrypt": decrypt_response}

    def key_exchange_via_http(self, http_client, public_key_pem: str = None) -> bool:
        """旧协议 HTTP 密钥交换，新协议不需要，直接返回 True"""
        logger.warning("新协议无需 HTTP 密钥交换，跳过")
        return True

    # ====== 登录流程 ======

    def get_captcha(self) -> dict:
        """
        获取图片验证码 (通过 WebSocket)。
        请求 payload (抓包实测): protobuf {field2: {field1: device_id}, field3: device_id}
        响应 field4: {field1: captcha_id, field2: PNG 图片字节}
        返回: {"captcha_id": str, "image": bytes}；失败返回 {"error": str}
        """
        payload = encode_protobuf({
            2: encode_protobuf({1: self.device_id}),
            3: self.device_id,
        })
        response = self.ws.request(ROUTES["get_captcha"], payload)
        if not isinstance(response, dict):
            return {"error": f"响应异常: {str(response)[:120]}"}
        field4 = response.get(4)
        if isinstance(field4, dict):
            captcha_id = field4.get(1)
            image = field4.get(2)
            if isinstance(image, str):
                image = image.encode('latin-1', errors='ignore')
            if captcha_id and image:
                return {"captcha_id": str(captcha_id), "image": image}
        # 错误信息在 field5 (如验证码获取过于频繁, 需等待 20 秒)
        err = response.get(5)
        return {"error": str(err) if err else f"响应无图片: {str(response)[:120]}"}

    def send_verification_code(self, phone: str, captcha_id: str, captcha_text: str) -> bool:
        """
        发送短信验证码。
        请求 payload (抓包实测): protobuf {
          field2: {field1: phone, field2: captcha_id, field3: 图片验证码内容},
          field3: device_id
        }
        :param phone: 手机号
        :param captcha_id: getimagecaptcha 返回的 captcha_id
        :param captcha_text: 用户从图片中读出的验证码内容
        """
        payload = encode_protobuf({
            2: encode_protobuf({
                1: phone,
                2: captcha_id,
                3: captcha_text,
            }),
            3: self.device_id,
        })
        try:
            response = self.ws.request(ROUTES["send_code"], payload)
            logger.debug(f"发送验证码响应: {response}")
            err = response.get(5) if isinstance(response, dict) else None
            if err and "success" not in str(err).lower():
                logger.error(f"发送验证码被拒绝: {err}")
                return False
            logger.info(f"验证码已发送至 {phone}")
            return True
        except TimeoutError:
            logger.error(f"发送验证码超时: {phone}")
            return False
        except Exception as e:
            logger.error(f"发送验证码失败: {type(e).__name__}: {e}")
            return False

    def login(self, phone: str, sms_code: str) -> bool:
        """
        手机号 + 短信验证码登录。
        请求 payload (抓包实测): protobuf {
          field2: {field1: phone, field2: sms_code}, field3: device_id
        }
        响应 field4 = JWT (含 uid/username)。
        """
        payload = encode_protobuf({
            2: encode_protobuf({
                1: phone,
                2: sms_code,
            }),
            3: self.device_id,
        })
        try:
            response = self.ws.request(ROUTES["login"], payload)
            logger.debug(f"登录响应: {response}")

            err = response.get(5) if isinstance(response, dict) else None
            if err and "success" not in str(err).lower():
                logger.error(f"登录被拒绝: {err}")
                return False

            # 抓包实测: login 响应 field4 是用户信息 protobuf:
            #   field1=uid, field3=昵称, field4=手机号, field15=JWT, field21=时间戳
            user_info = response.get(4) if isinstance(response, dict) else None
            if isinstance(user_info, dict):
                self.user_info = user_info
                self.login_token = user_info.get(15) or user_info.get("token")
                self.user_id = str(user_info.get(1) or "") or None
                self.nickname = user_info.get(3)
                self.phone = user_info.get(4) or phone
                self.token_md5 = None
                # 抓包实测: field13=晶体, field14=钥匙 (onAssetChange field1/2 对应)
                self.balance_crystal = user_info.get(13)
                self.balance_key = user_info.get(14)
                logger.info(f"登录成功: user_id={self.user_id} 昵称={self.nickname} "
                            f"晶体={self.balance_crystal} 钥匙={self.balance_key}")
                return True

            logger.error(f"登录失败 (无用户信息): {response}")
            return False
        except TimeoutError as e:
            logger.error(f"登录超时: {e}")
            return False
        except Exception as e:
            logger.error(f"登录异常: {type(e).__name__}: {e}")
            return False

    @staticmethod
    def _parse_jwt_uid(jwt: str):
        """从 JWT 中解析 uid (payload 段 base64url 解码)"""
        try:
            import base64
            parts = jwt.split(".")
            if len(parts) >= 2:
                payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
                payload_json = base64.urlsafe_b64decode(payload_b64).decode('utf-8')
                data = json.loads(payload_json)
                return data.get("uid") or data.get("user_id")
        except Exception as e:
            logger.debug(f"JWT uid 解析失败: {e}")
        return None

    def fast_login(self) -> bool:
        """快速登录 (使用缓存的 JWT)。响应 field4 = 用户信息 protobuf (field1=uid)。
        风控保护: 互斥锁串行化并发调用 + 限频 (min_interval 秒内重复调用直接拒绝),
        防止 GUI 余额刷新 / 农场刷新 / 自动重连多路并发 fast_login 被服务器判为
        异常登录踢线 (2026-08-14 实测: 每期 1 次 → 连接被踢 → 下注几期后卡住)。"""
        # 互斥 + 限频: 同一时间只允许一次调用, 限频窗口内重复调用直接返回失败。
        # 无论成败都更新时间戳, 避免失败后短时间反复重试触发风控。
        self.last_fast_login_error = None
        with self._fast_login_lock:
            _now = time.time()
            if _now - self._last_fast_login_ts < self._fast_login_min_interval:
                self.last_fast_login_error = (
                    f"客户端限频拦截 (距上次快速登录 {_now - self._last_fast_login_ts:.0f}s"
                    f" < {self._fast_login_min_interval:.0f}s), 已跳过本次快速登录")
                logger.warning(self.last_fast_login_error)
                return False
            self._last_fast_login_ts = _now
        if not self.login_token:
            self.last_fast_login_error = "无缓存 token (会话文件缺失或损坏), 需重新登录"
            logger.error(self.last_fast_login_error)
            return False
        try:
            # 发送前检查连接: 连接已死时快速失败, 避免请求挂在死连接上等满 8s 超时
            # (风控踢线后 TCP 半开: send 可能成功但响应永远不来 → 白等一个超时周期)
            if callable(getattr(self.ws, "is_connected", None)) and not self.ws.is_connected():
                self.last_fast_login_error = "连接已断开, 跳过快速登录"
                logger.warning(self.last_fast_login_error)
                return False
            response = self.ws.request(ROUTES["fast_login"], self._encode_token_payload(), timeout=8)
            logger.debug(f"快速登录响应: {response}")

            user_info = response.get(4) if isinstance(response, dict) else None
            if isinstance(user_info, dict) and user_info.get(1):
                self.user_id = str(user_info.get(1))
                self.nickname = user_info.get(3) or self.nickname
                self.phone = user_info.get(4) or self.phone
                # 抓包实测: field13=晶体, field14=钥匙 (onAssetChange field1/2 对应)
                self.balance_crystal = user_info.get(13) if user_info.get(13) is not None else self.balance_crystal
                self.balance_key = user_info.get(14) if user_info.get(14) is not None else self.balance_key
                logger.info(f"快速登录成功: user_id={self.user_id} 昵称={self.nickname} "
                            f"晶体={self.balance_crystal} 钥匙={self.balance_key}")
                return True
            # 服务器拒绝: 提取错误消息 (参考下注响应: 错误在字符串字段 3/4/5)
            if isinstance(response, dict):
                err = response.get(5) or response.get(4) or response.get(3)
                msg = err if isinstance(err, str) and err.strip() else repr(response)[:200]
                self.last_fast_login_error = f"服务器拒绝: {msg}"
            else:
                self.last_fast_login_error = f"服务器响应异常: {response!r}"
            logger.error(f"快速登录失败: {self.last_fast_login_error}")
            return False
        except Exception as e:
            self.last_fast_login_error = f"请求异常: {type(e).__name__}: {e}"
            logger.error(f"快速登录异常: {self.last_fast_login_error}")
            return False

    def _encode_token_payload(self) -> bytes:
        """fastlogin 请求 payload (带 device_id)"""
        return encode_protobuf({
            2: encode_protobuf({1: self.login_token}),
            3: self.device_id,
        })

    # ====== 用户信息 ======

    def get_user_info(self) -> dict:
        """获取用户信息"""
        return self.ws.request(ROUTES["user_info"])

    def get_asset_record(self) -> dict:
        """获取资产记录"""
        return self.ws.request(ROUTES["asset_record"])

    # ====== 会话管理 ======

    def save_session(self, filepath: str = None):
        """保存会话到本地文件"""
        if filepath is None:
            filepath = SESSION_FILE
        data = {
            "login_token": self.login_token,
            "user_id": self.user_id,
            "phone": self.phone,
            "token_md5": self.token_md5,
        }
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        logger.info(f"会话已保存到 {filepath}")

    def load_session(self, filepath: str = None) -> bool:
        """从本地文件加载会话 (兼容旧版 login_token 为 protobuf dict 的格式)"""
        if filepath is None:
            filepath = SESSION_FILE
        if not os.path.exists(filepath):
            return False
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                data = json.load(f)
            token = data.get("login_token")
            if isinstance(token, dict):
                # 旧版 session.json: login_token = 用户信息 protobuf dict，field15 才是 JWT
                self.login_token = token.get("15")
                if not self.user_id:
                    self.user_id = str(token.get("1") or "") or None
                if not self.phone:
                    self.phone = token.get("4")
                # 恢复余额 (field13=晶体, field14=钥匙)
                if token.get("13") is not None:
                    self.balance_crystal = token.get("13")
                if token.get("14") is not None:
                    self.balance_key = token.get("14")
            else:
                self.login_token = token
            self.user_id = data.get("user_id") or self.user_id
            self.phone = data.get("phone") or self.phone
            self.token_md5 = data.get("token_md5")
            logger.info(f"会话已加载: user_id={self.user_id}")
            return bool(self.login_token)
        except Exception as e:
            logger.error(f"加载会话失败: {e}")
            return False

    # ====== 工具方法 ======

    @staticmethod
    def _encode_json(data: dict) -> bytes:
        """将 dict 编码为明文 JSON bytes 作为请求 body (待验证: 服务器可能要求 protobuf)"""
        return json.dumps(data, ensure_ascii=False).encode('utf-8')

    @staticmethod
    def _extract_value(response, key: str):
        """从响应 dict 中提取字段值 (兼容直接字段与嵌套 body/字段号)"""
        if not isinstance(response, dict):
            return None
        if key in response:
            return response[key]
        body = response.get("body")
        if isinstance(body, dict) and key in body:
            return body[key]
        if isinstance(body, str):
            try:
                body = json.loads(body)
                if isinstance(body, dict) and key in body:
                    return body[key]
            except (json.JSONDecodeError, TypeError):
                pass
        return None
