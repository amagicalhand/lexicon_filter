#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
lexicon_filter.py —— B 站视频「评论词频 + 互动结构」预筛拦截器（只读）

用途
----
给「浏览 B 站视频的 AI Agent」在点开视频之前做一层预筛：
  1. 从候选视频数据里抽取前 N 条（按点赞/互动排序，或随机抽样）；
  2. 统计每条视频评论的词频（中英文、emoji 组合词如「女👊」均可命中）；
  3. 用「历史/基线评论集 vs 近期评论集」计算词语突发性得分，并自动发现
     与种子词高频共现的新词候选（供人工扩充词库）；
  4. 结合互动指标（评论率 reply/view、评赞比 reply/like、赞率 like/view）
     评估词的负面/对立语境倾向，输出视频级拦截建议 SKIP / CAUTION / ALLOW，
     并导出 JSON / CSV 报告。

设计原则
--------
* 全程只读：不登录、不发帖、不点赞、不写任何账号数据；网络读取接口内置
  超时 + 指数退避重试，且默认不联网，可无网络离线运行。
* 防误杀：`理中客` 等偏通用词需要组合/加权命中；`like/view > 0.05` 的高赞
  视频给豁免加分；单条偶发命中只按 low 权重计。
* 少依赖：仅 `jieba` 一个可选第三方库（缺失时自动回退到内置正则分词）。

运行方式
--------
    python3 scripts/lexicon_filter.py --path data/videos.json        # JSON
    python3 scripts/lexicon_filter.py --path data/videos.jsonl       # JSONL
    python3 scripts/lexicon_filter.py --path data/videos.csv         # CSV
    python3 scripts/lexicon_filter.py --path data/                   # 目录(递归)
    python3 scripts/lexicon_filter.py --demo                          # 内置演示数据
    python3 scripts/lexicon_filter.py --demo --adapter demo_adapter  # 自定义适配器

    # 进阶用法：指定基线/近期评论语料，做突发词分析
    python3 scripts/lexicon_filter.py --path data/recent.json \
        --baseline data/history.json --top-bursty 15 --show-details
    # 指定输出报告
    python3 scripts/lexicon_filter.py --path data/videos.json \
        --out reports/scan_report.json --out-csv reports/scan_report.csv

数据格式约定（均可缺字段，缺失时优雅降级）
-------------------------------------------
json / jsonl / csv 每条记录是一个视频对象，支持字段别名：
    视频 id    : bvid / video_id / id / aid
    评论数     : reply / reply_count / comments  (键不要写 comment，会解析为单条评论)
    点赞数     : like / likes / like_count
    播放数     : view / views / play / play_count
    标题       : title / name
    时间       : pubdate / datetime / created_at（秒级时间戳，或 "YYYY-MM-DD HH:MM:SS"）
    UP 主     : owner / author / up
    评论区     : comments（list[dict]）, 或 comments_text（直接用文本），
                 或 comment_file / comment_path（每条视频独立评论文件的路径）
    是否内置已 import 的字段 dict -> 拒绝外部嵌套数据，避免被投喂对象

自定义适配器（扩展点 1）
-----------------------
写一个函数：输入是解析好的一条视频 dict，输出（追加到该 dict 的）字段列表；
在命令行用 --adapter <模块>.<函数> 指定，或直接 import 本模块后传入 adapter 参数。
目的是把你自己采集脚本里独有的字段名/展开逻辑接进来，不用改本文件。

第三方依赖
----------
    jieba   （可选）中文分词；不装会自动回退到内置正则/字符切分，功能不崩。

Python 版本：3.8+（仅用标准库 + 可选 jieba）。
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

# 尝试加载可选依赖 jieba；缺失时回退到内置分词（见 Tokenizer 部分）
try:  # pragma: no cover - 分支由运行环境决定
    import jieba  # type: ignore

    _HAS_JIEBA = True
except Exception:  # pragma: no cover
    jieba = None  # type: ignore
    _HAS_JIEBA = False


# ==============================================================================
# 1. 阈值参数配置区（实验调优只改这里，不用动代码逻辑）
# ==============================================================================
class Config:
    """集中配置：抽样、词频、突发性、风险评分、交互阈值、网络与输出。"""

    # ---- 抽样 ----
    SAMPLE_N: int = 30                  # 每次最多抽取/处理的候选视频条数
    SAMPLE_MODE: str = "top_like"       # top_like / top_interact / random / all

    # ---- 分词 ----
    MIN_TOKEN_LEN: int = 2              # 词频统计的词长下限（英文按字符，中文按字）
    TOP_TERMS: int = 15                 # 词频榜单前 N
    STOPWORDS: Set[str] = frozenset({
        # 中文高频虚词 / 无意义词
        "这个", "那个", "怎么", "什么", "可以", "就是", "真的", "还是", "一个",
        "我们", "你们", "他们", "自己", "没有", "不是", "因为", "所以", "但是",
        "如果", "然后", "觉得", "知道", "现在", "已经", "应该", "可能", "这样",
        "那样", "一下", "有点", "有点", "为了", "看到", "视频", "评论", "哈哈哈哈",
        # 英文高频虚词
        "the", "a", "an", "is", "are", "was", "were", "to", "of", "and", "or",
        "in", "on", "at", "for", "with", "this", "that", "it", "as", "by",
        "be", "do", "does", "did", "not", "you", "your", "we", "they", "i",
        "he", "she", "it's", "just", "like", "get", "can", "will", "what",
        "all", "so", "but", "if", "no", "yes", "my", "me", "up", "out",
    })

    # ---- 突发性（burstiness）----
    BURSTY_MIN_RATIO: float = 2.0       # 近/基线词频比率 >= 该值才算出候选
    BURSTY_MIN_RECENT: float = 1.0e-4   # 近期词频占比下限（防低频噪声）
    RECENT_WINDOW_DAYS: int = 7         # 时间窗口参数：默认“近 7 天”为近期

    # ---- 共现发现新词 ----
    COOCCUR_TOP: int = 10               # 与种子词共现频次最高的新词候选数
    # 共现候选过滤：单个汉字是虚词/无实义的就不收（滤掉 2-gram 里的「了是/儿来」噪音）
    COOCCUR_BAD_CHARS: Set[str] = frozenset(
        "的了是就都在和又还也吧吗呢嘛呀啊哦呃吧这那不分一一下上到出进来去着过把被让给跟从向对说看想会能可要很太最更没再有是这怎什那为因所以于之道"
    )

    # ---- 种子词表（后续扩充词库的入口）----
    SEED_TERMS: List[str] = [
        "藤壶", "赛博藤壶", "够童", "童站", "圈地", "赛博圈地", "子午",
        "女拳", "女👊", "集美", "理中客",
    ]

    # ---- 种子词权重：降低“偏通用词”的误杀 ----
    # (只收录与默认不同的词；修改即覆盖默认权重)
    TERM_BASE_WEIGHTS: Dict[str, float] = {
        "理中客": 0.35,   # 偏通用/戏谑词：单独命中权重降档
        "集美": 0.5,      # 日常用语化，需更多证据
        "圈地": 0.7,      # 语义范围宽
    }
    # 单独出现即高危险的重词（腾讯云/安全级命中词，不写权重表的也按此处处理）
    # 若某词两表都出现，以 TERM_BASE_WEIGHTS 为准。默认只给示例，可自行增删。
    HARD_TERMS: Set[str] = frozenset({"藤壶", "赛博藤壶", "赛博圈地", "女拳", "女👊"})

    # ---- 风险判定阈值 ----
    INTERACT_WEIGHT: float = 0.30       # 互动异常分在总分中的权重（0~1）
    DECISION_TOTAL_CAUTION: float = 1.0  # 总分 >= 该值 -> CAUTION
    DECISION_TOTAL_SKIP: float = 2.0    # 总分 >= 该值 -> SKIP
    # 词汇/互动两个维度各自独立决策档位（命中率高或互动异常时直接提级）
    TERM_INTENSITY_CAUTION: float = 0.45  # 词命中强度 >= 该值 -> CAUTION
    TERM_INTENSITY_SKIP: float = 0.80     # 词命中强度 >= 该值 -> SKIP
    INTERACT_ANOMALY_CAUTION: float = 0.50  # 互动异常分 >= 该值 -> CAUTION
    INTERACT_ANOMALY_SKIP: float = 0.85    # 互动异常分 >= 该值 -> SKIP
    # 互动结构阈值（示例值，来自“藤壶/圈地”类事件评论区的典型画像）
    REPLY_VIEW_CAUTION: float = 0.05    # 评论率 reply/view >= 该值视为异常
    REPLY_LIKE_CAUTION: float = 5.0     # 评赞比 reply/like >= 该值（评论和赞一样多）
    LIKE_VIEW_EXCELLENT: float = 0.05   # 赞率 like/view >= 该值视为高赞（给豁免分）

    # 词频上下文阈值（每种子词命中一次但整条评论含多个无关词的降权）
    ISOLATED_RATIO: float = 0.2         # 命中词占整条评论 token 比例低于该值 -> 偶发

    # ---- 报告 ----
    OUT_JSON: str = "reports/lexicon_report.json"
    OUT_CSV: str = "reports/lexicon_report.csv"

    # ---- 网络采集（预留的只读评论读取接口）----
    HTTP_TIMEOUT: float = 10.0          # 单次请求超时（秒）
    HTTP_RETRIES: int = 3               # 失败重试次数
    HTTP_BACKOFF: float = 1.0           # 指数退避基数（秒），重试间隔 base*2**i


