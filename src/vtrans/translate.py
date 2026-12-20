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

from . import gate
from . import log as log_mod
from .config import Config
from .domain import DomainProfile
from .subtitle import Cue, wrap_zh

# 这些状态码值得重试：限流、网关、服务端临时故障
RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504, 529})

# 批量小于该值时，解析失败不再二分，直接报错（免得退化成逐条翻译拖垮速度）
MIN_SPLIT_SIZE = 4

SYSTEM_PROMPT = """你是专业的字幕翻译，负责把英文字幕翻译成简体中文。

# 硬性约束（违反会导致字幕错位，必须严格遵守）
1. 输入是 JSON 数组，每个元素有 id 和 text。
2. 输出必须是 JSON 数组，元素数量和顺序与输入**完全一致**，id 保持不变。
3. 每条都必须有非空译文，即使原文只有语气词也要给出对应中文。
4. 只输出翻译后的 text，不要解释、不要加任何额外内容。
5. 不要把一条拆成两条，也不要把两条合并成一条——条数必须对得上。
6. 每条译文控制在原文长度的 1.5 倍以内，不要扩写、不要补充原文没有的信息。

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

    两种触发场景，重试同样大小永远不会成功：
    1. 输出被 max_tokens 截断，JSON 不完整（"json_validate_failed"）
    2. 输入超出上下文窗口（"maximum context length"）
    """


class PartialBatch(TranslationError):
    """模型给出的 JSON 不完整（被截断/格式错），但已捞回一部分可用译文。

    截断时重译整批会浪费已生成的 token，只补译缺失条目更划算。
    """

    def __init__(self, done: dict[int, str], missing: list[int]) -> None:
        super().__init__(f"输出不完整：已有 {len(done)} 条，缺 {len(missing)} 条")
        self.done = done
        self.missing = missing


def _needs_split(response: httpx.Response) -> bool:
    """判断该响应是否意味着「批量太大」，应拆小重试。"""
    if response.status_code not in (400, 413, 429):
        return False
    body = response.text.lower()
    return any(
        marker in body
        for marker in (
            "too large",
            "maximum context",
            "context_length",
            # 输出被截断导致 JSON 不完整
            "json_validate_failed",
            "failed to generate json",
        )
    )


def _strip_fence(text: str) -> str:
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    return fence.group(1).strip() if fence else text


# 用于从截断的 JSON 里捞回完整条目。只匹配结构完整的对象，
# 最后那个被切断的（"id":7,"text":"半句）会自然被排除。
_ITEM_RE = re.compile(r'\{\s*"id"\s*:\s*(\d+)\s*,\s*"text"\s*:\s*"((?:[^"\\]|\\.)*)"\s*\}')


def _salvage_items(text: str) -> dict[int, str]:
    """从残缺输出里提取所有完整的 {id, text} 条目。"""
    found: dict[int, str] = {}
    for match in _ITEM_RE.finditer(text):
        raw = match.group(2)
        try:
            value = json.loads(f'"{raw}"')
        except json.JSONDecodeError:
            continue
        value = value.strip()
        if value:
            found[int(match.group(1))] = value
    return found


def _extract_json(text: str) -> dict:
    """从模型输出里取出 JSON，容忍代码块包裹和前后杂字。

    完整时正常解析；被 max_tokens 截断时退化为「捞出所有完整条目」，
    由调用方决定补译缺失部分。
    """
    text = _strip_fence(text)
    start = text.find("{")
    if start == -1:
        raise TranslationError(f"模型输出里找不到 JSON：{text[:200]}")
    end = text.rfind("}")
    if end > start:
        try:
            return json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            pass
    salvaged = _salvage_items(text)
    if salvaged:
        return {"items": [{"id": i, "text": t} for i, t in sorted(salvaged.items())]}
    raise TranslationError(f"JSON 解析失败：{text[:200]}")


def _is_transient(response: httpx.Response) -> bool:
    """404 ModelNotOpen 也要重试。

    实测火山方舟在模型刚开通时会随机对部分后端节点返回 404 ModelNotOpen
    （10 次里 2 次），同一 key 同一请求隔秒重发就成功——是节点未同步，
    不是配置错误，直接失败会白白断掉整条流水线。
    """
    return response.status_code == 404 and "ModelNotOpen" in response.text


