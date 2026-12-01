# 官方原生通行密钥的域名关联

本部署仅供维护官方 RP 域名的节点使用。普通用户自部署 MoviePilot 业务实例时，不需要再部署一个官方 Server，也不需要把自己的账号迁到统一节点。

## 分工与自部署边界

官方签名 App 固定使用 `movie-pilot.org` 作为原生通行密钥 RP。现有统一 Server 的 Nginx 已托管该域名，可同时提供三端系统校验所需的公开关联文件。它声明 App 与 RP 的关系，不代替 App 签名，也不是中央账号服务。

业务认证仍为 App 直接向用户选择的实例请求挑战、调用系统认证器、将凭据提交回同一实例，由该实例验证 WebAuthn 签名并签发自己的令牌。账号、公钥、事务和令牌不会因为关联文件托管而集中到官方节点。当前协议还将实例完整入口摘要写入挑战，防止固定 RP 下跨实例中继。

用户自行重签或重新编译 App 后，必须使最终安装包身份与关联文件重新匹配；使用自己的 RP 域名时还须同步自己的 App 域名声明和后台 RP 协议配置。尤其 iOS 普通 App 不能临时采用任意未关联域名。因此“业务服务任意自部署”与“任意重签 App 且完全不依赖官方域名”是不同的分发模式，后者不能直接继承官方 App 的信任关系。

## 仅托管确认过的公开身份

从最终签名包/控制台确认 Apple App ID（Prefix.Bundle ID）、Android 包名及证书 SHA-256、HarmonyOS appIdentifier，然后使用 App 仓库的 `tools/native-passkey-associations.py` 生成文件。只为已确认身份的平台生成；不得添加调试证书、未知身份或通配信任来临时放行。

将生成目录中的三个公开文件按原有内容合并、审核后安装到：

```text
/home/www/passkeys/.well-known/apple-app-site-association
/home/www/passkeys/.well-known/assetlinks.json
/home/www/passkeys/.well-known/applinking.json
```

目录独立于官网 `/home/www/public`，避免替换网站构建产物时删除关联文件。只有上述三个精确 URL 由该目录提供；生成工具旁边的 `native-passkey-backend.env` 不是公开资源，不要放入官网静态目录。

Nginx 路由直接返回 JSON，未安装的文件返回 404，不会回退到官网 HTML；关闭继承的 Basic Auth。成功响应的缓存时间为 5 分钟，缺失文件不附加这项成功缓存策略。Cloudflare 等外层代理仍须让系统能够无登录、无验证码地通过有效公网 HTTPS 访问这些精确路径，且不能重定向到其它域名或路径。

生产配置需单独审核并授权应用；Git 提交、Server 镜像发布不会自动重载宿主 Nginx。应用前先运行实际配置的 `nginx -t`，再按既有运维流程 reload，并逐个核对公网状态、MIME、响应正文、签名身份和平台关联结果。文件存在及 HTTP 200 本身不代表 App 已通过系统关联验证。

## 已核验的分发身份

- **Apple（iOS / iPadOS）**：`docker/passkeys/.well-known/apple-app-site-association` 对应正式 Apple 开发者团队 `ZJTN8M3KZB` 与 Bundle ID `com.moviepilot.app`（`ZJTN8M3KZB.com.moviepilot.app`，与线上 APNs 生产配置 `PUSH_APNS_TEAM_ID` / `PUSH_APNS_TOPICS` 一致）。
- **Android**：`docker/passkeys/.well-known/assetlinks.json` 来自官方 `v2.0.16` 的 `MoviePilot-2.0.16-android-arm64-v8a.apk`。已核对 Release 的 SHA256SUMS、APK v2 签名和包名 `com.moviepilot.app`；证书 SHA-256 为 `10:C8:57:88:05:69:B6:29:23:D4:77:BE:D9:35:97:91:03:89:D0:E0:CC:C1:5C:DF:61:20:ED:79:34:93:4A:0C`。后续原生 App 必须延续相同正式证书，或经审核追加轮换证书。
- **HarmonyOS（应用市场版）**：`docker/passkeys/.well-known/applinking.json` 对应正式提审产物 `MoviePilot-2.0.18-harmony-appgallery.app`，包名 `com.moviepilot.client`，`appIdentifier` 为 `6917623249574790360`。维护者确认的最终提审包 SHA-256 为 `8254fd69b9ee8482f26d25c0f7c9322f4c177a002b203711fd199e3ed7c80224`，版本代码 `2001844`；截至 2026 年 12 月 1 日仍在等待审核，不能称为已上架。应用签名证书 SHA-256 为 `18:22:C1:19:24:02:E9:EB:3F:36:D0:2C:63:33:C9:44:51:F9:73:1E:B9:15:F8:E6:F2:76:FC:F5:51:DB:F6:93`。后续重打包须独立记录新摘要和源码提交，不沿用旧包摘要。

部署时将上述三份文件安装到专用目录 `/home/www/passkeys/.well-known/`。Nginx 和关联文件不打入 Python 业务镜像，需在宿主单独安装并测试、重载。

## 平台验收与限制

- Apple：最终有效 Associated Domains entitlement、App ID 与 AASA 的 webcredentials 关系一致。
- Android：assetlinks 的包名及正式证书指纹与最终 APK 一致，实例信任对应的精确 Android WebAuthn Origin。
- HarmonyOS：完成开发者平台域名配置及精确 App Linking 验证，再从正式安装包核验实际 WebAuthn Origin；后端默认正式来源契约不等于已完成真机验收；不符时应明确停用并修正精确契约，不能跳过校验。
- 三端分别执行真实设备的注册、登录、取消、同名账号/不同实例、旧网页密钥兼容验收，保留各自结果。关联文件仅提供公共域名信任元数据，不免除这些验收条件。

参考：[Apple associated domains](https://developer.apple.com/documentation/xcode/supporting-associated-domains)、[Android Credential Manager prerequisites](https://developer.android.com/identity/credential-manager/prerequisites)、[HarmonyOS App Linking](https://developer.huawei.com/consumer/en/doc/doccenter-capabilities/app-linking-startupapp)。
