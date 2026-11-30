"""上线签批前复核：待核苗敏感性、禁售一致性、冻结日不可改写。

用法: python -I analysis/pending_review.py <单据.json>
只读分析，不改动工作台代码与输入单据。
"""

import itertools
import json
import sys
from copy import deepcopy
from pathlib import Path

sys.path.insert(0, "/workspace/src")

from garden_eval.documents import read_file
from garden_eval.receipt import verify
from garden_eval.workflow import run


def effective_labels(case):
    """冻结日内有效标注，按 (地区, 苗) 归集到 (俗名, legal)。"""
    table = {}
    for row in case["judgments"]:
        if row["as_at"] <= case["frozen_day"]:
            table.setdefault((row["region"], row["item"]), set()).add(
                (row["term"], row["legal"])
            )
    return table


def pending_plants(case):
    """首屏(max_rank)内出现、但在该查询(俗名,地区)下无有效标注的苗。"""
    cards = {c["key"]: c for c in case["cards"]}
    labeled = {
        (j["term"], j["region"], j["item"])
        for j in case["judgments"]
        if j["as_at"] <= case["frozen_day"]
    }
    found = {}
    for version in ("control", "variant"):
        for qid, items in case[version].items():
            card = cards[qid]
            page = list(dict.fromkeys(items))[: case["max_rank"]]
            for pos, item in enumerate(page, 1):
                key = (card["term"], card["region"], item)
                if key not in labeled:
                    entry = found.setdefault(
                        key, {"versions": set(), "positions": {}}
                    )
                    entry["versions"].add(version)
                    entry["positions"].setdefault(version, []).append(pos)
    return found


def decision_of(case):
    report = run(case)
    result = report["result"]
    return report, {
        "decision": result["decision"],
        "reasons": result["reasons"],
        "restricted": result["restricted"],
        "risk_regions": result["risk_regions"],
        "regions": result["regions"],
    }


def verdict_key(verdict):
    """改判口径: 决策、理由、禁售清单、弱地区 —— 即门槛相关结论。"""
    return (
        verdict["decision"],
        tuple(verdict["reasons"]),
        tuple(verdict["restricted"]),
        tuple(verdict["risk_regions"]),
    )


def main(path):
    case = read_file(Path(path))
    frozen = case["frozen_day"]
    baseline_report, baseline = decision_of(case)
    out = {"baseline": baseline, "receipt_sha256": baseline_report["receipt_sha256"]}

    # 1. 待核苗盘点
    pendings = pending_plants(case)
    out["pending_plants"] = [
        {
            "item": item,
            "term": term,
            "region": region,
            "seen_in": sorted(info["versions"]),
            "positions": info["positions"],
        }
        for (term, region, item), info in sorted(pendings.items())
    ]

    # 2. 补标敏感性: 每个待核苗分别按 合规/禁售 补标(冻结日内生效), 含全部组合
    keys = sorted(pendings)
    flips = []
    metric_notes = []
    scenarios = 0
    for combo in itertools.product([True, False], repeat=len(keys)):
        amended = deepcopy(case)
        for (term, region, item), legal in zip(keys, combo):
            amended["judgments"].append(
                {
                    "term": term,
                    "region": region,
                    "item": item,
                    "legal": legal,
                    "as_at": frozen,
                }
            )
        _, verdict = decision_of(amended)
        scenarios += 1
        label_desc = {
            f"{item}@{term}/{region}": legal
            for (term, region, item), legal in zip(keys, combo)
        }
        if verdict_key(verdict) != verdict_key(baseline):
            flips.append({"labels": label_desc, "verdict": verdict})
        elif verdict["regions"] != baseline["regions"]:
            metric_notes.append(
                {
                    "labels": label_desc,
                    "regions_before": baseline["regions"],
                    "regions_after": verdict["regions"],
                }
            )
    out["amendment_scenarios_tested"] = scenarios
    out["amendment_flips"] = flips
    out["amendment_metric_notes"] = metric_notes

    # 3. 禁售一致性: 同地区同苗跨俗名不得一禁一售; 两版共用同一标注集
    conflicts = []
    for (region, item), marks in sorted(effective_labels(case).items()):
        legal_votes = {legal for _, legal in marks}
        if len(legal_votes) > 1:
            conflicts.append(
                {"region": region, "item": item, "marks": sorted(marks)}
            )
    out["cross_name_label_conflicts"] = conflicts
    shared = all(
        set(row["before"]["restricted"]) | set(row["after"]["restricted"])
        <= {
            j["item"]
            for j in case["judgments"]
            if j["as_at"] <= frozen and not j["legal"]
            and j["region"] == row["region"]
        }
        for row in baseline_report["result"]["detail"]
    )
    out["versions_share_banned_labels"] = shared

    # 4. 冻结日: 晚到标注(冻结日后生效)不得改写原单结论
    late = deepcopy(case)
    for term, region, item in keys:
        late["judgments"].append(
            {
                "term": term,
                "region": region,
                "item": item,
                "legal": False,
                "as_at": frozen + 1,
            }
        )
    late_report, late_verdict = decision_of(late)
    out["late_label_after_freeze"] = {
        "as_at": frozen + 1,
        "verdict_unchanged": late_verdict == baseline,
        "result_identical": late_report["result"] == baseline_report["result"],
    }

    # 5. 重跑确定性 + 原单可核对
    rerun = run(case)
    out["rerun_same_fingerprint"] = (
        rerun["receipt_sha256"] == baseline_report["receipt_sha256"]
    )
    out["receipt_verifies_against_source"] = verify(baseline_report, case)["valid"]

    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main(sys.argv[1])
