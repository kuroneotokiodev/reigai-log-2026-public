#!/usr/bin/env python3
"""HTTPサーバーの2接続検証（モデル・GPU不要）。

ThreadingHTTPServer により、keep-alive でアイドルになった接続が
後続の別接続（HTTP/1.1）をブロックしないことを確認する。
ENGINE は None のまま（ルールベースフォールバック）で起動する。
実行: python3 test_server_concurrency.py
"""
import http.client
import json
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import model_server  # noqa: E402


def start_server():
    model_server.ENGINE = None
    httpd = model_server.ThreadingHTTPServer(("127.0.0.1", 0), model_server.Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd


def send_recv(conn, method, path, body=None):
    headers = {"Connection": "keep-alive"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=body, headers=headers)
    resp = conn.getresponse()
    payload = resp.read()
    return resp.status, payload


def run():
    checks = []
    httpd = start_server()
    host, port = httpd.server_address
    try:
        # 接続Aを keep-alive で確保し、リクエスト1回 after にアイドル状態にする
        a = http.client.HTTPConnection(host, port, timeout=5)
        status, _ = send_recv(a, "GET", "/health")
        checks.append(("接続Aのhealthが200", status == 200))

        # Aを生かしたまま接続BでPOSTが完了すること（Aが_acceptループを占有しない）
        b = http.client.HTTPConnection(host, port, timeout=5)
        status, payload = send_recv(b, "POST", "/structure",
                                    json.dumps({"memo": "荷待ちが1時間20分"},
                                               ensure_ascii=False).encode("utf-8"))
        data = json.loads(payload.decode("utf-8"))
        checks.append(("アイドル接続Aの下で接続Bが200", status == 200))
        checks.append(("接続Bでfallbackメタが返る",
                       data.get("meta", {}).get("source") == "fallback"))

        # 同じ keep-alive 接続Aは引き続き使えること
        status, _ = send_recv(a, "GET", "/health")
        checks.append(("接続Aの再利用", status == 200))

        # 3接続目を並列実行しても詰まらないこと
        results = []

        def worker():
            try:
                c = http.client.HTTPConnection(host, port, timeout=5)
                s, _p = send_recv(c, "GET", "/health")
                results.append(s == 200)
                c.close()
            except (OSError, http.client.HTTPException):
                results.append(False)

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        checks.append(("並列3接続が完了", results == [True] * 3))

        # ThreadingHTTPServer であること（daemon_threads含む）
        checks.append(("ThreadingHTTPServerへ移行済み",
                       isinstance(httpd, model_server.ThreadingHTTPServer)
                       and httpd.daemon_threads is True))

        a.close()
        b.close()
    finally:
        httpd.shutdown()
        httpd.server_close()

    ok = True
    for name, passed in checks:
        print(("PASS" if passed else "FAIL"), name)
        ok = ok and passed
    print("\nALL PASS" if ok else "\nSOME FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(run())
