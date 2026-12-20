# vtrans

把 YouTube 英文视频变成 B 站的**中英双轨字幕**稿件：下载、翻译、投稿、挂字幕，一条命令跑完。

```bash
vtrans run "https://www.youtube.com/watch?v=xxxxxxxxxxx"

# 一次传多个，并行跑
vtrans run URL1 URL2 URL3

# 播放列表：合成一个多 P 稿件
vtrans run "https://youtube.com/playlist?list=XXXX" --multi-part
```

## 流程

`下载 → 规整字幕 → LLM 翻译 → 投稿 → 等审核 → 推 zh+en 双轨`，状态机 `pending → fetched → subtitled → translated → published → done`，出错落 `failed`。每阶段产物落盘、进度存 SQLite，中断后重跑不重复下载、不重复投稿。

## 特性

- **字幕轨而非硬字幕**：视频原样直传不重编码，中英两条轨一次绑定
- **断点续跑**：失败后 `retry` 回退到最早缺失阶段，不重下视频
- **跨 cue 连读**：要求拼接相邻条目再译，允许在条目间重分配译文
- **滚动字幕还原**：缓冲区累积，消除自动字幕的重复片段
- **领域档案**：术语、ASR 修正、风格、分区抽成 JSON
- **全自动闭环**：投稿后同进程轮询审核并推字幕，推完即退出
- **多视频并行**：一次传多个地址各跑一条流水线，单个失败不影响其它
- **播放列表 → 多 P 稿件**：`--multi-part` 把整列表投成一个稿件，分 P 标题自动带序号

## 依赖

