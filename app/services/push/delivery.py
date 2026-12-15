"""
向系统推送服务投递通知，不维护用户和设备归属。
"""

import asyncio
import base64
import json
import re
import secrets
import time
from pathlib import Path

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from pywebpush import WebPushException, webpush
from requests import RequestException
from redis.exceptions import RedisError

from app.core.config import Settings, settings
from app.models.push import PushDevice
from app.schemas.push import PushMessage
from app.services.push.messages import save_message


_HARMONY_AUDIENCE = "https://oauth-login.cloud.huawei.com/oauth2/v3/token"


class PushDelivery:
    """
    每个 worker 复用一个 HTTP/2 客户端，退出时释放；私钥始终留在 Server。
    """

    def __init__(self, config: Settings = settings, transport=None):
        """
        保留配置与可注入传输，测试不连接 Apple 或浏览器推送服务。
        """
        self.config = config
        self.transport = transport
        self.client = None
        self.jwt_cache = ("", 0.0)
        self.harmony_jwt_cache = ("", "", 0.0)
        self.harmony_lock = asyncio.Lock()
        self.web_semaphore = asyncio.Semaphore(4)

    async def close(self) -> None:
        """
        等待已有请求完成后关闭该 worker 的 HTTP 连接池。
        """
        if self.client:
            await self.client.aclose()
            self.client = None

    def apns_available(self) -> bool:
        """
        判断必要的 APNs 服务配置是否齐全，不代表签名或实际投递已经验证。
        """
        return all((self.config.PUSH_APNS_KEY_FILE, self.config.PUSH_APNS_KEY_ID,
                    self.config.PUSH_APNS_TEAM_ID, self.config.PUSH_APNS_TOPICS))

    def public_key(self) -> str:
        """
        从持久化 P-256 私钥导出浏览器所需的公开 VAPID 密钥。
        """
        if not self.config.PUSH_VAPID_KEY_FILE or not self.config.PUSH_VAPID_SUBJECT:
            return ""
        private = serialization.load_pem_private_key(Path(self.config.PUSH_VAPID_KEY_FILE).read_bytes(), password=None)
        if not isinstance(private, ec.EllipticCurvePrivateKey) or not isinstance(private.curve, ec.SECP256R1):
            raise ValueError("VAPID 必须使用 P-256 私钥")
        public = private.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        return base64.urlsafe_b64encode(public).decode().rstrip("=")

    def _harmony_jwt(self) -> tuple[str, str, float]:
        """
        使用 AppGallery Connect 服务账号生成 HarmonyOS V3 所需的 PS256 JWT。
        """
        credentials = json.loads(Path(self.config.PUSH_HARMONY_KEY_FILE).read_text(encoding="utf-8"))
        project, key_id, issuer = (credentials[field] for field in ("project_id", "key_id", "sub_account"))
        if not isinstance(project, str) or not re.fullmatch(r"[0-9]{1,32}", project):
            raise ValueError("无效的 Push Kit 项目 ID")
        if any(not isinstance(value, str) or not value for value in (key_id, issuer)):
            raise ValueError("无效的 Push Kit 服务账号")
        issued_at = int(time.time())
        token = jwt.encode({"iss": issuer, "aud": _HARMONY_AUDIENCE, "iat": issued_at, "exp": issued_at + 3600},
                           credentials["private_key"], algorithm="PS256", headers={"kid": key_id})
        return project, token, issued_at + 3000

    async def _harmony_credentials(self, topic: str) -> tuple[str, str]:
        """
        单进程只生成一份有效签名。包名和云端授权均须由 Server 运营者配置。
        """
        if not self.config.PUSH_HARMONY_KEY_FILE or topic not in self.config.PUSH_HARMONY_TOPICS.split(","):
            return "", ""
        async with self.harmony_lock:
            if self.harmony_jwt_cache[2] <= time.time():
                self.harmony_jwt_cache = await asyncio.to_thread(self._harmony_jwt)
            return self.harmony_jwt_cache[:2]

    async def harmony_available(self, topic: str) -> bool:
        """
        注册前确认应用白名单和本地服务账号密钥可用。实际云端接受由试发接口确认。
        """
        try:
            return bool((await self._harmony_credentials(topic))[1])
        except (OSError, ValueError, TypeError, KeyError, jwt.PyJWTError):
            return False

    def _apns_jwt(self) -> str:
        """
        每五十分钟更新 ES256 provider token，设备令牌不参与签名。
        """
        token, expires = self.jwt_cache
        if time.time() < expires:
            return token
        token = jwt.encode({"iss": self.config.PUSH_APNS_TEAM_ID, "iat": int(time.time())},
                           Path(self.config.PUSH_APNS_KEY_FILE).read_bytes(), algorithm="ES256",
                           headers={"kid": self.config.PUSH_APNS_KEY_ID})
        self.jwt_cache = (token, time.time() + 3000)
        return token

    async def send(self, device: PushDevice, message: PushMessage) -> tuple[bool, bool, str]:
        """
        返回已接受、设备失效和受控原因；失败不向调用方暴露端点、令牌或私钥。
        """
        if device.transport == "webpush":
            async with self.web_semaphore:
                try:
                    identifier = await save_message(device, message)
                except RedisError:
                    return False, False, "消息全文暂存失败，请稍后重试"
                return await asyncio.to_thread(self._send_web, device, message, identifier)
        if device.transport == "harmony":
            return await self._send_harmony(device, message)
        return await self._send_apns(device, message)

    async def _send_harmony(self, device: PushDevice, message: PushMessage) -> tuple[bool, bool, str]:
        """
        系统按账号绑定显示。锁屏文案保持通用，点击后由 App 核对仍有效的安装归属。
        """
        try:
            project, authorization = await self._harmony_credentials(device.topic)
            if not authorization:
                return False, False, "鸿蒙 Push Kit 未配置"
            identifier = secrets.token_hex(16)
            notification = {
                "category": "MARKETING", "title": "MoviePilot", "body": "你有一条新的通知",
                "profileId": device.installation, "appMessageId": identifier, "foregroundShow": True,
                "clickAction": {"actionType": 0, "data": {"mpNoticeId": identifier,
                                                         "mpNoticeProfile": device.installation,
                                                         "mpNoticeRoute": message.route}},
            }
            # 深链过长时收敛到消息中心，保持通知请求大小稳定。
            if len(message.route.encode()) > 1024:
                notification["clickAction"]["data"]["mpNoticeRoute"] = "/?shotcut=message"
            payload = {"payload": {"notification": notification},
                       "target": {"token": [json.loads(device.destination)["token"]]}, "pushOptions": {"ttl": 300}}
            if self.client is None:
                self.client = httpx.AsyncClient(http2=True, timeout=15, transport=self.transport)
            response = await self.client.post(f"https://push-api.cloud.huawei.com/v3/{project}/messages:send",
                                              json=payload, headers={"authorization": f"Bearer {authorization}",
                                                                     "push-type": "0"})
            result = response.json()
            code = result.get("code") if isinstance(result, dict) else None
            if response.status_code == 200 and code == "80000000":
                return True, False, "已提交 Push Kit"
            # 华为的全令牌无效响应也可能来自配置错误，保留绑定供令牌更新或管理员修复。
            return False, False, f"Push Kit 拒绝（HTTP {response.status_code}）"
        except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError, jwt.PyJWTError):
            return False, False, "Push Kit 连接或密钥配置失败"

    async def _send_apns(self, device: PushDevice, message: PushMessage) -> tuple[bool, bool, str]:
        """
        使用设备注册时的 topic 和环境发送，4 KiB 上限按实际 UTF-8 字节检查。
        """
        if not self.apns_available() or device.topic not in self.config.PUSH_APNS_TOPICS.split(","):
            return False, False, "APNs 未配置"
        payload = {"aps": {"alert": {"title": message.title, "body": message.body}, "sound": "default"},
                   "moviepilot": {"origin": device.origin, "route": message.route, "owner": device.owner}}
        # 海报和来源图标由通知扩展加载；带任一字段时才请求扩展处理，旧通知载荷保持不变。
        media = {key: value for key in ("image", "icon") if (value := getattr(message, key))}
        encoded = self._apns_payload(payload, media)
        # 可选媒体不得挤占正文：超限时先放弃海报、再放弃图标，仍超限才拒绝。
        for field in ("image", "icon"):
            if len(encoded) <= 4096:
                break
            media.pop(field, None)
            encoded = self._apns_payload(payload, media)
        if len(encoded) > 4096:
            return False, False, "通知超过 APNs 4 KiB 上限"
        host = "api.sandbox.push.apple.com" if device.environment == "sandbox" else "api.push.apple.com"
        try:
            authorization = await asyncio.to_thread(self._apns_jwt)
            if self.client is None:
                self.client = httpx.AsyncClient(http2=True, timeout=15, transport=self.transport)
            response = await self.client.post(f"https://{host}/3/device/{device.destination}", content=encoded,
                                              headers={"authorization": f"bearer {authorization}", "apns-topic": device.topic,
                                                       "apns-push-type": "alert", "apns-priority": "10", "apns-expiration": "0"})
            if response.status_code == 200:
                return True, False, "已提交 APNs"
            try:
                reason = response.json().get("reason", "")
            except (ValueError, AttributeError):
                reason = ""
            gone = response.status_code == 410 and reason == "Unregistered"
            return False, gone, f"APNs 拒绝（{response.status_code}）"
        except (httpx.HTTPError, OSError, ValueError, jwt.PyJWTError):
            return False, False, "APNs 连接或密钥配置失败"

    @staticmethod
    def _apns_payload(payload: dict, media: dict[str, str]) -> bytes:
        """
        合并可选媒体字段并编码；存在媒体时声明 mutable-content 交给通知扩展补全展示。
        """
        if not media:
            return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        merged = {"aps": {**payload["aps"], "mutable-content": 1}, "moviepilot": {**payload["moviepilot"], **media}}
        return json.dumps(merged, ensure_ascii=False, separators=(",", ":")).encode()

    def _send_web(self, device: PushDevice, message: PushMessage, identifier: str = "") -> tuple[bool, bool, str]:
        """
        浏览器订阅由 Server 的 VAPID 身份加密，404/410 才清理失效端点。
        """
        if not self.config.PUSH_VAPID_KEY_FILE or not self.config.PUSH_VAPID_SUBJECT:
            return False, False, "Web Push 未配置"
        payload = {"title": message.title, "body": message.body,
                   "url": device.origin + "/#" + message.route, "origin": device.origin,
                   "route": message.route, "owner": device.owner}
        if message.image:
            payload["image"] = message.image
        if identifier:
            payload["id"] = identifier
            payload["body"] = message.body.encode()[:1024].decode("utf-8", errors="ignore")
            # 长正文与极长图片/实例地址保留在全文中，系统预览不能突破加密载荷上限。
            for field in ("url", "body", "image", "route", "origin"):
                if len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()) <= 3800:
                    break
                payload.pop(field, None)
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode()) > 3800:
            return False, False, "通知超过 Web Push 大小上限"
        try:
            webpush(subscription_info=json.loads(device.destination), data=encoded,
                    vapid_private_key=self.config.PUSH_VAPID_KEY_FILE,
                    vapid_claims={"sub": self.config.PUSH_VAPID_SUBJECT}, ttl=300, timeout=10)
            return True, False, "已提交 Web Push"
        except WebPushException as error:
            status = getattr(error.response, "status_code", 0)
            return False, status in {404, 410}, f"Web Push 拒绝（{status}）"
        except (OSError, ValueError, RequestException):
            return False, False, "Web Push 密钥或订阅无效"


push_delivery = PushDelivery()
