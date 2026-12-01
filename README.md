# lexicon_filter.py —— B 站视频「评论词频 + 互动结构」预筛拦截器（只读）

> ## ⚠️ 有重大问题，抢修中 ⚠️
>
> 本仓库当前**不可作为生产工具使用**，仅存档共享、供其他 AI / 开发者协助诊断。
> 已知问题与验证记录见 [docs/lexicon/lexicon_filter_validation.md](docs/lexicon/lexicon_filter_validation.md)（互动阈值与规则体系存在偏差、词库维度未经真实评论验证等）。
> 修复前请勿在关键流程中依赖本工具的输出。

给「浏览 B 站视频的 AI Agent」在点开视频之前做一层预筛：批量候选视频 → 评论词频 + 互动结构分析 → 输出每条视频的 `SKIP / CAUTION / ALLOW` 建议与风险分。

## 一、快速开始

```bash
# 1) 内置演示数据试跑（无需任何数据文件）
python3 scripts/lexicon_filter.py --demo

# 2) 跑你自己的数据（json / jsonl / csv / 目录 均可，见第三节）
python3 scripts/lexicon_filter.py --path data/videos.jsonl

# 3) 带历史基线，做突发词分析 + 共现新词发现
python3 scripts/lexicon_filter.py --path data/recent.jsonl \
    --baseline data/history.jsonl --top-bursty 15 --show-details

# 4) 随机抽样 + 自定义词表 + 自定义输出路径
python3 scripts/lexicon_filter.py --path data/ --sample-mode random --seed 42 \
    --terms 藤壶 女拳 圈地 --out reports/my.json --out-csv reports/my.csv
```

运行完会打印汇总 + 逐条明细，并导出 `reports/lexicon_report.json`（完整）和 `reports/lexicon_report.csv`（表格）。

## 二、判定结果说明

| 判定 | 含义 | 建议 |
|---|---|---|
| `SKIP` | 命中了高危词（藤壶/赛博藤壶/赛博圈地/女拳/女👊 等硬词）或词强度/互动异常双高 | 跳过，不要点开 |
| `CAUTION` | 有命中但不是铁证（弱词组合 / 互动异常单维度） | 谨慎，可先看摘要 |
| `ALLOW` | 未命中、或命中弱词但高赞且无对立语境（豁免） | 正常浏览 |

打分逻辑：`总分 = 0.70 × 词命中强度 + 0.30 × 互动异常分`，但**词汇强度、互动异常两个维度各自独立提级**——任何一维超过阈值就直接升档，不会被另一维拉低。

## 三、数据格式与接入

每条记录是一个视频对象，字段支持别名，**均可缺字段**（缺失的互动指标自动降级，不报错）：

```
bvid / video_id / id / aid       # 视频 id
title / name                     # 标题
view / views / play_count        # 播放
like / likes / like_count        # 点赞
reply / reply_count              # 评论数
pubdate / datetime / created_at  # 时间（秒级时间戳或 "YYYY-MM-DD HH:MM:SS"）
owner / author / up              # UP 主
comments                         # list[dict]，每个含 content 字段；或 list[str]
comments_text                    # 评论文本，多行用 \n 分隔
comment_file / comment_path      # 每条视频独立评论文件的路径
```

- **json**：`[ {...}, {...} ]` 或 `{"videos": [...]}` 包装均可
- **jsonl**：每行一个视频对象
- **csv**：字段名直接作表头，评论文本写进 `comments_text` 列（`\n` 分隔多行）
- **目录**：递归扫描目录下所有 json/jsonl/csv
- **暂无评论文件**：不传 comments 相关字段即可，脚本只按互动指标评估并给出提示，不会崩

**换用你自己的数据**：上面字段对不上时，写一个适配器函数把记录映射成统一结构（见 [examples/adapter_demo.py](examples/adapter_demo.py)），然后：

```bash
python3 scripts/lexicon_filter.py --path 你的原始数据.csv --adapter examples/adapter_demo.py
```

`--adapter` 支持 `examples/adapter_demo.py`（文件路径）或 `包名.函数名`（模块引用）两种形式。

## 四、阈值参数配置区

