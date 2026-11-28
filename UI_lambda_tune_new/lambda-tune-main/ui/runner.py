"""Cầu nối mỏng giữa giao diện Streamlit và λ-Tune.

Không chứa thuật toán. Việc của file này:
  - tách workload SQL thành list (query_id, sql) đúng định dạng lõi nhận;
  - kiểm tra điều kiện chạy (config.ini, khóa LLM, kết nối DB) và báo lỗi rõ ràng;
  - chạy ui/worker.py trong tiến trình con, gom log thật;
  - đọc reports.json và các file cấu hình mà lõi ghi ra để dựng kết quả.

Hợp đồng (tương đương POST /api/runs và GET /api/runs/{id} nhưng là hàm Python, vì dùng Streamlit):
  start_run({workload, cores, ram_gb, dbms, k, db, user}) -> run_id
  get_run(run_id) -> {status: "running"|"done"|"error", log: [str], result, error, stages, events}
  log     = các dòng thật, mỗi dòng gắn nhãn [GĐ1]..[GĐ4] hoặc [--] (trước giai đoạn 1)
  stages  = {1..4: {name, status: pending|running|done|error, lines: [str]}}
  events  = [{seq, stage, type: start|end|data|info|error, source: core|adapter, text}]
  result  = {best_id, criterion, n_queries, configs: [{id, name, commands, metrics}], reasons: [str]}
"""
from __future__ import annotations

import collections
import configparser
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid

UI_DIR = os.path.dirname(os.path.abspath(__file__))
if UI_DIR not in sys.path:
    sys.path.insert(0, UI_DIR)

import events  # noqa: E402  (ui/events.py: dòng log -> sự kiện theo giai đoạn)

# Tăng số này mỗi khi đổi cấu trúc dữ liệu get_run() trả về. ui/app.py so sánh để phát hiện việc server Streamlit
# còn giữ runner bản cũ trong bộ nhớ (Streamlit đọc lại app.py ở mỗi lần chạy nhưng không luôn nạp lại module).
API_VERSION = 6


def _find_root() -> str:
    """Thư mục chứa package lambdatune. Đặt LAMBDATUNE_ROOT nếu bố cục khác."""
    parent = os.path.dirname(UI_DIR)
    candidates = [os.environ.get("LAMBDATUNE_ROOT"), parent, os.path.join(parent, "lambda-tune")]
    for c in candidates:
        if c and os.path.isfile(os.path.join(c, "lambdatune", "run_lambdatune.py")):
            return os.path.abspath(c)
    raise RuntimeError("Không tìm thấy thư mục chứa lambdatune/run_lambdatune.py. "
                       "Đặt biến môi trường LAMBDATUNE_ROOT trỏ tới thư mục đó.")


ROOT = _find_root()
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

CONFIG_PATH = os.path.join(ROOT, "lambdatune", "resources", "config.ini")
RUNS_DIR = os.path.join(UI_DIR, "runs")
WORKER = os.path.join(UI_DIR, "worker.py")
MAX_LOG_LINES = 5000

# Chỉ Postgres dùng được thật: mysqldriver.py thiếu get_current_global_config, get_db_schema và
# explain(explain_json=...), mà configuration_selector.py:239 và compress_query_plans.py:90,95 gọi tới.
SUPPORTED_DBMS = ["POSTGRES"]

CRITERION = ("Tổng thời gian chạy query (total_query_execution_time) nhỏ nhất trong các cấu hình chạy hết "
             "workload. Thời gian tạo index không được tính "
             "(configuration_selector.py:299-306). Lõi không trả về cấu hình tốt nhất, "
             "giao diện áp dụng lại đúng tiêu chí này lên reports.json.")


# --------------------------------------------------------------------------- workload

# Câu lệnh đã bắt buộc bắt đầu bằng SELECT/WITH nên DDL không thể xuất hiện; chỉ cần chặn DML trong CTE
# (WITH x AS (DELETE ...)) và SELECT ... INTO (tạo bảng).
_FORBIDDEN = re.compile(r"\b(insert|update|delete|merge|into)\b", re.IGNORECASE)


def _strip_literals_and_comments(sql: str) -> str:
    out = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    out = re.sub(r"--[^\n]*", " ", out)
    out = re.sub(r"'(?:[^']|'')*'", "''", out)
    out = re.sub(r'"(?:[^"]|"")*"', '""', out)
    return out


