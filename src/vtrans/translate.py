"""字幕翻译：LLM 分批翻译，只替换文本，时间轴完全不动。

核心约束：输入 N 条，输出必须正好 N 条，且顺序一致。
行数对不上说明模型漏译或多译，必须重试，否则字幕会整体错位。

翻译质量的关键不在模型，而在提示词里给了多少领域上下文。
详见 `domain.py` —— 跨 cue 连读、ASR 误识别修正、术语表都是从实跑踩出来的。
"""

from __future__ import annotations

import json
import re
import time

import httpx

from .config import Config
from .domain import DomainProfile
from .subtitle import Cue, wrap_zh

# 这些状态码值得重试：限流、网关、服务端临时故障
RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504, 529})

SYSTEM_PROMPT = """你是专业的字幕翻译，负责把英文字幕翻译成简体中文。

# 硬性约束（违反会导致字幕错位，必须严格遵守）
1. 输入是 JSON 数组，每个元素有 id 和 text。
2. 输出必须是 JSON 数组，元素数量和顺序与输入**完全一致**，id 保持不变。
3. 每条都必须有非空译文，即使原文只有语气词也要给出对应中文。
4. 只输出翻译后的 text，不要解释、不要加任何额外内容。
5. 不要把一条拆成两条，也不要把两条合并成一条——条数必须对得上。

# 翻译要求
{domain_context}

输出格式：{{"items":[{{"id":0,"text":"译文"}}, ...]}}"""

USER_TEMPLATE = """视频标题：《{title}》
{context}
需要翻译的条目（共 {count} 条，必须输出正好 {count} 条）：
{payload}"""


class TranslationError(RuntimeError):
    pass


class BatchOverflow(TranslationError):
    """这一批无法在模型限制内完成，应拆小重试。

    三种触发场景，重试同样大小永远不会成功：
    1. 请求超出单请求输出上限（Groq: "Request too large ... reduce max_tokens"）
    2. 输出被 max_tokens 截断，导致 JSON 不完整（"json_validate_failed"）
    3. 上下文长度超限
    """


# 兼容旧名
RequestTooLarge = BatchOverflow


def _needs_split(response: httpx.Response) -> bool:
    """判断该响应是否意味着「批量太大」，应拆小重试。"""
    if response.status_code not in (400, 413, 429):
        return False
    body = response.text.lower()
    return any(
        marker in body
        for marker in (
            "too large",
            "reduce max_tokens",
            "maximum context",
            "context_length",
            # 输出被截断导致 JSON 不完整
            "json_validate_failed",
            "failed to generate json",
        )
    )


def _extract_json(text: str) -> dict:
    """从模型输出里取出 JSON，容忍代码块包裹和前后杂字。"""
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1:
        raise TranslationError(f"模型输出里找不到 JSON：{text[:200]}")
    try:
        return json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        raise TranslationError(f"JSON 解析失败：{exc}") from exc


