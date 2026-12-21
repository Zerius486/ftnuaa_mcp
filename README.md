# ftnuaa_mcp

面向南京航空航天大学“飞天云课堂”（`ft.nuaa.edu.cn`）的严格只读 MCP Server 与 CLI 工具，用于在用户正常登录后查询课程、课次与回放信息，并下载上课视频回放及复习资料（字幕/逐字稿、AI 课程概要、AI PPT 截图与 OCR 索引、课程附件列表）。

## 为什么不直接做纯终端扫码？

南航统一身份认证（`authserver.nuaa.edu.cn`）本身支持扫码，但认证后跳转 `ft.nuaa.edu.cn/cloud-rbac/authorize` 必经动态反机器人校验（HTTP 412），纯 HTTP 请求无法直接走完登录回调。本项目**不破解、不绕过任何校验，也不触碰账号密码**，而是直接复用你电脑上已有的可见 **Edge / Chrome / Chromium** 窗口完成登录，体验同样只需一条命令。

## 三步快速开始

### 1. 安装依赖

```bash
uv sync
```

需要音频提取（`audio_only=true`）或 HLS `.m3u8` 转封装时，需本机已安装 `ffmpeg`。

### 2. 一条命令登录

**默认方式（终端打印链接，类似 `gcloud` / Google CLI，通用于 Windows / macOS / Linux / SSH 无桌面服务器及任意浏览器）**：

```bash
uv run ftnuaa-cli login
```

1. 终端打印可点击的飞天云课堂登录链接（加 `--open` 可同时尝试用默认浏览器打开）；
2. 在浏览器完成南航统一身份认证（支持扫码或密码，建议勾选「**7天免登录**」），页面显示 JSON（若停留在首页，再点终端提示的 `/oauth2/token` 备用链接）；
3. 按 `Ctrl+A`、`Ctrl+C` 复制整页 JSON，回到终端粘贴并回车（单行 JSON 无需 `Ctrl+D`，自动以 `0600` 权限写入 `auth.json` 并立即在线校验）。

**桌面免复制模式（`--auto`，自动拉起本机 Edge / Chrome / Chromium 并自动关窗）**：

```bash
uv run ftnuaa-cli login --auto
```

- 复用系统已有浏览器（无需安装 Playwright 浏览器内核），使用独立持久化目录 `.ftnuaa/browser_profile/`（已 gitignore），不碰日常浏览器数据且能记住「7天免登录」。
- Token 过期（约 24 小时）后再次运行 `uv run ftnuaa-cli login`（或 `--auto`）即可刷新。

> **远程同步与万能导入**：
> - `login`（含 `--auto`）支持 `--sync-to <ssh-host>`（默认同步到 `~/projects/ftnuaa_mcp`，也可写 `<ssh-host>:<remote_dir>`）；
> - 也可直接使用 `uv run ftnuaa-cli auth import <文件或 ->`（自动识别 `/oauth2/token` JSON、`Copy as cURL`、`auth.json`、Cookie-Editor JSON、Netscape `cookies.txt`、裸 JWT 或 `Cookie:` Header）。

### 3. 一键生成 MCP 客户端配置

```bash
uv run ftnuaa-cli config antigravity   # 也支持 codex / claude / cursor / generic
```

将输出的配置片段粘贴到对应客户端的 MCP 配置中即可（已包含本机虚拟环境绝对路径与 600 秒长超时，避免下载大视频超时）。

## 手动刷新凭据（备选）

1. **刷新 `cookie.json`**：登录飞天云课堂后打开 `http://ft.nuaa.edu.cn/jy-application-resourcemanage/authority/me`（确认返回含你姓名的 JSON），在该页面用 Cookie 插件导出并覆盖 `cookie.json`。
2. **使用 `auth import` 导入**：在浏览器 DevTools 的 Network 面板右键任意 `/jy-application-resourcemanage/v1/...` 请求 → `Copy as cURL`，执行 `uv run ftnuaa-cli auth import -` 并粘贴后按 `Ctrl+D`（Windows 按 `Ctrl+Z` 回车）。

## 凭据优先级与热加载

