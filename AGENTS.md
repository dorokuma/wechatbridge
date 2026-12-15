# Agent Guidelines
档位：L1
检查：`make check`（`unittest discover -s tests`）；版本检查：`scripts/check_version_bump.py`。
安全：真实凭据禁入库/日志/URL。
发版：升 `__version__` + `CHANGELOG.md`，annotated Tag 触发 `.github/workflows/release.yml` 发布 PyPI。

## 安全不变量 / 信任模型
- 面向单用户或可信小圈子；不提供敌对多租户隔离，模型与附件内容仍按不可信输入校验。
- 凭据扫描须比对宿主 HOME 与当前 HOME 双根；clean 缓存不得短路另一根凭据或其它敏感性检查。
- `@path` 与出站产物须校验允许根、敏感内容及链接；媒体 URL 须校验 CDN 白名单且不跟随重定向。
- 日志与持久记忆须脱敏；异常细节不透传用户，persona 写入不跟随链接。
- 已知债务：出站产物校验后、发送前仍按名重开，存在窄 TOCTOU 窗口；可信小圈子前提不消除此窗口。
