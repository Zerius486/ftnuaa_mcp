# 飞天云课堂 (NUAA) 全功能只读 MCP

让支持 MCP 的 AI 客户端（如 Antigravity、Codex、Claude Desktop 等）通过 **stdio** 只读访问南京航空航天大学 [飞天云课堂](http://ft.nuaa.edu.cn)：涵盖学期与课程检索、教学班全量课次浏览、多视角回放视频/音频下载、课堂字幕与逐字稿提取、AI 课程概要（Markdown 与 Word）、AI 切片 PPT 截图与 OCR 索引，以及课程上传附件列表查询。

## 核心特性

- **12 个只读 MCP 工具 + 配套 CLI**：覆盖查学期、找课、看课次、读字幕/AI 概要/PPT 索引、下回放与复习资料全场景。
- **多视角断点续传与复习资料一键打包**：自动识别 `教师1`/`教师2`/`学生1`/`学生2`/`PPT`/`电子白板`/`合成通道` 视角与文件大小；MP4 支持 `.part` + HTTP `Range` 断点续传与原子重命名，支持 `ffmpeg` 纯音频 `.m4a` 提取与 HLS `.m3u8` 转封装；字幕导出 ZIP 自动解压（失败回退 JSON 生成），AI PPT 自动下载原图并生成 `slides_ocr.md` 索引。
- **终端链接与本机浏览器双登录模式 + 热加载**：默认提供类似 `gcloud` 的终端可点击链接登录（全平台与无桌面 SSH 通用），桌面端支持 `--auto` 复用本机可见 Edge/Chrome/Chromium 自动抓取并关窗；另提供万能 `auth import`（支持 `/oauth2/token` JSON、`Copy as cURL`、`auth.json`、Cookie-Editor JSON、Netscape `cookies.txt`、裸 JWT 与 `Cookie:` Header）。监听凭据文件 `mtime` 自动热加载，无需重启 MCP。
- **严格只读安全边界**：
  - 仅调用只读查询与下载接口，绝不修改平台状态或触碰账号密码。
  - 认证回调路径受动态反机器人校验保护，本项目不破解、不绕过任何校验，登录全程由用户在自己的浏览器中完成。
  - 凭据以 `0600` 权限原子写入本地文件；工具与日志绝不返回 Cookie、Token 明文或手机号/邮箱/身份证号等隐私字段。
  - 下载前校验相对 `subdir` 路径穿越防护，支持 `skip` / `overwrite` / `rename` 冲突策略；单节课失败不中断批量任务。

## 1. 安装

要求 **Python >= 3.11** 与 `uv`（或 `pip`）。

```bash
cd /path/to/ftnuaa_mcp
uv sync --extra dev
```

全局安装可编辑 CLI（可选，便于随时执行 `ftnuaa-cli`）：

```bash
uv tool install --editable --force .
```

或使用 `pip`：

```bash
python3 -m venv .venv
./.venv/bin/python -m pip install -e ".[dev]"
```

> 如需使用纯音频提取（`audio_only=true`）或 HLS `.m3u8` 转封装，请确保本机已安装 `ffmpeg`。

## 2. 登录与配置

推荐直接使用默认终端链接登录（全平台与无桌面 SSH 通用；因平台认证回调存在 HTTP 412 反机器人校验，登录需在浏览器完成）：

```bash
uv run ftnuaa-cli login
```

1. 点击终端打印的登录链接（加 `--open` 可同时尝试用默认浏览器打开）；
2. 在浏览器完成南航统一身份认证（支持扫码或密码，建议勾选「**7天免登录**」），页面显示 JSON（若停留在首页，再点终端提示的 `/oauth2/token` 备用链接）；
3. 按 `Ctrl+A`、`Ctrl+C` 复制整页 JSON，回到终端粘贴并回车（单行 JSON 无需 `Ctrl+D`，自动以 `0600` 权限写入 `auth.json` 并立即在线校验）。

桌面端免复制模式（自动探测并拉起本机 Edge / Chrome / Chromium，登录后自动保存并关窗；独立配置存于 `.ftnuaa/browser_profile/`）：

```bash
uv run ftnuaa-cli login --auto
```

> 无桌面远程主机可在桌面端运行 `uv run ftnuaa-cli login --sync-to <ssh-host>`（默认同步至 `~/projects/ftnuaa_mcp`，也可写 `<ssh-host>:<remote_dir>`）。

若已从浏览器导出凭据，也可一键导入（支持 `/oauth2/token` JSON、`Copy as cURL`、`auth.json`、Cookie-Editor JSON、Netscape `cookies.txt`、裸 JWT 或 `Cookie:` Header；传 `-` 可从标准输入粘贴）：

```bash
uv run ftnuaa-cli auth import path/to/cookies.txt
```

常用环境变量（完整模板见 [.env.example](.env.example)，可写入客户端 `env`、当前进程环境或本地 `.env`；凭据优先读取 `FTNUAA_JWT_TOKEN` / `auth.json`，其次 `FTNUAA_COOKIE` / `cookie.json`）：

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `FTNUAA_BASE_URL` | `http://ft.nuaa.edu.cn/jy-application-resourcemanage` | 飞天云课堂 API 基础地址 |
| `FTNUAA_AUTH_FILE` | 自动查找 `<项目目录>/auth.json` | 本地 JWT 凭据文件路径（支持变更热加载） |
| `FTNUAA_COOKIE_FILE` | 自动查找 `cookie.json` / `cookies.json` / `cookies.txt` | 本地 Cookie 文件路径（自动换取 JWT 并支持变更热加载） |
| `FTNUAA_JWT_TOKEN` | 空 | 直接通过环境变量注入 JWT |
| `FTNUAA_COOKIE` | 空 | 直接通过环境变量注入 Cookie Header 字符串 |
| `FTNUAA_DOWNLOAD_DIR` | `<项目目录>/downloads` | 视频回放与复习资料下载根目录 |
| `FTNUAA_API_TIMEOUT` | `30` | API 请求超时（秒） |
| `FTNUAA_DOWNLOAD_TIMEOUT` | `300` | 文件与视频下载超时（秒） |

## 3. 接入 MCP 客户端

参考 [mcp-config.example.json](mcp-config.example.json)（或直接运行 `uv run ftnuaa-cli config antigravity` 生成当前机器的完整配置，也支持 `codex` / `claude` / `cursor` / `generic`）：

```json
{
  "mcpServers": {
    "ftnuaa_mcp": {
      "command": "/abs/path/to/ftnuaa_mcp/.venv/bin/python",
      "args": ["-m", "ftnuaa_mcp.server"],
      "timeoutSeconds": 600,
      "env": {
        "FTNUAA_DOWNLOAD_DIR": "/abs/path/to/ftnuaa_mcp/downloads"
      }
    }
  }
}
```

## 4. 工具一览（共 12 个）

### 基础与课程导航
| 工具名 | 说明 |
| --- | --- |
| `health_check` | 检查本地凭据文件状态（不泄露凭据明文），可选 `check_online=true` 校验当前登录用户 |
| `list_terms` | 列出飞天云课堂全部学期信息与当前学期标识 |
| `list_courses` | 列出已选课程/教学班（默认当前学期），支持 `term_id`、`keyword` 与 `include_all_terms` |
| `list_course_lessons` | 列出指定教学班（`tecl_id`）全部课次及回放、字幕、AI PPT、资料可用性标记 |
| `list_course_resources` | 列出教学班（或指定课次）的上传课程附件列表 |

### 课次详情与 AI 复习内容
| 工具名 | 说明 |
| --- | --- |
| `get_lesson_detail` | 查看单节课（`lesson_id`）的视频视角、时长、文件大小及 AI 功能状态（默认隐藏签名 URL） |
| `get_lesson_subtitles` | 获取单节课字幕/逐字稿，支持 `keyword` 过滤、`max_segments` 截断与 `text`/`srt`/`json` 格式 |
| `get_lesson_ai_summary` | 获取单节课的 AI 课程概要、核心要点、分段摘要及思维导图 |
| `get_lesson_ai_ppt` | 获取单节课的 AI PPT 切片列表（页码、时间戳、图片 URL、关键词与可选 OCR 文本） |

### 视频回放与资料下载
| 工具名 | 说明 |
| --- | --- |
| `download_lesson_video` | 下载单节课视频回放（`.part` 断点续传）或提取 `.m4a` 音频，支持 `views` 选择（`auto`/`all`/编号/名称）与冲突策略 |
| `download_lesson_materials` | 下载单节课复习资料：字幕（自动解压 ZIP 或 JSON 回退）、AI 概要（`.md` + 官方 `.docx`）及 AI PPT 截图与 OCR 索引 |
| `download_course_replays` | 按 `lesson_ids`、`week`、`date_from`/`date_to` 与 `limit` 批量下载整门课程回放与资料，单节异常不中断整批 |

## 5. CLI 使用示例

```bash
uv run ftnuaa-cli login                            # 终端打印登录链接并粘贴 JSON（推荐）
uv run ftnuaa-cli login --auto                     # 桌面端拉起 Edge/Chrome 自动抓取并关窗
uv run ftnuaa-cli auth import cookies.txt          # 从文件导入凭据（传 - 从 stdin 粘贴）
uv run ftnuaa-cli config antigravity               # 输出对应客户端的 MCP 配置片段
uv run ftnuaa-cli health --online                  # 检查本地凭据并在线校验登录态
uv run ftnuaa-cli terms                            # 列出学期
uv run ftnuaa-cli courses                          # 列出当前学期课程
uv run ftnuaa-cli lessons <tecl_id>                # 列出课程全部课次
uv run ftnuaa-cli detail <lesson_id>               # 查看单节课视角与文件大小
uv run ftnuaa-cli download-materials <lesson_id>   # 下载字幕、AI 概要与 PPT 截图
uv run ftnuaa-cli download-video <lesson_id> --views ppt
uv run ftnuaa-cli download-course <tecl_id> --week 13 --no-video
```

## 6. 开发与测试

```bash
uv run pytest -v
```

## 许可证

MITNC-1.0（MIT + NO CLAUDE，`LicenseRef-MITNC-1.0`）— 见 [LICENSE](LICENSE)。项目许可证适用于本项目代码，不授予第三方课程视频与课件的复制或再分发权；请遵守学校、平台及授课教师的使用要求。
