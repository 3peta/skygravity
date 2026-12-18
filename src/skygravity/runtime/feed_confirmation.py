"""Prepare bounded, snapshot-based choices. Never change filters without a reply."""
from collections import Counter


def alternatives(items, sources, excluded, quotas, target, similar):
    """Only append candidates. Never displace a match or bypass a hard filter."""
    if not target or len(items) >= target:
        return {}
    choices = {}
    for action, reasons in (("similar", {"near"}), ("lower_score", {"score"}),
                            ("both", {"near", "score"})):
        used = Counter(sources)
        chosen = list(items)
        added = []
        for reason, source, label, score in sorted(excluded, key=lambda r: -r[3]):
            if reason not in reasons or label in chosen or used[source] >= quotas[source]:
                continue
            if reason == "score" and action != "both" and similar and similar(label, chosen):
                continue
            chosen.append(label)
            added.append(source)
            used[source] += 1
            if len(chosen) == target:
                break
        if not added or (action == "both" and any(len(v) >= len(chosen) for v in choices.values())):
            continue
        choices[action] = chosen
    return choices


def describe(meta, target, items, choices):
    partial = meta.get("truncated") or meta.get("stop") == "partial"
    if target is None or len(items) >= target:
        return {"status": "exhausted" if partial else "completed"}
    n = len(items)
    prompt = f"現在の条件で見つかったのは{n}件です。"
    if "similar" in choices:
        prompt = f"類似する見出しを除外すると{n}件になりました。"
    if partial:
        prompt += "取得範囲に未確認の部分があります。"
    labels = {"similar": "類似する見出しも含める", "lower_score": "評価基準を緩める",
              "both": "評価基準を緩め、類似する見出しも含める"}
    options = [{"id": name, "count": len(rows), "label": labels[name]} for name, rows in choices.items()]
    if "similar" in choices and len(choices["similar"]) == target:
        prompt += f"それらも含めて{target}件表示しますか？"
    else:
        prompt += f"ご希望の{target}件に届きませんでした。どうしますか？"
    options.extend([{"id": "expand", "label": "条件を維持して別の情報源を探す"},
                    {"id": "keep", "count": n, "label": f"現在の{n}件で終了する"}])
    return {"status": "needs_confirmation", "target": target, "count": n,
            "question": prompt, "options": options}