class Translator:
    def __init__(self, config: Config, profile: DomainProfile | None = None) -> None:
        config.require_llm()
        self.config = config
        self.profile = profile or DomainProfile.default()
        self.client = httpx.Client(
            base_url=config.llm_base.rstrip("/"),
            timeout=httpx.Timeout(120.0, connect=15.0),
            trust_env=False,  # 避免走系统代理
        )

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> Translator:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _chat(self, system: str, user: str, *, temperature: float = 0.2) -> str:
        """调模型。遇到限流（429）或服务端错误时退避重试。

        TPM 额度可能很小（实测 Groq 某模型只有 8000 tokens/分钟），
        连续分批必然撞 429，所以必须在这里扛住，而不是让整条流水线失败。
        """
        last_error: Exception | None = None
        for attempt in range(self.config.llm_max_retries):
            response = self.client.post(
                "/chat/completions",
                headers={"Authorization": f"Bearer {self.config.llm_key}"},
                json={
                    "model": self.config.llm_model,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    "temperature": temperature,
                    "response_format": {"type": "json_object"},
                    # 必须显式设上限：不设时服务端会按上下文窗口估算"预期输出"，
                    # 这个估算值常常超过账户的 OTPM 配额，直接报 Request too large。
                    "max_tokens": self.config.llm_max_output_tokens,
                },
            )
            if _needs_split(response):
                raise BatchOverflow(response.text[:300])
            if response.status_code in RETRYABLE_STATUS:
                last_error = TranslationError(
                    f"HTTP {response.status_code}：{response.text[:200]}"
                )
                if attempt == self.config.llm_max_retries - 1:
                    break
                self._backoff(response, attempt)
                continue
            if response.status_code != 200:
                # 带上响应体，否则只看到 "400 Bad Request" 无从排查
                raise TranslationError(
                    f"模型返回 HTTP {response.status_code}：{response.text[:400]}"
                )
            data = response.json()
            try:
                return data["choices"][0]["message"]["content"]
            except (KeyError, IndexError) as exc:
                raise TranslationError(f"模型响应结构异常：{data}") from exc

        raise TranslationError(
            f"模型调用失败（已重试 {self.config.llm_max_retries} 次）：{last_error}"
        )

    def _backoff(self, response: httpx.Response, attempt: int) -> None:
        """按服务端给出的等待时间退避，取不到就用指数退避。

        优先级：响应体里的 "try again in 38.4s" > Retry-After 头 >
        限流重置头 > 指数退避。实测 Groq 只在响应体里给精确秒数，
        忽略它会导致退避不够、反复撞限。
        """
        wait: float | None = None

        # 1) 响应体："Please try again in 38.4s"
        match = re.search(r"try again in ([\d.]+)\s*s", response.text, re.I)
        if match:
            wait = float(match.group(1))

        # 2) Retry-After 头
        if wait is None:
            retry_after = response.headers.get("retry-after")
            if retry_after:
                try:
                    wait = float(retry_after)
                except ValueError:
                    wait = None

        # 3) 限流重置头，如 x-ratelimit-reset-tokens: 32.129s
        if wait is None:
            reset = response.headers.get("x-ratelimit-reset-tokens")
            if reset:
                match = re.match(r"([\d.]+)s", reset.strip())
                if match:
                    wait = float(match.group(1))

        # 4) 指数退避
        if wait is None:
            wait = min(2 ** attempt * 5, 60)

        # 加一点余量，避免刚好卡在窗口边界上再次撞限
        wait = min(wait + 1.5, 120.0)
        print(f"    限流/错误，等待 {wait:.0f}s 后重试（第 {attempt + 2} 次）", flush=True)
        time.sleep(wait)

    # ---------- 提示词组装 ----------

    def _domain_context(self) -> str:
        """把领域档案拼成提示词段落。"""
        p = self.profile
        parts = [f"内容领域：{p.name}", f"目标读者：{p.audience}"]
        if p.cross_cue_hint:
            parts.append(f"\n# 源字幕特性（重要）\n{p.cross_cue_hint}")
        glossary = p.glossary_block()
        if glossary:
            parts.append(f"\n# 术语与专有名词\n{glossary}")
        style = p.style_block()
        if style:
            parts.append(f"\n# 风格要求\n{style}")
        return "\n".join(parts)

    def _translate_batch(self, batch: list[Cue], title: str, context: list[Cue]) -> list[str]:
        """翻译一批；若超出模型上限则对半拆开重试。

        不同服务商的单请求输出上限差异很大（有的 OTPM 只有 1000），
        与其猜一个安全批量，不如撞到上限就自动二分，这样换模型不用改配置。
        """
        try:
            return self._translate_batch_once(batch, title, context)
        except BatchOverflow as exc:
            if len(batch) <= 1:
                raise TranslationError(
                    f"单条字幕仍无法在模型限制内完成：{exc}"
                ) from exc
            mid = len(batch) // 2
            print(
                f"    批量超出模型限制，拆成 {mid}+{len(batch) - mid} 两批重试",
                flush=True,
            )
            left = self._translate_batch(batch[:mid], title, context)
            right = self._translate_batch(batch[mid:], title, context + batch[:mid])
            return left + right

    def _translate_batch_once(
        self, batch: list[Cue], title: str, context: list[Cue]
    ) -> list[str]:
        payload = [{"id": i, "text": cue.text} for i, cue in enumerate(batch)]
        context_text = ""
        if context:
            joined = " ".join(c.text for c in context)
            context_text = f"前文参考（无需翻译，仅供理解语境）：{joined}\n"

        user = USER_TEMPLATE.format(
            title=title or "未命名视频",
            context=context_text,
            count=len(batch),
            payload=json.dumps(payload, ensure_ascii=False),
        )
        system = SYSTEM_PROMPT.format(domain_context=self._domain_context())

        last_error: Exception | None = None
        for attempt in range(3):
            try:
                raw = self._chat(system, user)
                items = _extract_json(raw).get("items")
                if not isinstance(items, list):
                    raise TranslationError("返回缺少 items 数组")
                if len(items) != len(batch):
                    raise TranslationError(
                        f"行数不匹配：输入 {len(batch)} 条，返回 {len(items)} 条"
                    )
                by_id = {int(item["id"]): str(item["text"]).strip() for item in items}
                result = [by_id[i] for i in range(len(batch))]
                if any(not t for t in result):
                    raise TranslationError("存在空译文")
                return result
            except (TranslationError, KeyError, TypeError, ValueError) as exc:
                last_error = exc
                if attempt == 2:
                    break
        raise TranslationError(f"批次翻译失败（已重试 3 次）：{last_error}")

    # ---------- 字幕 ----------

    def translate_cues(self, cues: list[Cue], title: str = "") -> list[Cue]:
        """翻译全部 cue，返回中文 cue（时间轴原样复制）。"""
        size = self.config.batch_size
        ctx = self.config.context_size
        delay = self.config.llm_batch_delay
        translated: list[Cue] = []
        total = (len(cues) + size - 1) // size

        for index, start in enumerate(range(0, len(cues), size), start=1):
            batch = cues[start : start + size]
            context = cues[max(0, start - ctx) : start]
            print(f"  翻译批次 {index}/{total}（{len(batch)} 条）", flush=True)
            texts = self._translate_batch(batch, title, context)
            for cue, text in zip(batch, texts, strict=True):
                translated.append(Cue(cue.start, cue.end, wrap_zh(text)))
            # 主动放缓，避免撞 TPM 限流。最后一批之后不必等。
            if delay > 0 and index < total:
                time.sleep(delay)
        return translated

    # ---------- 标题与简介 ----------

    def compose_title(self, title: str, channel: str = "") -> str:
        """生成 B 站标题：加前缀、控长度，不是单纯翻译。"""
        p = self.profile
        system = (
            "你是中文视频平台的资深编辑。"
            "把英文视频标题改写成适合中文观众的中文标题。\n"
            f"{p.title_style}\n"
            f"必须只输出 JSON，格式为 {{\"text\": \"标题\"}}，不要输出其他任何内容。"
        )
        user = f"原标题：{title}"
        if channel:
            user += f"\n频道：{channel}"
        user += f"\n标题前缀已固定为「{p.title_prefix}」，你的输出不要包含它。"

        raw = self._chat(system, user)
        try:
            text = str(_extract_json(raw).get("text", "")).strip()
        except TranslationError:
            text = raw.strip().strip("{}").strip()
        if not text:
            text = title
        text = text.removeprefix(p.title_prefix)

        result = f"{p.title_prefix}{text}"
        if len(result) > p.title_max_chars:
            # 超长时优先砍掉尾部补充信息，保留核心
            keep = p.title_max_chars - len(p.title_prefix) - 3
            result = f"{p.title_prefix}{text[:keep]}..."
        return result

    def compose_desc(
        self,
        *,
        title: str,
        raw_desc: str,
        source_url: str,
        channel: str = "",
    ) -> str:
        """生成 B 站简介：结构化中文摘要 + 出处，不是逐句翻译原简介。"""
        p = self.profile
        system = (
            "你是中文视频平台的资深编辑。"
            "根据英文视频的标题和原简介，写一段适合中文观众的视频简介。\n"
            f"{p.desc_style}\n"
            "必须只输出 JSON，格式为 {\"text\": \"简介正文\"}，不要输出其他任何内容。\n"
            "注意：原视频链接、频道名、转载声明由程序自动追加，你不要自己写。"
        )
        user = f"视频标题：{title}\n"
        if channel:
            user += f"频道：{channel}\n"
        user += f"原简介：\n{raw_desc[:2000]}"

        raw = self._chat(system, user, temperature=0.3)
        try:
            body = str(_extract_json(raw).get("text", "")).strip()
        except TranslationError:
            body = raw.strip().strip("{}").strip()
        if not body:
            body = raw_desc[:500]

        tail = f"\n\n原视频：{source_url}"
        if channel:
            tail += f"\n频道：{channel}"
        tail += "\n\n本视频为转载翻译，版权归原作者所有。"
        return body + tail

    def translate_text(self, text: str, instruction: str) -> str:
        """翻译单段文本（保留给临时用途）。"""
        if not text.strip():
            return ""
        raw = self._chat(
            "你是专业的中文内容编辑。" + instruction
            + '\n必须只输出 JSON，格式为 {"text": "译文"}，不要输出其他任何内容。',
            text,
        )
        try:
            result = str(_extract_json(raw).get("text", "")).strip()
            if result:
                return result
        except TranslationError:
            pass
        return raw.strip().strip("{}").strip()
