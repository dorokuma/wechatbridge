# Agent Guidelines
档位：L1
检查：`make check`（`unittest discover -s tests`）；版本检查：`scripts/check_version_bump.py`。
安全：真实凭据禁入库/日志/URL。
发版：升 `__version__` + `CHANGELOG.md`，annotated Tag 触发 `.github/workflows/release.yml` 发布 PyPI。
