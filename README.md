# vtrans

把 YouTube 上的英文视频，变成 B 站上的**中英双轨字幕**稿件——下载、翻译、投稿、挂字幕，一条命令跑完。

```bash
vtrans run "https://www.youtube.com/watch?v=xxxxxxxxxxx"
```

下载、翻字幕、写标题简介、投 B 站，这套流程手工做要一两个小时；现在挂机等它跑完就行。

---

## 它解决什么问题

搬运外语视频到 B 站，麻烦的不只是翻译：

- **硬字幕会毁掉画质**。烧字幕要重编码，二次压缩后码率掉一大截，B 站的二次压缩更狠。所以字幕应该作为**独立字幕轨**上传，而不是烧进画面。
- **B 站的字幕接口是异步的**。稿件没通过审核之前推字幕会失败；推送成功后平台侧还要再审一遍。人工盯这个流程，等于把自己变成轮询程序。
- **YouTube 自动字幕不是正常句子**。滚动字幕每条都是"该行到目前为止的全文"，直接按条翻译会得到大量重复和半句残片。
- **翻译腔和术语错译**。`beta`、`bolt`、`red point` 这类词，通用提示词要么保留英文要么直译成外行话。

这个项目把上面四件事分别对应到四个模块，串成带状态机的流水线。

## 流水线

```mermaid
flowchart LR
    A[YouTube 地址] --> B[yt-dlp<br/>下载 1080p + json3]
    B --> C[字幕规整<br/>去重 · 合并 · 切分]
    C --> D[LLM 翻译<br/>领域档案驱动]
    D --> E[ffprobe 校验<br/>biliup 投稿]
    E --> F{稿件审核}
    F -- 通过 --> G[推 zh + en 双字幕轨]
    F -- 未通过 --> F
    G --> H[完成]
```

每个阶段的产物落盘、状态写进 SQLite。中断后重跑会从断点继续，不会重下几百 MB 视频、也不会重复投稿。

## 特性

| 特性 | 说明 |
|---|---|
| 字幕轨而非硬字幕 | 视频原样直传，不重编码；中英两条字幕轨一次绑定 |
| 断点续跑 | 7 阶段状态机 + 产物检查；失败后 `retry` 会回退到最早缺失的阶段，不重下视频 |
| 滚动字幕还原 | 按"缓冲区累积"还原 YouTube 滚动字幕，消除重复片段 |
| 跨 cue 连读 | 提示词要求把相邻条目拼成完整句子后再译，允许在条目间重新分配译文 |
| 领域档案 | 术语表、ASR 修正、风格规则、分区标签抽成 JSON，换领域只改配置 |
| 英文残留兜底 | 译完扫描未授权的英文词，只重译命中的那几条 |
| 全自动闭环 | 投稿后同一进程内轮询审核、推字幕，推完即退出 |

## 前置依赖