按以下顺序读取（严禁提交或粘贴到聊天记录中）：
1. `FTNUAA_JWT_TOKEN` 环境变量或本工程下的 `auth.json`（未过期则直接使用）
2. `FTNUAA_COOKIE` 环境变量或本工程下的 `cookie.json` / `cookies.json` / `cookies.txt`（自动调用 `/oauth2/token` 换取 `jwt-token`）

工具监听凭据文件 `mtime`，更新 `auth.json` / `cookie.json` 后 MCP Server 自动热加载，无需重启。

## 环境变量（可选）

| 变量名 | 说明 | 默认值 |
| --- | --- | --- |
| `FTNUAA_BASE_URL` | API 基础地址 | `http://ft.nuaa.edu.cn/jy-application-resourcemanage` |
| `FTNUAA_COOKIE_FILE` | 指定 Cookie 文件路径 | 自动查找 `cookie.json` / `cookies.json` / `cookies.txt` |
| `FTNUAA_AUTH_FILE` | 指定 `auth.json` 文件路径 | 自动查找 `auth.json` |
| `FTNUAA_JWT_TOKEN` | 直接提供 JWT | 空 |
| `FTNUAA_COOKIE` | 直接提供 Cookie Header 字符串 | 空 |
| `FTNUAA_DOWNLOAD_DIR` | 默认下载目录 | `<repo>/downloads` |
| `FTNUAA_API_TIMEOUT` | API 超时（秒） | `30` |
| `FTNUAA_DOWNLOAD_TIMEOUT` | 下载超时（秒） | `300` |

## MCP 工具列表（共 12 个，严格只读）

1. `health_check(check_online=False)`：检查本地凭据状态（绝不返回 Cookie/Token 明文），可选联网校验登录态与当前用户信息。
2. `list_terms()`：列出全部学期与当前学期标识。
3. `list_courses(term_id=None, keyword="", include_all_terms=False)`：列出课程/教学班。
4. `list_course_lessons(tecl_id, asc=True, week=None, only_with_vod=False)`：列出教学班全部课次及回放/字幕/AI PPT/资料标记。
5. `get_lesson_detail(lesson_id, include_urls=False)`：查看单节课的视频视角（`教师1`/`教师2`/`学生1`/`学生2`/`PPT`/`电子白板`/`合成通道`）、时长、大小及 AI 功能可用性。
6. `get_lesson_subtitles(lesson_id, keyword="", format="text", max_segments=0)`：获取课堂字幕/逐字稿，支持关键词筛选与 `text`/`srt`/`json` 格式。
7. `get_lesson_ai_summary(lesson_id)`：获取 AI 课程概要、重点、分段摘要与思维导图。
8. `get_lesson_ai_ppt(lesson_id, include_ocr=True)`：获取 AI 切片 PPT 列表、时间戳、图片 URL 与 OCR 文本。
9. `list_course_resources(tecl_id, lesson_id=None)`：查看课程/课次上传附件列表。
10. `download_lesson_video(lesson_id, views="auto", audio_only=False, subdir="", output_dir="", on_conflict="skip")`：下载单节课视频（支持断点续传、多视角选择、纯音频 `.m4a` 提取及 HLS `.m3u8` 转封装）。
11. `download_lesson_materials(lesson_id, include_subtitles=True, subtitle_formats="srt,txt", include_summary=True, include_ppt=True, subdir="", output_dir="", on_conflict="skip")`：下载字幕（自动解压 ZIP）、AI 概要（`.md` + 官方 `.docx`）及 AI PPT 截图与 OCR 索引。
12. `download_course_replays(...)`：按周次/日期/课次 ID 批量下载整门课程回放与复习资料，单节失败不中断整批任务。

## CLI 使用示例

```bash
uv run ftnuaa-cli login
uv run ftnuaa-cli auth import cookies.txt
uv run ftnuaa-cli config antigravity
uv run ftnuaa-cli health --online
uv run ftnuaa-cli terms
uv run ftnuaa-cli courses
uv run ftnuaa-cli lessons <tecl_id>
uv run ftnuaa-cli detail <lesson_id>
uv run ftnuaa-cli download-materials <lesson_id> --output-dir ./downloads
uv run ftnuaa-cli download-video <lesson_id> --views ppt
uv run ftnuaa-cli download-course <tecl_id> --week 13 --no-video
```