def split_workload(text: str) -> list[tuple[str, str]]:
    """Tách text thành [(query_id, sql)], bỏ qua dấu ; trong chuỗi và comment.

    Chỉ nhận SELECT / WITH: lõi thực thi nguyên văn từng query trên DB bằng tài khoản trong config.ini.
    """
    statements, buf, i, n, quote = [], [], 0, len(text), None
    while i < n:
        ch = text[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                if i + 1 < n and text[i + 1] == quote:
                    buf.append(text[i + 1])
                    i += 1
                else:
                    quote = None
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif text.startswith("--", i):
            j = text.find("\n", i)
            j = n if j == -1 else j
            buf.append(text[i:j])
            i = j
            continue
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j == -1 else j + 2
            buf.append(text[i:j])
            i = j
            continue
        elif ch == ";":
            statements.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    statements.append("".join(buf))

    queries = []
    for raw in statements:
        sql = raw.strip()
        body = _strip_literals_and_comments(sql).strip()
        if not body:
            continue  # rỗng hoặc chỉ có comment
        first = body.split(None, 1)[0].lower()
        if first not in ("select", "with"):
            raise ValueError(f"Query {len(queries) + 1} bắt đầu bằng '{first.upper()}'. Chỉ nhận SELECT hoặc WITH "
                             f"vì λ-Tune chạy nguyên văn từng query trên DB.")
        bad = _FORBIDDEN.search(body)
        if bad:
            raise ValueError(f"Query {len(queries) + 1} chứa từ khóa '{bad.group(1).upper()}'. "
                             f"Chỉ nhận query chỉ-đọc (SELECT/WITH) vì λ-Tune chạy nguyên văn trên DB.")
        queries.append((f"q{len(queries) + 1:02d}", sql))
    if not queries:
        raise ValueError("Workload trống: nhập ít nhất một câu SELECT.")
    return queries


# --------------------------------------------------------------------------- điều kiện chạy

def read_settings() -> dict:
    """Thông tin không bí mật từ config.ini để hiển thị. Không bao giờ trả khóa API hay mật khẩu."""
    cp = configparser.ConfigParser()
    found = cp.read(CONFIG_PATH, encoding="utf-8")
    pg = cp["POSTGRES"] if "POSTGRES" in cp else {}
    lt = cp["LAMBDA_TUNE"] if "LAMBDA_TUNE" in cp else {}
    return {
        "config_found": bool(found),
        "llm": lt.get("llm", "").strip(),
        "host": pg.get("host", "localhost"),
        "port": pg.get("port", "5432"),
        "user": pg.get("user", ""),
        "docker_container": pg.get("docker_container", ""),
        "service_name": pg.get("service_name", ""),
    }


def detect_hardware() -> tuple[int, int]:
    """(cores, ram_gb) bằng đúng hàm dò của lõi (utils.py:167,172)."""
    from lambdatune.utils import detect_cpu_cores, detect_memory_gb
    return detect_cpu_cores(), detect_memory_gb()


def check_ready(db: str, user: str | None = None) -> list[str]:
    """Trả về danh sách vấn đề chặn việc chạy (rỗng nghĩa là sẵn sàng)."""
    if not os.path.isfile(CONFIG_PATH):
        return [f"Không thấy file cấu hình {CONFIG_PATH}. Xem HUONG_DAN_CHAY.md, Bước 2."]

    problems = []
    cp = configparser.ConfigParser()
    cp.read(CONFIG_PATH, encoding="utf-8")
    s = read_settings()

    # LLM: kiểm tra có khóa, không gọi mạng.
    model = s["llm"]
    if not model:
        problems.append("config.ini thiếu [LAMBDA_TUNE] llm (tên model LiteLLM).")
    else:
        provider = model.split("/")[0] if "/" in model else "openai"
        keys = {"openai": ("OPENAI_API_KEY", "openai_key"), "anthropic": ("ANTHROPIC_API_KEY", "anthropic_key")}
        if provider in keys:
            env_name, ini_name = keys[provider]
            value = os.environ.get(env_name) or (cp["LAMBDA_TUNE"].get(ini_name, "") if "LAMBDA_TUNE" in cp else "")
            if not value or value.strip() in ("", "-"):
                problems.append(f"Chưa có khóa API cho '{provider}': đặt biến môi trường {env_name} "
                                f"hoặc {ini_name} trong config.ini.")

    # Container Docker mà lõi sẽ restart sau mỗi lần đổi tham số.
    container = s["docker_container"]
    if container:
        try:
            r = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", container],
                               capture_output=True, text=True, timeout=20)
            if r.returncode != 0:
                problems.append(f"Container '{container}' (docker_container trong config.ini) không tồn tại "
                                f"hoặc Docker chưa chạy.")
            elif r.stdout.strip() != "true":
                problems.append(f"Container '{container}' đang tắt. Chạy: docker start {container}")
        except FileNotFoundError:
            problems.append("config.ini đặt docker_container nhưng không tìm thấy lệnh 'docker'.")
        except subprocess.TimeoutExpired:
            problems.append("Lệnh 'docker inspect' không phản hồi, Docker Desktop có thể chưa sẵn sàng.")

    # Kết nối DB
    pw = os.environ.get("LAMBDATUNE_DB_PASSWORD") or (cp["POSTGRES"].get("password") if "POSTGRES" in cp else None)
    try:
        import psycopg2
        kwargs = {"host": s["host"], "port": int(s["port"]), "user": user or s["user"], "dbname": db,
                  "connect_timeout": 5}
        if pw:
            kwargs["password"] = pw
        psycopg2.connect(**kwargs).close()
    except Exception as e:
        # libpq liệt kê từng địa chỉ đã thử (localhost -> ::1 rồi 127.0.0.1); nguyên nhân thật thường ở dòng sau.
        lines = [ln.strip() for ln in str(e).splitlines() if ln.strip()]
        msg = " | ".join(lines) if lines else type(e).__name__
        problems.append(f"Không kết nối được DB '{db}' tại {s['host']}:{s['port']}: {msg}")
    return problems


