#!/usr/bin/env python3
"""例外ログ2026: ローカル推論サーバー（127.0.0.1 のみ）。

- モデルは起動時に1回だけ読む（4bit NF4 土台 + LoRA）。
- POST /structure で {"memo": "..."} を受け取り、構造化JSONとメタ情報を返す。
- 出力は検証し、壊れていたら repair → ルールベース仮実装へフォールバック。
  壊れた出力をそのまま正解として出さない。
- 外部依存なし（Python標準ライブラリのみ）。外部ネットワークへは送信しない。

起動（モデル用Python環境で）:
  python model_server.py --adapter models/adapter --base models/base-textonly
オプション: --port 8137 / --max-new-tokens 256
ヘルス:      curl http://127.0.0.1:8137/health
構造化:      curl -XPOST http://127.0.0.1:8137/structure -d '{"memo":"..."}'
"""
import argparse
import json
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from rule_fallback import rule_based_structure  # noqa: E402

DEFAULT_ADAPTER = "models/adapter"
DEFAULT_BASE = "models/base-textonly"
DEFAULT_PORT = 8137
KEYS = {"category", "severity", "facts", "next_actions", "notify"}
SEVERITIES = {"高", "中", "低"}
CATEGORIES = [
    "荷待ち", "輸送遅延", "温度逸脱", "荷崩れ・安全", "貨物損傷", "在庫差異", "住所不備",
    "誤出荷疑い", "バーコード不良", "返品情報不足", "天候影響", "人員不足", "システム障害",
    "数量過剰", "開封疑い", "期限管理", "設備故障", "重複出荷", "港湾遅延", "危険物表示不備",
    "配達不能", "荷役時間", "不在・再配達", "情報不足", "車両故障",
]

# 段階1で採用したプロンプト。
SYSTEM = (
    "# 役割\n"
    "物流現場メモを構造化JSONに変換します。\n\n"
    "# 出力\n"
    "- 完成文はJSONオブジェクト1つのみ。Markdown・前置き・後書きはなし。\n"
    "- キーは5つのみ: `category`(文字列), `severity`(文字列), `facts`(オブジェクト), "
    "`next_actions`(文字列の配列), `notify`(文字列の配列)。\n"
    "- 値は日本語で書く。簡潔に。`next_actions` は2〜3件まで。\n"
    "- 配列・括弧を必ず閉じ、妥当なJSONにする。\n\n"
    "# severity（高・中・低のいずれか1つ）\n"
    "- 高: 冷凍・冷蔵品の温度逸脱 / けが・荷崩れ・通路閉塞など安全リスク / 誤出荷・重複など誤って顧客に届く恐れ / "
    "車両の走行不能や長時間停車 / 危険物 / 代替未定の欠員 / 荷待ちが60分超。\n"
    "- 中: 数量・住所・情報・バーコードの不備、損傷の確認、1時間前後の遅延、復旧見込みのある設備障害、"
    "出荷前の積み直しなど、確認や手配で回復できる業務影響。\n"
    "- 低: 通常範囲の記録、影響が小さく対応が確定しているもの（再配達日の確定、返品情報の確認など）。\n"
    "- 上記の基準に沿って判定し、根拠なく「中」へ寄せない。\n\n"
    "# category（25種から1つ）\n"
    "荷待ち, 輸送遅延, 温度逸脱, 荷崩れ・安全, 貨物損傷, 在庫差異, 住所不備, 誤出荷疑い, バーコード不良, "
    "返品情報不足, 天候影響, 人員不足, システム障害, 数量過剰, 開封疑い, 期限管理, 設備故障, 重複出荷, "
    "港湾遅延, 危険物表示不備, 配達不能, 荷役時間, 不在・再配達, 情報不足, 車両故障。\n"
    "- 混同注意: 伝票と実物の数量・品番が合わず断定できず確認が必要なら「情報不足」。"
    "誤った出荷・誤配の恐れは「誤出荷疑い」。バース待ち・車両待機は「荷待ち」、"
    "荷役作業そのものの時間は「荷役時間」。\n\n"
    "# facts\n"
    "- メモに書かれた事実だけを入れる。書かれていない値（温度・日時・数量など）を捏造しない。\n"
    "- 数値・数量は単位の分かる snake_case キーで入れる（例: wait_minutes, handling_minutes, "
    "delay_minutes, damaged_boxes）。該当がなければ空のオブジェクト `{}`。\n"
    "- 3キー程度に絞り、存在しないキーを列挙しすぎない。"
)


