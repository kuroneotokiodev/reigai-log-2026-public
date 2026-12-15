#!/usr/bin/env python3
"""index.html の静的検査（ブラウザ不要）。

- モデル出力・履歴など可変テキストを innerHTML で描画していないこと
  （タグを含む文字列が textContent で文字どおり表示される前提を守る）。
- メモ送信先がループバック限定であること（指摘1）。
- 出典metaを結果ごとに保存・再表示し、旧履歴は出典不明とすること（指摘4）。
- 表示用世代番号で古い応答の表示上書きを防ぐこと（再レビュー指摘1）。
- factsが空のとき「なし」だけを li に直接入れること（再レビュー指摘2）。
実行: python3 test_render_static.py
"""
import re
import sys
from pathlib import Path

HTML = (Path(__file__).resolve().parent / "index.html").read_text(encoding="utf-8")


def run():
    checks = []

    # 1. innerHTML を一切使わない（代入・読み出しとも）
    checks.append(("innerHTMLを使っていない", "innerHTML" not in HTML))

    # 2. 変数展開をHTMLタグへ埋め込むテンプレート文字列がない
    #    （例: `<li>${k}</li>` のような形を禁止。textContent で入れさせる）
    interpolated_tag = re.search(r"<[a-zA-Z!/][^>\n]*\$\{", HTML)
    checks.append(("HTMLタグ内に変数展開なし", interpolated_tag is None))

    # 3. el() ヘルパーが textContent でテキストを設定する
    m = re.search(r"function el\([^)]*\)\s*\{(.*?)\n\}", HTML, re.S)
    checks.append(("el()がtextContentで設定", bool(m) and "node.textContent = text" in m.group(1)))

    # 4. show() は category / facts / actions / notify を生成要素（textContent）で描画
    m = re.search(r"function show\(r, meta\)\s*\{(.*?)\n\}", HTML, re.S)
    body = m.group(1) if m else ""
    checks.append(("showがmeta引数を受け取る", bool(m)))
    for token in ('el("span", "cat"', "factText", "el(\"li\"", "r.next_actions", "r.notify"):
        checks.append((f"showが {token} を要素描画", token in body))
    checks.append(("showにinnerHTMLなし", bool(m) and "innerHTML" not in body))

    # 5. 履歴の登録・再表示・出典表示（指摘4）
    checks.append(("履歴にmetaを保存", re.search(r"items\.unshift\(\{[^}]*result, meta\s*\}\)", HTML)))
    checks.append(("履歴再表示にmetaを渡す", "show(it.result, it.meta)" in HTML))
    checks.append(("出典不明ラベルがある", '"出典不明"' in HTML))
    checks.append(("旧lastMetaグローバルを撤廃", "lastMeta" not in HTML))

    # 6. メモ送信先のループバック限定（指摘1）
    m = re.search(r"const SERVER_BASE = (.*?);", HTML, re.S)
    base = m.group(1) if m else ""
    checks.append(("SERVER_BASEがループバック判定", "LOOPBACK_HOSTS.includes(location.hostname)" in base))
    checks.append(("ループバック以外はnull（通信しない）", re.search(r"hostname[^:]*\? \"\" : null", base) is not None))
    checks.append(("file://は従来どおり127.0.0.1:8137", '"http://127.0.0.1:8137"' in base))
    checks.append(("ループバックホスト列挙", all(h in HTML for h in ('"127.0.0.1"', '"localhost"'))))
    checks.append(("null時はfetchしない", "if (SERVER_BASE === null)" in HTML))
    # fetch は SERVER_BASE の後ろに紐づくだけ（ハードコードされた外部URL送信がない）
    urls = set(re.findall(r"https?://[^\"'`\s]+", HTML))
    checks.append(("登場するURLはループバックのみ",
                   all(u.startswith("http://127.0.0.1") or u.startswith("http://localhost") for u in urls)))

    # 7. factsが空のときは「なし」を直接入れ、値があるときだけキーと値を整形（指摘2）
    m = re.search(r"const ulFacts = el\(\"ul\"\);(.*?)box\.appendChild\(ulFacts\);", HTML, re.S)
    facts_block = m.group(1) if m else ""
    checks.append(("facts空は li で「なし」を直接追加", 'ulFacts.appendChild(el("li", "", "なし"))' in facts_block))
    checks.append(("空プレースホルダ配列 [[\"なし\"]] を撤廃", '[["なし"]]' not in HTML))
    checks.append(("factsは値があるときだけキーと値を整形",
                   re.search(r"entries\.forEach\(\(\[k, v\]\)[\s\S]*?\$\{k\}: \$\{factText\(v\)\}", facts_block) is not None))

    # 8. 古い応答が現在の表示を上書きしない（指摘1: 表示用世代番号）
    checks.append(("表示用世代番号 renderGen がある", re.search(r"\blet\s+renderGen\s*=\s*0\s*;", HTML) is not None))
    checks.append(("applyIfCurrentは最新世代だけshowを呼ぶ",
                   re.search(r"function applyIfCurrent\(gen, r, meta\) \{\s*\n\s*if \(gen === renderGen\) show\(r, meta\);",
                             HTML) is not None))
    m = re.search(r"\$\(\"run\"\)\.onclick = async \(\) => \{(.*?)\n\};", HTML, re.S)
    run_body = m.group(1) if m else ""
    checks.append(("実行で世代を更新し応答は世代照合後に表示",
                   "const gen = ++renderGen;" in run_body and "applyIfCurrent(gen, result, meta);" in run_body))
    checks.append(("履歴保存は表示と分け世代に関係なく行う",
                   re.search(r"applyIfCurrent\(gen, result, meta\);[\s\S]*?items\.unshift\(", run_body) is not None))
    m = re.search(r"d\.onclick = \(\) => \{(.*?)\};", HTML, re.S)
    hist_body = m.group(1) if m else ""
    checks.append(("履歴選択は世代を更新してから表示",
                   "renderGen++;" in hist_body and "show(it.result, it.meta);" in hist_body
                   and hist_body.index("renderGen++;") < hist_body.index("show(")))
    checks.append(("入力変更で世代を更新",
                   re.search(r"\$\(\"memo\"\)\.oninput = \(\) => \{ renderGen\+\+; \};", HTML) is not None))
    checks.append(("サンプルボタンも世代を更新してから入力へ入れる",
                   re.search(r"b\.onclick = \(\) => \{ renderGen\+\+; \$\(\"memo\"\)\.value = s; \};", HTML) is not None))

    ok = True
    for name, passed in checks:
        passed = bool(passed)
        print(("PASS" if passed else "FAIL"), name)
        ok = ok and passed
    print("\nALL PASS" if ok else "\nSOME FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(run())
