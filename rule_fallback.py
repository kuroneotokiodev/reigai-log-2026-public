#!/usr/bin/env python3
"""ルールベース仮実装（index.html の ruleBasedStructure() 相当）。

モデルが壊れたJSONを返したとき・サーバーが落ちているときの
フォールバック。実在の会社・個人情報は返さない。
"""
import re


def rule_based_structure(memo: str) -> dict:
    rules = [
        ("温度逸脱", ["温度", "冷凍庫", "冷蔵庫", "庫内温度"], "高",
         ["対象商品を出荷停止にする", "温度ロガーの履歴を確認する", "品質担当の判定を受ける"],
         ["品質担当", "倉庫責任者"]),
        ("輸送遅延", ["遅れ", "渋滞", "遅延"], "高",
         ["到着見込みを再計算する", "荷主へ遅延と到着見込みを連絡する"], ["荷主", "配車担当"]),
        ("荷待ち", ["荷待ち", "バース", "待機"], "中",
         ["荷待ち開始・終了時刻を記録する", "荷主へバース状況を共有する"], ["荷主", "倉庫責任者"]),
        ("貨物損傷", ["潰れ", "破損", "損傷", "濡れ"], "中",
         ["写真と検品記録を紐付ける", "中身の損傷を確認する", "仕入先へ損傷報告を送る"],
         ["仕入先", "倉庫責任者"]),
        ("住所不備", ["住所", "番地", "宛先"], "中",
         ["荷送人に正しい住所を確認する", "荷物を保留棚へ移す", "再配達日を調整する"],
         ["荷送人", "配達担当"]),
        ("在庫差異", ["在庫", "実物", "棚卸"], "中",
         ["隣接ロケーションを再確認する", "入出庫履歴を照合する"], ["在庫管理担当"]),
        ("不在・再配達", ["不在", "再配達"], "低",
         ["不在票を入れる", "再配達日時を調整する"], ["配達担当"]),
    ]
    cat, sev, actions, notify = "その他", "低", ["内容を確認して担当を決める"], ["倉庫責任者"]
    for c, kw, s, a, n in rules:
        if any(k in memo for k in kw):
            cat, sev, actions, notify = c, s, a, n
            break

    facts = {}
    m = re.search(r"(\d+)\s*時間\s*(\d+)?\s*分?", memo)
    if "荷待ち" in memo and m:
        facts["wait_minutes"] = int(m.group(1)) * 60 + int(m.group(2) or 0)
    else:
        m = re.search(r"(\d+)\s*分", memo)
        if m:
            facts["minutes_mentioned"] = int(m.group(1))
    m = re.search(r"(-?\d+)\s*度", memo)
    if m:
        facts["temperature_celsius"] = int(m.group(1))
    m = re.search(r"(\d+)\s*箱", memo)
    if m:
        facts["boxes"] = int(m.group(1))
    if "冷蔵" in memo:
        facts["temperature_control"] = "冷蔵"
    if "冷凍" in memo:
        facts["temperature_control"] = "冷凍"
    if "写真" in memo:
        facts["photo_taken"] = True
    if "連絡はまだ" in memo or "未連絡" in memo:
        facts["notified"] = False

    return {"category": cat, "severity": sev, "facts": facts,
            "next_actions": actions, "notify": notify}