# --------------------------------------------------------------------------- chạy nền

class _Run:
    def __init__(self, run_id: str, run_dir: str, n_queries: int, k: int, cores: int | None = None,
                 ram_gb: int | None = None, dbms: str = "POSTGRES", step_mode: bool = False,
                 initial_timeout: float = 10.0, timeout_interval: float = 10.0):
        self.id = run_id
        self.dir = run_dir
        self.n_queries = n_queries
        self.k = k
        self.cores = cores
        self.ram_gb = ram_gb
        self.dbms = dbms
        self.step_mode = step_mode
        self.initial_timeout = initial_timeout
        self.timeout_interval = timeout_interval
        self.queries: list = []  # [(query_id, sql)] để hiện đoạn đầu câu SQL trong tooltip
        self.status = "running"
        self.paused_after: int | None = None
        self.next_stage: int | None = None
        self.cancelled = False
        self.log = collections.deque(maxlen=MAX_LOG_LINES)
        self.tracker = events.Tracker(n_queries, k, step_mode=step_mode)
        self.result = None
        self.error = None
        self.proc = None
        self.started_at = time.time()
        self.finished_at = None
        self.lock = threading.Lock()


_RUNS: dict[str, _Run] = {}
_REGISTRY_LOCK = threading.Lock()


def active_run_id() -> str | None:
    with _REGISTRY_LOCK:
        for r in _RUNS.values():
            if r.status in ("running", "paused"):
                return r.id
    return None


