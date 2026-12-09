"""K3 检索层：骨架 D1/D3 硬过滤 + TF-IDF 向量召回 + 关键词兜底 + 阈值门。

设计铁律（与 M0 关键词检索的区别）：
  - 检索器代码**只认骨架键 D1/D3/D4**，不认"机床/温度/FM-01"这些行业取值
  - 取值全部来自 kb-filter-config.yaml（行业包），换行业 = 换配置，代码零改动
  - "借底层、造方法"：向量层是可插拔接口（_embed），当前用纯 Python TF-IDF
    顶上（Python 3.15 装不了 faiss-cpu / bge 端点不可用），将来 bge/FAISS
    可替换 _embed，外层管道（硬过滤/兜底/阈值门/排序）不变

防幻觉边界（继承 M0 三道 + 补两条）：
  1. 白名单：LLM 只能引用"真实存在的条目编号"（load_all_kb_ids 提供）
  2. 硬过滤：按 D1 对象 + D3 指标先收窄候选，再召回（防跨设备张冠李戴）
  3. 阈值门：余弦相似度 < 阈值 → 判"知识库未覆盖"，拒答（防错召）
  4. 关键词兜底：精确码/编号向量不敏感，关键词补召回
"""
import math
import re
from collections import Counter
from pathlib import Path

import yaml

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "knowledge" / "kb-filter-config.yaml"


# ============================================================
# 行业包加载（可插拔：换行业 = 换这份配置 + 条目目录）
# ============================================================

def load_config(config_path: str | Path = CONFIG_PATH) -> dict:
    cfg = yaml.safe_load(open(config_path, encoding="utf-8"))
    cfg["_config_path"] = str(config_path)
    return cfg


def build_device_to_category(cfg: dict) -> dict[str, str]:
    """D1 对象：device_id → 设备类型（如 vmc-001 → 机床）。"""
    m = {}
    for cat, devs in cfg.get("D1_对象", {}).items():
        for d in devs:
            m[d] = cat
    return m


def build_metric_keywords(cfg: dict) -> dict[str, list[str]]:
    """D3 指标：metric 字段名 → 关键词（取代 M0 写死的 metric_kw）。"""
    return {
        metric: spec.get("关键词", [metric])
        for metric, spec in cfg.get("D3_指标", {}).items()
    }


def build_abcd_weight(cfg: dict) -> dict[str, int]:
    return cfg.get("ABCD_排序权重", {})


# ============================================================
# 条目加载（扫描行业包 knowledge_dir 下所有卡片）
# ============================================================

def _parse_frontmatter(text: str):
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end == -1:
        return {}, text
    meta = {}
    for line in text[3:end].splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        k, _, v = line.partition(":")
        v = v.strip()
        if v.startswith("[") and v.endswith("]"):
            meta[k.strip()] = [x.strip().strip("\"'") for x in v[1:-1].split(",") if x.strip()]
        else:
            meta[k.strip()] = v.strip("\"'")
    return meta, text[end + 4:].lstrip("\n")


def load_entries(cfg: dict) -> list[dict]:
    """扫描行业包目录，产出带骨架键 + 正文的条目清单。"""
    # knowledge_dir 是相对项目根的路径（如 knowledge），从 BASE_DIR 解析
    kdir = BASE_DIR / cfg.get("knowledge_dir", "knowledge")
    if not kdir.exists():
        # 兼容：若配置里写的是绝对路径或 knowledge 下的子目录
        kdir = Path(cfg["_config_path"]).parent.parent / cfg.get("knowledge_dir", "knowledge")
    device_cat = build_device_to_category(cfg)
    entries = []
    for p in kdir.rglob("*.md"):
        if p.name.startswith(("TEMPLATE", "README", "kb-", "search")):
            continue
        meta, body = _parse_frontmatter(p.read_text(encoding="utf-8"))
        applies = meta.get("applies_to", [])
        if isinstance(applies, str):
            applies = [applies]
        # D1 对象键：把 applies_to 的 device_id 映射到设备类型（骨架键，行业无关）
        cats = sorted({device_cat[d] for d in applies if d in device_cat})
        # D3 指标键：从 frontmatter 的 metric / 正文指标词推断（骨架键）
        # tags 纳入索引语料：术语常只写在 tags 里（"对刀""裂纹"），
        # 若不并入，TF-IDF 词表里就没有这个词 → 召回永远为 0（2026-12-09 实测）
        tags = meta.get("tags", [])
        if isinstance(tags, str):
            tags = [tags]
        tag_text = " ".join(str(t) for t in tags)
        entries.append({
            "id": meta.get("id", p.stem),
            "type": meta.get("type", "?"),
            "title": meta.get("title", p.stem),
            "grade": meta.get("source_grade", "?"),
            "applies_to": applies,
            "d1_objects": cats,                      # D1 骨架键（设备类型）
            "d3_metrics": _infer_metrics(body, meta), # D3 骨架键（指标名）
            "tags": tag_text,
            "body": body[:1800],
        })
    return entries