| 依赖 | 用途 | 安装 |
|---|---|---|
| Python ≥ 3.11 | 运行时 | — |
| [yt-dlp](https://github.com/yt-dlp/yt-dlp) | 下载视频与字幕 | `brew install yt-dlp` / `pipx install yt-dlp` |
| [biliup](https://github.com/biliup/biliup) | 投稿 | 见下方说明 |
| ffmpeg / ffprobe | 合并音视频、抽封面、校验 | `brew install ffmpeg` |
| LLM API | 翻译，需 OpenAI 兼容接口 | 任选服务商 |

**biliup 版本注意**：旧仓库 `biliup-rs` 已归档，本项目用 `biliup/biliup`。但从 v1.3.6 起官方不再提供 macOS x86_64 预编译包，**Intel Mac 需要 v1.3.5 或自行编译**；Apple Silicon 与 Linux 直接下最新版即可。

这三个外部命令默认从 `PATH` 查找，也可以用 `VTRANS_YTDLP` / `VTRANS_BILIUP` / `VTRANS_FFPROBE` 指定绝对路径。

## 安装

```bash
git clone https://github.com/<your-name>/vtrans.git
cd vtrans
uv sync
```

用 uv 管理环境（`uv.lock` 已锁定依赖）。没有 uv 的话：

```bash
python -m venv .venv && .venv/bin/pip install -e .
```

装成全局命令，之后在任意目录都能调用：

```bash
./tools/install_cli.sh
```

脚本生成 `~/.local/bin/vtrans`，会先 `cd` 回项目根再启动，保证 `.env`、`work/`、`state.db` 始终落在项目里。

## 配置

```bash
cp .env.example .env
```

`.env` 已被 git 忽略，密钥不会进仓库。也可以直接用同名环境变量覆盖（环境变量优先级更高）。

### 翻译模型

任何 OpenAI 兼容接口都能用：

```ini
VTRANS_LLM_BASE=https://api.deepseek.com/v1
VTRANS_LLM_KEY=sk-xxxxxxxx
VTRANS_LLM_MODEL=deepseek-chat
```

若模型是 reasoning 类型（思考链与正文共享输出额度），保持 `VTRANS_LLM_THINKING=disabled`（默认值）。实测开启思考后，`reasoning_tokens` 会吃掉全部 `max_tokens`，正文返回空串。

### B 站登录态

投稿和推字幕都依赖登录态，**只能扫码获得**：

```bash
vtrans login     # 等价于 biliup -u ~/.bilibili/cookies.json login
vtrans check     # 校验是否有效
```

不要试图手工拼 cookie：`biliup` 需要 `token_info.access_token`，这是手机端 OAuth 令牌，浏览器 cookie 里没有。用 Cookie-Editor 导出的数组格式会被 `biliup` 拒绝（`code -400`）。

登录态默认读 `~/.bilibili/cookies.json`，可用 `VTRANS_COOKIE` 与 `VTRANS_BILIUP_COOKIE` 分别指定（字幕接口与 biliup 需要的结构不同，通常用 `biliup login` 的产物即可两边通用）。

## 使用

```bash
# 全流程：下载 → 翻译 → 投稿 → 等审核 → 推字幕
vtrans run "https://www.youtube.com/watch?v=xxxxxxxxxxx"

# 只跑到投稿前，不真的上传
vtrans run "https://www.youtube.com/watch?v=xxxxxxxxxxx" --dry-run

# 查任务列表 / 单个任务的事件流
vtrans status
vtrans log VIDEO_ID

# 也接受裸 video_id（URL 里 v= 后面那 11 位）：断网或代理异常时仍可续跑已下载的任务
vtrans run xxxxxxxxxxx

# 投稿后中断了：接着盯审核并推字幕
vtrans resume VIDEO_ID --wait

# 失败后回退到最早缺失的阶段（不会重下视频）
vtrans retry VIDEO_ID
```

`run` 会阻塞到字幕推送完成才返回，长时间任务建议放后台：

```bash
URL="https://www.youtube.com/watch?v=xxxxxxxxxxx"
nohup vtrans run "$URL" > run.log 2>&1 &
```

想让它投完稿就退出、后续手动 `resume`，设 `VTRANS_AUTO_FOLLOW=0`。

### 任务状态

```
pending → fetched → subtitled → translated → published → done
                                                    ↘ failed
```

`published` 表示已投稿、等审核：审核通过后自动推中英双轨字幕，推完进 `done`。中间任何一步出错就落到 `failed`。

出错会停在 `failed` 并记录原因。`run` 不会自动从 `failed` 继续，先 `vtrans retry VIDEO_ID` 回退到最早缺失的阶段，再跑一次 `run` 即可。

## 产物与目录结构

```
work/<video_id>/
├── <video_id>.mp4          原视频（不重编码）
├── <video_id>.en.json3     YouTube 原始字幕
├── <video_id>.info.json    元数据（标题/频道/简介/时长）
├── en.srt                  规整后的英文字幕（送审校对用）
├── zh.srt                  中文字幕
├── meta.json               下载阶段元数据
├── meta_zh.json            生成的标题、简介、标签
└── cover.jpg               视频首帧封面
state.db                    SQLite：任务状态 + 事件流
```

每支视频的产物在 100MB～500MB 之间。确认不再需要后可删除对应目录，不影响其他任务；但重跑会重新下载。`state.db` 记录了进度，删掉它等于清空所有任务。

## 领域档案

翻译质量的上限不在提示词，而在**领域知识**。这些经验抽成了 `DomainProfile`：

```json
{
  "name": "攀岩训练",
  "cross_cue_hint": "相邻多条拼起来才是一句完整的话……",
  "asr_corrections": { "frankenauer": "Frankenjura" },
  "glossary": { "red point": "红点攀登", "beta": "动作", "bolt": "挂片" },
  "keep_original": ["Ella", "Lattice Training", "8a", "V10"],
  "style_notes": ["不要用中文标点：停顿用空格代替逗号"],
  "title_prefix": "【中英双字幕】",
  "tid": 171
}
```

这些字段的来历（都是从人工精翻对比里总结的）：

1. **`cross_cue_hint`** — YouTube 自动字幕无标点、断在半句。不明确要求"连起来读"，模型会逐条直译出一堆残片。这是影响质量最大的一个字段。
2. **`asr_corrections`** — 专有名词常被 ASR 听错，比如教练名 `Ella` 被识别成 `error`。不纠正，模型会照着错词硬译。
3. **`glossary`** — 术语固定译法；`session`、`onsight`、难度等级这类则进 `keep_original` 保留原文。
4. **`title_style` / `desc_style`** — B 站标题是"重写"不是"翻译"，有 80 字硬限制；简介要写成结构化摘要并附出处。
5. **`tags` / `tid`** — 分区与标签贴合领域，比默认值带来的推荐量高得多。

用自定义档案：

```bash
vtrans run "https://www.youtube.com/watch?v=xxxxxxxxxxx" --profile profiles/my-domain.json
```

内置的攀岩档案见 `profiles/climbing.json`，字段含义写在 `src/vtrans/domain.py` 的模块注释里。

## 实现要点

这部分是和 B 站接口搏斗的记录，同类项目可以直接抄。

### 字幕上传是三步链

`biliup` 的 CLI 虽然暴露了 `subtitle` 字段，但代码里是 `clap(skip)`，**没法用它传字幕**。字幕必须走三组接口：

1. `member.bilibili.com/x/vupre/web/archive/view` 取 `aid` / `cid`
2. `api.bilibili.com/x/upload/web/image?bucket=subtitle` 上传 SRT，拿回 `location`
3. `api.bilibili.com/x/v2/dm/subtitle/draft/preSave` 绑定字幕轨

第 3 步的 `files` 字段传一个数组，**一次调用就能同时绑定中文和英文两条轨**。另外该接口要求 `multipart/form-data`，纯表单会被拒，代码里附加了一个空文件分片来强制走 multipart。

### 审核状态与幂等

- 稿件 `state = -30` 是审核中，`state = 0` 是开放浏览。
- 重复推送同一语言返回 **79001**（"当前语言已上传生效的字幕文件"）——这是幂等成功，不是错误。
- 创作中心接口连续调用会触发 **412 风控**。代码的退路是公开接口 `/x/web-interface/view`，它能给 `aid` / `cid` / `state`，限制宽松得多。
- 查字幕轨要用 `/x/player/v2`，**不要**用 `/x/player/wbi/v2`：没有 WBI 签名时后者 `subtitles` 恒为空数组，会把"已提交待审核"误判成"没生效"。
- 简体中文的语言码是 `zh`，不是 `zh-Hans`（后者不在官方 `subtitle_lan.json` 表里）。

### 视频格式的选择

同分辨率下 yt-dlp 默认把 AV1 排在 H.264 前面（AV1 体积小），但低码率 AV1 在 B 站二次压缩后画质明显更差。本项目强制优先 `avc1`（H.264），其次 `hev1`。

投稿前会用 ffprobe 校验 B 站限制：单文件 ≤ 4GB、时长 ≤ 5 小时、码率 ≤ 60Mbps、GOP ≤ 10s。超限只告警不阻断——重编码的决策留给人。

### 滚动字幕去重

YouTube 自动字幕的每个片段都是"该行至今的完整文本"：

```
welcome → welcome to → welcome to the show → welcome to the show.
```

按条当独立句子处理会得到大量重复。正确做法是累积缓冲区：新片段是缓冲区延伸就追加增量，已被包含就只延长结束时间，完全无关才换行落盘。

### 翻译的容错

- 批量 50 条一次请求，输出被截断时用正则**捞回已完成的条目**，只补译缺失的那几条，而不是整批重来。
- 译完扫描不在白名单里的英文词，命中就只重译那几条——提示词压不住 `literally` 这类残留，程序化兜底更可靠。
- 服务端 5xx / 429 / 连接抖动会按 `Retry-After` 退避重试。

## 已知限制

- **只处理有英文字幕的视频**。人工或自动字幕都没有时直接报错，尚未接入 Whisper 兜底。
- **单 P 视频**。`--no-playlist`，不支持合集批量。
- **不做重编码**。源视频超 B 站限制时只告警，需要自己压一遍。
- **字幕审核结果不跟踪**。推送成功即视为完成：平台侧字幕还要再审一轮，且各 CDN 节点生效时间不一致，守着查既不可靠又拖进程。
- **翻译质量依赖模型**。领域档案能显著改善，但仍建议发布前过一遍 `zh.srt`。

## 使用须知

本项目只自动化"技术流程"，**不改变版权归属**。

- 转载他人视频需获得授权，或在平台允许的范围内使用；投稿时应选择"转载"并注明原作者与出处（代码默认 `copyright=2` 即转载）。
- 请遵守 YouTube 服务条款与 B 站社区规则。
- 因使用本项目产生的版权纠纷、账号处罚等后果由使用者自行承担。

## License

[MIT](LICENSE)