def format_prompt(memo: str) -> str:
    return f"<bos>[INST] <<SYS>>\n{SYSTEM}\n<</SYS>>\n\n{memo} [/INST] {{"


def extract_json(raw):
    """生出力からJSONを取り出す。失敗なら (None, 理由)。"""
    if not isinstance(raw, str):
        return None, "outputが文字列でない"
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        return json.loads(text), None
    except json.JSONDecodeError:
        s, e = text.find("{"), text.rfind("}")
        if 0 <= s < e:
            try:
                return json.loads(text[s:e + 1]), "JSON前後に余分な文"
            except json.JSONDecodeError as exc:
                return None, f"JSONとして読めない: {exc}"
        return None, "JSONが見つからない"


def is_valid_severity(value):
    """severityenum判定の共通化。配列・オブジェクト等でもTypeErrorにしない。"""
    return isinstance(value, str) and value in SEVERITIES


def validate_structure(obj):
    """5キー・型・severity enum を検証して問題点リストを返す（空なら妥当）。"""
    problems = []
    if not isinstance(obj, dict):
        return [f"トップが辞書でない: {type(obj).__name__}"]
    if set(obj) != KEYS:
        problems.append(f"キーが5つでない: {sorted(obj)}")
    if not is_valid_severity(obj.get("severity")):
        problems.append(f"severityがenum外: {obj.get('severity')!r}")
    if not isinstance(obj.get("facts"), dict):
        problems.append("factsが辞書でない")
    for k in ("next_actions", "notify"):
        v = obj.get(k)
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            problems.append(f"{k}が文字列リストでない")
    if not isinstance(obj.get("category"), str) or not obj.get("category"):
        problems.append("categoryが空でない文字列でない")
    return problems


def decide_response(raw, memo):
    """生出力を検証し、model / repaired / fallback のいずれかで結果を確定する。

    - 生出力が妥当な5キーJSON → model（そのまま返す）
    - 生出力が読めたが型が壊れ → 妥当なフィールドだけ残し、欠落はルールベースで補完 → repaired
    - 生出力が読めない → ルールベースのみ → fallback
    壊れた出力をそのまま正解にしない。戻り値: (result_obj, source, raw_valid, problems)
    """
    obj, _note = extract_json(raw) if raw is not None else (None, None)
    if isinstance(obj, dict) and not validate_structure(obj):
        return obj, "model", True, []

    problems = validate_structure(obj) if isinstance(obj, dict) else ["解析失敗"]
    fb = rule_based_structure(memo)
    if not isinstance(obj, dict):
        return fb, "fallback", False, problems

    merged = dict(fb)  # fb は常に妥当な型。模型の個別検証を通った値だけ上書きする
    if isinstance(obj.get("category"), str) and obj["category"]:
        merged["category"] = obj["category"]
    if is_valid_severity(obj.get("severity")):
        merged["severity"] = obj["severity"]
    if isinstance(obj.get("facts"), dict):
        merged["facts"] = obj["facts"]
    for k in ("next_actions", "notify"):
        v = obj.get(k)
        if isinstance(v, list) and all(isinstance(x, str) for x in v):
            merged[k] = v
    if not validate_structure(merged):
        return merged, "repaired", False, problems
    return fb, "fallback", False, problems


# 停止フラグ: 立つと新規推論の受付を止め、ロック待ちの保留も生成前にやめる。
# 停止時はこれを立ててから実行中推論のロック解放を待ち、モデルを解放する。
SHUTDOWN = threading.Event()
SHUTDOWN_WAIT_S = 120.0


class ShuttingDown(Exception):
    """停止開始のため新規推論の受け付けを断った。"""