# D3 指标词 → 骨架键映射（行业无关：骨架键是指标名，词是行业取值）
_METRIC_WORDS = (("温度", "temperature_c"), ("振动", "vibration_mm_s"),
                 ("电流", "current_a"))
# D3 骨架键全集（用于判定"通用条目"）
_METRIC_KEYS = ("temperature_c", "vibration_mm_s", "current_a")
# 多指标判定阈值：最高词频与次高词频之比 < 该值 → 视为多指标并存
# （设备卡同时监测温度/振动/电流时，任一 D3 过滤都不该把它排除掉）
_MULTI_METRIC_RATIO = 1.6


def _infer_metrics(body: str, meta: dict) -> list[str]:
    """D3 骨架键：推断条目关联的可观测指标。

    规则（2026-12-09 修正）：
    1. frontmatter 显式 metric 优先（可给列表）
    2. 正文词频：若最高词频 ≥ 次高 × _MULTI_METRIC_RATIO，视为**单一主指标**
       → 只标该指标（保持原"归一"意图，避免 D3 过滤失效）
    3. 若两个及以上指标词频接近，视为**多指标条目**（如设备卡同时监测
       温度/振动/电流）→ 全部标出。否则 D3 硬过滤会把该条目在其它指标
       查询下误过滤掉（实测 AC-001 设备卡因此漏召）
    4. 通用条目（reference 类型 / 报警码表）不应被单指标绑定 → 返回空，
       表示"适用任何指标"，不过滤
    """
    # ① frontmatter 显式 metric 优先
    fm_metric = meta.get("metric")
    if isinstance(fm_metric, str):
        fm_metric = [fm_metric]
    if isinstance(fm_metric, list):
        explicit = [m for m in fm_metric if m in _METRIC_KEYS]
        if explicit:
            return explicit

    # ② 通用条目：不绑定指标（避免 D3 过滤误伤）
    if meta.get("type") == "reference":
        return []

    # ③ 正文词频推断
    counts = {key: body.count(word) for word, key in _METRIC_WORDS}
    counts = {k: v for k, v in counts.items() if v > 0}
    if not counts:
        return []
    ranked = sorted(counts.items(), key=lambda kv: -kv[1])
    if len(ranked) == 1:
        return [ranked[0][0]]
    top, second = ranked[0][1], ranked[1][1]
    # 词频接近 → 多指标并存，全部标出
    if top < second * _MULTI_METRIC_RATIO:
        return [k for k, _ in ranked]
    return [ranked[0][0]]


# ============================================================
# 向量层（可插拔接口：当前纯 Python TF-IDF，将来可换 bge/FAISS）
# ============================================================

# 轻量分词：编号/码类完整 token + 英文数字 + 中文 bigram（连续 2 字组合）
# 中文不逐字切（会把"温度"拆成温/度导致余弦失真），用 bigram 保词义
_CODE_RE = re.compile(r"(FM-\d+|SOP-\d+|REF-\w+|ALM\d+|EQUIPMENT-\w+|[A-Z]{1,4}\d{2,4})", re.IGNORECASE)
_ASCII_RE = re.compile(r"[A-Za-z0-9]+")
_CN_RE = re.compile(r"[一-鿿]+")