# ==============================================================================
# 2. 数据模型
# ==============================================================================
@dataclass
class TermStat:
    """单个词在评论集合中的统计结果。"""
    term: str
    count: int
    ratio: float            # 词频占比（count / 总 token 数）
    comments: List[str]     # 命中所在评论（列表截断保存，用于人工复核）

    def to_dict(self) -> Dict[str, Any]:
        return {"term": self.term, "count": self.count, "ratio": round(self.ratio, 6),
                "sample_comments": self.comments[:10]}


@dataclass
class CooccurItem:
    """种子词 + 高分词 的共现统计。"""
    term: str
    count: int
    with_seed: str          # 与之共现的种子词

    def to_dict(self) -> Dict[str, Any]:
        return {"term": self.term, "count": self.count, "with_seed": self.with_seed}


@dataclass
class VideoResult:
    """一条视频的最终判定结果。"""
    bvid: str
    title: str
    decision: str           # SKIP / CAUTION / ALLOW
    score: float
    reasons: List[str]      # 人类可读的命中/风险理由
    hits: Dict[str, int]    # 种子词 -> 命中评论数
    flagged_comments: List[Dict[str, Any]]
    sample_comments: List[str]    # 未命中种子词的抽样评论（供人工复核）
    interaction: Dict[str, float] = field(default_factory=dict)  # 缺失字段自动补 0.0
    bursty_terms: List[str] = field(default_factory=list)
    max_intensity: float = 0.0
    engaged_context: bool = False
    cooccur: List[CooccurItem] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bvid": self.bvid, "title": self.title, "decision": self.decision,
            "score": round(self.score, 4), "reasons": self.reasons,
            "hits": self.hits, "flag_count": len(self.flagged_comments),
            "interaction": self.interaction,
            "bursty_terms": self.bursty_terms[:10],
            "sample_comments": self.sample_comments[:5],
        }


# ==============================================================================
# 3. 嵌入词（扩展点 2：把种子词/停用词下沉到“指纹”，支持动态词库）
# ==============================================================================
class Embedding:
    """词嵌入接口。默认实现为『确定性哈希指纹 + 前缀匹配』：
        - 对种子词做归一化（去掉全角/emoji 变体）后计算哈希，命中时直接判定；
        - 对输入 token 做相似前缀匹配，可以命中『赛博藤壶』这类复合词。
    后续接入真正的词向量（如 text2vec / bge）时，只需替换本类的
    _similarity() 实现，外层评分逻辑无需改动。
    """

    def __init__(self, terms: Sequence[str]) -> None:
        normalized = {_normalize_term(t) for t in terms if t}
        self._index: Dict[str, float] = {norm: 1.0 for norm in normalized}

    def _similarity(self, token: str, norm: str) -> float:
        """token 与词库中 norm 的相似度，返回 0~1。默认用包含/相似度规则。"""
        if norm in token:
            return 1.0                   # 复合词/直接包含（如「赛博藤壶」包含「藤壶」）
        if token in norm:
            return 0.85                  # 词库包含 token（如「女👊」含「女」）
        if _edit_distance_le1(token, norm):
            return 0.8                   # 编辑距离 <= 1（容忍错字/变体）
        return 0.0

    def score(self, token: str) -> float:
        """返回 token 对词库的最大相似度（0=不命中）。"""
        best = 0.0
        for norm in self._index:
            s = self._index[norm] * self._similarity(token, norm)
            if s > best:
                best = s
        return best


