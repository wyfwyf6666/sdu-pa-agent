# backend/app/utils/auth.py

import logging
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional
from jose import JWTError, jwt
from backend.app.models.user import TokenData, UserRole

LOGGER = logging.getLogger(__name__)

# JWT配置
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("JWT_EXPIRE_MINUTES", str(60 * 24)))
_EPHEMERAL_SECRET_KEY: Optional[str] = None


def _get_secret_key() -> str:
    """从环境变量读取 JWT 密钥；未配置时生成进程内随机密钥并告警。"""
    global _EPHEMERAL_SECRET_KEY
    env_secret = os.getenv("JWT_SECRET_KEY", "").strip()
    if env_secret:
        return env_secret
    if _EPHEMERAL_SECRET_KEY is None:
        _EPHEMERAL_SECRET_KEY = secrets.token_urlsafe(48)
        LOGGER.warning(
            "未配置环境变量 JWT_SECRET_KEY，已生成临时随机密钥（重启后现有 token 将失效）。"
            "生产环境请在 .env 中设置高强度 JWT_SECRET_KEY。"
        )
    return _EPHEMERAL_SECRET_KEY


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """创建JWT token"""
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)

    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, _get_secret_key(), algorithm=ALGORITHM)
    return encoded_jwt


def verify_token(token: str) -> Optional[TokenData]:
    """验证JWT token"""
    try:
        payload = jwt.decode(token, _get_secret_key(), algorithms=[ALGORITHM])
        user_id: str = payload.get("sub")
        username: str = payload.get("username")
        role: str = payload.get("role")

        if user_id is None or username is None or role is None:
            return None

        token_data = TokenData(
            user_id=user_id,
            username=username,
            role=UserRole(role)
        )
        return token_data
    except (JWTError, ValueError):
        return None