def start_run(params: dict) -> str:
    """Khởi động một lần chạy. Chỉ cho một lần tại một thời điểm vì lõi restart và reset DB dùng chung."""
    queries = split_workload(params["workload"])
    if params["dbms"] not in SUPPORTED_DBMS:
        raise ValueError(f"DBMS '{params['dbms']}' chưa được hỗ trợ.")
    step_mode = bool(params.get("step_mode", False))
    initial_timeout = float(params.get("initial_timeout", 10.0))
    timeout_interval = float(params.get("timeout_interval", 10.0))
    if initial_timeout <= 0:
        raise ValueError("Timeout ban đầu phải lớn hơn 0.")
    if timeout_interval <= 1:
        raise ValueError("Hệ số bước nhảy (α) phải lớn hơn 1 để timeout tăng sau mỗi vòng.")

    with _REGISTRY_LOCK:
        if any(r.status in ("running", "paused") for r in _RUNS.values()):
            raise RuntimeError("Đang có một lần chạy khác. Đợi nó kết thúc hoặc dừng hẳn trước khi chạy mới.")

        run_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        run_dir = os.path.join(RUNS_DIR, run_id)
        os.makedirs(run_dir, exist_ok=True)
        run = _Run(run_id, run_dir, len(queries), int(params["k"]), cores=int(params["cores"]),
                   ram_gb=int(params["ram_gb"]), dbms=params["dbms"], step_mode=step_mode,
                   initial_timeout=initial_timeout, timeout_interval=timeout_interval)
        run.queries = queries

        params_path = os.path.join(run_dir, "params.json")
        with open(params_path, "w", encoding="utf-8") as f:
            json.dump({"root": ROOT, "run_dir": run_dir, "queries": queries, "cores": int(params["cores"]),
                       "ram_gb": int(params["ram_gb"]), "dbms": params["dbms"], "k": int(params["k"]),
                       "db": params["db"], "user": params.get("user") or "", "step_mode": step_mode,
                       "initial_timeout": initial_timeout, "timeout_interval": timeout_interval},
                      f, ensure_ascii=False, indent=2)

        env = dict(os.environ, PYTHONUTF8="1", PYTHONUNBUFFERED="1")
        run.proc = subprocess.Popen([sys.executable, WORKER, params_path], cwd=ROOT, env=env,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, encoding="utf-8", errors="replace", bufsize=1)
        _RUNS[run_id] = run

    threading.Thread(target=_pump, args=(run,), daemon=True).start()
    return run_id


def resume_run(run_id: str, overrides: dict | None = None) -> bool:
    """Cho phép tiến trình con đang tạm dừng chạy tiếp sang giai đoạn kế tiếp (có thể kèm tham số cập nhật)."""
    run = _RUNS.get(run_id)
    if run is None:
        return False
    clean_overrides: dict = {}
    if overrides:
        if "initial_timeout" in overrides:
            t = float(overrides["initial_timeout"])
            if t <= 0:
                raise ValueError("Timeout ban đầu phải lớn hơn 0.")
            clean_overrides["initial_timeout"] = t
        if "timeout_interval" in overrides:
            step = float(overrides["timeout_interval"])
            if step <= 1:
                raise ValueError("Hệ số bước nhảy (α) phải lớn hơn 1.")
            clean_overrides["timeout_interval"] = step
    with run.lock:
        if run.status != "paused" or run.cancelled or run.proc is None or run.proc.stdin is None:
            return False
        payload = "continue\n"
        if clean_overrides:
            payload = "continue " + json.dumps(clean_overrides, separators=(",", ":")) + "\n"
        try:
            run.proc.stdin.write(payload)
            run.proc.stdin.flush()
        except OSError:
            return False
        if "initial_timeout" in clean_overrides:
            run.initial_timeout = clean_overrides["initial_timeout"]
        if "timeout_interval" in clean_overrides:
            run.timeout_interval = clean_overrides["timeout_interval"]
        run.status = "running"
        run.paused_after = None
        run.next_stage = None
        run.tracker.paused_after = None
        run.tracker.next_stage = None
        return True


def cancel_run(run_id: str) -> bool:
    """Dừng hẳn lần chạy đang chạy hoặc đang tạm dừng."""
    run = _RUNS.get(run_id)
    if run is None:
        return False
    proc = None
    was_paused = False
    with run.lock:
        if run.status not in ("running", "paused"):
            return False
        was_paused = run.status == "paused"
        run.cancelled = True
        run.paused_after = None
        run.next_stage = None
        run.tracker.paused_after = None
        run.tracker.next_stage = None
        if was_paused:
            run.status = "cancelled"
        proc = run.proc
    if proc is not None and proc.poll() is None:
        if was_paused and proc.stdin is not None:
            try:
                proc.stdin.write("abort\n")
                proc.stdin.flush()
                proc.stdin.close()
            except OSError:
                proc.terminate()
        else:
            try:
                proc.terminate()
            except OSError:
                pass
    return True