class ModelEngine:
    def __init__(self, adapter, base, max_new_tokens):
        self.lock = threading.Lock()
        self.max_new_tokens = max_new_tokens
        self._load(adapter, base)

    def _load(self, adapter, base):
        import torch
        from peft import PeftModel
        from transformers import (
            AutoTokenizer, BitsAndBytesConfig, Gemma3ForCausalLM, Gemma3TextConfig,
        )
        if not torch.cuda.is_available():
            raise RuntimeError("CUDAが見えません。GPU状態を確認してください。")
        self.torch = torch
        tok = AutoTokenizer.from_pretrained(adapter)
        cfg = Gemma3TextConfig.from_pretrained(adapter)
        cfg.use_cache = True
        bnb = BitsAndBytesConfig(
            load_in_4bit=True, bnb_4bit_quant_type="nf4",
            bnb_4bit_use_double_quant=True, bnb_4bit_compute_dtype=torch.bfloat16,
        )
        model = Gemma3ForCausalLM.from_pretrained(
            base, config=cfg, quantization_config=bnb,
            dtype=torch.bfloat16, device_map={"": 0},
        )
        model = PeftModel.from_pretrained(model, adapter)
        model.eval()
        self.tokenizer, self.model = tok, model

    def _acquire_lock(self):
        # ロック待ちの間も停止フラグを再確認し、停止開始後は新規生成を開始しない
        while True:
            if SHUTDOWN.is_set():
                return False
            if self.lock.acquire(timeout=0.1):
                # フラグ確認から取得までの間に停止が始まっていたら離れてやめる
                # （待機側の「ロック空き→解放」判定に紛れ込まないため）
                if SHUTDOWN.is_set():
                    self.lock.release()
                    return False
                return True

    def generate_raw(self, memo):
        text = format_prompt(memo)
        if not self._acquire_lock():
            raise ShuttingDown()
        try:
            inputs = self.tokenizer(text, return_tensors="pt", add_special_tokens=False).to("cuda")
            with self.torch.no_grad():
                out = self.model.generate(
                    **inputs, max_new_tokens=self.max_new_tokens, do_sample=False,
                    repetition_penalty=1.1, eos_token_id=self.tokenizer.eos_token_id,
                    pad_token_id=self.tokenizer.pad_token_id,
                )
            new = out[0][inputs["input_ids"].shape[1]:]
            return "{" + self.tokenizer.decode(new, skip_special_tokens=True).strip()
        finally:
            self.lock.release()


