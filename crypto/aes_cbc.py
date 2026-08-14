"""
AES-CBC 对称加解密
对应 base.apk 中的 AES/CBC/PKCS5Padding 加密
使用 OpenSSL Salted__ 前缀格式
"""

import os
import base64
import json
import hashlib
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad


class AESCBCipher:
    """AES-CBC 加密器，使用 OpenSSL Salted__ 格式"""

    SALT_HEADER = b"Salted__"

    def __init__(self, session_key: bytes, salt: bytes = None):
        """
        :param session_key: AES 会话密钥 (32 bytes for AES-256)
        :param salt: 8 字节 salt，不传则自动生成
        """
        self.session_key = session_key
        self.salt = salt or os.urandom(8)

    def encrypt(self, plaintext: str) -> dict:
        """
        加密消息 (OpenSSL 格式)
        :param plaintext: 明文字符串
        :return: {"ciphertext": base64 编码的加密数据}
        """
        # 使用 salt 生成 key 和 IV (OpenSSL EVP_BytesToKey 兼容)
        key, iv = self._derive_key_iv(self.session_key, self.salt)

        cipher = AES.new(key, AES.MODE_CBC, iv)
        ciphertext = cipher.encrypt(pad(plaintext.encode("utf-8"), AES.block_size))

        # OpenSSL 格式: Salted__ + salt + ciphertext
        encrypted_data = self.SALT_HEADER + self.salt + ciphertext

        return {
            "ciphertext": base64.b64encode(encrypted_data).decode(),
        }

    def decrypt(self, encrypted: dict) -> str:
        """
        解密消息 (OpenSSL 格式)
        :param encrypted: {"ciphertext": base64 编码的加密数据}
        :return: 明文字符串
        """
        plaintext = self.decrypt_bytes(encrypted)
        return plaintext.decode("utf-8")

    def decrypt_bytes(self, encrypted: dict) -> bytes:
        """
        解密消息 (OpenSSL 格式)，返回原始字节 (用于二进制 protobuf 明文)
        :param encrypted: {"ciphertext": base64 编码的加密数据}
        :return: 明文字节
        """
        raw = base64.b64decode(encrypted["ciphertext"])

        # 解析 OpenSSL 格式: Salted__ + salt (8 bytes) + ciphertext
        if raw[:8] != self.SALT_HEADER:
            raise ValueError("无效的 OpenSSL Salted__ 格式")

        salt = raw[8:16]
        ciphertext = raw[16:]

        key, iv = self._derive_key_iv(self.session_key, salt)

        cipher = AES.new(key, AES.MODE_CBC, iv)
        plaintext = unpad(cipher.decrypt(ciphertext), AES.block_size)

        return plaintext

    def encrypt_json(self, data: dict) -> dict:
        """加密 JSON 数据"""
        plaintext = json.dumps(data, ensure_ascii=False)
        return self.encrypt(plaintext)

    def decrypt_json(self, encrypted: dict) -> dict:
        """解密为 JSON 数据"""
        plaintext = self.decrypt(encrypted)
        return json.loads(plaintext)

    @staticmethod
    def _derive_key_iv(password: bytes, salt: bytes) -> tuple:
        """
        OpenSSL 兼容的 EVP_BytesToKey 派生
        从密码和 salt 派生 48 字节 (32 字节 key + 16 字节 IV)
        """
        d = b""
        d_i = b""
        while len(d) < 48:
            d_i = hashlib.md5(d_i + password + salt).digest()
            d += d_i
        return d[:32], d[32:48]

    @staticmethod
    def generate_session_key(bits: int = 256) -> bytes:
        """生成随机 AES 会话密钥"""
        return os.urandom(bits // 8)