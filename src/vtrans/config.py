"""运行期配置：路径、外部命令、环境变量。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# B 站投稿限制（官方文档值）
MAX_FILE_BYTES = 4 * 1024**3
MAX_DURATION_SECONDS = 5 * 3600
MAX_BITRATE_BPS = 60 * 1000 * 1000
MAX_GOP_SECONDS = 10

# B 站字幕语言代码，取自 https://i0.hdslb.com/bfs/subtitle/subtitle_lan.json
# 注意：简体中文是 "zh"，不是 "zh-Hans"（后者不在官方表内）
LAN_ZH = "zh"
LAN_EN = "en"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
REFERER = "https://www.bilibili.com"

# 本地 OpenAI 兼容服务的默认地址（llama-server 默认端口 8080）。
# Ollama 默认 http://127.0.0.1:11434/v1，LM Studio 默认 http://127.0.0.1:1234/v1，
# vLLM 默认 http://127.0.0.1:8000/v1，都可通过 VTRANS_LLM_BASE 覆盖。
DEFAULT_LOCAL_LLM_BASE = "http://127.0.0.1:8080/v1"


def _env_path(name: str, default: Path) -> Path:
    raw = os.environ.get(name)
    return Path(raw).expanduser() if raw else default


def _env_cookies() -> Path | None:
    """可选的 YouTube cookies.txt。没设或文件不存在时返回 None。"""
    raw = os.environ.get("VTRANS_YT_COOKIES")
    if not raw:
        return None
    path = Path(raw).expanduser()
    return path if path.is_file() else None


def _load_dotenv(path: Path) -> None:
    """把 .env 里的键值载入 os.environ。

    不引入 python-dotenv 依赖：格式简单（KEY=VALUE，支持 # 注释和引号），
    自己解析足够。只在环境变量未设置时写入，**环境变量优先级更高**。
    """
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


# 模块导入时就加载，确保 Config 实例化前环境变量已就绪。
# 依次尝试当前目录、用户主目录下的 .env，先找到的生效。
for _candidate in (Path.cwd() / ".env", Path.home() / ".vtrans.env"):
    if _candidate.is_file():
        _load_dotenv(_candidate)
        break


def _env(name: str, default: str = "") -> str:
    """读取配置值：环境变量（含 .env 载入的）优先，其次默认值。"""
    return os.environ.get(name, default)


def _env_opt(name: str) -> str | None:
    """读取可选数值型配置：未设置或空字符串时返回 None，交给默认值逻辑。"""
    raw = os.environ.get(name)
    return raw if raw not in (None, "") else None


def _env_int_opt(name: str) -> int | None:
    raw = _env_opt(name)
    return int(raw) if raw is not None else None


def _env_float_opt(name: str) -> float | None:
    raw = _env_opt(name)
    return float(raw) if raw is not None else None


@dataclass
class Config:
    """所有可调参数集中在此，便于 CLI 覆盖。"""

    # 目录
    home: Path = field(default_factory=lambda: _env_path("VTRANS_HOME", Path.cwd()))
    work_dir: Path = field(init=False)
    db_path: Path = field(init=False)

    # B 站登录态有两套格式，**不能混用**：
    # - cookie_path：给字幕接口用（bili.py），接受 Cookie-Editor 数组 / 扁平字典 /
    #   biliup 的 LoginInfo 结构，只依赖 cookie 里的 bili_jct 作 csrf。
    # - biliup_cookie_path：给 biliup CLI 用，必须是它自己的 LoginInfo 结构
    #   {cookie_info:{cookies:[...]}, sso:[], platform, token_info:{access_token,...}}。
    #   且 token_info.access_token 是手机端 OAuth 令牌，浏览器 cookie 里没有，
    #   只能靠 `biliup login` 扫码获得——手工构造会让 biliup 校验失败（code -400）。
    #
    # 默认都指向 ~/.bilibili/cookies.json：`biliup login` 产出的就是这个结构，
    # 它同时满足两边的需求（已实测：biliup list 正常、字幕接口链无 412）。
    # 若你把两种格式分开存放，用 VTRANS_COOKIE / VTRANS_BILIUP_COOKIE 分别指定。
    cookie_path: Path = field(
        default_factory=lambda: _env_path("VTRANS_COOKIE", Path.home() / ".bilibili" / "cookies.json")
    )
    biliup_cookie_path: Path = field(
        default_factory=lambda: _env_path(
            "VTRANS_BILIUP_COOKIE", Path.home() / ".bilibili" / "cookies.json"
        )
    )

    # 外部命令
    # biliup 用 biliup/biliup（biliup-rs 已归档）。
    # 注意：v1.3.6 起官方不再提供 macOS x86_64 预编译包，Intel Mac 需用 v1.3.5 或自行编译。
    yt_dlp: str = field(default_factory=lambda: os.environ.get("VTRANS_YTDLP", "yt-dlp"))
    biliup: str = field(default_factory=lambda: os.environ.get("VTRANS_BILIUP", "biliup"))
    ffprobe: str = field(default_factory=lambda: os.environ.get("VTRANS_FFPROBE", "ffprobe"))

    # 下载参数
    max_height: int = 1080

    # 翻译（OpenAI 兼容接口）
    # 密钥只从环境变量或 .env 读取，**不要硬编码进源码**。
    # provider=cloud（默认）走云端 API；provider=local 走本地 OpenAI 兼容服务
    # （llama-server / Ollama / LM Studio / vLLM 等），本地模式不要求 API Key。
    llm_provider: str = field(default_factory=lambda: _env("VTRANS_LLM_PROVIDER", "cloud"))
    llm_base: str = field(default_factory=lambda: _env("VTRANS_LLM_BASE", ""))
    llm_key: str = field(default_factory=lambda: _env("VTRANS_LLM_KEY", ""))
    llm_model: str = field(default_factory=lambda: _env("VTRANS_LLM_MODEL", ""))

    # 每批 cue 数。批量越大请求数越少，但单次输出也更长、更易被截断。
    # 云端默认 50 条 ≈ 2400 输出 token，在主流模型的输出上限内还有充足余量；
    # 本地模型上下文/输出更小，默认降到 20 条，可用 VTRANS_BATCH_SIZE 覆盖。
    batch_size: int | None = field(
        default_factory=lambda: _env_int_opt("VTRANS_BATCH_SIZE")
    )
    context_size: int = 3

    # 思考链开关。reasoning 模型的 reasoning_tokens 与正文共享 max_tokens，
    # 开着时很容易把额度全烧在思考上、正文返回空（实测同一请求 39 思考 token / 0 正文）。
    # 字幕翻译不需要推理，默认关闭。服务商不支持该参数时设为空字符串即可。
    llm_thinking: str = field(
        default_factory=lambda: _env("VTRANS_LLM_THINKING", "disabled")
    )

    # 单请求输出上限。仍要显式设置：不设时服务端按上下文窗口估算预期输出，
    # 估算值可能顶到账户配额而直接报错。给足余量，避免输出被截断后反复补译。
    # 云端默认 8000；本地模型默认 2048，可用 VTRANS_MAX_OUTPUT_TOKENS 覆盖。
    llm_max_output_tokens: int | None = field(
        default_factory=lambda: _env_int_opt("VTRANS_MAX_OUTPUT_TOKENS")
    )

    # 服务端临时故障时的重试次数（429/5xx/连接抖动）。
    # 云端默认 4 次，本地默认 3 次。
    llm_max_retries: int | None = field(
        default_factory=lambda: _env_int_opt("VTRANS_LLM_RETRIES")
    )

    # 单请求超时（秒）与连接超时。本地模型生成更慢，默认放宽到 600s；
    # 云端保持 120s。两者都可用 VTRANS_LLM_TIMEOUT / VTRANS_LLM_CONNECT_TIMEOUT 覆盖。
    llm_timeout: float | None = field(
        default_factory=lambda: _env_float_opt("VTRANS_LLM_TIMEOUT")
    )
    llm_connect_timeout: float | None = field(
        default_factory=lambda: _env_float_opt("VTRANS_LLM_CONNECT_TIMEOUT")
    )

    # response_format 策略：
    # - auto：云端发送 json_object；本地默认不发送（部分本地服务不支持）
    # - json：总是发送
    # - none：从不发送
    # 即使发送了，服务端明确拒绝 response_format 时 Translator 也会自动去掉并重试一次。
    llm_response_format: str = field(
        default_factory=lambda: _env("VTRANS_LLM_RESPONSE_FORMAT", "auto")
    )

    # 投稿参数
    tid: int = 171
    copyright: int = 2  # 1=自制 2=转载
    tags: str = "搬运,翻译"

    # 投稿后是否在同一个进程里继续盯审核、推字幕、等字幕生效。
    # 关掉则 run() 到投稿为止，之后靠 `vtrans resume` 手动推进。
    auto_follow: bool = field(
        default_factory=lambda: _env("VTRANS_AUTO_FOLLOW", "1") not in ("0", "false", "no")
    )
    review_poll_seconds: int = field(
        default_factory=lambda: int(_env("VTRANS_REVIEW_POLL", "300"))
    )  # 默认 5 分钟复查一次
    review_timeout_seconds: int = field(
        default_factory=lambda: int(_env("VTRANS_REVIEW_TIMEOUT", "86400"))
    )

    # ---------- 并行 ----------
    # 一次传入多个视频时，同时跑几个。瓶颈在 YouTube 下载与 LLM 限流：
    # 并发太高会被 YouTube 限流（实测字幕轨 429），也会把 LLM 的 TPM 打满。
    parallel_jobs: int = field(default_factory=lambda: int(_env("VTRANS_JOBS", "3")))

    # B 站接口并发上限。投稿、查审核、推字幕共用一套登录态，几秒内连发几次
    # 就会吃 412 风控，默认串行；确认账号额度足够再往上调。
    platform_concurrency: int = field(
        default_factory=lambda: int(_env("VTRANS_PLATFORM_CONCURRENCY", "1"))
    )

    # LLM 并发上限。翻译本身有重试和退避，但并发过高会一直在退避里空转，
    # 反而不如老老实实 2 路。
    # 本地模型通常单请求就占满算力，默认 1 路；可用 VTRANS_LLM_CONCURRENCY 覆盖。
    llm_concurrency: int | None = field(
        default_factory=lambda: _env_int_opt("VTRANS_LLM_CONCURRENCY")
    )

    # YouTube 登录态（Netscape 格式 cookies.txt，可选）。
    # timedtext 对未登录 IP 的配额很低，抓一整个播放列表几乎必然吃 429；
    # 带上登录 cookie 后配额高得多。没有这个文件就按匿名跑。
    yt_cookies: Path | None = field(default_factory=lambda: _env_cookies())

    def yt_cookie_args(self) -> list[str]:
        """给 yt-dlp 的 cookie 参数；没配置或文件不存在时为空。"""
        if self.yt_cookies and self.yt_cookies.is_file():
            return ["--cookies", str(self.yt_cookies)]
        return []

    # biliup 上传并发（`--limit`，单文件分片并发）。多 P 一次性上传十几个
    # 分片时，B 站会对整个账号限流（code 601「上传视频过快」）。
    # 降到 2 能显著减少触发概率，代价是慢一些。
    upload_limit: int = field(
        default_factory=lambda: int(_env("VTRANS_UPLOAD_LIMIT", "2"))
    )

    # 逐个 append 分 P 之间的间隔（秒）。每次 append 都是一次完整的稿件编辑，
    # 连着发太快仍可能触发风控。
    part_upload_interval: float = field(
        default_factory=lambda: float(_env("VTRANS_PART_INTERVAL", "3"))
    )

    # YouTube 字幕并发与间隔。timedtext 比视频下载敏感得多：实测 3 路并发抓
    # 16 集的字幕，一半直接 429。默认串行 + 每两次请求间隔 2 秒。
    subtitle_concurrency: int = field(
        default_factory=lambda: int(_env("VTRANS_SUBTITLE_CONCURRENCY", "1"))
    )
    subtitle_interval: float = field(
        default_factory=lambda: float(_env("VTRANS_SUBTITLE_INTERVAL", "2"))
    )

    def __post_init__(self) -> None:
        self.home = self.home.resolve()
        self.work_dir = self.home / "work"
        self.db_path = self.home / "state.db"

        self.llm_provider = (self.llm_provider or "cloud").strip().lower()
        if self.llm_provider not in ("cloud", "local"):
            raise ValueError(
                f"不支持的 VTRANS_LLM_PROVIDER：{self.llm_provider!r}"
                "（只支持 cloud 或 local）"
            )
        self.llm_response_format = (
            self.llm_response_format or "auto"
        ).strip().lower()
        if self.llm_response_format not in ("auto", "json", "none"):
            raise ValueError(
                f"不支持的 VTRANS_LLM_RESPONSE_FORMAT：{self.llm_response_format!r}"
                "（只支持 auto、json 或 none）"
            )

        # 本地模式允许不写 base，默认指向 llama-server；模型名必须显式指定。
        if self.is_local and not self.llm_base:
            self.llm_base = DEFAULT_LOCAL_LLM_BASE

        # provider 相关默认值：环境变量/构造参数显式给了就用显式的。
        if self.batch_size is None:
            self.batch_size = 20 if self.is_local else 50
        if self.llm_max_output_tokens is None:
            self.llm_max_output_tokens = 2048 if self.is_local else 8000
        if self.llm_max_retries is None:
            self.llm_max_retries = 3 if self.is_local else 4
        if self.llm_concurrency is None:
            self.llm_concurrency = 1 if self.is_local else 2
        if self.llm_timeout is None:
            self.llm_timeout = 600.0 if self.is_local else 120.0
        if self.llm_connect_timeout is None:
            self.llm_connect_timeout = 15.0

    @property
    def is_local(self) -> bool:
        return self.llm_provider == "local"

    def should_send_response_format(self) -> bool:
        """是否在请求里携带 response_format=json_object。"""
        if self.llm_response_format == "json":
            return True
        if self.llm_response_format == "none":
            return False
        return not self.is_local

    def ensure_dirs(self) -> None:
        self.work_dir.mkdir(parents=True, exist_ok=True)

    def job_dir(self, video_id: str) -> Path:
        path = self.work_dir / video_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def apply_gates(self) -> None:
        """按配置设置 B 站与 LLM 的并发闸门，必须在启动工作线程前调用。"""
        from . import gate

        gate.configure(
            platform=self.platform_concurrency,
            llm=self.llm_concurrency,
            subtitles=self.subtitle_concurrency,
            subtitle_interval=self.subtitle_interval,
        )

    def require_llm(self) -> None:
        if self.is_local:
            missing = [
                name
                for name, value in (
                    ("VTRANS_LLM_BASE", self.llm_base),
                    ("VTRANS_LLM_MODEL", self.llm_model),
                )
                if not value
            ]
            if missing:
                raise RuntimeError(
                    f"缺少本地模型配置：{', '.join(missing)}\n"
                    "本地模式（VTRANS_LLM_PROVIDER=local）不需要云端 API Key，"
                    "但需要本地 OpenAI 兼容服务地址和模型名。\n"
                    "请在 .env 或环境变量中配置，例如：\n"
                    "  VTRANS_LLM_PROVIDER=local\n"
                    f"  VTRANS_LLM_BASE={DEFAULT_LOCAL_LLM_BASE}  "
                    "# llama-server 默认；Ollama 用 http://127.0.0.1:11434/v1\n"
                    "  VTRANS_LLM_MODEL=qwen2.5:14b  "
                    "# Ollama 模型名，或 llama-server 加载的模型名\n"
                    "  VTRANS_LLM_KEY=  # 可留空\n"
                    "也可以用 `vtrans run <url> --llm local` 临时启用本地模式。"
                )
            return

        missing = [
            name
            for name, value in (
                ("VTRANS_LLM_BASE", self.llm_base),
                ("VTRANS_LLM_KEY", self.llm_key),
                ("VTRANS_LLM_MODEL", self.llm_model),
            )
            if not value
        ]
        if missing:
            raise RuntimeError(
                f"缺少翻译模型配置：{', '.join(missing)}\n"
                f"请在项目根目录创建 .env 文件（可参考 .env.example），"
                f"或直接设置同名环境变量。"
            )
