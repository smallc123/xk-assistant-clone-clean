"""
WebSocket 客户端 — 基于 2026-08-12 新抓包 (capture.pcap) 实测协议重写

真实协议格式 (从 capture.pcap 直接解析确认，含完整登录流程):

=== Pomelo package 层 ===
  客户端 → 服务端 与 服务端 → 客户端 均为 Binary 帧 (opcode=2):
    [1B: pkg_type] [3B: body_len(big-endian)] [body]
    pkg_type:
      0x01 = 握手 (body=JSON), 0x02 = 握手 ACK, 0x03 = 心跳, 0x04 = 业务消息

=== 业务消息 body 层 ===
  客户端请求: [flag=0x00][id 1B][route_len 1B][route(utf-8)][payload(protobuf)]
  服务器响应: [flag=0x04][id 1B][payload(protobuf)]   (0x14 = zlib 压缩)
  服务器推送: [flag=0x06][route_len 1B][route][payload]  (0x16 = zlib 压缩)
  例(请求): 04 00 00 6b | 00 33 1d proxy.account.getimagecaptcha | 12 22 0a 20 ...
            ├─ pkg头 ────┤  ├──── 路由区 ────────────────────┤  ├─ protobuf ─┤

=== 关键事实 (来自 capture.pcap 实测) ===
  1. 连接后必须发送 Pomelo JSON 握手 (pkg 0x01)，服务器回 code=200 后发 ACK (pkg 0x02)
  2. 请求 flag=0x00、id 为 1 字节递增 (抓包从 0x33 开始)，响应按 id 匹配 (无 route)
  3. 登录流程 (验证码阶段) payload 为明文 protobuf，不加密
  4. 所有请求带设备标识 device_id (32 位 hex，即抓包中 field3 的固定值)
  5. 登录成功后再做 keyexchangestart/finish，之后业务数据才 AES 加密
"""

import struct
import zlib
import json
import time
import threading
import logging

import websocket

from config import WS_URL

logger = logging.getLogger("xk.ws")

# ====== 消息类型 ======
PKG_HANDSHAKE = 0x01   # 握手请求/响应
PKG_HANDSHAKE_ACK = 0x02  # 握手 ACK
PKG_HEARTBEAT = 0x03
PKG_DATA = 0x04

# ====== body flag ======
FLAG_REQUEST = 0x00  # 客户端请求: [flag][id 1B][route_len][route][payload]
FLAG_RESPONSE = 0x04  # 服务器响应: [flag][id 1B][payload] (按 id 匹配，无 route)
FLAG_RESPONSE_ZLIB = 0x14  # 响应 zlib 压缩
FLAG_PUSH = 0x06   # 服务器推送明文: [flag][route_len][route][payload]
FLAG_PUSH_ZLIB = 0x16  # 推送 zlib 压缩

# ====== Protobuf 解析 (字段号 -> 值) ======


def _read_varint(data: bytes, offset: int) -> tuple:
    """读取 protobuf varint，返回 (value, new_offset)"""
    value = 0
    shift = 0
    while offset < len(data):
        byte = data[offset]
        value |= (byte & 0x7F) << shift
        offset += 1
        if (byte & 0x80) == 0:
            break
        shift += 7
        if shift > 63:
            break
    return value, offset


def _append_field(result: dict, field_number: int, value):
    """
    向解析结果写入字段值，自动处理 repeated 字段 (同字段号多次出现):
      - 已有 dict + 新 dict   → 合并为 [dict, dict]
      - 已有 list + 新 dict   → list.append
      - 其余情况 (标量/不同型) → 覆盖 (最后一次生效)
    """
    if field_number in result:
        old = result[field_number]
        if isinstance(old, dict) and isinstance(value, dict):
            result[field_number] = [old, value]
        elif isinstance(old, list) and isinstance(value, dict):
            old.append(value)
        else:
            result[field_number] = value
    else:
        result[field_number] = value


