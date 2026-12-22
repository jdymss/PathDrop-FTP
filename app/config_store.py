"""主机配置与密码加密存储模块。

使用随机生成并受文件权限保护的本地密钥材料，结合 PBKDF2HMAC 与 Fernet
对保存的 FTP 密码进行加密，避免配置文件中出现明文密码或硬编码密钥。
"""

from __future__ import annotations

import base64
import json
import os
import platform
import secrets
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC


@dataclass
class HostProfile:
    """常用 FTP 主机配置。"""

    name: str
    host: str
    port: int = 21
    username: str = ""
    password: str = ""
    remote_dir: str = "/"
    use_ftps: bool = False
    passive_mode: bool = True
    remember_password: bool = True


@dataclass
class TransferLogEntry:
    """单条传输历史记录。"""

    timestamp: str
    direction: str
    host: str
    local_path: str
    remote_path: str
    status: str
    detail: str = ""


@dataclass
class AppConfig:
    """应用持久化配置。"""

    profiles: List[HostProfile] = field(default_factory=list)
    last_profile_name: str = ""
    history: List[TransferLogEntry] = field(default_factory=list)


class ConfigStore:
    """管理主机配置与历史记录的加密持久化存储。"""

    MAX_HISTORY = 100

    def __init__(self, base_dir: Optional[Path] = None) -> None:
        self.base_dir = Path(base_dir) if base_dir else Path.home() / ".ftp_transfer_tool"
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.base_dir / "config.json"
        self.key_path = self.base_dir / ".secret.key"
        self._fernet = self._init_fernet()

    def _init_fernet(self) -> Fernet:
        """初始化本地加密器；若密钥文件不存在则自动生成随机种子与盐值。"""
        if self.key_path.exists():
            raw = json.loads(self.key_path.read_text(encoding="utf-8"))
            seed = base64.b64decode(raw["seed"])
            salt = base64.b64decode(raw["salt"])
        else:
            seed = secrets.token_bytes(32)
            salt = secrets.token_bytes(16)
            payload = {
                "seed": base64.b64encode(seed).decode("ascii"),
                "salt": base64.b64encode(salt).decode("ascii"),
            }
            self.key_path.write_text(json.dumps(payload), encoding="utf-8")
            try:
                os.chmod(self.key_path, 0o600)
            except OSError:
                # Windows 非 POSIX 环境忽略 chmod 限制
                pass

        # 结合当前系统节点标识与随机种子派生密钥，避免硬编码密钥
        node_bytes = platform.node().encode("utf-8", errors="ignore")
        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(),
            length=32,
            salt=salt,
            iterations=200_000,
        )
        derived = kdf.derive(seed + node_bytes)
        return Fernet(base64.urlsafe_b64encode(derived))

    def encrypt_password(self, plain_password: str) -> str:
        """加密明文密码。"""
        if not plain_password:
            return ""
        return self._fernet.encrypt(plain_password.encode("utf-8")).decode("ascii")

    def decrypt_password(self, encrypted_password: str) -> str:
        """解密存储的密码；解密失败时安全返回空字符串。"""
        if not encrypted_password:
            return ""
        try:
            return self._fernet.decrypt(encrypted_password.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError):
            return ""

    def load(self) -> AppConfig:
        """读取并解析配置文件。"""
        if not self.config_path.exists():
            return AppConfig()
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return AppConfig()

        profiles: List[HostProfile] = []
        for item in data.get("profiles", []):
            remember = bool(item.get("remember_password", True))
            pwd_cipher = item.get("password_enc", "")
            password = self.decrypt_password(pwd_cipher) if remember else ""
            profiles.append(
                HostProfile(
                    name=str(item.get("name", item.get("host", ""))),
                    host=str(item.get("host", "")),
                    port=int(item.get("port", 21)),
                    username=str(item.get("username", "")),
                    password=password,
                    remote_dir=str(item.get("remote_dir", "/")) or "/",
                    use_ftps=bool(item.get("use_ftps", False)),
                    passive_mode=bool(item.get("passive_mode", True)),
                    remember_password=remember,
                )
            )

        history: List[TransferLogEntry] = []
        for item in data.get("history", []):
            history.append(
                TransferLogEntry(
                    timestamp=str(item.get("timestamp", "")),
                    direction=str(item.get("direction", "")),
                    host=str(item.get("host", "")),
                    local_path=str(item.get("local_path", "")),
                    remote_path=str(item.get("remote_path", "")),
                    status=str(item.get("status", "")),
                    detail=str(item.get("detail", "")),
                )
            )

        return AppConfig(
            profiles=profiles,
            last_profile_name=str(data.get("last_profile_name", "")),
            history=history,
        )

    def save(self, config: AppConfig) -> None:
        """将配置加密后写入磁盘。"""
        serialized_profiles = []
        for profile in config.profiles:
            encrypted = (
                self.encrypt_password(profile.password)
                if profile.remember_password and profile.password
                else ""
            )
            serialized_profiles.append(
                {
                    "name": profile.name,
                    "host": profile.host,
                    "port": profile.port,
                    "username": profile.username,
                    "password_enc": encrypted,
                    "remote_dir": profile.remote_dir,
                    "use_ftps": profile.use_ftps,
                    "passive_mode": profile.passive_mode,
                    "remember_password": profile.remember_password,
                }
            )

        payload = {
            "last_profile_name": config.last_profile_name,
            "profiles": serialized_profiles,
            "history": [asdict(entry) for entry in config.history[-self.MAX_HISTORY :]],
        }
        self.config_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def upsert_profile(self, config: AppConfig, profile: HostProfile) -> AppConfig:
        """新增或更新主机配置并立即保存。"""
        updated = False
        for idx, existing in enumerate(config.profiles):
            if existing.name == profile.name:
                config.profiles[idx] = profile
                updated = True
                break
        if not updated:
            config.profiles.append(profile)
        config.last_profile_name = profile.name
        self.save(config)
        return config

    def delete_profile(self, config: AppConfig, name: str) -> AppConfig:
        """删除指定名称的主机配置。"""
        config.profiles = [p for p in config.profiles if p.name != name]
        if config.last_profile_name == name:
            config.last_profile_name = config.profiles[0].name if config.profiles else ""
        self.save(config)
        return config

    def append_history(
        self,
        config: AppConfig,
        direction: str,
        host: str,
        local_path: str,
        remote_path: str,
        status: str,
        detail: str = "",
    ) -> AppConfig:
        """追加传输历史记录并保存。"""
        entry = TransferLogEntry(
            timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            direction=direction,
            host=host,
            local_path=local_path,
            remote_path=remote_path,
            status=status,
            detail=detail,
        )
        config.history.append(entry)
        config.history = config.history[-self.MAX_HISTORY :]
        self.save(config)
        return config

    def delete_history_entries(
        self, config: AppConfig, indices_to_delete: set[int]
    ) -> AppConfig:
        """按索引集合删除选中的传输历史记录并保存。"""
        if not indices_to_delete:
            return config
        config.history = [
            entry
            for idx, entry in enumerate(config.history)
            if idx not in indices_to_delete
        ]
        self.save(config)
        return config

    def clear_history(self, config: AppConfig) -> AppConfig:
        """清空全部传输历史记录并保存。"""
        config.history = []
        self.save(config)
        return config