def _pump(run: _Run) -> None:
    log_path = os.path.join(run.dir, "run.log")
    stream_path = os.path.join(run.dir, "stream.jsonl")  # luồng thô kèm mốc thời gian, dùng để phát lại/kiểm thử
    try:
        with open(log_path, "w", encoding="utf-8") as log_file, open(stream_path, "w", encoding="utf-8") as stream:
            for line in run.proc.stdout:
                line = line.rstrip("\r\n")
                ts = time.time()  # mốc lúc đọc dòng; dùng để ước lượng thời gian tạo index (ui/flow.py)
                stream.write(json.dumps({"t": ts, "line": line}, ensure_ascii=False) + "\n")
                stream.flush()
                with run.lock:
                    stage = run.tracker.feed(line, ts)  # mỗi dòng thật -> sự kiện; cho biết dòng thuộc GĐ nào
                    if not run.cancelled:
                        if run.tracker.paused_after is not None:
                            run.status = "paused"
                            run.paused_after = run.tracker.paused_after
                            run.next_stage = run.tracker.next_stage
                        elif run.status == "paused" and run.tracker.paused_after is None:
                            run.status = "running"
                            run.paused_after = None
                            run.next_stage = None
                    if stage is events.HIDDEN:  # dòng dữ liệu nội bộ [ui-data]: không hiện trong hộp log
                        continue
                    labeled = f"[GĐ{stage}] {line}" if stage else f"[--] {line}"
                    run.log.append(labeled)
                log_file.write(labeled + "\n")
                log_file.flush()
        rc = run.proc.wait()
        if run.cancelled:
            with run.lock:
                run.tracker.process_cancelled()
                run.paused_after = None
                run.next_stage = None
                run.status = "cancelled"
            return
        if rc != 0:
            msg = _last_error_line(run) or f"Tiến trình kết thúc với mã {rc}."
            with run.lock:
                run.tracker.process_failed(msg)
            raise RuntimeError(msg)
        with run.lock:
            run.tracker.process_ok()
        try:
            result = _build_result(run)
        except Exception as e:  # noqa: BLE001
            with run.lock:
                run.tracker.result_failed(str(e))
            raise
        with run.lock:
            run.tracker.result_ready(result)
            run.result = result
            run.paused_after = None
            run.next_stage = None
            run.status = "done"
    except Exception as e:  # noqa: BLE001  (hiển thị mọi lỗi lên giao diện)
        with run.lock:
            run.paused_after = None
            run.next_stage = None
            run.error = f"{type(e).__name__}: {e}" if not isinstance(e, RuntimeError) else str(e)
            run.status = "error"
    finally:
        if run.proc is not None and run.proc.stdin is not None:
            try:
                run.proc.stdin.close()
            except OSError:
                pass
        run.finished_at = time.time()
        try:
            with open(os.path.join(run.dir, "events.jsonl"), "w", encoding="utf-8") as f:
                with run.lock:
                    for ev in run.tracker.events:
                        f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        except OSError:
            pass


def _last_error_line(run: _Run) -> str:
    with run.lock:
        lines = [re.sub(r"^\[(GĐ\d|--)\] ", "", ln) for ln in run.log if ln.strip()]
    for ln in reversed(lines):
        if re.match(r"^[\w.]+(Error|Exception|Exit)\b", ln) or ln.startswith(("Exception", "Traceback")):
            return ln
    return lines[-1] if lines else ""


def get_flow(run_id: str) -> dict | None:
    """Dữ liệu cho tab 'Quy trình chạy' (xem ui/flow.py). None nếu không có lần chạy."""
    import flow  # nạp muộn để lỗi ở flow.py không làm hỏng việc nhập runner
    run = _RUNS.get(run_id)
    if run is None:
        return None
    with run.lock:
        state = run.tracker.flow_state()
        init_t = run.initial_timeout
        t_step = run.timeout_interval
    return flow.build(state, run.dir, k=run.k, n_queries=run.n_queries, cores=run.cores, ram_gb=run.ram_gb,
                      dbms=run.dbms, queries=run.queries, initial_timeout=init_t, timeout_interval=t_step)


