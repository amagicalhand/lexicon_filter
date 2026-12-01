"""示例适配器：把 dict / json 行转换为脚本认识的统一结构。

用法:
    python3 scripts/lexicon_filter.py --path 你的数据.csv \
        --adapter examples/adapter_demo.py

关键点：
- 适配器参数可以是「module.function」或「.py 文件路径」；
- .py 文件路径时，默认取文件名（去 .py）作为函数名，所以本文件里的
  adapter_demo 函数名（或与文件名一致）会被自动调用；
- 函数输入：外部数据的一条记录（dict）；输出：统一结构 dict，字段可以是
  bvid/title/view/like/reply/pubdate/owner/comments 或 comments_text。
"""
from typing import Any, Dict


def adapter_demo(raw: Dict[str, Any]) -> Dict[str, Any]:
    """把常用的外部行结构映射为脚本内部结构。

    示例假设外部字段是英文/混合命名，且评论文本是换行分隔的字符串。
    换成你自己的数据结构时，只改这个函数即可。
    """
    out: Dict[str, Any] = {}
    # 视频标识
    out["bvid"] = raw.get("bvid") or raw.get("id") or raw.get("video_id") or ""
    out["title"] = raw.get("title") or raw.get("name") or ""
    # 互动数字
    for key, aliases in (
        ("view", ("view", "views", "play_count", "播放")),
        ("like", ("like", "likes", "like_count", "点赞")),
        ("reply", ("reply", "reply_count", "comments_count", "评论数")),
    ):
        for a in aliases:
            if a in raw and raw[a] is not None:
                try:
                    out[key] = float(raw[a])
                except (TypeError, ValueError):
                    continue
                break
    out["pubdate"] = raw.get("pubdate") or raw.get("date") or raw.get("time")
    out["owner"] = raw.get("owner") or raw.get("author") or raw.get("up") or ""
    # 评论：优先列表字段；缺失时尝试换行文本
    comments = raw.get("comments")
    if isinstance(comments, list):
        texts = []
        for c in comments:
            if isinstance(c, str):
                texts.append(c)
            elif isinstance(c, dict):
                texts.append(
                    c.get("content") or c.get("text") or c.get("message") or ""
                )
        out["comments"] = [{"content": t} for t in texts if t]
    elif isinstance(comments, str):
        out["comments_text"] = comments
    else:
        text = raw.get("comments_text")
        if isinstance(text, str):
            out["comments_text"] = text
    return out