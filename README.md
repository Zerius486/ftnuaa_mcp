# 飞天云课堂 (NUAA) 全功能只读 MCP

让支持 MCP 的 AI 客户端（如 Antigravity、Codex、Claude Desktop、DeepSeek Harness 等）通过 **stdio** 只读访问南京航空航天大学 [飞天云课堂](http://ft.nuaa.edu.cn)：涵盖学期与课程检索、教学班全量课次浏览、多视角回放视频/音频下载、课堂字幕与逐字稿提取、AI 课程概要（Markdown 与 Word）、AI 切片 PPT 截图与 OCR 索引，以及课程上传附件列表查询。

## 核心特性

- **15 个只读 MCP 工具 + 4 个内置 Prompts + 配套 CLI**：覆盖查学期、找课、看课次、时间窗字幕切片、PPT 关键词/页码筛选、本地优先跨课次全文检索、结构化讲义与整课大纲导出、附件下载及批量回放下载全场景。
- **全异步引擎、有界并发与实时进度推送**：基于 `httpx.AsyncClient`、`lifespan` 与 MCP `report_progress`；`list_terms`/`list_courses` 支持短 TTL 缓存，AI PPT 截图与在线补齐采用 `Semaphore(4)` 有界并发；全部工具声明 `ToolAnnotations`、Pydantic 参数约束与结构化 `error_code` / `retryable` / `hint`。
- **多视角断点续传与防空壳资料校验**：自动识别 `教师1`/`教师2`/`学生1`/`学生2`/`PPT`/`电子白板`/`合成通道` 视角与文件大小；MP4 支持 `.part` + HTTP `Range` 断点续传、断流自动重试、跨主机重定向剥离敏感请求头、伪 HTML 识别与体积上限；支持 `ffmpeg`（带协议白名单与超时）纯音频 `.m4a` 提取与 HLS `.m3u8` 转封装；字幕导出自动识别完整 ZIP（含空 ZIP `PK\x05\x06`）与空壳文本并支持自愈重下；下载复习资料时默认零额外请求同步生成带 YAML Frontmatter 的结构化 `lecture_notes.md`。
- **终端链接与本机浏览器双登录模式 + 热加载**：默认提供类似 `gcloud` 的终端可点击链接登录（全平台与无桌面 SSH 通用），桌面端支持 `--auto` 复用本机可见 Edge/Chrome/Chromium 自动抓取并关窗；另提供万能 `auth import`（支持 `/oauth2/token` JSON、`Copy as cURL`、`Copy as PowerShell`、`auth.json`、Cookie-Editor JSON、Netscape `cookies.txt`、裸 JWT 与 `Cookie:` Header）。监听凭据文件 `mtime` 自动热加载，无需重启 MCP。
- **严格只读安全边界**：
  - 仅调用只读 GET 与白名单只读 POST 接口，API 客户端禁用自动重定向（防止跨主机泄露 `jwt-token`），并校验域名/协议白名单。
  - 认证回调路径受动态反机器人校验保护，本项目不破解、不绕过任何校验；遇 HTTP 412 或重试后仍 401 立即中止批量任务。
  - 凭据以 `0600` 原子创建写入本地文件；工具与日志绝不返回 Cookie、Token 明文或隐私字段。
  - MCP 下载工具仅开放下载根目录内的相对 `subdir`，拦截路径穿越与任意 `output_dir` 越界。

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

若已从浏览器导出凭据，也可一键导入（支持 `/oauth2/token` JSON、`Copy as cURL`、`Copy as PowerShell`、`auth.json`、Cookie-Editor JSON、Netscape `cookies.txt`、裸 JWT 或 `Cookie:` Header；传 `-` 可从标准输入粘贴）：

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
| `FTNUAA_MAX_FILE_MB` | `4096` | 单文件下载体积上限（MB） |
| `FTNUAA_REQUEST_DELAY_MS` | `150` | API 请求最小间隔（毫秒），降低触发风控风险 |
| `FTNUAA_CACHE_TTL` | `300` | `list_terms`/`list_courses` 内存缓存 TTL（秒），设 `0` 关闭 |
| `FTNUAA_EXTRA_DOMAINS` | 空 | 逗号分隔的附加合法媒体域名白名单 |

## 3. 接入 MCP 客户端

参考 [mcp-config.example.json](mcp-config.example.json)（或直接运行 `uv run ftnuaa-cli config antigravity` 生成当前机器的完整配置，也支持 `codex` / `claude` / `cursor` / `dsh` / `generic`）：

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

## 4. 工具一览（共 15 个）

### 基础与课程导航
| 工具名 | 说明 |
| --- | --- |
| `health_check` | 检查本地凭据状态、权限告警、剩余有效期、`ffmpeg` 与白名单（不泄露凭据明文），可选 `check_online=true` |
| `list_terms` | 列出飞天云课堂全部学期信息与当前学期标识（支持短 TTL 缓存） |
| `list_courses` | 列出已选课程/教学班（默认当前学期），支持 `term_id`、`keyword` 与 `include_all_terms`（含进度推送与缓存） |
| `list_course_lessons` | 列出指定教学班（`tecl_id`）全部课次及回放、字幕、AI PPT、资料可用性标记 |
| `list_course_resources` | 分页列出教学班（或指定课次）的上传课程附件列表与归一化 `resource_id` |

### 课次详情、精准切片与跨课检索
| 工具名 | 说明 |
| --- | --- |
| `get_lesson_detail` | 查看单节课（`lesson_id`）的视频视角、时长、文件大小及 AI 功能状态（默认隐藏签名 URL） |
| `get_lesson_subtitles` | 获取单节课字幕/逐字稿，支持 `keyword`、`start_seconds`/`end_seconds` 时间窗、`offset`/`max_segments` 分页、`text`/`srt`/`json` 与 `export_format="file"` |
| `get_lesson_ai_summary` | 获取单节课的 AI 课程概要、核心要点、分段摘要及思维导图 |
| `get_lesson_ai_ppt` | 获取单节课的 AI PPT 切片列表，支持 `keyword`、`page_start`/`page_end` 页码区间与 `max_slides` 筛选 |
| `search_course_content` | 本地优先跨课次全文检索字幕、AI 概要与 PPT OCR，支持 `local_only` 离线检索与有界在线补齐 |

### 回放、复习资料与大纲导出
| 工具名 | 说明 |
| --- | --- |
| `export_course_outline` | 汇总整门课程各周 AI 概要为带 YAML Frontmatter 的 `course_outline.md`（本地优先，缺失项显式标注） |
| `download_course_resource` | 按 `resource_id` 下载单个课程上传附件到本地下载根目录内（拒绝任意 URL） |
| `download_lesson_video` | 下载单节课视频回放（`.part` 断点续传）或提取 `.m4a` 音频到下载根目录内，支持 `views` 选择、`subdir` 与冲突策略 |
| `download_lesson_materials` | 下载单节课复习资料：字幕（防空壳）、AI 概要（`.md` + `.docx`）、有界并发 AI PPT 截图及结构化 `lecture_notes.md` |
| `download_course_replays` | 按 `lesson_ids`、`week`、`date_from`/`date_to` 与 `limit` 批量下载整门课程回放、资料、讲义与可选附件；遇 412/认证失效立即中止 |

### 内置 MCP Prompts（共 4 个）
| Prompt 名称 | 用途 |
| --- | --- |
| `review_lesson` | 结合 AI 概要、关键时段字幕与 PPT 索引整理单节课复习笔记 |
| `exam_cram_outline` | 汇总课程多周 AI 课程概要与核心要点，生成考前复习提纲 |
| `sync_course_replays` | 按周次增量同步课程回放视频/音频与全部复习资料 |
| `find_topic_in_course` | 跨课次定位特定知识点并给出精确回放时间戳 |

## 5. CLI 使用示例

```bash
uv run ftnuaa-cli login                            # 终端打印登录链接并粘贴 JSON（推荐）
uv run ftnuaa-cli login --auto                     # 桌面端拉起 Edge/Chrome 自动抓取并关窗
uv run ftnuaa-cli auth import cookies.txt          # 从文件导入凭据（传 - 从 stdin 粘贴）
uv run ftnuaa-cli doctor --online                  # 全面体检凭据、权限、ffmpeg、浏览器与代理
uv run ftnuaa-cli config antigravity               # 输出对应客户端的 MCP 配置片段（含 dsh/codex）
uv run ftnuaa-cli health --online                  # 检查本地凭据并在线校验登录态
uv run ftnuaa-cli terms                            # 列出学期
uv run ftnuaa-cli courses                          # 列出当前学期课程
uv run ftnuaa-cli lessons <tecl_id>                # 列出课程全部课次
uv run ftnuaa-cli detail <lesson_id>               # 查看单节课视角与文件大小
uv run ftnuaa-cli subtitles <lesson_id> --start-seconds 600 --end-seconds 1200
uv run ftnuaa-cli summary <lesson_id> --format md  # 查看单节课 AI 课程概要
uv run ftnuaa-cli ppt <lesson_id> --keyword 拉普拉斯
uv run ftnuaa-cli resources <tecl_id>              # 分页列出课程上传附件
uv run ftnuaa-cli download-resource <tecl_id> <resource_id>
uv run ftnuaa-cli search <tecl_id> "卡诺图" --local-only
uv run ftnuaa-cli export-outline <tecl_id> --week-from 1 --week-to 12
uv run ftnuaa-cli download-materials <lesson_id>   # 下载字幕、AI 概要、PPT 截图与 lecture_notes.md
uv run ftnuaa-cli download-video <lesson_id> --views ppt
uv run ftnuaa-cli download-course <tecl_id> --week 13 --no-video --include-resources
```

## 6. 开发与测试

```bash
uv run ruff check .
uv run pytest -v
```

## 许可证

MIT + No Capture License (`MITNC-1.1`) — 见 [LICENSE](LICENSE)。项目许可证适用于本项目代码，不授予第三方课程视频与课件的复制或再分发权；请遵守学校、平台及授课教师的使用要求。
