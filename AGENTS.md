# `ftnuaa_mcp` 工程规范

## 目录分工
- `src/ftnuaa_mcp/`：全异步只读飞天云课堂 MCP 服务（`server.py`）、错误体系（`errors.py`）、认证与导入（`auth.py`）、浏览器/终端登录（`browser_login.py`）、只读 API 客户端（`client.py`）、本地优先检索/讲义/大纲引擎（`review.py`）、断点续传下载器（`downloader.py`）与 CLI（`cli.py`）。
- `tests/`：`test_auth.py`、`test_client_and_downloader.py`、`test_login_and_cli.py`、`test_protocol.py`、`test_review_and_v05.py`、`test_server.py`。

## 核心约束
- **严格只读与反爬红线**：仅调用只读 GET 与白名单只读 POST 接口；严禁绕过瑞数 HTTP 412、验证码或任何访问控制；不处理或保存用户账号密码。
- **凭据与下载沙箱**：凭据（`auth.json`、`cookie.json`、`.env`、`.ftnuaa/`）与 `downloads/` 均不入 Git；POSIX 下以 `0600` 原子写入；工具与日志绝不返回 Token、Cookie 或隐私字段；MCP 下载工具仅允许相对 `subdir`，禁止任意 `output_dir` 越界。
- **网络边界**：API 客户端禁用自动重定向（防跨主机泄露 `jwt-token`），校验域名/协议白名单；遇 HTTP 412 或二次 401 立即向上抛出并中止批量任务。

## 验证与提交
- 校验命令：`uv run ruff check .` 与 `uv run pytest -v`。
- 提交信息遵循中文 Conventional Commits，并同步 SemVer 附注标签。