def get_run(run_id: str) -> dict:
    run = _RUNS.get(run_id)
    if run is None:
        return {"status": "error", "log": [], "result": None, "error": f"Không có lần chạy '{run_id}'.",
                "stages": {}, "events": [], "step_mode": False, "paused_after": None, "next_stage": None,
                "initial_timeout": 10.0, "timeout_interval": 10.0}
    with run.lock:
        return {"status": run.status, "log": list(run.log), "result": run.result, "error": run.error,
                "run_dir": run.dir, "stages": run.tracker.snapshot(), "events": list(run.tracker.events),
                "step_mode": run.step_mode, "paused_after": run.paused_after, "next_stage": run.next_stage,
                "initial_timeout": run.initial_timeout, "timeout_interval": run.timeout_interval}


# --------------------------------------------------------------------------- kết quả

_ID_RE = re.compile(r"_(\d+)_(\d{9,})$")


def _build_result(run: _Run) -> dict:
    reports_path = os.path.join(run.dir, "out", "reports.json")
    if not os.path.isfile(reports_path):
        raise RuntimeError("Tiến trình kết thúc nhưng không có out/reports.json (lõi không ghi kết quả).")
    with open(reports_path, encoding="utf-8") as f:
        reports = json.load(f)

    by_config = collections.OrderedDict()
    for entry in reports:  # mỗi entry là một (config, round)
        by_config.setdefault(entry["config_id"], []).append(entry)

    cfg_dir = os.path.join(run.dir, "configs")
    configs = []
    for cid, entries in by_config.items():
        last = entries[-1]
        path = os.path.join(cfg_dir, cid + ".json")
        commands = []
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                resp = json.load(f).get("response") or {}
            commands = resp.get("commands", []) if isinstance(resp, dict) else []
        m = _ID_RE.search(cid)
        configs.append({
            "id": cid,
            "order": int(m.group(1)) if m else len(configs),
            "commands": commands,
            "metrics": {
                "completed": bool(last["completed"]),
                "queries_done": last["queries_completed_total"],
                "queries_total": run.n_queries,
                "query_time_s": last["total_query_execution_time"],
                "index_time_s": sum(e["round_index_creation_time"] for e in entries),
                "indexes_created": last["num_indexes_created_total"],
                "indexes_total": last["num_indexes_total"],
                "rounds": len(entries),
            },
        })
    configs.sort(key=lambda c: c["order"])
    for i, c in enumerate(configs):
        c["name"] = f"Cấu hình {i + 1}"

    done = sorted((c for c in configs if c["metrics"]["completed"]), key=lambda c: c["metrics"]["query_time_s"])
    best = done[0] if done else None
    reasons = _reasons(best, done, configs, run)
    return {"best_id": best["id"] if best else None, "criterion": CRITERION, "n_queries": run.n_queries,
            "configs": configs, "reasons": reasons}


def _reasons(best, done, configs, run) -> list[str]:
    """Mọi câu đều suy ra từ số liệu trong reports.json."""
    if best is None:
        # Không viết "hết max_rounds": lõi không bao giờ tăng rounds_ran nên max_rounds không có tác dụng.
        return ["Không cấu hình nào chạy hết workload nên không chọn được cấu hình tốt nhất."]
    m = best["metrics"]
    out = [f"{best['name']} chạy hết {m['queries_done']}/{m['queries_total']} query trong {m['query_time_s']:.2f}s."]
    if len(done) >= 2:
        second = done[1]
        t2 = second["metrics"]["query_time_s"]
        if t2 > 0:
            out.append(f"Nhanh hơn cấu hình hạng 2 ({second['name']}: {t2:.2f}s) "
                       f"{(t2 - m['query_time_s']) / t2 * 100:.1f}%.")
        if len(done) > 2:
            out.append(f"Có {len(done)} cấu hình chạy hết workload.")
    elif run.k == 1:
        out.append("Chỉ sinh 1 cấu hình nên không có cấu hình nào khác để so sánh.")
    else:
        out.append("Là cấu hình duy nhất chạy hết workload.")
    not_done = [c for c in configs if not c["metrics"]["completed"]]
    if not_done:
        detail = ", ".join(f"{c['name']} ({c['metrics']['queries_done']}/{c['metrics']['queries_total']} query)"
                           for c in not_done)
        out.append(f"{len(not_done)} cấu hình không chạy hết workload: {detail}.")
    out.append(f"Tạo {m['indexes_created']}/{m['indexes_total']} index, mất {m['index_time_s']:.2f}s "
               f"(không tính vào tiêu chí chọn).")
    return out