def _response_format_rejected(response: httpx.Response) -> bool:
    """服务端是否明确拒绝 response_format 参数。

    部分本地 OpenAI 兼容服务（或旧版模型）不支持 json_object，会返回 400/422。
    只有错误信息里明确提到 response_format / json_object 等才降级，
    避免把真正的参数错误或上下文超限误判成格式问题。
    """
    if response.status_code not in (400, 422):
        return False
    body = response.text.lower()
    return any(
        marker in body
        for marker in (
            "response_format",
            "response format",
            "json_object",
            "json mode",
            "json_schema",
        )
    )


# 程序会自动追加的尾部信息。模型常常自己抢先写一遍，而且会照抄原简介里
# 指向「相关视频」的链接（实测把上一集的 URL 当成本集原视频链接），
# 所以这里把它们剥掉，统一由 compose_desc 用真实数据补齐。
_TAIL_PATTERNS = (
    "原视频：",
    "原视频链接：",
    "原视频地址：",
    "频道：",
    "频道名：",
    "转载声明",
    "本视频为转载",
)


def _strip_appended_tail(text: str) -> str:
    lines = [line for line in text.splitlines() if not line.startswith(_TAIL_PATTERNS)]
    return "\n".join(lines).strip()


class Translator:
    def __init__(self, config: Config, profile: DomainProfile | None = None) -> None:
        config.require_llm()
        self.config = config
        self.profile = profile or DomainProfile.default()
        self.client = httpx.Client(
            base_url=config.llm_base.rstrip("/"),
            timeout=httpx.Timeout(
                config.llm_timeout,
                connect=config.llm_connect_timeout,
            ),
            trust_env=False,  # 避免走系统代理
        )
        self._send_response_format = config.should_send_response_format()

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> Translator:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _payload(self, system: str, user: str, temperature: float) -> dict:
        payload = {
            "model": self.config.llm_model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
            # 必须显式设上限：不设时服务端会按上下文窗口估算"预期输出"，
            # 这个估算值常常超过账户的 OTPM 配额，直接报 Request too large。
            "max_tokens": self.config.llm_max_output_tokens,
        }
        if self._send_response_format:
            payload["response_format"] = {"type": "json_object"}
        # thinking 是云厂商扩展参数，本地服务不认识它；本地模式一律不发送。
        if self.config.llm_thinking and not self.config.is_local:
            payload["thinking"] = {"type": self.config.llm_thinking}
        return payload

    def _auth_key(self) -> str:
        if self.config.llm_key:
            return self.config.llm_key
        # 本地服务通常不校验鉴权；给个占位值，兼容要求 Authorization 非空的服务。
        return "local" if self.config.is_local else ""

    def _endpoint(self) -> str:
        return f"{self.config.llm_base.rstrip('/')}/chat/completions"

    def _connection_error(self, exc: Exception) -> str:
        target = self._endpoint()
        model = self.config.llm_model
        if self.config.is_local:
            return (
                f"无法连接本地模型服务（{target}，模型 {model}）："
                f"{type(exc).__name__}: {exc}\n"
                "请检查本地服务是否已启动、地址和模型名是否正确：\n"
                "  1. 启动服务（llama-server / Ollama / LM Studio / vLLM）；\n"
                f"  2. VTRANS_LLM_BASE 当前为 {self.config.llm_base}，"
                "llama-server 默认 http://127.0.0.1:8080/v1，"
                "Ollama 默认 http://127.0.0.1:11434/v1，"
                "LM Studio 默认 http://127.0.0.1:1234/v1，"
                "vLLM 默认 http://127.0.0.1:8000/v1；\n"
                f"  3. VTRANS_LLM_MODEL 当前为 {model}，"
                "Ollama 需填 `ollama list` 里的模型名。"
            )
        return (
            f"无法连接模型服务（{target}，模型 {model}）："
            f"{type(exc).__name__}: {exc}\n"
            "请检查网络、VTRANS_LLM_BASE 与 VTRANS_LLM_MODEL 是否正确。"
        )

    def _timeout_error(self, exc: Exception) -> str:
        target = self._endpoint()
        model = self.config.llm_model
        if self.config.is_local:
            return (
                f"本地模型服务响应超时（{target}，模型 {model}，"
                f"超时 {self.config.llm_timeout:g}s）："
                f"{type(exc).__name__}: {exc}\n"
                "本地模型生成较慢，可调大 VTRANS_LLM_TIMEOUT，"
                "或调小 VTRANS_BATCH_SIZE / VTRANS_MAX_OUTPUT_TOKENS。"
            )
        return (
            f"模型服务响应超时（{target}，模型 {model}，"
            f"超时 {self.config.llm_timeout:g}s）："
            f"{type(exc).__name__}: {exc}"
        )

    def _post(self, payload: dict) -> httpx.Response:
        try:
            return self.client.post(
                "/chat/completions",
                headers={"Authorization": f"Bearer {self._auth_key()}"},
                json=payload,
            )
        except httpx.TimeoutException as exc:
            raise TranslationError(self._timeout_error(exc)) from exc
        except httpx.RequestError as exc:
            raise TranslationError(self._connection_error(exc)) from exc

    def _chat(self, system: str, user: str, *, temperature: float = 0.2) -> str:
        """调模型。遇到网关/服务端临时故障时退避重试。"""
        last_error: Exception | None = None
        for attempt in range(self.config.llm_max_retries):
            with gate.llm():
                payload = self._payload(system, user, temperature)
                response = self._post(payload)
                if self._send_response_format and _response_format_rejected(response):
                    # 部分本地服务不支持 response_format=json_object，去掉后再试一次。
                    # 记住降级结果，后续批次不再反复撞这个 400。
                    self._send_response_format = False
                    log_mod.log("    服务端不支持 response_format，去掉该参数后重试")
                    payload = self._payload(system, user, temperature)
                    response = self._post(payload)
            if _needs_split(response):
                raise BatchOverflow(response.text[:300])
            if response.status_code in RETRYABLE_STATUS or _is_transient(response):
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
        """退避：优先按服务端给的 Retry-After，否则指数退避。"""
        wait: float | None = None

        retry_after = response.headers.get("retry-after")
        if retry_after:
            try:
                wait = float(retry_after)
            except ValueError:
                wait = None

        if wait is None:
            wait = min(2**attempt * 2, 30)

        log_mod.log(f"    请求失败，等待 {wait:.0f}s 后重试（第 {attempt + 2} 次）")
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

    def _translate_batch(
        self, batch: list[Cue], title: str, context: list[Cue], extra: str = ""
    ) -> list[str]:
        """翻译一批；超出模型上限或输出始终不完整时，缩小批量重试。

        不同服务商的单请求输出上限差异很大（有的 OTPM 只有 1000），
        与其猜一个安全批量，不如撞到上限就自动二分，这样换模型不用改配置。
        """
        try:
            return self._translate_batch_once(batch, title, context, extra)
        except PartialBatch as exc:
            # 已拿到部分译文，只补译缺失的，不重译整批
            log_mod.log(f"    输出不完整，补译缺失的 {len(exc.missing)} 条")
            missing_cues = [batch[i] for i in exc.missing]
            filled = self._translate_batch(missing_cues, title, context, extra)
            for idx, text in zip(exc.missing, filled, strict=True):
                exc.done[idx] = text
            return [exc.done[i] for i in range(len(batch))]
        except BatchOverflow as exc:
            if len(batch) <= 1:
                raise TranslationError(
                    f"单条字幕仍无法在模型限制内完成：{exc}"
                ) from exc
            mid = len(batch) // 2
            log_mod.log(
                f"    批量超出模型限制，拆成 {mid}+{len(batch) - mid} 两批重试"
            )
            left = self._translate_batch(batch[:mid], title, context, extra)
            right = self._translate_batch(batch[mid:], title, context + batch[:mid], extra)
            return left + right
        except TranslationError:
            # 输出反复无法解析（格式崩坏、行数对不上）。同尺寸再试也是白费，
            # 批量够大就减半，小批量才真正失败。
            if len(batch) <= MIN_SPLIT_SIZE:
                raise
            mid = len(batch) // 2
            log_mod.log(
                f"    输出无法解析，拆成 {mid}+{len(batch) - mid} 两批重试"
            )
            left = self._translate_batch(batch[:mid], title, context, extra)
            right = self._translate_batch(batch[mid:], title, context + batch[:mid], extra)
            return left + right

    def _translate_batch_once(
        self, batch: list[Cue], title: str, context: list[Cue], extra: str = ""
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
        if extra:
            system = f"{system}\n\n{extra}"

        last_error: Exception | None = None
        for attempt in range(3):
            raw = self._chat(system, user)
            try:
                items = _extract_json(raw).get("items")
            except TranslationError as exc:
                last_error = exc
                continue
            by_id: dict[int, str] = {}
            if isinstance(items, list):
                for item in items:
                    try:
                        idx = int(item["id"])
                        text = str(item["text"]).strip()
                    except (KeyError, TypeError, ValueError):
                        continue
                    if 0 <= idx < len(batch) and text:
                        by_id[idx] = text
            if len(by_id) == len(batch):
                return [by_id[i] for i in range(len(batch))]
            if by_id:
                # 部分成功，交给上层补译，不再消耗整批重试
                raise PartialBatch(by_id, [i for i in range(len(batch)) if i not in by_id])
            last_error = TranslationError(
                f"输出无法解析或条目全空（输入 {len(batch)} 条）"
            )
        raise TranslationError(f"批次翻译失败（已重试 3 次）：{last_error}")

    # ---------- 字幕 ----------

    def _allowed_english(self) -> set[str]:
        """允许出现在译文里的英文词（术语表 + 保留词表），小写。"""
        words: set[str] = set()
        for item in [*self.profile.keep_original, *self.profile.glossary]:
            words.update(re.findall(r"[A-Za-z][A-Za-z\-']*", item))
        for value in self.profile.glossary.values():
            words.update(re.findall(r"[A-Za-z][A-Za-z\-']*", value))
        return {w.lower() for w in words}

    def _find_stray_english(self, texts: list[str]) -> list[tuple[int, str]]:
        """找出译文里不该保留的英文词。

        提示词压不住全部残留（实测 consciously、literally 都会漏出来），
        靠程序扫一遍比继续堆提示词可靠。
        """
        allowed = self._allowed_english()
        found: list[tuple[int, str]] = []
        for index, text in enumerate(texts):
            for word in re.findall(r"[A-Za-z][A-Za-z\-']{2,}", text):
                if word.lower() not in allowed:
                    found.append((index, word))
        return found

    def translate_cues(self, cues: list[Cue], title: str = "") -> list[Cue]:
        """翻译全部 cue，返回中文 cue（时间轴原样复制）。"""
        size = self.config.batch_size
        ctx = self.config.context_size
        translated: list[Cue] = []
        total = (len(cues) + size - 1) // size

        for index, start in enumerate(range(0, len(cues), size), start=1):
            batch = cues[start : start + size]
            context = cues[max(0, start - ctx) : start]
            log_mod.log(f"  翻译批次 {index}/{total}（{len(batch)} 条）")
            texts = self._translate_batch(batch, title, context)
            for cue, text in zip(batch, texts, strict=True):
                translated.append(Cue(cue.start, cue.end, wrap_zh(text)))

        self._repair_stray_english(cues, translated, title)
        return translated

    def _repair_stray_english(
        self, cues: list[Cue], translated: list[Cue], title: str
    ) -> None:
        """把残留的未授权英文词重译掉，只动命中的那几条。"""
        strays = self._find_stray_english([c.text for c in translated])
        if not strays:
            return
        indexes = sorted({i for i, _ in strays})
        words = sorted({w for _, w in strays})
        log_mod.log(
            f"  发现未授权英文词 {', '.join(words)}，重译 {len(indexes)} 条"
        )
        extra = (
            "上一轮译文里出现了不该保留的英文词："
            f"{'、'.join(words)}。这些词必须译成中文，"
            "只有术语表和「保留原文」列表里的词才允许留英文。"
        )
        targets = [cues[i] for i in indexes]
        context = [cues[i - 1] for i in indexes if i > 0][: self.config.context_size]
        fixed = self._translate_batch(targets, title, context, extra)
        for index, text in zip(indexes, fixed, strict=True):
            cue = translated[index]
            translated[index] = Cue(cue.start, cue.end, wrap_zh(text))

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
        body = _strip_appended_tail(body)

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