def _parse_protobuf(data: bytes, depth: int = 0):
    """
    解析 protobuf 为 dict，返回 (result, consumed)。
    consumed = 成功解析的字节数，用于严格判定嵌套 protobuf。
    同字段号多次出现 (repeated) 自动合并为 list。
    """
    result = {}
    offset = 0
    while offset < len(data):
        try:
            tag, offset = _read_varint(data, offset)
        except IndexError:
            break
        if tag == 0:
            break
        field_number = tag >> 3
        wire_type = tag & 0x07

        try:
            if wire_type == 0:  # Varint
                value, offset = _read_varint(data, offset)
                _append_field(result, field_number, value)
            elif wire_type == 1:  # 64-bit (double)
                if offset + 8 > len(data):
                    break
                value = struct.unpack('<d', data[offset:offset + 8])[0]
                _append_field(result, field_number, value)
                offset += 8
            elif wire_type == 2:  # Length-delimited
                length, offset = _read_varint(data, offset)
                value = data[offset:offset + length]
                offset += length
                # 嵌套 protobuf 判定: 必须完整消费整个 value (否则误伤字符串/二进制数据)
                if length > 0 and depth < 8:
                    sub, consumed = _parse_protobuf(value, depth + 1)
                    if consumed == len(value) and sub:
                        _append_field(result, field_number, sub)
                        continue
                try:
                    _append_field(result, field_number, value.decode('utf-8'))
                except UnicodeDecodeError:
                    _append_field(result, field_number, value)
            elif wire_type == 5:  # 32-bit
                if offset + 4 > len(data):
                    break
                value = struct.unpack('<f', data[offset:offset + 4])[0]
                _append_field(result, field_number, value)
                offset += 4
            else:
                logger.debug(f"未知 wire_type={wire_type} 字段={field_number}")
                break
        except (IndexError, struct.error):
            break
    return result, offset


def parse_protobuf(data: bytes, depth: int = 0) -> dict:
    """解析 protobuf 为 dict，键为字段号。"""
    result, _ = _parse_protobuf(data, depth)
    return result


def encode_protobuf(fields: dict) -> bytes:
    """
    简易 protobuf 编码: {字段号: 值} → bytes
    支持 int (varint) / float (double) / str (length-delimited) / bytes / dict (嵌套)
    """
    out = b""

    def _varint(value: int) -> bytes:
        value &= 0xFFFFFFFFFFFFFFFF
        b = bytearray()
        while True:
            byte = value & 0x7F
            value >>= 7
            if value:
                b.append(byte | 0x80)
            else:
                b.append(byte)
                break
        return bytes(b)

    def _tag(field: int, wire: int) -> bytes:
        return _varint((field << 3) | wire)

    for field, value in sorted(fields.items()):
        if value is None:
            continue
        if isinstance(value, bool):
            out += _tag(field, 0) + _varint(1 if value else 0)
        elif isinstance(value, int):
            out += _tag(field, 0) + _varint(value)
        elif isinstance(value, float):
            out += _tag(field, 1) + struct.pack('<d', value)
        elif isinstance(value, str):
            raw = value.encode('utf-8')
            out += _tag(field, 2) + _varint(len(raw)) + raw
        elif isinstance(value, bytes):
            out += _tag(field, 2) + _varint(len(value)) + value
        elif isinstance(value, dict):
            raw = encode_protobuf(value)
            out += _tag(field, 2) + _varint(len(raw)) + raw
        else:
            raise ValueError(f"不支持的 protobuf 字段类型: {type(value)} (字段 {field})")
    return out


def decode_package(data: bytes) -> dict:
    """
    解析一个完整的 Pomelo package (不含 WS 帧头)
    返回: {"type": 0x03/0x04, "body": bytes, ...}
    """
    if len(data) < 4:
        return {"type": -1, "error": "包过短"}
    pkg_type = data[0]
    body_len = int.from_bytes(data[1:4], 'big')
    body = data[4:4 + body_len] if len(data) >= 4 + body_len else data[4:]
    return {"type": pkg_type, "body": body, "body_len": body_len}


