# ftnuaa_mcp

面向南京航空航天大学“飞天云课堂”（`ft.nuaa.edu.cn`）的严格只读 MCP Server 与 CLI 工具，用于在用户手动登录后查询课程、课次与回放信息，并下载上课视频回放及复习资料（字幕/逐字稿、AI 课程概要、AI PPT 截图与 OCR 索引、课程附件列表）。

## 凭据说明与刷新方式

本工具不自动执行 CAS 登录，也不会绕过任何反机器人校验；只从本地文件或环境变量读取用户手动导出的凭据（**严禁提交或粘贴到聊天记录中**）。

支持以下任一凭据来源（优先级从高到低）：
1. `FTNUAA_JWT_TOKEN` 环境变量或本工程下的 `auth.json`（含 `jwt_token` 字段，若未过期则直接使用）
2. `FTNUAA_COOKIE` 环境变量或本工程下的 `cookie.json` / `cookies.json` / `cookies.txt`（自动调用 `/oauth2/token` 换取 `jwt-token`，并监听文件修改时间自动热加载）

### 刷新 `cookie.json`（推荐）
1. 在浏览器正常登录飞天云课堂。
2. 打开 `http://ft.nuaa.edu.cn/jy-application-resourcemanage/authority/me`，确认页面返回包含你姓名/学号的 JSON。
3. 在该页面使用 Cookie 插件（如 Cookie-Editor 或 Get cookies.txt LOCALLY）导出并覆盖本工程下的 `cookie.json`（必须包含挂在 `/jy-application-resourcemanage/` 路径下的 `jy-application-resourcemanage` Cookie）。

### 刷新 `auth.json`（备选）
在飞天云课堂首页（`http://ft.nuaa.edu.cn/jy-application-resourcemanage-ui/#/home`）按 `F12` 打开 Console 运行：
```js
copy(JSON.stringify({
  jwt_token: Object.entries(sessionStorage).find(([k]) => k.includes('JWT_TOKEN'))?.[1] || Object.entries(localStorage).find(([k]) => k.includes('JWT_TOKEN'))?.[1] || '',
  refresh_token: Object.entries(localStorage).find(([k]) => k.includes('REFRESH_TOKEN'))?.[1] || Object.entries(sessionStorage).find(([k]) => k.includes('REFRESH_TOKEN'))?.[1] || ''
}, null, 2))
```
将剪贴板内容保存为本工程下的 `auth.json`。

## 安装

```bash
uv sync --extra dev
```

需要音频提取（`audio_only=true`）或 HLS `.m3u8` 转封装时，需本机已安装 `ffmpeg`。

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

## MCP 配置示例（`mcp_config.json`）

推荐使用项目虚拟环境直接启动（与常规本地 stdio MCP 配置一致）：

```json
{
  "mcpServers": {
    "ftnuaa_mcp": {
      "command": "<ABS_PATH_TO_FTNUAA_MCP>/.venv/bin/python",
      "args": ["-m", "ftnuaa_mcp.server"]
    }
  }
}
```

也可以通过 `uv` 启动：

```json
{
  "mcpServers": {
    "ftnuaa_mcp": {
      "command": "uv",
      "args": [
        "--directory",
        "<ABS_PATH_TO_FTNUAA_MCP>",
        "run",
        "ftnuaa-mcp"
      ]
    }
  }
}
```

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
uv run ftnuaa-cli health --online
uv run ftnuaa-cli terms
uv run ftnuaa-cli courses
uv run ftnuaa-cli lessons <tecl_id>
uv run ftnuaa-cli detail <lesson_id>
uv run ftnuaa-cli download-materials <lesson_id> --output-dir ./downloads
uv run ftnuaa-cli download-video <lesson_id> --views ppt
uv run ftnuaa-cli download-course <tecl_id> --week 13 --no-video
```
