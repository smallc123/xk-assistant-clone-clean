"""
本地存储工具
模拟 SharedPreferences 的配置读写
"""

import json
import os
import threading
from config import DEFAULT_CONFIG


class LocalStorage:
    """本地配置存储，模拟 Android SharedPreferences"""

    def __init__(self, filepath: str = "config.json"):
        self.filepath = filepath
        self._lock = threading.Lock()
        self._data = dict(DEFAULT_CONFIG)
        self._load()

    def _load(self):
        """从文件加载配置"""
        if os.path.exists(self.filepath):
            try:
                with open(self.filepath, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                self._data.update(loaded)
            except Exception:
                pass

    def _save(self):
        """保存配置到文件"""
        with self._lock:
            with open(self.filepath, "w", encoding="utf-8") as f:
                json.dump(self._data, f, ensure_ascii=False, indent=2)

    def get(self, key: str, default=None):
        return self._data.get(key, default)

    def set(self, key: str, value):
        self._data[key] = value
        self._save()

    def get_bool(self, key: str, default: bool = False) -> bool:
        return bool(self._data.get(key, default))

    def get_int(self, key: str, default: int = 0) -> int:
        return int(self._data.get(key, default))

    def get_float(self, key: str, default: float = 0.0) -> float:
        return float(self._data.get(key, default))

    def get_str(self, key: str, default: str = "") -> str:
        return str(self._data.get(key, default))

    def update(self, data: dict):
        self._data.update(data)
        self._save()

    def all(self) -> dict:
        return dict(self._data)