`yt-dlp`（下载）、[biliup](https://github.com/biliup/biliup)（投稿）、`ffmpeg`/`ffprobe`（合并与校验）、任意 OpenAI 兼容 LLM。Python ≥ 3.11。

三者从 `PATH` 查找，可用 `VTRANS_YTDLP` / `VTRANS_BILIUP` / `VTRANS_FFPROBE` 覆盖。**Intel Mac 需 biliup v1.3.5**（v1.3.6 起不再提供 macOS x86_64 包）。

## 安装

```bash
git clone https://github.com/acezen/vtrans.git
cd vtrans && uv sync
./install_cli.sh           # 生成 ~/.local/bin/vtrans，任意目录可调用
```

## 配置

```bash
cp .env.example .env       # 填 LLM 的 base/key/model
vtrans login               # 扫码登录，登录态存 ~/.bilibili/cookies.json
vtrans check               # 校验登录态
```

登录态只能扫码获得：`biliup` 需要 `token_info.access_token`（手机端 OAuth 令牌），浏览器 cookie 里没有。

## 本地模型翻译（可选）

默认走云端 OpenAI 兼容 API，行为不变。需要离线/本地模型时显式启用本地模式：

```bash
# 方式一：环境变量或 .env
VTRANS_LLM_PROVIDER=local
VTRANS_LLM_BASE=http://127.0.0.1:8080/v1
VTRANS_LLM_MODEL=local-model
VTRANS_LLM_KEY=

# 方式二：命令行临时指定（仍读取 VTRANS_LLM_BASE / VTRANS_LLM_MODEL）
vtrans run URL --llm local          # 或 --local-llm
vtrans resume --llm local

# 也可用命令行覆盖地址和模型名
vtrans run URL --llm local --llm-base http://127.0.0.1:11434/v1 --llm-model qwen2.5:14b
```

本地模式**不需要 API Key**（`VTRANS_LLM_KEY` 留空即可；服务要求非空鉴权时会发送占位
`Bearer local`）。`VTRANS_LLM_BASE` 留空时默认 `http://127.0.0.1:8080/v1`（llama-server
默认端口），`VTRANS_LLM_MODEL` 必须填写。

常见本地服务：

| 服务 | `VTRANS_LLM_BASE` | 模型名 / 启动示例 |
|---|---|---|
| llama.cpp `llama-server` | `http://127.0.0.1:8080/v1` | `llama-server -m /path/to/model.gguf --port 8080`；模型名任意非空（如 `local-model`） |
| Ollama | `http://127.0.0.1:11434/v1` | `ollama serve && ollama pull qwen2.5:14b`；模型名填 `qwen2.5:14b` |
| LM Studio | `http://127.0.0.1:1234/v1` | 启动本地服务器后填界面上显示的模型名 |
| vLLM | `http://127.0.0.1:8000/v1` | 模型名填 `--served-model-name` 指定的名字 |

本地模式会适配本地服务的常见差异：

- 不发送云厂商扩展参数 `thinking`；
- `response_format` 由 `VTRANS_LLM_RESPONSE_FORMAT` 控制：`auto`（默认，云端发送、本地不发送）、
  `json`（总是发送）、`none`（从不发送）；即使发送后服务端返回 400/422 明确拒绝，
  也会自动去掉该参数并重试一次，后续批次不再发送；
- 默认参数更适合本地模型：`batch_size=20`、`max_output_tokens=2048`、
  `llm_concurrency=1`、`llm_retries=3`、`llm_timeout=600s`、`connect_timeout=15s`，
  均可用 `VTRANS_BATCH_SIZE` / `VTRANS_MAX_OUTPUT_TOKENS` / `VTRANS_LLM_CONCURRENCY` /
  `VTRANS_LLM_RETRIES` / `VTRANS_LLM_TIMEOUT` / `VTRANS_LLM_CONNECT_TIMEOUT` 覆盖；
- 上下文或输出超限时仍沿用 `BatchOverflow` 自动二分重试；
- 连接失败时会明确提示检查本地服务是否启动、`VTRANS_LLM_BASE` 地址和
  `VTRANS_LLM_MODEL` 模型名。

## 命令

| 命令 | 作用 |
|---|---|
| `vtrans run URL...` | 全流程，可传多个并行；也接受裸 video_id 与播放列表；`--dry-run` 不真投稿，`--profile` 指定档案，`-j N` 指定并发，`--multi-part` 合成多 P 稿件，`--allow-partial` 允许部分分 P 先投，`--llm local`/`--local-llm` 使用本地模型 |
| `vtrans status` / `log ID` | 任务列表 / 单个任务的事件流 |
| `vtrans resume [ID...] --wait` | 投稿后中断：接着盯审核并推字幕；多个 ID 并行，集合按分 P 逐个推；同样支持 `--llm local` |
| `vtrans retry ID` | 失败后回退到最早缺失阶段；传播放列表 ID 则只重置失败的分 P |

`run` 阻塞到字幕推送完成，长任务建议 `nohup ... &`；设 `VTRANS_AUTO_FOLLOW=0` 则在投稿后退出。

## 并行

多个地址会各起一个线程跑自己的流水线，下载互不排队；但下游有两种共享资源，
默认都收着用：

| 变量 | 默认 | 说明 |
|---|---|---|
| `VTRANS_JOBS` | 3 | 同时跑几个视频，`-j/--jobs` 可临时覆盖 |
| `VTRANS_LLM_CONCURRENCY` | 2 | LLM 并发上限，再高会一直在 429 退避里空转 |
| `VTRANS_PLATFORM_CONCURRENCY` | 1 | B 站接口并发，投稿/查审核/推字幕共用登录态，连发几次就吃 412 |

同一地址传两次只跑一遍；某条失败时状态表记 `failed`，其余继续，最后按输入顺序
打一张汇总表，有失败则退出码非 0。

## 播放列表与多 P

传 `list=` 地址时有两种行为：

```bash
# 默认：展开后每集单独投稿，各是一个稿件
vtrans run "https://youtube.com/playlist?list=XXXX"

# 合成一个多 P 稿件
vtrans run "https://youtube.com/playlist?list=XXXX" --multi-part
```

多 P 模式下**整个播放列表是一个任务**，任务 ID 就是播放列表 ID（`PLoxfqGRSN_...`），
不是 16 个 video_id —— `vtrans status` 里只占一行：

```
播放列表任务（多 P）：
  PLoxfqGRSN_tFiHzQ7j7hCzBr035OAf1l7  preparing  10/16  Shoulder Training & Rehab for Climbers
```

状态机中间有一道硬闸门：

```
pending → preparing → ready → published → done
              ↑ 全部就绪才过这道门
```

- **preparing**：各分 P 并行下载/翻译，失败只影响那一集，集合停在这里
- **ready**：全部译完，才允许投稿 —— 这就是「等所有文件 ready 再一次性投放」
- **published → done**：一次 `biliup upload` 带全部文件，审核后逐 P 推字幕

闸门是必需的：多 P 投稿只有「一次请求带全部文件」这一种语义，中途投了就没法
补（`append` 是另一个稿件）。所以宁可等齐。

任一分 P 没准备好时不投稿，打印已暂停并提示重跑同一命令 —— 已完成的分 P
不会重下、不会重译。确实想先投一部分时加 `--allow-partial`。

分 P 标题由上传文件名决定 —— biliup 的 `Video.title` 不传值，B 站按文件名回填。
所以投稿前会在 `work/<collection_id>/parts/` 下建一批名字正确的**符号链接**
（十几集几百 MB，复制太浪费），名字形如 `P1 肩部热身这样做.mp4`。

部分失败不会拖住整组：能投的先投进稿件，失败的在汇总表里单列，修好后可用
`biliup append --vid <BV号> <文件>` 追加。

## 领域档案

翻译质量靠领域知识而非通用提示词。`profiles/climbing.json` 是攀岩示例：

```json
{
  "cross_cue_hint": "相邻多条拼起来才是完整句子……",
  "asr_corrections": { "frankenauer": "Frankenjura" },
  "glossary": { "red point": "红点攀登", "bolt": "挂片" },
  "keep_original": ["Ella", "8a", "V10"],
  "style_notes": ["不用中文标点，停顿用空格"],
  "tid": 171
}
```

换领域用 `--profile profiles/my.json`；字段含义见 `src/vtrans/domain.py` 模块注释。

## 踩过的坑

| 问题 | 处理 |
|---|---|
| biliup CLI 不能传字幕（`clap(skip)`） | 三步链：`archive/view` 取 aid/cid → `upload/web/image?bucket=subtitle` → `preSave` 绑定 |
| `preSave` 要求 multipart | 附加空文件分片；`files` 传数组可一次绑中英双轨 |
| 重复推送返回 79001 | 视为幂等成功 |
| 创作中心接口 412 风控 | 退回公开接口 `/x/web-interface/view` |
| `/x/player/wbi/v2` 字幕恒为空 | 改用 `/x/player/v2` |
| yt-dlp 默认优先 AV1 | 强制 `avc1` 优先，低码率 AV1 二次压缩更糊 |
| `--sub-langs en.*` 会连 `en-fr` 一起下 | 它是正则不是通配；改显式列表 `en,en-orig,en-US,en-GB`，且丢轨不再整单失败 |
| 输出被 max_tokens 截断 | 捞回已完成条目，只补译缺失的 |
| 字幕 429 连视频一起丢 | 视频与字幕分两步下载，字幕失败只丢字幕；字幕串行 + 间隔，语言逐个试（en → en-orig），多轮退避 |
| `en` 轨间歇 429 而 `en-orig` 正常 | 两者是同一份英文；按候选列表逐个请求，拿到即停，不一次请求 4 条轨 |
| 多 P 上传撞 601「上传视频过快」 | 账号级限流，与文件大小无关；降低 `--limit` 并多轮退避，仍不行只能等冷却 |
| reasoning 模型正文为空 | `thinking: disabled` |
| 本地服务不认识 `thinking` / `response_format` | 本地模式不发 `thinking`；`response_format` 默认不发，服务端拒绝时自动去掉重试 |
| 本地模型连接失败 | 报错给出当前地址与模型名，并提示检查服务是否启动、端口与模型名是否匹配 |

## 已知限制

只支持有英文字幕的视频；单 P；不重编码（超 4GB / 5 小时 / 60Mbps 只告警）；不跟踪字幕审核结果，推送成功即完成。

## 使用须知

只自动化技术流程，不改变版权归属。转载需授权，投稿应选「转载」并注明出处（默认 `copyright=2`）。因使用本项目产生的纠纷由使用者承担。

## 开发

```bash
.venv/bin/python -m unittest discover -s tests -v   # 并行编排与多 P 的桩测，不碰网络
```

## License

[MIT](LICENSE)
