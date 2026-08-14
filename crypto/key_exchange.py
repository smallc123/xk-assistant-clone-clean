"""
RSA 密钥交换
对应 base.apk 中的 RSA/ECB/PKCS1Padding 密钥交换
"""

import base64
from Crypto.PublicKey import RSA
from Crypto.Cipher import PKCS1_v1_5


class RSAKeyExchange:
    """RSA 密钥交换处理器 (PKCS1v1.5)"""

    @staticmethod
    def parse_public_key(pem_key: str) -> RSA.RsaKey:
        """
        解析 PEM 格式的 RSA 公钥
        :param pem_key: PEM 格式公钥字符串
        """
        return RSA.import_key(pem_key)

    @staticmethod
    def encrypt_session_key(public_key: RSA.RsaKey, session_key: bytes) -> str:
        """
        使用 RSA-PKCS1v1.5 加密会话密钥
        :param public_key: RSA 公钥对象
        :param session_key: AES 会话密钥
        :return: Base64 编码的加密密钥
        """
        cipher = PKCS1_v1_5.new(public_key)
        encrypted = cipher.encrypt(session_key)
        return base64.b64encode(encrypted).decode()

    @staticmethod
    def decrypt_session_key(private_key: RSA.RsaKey, encrypted_key: str) -> bytes:
        """
        使用 RSA 私钥解密会话密钥
        :param private_key: RSA 私钥对象
        :param encrypted_key: Base64 编码的加密密钥
        :return: 会话密钥
        """
        from Crypto.Util.number import bytes_to_long, long_to_bytes
        cipher = PKCS1_v1_5.new(private_key)
        encrypted_bytes = base64.b64decode(encrypted_key)
        sentinel = b"decryption error"
        result = cipher.decrypt(encrypted_bytes, sentinel)
        if result == sentinel:
            raise ValueError("RSA 解密失败")
        return result

    @staticmethod
    def sign(private_key: RSA.RsaKey, data: bytes) -> str:
        """
        使用 RSA-SHA256 签名数据
        :param private_key: RSA 私钥
        :param data: 待签名数据
        :return: Base64 编码的签名
        """
        from Crypto.Signature import pkcs1_15
        from Crypto.Hash import SHA256
        h = SHA256.new(data)
        signature = pkcs1_15.new(private_key).sign(h)
        return base64.b64encode(signature).decode()

    @staticmethod
    def verify(public_key: RSA.RsaKey, data: bytes, signature: str) -> bool:
        """
        验证 RSA-SHA256 签名
        :param public_key: RSA 公钥
        :param data: 原始数据
        :param signature: Base64 编码的签名
        """
        from Crypto.Signature import pkcs1_15
        from Crypto.Hash import SHA256
        h = SHA256.new(data)
        sig_bytes = base64.b64decode(signature)
        try:
            pkcs1_15.new(public_key).verify(h, sig_bytes)
            return True
        except (ValueError, TypeError):
            return False