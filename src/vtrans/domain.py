"""领域档案：把人工翻译的经验沉淀成 LLM 可消费的上下文。

为什么需要这一层
----------------
通用提示词（"把英文字幕翻译成中文"）产出的译文，和人工精翻有几个本质差距。
这些差距都是从 LSfARclGYDE（Lattice Training 攀岩视频，412 条）这次实跑里
踩出来的，逐条对应下面的字段：

1. **YouTube 自动字幕无标点、全小写、断句在半句中间**
   → `cross_cue_hint`。必须让模型知道"相邻两条拼起来才是完整句子"，
   否则会逐条直译出大量半句残片。这是影响质量最大的因素。

2. **专有名词被 ASR 误识别**
   → `asr_corrections`。例如教练名 Ella 被识别成 "error"，
   弗兰肯尤拉（Frankenjura）被识别成 "frankenauer/franconia"。
   不告诉模型，它会照着错词硬译。

3. **术语有固定译法，且部分必须保留原文**
   → `glossary` / `keep_original`。red pointing → 红点攀登，
   projecting → 项目攀登，8a/8c/9a 等难度等级和 session、Ask Lattice 保留原文。

4. **标题/简介不是"翻译"，而是"重写"**
   → `title_style` / `desc_style`。B 站标题有 80 字硬限制且要带【中英双字幕】前缀；
   简介要写成中文读者友好的结构化摘要并附出处，不是逐句翻译 YouTube 简介。

5. **标签和分区要贴合领域**
   → `tags` / `tid`。

用法
----
`DomainProfile.default()` 返回内置的攀岩领域档案（本次实跑验证过）。
要适配新领域，用 `DomainProfile.from_json(path)` 加载自定义档案，
或直接构造后传给 Translator / Pipeline。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class DomainProfile:
    """一个内容领域的翻译与发布经验。"""

    name: str = "通用"
    """领域名，会写进提示词让模型建立语境。"""

    # ---------- 字幕翻译 ----------

    audience: str = "中文母语观众"
    """目标读者，用于指导语气和用词深浅。"""

    cross_cue_hint: str = ""
    """跨 cue 连读提示。自动字幕无标点、断在半句时必须给。"""

    asr_corrections: dict[str, str] = field(default_factory=dict)
    """ASR 误识别修正表：{错误识别: 正确原文}。"""

    glossary: dict[str, str] = field(default_factory=dict)
    """术语表：{英文: 中文译名}。"""

    keep_original: list[str] = field(default_factory=list)
    """必须保留原文的词（人名、品牌、难度等级等）。"""

    style_notes: list[str] = field(default_factory=list)
    """补充风格要求，逐条注入提示词。"""

    # ---------- 标题与简介 ----------

    title_prefix: str = "【中英双字幕】"
    """标题前缀，用于标明双语字幕。"""

    title_max_chars: int = 80
    """B 站标题硬限制。"""

    title_style: str = ""
    """标题写法要求。"""

    desc_style: str = ""
    """简介写法要求。"""

    # ---------- 投稿 ----------

    tags: str = "搬运,翻译"
    """默认标签，逗号分隔。"""

    tid: int = 171
    """B 站分区 ID。"""

    # ---------- 序列化 ----------

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "audience": self.audience,
            "cross_cue_hint": self.cross_cue_hint,
            "asr_corrections": self.asr_corrections,
            "glossary": self.glossary,
            "keep_original": self.keep_original,
            "style_notes": self.style_notes,
            "title_prefix": self.title_prefix,
            "title_max_chars": self.title_max_chars,
            "title_style": self.title_style,
            "desc_style": self.desc_style,
            "tags": self.tags,
            "tid": self.tid,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DomainProfile:
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})

    @classmethod
    def from_json(cls, path: Path) -> DomainProfile:
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))

    @classmethod
    def default(cls) -> DomainProfile:
        """内置的攀岩领域档案，取自 LSfARclGYDE 实跑经验。"""
        return CLIMBING

    # ---------- 提示词片段 ----------

    def glossary_block(self) -> str:
        """术语与保留词段落，空则返回空串。"""
        lines: list[str] = []
        if self.keep_original:
            lines.append("以下专有名词保留原文，不要翻译：")
            lines.append("  " + "、".join(self.keep_original))
        if self.glossary:
            lines.append("以下术语采用固定译法：")
            for en, zh in self.glossary.items():
                lines.append(f"  {en} → {zh}")
        if self.asr_corrections:
            lines.append("以下词是语音识别错误，请按正确原文理解后再翻译：")
            for wrong, right in self.asr_corrections.items():
                lines.append(f"  “{wrong}” 实际是 “{right}”")
        return "\n".join(lines)

    def style_block(self) -> str:
        """风格要求段落。"""
        lines = [f"- {note}" for note in self.style_notes]
        return "\n".join(lines)


CLIMBING = DomainProfile(
    name="攀岩训练",
    audience="中文攀岩爱好者，熟悉基本术语但不一定读过英文原版资料",
    cross_cue_hint=(
        "源字幕来自 YouTube 自动生成，**没有标点、全小写、且经常在句子中间断开**。"
        "相邻多条拼起来才是一句完整的话。翻译时必须把前后条目连起来读，"
        "按完整语义重新断句和措辞，**不要逐条孤立直译**——"
        "那样会产出大量半句残片。\n"
        "典型例子：\n"
        "  条目1: \"so what i found really useful\"（后面还有话）\n"
        "  条目2: \"was breaking it into smaller\"（接上一条）\n"
        "  条目3: \"more manageable pieces.\"（句子才结束）\n"
        "  → 三条各自译成半句会完全读不通；应按语义分配译文，让相邻条目连读通顺。\n"
        "**允许在相邻条目之间重新分配译文**，只要总条数不变、顺序不变。"
        "尤其要避免产出「这个」「你」「问题」这种只剩一两个字的孤儿条目——"
        "遇到源文只是 the next part of this 这类连接片段时，"
        "把它并入前一条或后一条的译文里。"
    ),
    asr_corrections={
        "error": "Ella",
        "frankenauer": "Frankenjura",
        "franconia": "Frankenjura",
        "root red point": "route red point",
        "on-site": "onsight",
    },
    glossary={
        "red pointing": "红点攀登",
        "redpoint": "红点攀登",
        "red point": "红点攀登",
        "projecting": "项目攀登",
        "project": "项目攀登",
        "siege": "围城式死磕",
        "sieging": "围城式死磕",
        "session": "session",
        "onsight": "onsight",
        "flash": "flash",
        "bouldering": "抱石",
        "boulder": "抱石",
        "route": "路线",
        "crag": "岩场",
        "hold": "支点",
        "send": "完攀",
        "crux": "难点",
        "beta": "动作",
        "micro beta": "细节动作",
        "bolt": "挂片",
        "link": "连攀",
        "sequence": "动作序列",
        "power endurance": "力量耐力",
        "rest": "休息点",
        "grade": "难度",
        "skin": "皮肤（指手指皮肤）",
        "hangboard": "指力板",
        "campus board": "Campus 板",
        "peak phase": "巅峰期",
        "base phase": "基础期",
        "periodization": "周期化训练",
    },
    keep_original=[
        "Ella",
        "Tom",
        "Tommy",
        "Pete",
        "Ask Lattice",
        "Lattice Training",
        "YouTube",
        "session",
        "onsight",
        "flash",
        "8a",
        "8b",
        "8c",
        "9a",
        "9b",
        "V-grade",
        "V10",
        "V11",
        "V12",
    ],
    style_notes=[
        "口语化表达按中文习惯意译，不要逐词直译",
        # 标点：人工精翻版几乎不用标点，靠空格断句；模型默认爱加逗号，
        # 实测 81% 的条目带标点，和同频道已发布的那期观感完全对不上。
        "**不要用中文标点**：译文内部的停顿用空格代替逗号、顿号，句末一律不加标点",
        # 填充词：um/uh 照译成「呃/嗯」实测出现 18 次，人工版只留 2 次。
        "源文里的 um / uh / er / you know / i mean 这类口语填充词**直接省略**，不要译成「呃」「嗯」「啊」；"
        "若整条原文只有填充词（如 \"um yeah and\"），译成一个「对」即可，不要叠成「嗯 对」",
        # 英文残留：只有术语表和保留词表里的词才留英文。
        "只有术语表和上面「保留原文」列表里的词才保留英文，"
        "literally、actually、basically 这类普通副词连词必须译成中文",
        # 术语一致性：session 已被要求保留原文，但模型仍会写出「六到八次session」。
        "同一个词在整条视频里必须用同一种写法：session 就一直写 session，"
        "不要写成「N 次 session」「N 个 session」这类中英混搭",
        # 中英间距：人工版 59 处全部带空格，模型版有 9 处紧贴。
        "中文与英文单词、数字之间加一个空格，例如「我和 Ella」「爬 8b」",
        "难度等级（8a/8c/9a、V10 等）保留原文，不要换算成中文描述",
        "教练和嘉宾的人名保留英文原文，且**首字母大写**（写 Pete、Tommy，不要写 pete、tommy）",
        "训练建议要具体可执行，不要泛化成空话",
        "语气自然，像同好之间聊天，不要翻译腔",
        "译文尽量精简：能省的字就省，不要为了凑完整句而加字",
    ],
    title_prefix="【中英双字幕】",
    title_max_chars=80,
    title_style=(
        "标题要吸引中文攀岩爱好者，突出内容价值。\n"
        "- 保留频道名和系列名原文（如 Ask Lattice、Lattice Training）\n"
        "- 系列视频标明第几部分\n"
        "- 用中文概括核心话题，不要照搬英文标题结构\n"
        "- 总长严格控制在 80 字以内（含前缀）\n"
        "- **不要重复频道名**：正文只在必要处提一次，避免「XX 教你」「XX 讲解」这类冗余表述"
    ),
    desc_style=(
        "简介要写成中文读者友好的结构化摘要，**不是逐句翻译 YouTube 原简介**。\n"
        "结构：\n"
        "1. 一句话说明这期视频讲什么、谁来讲\n"
        "2. 「内容涵盖：」后用 3-5 个要点列出核心话题（每条一行，以 - 开头）\n"
        "3. 相关视频链接（原视频简介里有就保留）\n"
        "4. 原视频链接与频道名\n"
        "5. 转载声明\n"
        "要点要具体（如具体的训练方法、难度选择），不要写成笼统概括。"
    ),
    tags="攀岩,抱石,红点,训练,翻译,Lattice",
    tid=171,
)