# 设备/对象编号（ac-001 / vmc-002 / cv-001 …）：D1 骨架已负责设备维度的过滤，
# 这类 token 对语义向量是纯噪声——"001" 在 7/18 张卡里出现，会稀释查询向量
# 导致余弦跌破阈值误拒答（同义不同形结论反转）。故 query 向量化前剥离。
# 注意：知识编号（FM-08 / SOP-04 / ALM1074）是检索锚点，不能剥离。
_OBJECT_ID_RE = re.compile(r"\b[a-z]{2,4}-\d{2,4}\b", re.IGNORECASE)
# 剥离前先保护知识编号，避免被上面的通用规则误伤
_PROTECT_RE = re.compile(r"(FM-\d+|SOP-\d+|REF-\w+|ALM\d+|EQUIPMENT-\w+)", re.IGNORECASE)


def _normalize_query(query: str) -> str:
    """query 归一化：剥离设备/对象编号，保留知识编号与中文语义词。

    修 K3 缺陷：query 内含设备 ID 时（如 "ac-001 温度异常"），设备编号会被
    _ASCII_RE 拆成 ac/001，稀释向量余弦 → 同义不同形导致召回/拒答结论反转。
    设备维度已由 D1 硬过滤承担，无需进向量。
    """
    protected = {}

    def _stash(m):
        key = f"\x00{len(protected)}\x00"
        protected[key] = m.group(0)
        return key

    tmp = _PROTECT_RE.sub(_stash, query)
    tmp = _OBJECT_ID_RE.sub(" ", tmp)
    for key, val in protected.items():
        tmp = tmp.replace(key, val)
    return tmp


def _tokenize(text: str) -> list[str]:
    text = text.lower()
    toks = []
    # 1. 编号类（小写）
    for m in _CODE_RE.finditer(text):
        toks.append(m.group(0).lower())
    # 2. 英文/数字
    remainder = _CODE_RE.sub(" ", text)
    for m in _ASCII_RE.finditer(remainder):
        toks.append(m.group(0))
    # 3. 中文 bigram（连续中文串取 2 字窗口）
    for m in _CN_RE.finditer(remainder):
        s = m.group(0)
        if len(s) == 1:
            toks.append(s)
        else:
            toks.extend(s[i:i+2] for i in range(len(s)-1))
    return toks


def _embed(text: str, corpus_vocab: list[str]) -> dict[str, float]:
    """TF-IDF 向量（可插拔：将来替换成 bge embedding 函数，外层不变）。

    用词频近似（18 张卡量级足够，不依赖 numpy/faiss）。
    corpus_vocab：整个语料的词表（建库时算好 IDF 用）。
    """
    tf = Counter(_tokenize(text))
    return {w: math.log(1 + c) for w, c in tf.items() if w in corpus_vocab}


def _build_vocab(entries: list[dict]) -> list[str]:
    """全语料词表（去重）。标题 + 正文 + tags 都进语料。"""
    vocab = set()
    for e in entries:
        vocab.update(_tokenize(e["title"] + " " + e.get("tags", "") + " " + e["body"]))
    return sorted(vocab)


# ============================================================
# K3 检索主入口
# ============================================================

