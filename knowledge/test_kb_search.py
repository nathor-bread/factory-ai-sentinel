#!/usr/bin/env python
"""K3 检索层回归测试。

为什么需要它：2026-12-09 发现 K3 缺陷——query 内含设备ID（如 "ac-001 温度异常"）
会被 _ASCII_RE 拆成 ac/001，稀释 TF-IDF 向量 → 余弦跌破阈值 → 同义不同形
导致「召回」与「拒答」结论反转。修复靠 _normalize_query() 剥离设备编号。

本脚本固化三类不变量：
  A. 设备ID一致性：bare query 与 query+设备ID 必须召回相同（id + cosine 完全一致）
  B. 阈值门不误召：无关 query 必须全部拒答（防错召不能被修复动作破坏）
  C. 精确码兜底：fm-08 / alm1074 这类编号必须仍能召回（向量对编号不敏感，靠兜底）

用法：
  D:/Develop/Python315/python.exe knowledge/test_kb_search.py
注意：必须用 Python 3.15 环境（默认 python 3.13 缺 yaml 依赖）。
"""
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR / "knowledge"))

from kb_search import KBSearch, load_config  # noqa: E402


def _ids_cos(res):
    return ([r["id"] for r in res], [r["cosine"] for r in res])


def test_a_device_id_consistency(kb):
    """A. query 带/不带设备ID，召回与余弦必须完全一致。"""
    pairs = [
        ("温度异常", "ac-001 温度异常", "ac-001", None),
        ("温度异常", "ac-001 温度异常", "ac-001", "temperature_c"),
        ("温度", "ac-001 温度", "ac-001", "temperature_c"),
        ("振动", "cv-001 振动", "cv-001", "vibration_mm_s"),
        ("振动", "vmc-001 振动", "vmc-001", None),
        ("电流", "cv-001 电流", "cv-001", "current_a"),
        ("不平衡", "vmc-001 不平衡", "vmc-001", None),
    ]
    failures = []
    for bare, with_id, dev, metric in pairs:
        r1 = _ids_cos(kb.search(bare, dev, metric))
        r2 = _ids_cos(kb.search(with_id, dev, metric))
        if r1 != r2:
            failures.append(f"    {bare!r} -> {r1[0]} cos={r1[1]}  ≠  "
                            f"{with_id!r} -> {r2[0]} cos={r2[1]}")
    return failures


def test_b_threshold_gate(kb):
    """B. 无关 query 必须拒答——阈值门是防错召的最后一道防线。"""
    irrelevant = ["量子计算", "今天天气", "篮球比赛", "区块链投资", "旅游攻略",
                  "菜谱做法", "篮球", "诗歌", "股票", "基金收益", "空调制冷",
                  "英语学习", "装修", "减肥", "Python代码", "机器学习算法",
                  "论文", "法律咨询", "医院", "考研", "房价"]
    failures = []
    for q in irrelevant:
        res = kb.search(q, "ac-001")
        if res:
            failures.append(f"    {q!r} 误召回 {[r['id'] for r in res]}")
    return failures


def test_d_relevant_recall(kb):
    """D. 相关 query 必须召回（阈值不能卡在分界上方误拒）。

    2026-12-09 修正：原阈值 0.15 高于真实分界（实测无关 query 最高 0.0686，
    相关 query 最低 0.1168），导致 6 个合理查询被误拒（轴承/冷却/过载/松动/
    润滑/皮带）。阈值重标定为 0.09 后此组全通过。
    """
    relevant = [
        ("轴承", "vmc-001", None),
        ("振动", "cv-001", "vibration_mm_s"),
        ("温度", "ac-001", "temperature_c"),
        ("电流", "cv-001", "current_a"),
        ("不平衡", "vmc-001", None),
        ("冷却", "ac-001", "temperature_c"),
        ("过载", "cv-001", "current_a"),
        ("松动", "vmc-001", "vibration_mm_s"),
        ("润滑", "ac-001", None),
        ("皮带", "vmc-001", "vibration_mm_s"),
        ("报警代码", "ac-001", None),
        ("轴向", "cv-001", "vibration_mm_s"),
        ("对中", "cv-001", "vibration_mm_s"),
        ("空压机温度", "ac-001", None),
        ("主轴温升", "vmc-001", None),
    ]
    failures = []
    for q, dev, metric in relevant:
        res = kb.search(q, dev, metric)
        if not res:
            failures.append(f"    {q!r} (dev={dev}, metric={metric}) 误拒答")
    return failures


def test_c_precise_code_fallback(kb):
    """C. 编号类 query 走精确码兜底——向量对 'fm-08' 这类短编号不敏感。"""
    expectations = [
        ("fm-08", "FM-08"),
        ("alm1074", "REF-ALARM-01"),
    ]
    failures = []
    for query, expect_id in expectations:
        res = kb.search(query)
        ids = [r["id"] for r in res]
        if expect_id not in ids:
            failures.append(f"    {query!r} 未召回 {expect_id}（实得 {ids}）")
    return failures


def main():
    kb = KBSearch(load_config())
    print(f"[test] 行业={kb.cfg.get('industry')} 条目数={len(kb.entries)} 词表={len(kb.vocab)}")

    tests = [
        ("A 设备ID一致性", test_a_device_id_consistency),
        ("B 阈值门不误召", test_b_threshold_gate),
        ("C 精确码兜底", test_c_precise_code_fallback),
        ("D 相关query必召回", test_d_relevant_recall),
    ]

    all_fail = []
    for name, fn in tests:
        fails = fn(kb)
        if fails:
            print(f"[FAIL] {name}")
            all_fail.extend(fails)
        else:
            print(f"[PASS] {name}")

    print()
    if all_fail:
        print(f"[test] 失败 {len(all_fail)} 项：")
        for f in all_fail:
            print(f)
        return 1
    print("[test] 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
