"""
AES-GCM 对称加解密
对应 base.apk 中的 AES/GCM/NoPadding 加密
"""

import os
import base64
import json
from Crypto.Cipher import AES


class AESGCMCipher:
    """AES-GCM 加密器，每条消息使用独立 nonce + IV + AAD"""

    def __init__(self, session_key: bytes):
        """
        :param session_key: AES 会话密钥 (32 bytes for AES-256, 或 16 bytes for AES-128)
        """
        self.session_key = session_key

    def encrypt(self, plaintext: str, aad: bytes = None) -> dict:
        """
        加密消息
        :param plaintext: 明文字符串
        :param aad: 附加认证数据 (Additional Authenticated Data)
        :return: {"nonce": base64, "iv": base64, "ciphertext": base64, "aad": base64}
        """
        nonce = os.urandom(12)  # GCM 推荐 12 bytes
        iv = os.urandom(12)
        cipher = AES.new(self.session_key, AES.MODE_GCM, nonce=nonce)

        if aad:
            cipher.update(aad)

        ciphertext, tag = cipher.encrypt_and_digest(plaintext.encode("utf-8"))

        return {
            "nonce": base64.b64encode(nonce).decode(),
            "iv": base64.b64encode(iv).decode(),
            "ciphertext": base64.b64encode(ciphertext).decode(),
            "tag": base64.b64encode(tag).decode(),
        }

    def decrypt(self, encrypted: dict, aad: bytes = None) -> str:
        """
        解密消息
        :param encrypted: 包含 nonce, iv, ciphertext, tag 的字典
        :param aad: 附加认证数据 (必须与加密时一致)
        :return: 明文字符串
        """
        nonce = base64.b64decode(encrypted["nonce"])
        iv = base64.b64decode(encrypted["iv"])
        ciphertext = base64.b64decode(encrypted["ciphertext"])
        tag = base64.b64decode(encrypted.get("tag", encrypted.get("tag", "")))

        cipher = AES.new(self.session_key, AES.MODE_GCM, nonce=nonce)

        if aad:
            cipher.update(aad)

        plaintext = cipher.decrypt_and_verify(ciphertext, tag)
        return plaintext.decode("utf-8")

    def encrypt_json(self, data: dict, aad: bytes = None) -> dict:
        """加密 JSON 数据"""
        plaintext = json.dumps(data, ensure_ascii=False)
        return self.encrypt(plaintext, aad)

    def decrypt_json(self, encrypted: dict, aad: bytes = None) -> dict:
        """解密为 JSON 数据"""
        plaintext = self.decrypt(encrypted, aad)
        return json.loads(plaintext)

    @staticmethod
    def generate_session_key(bits: int = 256) -> bytes:
        """生成随机 AES 会话密钥"""
        return os.urandom(bits // 8)