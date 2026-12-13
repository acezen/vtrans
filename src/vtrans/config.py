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
    llm_base: str = field(default_factory=lambda: _env("VTRANS_LLM_BASE", ""))
    llm_key: str = field(default_factory=lambda: _env("VTRANS_LLM_KEY", ""))
    llm_model: str = field(default_factory=lambda: _env("VTRANS_LLM_MODEL", ""))

    # 每批 cue 数。批量越大请求数越少，但单次输出也更长、更易被截断。
    # 50 条 ≈ 2400 输出 token，在主流模型的输出上限内还有充足余量。
    batch_size: int = field(default_factory=lambda: int(_env("VTRANS_BATCH_SIZE", "50")))
    context_size: int = 3

    # 思考链开关。reasoning 模型的 reasoning_tokens 与正文共享 max_tokens，
    # 开着时很容易把额度全烧在思考上、正文返回空（实测同一请求 39 思考 token / 0 正文）。
    # 字幕翻译不需要推理，默认关闭。服务商不支持该参数时设为空字符串即可。
    llm_thinking: str = field(
        default_factory=lambda: _env("VTRANS_LLM_THINKING", "disabled")
    )

    # 单请求输出上限。仍要显式设置：不设时服务端按上下文窗口估算预期输出，
    # 估算值可能顶到账户配额而直接报错。给足余量，避免输出被截断后反复补译。
    llm_max_output_tokens: int = field(
        default_factory=lambda: int(_env("VTRANS_MAX_OUTPUT_TOKENS", "8000"))
    )

    # 服务端临时故障时的重试次数（429/5xx/连接抖动）。
    llm_max_retries: int = field(
        default_factory=lambda: int(_env("VTRANS_LLM_RETRIES", "4"))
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
    llm_concurrency: int = field(
        default_factory=lambda: int(_env("VTRANS_LLM_CONCURRENCY", "2"))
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