所有可调参数集中在 [scripts/lexicon_filter.py](scripts/lexicon_filter.py) 顶部 `class Config`（标记为「阈值参数配置区」，只改这里不用动逻辑）：

| 参数 | 默认 | 含义 |
|---|---|---|
| `SAMPLE_N` / `SAMPLE_MODE` | 30 / `top_like` | 抽样条数；`top_like`/`top_interact`/`random`/`all` |
| `TERM_INTENSITY_CAUTION/SKIP` | 0.45 / 0.80 | 词命中强度独立升档阈值 |
| `INTERACT_ANOMALY_CAUTION/SKIP` | 0.50 / 0.85 | 互动异常独立升档阈值 |
| `DECISION_TOTAL_CAUTION/SKIP` | 1.0 / 2.0 | 总分升档阈值 |
| `INTERACT_WEIGHT` | 0.30 | 互动异常分权重 |
| `REPLY_VIEW_CAUTION` | 0.05 | 评论率 reply/view 异常线（用户原始要求值） |
| `REPLY_LIKE_CAUTION` | 5.0 | 评赞比 reply/like 异常线（用户原始要求值） |
| `LIKE_VIEW_EXCELLENT` | 0.05 | 高赞豁免线 like/view（用户原始要求值） |
| `ISOLATED_RATIO` | 0.2 | 单条评论内命中词占比低于此值 → 偶发命中降权 |
| `BURSTY_MIN_RATIO` / `BURSTY_MIN_RECENT` | 2.0 / 1e-4 | 突发词判定：近/基线比率与近期占比下限 |
| `RECENT_WINDOW_DAYS` | 7 | 时间窗口：默认近 7 天为近期（突发性用） |
| `COOCCUR_TOP` | 10 | 共现新词候选数 |
| `SEED_TERMS` | 11 个种子词 | 词库主体，扩充新词在这里加 |
| `TERM_BASE_WEIGHTS` | 理中客 0.35 等 | 偏通用词降权（防误杀） |
| `HARD_TERMS` | 藤壶/赛博藤壶/赛博圈地/女拳/女👊 | 单独出现即高危的硬词，**阻断豁免** |
| `HTTP_TIMEOUT / RETRIES / BACKOFF` | 10s / 3 / 1.0 | 预留网络读取接口的超时与退避 |

## 五、防误杀设计（用户核心约束）

1. **只读端到端**：不发帖、不点赞、不登录；网络接口默认 `never` 关闭，打开也只走公开评论接口 + 超时 + 指数退避。
2. **不搞「一词命中即杀」**：偏通用词（理中客 0.35 / 集美 0.5 / 圈地 0.7）在非刷屏、无反感语境时按权重降档；单条偶发命中按 `ISOLATED_RATIO` 降权。
3. **高赞豁免**：`like/view ≥ 0.05` 且无对立语境、无硬词命中、无互动异常时，`CAUTION` 可降为 `ALLOW`；命中硬词（藤壶/女拳类）永远不豁免。
4. **突发 ≠ 只见一次**：中文突发词需近/基线比率达标且近期出现 ≥ 2 次，滤掉切分碎片与单次偶发。

## 六、扩展点（按需接线，不动主流程）

1. **自定义数据适配器**（`--adapter`）——字段映射 / 展开你的采集脚本输出。
2. **词库与嵌入**：`SEED_TERMS` 增删 + `Embedding` 类换真正的词向量（text2vec/bge），`Scorer` 不用改。
3. **只读评论抓取接口**：`CommentFetcher` 预留了 `never / local_fallback` 两档，接入公开评论 API 时填实网络分支即可（已有超时+退避骨架）。
4. **词频/突发性后端**：`compute_term_stats` / `burstiness` 是纯函数，可换接数据库或流式统计。

还有一处自然的延伸：`examples/sample_videos.jsonl` 里给了 6 条带评论的示例（含 3 条命中、3 条干净），`examples/baseline_comments.jsonl` 是可作历史基线的干净语料，可用来自测。

## 七、依赖

- Python 3.8+，**仅标准库**即可运行。
- `jieba`（可选）：中文分词质量更好；不装自动回退内置正则 + 滑动 2-gram 分词，功能不崩：

```bash
pip install jieba   # 可选，推荐
```