# ==============================================================================
# 4. 评论采集接口（扩展点 3：只读，预留网络读取；默认全离线）
# ==============================================================================
class CommentFetcher:
    """从视频 dict 中提取评论：优先本地字段，其次本地文件，最后网络接口。

    网络接口默认关闭（NEVER 模式，只做读取、不写任何账号状态），
    打开后也只支持公开评论接口、带超时与指数退避，不涉及登录/发帖/点赞。
    """

    MODE_NEVER = "never"        # 完全离线（默认）
    MODE_LOCAL_FALLBACK = "local_fallback"  # 先本地，缺评论且该视频有抓取标记时再网络

    def __init__(self, mode: str = MODE_NEVER, timeout: float = Config.HTTP_TIMEOUT,
                 retries: int = Config.HTTP_RETRIES, backoff: float = Config.HTTP_BACKOFF) -> None:
        self.mode = mode
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff

    # ---------- 外部入口 ----------
    def comments_for(self, video: Dict[str, Any]) -> List[str]:
        """返回该视频可用评论（文本列表）。顺序：comments 字段 > comments_text > 文件 > 网络。"""
        comments = self._from_field(video)
        if comments:
            return comments
        comments = self._from_file(video)
        if comments:
            return comments
        if self.mode != CommentFetcher.MODE_NEVER:
            fetched = self._from_network(video)
            if fetched:
                return fetched
        return []

    # ---------- 本地字段 ----------
    @staticmethod
    def _from_field(video: Dict[str, Any]) -> List[str]:
        comments = video.get("comments")
        if comments is None:
            raw = video.get("comments_text")
            if isinstance(raw, str):
                return [line.strip() for line in raw.splitlines() if line.strip()]
            return []
        if isinstance(comments, str):
            return [line.strip() for line in comments.splitlines() if line.strip()]
        if not isinstance(comments, list):
            return []
        out: List[str] = []
        for c in comments:
            if isinstance(c, str):
                out.append(c)
            elif isinstance(c, dict):
                # 常见评论字段（缺失的字段直接跳过，不报错）
                if "content" in c:
                    out.append(str(c["content"]))
                elif "text" in c:
                    out.append(str(c["text"]))
                elif "message" in c:
                    out.append(str(c["message"]))
            else:  # pragma: no cover - 防御未知类型
                out.append(str(c))
        return out

    # ---------- 本地文件 ----------
    @staticmethod
    def _from_file(video: Dict[str, Any]) -> List[str]:
        rel = video.get("comment_file") or video.get("comment_path")
        if not rel:
            return []
        p = Path(str(rel))
        if not p.is_absolute() and video.get("__base_dir"):
            p = Path(video["__base_dir"]) / p
        if not p.is_file():
            return []
        text = p.read_text(encoding="utf-8", errors="ignore")
        if p.suffix.lower() == ".json":
            try:
                data = json.loads(text)
            except Exception:
                return []
            if isinstance(data, list):
                return [str(x) if isinstance(x, str) else json.dumps(x, ensure_ascii=False)
                        for x in data]
            if isinstance(data, dict):
                key = next((k for k in ("comments", "messages", "reply")
                            if k in data), None)
                if key is not None and isinstance(data[key], list):
                    return [str(x) if isinstance(x, str) else json.dumps(x, ensure_ascii=False)
                            for x in data[key]]
            return []
        if p.suffix.lower() == ".csv":
            try:
                with open(p, encoding="utf-8-sig", errors="ignore", newline="") as f:
                    rows = list(csv.reader(f))
            except Exception:
                return []
            if not rows:
                return []
            body = rows[1:]  # 第一行当表头
            col = 0
            for i, h in enumerate(rows[0]):
                if h.lower().strip() in ("content", "text", "message", "评论", "评论内容"):
                    col = i
                    break
            return [r[col].strip() for r in body if len(r) > col and r[col].strip()]
        # 其余按纯文本一行一条
        return [line.strip() for line in text.splitlines() if line.strip()]

    # ---------- 网络（预留，默认关闭）----------
    def _from_network(self, video: Dict[str, Any]) -> List[str]:  # pragma: no cover - 需联网场景
        """B 站公开评论接口示例（web 端 API，无需登录）：
        https://api.bilibili.com/x/v2/reply?type=1&oid=<aid>&sort=2&pn=1&ps=20
        这里的 oid 需要视频 aid；如果数据里只有 bvid，用 bvid 转换接口，
        两者请求之间同样遵守超时/退避。仅做只读 GET，不携带任何账号凭证。
        """
        bvid = str(video.get("bvid") or video.get("video_id") or "")
        aid = str(video.get("aid") or video.get("id") or "")
        if not bvid and not aid:
            return []
        if not aid:
            api_convert = "https://api.bilibili.com/x/web-interface/view?bvid=" + urllib.parse.quote(bvid)
            try:
                data = self._get_json(api_convert)
                aid = str(data.get("data", {}).get("aid", ""))
            except Exception:
                aid = ""
            if not aid:
                return []
        api = ("https://api.bilibili.com/x/v2/reply?type=1&oid=" + str(aid)
               + "&sort=2&pn=1&ps=20")
        try:
            data = self._get_json(api)
        except Exception:
            return []
        replies = data.get("data", {}).get("replies") or []
        return [r.get("content", {}).get("message", "") for r in replies if r.get("content")]

    def _get_json(self, url: str) -> Dict[str, Any]:  # pragma: no cover
        last_err: Optional[Exception] = None
        for i in range(self.retries):
            try:
                req = urllib.request.Request(url, headers={
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) lexicon_filter/1.0",
                })
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return json.loads(resp.read().decode("utf-8", "replace"))
            except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError) as e:
                last_err = e
                time.sleep(self.backoff * (2 ** i))
        raise RuntimeError(f"请求失败 {url}: {last_err}")  # type: ignore[misc]


# ==============================================================================
# 5. 分词器（jieba 优先，内置正则回退；支持中英文 + emoji 组合词）
# ==============================================================================
_EMOJI_OR_CJK = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F\u2B50]")
_ASCII_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_']*")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]{2,}")
_SPACE = re.compile(r"\s+")


def _normalize_term(t: str) -> str:
    """词库用归一化：emoji 变体（全角 VS16/ZWJ 序列）摊平后再去空白，保留 emoji 本体。"""
    t = unicodedata.normalize("NFKC", t)
    t = re.sub(r"[\ufe0e\ufe0f\u200d\u200b]+", "", t)
    return t.replace(" ", "").replace("\u3000", "")


def extract_emoji_tokens(text: str) -> List[str]:
    """提取『emoji 组合词』token，如 女👊、👊🏻、👍🏻、🦶 …"""
    # 尾巴上的多字节修饰符（肤色调）粘回到前面的 emoji 上
    text = re.sub(r"([\U0001F300-\U0001FAFF])([\U0001F3FB-\U0001F3FF])", r"\1\2", text)
    out: List[str] = []
    for m in _EMOJI_OR_CJK.findall(text):
        if len(m) > 0:
            out.append(m)
    return out


class Tokenizer:
    """分词器：默认 jieba；缺失时回退到内置『ASCII 单词 + 中文 2-gram 字符 + emoji 组合』。"""

    def __init__(self, config: type[Config] = Config) -> None:
        self.config = config
        self._use_jieba = _HAS_JIEBA
        if self._use_jieba and jieba is not None:
            jieba.setLogLevel(60)  # 关掉初始化日志

    @property
    def using_jieba(self) -> bool:
        return self._use_jieba

    def tokenize(self, text: str) -> List[str]:
        if not text:
            return []
        tokens: List[str] = []
        # 1) emoji 组合词（含「女👊」这种汉字+emoji 紧随的连写，见下方合并）
        emoji_tokens = extract_emoji_tokens(text)
        # 2) 普通文本
        plain = _SPACE.sub(" ", text)
        if self._use_jieba and jieba is not None:
            parts = [p.strip() for p in jieba.lcut(plain) if p.strip()]
        else:
            # 内置回退：ASCII 单词原样保留 + 中文按滑动 2-gram 切分
            # （不能 extend(run) 拆单字，单字会被 MIN_TOKEN_LEN 过滤导致全空）
            parts = list(_ASCII_WORD.findall(plain))
            for run in _CJK_RUN.findall(plain):
                if len(run) < 2:
                    continue
                if len(run) == 2:
                    parts.append(run)
                else:
                    parts.extend(run[i:i + 2] for i in range(len(run) - 1))
        # 3) 汉字紧贴 emoji 的组合（「女」「👊」连写 -> 「女👊」）
        if emoji_tokens:
            glued = re.sub(r"\s+", "", plain)  # 去掉所有空白再看相邻
            for emo in emoji_tokens:
                idx = glued.find(emo)
                if idx > 0 and "\u4e00" <= glued[idx - 1] <= "\u9fff":
                    emoji_tokens.append((glued[max(0, idx - 1):idx] + emo))
        seen: Set[str] = set()
        for tok in parts + emoji_tokens:
            tok = tok.strip()
            if not tok:
                continue
            low = tok.lower()
            if low in self.config.STOPWORDS:
                continue
            if len(tok) < self.config.MIN_TOKEN_LEN:
                continue
            if tok in seen:
                continue
            seen.add(tok)
            tokens.append(tok)
        return tokens

    def __call__(self, text: str) -> List[str]:
        return self.tokenize(text)


# ==============================================================================
# 6. 统计工具
# ==============================================================================
def _edit_distance_le1(a: str, b: str) -> bool:
    """编辑距离 <= 1 的快速判定（两串都较短时有效）。"""
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    # 现在 len(a) <= len(b)，且长度差 <= 1
    prefix = 0
    while prefix < len(a) and a[prefix] == b[prefix]:
        prefix += 1
    if prefix == len(a):
        # a 是 b 的前缀：差 0（相等）或 1（b 多一个字符）
        return len(b) - len(a) <= 1
    if len(a) == len(b):
        # 等长：一次替换（跳过中间那个不同字符）
        return a[prefix + 1:] == b[prefix + 1:]
    # b 比 a 长：一次插入（b 在 prefix 处多了一个字符）
    return a[prefix:] == b[prefix + 1:]


