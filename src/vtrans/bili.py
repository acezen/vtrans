"""B 站接口客户端：登录态、稿件查询、字幕上传。

字幕上传走的是未公开接口（创作中心网页版同款），无官方文档，
平台改版可能失效，调用方需处理 BiliError 并告警。

接口链（已对照 bilibili-srt-uploader 实现核实）：
  1. GET  /x/vupre/web/archive/view?bvid=      取 cid / aid / 审核状态
  2. POST /x/upload/web/image  bucket=subtitle  上传 SRT 拿 location
  3. POST /x/v2/dm/subtitle/draft/preSave      绑定字幕轨（files 为数组，可多轨）
  4. GET  /x/player/wbi/v2?bvid=&cid=          校验字幕轨已生效
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx

from . import gate
from .config import REFERER, USER_AGENT

API = "https://api.bilibili.com"
MEMBER = "https://member.bilibili.com"

# 稿件审核状态（archive.state）
# 实测：0 = 开放浏览（通过），-30 = 审核中。state_desc 文案更可靠，作兜底判断。
STATE_PASSED = 0
STATE_AUDITING = -30
STATE_REJECTED = -1

# preSave 重复推送同一语言时的返回码，语义是「已上传生效」，属幂等成功
SUBTITLE_ALREADY_UPLOADED = 79001


class BiliError(RuntimeError):
    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


def load_cookies(path: Path) -> dict[str, str]:
    """读取登录态，兼容三种常见格式：

    - Cookie-Editor 导出：[{name, value}, ...]
    - biliup（新版 LoginInfo）：{"cookie_info": {"cookies": [{name, value}, ...]}, "token_info": {...}}
    - 扁平字典：{"SESSDATA": "...", "bili_jct": "..."}
    """
    if not path.exists():
        raise BiliError(f"找不到 cookies 文件：{path}（先执行 vtrans login）")
    raw = json.loads(path.read_text(encoding="utf-8"))

    items: list[dict[str, Any]] = []
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        if isinstance(raw.get("cookie_info"), dict):
            items = raw["cookie_info"].get("cookies") or []
        elif isinstance(raw.get("cookies"), list):
            items = raw["cookies"]
        else:
            return {str(k): str(v) for k, v in raw.items() if isinstance(v, str)}

    cookies = {
        str(item["name"]): str(item["value"])
        for item in items
        if isinstance(item, dict) and "name" in item and "value" in item
    }
    if not cookies:
        raise BiliError(f"cookies 文件格式无法解析：{path}")
    return cookies


class BiliClient:
    def __init__(self, cookie_path: Path) -> None:
        self.cookies = load_cookies(cookie_path)
        self.csrf = self.cookies.get("bili_jct")
        if not self.csrf:
            raise BiliError("cookies 中缺少 bili_jct，无法获取 csrf token")
        self.client = httpx.Client(
            timeout=httpx.Timeout(60.0, connect=15.0),
            trust_env=False,  # B 站是国内服务，走代理会挂起
            headers={"User-Agent": USER_AGENT, "Referer": REFERER},
            cookies=self.cookies,
        )

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> BiliClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---------- 通用 ----------

    @staticmethod
    def _unwrap(payload: dict[str, Any], what: str) -> dict[str, Any]:
        code = payload.get("code")
        if code != 0:
            raise BiliError(f"{what}失败：{payload.get('message')}（code={code}）", code)
        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    def _get(self, url: str, params: dict[str, Any], what: str, retries: int = 3) -> dict:
        """GET 并解包。412/429/5xx 是 B 站风控和网关抖动，退避重试。

        轮询审核时几秒内连发多次请求很容易吃 412，不重试会直接把任务标成失败。
        """
        for attempt in range(retries):
            with gate.platform():
                response = self.client.get(url, params=params)
            if response.status_code in (412, 429) or response.status_code >= 500:
                if attempt == retries - 1:
                    raise BiliError(
                        f"{what}失败：HTTP {response.status_code}"
                        f"（疑似风控，稍后重试）"
                    )
                # 412 是风控，短退避没用，等够再试
                time.sleep(20 * (attempt + 1))
                continue
            response.raise_for_status()
            return self._unwrap(response.json(), what)
        raise BiliError(f"{what}失败：重试 {retries} 次仍未成功")

    # ---------- 登录态 ----------

    def check_login(self) -> dict[str, Any]:
        with gate.platform():
            response = self.client.get(f"{API}/x/web-interface/nav")
        response.raise_for_status()
        payload = response.json()
        if payload.get("code") != 0:
            raise BiliError(f"登录态无效：{payload.get('message')}", payload.get("code"))
        data = payload.get("data") or {}
        if not data.get("isLogin"):
            raise BiliError("登录态已失效，请重新执行 vtrans login")
        return data

    # ---------- 稿件 ----------

    def archive_view(self, bvid: str) -> dict[str, Any]:
        """查询稿件详情，含 cid / aid 与审核状态。"""
        return self._get(f"{MEMBER}/x/vupre/web/archive/view", {"bvid": bvid}, "查询稿件")

    def public_view(self, bvid: str) -> dict[str, Any]:
        """公开稿件接口：aid / cid / state。

        创作中心接口（archive/view）吃 412 风控时的退路——公开接口限制松得多。
        """
        return self._get(f"{API}/x/web-interface/view", {"bvid": bvid}, "查询稿件（公开）")

    def archive_ids(self, bvid: str) -> tuple[int, int]:
        """返回 (aid, cid)。多 P 稿件取第一个分 P。"""
        parts = self.archive_parts(bvid)
        if not parts:
            raise BiliError(f"稿件 {bvid} 没有视频分 P")
        aid, cid = parts[0]
        return aid, cid

    def archive_parts(self, bvid: str) -> list[tuple[int, int]]:
        """返回所有分 P 的 [(aid, cid), ...]，按分 P 顺序。

        多 P 稿件的每个分 P 是独立的字幕载体：字幕按 (aid, cid) 绑定，
        投一个 16 P 的稿件就要推 16 组字幕。
        """
        data = self.archive_view(bvid)
        videos = data.get("videos") or []
        parts: list[tuple[int, int]] = []
        for video in videos:
            aid, cid = video.get("aid"), video.get("cid")
            if aid is None or cid is None:
                raise BiliError(f"稿件 {bvid} 的分 P 缺少 aid/cid：{video}")
            parts.append((int(aid), int(cid)))
        return parts

    def review_state(self, bvid: str) -> tuple[int | None, str]:
        """返回 (state 数值, state_desc 文案)。"""
        data = self.archive_view(bvid)
        archive = data.get("archive") or {}
        state = archive.get("state")
        return (int(state) if isinstance(state, int) else None, str(archive.get("state_desc", "")))

    def is_review_passed(self, bvid: str) -> bool:
        """审核是否已通过。

        优先看数值 state；拿不到时退回文案匹配。
        """
        state, desc = self.review_state(bvid)
        if state is not None:
            return state == STATE_PASSED
        if "未通过" in desc or "退回" in desc or "审核中" in desc:
            return False
        return "通过" in desc

    # ---------- 字幕 ----------

    def upload_subtitle_file(self, srt_path: Path) -> str:
        """上传 SRT 到 B 站字幕存储，返回文件 URL。"""
        with srt_path.open("rb") as handle, gate.platform():
            response = self.client.post(
                f"{API}/x/upload/web/image",
                params={"t": _now_ms(), "csrf": self.csrf},
                data={
                    "bucket": "subtitle",
                    "csrf": self.csrf,
                    "content_type": "application/x-subrip",
                },
                files={"file": (srt_path.name, handle, "application/octet-stream")},
            )
        response.raise_for_status()
        data = self._unwrap(response.json(), "上传字幕文件")
        location = data.get("location")
        if not location:
            raise BiliError(f"上传成功但未返回 location：{data}")
        return str(location)

    def presave_subtitles(self, aid: int, oid: int, tracks: list[dict[str, Any]]) -> None:
        """绑定字幕轨。tracks 形如 [{"url": ..., "lan": "zh", "subtitle_id": 0}]。

        一次调用可绑定多条语言轨（中英双轨即传两个元素）。
        """
        if not tracks:
            raise BiliError("tracks 不能为空")
        with gate.platform():
            response = self.client.post(
                f"{API}/x/v2/dm/subtitle/draft/preSave",
                params={"t": _now_ms(), "csrf": self.csrf},
                # 该接口要求 multipart：附加一个空文件分片强制走 multipart 而非 urlencoded
                data={
                    "oid": str(oid),
                    "type": "1",
                    "aid": str(aid),
                    "csrf": self.csrf,
                    "files": json.dumps(tracks, ensure_ascii=False),
                },
                files={"__multipart__": ("", b"", "application/octet-stream")},
            )
        response.raise_for_status()
        payload = response.json()
        code = payload.get("code")
        if code == SUBTITLE_ALREADY_UPLOADED:
            # 重复推送同一语言时 B 站返回 79001「当前语言已上传生效的字幕文件」。
            # 这说明字幕已在平台侧注册（可能仍在审核中），属幂等成功，不应报错。
            return
        self._unwrap(payload, "绑定字幕轨")

    def push_subtitles(
        self,
        bvid: str,
        tracks: list[tuple[Path, str]],
        cid: int | None = None,
    ) -> tuple[list[dict[str, Any]], int, int]:
        """上传并绑定多条字幕轨。tracks 为 [(srt 路径, 语言代码)]。

        `cid` 指定推哪个分 P；省略时用第一个分 P（单 P 稿件的唯一选择）。

        顺带返回 (aid, cid)：调用方存进任务表，后续校验就不必再查稿件接口，
        少一次请求也就少一次撞 412 的机会。
        """
        aid, resolved = self.resolve_part(bvid, cid)
        payload = []
        for srt_path, lan in tracks:
            url = self.upload_subtitle_file(srt_path)
            payload.append({"url": url, "lan": lan, "subtitle_id": 0})
        self.presave_subtitles(aid, resolved, payload)
        return payload, aid, resolved

    def resolve_part(self, bvid: str, cid: int | None = None) -> tuple[int, int]:
        """把 (bvid, cid) 归一成 (aid, cid)；cid 为空时取第一个分 P。"""
        if cid is None:
            return self.archive_ids(bvid)
        for aid, part_cid in self.archive_parts(bvid):
            if part_cid == cid:
                return aid, cid
        raise BiliError(f"稿件 {bvid} 里没有 cid={cid} 的分 P")

    def list_subtitles(self, bvid: str, cid: int) -> list[dict[str, Any]]:
        """查询播放器实际可见的字幕轨，用于校验是否生效。

        注意：必须用不带 wbi 的 `/x/player/v2`。实测 `/x/player/wbi/v2` 在未做
        WBI 签名时 `subtitles` 恒为空数组，会把"已提交待审核"误判成"未生效"。
        """
        data = self._get(f"{API}/x/player/v2", {"bvid": bvid, "cid": cid}, "查询字幕轨")
        subtitle = data.get("subtitle") or {}
        tracks = subtitle.get("subtitles")
        return tracks if isinstance(tracks, list) else []


def _now_ms() -> int:
    from time import time

    return int(time() * 1000)