class KBSearch:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.entries = load_entries(cfg)
        self.vocab = _build_vocab(self.entries)
        # 预计算每条 entry 的 TF-IDF 向量
        for e in self.entries:
            e["_vec"] = _embed(e["title"] + " " + e.get("tags", "") + " " + e["body"],
                               self.vocab)
        # ABCD 排序权重
        self.abcd_w = build_abcd_weight(cfg)
        # D4 处置排序权重
        self.sev_w = cfg.get("D4_处置", {}).get("排序权重", {})
        # D3 指标关键词表（行业包提供，换行业只改 yaml）
        self.metric_kw = build_metric_keywords(cfg)

    # ---- D3 指标关键词命中（行业包驱动）----
    def _metric_keyword_hits(self, query: str) -> set[str]:
        """query 命中了哪些指标的关键词。

        TF-IDF 对"术语 vs 卡片措辞不一致"天然弱（query 说"断油"、卡片写
        "油量不足"→ 余弦为 0）。这里用行业包的 D3 指标关键词表做一次词面
        匹配，把这类查询拉回召回范围。
        """
        hits = set()
        q = query.lower()
        for metric, words in self.metric_kw.items():
            for w in words:
                if w and w.lower() in q:
                    hits.add(metric)
                    break
        return hits

    # ---- 骨架键硬过滤（行业无关：只认 D1/D3 键，不认取值）----
    def _filter_by_skeleton(self, entries: list[dict], device_id: str | None,
                            metric: str | None) -> list[dict]:
        device_cat = build_device_to_category(self.cfg)
        out = []
        for e in entries:
            if device_id:
                cat = device_cat.get(device_id)
                # D1 对象硬过滤：该设备的类型必须在 entry 的 d1_objects 里
                # （entry 没标 d1_objects = 通用条目，不过滤掉）
                if cat and e["d1_objects"] and cat not in e["d1_objects"]:
                    continue
            if metric and e["d3_metrics"] and metric not in e["d3_metrics"]:
                continue
            out.append(e)
        return out

    # ---- 余弦相似度（纯 Python）----
    @staticmethod
    def _cosine(a: dict, b: dict) -> float:
        if not a or not b:
            return 0.0
        common = set(a) & set(b)
        dot = sum(a[w] * b[w] for w in common)
        na = math.sqrt(sum(v * v for v in a.values()))
        nb = math.sqrt(sum(v * v for v in b.values()))
        if na == 0 or nb == 0:
            return 0.0
        return dot / (na * nb)

    # ---- 关键词兜底（精确码/编号，如 FM-01 / ALM1074 / SOP-03）----
    # 向量对这种短编号不敏感，需要精确匹配兜底；但普通词命中不该强制保留（交给阈值门）
    # 编号/码类 token（在原始 query 里直接找，避免 tokenize 把 fm-08 拆成 fm/08）
    def _precise_code_score(self, query: str, e: dict) -> int:
        """统计 query 里的"编号/码类"在 entry 里精确出现的次数。"""
        import re as _re
        codes = _re.findall(r"(FM-\d+|SOP-\d+|REF-\w+|ALM\d+|EQUIPMENT-\w+|[A-Z]{1,4}\d{2,4})",
                            query, _re.IGNORECASE)
        e_blob = (e["body"] + " " + e["id"]).lower()
        return sum(1 for c in codes if c.lower() in e_blob)

    def _keyword_score(self, query: str, e: dict) -> int:
        """（保留兼容）普通词重合度。"""
        q_tokens = set(_tokenize(query))
        e_text = _tokenize(e["id"] + " " + e["title"] + " " + e["body"])
        e_set = set(e_text)
        return len(q_tokens & e_set)

    def search(self, query: str, device_id: str | None = None,
               metric: str | None = None, top_k: int | None = None) -> list[dict]:
        """K3 混合检索：骨架硬过滤 → 向量召回 → 关键词兜底 → 阈值门 → ABCD 排序。

        返回：[{id, title, type, grade, d1, d3, score, matched_by, snippet}, ...]
        相似度全低于阈值 → 返回 []（调用方据此回"知识库未覆盖"）
        """
        top_k = top_k or self.cfg.get("retrieval", {}).get("top_k", 3)
        threshold = self.cfg.get("retrieval", {}).get("相似度阈值", 0.30)

        # ① 骨架 D1/D3 硬过滤（行业无关键）
        candidates = self._filter_by_skeleton(self.entries, device_id, metric)

        # ② 向量召回（query 的 TF-IDF 向量 vs 候选条目向量）
        #    query 先归一化：剥离设备/对象编号（设备维度已由 D1 硬过滤承担，
        #    编号进向量只会稀释余弦 → 同义不同形结论反转）
        qvec = _embed(_normalize_query(query), self.vocab)

        # ②b D3 指标关键词召回（行业包里的指标→关键词表）
        #     TF-IDF 对"行业术语 vs 卡片措辞"不一致时天然弱（如 query 说"断油"、
        #     卡片写"油量不足"）。用行业包关键词做一次词面匹配来补召回。
        #     关键词来自 yaml 行业包（D3_指标），换行业只改配置不改代码。
        metric_hits = self._metric_keyword_hits(query)

        scored = []
        for e in candidates:
            cos = self._cosine(qvec, e["_vec"])
            # 关键词兜底只对"精确编号/报警码"类 token 生效（FM-01 / ALM1074 这种），
            # 普通词命中不强制保留——否则阈值门形同虚设
            kw = 0
            if self.cfg.get("retrieval", {}).get("兜底关键词"):
                kw = self._precise_code_score(query, e)
            # 指标关键词命中：query 命中某指标的关键词，且条目也标了该指标 → 加权
            mk = 0
            for m_key in metric_hits:
                if m_key in e["d3_metrics"]:
                    mk += 1
            if mk:
                cos = cos + (self.cfg.get("retrieval", {}).get("指标关键词加权", 0.06) * mk)
            if cos >= threshold:
                matched = "vector" + ("+kw" if kw else "")
            elif kw >= 1:
                matched = "keyword"   # 精确码/编号命中 1 个即保留（编号是强信号，向量对它不敏感）
            else:
                continue              # 阈值门：cos<阈值 且 无精确码命中 → 拒答
            score = cos + (0.1 * kw)
            scored.append({
                "id": e["id"], "title": e["title"], "type": e["type"],
                "grade": e["grade"], "d1_objects": e["d1_objects"],
                "d3_metrics": e["d3_metrics"], "score": round(score, 4),
                "cosine": round(cos, 4), "matched_by": matched,
                "snippet": e["body"][:300],
            })

        # ③ 阈值门：cosine < 阈值 且 没关键词兜底 → 已被 filtered（matched None）
        # ④ 排序：**分数主导 + 可信度为辅**
        #
        # 为什么改（2026-12-09 实测）：
        #   原实现是 (可信度等级, -分数) —— 可信度是**主键**，分数只是次序内的次要项。
        #   后果：D 级软模拟卡被系统性地压到 C/B 级卡之后。
        #   实测 "气源不足"：FM-13 余弦 0.2225（正是目标卡），
        #   却被 FM-10 余弦 0.1124 的 C 级卡压到第 4 位 → top_k=3 时**根本召不回**。
        #
        #   新规则：可信度降级为**加权项**（ABCD_排序权重 给的等级差做小量加分），
        #   分数仍是主导。这样 D 级卡只要内容明显更相关就能排到前面，
        #   而同等相关时高可信度仍优先（保留 K2 "ABCD 走排序不走过滤"的原意）。
        grade_bonus_scale = self.cfg.get("retrieval", {}).get("可信度加权系数", 0.02)
        for item in scored:
            item["rank_score"] = round(
                item["score"] + grade_bonus_scale * (4 - self.abcd_w.get(item["grade"], 4)),
                6)
        scored.sort(key=lambda x: -x["rank_score"])
        return scored[:top_k]

    def coverage_check(self, query: str, device_id: str | None, metric: str | None) -> bool:
        """阈值门：是否"知识库未覆盖"（全低于阈值）。"""
        threshold = self.cfg.get("retrieval", {}).get("相似度阈值", 0.30)
        res = self.search(query, device_id, metric)
        return any(r["cosine"] >= threshold for r in res)


# ============================================================
# CLI 自检
# ============================================================

def main():
    import argparse
    parser = argparse.ArgumentParser(description="K3 混合检索（骨架硬过滤 + TF-IDF + 兜底 + 阈值门）")
    parser.add_argument("query", help="自然语言查询")
    parser.add_argument("--device", help="设备ID（D1 硬过滤）")
    parser.add_argument("--metric", help="指标（D3 硬过滤）")
    parser.add_argument("--top-k", type=int, default=3)
    parser.add_argument("--config", default=str(CONFIG_PATH))
    args = parser.parse_args()

    cfg = load_config(args.config)
    kb = KBSearch(cfg)
    print(f"[K3] 行业={cfg.get('industry')} 条目数={len(kb.entries)} 词表={len(kb.vocab)}")
    res = kb.search(args.query, args.device, args.metric, args.top_k)
    if not res:
        print("[K3] 知识库未覆盖（全低于阈值）→ 建议拒答")
        return
    for r in res:
        print(f"  [{r['grade']}] {r['id']} {r['title']}  cos={r['cosine']} "
              f"via={r['matched_by']} d1={r['d1_objects']} d3={r['d3_metrics']}")


if __name__ == "__main__":
    main()