def decode_business_message(body: bytes) -> dict:
    """
    解析业务消息 body (0x04 包) — 按 flag 区分请求/响应/推送:
      请求 (flag=0x00): [flag][id 1B][route_len][route][payload]
      响应 (flag=0x04): [flag][id 1B][payload]           (无 route，按 id 匹配)
      响应 (flag=0x14): [flag][id 1B][zlib(payload)]
      推送 (flag=0x06): [flag][route_len][route][payload]
      推送 (flag=0x16): [flag][route_len][route][zlib(payload)]
    返回: {"route": str, "payload": bytes, "compressed": bool, "id": int, "flag": int}
    """
    if len(body) < 2:
        return {"route": "", "payload": b"", "compressed": False, "id": 0, "error": "body 过短",
                "raw": body[:40].hex()}
    flag = body[0]

    def _route_str(r: bytes) -> str:
        try:
            return r.decode('utf-8')
        except UnicodeDecodeError:
            return r.hex()

    if flag == FLAG_REQUEST:  # 请求: [flag][id 1B][route_len][route][payload]
        rid = body[1]
        rl = body[2]
        if 3 + rl <= len(body):
            return {"route": _route_str(body[3:3 + rl]), "payload": body[3 + rl:],
                    "id": rid, "flag": flag, "compressed": False}
    elif flag in (FLAG_RESPONSE, FLAG_RESPONSE_ZLIB):  # 响应: [flag][id 1B][payload]
        rid = body[1]
        payload = body[2:]
        if flag == FLAG_RESPONSE_ZLIB:
            try:
                payload = zlib.decompress(payload)
            except zlib.error:
                pass
        return {"route": "", "payload": payload, "id": rid, "flag": flag,
                "compressed": (flag == FLAG_RESPONSE_ZLIB)}
    elif flag in (FLAG_PUSH, FLAG_PUSH_ZLIB):  # 推送: [flag][route_len][route][payload]
        rl = body[1]
        if 2 + rl <= len(body):
            payload = body[2 + rl:]
            if flag == FLAG_PUSH_ZLIB:
                try:
                    payload = zlib.decompress(payload)
                except zlib.error:
                    pass
            return {"route": _route_str(body[2:2 + rl]), "payload": payload,
                    "id": 0, "flag": flag, "compressed": (flag == FLAG_PUSH_ZLIB)}
    return {"route": "", "payload": b"", "compressed": False, "id": 0, "error": "无法解析 body",
            "raw": body[:40].hex()}


