#!/usr/bin/env python3
"""停止順序の検証（GPU不要・偽エンジン使用）。

ThreadingHTTPServer での停止はデーモンのリクエストスレッドを待たないため、
停止開始時に以下を守ることを偽エンジンで検証する。

1. 新規推論の受付を止める（推論ロック待ちの保留リクエストも停止フラグを
   再確認して 503 で終え、生成を開始しない）。
2. 実行中の推論は完了させ、そのロックを解放する。
3. アンロード（tokenizer等の解放）はロックを解放した後に呼ぶ。

偽エンジンは generate_raw の生成中、ロックを持ったままイベントで待つ。
実行: python3 test_server_shutdown.py
"""
import http.client
import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import model_server  # noqa: E402

GOOD = {"category": "輸送遅延", "severity": "高", "facts": {"delay_minutes": 40},
        "next_actions": ["到着見込みを再計算する"], "notify": ["荷主"]}


class FakeEngine:
    """生成中にイベントで停止する偽エンジン。ロック保持中に tokenizer 等を使う。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.tokenizer = "fake-tokenizer"
        self.entered = threading.Event()
        self.release_gen = threading.Event()
        self.gens = 0

    def generate_raw(self, memo):
        # 停止フラグ確認とロック取得は本物 ModelEngine のものをそのまま使い順序を忠実にする
        if not model_server.ModelEngine._acquire_lock(self):
            raise model_server.ShuttingDown()
        try:
            _ = self.tokenizer
            self.gens += 1
            self.entered.set()
            self.release_gen.wait()
            return json.dumps(GOOD, ensure_ascii=False)
        finally:
            self.lock.release()


def post_structure(host, port, tag, results):
    try:
        c = http.client.HTTPConnection(host, port, timeout=10)
        body = json.dumps({"memo": "荷待ちが40分"}, ensure_ascii=False).encode("utf-8")
        c.request("POST", "/structure", body=body, headers={"Content-Type": "application/json"})
        resp = c.getresponse()
        resp.read()
        results[tag] = resp.status
        c.close()
    except (OSError, http.client.HTTPException) as exc:
        results[tag] = exc


def run():
    checks = []
    fake = FakeEngine()
    model_server.SHUTDOWN.clear()
    model_server.ENGINE = fake
    httpd = model_server.ThreadingHTTPServer(("127.0.0.1", 0), model_server.Handler)
    serve = threading.Thread(target=httpd.serve_forever, daemon=True)
    serve.start()
    host, port = httpd.server_address
    results = {}
    unloaded = []
    release_at = [None]
    try:
        # 1件目を推論中（ロック保持のままイベント待ち）にする
        t1 = threading.Thread(target=post_structure, args=(host, port, "first", results), daemon=True)
        t1.start()
        checks.append(("1件目が生成中", fake.entered.wait(5)))

        # 2件目を送るが1件目がロックを持っているので生成開始できない（保留）
        t2 = threading.Thread(target=post_structure, args=(host, port, "queued", results), daemon=True)
        t2.start()
        time.sleep(0.5)
        checks.append(("保留リクエストは生成待機中", fake.gens == 1 and "queued" not in results))

        # SIGINT相当: 停止開始（graceful_shutdown は 受付停止→接続処理待ち→ロック待ち→unload）
        done = threading.Event()

        def unload():
            unloaded.append(time.monotonic())

        def shutdown():
            results["released"] = model_server.graceful_shutdown(httpd, serve, unload=unload)
            done.set()

        t3 = threading.Thread(target=shutdown, daemon=True)
        t3.start()
        time.sleep(0.4)  # 推論がまだ一時停止している間に停止処理が進む
        checks.append(("推論完了前にアンロードしない", not unloaded))

        release_at[0] = time.monotonic()
        fake.release_gen.set()
        checks.append(("停止処理が完了する", done.wait(10)))
        t1.join(timeout=10)
        t2.join(timeout=10)

        checks.append(("実行中の推論は成功で終わる", results.get("first") == 200))
        checks.append(("待機中の推論は503で終了", results.get("queued") == 503))
        checks.append(("待機中の推論を開始しない", fake.gens == 1))
        checks.append(("モデル解放済み", results.get("released") is True and len(unloaded) == 1))
        checks.append(("アンロードはロック解放後", release_at[0] is not None and unloaded[0] >= release_at[0]))
    finally:
        model_server.SHUTDOWN.set()
        try:
            httpd.shutdown()
        except Exception:  # noqa: BLE001
            pass
        httpd.server_close()
        fake.release_gen.set()
        model_server.ENGINE = None

    ok = True
    for name, passed in checks:
        passed = bool(passed)
        print(("PASS" if passed else "FAIL"), name)
        ok = ok and passed
    print("\nALL PASS" if ok else "\nSOME FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(run())