ENGINE = None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # メモ本文や秘密をログに出さないため、要求行は出さない。
        return

    def _send(self, code, payload, ctype="application/json; charset=utf-8"):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self._send(204, {})

    def do_GET(self):
        if self.path.startswith("/health"):
            self._send(200, {"status": "ok", "model_loaded": ENGINE is not None})
        elif self.path in ("/", "/index.html"):
            try:
                html = (HERE / "index.html").read_bytes()
            except OSError:
                self._send(404, {"error": "index.html が見つからない"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self.path.startswith("/structure"):
            self._send(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            memo = (data.get("memo") or "").strip()
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send(400, {"error": "JSONボディが不正です"})
            return
        if not memo:
            self._send(400, {"error": "memo が空です"})
            return
        if ENGINE is None:
            res = rule_based_structure(memo)
            self._send(200, {"result": res, "meta": {"source": "fallback", "reason": "model_unavailable"}})
            return
        if SHUTDOWN.is_set():
            self._send(503, {"error": "サーバー停止中のため新しい推論は受け付けません"})
            return

        t0 = time.perf_counter()
        try:
            raw = ENGINE.generate_raw(memo)
            gen_ms = round((time.perf_counter() - t0) * 1000)
            result, source, raw_valid, _problems = decide_response(raw, memo)
        except ShuttingDown:
            self._send(503, {"error": "サーバー停止中のため新しい推論は受け付けません"})
            return
        except Exception as exc:  # noqa: BLE001 - 壊れた出力を正解にしない
            self._send(500, {
                "result": rule_based_structure(memo),
                "meta": {"source": "fallback", "reason": f"error: {type(exc).__name__}"},
            })
            return
        self._send(200, {
            "result": result,
            "meta": {
                "source": source,
                "model_used": source in ("model", "repaired"),
                "raw_valid": raw_valid,
                "category_known": result.get("category") in CATEGORIES,
                "elapsed_ms": gen_ms,
            },
        })


def begin_shutdown():
    """停止開始。新規推論の受付を止め、ロック待ちの保留も停止フラグで落とす。"""
    SHUTDOWN.set()


def wait_engine_idle(timeout=SHUTDOWN_WAIT_S):
    """実行中の推論がロックを解放するまで待つ。解放済みなら True、時間切れなら False。"""
    eng = ENGINE
    if eng is None:
        return True
    deadline = time.monotonic() + timeout
    while True:
        if eng.lock.acquire(blocking=False):
            eng.lock.release()
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def graceful_shutdown(httpd, serve_thread=None, unload=None, timeout=SHUTDOWN_WAIT_S):
    """受付停止 → 接続処理の終了 → 実行中推論のロック解放待ち → モデル解放の順で止める。

    ThreadingHTTPServer のデーモンリクエストスレッドは server_close() を待たないため、
    推論中に解放(_unload)して tokenizer 等を削除されないよう順序をここで保証する。
    時間切れで推論が終わらなかった場合はモデルを解放せず False を返す。
    """
    if unload is None:
        unload = _unload
    begin_shutdown()
    httpd.shutdown()
    if serve_thread is not None:
        serve_thread.join(timeout=5)
    httpd.server_close()
    if wait_engine_idle(timeout):
        unload()
        return True
    print("[server] 推論が時間内に終わらず、モデルは解放しませんでした", file=sys.stderr)
    return False


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--adapter", default=DEFAULT_ADAPTER)
    ap.add_argument("--base", default=DEFAULT_BASE)
    ap.add_argument("--max-new-tokens", type=int, default=256)
    args = ap.parse_args()

    # bind は 127.0.0.1 のみ（外部インターフェースには出さない）
    if args.host not in ("127.0.0.1", "localhost"):
        print("host は 127.0.0.1 のみを許可します。", file=sys.stderr)
        return 2

    print(f"[server] モデル読込中… adapter={args.adapter}")
    t_load = time.perf_counter()
    global ENGINE
    try:
        ENGINE = ModelEngine(args.adapter, args.base, args.max_new_tokens)
    except Exception as exc:  # noqa: BLE001
        print(f"[server] モデル読込に失敗: {exc}", file=sys.stderr)
        return 3
    print(f"[server] 読込完了 {time.perf_counter() - t_load:.1f}s")
    if torch_free := _peak_mib():
        print(f"[server] peak VRAM {torch_free} MiB")

    # keep-alive のアイドル接続が後続接続を止めないよう、接続ごとにスレッドで処理する
    # （推論自体は ModelEngine.lock で直列化される）。bind は127.0.0.1のみ。
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[server] listening http://{args.host}:{args.port}  (Ctrl-Cで停止)")

    # バックグラウンド起動でSIGINTが無視されても確実に止められるよう明示的に張る
    stop = threading.Event()

    def _handle(signum, frame):  # noqa: ARG001
        print(f"\n[server] signal {signum} を受信、停止します")
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle)
        except (ValueError, OSError):
            pass

    serve_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    serve_thread.start()
    stop.wait()
    if graceful_shutdown(httpd, serve_thread):
        print("[server] モデル解放完了")
    return 0


def _peak_mib():
    try:
        return round(ENGINE.torch.cuda.max_memory_allocated() / 1024 / 1024)
    except Exception:  # noqa: BLE001
        return 0


def _unload():
    global ENGINE
    if ENGINE is None:
        return
    try:
        del ENGINE.model
        del ENGINE.tokenizer
        ENGINE.torch.cuda.empty_cache()
    except Exception:  # noqa: BLE001
        pass
    ENGINE = None


if __name__ == "__main__":
    sys.exit(main())
