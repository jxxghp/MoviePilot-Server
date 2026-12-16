"""
应用配置管理
"""
import os
from urllib.parse import quote

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """应用配置类"""

    # 数据库配置
    DATABASE_TYPE: str = "sqlite"
    CONFIG_DIR: str = "."

    # Redis配置
    REDIS_URL: str = ""
    REDIS_HOST: str = "localhost"
    REDIS_PORT: int = 6379
    REDIS_DB: int = 0
    REDIS_USERNAME: str = ""
    REDIS_PASSWORD: str = ""
    REDIS_SSL: bool = False
    REDIS_MAX_CONNECTIONS: int = 256
    REDIS_POOL_TIMEOUT: float = 0.25
    REDIS_CONNECT_TIMEOUT: int = 5
    REDIS_SOCKET_TIMEOUT: int = 5
    REDIS_KEY_PREFIX: str = "moviepilot"

    # PostgreSQL配置
    DB_HOST: str = "localhost"
    DB_PORT: str = "5432"
    DB_NAME: str = "moviepilot"
    DB_USER: str = "postgres"
    DB_PASSWORD: str = "postgres"
    DB_POOL_SIZE: int = 8
    DB_MAX_OVERFLOW: int = 4
    DB_POOL_TIMEOUT: int = 30
    DB_POOL_RECYCLE: int = 1800

    # 应用配置
    APP_NAME: str = "MoviePilot Server"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = False
    MP_ADMIN_USERS: str = ""
    # 后台会话默认仅经 HTTPS 发送；本地 HTTP 调试需要显式关闭。
    ADMIN_COOKIE_SECURE: bool = True
    ADMIN_SESSION_HOURS: int = 8
    ADMIN_LOGIN_ATTEMPTS: int = 10
    ADMIN_LOGIN_WINDOW_SECONDS: int = 900
    # 社区勋章全局开关，默认关闭；经 /user/features 对所有实例生效
    COMMUNITY_MEDALS_ENABLED: bool = False
    # 社区勋章预览名单，逗号分隔的 GitHub 用户名（不区分大小写）；为空表示无人预览，不是所有人
    COMMUNITY_MEDALS_PREVIEW_USERS: str = ""

    # 中心知识在线查询与采集默认关闭；后台仍可预先维护来源和草稿。
    KNOWLEDGE_ENABLED: bool = False
    KNOWLEDGE_TRUSTED_PROXY_ADDRESSES: str = "127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7"
    # 必须指向仓库和镜像上下文之外的专用私有数据卷。
    KNOWLEDGE_DATA_DIR: str = ""
    # 仓库外、仅属主可读的命名密钥环文件；空值不允许保存或解密采集凭据。
    KNOWLEDGE_KEY_FILE: str = ""

    # 兼容手工接入：每个 MoviePilot 实例使用独立随机密钥，逗号分隔；为空不影响自动接入。
    PUSH_RELAY_KEYS: str = ""
    # 自动接入显式开启；关闭后不撤销已登记实例，便于运维止住新注册。
    PUSH_AUTO_REGISTER: bool = False
    PUSH_REGISTRATION_PER_HOUR: int = 10
    PUSH_REGISTRATION_GLOBAL_PER_HOUR: int = 1000
    PUSH_VAPID_KEY_FILE: str = ""
    PUSH_VAPID_SUBJECT: str = ""
    PUSH_APNS_KEY_FILE: str = ""
    PUSH_APNS_TEAM_ID: str = ""
    PUSH_APNS_KEY_ID: str = ""
    PUSH_APNS_TOPICS: str = ""
    # AppGallery Connect 服务账号 JSON 仅供 Server 签名，逗号分隔的包名限制可注册的应用。
    PUSH_HARMONY_KEY_FILE: str = ""
    PUSH_HARMONY_TOPICS: str = ""

    # 服务器配置
    HOST: str = "0.0.0.0"
    PORT: int = 3001
    SERVER_WORKERS: int = 0
    WEB_CONCURRENCY: int = 0
    SERVER_BACKLOG: int = 4096
    SERVER_LIMIT_CONCURRENCY: int = 512
    SERVER_TIMEOUT_KEEP_ALIVE: int = 5
    SERVER_ACCESS_LOG: bool = False

    # TheMovieDB API配置
    TMDB_API_KEY: str = "db55323b8d3e4154498498a75642b381"
    TMDB_API_URL: str = "https://api.themoviedb.org/3"
    TMDB_TIMEOUT: int = 10

    # 115网盘 OAuth2配置
    U115_CLIENT_ID: str = ""
    U115_CLIENT_SECRET: str = ""
    U115_REDIRECT_URI: str = ""

    class Config:
        """
        保留部署变量区分大小写和本地 .env 加载的现有约定。
        """

        env_file = ".env"
        case_sensitive = True

    @property
    def database_url(self) -> str:
        """获取数据库连接URL"""
        if self.DATABASE_TYPE.lower() == 'postgresql':
            return f"postgresql+asyncpg://{self.DB_USER}:{self.DB_PASSWORD}@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}"
        else:
            return f"sqlite+aiosqlite:///{self.CONFIG_DIR}/server.db"

    @property
    def is_postgresql(self) -> bool:
        """判断是否使用PostgreSQL"""
        return self.DATABASE_TYPE.lower() == 'postgresql'

    @staticmethod
    def _detect_cpu_count() -> int:
        """获取当前运行环境可见的CPU核心数。"""
        if hasattr(os, "sched_getaffinity"):
            try:
                return max(len(os.sched_getaffinity(0)), 1)
            except Exception:
                pass
        return max(os.cpu_count() or 1, 1)

    @property
    def server_workers(self) -> int:
        """获取Uvicorn worker数量。"""
        if self.DEBUG:
            return 1
        if self.SERVER_WORKERS > 0:
            return self.SERVER_WORKERS
        if self.WEB_CONCURRENCY > 0:
            return self.WEB_CONCURRENCY
        return min(self._detect_cpu_count(), 4)

    @property
    def server_limit_concurrency(self) -> int | None:
        """获取Uvicorn单worker并发上限。"""
        if self.SERVER_LIMIT_CONCURRENCY > 0:
            return self.SERVER_LIMIT_CONCURRENCY
        return None

    @property
    def redis_url(self) -> str:
        """获取Redis连接URL"""
        if self.REDIS_URL:
            return self.REDIS_URL

        protocol = "rediss" if self.REDIS_SSL else "redis"
        auth = ""
        if self.REDIS_USERNAME and self.REDIS_PASSWORD:
            auth = f"{quote(self.REDIS_USERNAME, safe='')}:{quote(self.REDIS_PASSWORD, safe='')}@"
        elif self.REDIS_PASSWORD:
            auth = f":{quote(self.REDIS_PASSWORD, safe='')}@"
        elif self.REDIS_USERNAME:
            auth = f"{quote(self.REDIS_USERNAME, safe='')}@"

        return f"{protocol}://{auth}{self.REDIS_HOST}:{self.REDIS_PORT}/{self.REDIS_DB}"

    @property
    def media_recognize_share_redis_prefix(self) -> str:
        """共享识别缓存Redis前缀"""
        return f"{self.REDIS_KEY_PREFIX}:media_recognize_share"

    @property
    def community_medals_preview_users(self) -> set[str]:
        """获取社区勋章预览名单的规范化 GitHub 用户名集合。"""
        return {
            item.strip().lower()
            for item in self.COMMUNITY_MEDALS_PREVIEW_USERS.split(",")
            if item.strip()
        }

    @property
    def admin_users(self) -> set[str]:
        """获取服务端配置的管理员 GitHub 用户名集合。"""
        return {
            item.strip().lower()
            for item in self.MP_ADMIN_USERS.split(",")
            if item.strip()
        }


# 全局配置实例
settings = Settings()