class WSClient:
    """
    WebSocket 游戏客户端 — 新协议 (抓包实测)
    """

    def __init__(self, url: str = WS_URL):
        self.url = url
        self.ws = None
        self._connected = False
        self._running = False
        self._request_id = 0
        self._lock = threading.Lock()
        # v6 风控修复: 连接/断开互斥 — GUI 定时刷新与竞技场重连线程并发 connect
        # 会互相 close 对方的连接 (connect 先清理旧 ws), 导致连接反复横跳的重连风暴.
        self._connect_lock = threading.Lock()
        # pending: req_id -> {"route": route, "event": Event, "container": {}}
        self._pending = {}
        self._event_handlers = {}  # route -> list[callable]
        self._receive_thread = None
        self._heartbeat_thread = None
        self._heartbeat_interval = 30
        self._conn_gen = 0  # 连接代际: 每次 connect 递增, 旧接收/心跳线程据此退出 (防重连竞态)
        self._handshake_done = threading.Event()  # 握手完成 (收到响应并回 ACK)
        self._handshake_ok = False
        # 加密钩子: 登录后由 AuthManager 设置 {"encrypt": fn(body)->bytes, "decrypt": fn(payload)->bytes|None}
        self.crypto = None
        self._crypto_skip_routes = {
            "proxy.account.keyexchangestart",
            "proxy.account.keyexchangefinish",
        }

    # ====== 连接管理 ======

    def connect(self, timeout: int = 10) -> bool:
        """
        建立 WebSocket 连接并发送 Pomelo 握手。
        重要: APK 逆向确认连接后必须先发送 Pomelo 握手 JSON (TEXT 帧):
          {"sys":{"type":"js-websocket","version":"0.0.1","rsa":{}},"user":{}}
        服务器等待客户端握手，约 6 秒超时后关闭连接。
        重连安全: 递增 _conn_gen 令旧接收/心跳线程退出, 防止旧线程抢读新连接导致状态错乱。
        v6 风控修复: _connect_lock 串行化连接流程 — GUI 定时刷新与竞技场重连线程
        并发 connect 会互相 close 对方的连接 (connect 先清理旧 ws), 造成重连风暴.
        """
        with self._connect_lock:
            return self._connect_locked(timeout)

    def _connect_locked(self, timeout: int = 10) -> bool:
        try:
            # 清理旧连接 (自动重连路径可能残留已断开的 ws 对象, 必须先 close 再新建)
            old = self.ws
            if old is not None:
                try:
                    old.close()
                except Exception:
                    pass
                self.ws = None

            self.ws = websocket.create_connection(
                self.url,
                timeout=timeout,
                enable_multithread=True,
                header=[
                    "User-Agent: websocket-sharp/1.0",
                    "Sec-WebSocket-Protocol: js-websocket",
                ],
            )
            logger.info(f"WebSocket 已连接: {self.url}")

            self._connected = True
            self._running = True
            self.ws.settimeout(1)

            # 发送 Pomelo 握手 (连接后立即，否则服务器约 6 秒关闭连接)
            if not self._send_handshake():
                logger.error("Pomelo 握手发送失败")
                self._teardown_ws()
                return False

            # 关键: 必须等待握手完成 (收到握手响应并发送 ACK) 后才能发业务请求。
            # 抓包实测: 若在 ACK 前发送业务请求，服务器会直接断开连接。
            self._handshake_done.clear()
            self._conn_gen += 1
            gen = self._conn_gen
            self._receive_thread = threading.Thread(target=self._receive_loop, args=(gen,), daemon=True)
            self._receive_thread.start()
            self._heartbeat_thread = threading.Thread(target=self._heartbeat_loop, args=(gen,), daemon=True)
            self._heartbeat_thread.start()
            self._handshake_done.wait(timeout=max(3, timeout))
            if not self._handshake_ok:
                logger.error("Pomelo 握手未完成 (服务器未确认)，断开连接")
                self._teardown_ws()
                return False

            logger.info("WebSocket 客户端就绪 (Pomelo 握手完成)")
            return True

        except Exception as e:
            logger.error(f"WebSocket 连接失败: {type(e).__name__}: {e}")
            self._connected = False
            if self.ws:
                try:
                    self.ws.close()
                except Exception:
                    pass
                self.ws = None
            return False

    def _teardown_ws(self):
        """内部清理当前连接 (不加锁, 供 _connect_locked 失败路径复用, 避免死锁)."""
        self._running = False
        self._connected = False
        self._conn_gen += 1
        if self.ws:
            try:
                self.ws.close()
            except Exception:
                pass
            self.ws = None

    def disconnect(self):
        """主动断开连接 (v6: _connect_lock 串行化, 防止与 connect 并发互相打断)."""
        with self._connect_lock:
            self._teardown_ws()
            logger.info("WebSocket 已断开")

    def _send_handshake(self) -> bool:
        """
        发送 Pomelo 握手请求 (BINARY 帧 + package 0x01)，与 APK 行为一致。
        格式: [0x01][3B body_len(big-endian)][握手 JSON]
        流程: C→S pkg1(握手) → S→C pkg1(响应 code=200) → C→S pkg2(ACK) → 正常通信
        """
        handshake = {
            "sys": {
                "type": "js-websocket",
                "version": "0.0.1",
                "rsa": {},
            },
            "user": {},
        }
        json_bytes = json.dumps(handshake, separators=(',', ':')).encode('utf-8')
        pkg = b'\x01' + int.to_bytes(len(json_bytes), 3, 'big') + json_bytes
        try:
            self.ws.send(pkg, opcode=websocket.ABNF.OPCODE_BINARY)
            logger.info(f"已发送 Pomelo 握手 (pkg 0x01): {json_bytes.decode('utf-8')}")
            return True
        except Exception as e:
            logger.error(f"握手发送失败: {type(e).__name__}: {e}")
            return False

    def disconnect(self):
        """断开连接"""
        self._running = False
        self._connected = False
        self._conn_gen += 1  # 令旧接收/心跳线程退出 (防止其对下一连接的状态误操作)
        if self.ws:
            try:
                self.ws.close()
            except Exception:
                pass
            self.ws = None
        logger.info("WebSocket 已断开")

    def is_connected(self) -> bool:
        return self._connected and self.ws is not None

    # ====== 心跳 ======

    def _heartbeat_loop(self, gen: int):
        """心跳循环: 发送 [0x03 0x00 0x00 0x00]。
        等待握手完成后再发首包 (与 Pomelo 客户端行为一致); 发送失败立即标记断开,
        交由上层 (轮询线程 ensure_connection) 自动重连, 而不是静默退出导致
        TCP 被服务器超时关闭后仍显示"已连接"。"""
        self._handshake_done.wait(timeout=max(3, self._heartbeat_interval))
        while self._running and self._connected:
            if gen != self._conn_gen:
                break  # 旧连接代际的心跳线程 → 退出 (重连后新线程已接管)
            try:
                if not self.ws:
                    break
                self.ws.send(b'\x03\x00\x00\x00', opcode=websocket.ABNF.OPCODE_BINARY)
                logger.debug("发送心跳")
            except Exception as e:
                if self._running:
                    logger.warning(f"心跳发送异常, 标记断开待重连: {e}")
                self._connected = False
                self._handshake_done.set()
                break
            time.sleep(self._heartbeat_interval)

    # ====== 消息构建与发送 ======

    def _build_message(self, route: str, body: bytes = None, req_id: int = 0) -> bytes:
        """
        构建业务消息 (客户端请求格式，抓包实测):
          [0x04][3B len][0x00][id 1B][route_len 1B][route][payload]
        :param route: 路由 (如 "proxy.account.getimagecaptcha")
        :param body: 已编码的 payload (protobuf bytes)，None 表示无 payload
        :param req_id: 请求 ID (1 字节，服务器按 id 匹配响应)
        """
        route_bytes = route.encode('utf-8')
        payload = b'\x00' + bytes([req_id & 0xFF]) + bytes([len(route_bytes)]) + route_bytes
        if body:
            payload += body

        header = b'\x04' + int.to_bytes(len(payload), 3, 'big')
        return header + payload

    def send(self, route: str, body=None) -> int:
        """
        发送业务消息
        :param route: 路由
        :param body: payload 内容，支持:
            - bytes: 已编码的 protobuf payload，原样发送
            - dict: 自动编码为明文 JSON (protobuf 字段定义未确证时的过渡方案)
            - str: 自动编码为 UTF-8 明文
            - None: 无 payload
        :return: 请求 ID (仅本地计数用)
        """
        with self._lock:
            self._request_id += 1
            req_id = self._request_id

        raw_body = self._encode_body(body)
        # 登录后业务请求自动 AES 加密 (keyexchangestart/finish 除外，含空 body)
        # 抓包实测: 登录后所有业务请求均为 {2: base64(Salted__密文), 3: device_id}，空明文也加密
        if self.crypto and route not in self._crypto_skip_routes:
            try:
                raw_body = self.crypto["encrypt"](raw_body)
            except Exception as e:
                logger.error(f"请求加密失败 [{route}]: {e}")

        raw = self._build_message(route, raw_body, req_id)

        try:
            self.ws.send(raw, opcode=websocket.ABNF.OPCODE_BINARY)
            logger.debug(f"发送 [{req_id}] {route} ({len(raw)} bytes)")
        except Exception as e:
            logger.error(f"发送失败 [{req_id}] {route}: {e}")
            self._connected = False
            # 发送失败 → 返回 None, 调用方据此判定"并未真正发出" (防止假下注)
            return None

        return req_id

    @staticmethod
    def _encode_body(body) -> bytes:
        """将请求 body 编码为 bytes"""
        if body is None:
            return b""
        if isinstance(body, bytes):
            return body
        if isinstance(body, str):
            return body.encode('utf-8')
        if isinstance(body, dict):
            return json.dumps(body, ensure_ascii=False).encode('utf-8')
        raise TypeError(f"不支持的 body 类型: {type(body)}")

    def request(self, route: str, body=None, timeout: int = 15) -> dict:
        """
        发送请求并等待响应 (同步)。
        响应按 route 匹配: 服务器响应帧的 route 与请求 route 一致时完成本次请求。
        推送事件 (onBattle*) 不会消耗 pending 请求。
        """
        event = threading.Event()
        container = {}
        req_id = self.send(route, body)
        if req_id is None:
            raise ConnectionError(f"请求发送失败 (连接已断开): {route}")
        with self._lock:
            self._pending[req_id] = {"route": route, "event": event, "container": container}

        if event.wait(timeout):
            return container.get("data", {})
        else:
            with self._lock:
                self._pending.pop(req_id, None)
            raise TimeoutError(f"请求超时 [{req_id}] {route}")

    def request_raw(self, route: str, body=None, timeout: int = 15) -> bytes:
        """
        发送请求并返回原始响应 payload 字节 (不做 protobuf 解析)。
        用于需要自行解析/解密响应 (如 keyexchangefinish 的加密响应) 的场景。
        """
        event = threading.Event()
        container = {}
        req_id = self.send(route, body)
        if req_id is None:
            raise ConnectionError(f"请求发送失败 (连接已断开): {route}")
        with self._lock:
            self._pending[req_id] = {"route": route, "event": event, "container": container, "raw": True}

        if event.wait(timeout):
            return container.get("raw_data", b"")
        else:
            with self._lock:
                self._pending.pop(req_id, None)
            raise TimeoutError(f"请求超时 [{req_id}] {route}")

    # ====== 事件系统 ======

    def on(self, event: str, handler: callable):
        """注册事件处理器 (event 为服务器推送 route，如 onBattleNewRound)"""
        if event not in self._event_handlers:
            self._event_handlers[event] = []
        self._event_handlers[event].append(handler)

    def off(self, event: str, handler: callable = None):
        """移除事件处理器"""
        if event in self._event_handlers:
            if handler:
                self._event_handlers[event].remove(handler)
            else:
                self._event_handlers[event].clear()

    # ====== 内部方法 ======

    def _receive_loop(self, gen: int):
        """接收消息循环"""
        while self._running:
            if gen != self._conn_gen:
                break  # 旧连接代际的接收线程 → 退出 (不抢读新连接的消息)
            try:
                if not self.ws:
                    break
                raw = self.ws.recv()
                if raw is not None:
                    self._handle_message(raw)
            except websocket.WebSocketConnectionClosedException:
                if gen != self._conn_gen:
                    break  # 旧连接关闭事件, 不触碰新连接状态
                status = getattr(self.ws, 'close_status', None)
                reason = getattr(self.ws, 'close_reason', None)
                if status or reason:
                    logger.warning(f"WebSocket 连接被服务器关闭: status={status} reason={reason!r}")
                else:
                    logger.warning("WebSocket 连接已关闭 (未收到 close 帧，可能为 TCP 断开)")
                self._connected = False
                self._handshake_done.set()  # 避免 connect() 等待握手时死锁
                break
            except websocket.WebSocketTimeoutException:
                continue
            except Exception as e:
                if gen != self._conn_gen:
                    break
                if self._running:
                    logger.error(f"接收消息异常: {type(e).__name__}: {e}")
                # 非超时异常说明连接已不可用 (如 TCP 重置/解析错误持续失败):
                # 标记断开并退出接收循环, 交由上层 (轮询线程 ensure_connection) 自动重连。
                # 旧实现仅 sleep 继续, 一旦 recv 持续抛异常会死循环且 _connected 状态失真,
                # 导致竞技场数据冻结"卡住不刷新"。
                self._connected = False
                self._handshake_done.set()
                break

    def _handle_message(self, raw):
        """处理接收到的消息 (TEXT = Pomelo 握手响应, BINARY = 业务消息)"""
        if raw is None:
            return

        if isinstance(raw, str):
            logger.info(f"收到 TEXT 帧: {raw!r}")
            self._handle_text(raw)
            return

        if not isinstance(raw, bytes) or len(raw) == 0:
            return

        self._throttled_raw(f"收到 BINARY {len(raw)}B: {raw[:60].hex()}")
        pkg = decode_package(raw)
        pkg_type = pkg.get("type")

        if pkg_type == PKG_HANDSHAKE:
            # 服务器握手响应: [0x01][3B len][JSON]
            self._handle_handshake_response(pkg.get("body", b""))
            return

        if pkg_type == PKG_HANDSHAKE_ACK:
            # 握手 ACK 确认 (服务器已接受)
            logger.debug("收到握手 ACK")
            return

        if pkg_type == PKG_HEARTBEAT:
            # 心跳 ACK: [0x03 0x00 0x00 0x00]
            logger.debug("收到心跳 ACK")
            return

        if pkg_type != PKG_DATA:
            logger.debug(f"忽略未知包类型: 0x{pkg_type:02x}")
            return

        # 解析业务消息: [flag][id?][route_len][route][payload]
        biz = decode_business_message(pkg.get("body", b""))
        route = biz.get("route", "")
        payload = biz.get("payload", b"")
        msg_id = biz.get("id", 0)

        if biz.get("error") and not route:
            raw_hex = biz.get('raw', raw[:40].hex())
            logger.warning(f"无法解析消息 body: {raw_hex}")
            # v3 风控修复: 识别服务器限流错误码 (如 "PIT-500 no servers available of th...",
            # 实测 13:07:59 收到后随即被踢线) → 触发 onServerThrottled, 业务层停止主动请求.
            raw_txt = ""
            try:
                raw_txt = bytes.fromhex(raw_hex).decode('utf-8', errors='ignore')
            except (ValueError, TypeError):
                pass
            low = raw_txt.lower()
            if "pit-" in low or "no servers" in low or "throttl" in low or "rate limit" in low:
                logger.error(f"检测到服务器限流信号: {raw_txt[:120]!r} → 停止业务请求")
                self._trigger_event("onServerThrottled", {"raw": raw_txt[:200]})
            return

        # 解析 protobuf payload
        data = parse_protobuf(payload) if payload else {}

        # 1) 优先按请求 ID 匹配响应
        with self._lock:
            matched = None
            if msg_id:
                item = self._pending.get(msg_id)
                if item is not None:
                    matched = msg_id
            if matched is None:
                for req_id, item in self._pending.items():
                    if item["route"] == route:
                        matched = req_id
                        break
            if matched is not None:
                item = self._pending.pop(matched)
                if item.get("raw"):
                    item["container"]["raw_data"] = payload
                else:
                    # 登录后加密响应自动解密 (field4 = base64 Salted__ 密文)
                    if self.crypto and payload:
                        try:
                            dec = self.crypto["decrypt"](payload)
                            if dec is not None:
                                payload = dec
                        except Exception as e:
                            logger.warning(f"响应解密失败 [{matched}]: {e}")
                    data = parse_protobuf(payload) if payload else {}
                    item["container"]["data"] = data
                item["event"].set()
                logger.debug(f"响应匹配 [{matched}] {route}: {data}")
                return

        # 2) 否则作为服务器推送事件分发 (route 是事件名，如 onBattleNewRound)
        self._throttled_log(f"推送事件: {route}", data)
        self._trigger_event(route, data)

    def _handle_text(self, text: str):
        """处理 TEXT 帧 (兼容: 部分服务器可能用 TEXT 帧回握手响应)"""
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            logger.warning(f"收到非 JSON TEXT 帧: {text[:200]}")
            return
        self._process_handshake(data, text)

    def _handle_handshake_response(self, body: bytes):
        """处理服务器握手响应 (package 0x01 body = JSON)"""
        if not body:
            logger.warning("收到空握手响应")
            return
        try:
            text = body.decode('utf-8')
            data = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            logger.warning(f"握手响应解析失败: {e} body={body[:200]!r}")
            return
        self._process_handshake(data, text)

    def _process_handshake(self, data: dict, raw_text: str):
        """处理握手响应 JSON: code=200 时发送 ACK (package 0x02)"""
        code = data.get("code")
        if code == 200:
            sys_info = data.get("sys", {})
            hb = sys_info.get("heartbeat")
            if isinstance(hb, (int, float)) and hb > 0:
                hb = int(hb)
                # Pomelo 握手响应 sys.heartbeat 单位为毫秒 (服务器配置秒数 * 1000, 如 30000
                # 表示 30 秒)。旧实现直接当秒用, 心跳间隔变成 30000 秒, 服务器在超时
                # (heartbeat*2 ≈ 60 秒) 后关闭 TCP —— 表现为"挂机一会就断开"。
                # 兼容个别服务器直接下发秒数 (<= 100 视为秒), 并钳制到 5~60 秒。
                if hb >= 1000:
                    hb //= 1000
                hb = max(5, min(hb, 60))
                self._heartbeat_interval = hb
            logger.info(f"Pomelo 握手成功: code=200 heartbeat={hb} "
                        f"(心跳间隔 {self._heartbeat_interval}s) "
                        f"serializer={sys_info.get('serializer')} "
                        f"dict_keys={len(sys_info.get('dict', {})) if isinstance(sys_info.get('dict'), dict) else '?'} "
                        f"protos={'有' if sys_info.get('protos') else '无'}")
            # 发送握手 ACK (package 0x02, 空 body) — Pomelo 协议必需，否则服务器不推送业务
            try:
                ack = b'\x02' + b'\x00\x00\x00'
                self.ws.send(ack, opcode=websocket.ABNF.OPCODE_BINARY)
                logger.info("已发送握手 ACK (pkg 0x02)")
                self._handshake_ok = True
            except Exception as e:
                logger.error(f"握手 ACK 发送失败: {e}")
        else:
            logger.warning(f"Pomelo 握手被拒绝: code={code} raw={raw_text[:300]}")
        self._handshake_done.set()

    _last_push_log = [0.0]
    _last_raw_log = [0.0]

    def _throttled_raw(self, msg: str):
        """原始消息节流打印 (每 5 秒最多一条 INFO)，用于诊断"""
        now = time.time()
        if now - self._last_raw_log[0] >= 5.0:
            self._last_raw_log[0] = now
            logger.info(msg)

    def _throttled_log(self, msg: str, data: dict):
        """推送事件节流打印 (每 3 秒最多一条 INFO)，避免每秒推送刷屏"""
        now = time.time()
        if now - self._last_push_log[0] >= 3.0:
            self._last_push_log[0] = now
            logger.info(f"{msg} {str(data)[:120]}")

    def _trigger_event(self, event_name: str, data: dict):
        """触发事件处理器"""
        handlers = self._event_handlers.get(event_name, [])
        for handler in handlers:
            try:
                handler(data)
            except Exception as e:
                logger.error(f"事件处理器异常 [{event_name}]: {e}")
