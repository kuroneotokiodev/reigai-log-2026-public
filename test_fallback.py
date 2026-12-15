#!/usr/bin/env python3
"""フォールバック検証の単体テスト（モデル・GPU不要）。

model_server.py の検証・修復・フォールバックロジックだけを検証する。
実行: python3 test_fallback.py  （または runtime venv の python）
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from model_server import decide_response, validate_structure, extract_json  # noqa: E402
from rule_fallback import rule_based_structure  # noqa: E402

KEYS = {"category", "severity", "facts", "next_actions", "notify"}


def good_obj(cat="温度逸脱", sev="高"):
    return {"category": cat, "severity": sev, "facts": {"observed_celsius": -12},
            "next_actions": ["出荷停止にする"], "notify": ["品質担当"]}


def run():
    checks = []

    # 1. 妥当なJSON → model
    obj, source, raw_valid, _ = decide_response(json.dumps(good_obj(), ensure_ascii=False), "冷凍庫が-12度")
    checks.append(("妥当JSONはmodel", source == "model" and raw_valid and not validate_structure(obj)))

    # 2. 壊れたJSON（配列閉じ忘れ）→ 壊れた出力をそのまま出さない（modelではない）
    broken = '{"category": "誤出荷疑い", "severity": "中", "facts": {}, "next_actions": ["確認"], "notify": [ "倉庫"\n  }\n}'
    obj, source, raw_valid, _ = decide_response(broken, "ロット違いの箱が5個")
    checks.append(("壊れたJSONはmodel扱いしない", source != "model"))
    checks.append(("壊れたJSONでも結果は妥当な型", not validate_structure(obj)))

    # 3. severity enum外 → modelにしない & 結果のseverityはenum内
    obj, source, raw_valid, _ = decide_response(
        json.dumps(good_obj(sev="high"), ensure_ascii=False), "冷蔵品")
    checks.append(("severity enum外はmodelにしない", source != "model" and obj["severity"] in {"高", "中", "低"}))

    # 4. 散文（JSONなし）→ fallback で妥当な型
    obj, source, raw_valid, _ = decide_response("これはJSONではありません", "荷待ちが90分続いた")
    checks.append(("散文はfallback", source == "fallback" and not validate_structure(obj)))

    # 5. 部分解決（next_actions・notify欠落の有効JSON）→ repaired。模型のfactsを保持
    partial = '{"category": "荷待ち", "severity": "中", "facts": {"wait_minutes": 80}}'
    obj, source, raw_valid, _ = decide_response(partial, "荷待ちが80分")
    checks.append(("部分JSONはrepairedで5キー補完", source == "repaired" and not validate_structure(obj) and set(obj) == KEYS))
    checks.append(("repairedで模型のfacts保持", obj["facts"].get("wait_minutes") == 80))

    # 5b. 途中で切れたJSON（外側の}欠け）→ parse不能なので fallback
    truncated = '{"category": "荷待ち", "severity": "中", "facts": {"wait_minutes": 80}'
    obj, source, raw_valid, _ = decide_response(truncated, "荷待ちが80分")
    checks.append(("途中切れJSONはfallbackで5キー", source == "fallback" and not validate_structure(obj) and set(obj) == KEYS))

    # 5c. 末尾だけの断片（先頭の{なし）→ 例外なく fallback
    obj, source, _rv, _p = decide_response('  "next_actions": ["x"], "notify": ["y"]}', "荷待ち")
    checks.append(("先頭{なしの断片はfallback", source == "fallback" and not validate_structure(obj)))

    # 6. ルールベースは常に妥当な型
    all_valid = all(not validate_structure(rule_based_structure(m)) for m in
                    ["", "ただの文字列", "冷凍庫の温度が-12度", "ロット違いの箱が5個"])
    checks.append(("ルールベースは常に妥当な型", all_valid))

    # 7. factsが壊れていても fallback で dict になる
    obj, source, _rv, _p = decide_response(
        '{"category": "荷待ち", "severity": "中", "facts": [1,2], "next_actions": [], "notify": []}',
        "荷待ちが10分")
    checks.append(("facts配列は許容しdictへ", not validate_structure(obj) and isinstance(obj["facts"], dict)))

    # 8. severityが配列 → 集合所属判定でTypeErrorにせず、妥当な他のフィールドは残る（repaired）
    obj, source, _rv, _p = decide_response(
        '{"category": "温度逸脱", "severity": ["高"], "facts": {"observed_celsius": -12},'
        ' "next_actions": ["出荷停止にする"], "notify": ["品質担当"]}',
        "冷凍庫の温度が-12度")
    checks.append(("severity配列でTypeErrorにならない", source == "repaired"
                   and obj["severity"] in {"高", "中", "低"} and obj["category"] == "温度逸脱"
                   and obj["facts"] == {"observed_celsius": -12}
                   and obj["next_actions"] == ["出荷停止にする"]
                   and obj["notify"] == ["品質担当"]))

    # 8b. severityがオブジェクト・validate_structure/補正の両経路で例外なし
    obj, source, _rv, _p = decide_response(
        '{"category": "荷待ち", "severity": {"v": "高"}, "facts": {}, "next_actions": ["a"], "notify": ["b"]}',
        "荷待ちが30分")
    checks.append(("severityオブジェクトで例外なし", source in ("repaired", "fallback")
                   and obj["severity"] in {"高", "中", "低"}))
    checks.append(("validate_structureがseverity配列で例外なし",
                   bool(validate_structure({"category": "荷待ち", "severity": ["高"], "facts": {},
                                            "next_actions": [], "notify": []}))))

    ok = True
    for name, passed in checks:
        print(("PASS" if passed else "FAIL"), name)
        ok = ok and passed
    print("\nALL PASS" if ok else "\nSOME FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(run())