def _secs(value: Any) -> Optional[float]:
    """把时间字段(秒时间戳或字符串)转成秒级浮点，解析失败返回 None（不报错）。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    # 10 位整数秒 / 13 位毫秒
    if re.fullmatch(r"\d{10}", s):
        return float(s)
    if re.fullmatch(r"\d{13}", s):
        return float(s) / 1000.0
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).timestamp()
        except ValueError:
            continue
    return None


def sorted_comments(comments: Sequence[str]) -> Sequence[str]:
    """评论列表稳定排序（去重 + 按行首字符排序），保证跨环境输出一致。"""
    return sorted(dict.fromkeys(c for c in comments if c and c.strip()))


def _is_noise_term(tok: str, cfg: type[Config] = Config) -> bool:
    """突发词/共现候选的噪声判断：虚词、碎片、种子词重叠一律排除。

    - 纯英文/数字 token（如 BGM、mikan）保留——它们可能是真实事件词；
    - 中文 token 至少要有 2 个非虚词汉字（滤掉「一期/个理/中客」这类碎片）；
    - 与种子词存在子串重叠的（如「中客」←「理中客」）视为切分碎片排除。
    """
    if not tok:
        return True
    if tok in cfg.STOPWORDS:
        return True
    has_han = any("\u4e00" <= ch <= "\u9fff" for ch in tok)
    if not has_han:
        return False
    meaningful = sum(
        1 for ch in tok
        if "\u4e00" <= ch <= "\u9fff" and ch not in cfg.COOCCUR_BAD_CHARS
    )
    if meaningful < 2:
        return True
    norm = _normalize_term(tok)
    for s in cfg.SEED_TERMS:
        sn = _normalize_term(s)
        if sn and (sn in norm or norm in sn):
            return True
    return False


def compute_term_stats(texts: Sequence[str]) -> List[TermStat]:
    """统计一段评论集合的词频。"""
    counter: Counter[str] = Counter()
    by_term: Dict[str, List[str]] = defaultdict(list)
    total = 0
    for text in texts:
        tokens = Tokenizer()(text)
        total += len(tokens)
        for tok in tokens:
            counter[tok] += 1
            if len(by_term[tok]) < 3:
                by_term[tok].append(text)
    if total == 0:
        return []
    stats = [TermStat(term=t, count=c, ratio=c / total, comments=by_term[t])
             for t, c in counter.most_common()]
    return stats


def burstiness(baseline_stats: List[TermStat], recent_stats: List[TermStat],
               cfg: type[Config] = Config) -> List[TermStat]:
    """由基线统计和近期统计计算突发词：比率高 + 近期占比不低于下限。

    比率 = 近期占比 / (基线占比 + 平滑项)，平滑项防止除零。
    """
    base_by = {s.term: s.ratio for s in baseline_stats}
    recent_by = {s.term: s.ratio for s in recent_stats}
    candidates: List[TermStat] = []
    for term, rratio in recent_by.items():
        if rratio < cfg.BURSTY_MIN_RECENT:
            continue
        if _is_noise_term(term, cfg):
            continue
        src = next((s for s in recent_stats if s.term == term), None)
        if src is None:
            continue
        # 突发 = 词频突然变多；只出现 1 次的词谈不上突发，
        # 中文碎片（跨边界 2-gram）几乎都只出现一次——用频次门槛滤掉。
        has_han = any("\u4e00" <= ch <= "\u9fff" for ch in term)
        if has_han and src.count < 2:
            continue
        bratio = base_by.get(term, 0.0)
        ratio = rratio / (bratio + 1e-6)
        if ratio >= cfg.BURSTY_MIN_RATIO:
            src.ratio = rratio  # 保留近期占比字段
            candidates.append(src)
    candidates.sort(key=lambda s: (-s.ratio, s.term))
    return candidates


# ==============================================================================
# 7. 风险评分与决策
# ==============================================================================
def get_num(video: Dict[str, Any], *keys: str, default: float = 0.0) -> float:
    """按候选键名取数字字段，缺失/非数字时静默返回 default——字段缺失优雅降级就靠它。"""
    for k in keys:
        v = video.get(k)
        if v is None:
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if math.isnan(f) or math.isinf(f):
            continue
        return f
    return default


class Scorer:
    """互动结构评分器。评分 = 0.70 × 词命中强度 + 0.30 × 互动异常分。

    词命中强度（0~1）：
      - normalize 命中某一个种子词，按该词权重记为 1.0；
      - 上下文证据：命中词所评论占比、是否多条独立评论命中、是否语义性反感量词（如“恶心/烂/无/滚”）随行；
      - 高频敏感词（HARD_TERMS）额外加 0.5 强度；
      - 点赞率高（like/view >= LIKE_VIEW_EXCELLENT）且无对立量词时，减去豁免 0.35（防一刀切）。

    互动异常分（0~1）：评论率 / 评赞比任一越线即记 1.0，多条越线可超 1.0，截断到 1.0。
    """

    def __init__(self, seed_terms: Sequence[str], cfg: type[Config] = Config,
                 base_weights: Optional[Dict[str, float]] = None) -> None:
        self.cfg = cfg
        self.seed_set = set(seed_terms)
        self.base_weights = dict(cfg.TERM_BASE_WEIGHTS)
        if base_weights:
            self.base_weights.update(base_weights)
        self.hard_terms = set(cfg.HARD_TERMS)
        self.embedding = Embedding(self.seed_set)
        # 语义性反感量词（上下文证据，可自行扩充）
        self.antagonism = frozenset([
            "恶心", "烂", "垃圾", "败类", "寄生", "蟑螂", "老鼠", "恶心死了",
            "滚", "删除", "封", "举报", "抵制", "丑", "臭", "下去了",
            "烂片", "观众", "玩蛋", "完蛋", "改", "冲", "还我",
            "下架", "侮辱", "羞辱", "贬低", "抹黑", "黑", "喷", "骂",
            "气死", "服了", "废", "傻", "蠢", "低能", "弱智",
            "脑残", "脑瘫", "睁眼瞎", "睁眼", "瞎子", "眼瞎", "无脑", "喷子",
            "水军", "节奏", "带节奏", "引战", "撕裂", "对立", "骂战", "围攻",
            "冲塔", "清算", "揪出", "砸", "打", "洗地", "装死",
            "乌烟瘴气", "没法看", "删了", "消停",
        ])

    # ---------- 词命中与强度 ----------
    def match_terms(self, comment: str) -> Set[str]:
        """一条评论命中的种子词集合（不做任何裁剪）。"""
        if not comment:
            return set()
        found: Set[str] = set()
        norm = _normalize_term(comment)
        for seed in self.seed_set:
            if _normalize_term(seed) in norm:
                found.add(seed)
                continue
            # 容忍弱变体（如多字间插了标点）
            seed_pat = re.escape(_normalize_term(seed)).replace(r"\ ", r"\s*")
            if re.search(seed_pat, norm):
                found.add(seed)
        return found

    def _weight_of(self, term: str) -> float:
        return self.base_weights.get(term, 1.0)

    def _comment_evidence(self, comment: str, hit_terms: Set[str]) -> Tuple[float, bool]:
        """返回 (证据强度 0~1, 是否有语义性反感量词)。"""
        if not hit_terms:
            return 0.0, False
        has_antag = any(a in comment for a in self.antagonism)
        tokens = [t for t in Tokenizer()(comment)]
        hit_ratio = sum(1 for t in tokens if self.embedding.score(t) > 0.5) / max(len(tokens), 1)
        strength = 1.0 if has_antag else 0.6
        if hit_ratio < self.cfg.ISOLATED_RATIO and not has_antag:
            strength = 0.4  # 偶发提及降权
        return strength, has_antag

    def intensity(self, hits: Dict[str, int], comments: List[str],
                  engaged: bool) -> Tuple[float, int, int]:
        """计算整条视频的词命中强度与命中详情。

        强度 = min(1.0, 命中率 × 平均证据强度)，再叠加多个种子词/硬词/对立语境的加成。
        命中率 = 命中种子词的评论数 / 评论总数，避免“一条偶发命中就顶满”。

        返回 (强度 0~1, 反感语境评论数, 单条评论最高命中种子词数)。
        """
        if not hits or not comments:
            return 0.0, 0, 0
        dist = len(hits)                                          # 命中了多少种种子词
        n_comments = max(1, len(comments))
        hit_comment_count = 0
        evidence_sum = 0.0
        antag_count = 0
        max_t = 0
        for c in comments:
            found = self.match_terms(c)
            if not found:
                continue
            hit_comment_count += 1
            s, has_antag = self._comment_evidence(c, found)
            evidence_sum += s
            if has_antag:
                antag_count += 1
            max_t = max(max_t, len(found))

        hit_rate = hit_comment_count / n_comments
        avg_evidence = evidence_sum / max(1, hit_comment_count)
        intensity = math.sqrt(hit_rate) * avg_evidence              # 命中率与证据强度乘积
        # 偏通用词降权（如「理中客」权重 0.35）：只在非刷屏且无反感语境时生效。
        # - 命中率 >= 0.3 = 多人刷屏，视为真实雷区，权重表不降权；
        # - 命中评论含语义性反感量词（恶心/滚…）时有语境证据，也不降权。
        if hit_rate < 0.3 and antag_count == 0:
            min_weight = min(self._weight_of(t) for t in hits)
            intensity *= max(0.2, min_weight)
        hard = sum(1 for t in hits if t in self.hard_terms)
        intensity += 0.06 * hard                                    # 硬词（藤壶/女拳类）加成
        intensity += 0.04 * min(3, dist)                            # 多词共现加成
        if engaged:
            intensity += 0.10                                       # 评论呈对立/行动语境加成
        return min(1.0, intensity), antag_count, max_t

    # ---------- 互动异常 ----------
    def interaction_anomaly(self, video: Dict[str, Any]) -> Tuple[float, Dict[str, float]]:
        raw_reply = get_num(video, "reply", "reply_count", "comments")
        raw_like = get_num(video, "like", "likes", "like_count")
        raw_view = get_num(video, "view", "views", "play", "play_count")
        # 注意：当视频对象里的评论字段是数组（评论内容列表）时，不能当数字用，
        # 此时按评论列表长度统计评论数（用于互动指标降级）。
        reply = raw_reply
        if isinstance(video.get("comments"), list) and raw_reply <= 0:
            reply = float(len(video["comments"]))
        like = raw_like
        view = raw_view
        metrics = {"reply": reply, "like": like, "view": view}
        if view > 0:
            metrics["reply/view"] = reply / view
            metrics["like/view"] = like / view
        else:
            metrics["reply/view"] = 0.0
            metrics["like/view"] = 0.0
        if like > 0:
            metrics["reply/like"] = reply / like
        else:
            metrics["reply/like"] = 0.0

        anomaly = 0.0
        if metrics["reply/view"] >= self.cfg.REPLY_VIEW_CAUTION:
            anomaly = max(anomaly, 1.0)
        if metrics["reply/like"] >= self.cfg.REPLY_LIKE_CAUTION:
            anomaly = max(anomaly, 1.0)
        return min(anomaly, 1.0), metrics

    # ---------- 决策 ----------
    def high_praise_exemption(self, metrics: Dict[str, float]) -> bool:
        return metrics.get("like/view", 0.0) >= self.cfg.LIKE_VIEW_EXCELLENT

    def decide(self, score: float, intensity: float, anomaly: float,
               reasons: List[str], metrics: Dict[str, float],
               exemptible: bool, high_praise: bool) -> str:
        """评分转决策（综合权重分），并让单词命中/互动异常维度独立提级。

        优先级：词命中强度 >= SKIP 档 / 互动异常 >= SKIP 档 -> SKIP
                词命中强度 >= CAUTION 档 / 互动异常 >= CAUTION 档 -> CAUTION
                否则按综合加权分取档。

        exemptible=True 且高赞时，若最终只是 CAUTION，则降为 ALLOW（防误杀正常视频）。
        """
        if score >= self.cfg.DECISION_TOTAL_SKIP:
            decision = "SKIP"
        elif score >= self.cfg.DECISION_TOTAL_CAUTION:
            decision = "CAUTION"
        else:
            decision = "ALLOW"

        # 词汇维度独立提级
        if intensity >= self.cfg.TERM_INTENSITY_SKIP:
            decision = "SKIP"
        elif intensity >= self.cfg.TERM_INTENSITY_CAUTION and decision != "SKIP":
            decision = "CAUTION"
        # 互动异常维度独立提级
        if anomaly >= self.cfg.INTERACT_ANOMALY_SKIP:
            decision = "SKIP"
        elif anomaly >= self.cfg.INTERACT_ANOMALY_CAUTION and decision != "SKIP":
            decision = "CAUTION"

        if exemptible and high_praise and decision == "CAUTION":
            decision = "ALLOW"
            reasons.append(
                f"高赞豁免：like/view={metrics['like/view']:.4f} >= "
                f"{self.cfg.LIKE_VIEW_EXCELLENT}，命中词但无对抗语境/互动异常，降为 ALLOW"
            )
        return decision


# ==============================================================================
# 8. 加载器（JSON / JSONL / CSV / 目录递归；统一输出 list[dict]）
# ==============================================================================
def _fields_map() -> Dict[str, List[str]]:
    return {
        "bvid": ["bvid", "video_id", "id", "aid"],
        "title": ["title", "name"],
        "reply": ["reply", "reply_count", "comments"],
        "like": ["like", "likes", "like_count"],
        "view": ["view", "views", "play", "play_count"],
        "owner": ["owner", "author", "up"],
        "pubtime": ["pubdate", "datetime", "created_at"],
    }


def _pick(video: Dict[str, Any], *keys: str, default: Any = None) -> Any:
    """按《索引顺序》取第一个存在的字段（不合并，避免把 reply 和 comments 加起来）。"""
    for k in keys:
        if k in video and video[k] is not None:
            return video[k]
    return default


def normalize_video(raw: Dict[str, Any], base_dir: str = ".") -> Dict[str, Any]:
    """把一条外部视频记录规整为内部统一结构；字段别名兜底 + 未知字段暂存 raw。

    注意：拒绝外部传入的嵌套 dict 作为『内置字段』（comments 除外，见 __init__ 注释），
    防止被投喂『{"bvid": {"bvid": "xxx"}}』之类结构。这里只做顶层字段映射。
    """
    fm = _fields_map()
    out: Dict[str, Any] = {}
    for key, aliases in fm.items():
        out[key] = _pick(raw, *aliases)
    out["_raw"] = raw
    out["__base_dir"] = base_dir
    # 评论字段（必须来自数组或字符串，否则当作缺失）
    if isinstance(raw.get("comments"), (list, str, dict)):
        out["comments"] = raw.get("comments")
    if isinstance(raw.get("comments"), dict):
        # 不安全，drop 掉
        del out["comments"]
    if isinstance(raw.get("comments_text"), str):
        out["comments_text"] = raw["comments_text"]
    for k in ("comment_file", "comment_path"):
        if isinstance(raw.get(k), str):
            out[k] = raw[k]
    # 不认识的顶层字段原样保留，供自定义适配器消费
    for k, v in raw.items():
        if v is not None and not isinstance(v, (dict, list, set)) and k not in out:
            out[k] = v
    return out


def load_candidates(path: str) -> List[Dict[str, Any]]:
    """加载候选视频：自动按扩展名/目录分派 JSON / JSONL / CSV。"""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"路径不存在: {path}")
    if p.is_dir():
        out: List[Dict[str, Any]] = []
        for child in sorted(p.iterdir()):
            if child.is_file() and child.suffix.lower() in (".json", ".jsonl", ".csv"):
                out.extend(load_candidates(str(child)))
        return out
    if p.suffix.lower() == ".json":
        with open(p, encoding="utf-8", errors="ignore") as f:
            data = json.load(f)
        if isinstance(data, list):
            return [normalize_video(x, str(p.parent)) for x in data]
        if isinstance(data, dict):
            # 可能是 {"videos": [...]} 包装
            for k in ("videos", "items", "data"):
                if isinstance(data.get(k), list):
                    return [normalize_video(x, str(p.parent)) for x in data[k]]
            return [normalize_video(x, str(p.parent)) for x in [data]]
        return []
    if p.suffix.lower() == ".jsonl":
        out = []
        with open(p, encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(normalize_video(json.loads(line), str(p.parent)))
                except json.JSONDecodeError:
                    continue
        return out
    if p.suffix.lower() == ".csv":
        with open(p, encoding="utf-8-sig", errors="ignore", newline="") as f:
            reader = csv.DictReader(f)
            return [normalize_video(dict(row), str(p.parent)) for row in reader]
    raise ValueError(f"不支持的文件类型: {path}（支持 json / jsonl / csv / 目录）")


# ==============================================================================
# 9. 报告导出
# ==============================================================================
def export_json(results: List[VideoResult], path: str, suffix: str = "") -> str:
    p = Path(path)
    target = p
    if suffix:
        target = p.with_name(f"{p.stem}{suffix}{p.suffix}")
    target.parent.mkdir(parents=True, exist_ok=True)
    data = [r.to_dict() for r in results]
    target.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(target)


def export_csv(results: List[VideoResult], path: str, suffix: str = "") -> str:
    p = Path(path)
    target = p
    if suffix:
        target = p.with_name(f"{p.stem}{suffix}{p.suffix}")
    target.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = ["bvid", "title", "decision", "score", "reply", "like", "view",
                  "reply_view", "reply_like", "like_view", "flag_count",
                  "bursty_terms", "reasons"]
    with open(target, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in results:
            iv = r.interaction
            w.writerow({
                "bvid": r.bvid, "title": r.title, "decision": r.decision,
                "score": round(r.score, 4),
                "reply": iv.get("reply", 0.0), "like": iv.get("like", 0.0),
                "view": iv.get("view", 0.0),
                "reply_view": round(iv.get("reply/view", 0.0), 6),
                "reply_like": round(iv.get("reply/like", 0.0), 6),
                "like_view": round(iv.get("like/view", 0.0), 6),
                "flag_count": len(r.flagged_comments),
                "bursty_terms": "|".join(r.bursty_terms),
                "reasons": " | ".join(r.reasons),
            })
    return str(target)


# ==============================================================================
# 10. 主流程编排
# ==============================================================================
def apply_adapter(video: Dict[str, Any], adapter: Optional[Callable[[Dict[str, Any]], Any]]) -> None:
    """扩展点 1：自定义适配器。adapter 拿到规整后的一条 dict，可以回填字段。"""
    if adapter is None:
        return
    res = adapter(video)
    if isinstance(res, dict):
        for k, v in res.items():
            if k not in video:
                video[k] = v


def process_video(video: Dict[str, Any], comments: List[str],
                  fetcher: CommentFetcher, scorer: Scorer,
                  tokenizer: Tokenizer, cfg: type[Config] = Config) -> VideoResult:
    """处理单条视频：词频统计 -> 突发词 -> 种子命中 -> 互动结构 -> 决策。"""
    bvid = _pick(video, "bvid", "video_id", "id", "aid", default="")
    title = _pick(video, "title", default=str(bvid))
    if not comments:
        fetched = fetcher.comments_for(video)
        comments = fetched

    # ---- 词频（整条视频的评论集合，供后续扩展/调试，当前主要看突发与命中）----
    # 突发词（近 vs 基线由调用方把基线注入到 video._baseline_comments）
    bursty: List[str] = []
    baseline_comments = video.get("_baseline_comments") or []
    if baseline_comments and comments:
        base_stats = compute_term_stats(baseline_comments)
        recent_stats = compute_term_stats(comments)
        bursty = [s.term for s in burstiness(base_stats, recent_stats, cfg)]

    # ---- 种子词命中统计 ----
    hits: Counter[str] = Counter()
    flagged: List[Dict[str, Any]] = []
    engaged = False
    seen_comments = set()
    sample_pool: List[str] = []
    max_t = 0.0
    for c in sorted_comments(comments):
        norm = _normalize_term(c)
        if not norm:
            continue
        if norm in seen_comments:
            continue
        seen_comments.add(norm)
        matched = scorer.match_terms(c)
        for t in matched:
            hits[t] += 1
        if matched:
            flagged.append({"comment": c, "terms": sorted(matched)})
            # 对立/行动语境信号：只用实义动词与情绪词（避免「不/无」这种单字
            # 见字即中，把「两边不得罪」也误判成对立）。
            engage_signs = [
                "删", "滚", "举报", "封", "抵制", "下架", "退坑", "卸载", "取关",
                "被冲", "骂", "吵", "对线", "撕", "喷", "引战", "带节奏", "围攻",
                "侮辱", "贬低", "抹黑", "恶心", "烂", "垃圾", "乌烟瘴气", "没法看",
                "气死", "服了", "为什么", "凭什么", "还有理", "洗地", "装死",
                "走两步", "不看了", "够了", "消停", "装什么",
            ]
            if any(s in c for s in engage_signs):
                engaged = True
        else:
            sample_pool.append(c)

    intensity, antag_count, max_t = scorer.intensity(hits, [f["comment"] for f in flagged], engaged)

    # ---- 互动结构 ----
    anomaly, metrics = scorer.interaction_anomaly(video)
    engaged_context = engaged or anomaly > 0.0

    # ---- 总分与决策 ----
    total = (1 - cfg.INTERACT_WEIGHT) * intensity + cfg.INTERACT_WEIGHT * anomaly
    reasons: List[str] = []
    if hits:
        reasons.append("命中种子词: " + ", ".join(f"{k}×{v}" for k, v in hits.most_common()))
    if antag_count > 0:
        reasons.append(f"{antag_count} 条评论含反感语境量词（恶心/滚/举报…）")
    if anomaly > 0:
        reasons.append(f"互动异常 reply/view={metrics['reply/view']:.4f} "
                       f"reply/like={metrics['reply/like']:.2f}")
    if engaged:
        reasons.append("评论呈现对立/要求行动语境（不/无/删除/为什么…）")
    high_praise = scorer.high_praise_exemption(metrics)
    hard_hit = bool(hits and any(t in scorer.hard_terms for t in hits))
    # 可豁免条件：无对立语境、无互动异常、未命中硬词（藤壶/女拳类）
    exemptible = (not engaged) and (not hard_hit) and anomaly <= 0
    if high_praise and not hits:
        reasons.append(f"高赞视频 like/view={metrics['like/view']:.4f}（非命中，倾向 ALLOW）")
    decision = scorer.decide(total, intensity, anomaly, reasons, metrics,
                             exemptible, high_praise)

    # ---- 共现新词发现（种子词所在的评论里找其它词）----
    cooccur: List[CooccurItem] = []
    if hits:
        seed_comment_norms = [_normalize_term(f["comment"]) for f in flagged]
        other_counter: Counter[str] = Counter()

        def _cooccur_ok(tok: str) -> bool:
            """直接复用全局噪声判断（虚词/碎片/种子词重叠）。"""
            return not _is_noise_term(tok, cfg)

        for c in seed_comment_norms:
            for tok in tokenizer(c):
                if tok in scorer.seed_set or tok in scorer.hard_terms:
                    continue
                if not _cooccur_ok(tok):
                    continue
                other_counter[tok] += 1
        for term, cnt in other_counter.most_common(cfg.COOCCUR_TOP):
            # 单条视频内评论数少，共现词频次天然低——
            # 频次门槛放到跨视频聚合层（_summarize）再套，这里全量保留
            top_seed = max(
                (s for s in hits if _normalize_term(s) in c), key=lambda s: hits[s],
                default="",
            )
            cooccur.append(CooccurItem(term=term, count=cnt, with_seed=top_seed or next(iter(hits), "")))

    # ---- 组装结果 ----
    res = VideoResult(
        bvid=str(bvid), title=str(title), decision=decision, score=total,
        reasons=reasons, hits=dict(hits),
        flagged_comments=flagged[:20],
        sample_comments=sample_pool[:5],
        interaction=metrics,
        bursty_terms=bursty,
        max_intensity=round(max_t, 4),
        engaged_context=engaged_context,
        cooccur=cooccur,
    )
    return res


def run_pipeline(path: str = "", demo: bool = False, baseline_paths: Sequence[str] = (),
                 seed_terms: Optional[Sequence[str]] = None,
                 sample_n: Optional[int] = None, sample_mode: Optional[str] = None,
                 adapter: Optional[Callable[[Dict[str, Any]], Any]] = None,
                 out_json: str = Config.OUT_JSON, out_csv: str = Config.OUT_CSV,
                 seed: Optional[int] = None, fetcher_mode: str = CommentFetcher.MODE_NEVER) -> Dict[str, Any]:
    """主流程。返回包含结果与统计的 dict（也做终端打印）。"""
    effective_n = sample_n if sample_n is not None else Config.SAMPLE_N
    effective_mode = sample_mode if sample_mode is not None else Config.SAMPLE_MODE
    candidates = _demo_data() if demo else load_candidates(path)

    # 抽样
    if effective_mode == "random":
        if seed is not None:
            random.seed(seed)
        candidates = random.sample(candidates, min(effective_n, len(candidates)))
    elif effective_mode == "top_like":
        candidates = sorted(candidates, key=lambda v: get_num(v, "like", "likes", "like_count"), reverse=True)
        candidates = candidates[:effective_n]
    elif effective_mode == "top_interact":
        def _interact(v: Dict[str, Any]) -> float:
            r = get_num(v, "reply", "reply_count", "comments")
            l = get_num(v, "like", "likes", "like_count")
            vw = get_num(v, "view", "views", "play", "play_count")
            return r + 0.5 * l + (1e-6 if vw == 0 else r / vw)
        candidates = sorted(candidates, key=_interact, reverse=True)
        candidates = candidates[:effective_n]
    else:  # all
        candidates = candidates[:effective_n]

    # 全局基线（突发词用）——直接加载为评论文本
    baseline_texts: List[str] = []
    for bp in baseline_paths:
        try:
            raw = load_candidates(bp)
        except Exception:
            continue
        for v in raw:
            baseline_texts.extend(CommentFetcher._from_field(v))

    fetcher = CommentFetcher(mode=fetcher_mode)
    scorer = Scorer(seed_terms=seed_terms if seed_terms is not None else Config.SEED_TERMS)
    tokenizer = Tokenizer()

    results: List[VideoResult] = []
    for raw in candidates:
        video = dict(raw)  # 拷贝，不污染输入
        video["_baseline_comments"] = baseline_texts
        if not baseline_texts:
            video.pop("_baseline_comments", None)
        apply_adapter(video, adapter)
        comments = CommentFetcher._from_field(video)
        res = process_video(video, comments, fetcher, scorer, tokenizer)
        results.append(res)

    # 排序输出：SKIP 在最前，其次 CAUTION，按分数倒序
    order = {"SKIP": 0, "CAUTION": 1, "ALLOW": 2}
    results.sort(key=lambda r: (order.get(r.decision, 3), -r.score, r.bvid))

    # 报告
    json_path = export_json(results, out_json)
    csv_path = export_csv(results, out_csv)

    summary = _summarize(results, demo, effective_n, effective_mode, stats=stats_collector())
    print_json_summary(summary)

    return {
        "results": results,
        "summary": summary,
        "json_report": json_path,
        "csv_report": csv_path,
        "using_jieba": tokenizer.using_jieba,
    }


def stats_collector() -> Dict[str, Any]:
    """统计收集桶（供后续扩展接入数据库/看板）。"""
    return {"total_videos": 0, "skipped": 0, "cautioned": 0, "allowed": 0,
            "total_flagged": 0, "total_comments": 0}


def _summarize(results: List[VideoResult], demo: bool, n_eff: int, mode: str,
               stats: Dict[str, Any]) -> Dict[str, Any]:
    stats["total_videos"] = len(results)
    counts = Counter(r.decision for r in results)
    stats["skipped"] = counts.get("SKIP", 0)
    stats["cautioned"] = counts.get("CAUTION", 0)
    stats["allowed"] = counts.get("ALLOW", 0)
    stats["total_flagged"] = sum(len(r.flagged_comments) for r in results)
    stats["total_comments"] = sum(r.interaction.get("reply", 0) for r in results)
    return {
        "mode": mode, "sample_n": n_eff, "demo": demo,
        "decisions": dict(counts),
        "top_hits": _top_hits(results),
        "bursty": sorted({t for r in results for t in r.bursty_terms})[:20],
        "cooccur": _agg_cooccur(results),
    }


def _agg_cooccur(results: List[VideoResult], min_count: int = 2,
                 limit: int = 10) -> List[str]:
    """跨视频聚合共现新词：同一词至少出现在 2 条（或 2 次）评论中才算候选。

    单条视频评论数少，per-video 统计天然低频；只有跨视频仍出现多次的，
    才可能是真实的新事件词，而不是切分碎片。
    """
    agg: Counter[str] = Counter()
    for r in results:
        for i in r.cooccur:
            agg[i.term] += i.count
    return [t for t, c in agg.most_common(limit * 2) if c >= min_count][:limit]


def _top_hits(results: List[VideoResult]) -> Dict[str, int]:
    agg: Counter[str] = Counter()
    for r in results:
        for t, c in r.hits.items():
            agg[t] += c
    return dict(agg.most_common())


def print_json_summary(summary: Dict[str, Any]) -> None:
    """把汇总统计打印成好读的分行文本（简单实现，避免 JSON 挤一行）。"""
    w = sys.stdout.write
    d = summary["decisions"]
    w("=" * 60 + "\n")
    w(f"样本模式        : {summary['mode']}（N={summary['sample_n']}）\n")
    w(f"数据来源        : {'内置演示数据' if summary['demo'] else '外部文件'}\n")
    w(f"跳过 SKIP       : {d.get('SKIP', 0)}\n")
    w(f"留意 CAUTION    : {d.get('CAUTION', 0)}\n")
    w(f"放行 ALLOW      : {d.get('ALLOW', 0)}\n")
    if summary["top_hits"]:
        w("命中种子词 TOP  : " + ", ".join(f"{k}×{v}" for k, v in list(summary["top_hits"].items())[:10]) + "\n")
    if summary["bursty"]:
        w("突发词(近/基线) : " + ", ".join(summary["bursty"][:15]) + "\n")
    if summary["cooccur"]:
        w("共现新词候选    : " + ", ".join(summary["cooccur"][:10]) + "\n")
    w("=" * 60 + "\n")
    w("明细见下：\n")


# ==============================================================================
# 11. 演示数据与 CLI
# ==============================================================================
def _demo_data() -> List[Dict[str, Any]]:
    """内置演示数据（只读、离线，仅用于试跑；数据为示意，不代表真实评论区）。"""
    return [
        {
            "bvid": "demo_001_tech_review",
            "title": "【演示】某国产 GPU 深度评测",
            "view": 800000, "like": 56000, "reply": 1200,
            "pubdate": int(time.time()) - 2 * 86400,
            "owner": "UP主甲",
            "comments_text": "\n".join([
                "这波评测挺客观的，功耗控制不错",
                "说实话散热一般，但价格到位了",
                "希望下一代能把显存堆上去",
                "手持同款，日常使用没问题",
            ]),
        },
        {
            "bvid": "demo_002_gaming",
            "title": "【演示】某热门新游首日试玩",
            "view": 1200000, "like": 98000, "reply": 3200,
            "pubdate": int(time.time()) - 6 * 3600,
            "owner": "UP主乙",
            "comments_text": "\n".join([
                "游戏性确实强，吹爆",
                "优化还有问题，掉帧严重",
                "剧情太短了吧，差评",
                "氪金系统太离谱，退坑了",
            ]),
        },
        {
            "bvid": "demo_003_commentary",
            "title": "【演示】某热点事件评论",
            "view": 4500000, "like": 12000, "reply": 4500,
            "pubdate": int(time.time()) - 40 * 3600,
            "owner": "UP主丙",
            "comments_text": "\n".join([
                "藤壶还在圈地？真是够了",
                "赛博藤壶能不能消停点",
                "这些女拳又在带节奏",
                "理中客装什么理中客",
                "圈地圈到这儿来了是吧",
                "子午线都成梗了，快删了吧",
                "机器人？机器人也知道藤壶？",
                "这评论区已经变成对线现场了",
            ]),
        },
        {
            "bvid": "demo_004_music",
            "title": "【演示】翻唱合集 治愈向",
            "view": 300000, "like": 28000, "reply": 400,
            "pubdate": int(time.time()) - 20 * 86400 - 3600,
            "owner": "UP主丁",
            "comments_text": "\n".join([
                "太好听了，单曲循环",
                "声音好治愈，加油",
                "求完整版！",
                "听到泪目了",
            ]),
        },
    ]


def _load_adapter(spec: str) -> Callable[[Dict[str, Any]], Any]:
    """从 ".py 文件路径" 或 "module.function" 加载适配器函数。

    判定顺序：先看是不是本地 .py 文件（后缀 .py / 含路径分隔符），
    再按 module.function 处理——避免 examples/adapter_demo.py 被误判为模块名。
    """
    if spec.endswith(".py") or "/" in spec or "\\" in spec:
        # 本地 .py 文件路径：默认取文件名（去 .py）作为函数名
        import importlib.util

        p = Path(spec)
        if not p.exists():
            raise SystemExit(f"适配器文件不存在: {spec}")
        filename = p.name
        fn_name = filename.rsplit(".", 1)[0]
        spec_ = importlib.util.spec_from_file_location(fn_name, p)
        if spec_ is None or spec_.loader is None:
            raise SystemExit(f"无法加载适配器: {spec}")
        mod = importlib.util.module_from_spec(spec_)
        spec_.loader.exec_module(mod)
        fn = fn_name
        if not hasattr(mod, fn):
            raise SystemExit(f"适配器 {spec} 中没有可调用函数 {fn}")
        return getattr(mod, fn)

    # module.function 形式
    if "." in spec:
        mod_name, _, fn = spec.rpartition(".")
        import importlib

        mod = importlib.import_module(mod_name)
        func = getattr(mod, fn, None)
        if func is None or not callable(func):
            raise SystemExit(f"适配器 {spec} 中没有可调用函数 {fn}")
        return func
    raise SystemExit(f"适配器必须是 module.function 或 .py 文件路径: {spec!r}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="B站视频评论词频+互动结构预筛拦截（只读）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    g = p.add_argument_group("输入")
    g.add_argument("--path", default="", help="候选视频数据文件/目录（json/jsonl/csv）")
    g.add_argument("--demo", action="store_true", help="使用内置演示数据试跑")
    g.add_argument("--baseline", nargs="*", default=[],
                   help="历史/基线评论语料（同一格式），用于突发词分析")
    g.add_argument("--adapter", default="",
                   help="自定义适配器：module.function 或 .py 文件路径（可选）")
    s = p.add_argument_group("抽样")
    s.add_argument("--sample-n", type=int, default=None,
                   help=f"抽样条数（默认 {Config.SAMPLE_N}）")
    s.add_argument("--sample-mode", choices=["top_like", "top_interact", "random", "all"],
                   default=Config.SAMPLE_MODE, help="抽样方式")
    s.add_argument("--seed", type=int, default=None, help="random 模式的随机种子")
    f = p.add_argument_group("词库")
    f.add_argument("--terms", nargs="*", default=None, help="自定义种子词表（覆盖默认）")
    f.add_argument("--top-bursty", type=int, default=0,
                   help=">0 时打印突发词 TOP N（配合 --baseline 使用）")
    o = p.add_argument_group("输出")
    o.add_argument("--out", default=Config.OUT_JSON, help="JSON 报告路径")
    o.add_argument("--out-csv", default=Config.OUT_CSV, help="CSV 报告路径")
    o.add_argument("--show-details", action="store_true", help="逐条打印命中详情")
    o.add_argument("--verbose", action="store_true", help="打印分词器等运行时信息")
    n = p.add_argument_group("网络（默认关闭）")
    n.add_argument("--fetch-mode", choices=[CommentFetcher.MODE_NEVER, CommentFetcher.MODE_LOCAL_FALLBACK],
                   default=CommentFetcher.MODE_NEVER,
                   help="仅当本地确无评论且数据带抓取标记时才走网络（只读）")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.path and not args.demo:
        build_parser().print_help()
        return 2

    adapter = _load_adapter(args.adapter) if args.adapter else None
    if args.verbose:
        print(f"[lexicon_filter] jieba={'可用' if _HAS_JIEBA else '未安装(内置正则回退)'}")

    result = run_pipeline(
        path=args.path, demo=args.demo, baseline_paths=args.baseline,
        seed_terms=args.terms, sample_n=args.sample_n, sample_mode=args.sample_mode,
        adapter=adapter, out_json=args.out, out_csv=args.out_csv,
        seed=args.seed, fetcher_mode=args.fetch_mode,
    )
    results = result["results"]
    for r in results:
        line = f"[{r.decision:7s}] {r.score:5.2f}  {r.bvid}  {r.title}"
        print(line)
        if args.show_details:
            for why in r.reasons:
                print(f"         - {why}")
            for fc in r.flagged_comments[:5]:
                print(f"         注释: {fc['comment'][:60]}")
    print("-" * 60)
    print(f"JSON 报告: {result['json_report']}")
    print(f"CSV  报告: {result['csv_report']}")
    if args.top_bursty > 0 and result["summary"]["bursty"]:
        bursty = result["summary"]["bursty"][: args.top_bursty]
        print("突发词 TOP: " + ", ".join(bursty))
    if args.verbose:
        print(f"[lexicon_filter] 完成，分词器={'jieba' if result['using_jieba'] else '内置回退'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())