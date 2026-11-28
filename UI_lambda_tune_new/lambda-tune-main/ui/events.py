"""Biến từng dòng stdout của tiến trình λ-Tune thành sự kiện theo 4 giai đoạn.

Không đoán tiến độ: mỗi sự kiện đến từ một dòng log/print thật. Dòng không khớp mẫu nào được gắn
vào giai đoạn hiện tại với type "info". Giai đoạn mà lõi không có dòng log thì ghi rõ trong ánh xạ.

Ánh xạ (file:dòng của lambdatune/):
  GĐ1 Nén workload, tạo prompt
        bắt đầu : KHÔNG CÓ dòng của lõi -> dùng dòng "[ui] bắt đầu:" do ui/worker.py in ngay trước khi gọi
                  get_configurations_with_compression (nguồn "adapter")
        kết thúc: print(prompt) gpt4.py:139, khối prompt kết thúc ở dòng "}" của output_format()
        dữ liệu : số query (worker biết), số dòng join đếm trong prompt đã in. Token: lõi không đếm
                  (gpt4.py:147 bị comment) -> "không có dữ liệu"
  GĐ2 Gọi LLM sinh k cấu hình
        bắt đầu : prompt in xong (gpt4.py:139), ngay trước get_response gpt4.py:144
        mỗi cấu hình xong: print("Done: " + output_dir) compress_query_plans.py:282
        kết thúc: nhận đủ k dòng "Done:"
  GĐ3 Đánh giá và chọn cấu hình
        bắt đầu : print("Loading: ...") configuration_selector.py:458
        dữ liệu : "Trying config" :198, "Running query ... with timeout" :249, "Creating index" :259,
                  "Config exceeded timeout" :297, "Config ... succeeded!" :302, "New config order" :362 (hết vòng)
        kết thúc: KHÔNG CÓ dòng của lõi -> dùng dòng "[ui] select_configuration() đã trả về" (nguồn "adapter")
  GĐ4 Kết quả
        KHÔNG CÓ trong lõi: select_configuration() sort completed_configs rồi bỏ (configuration_selector.py:372).
        Adapter (runner.py) đọc out/reports.json do lõi ghi và áp tiêu chí của lõi.

Dữ liệu trung gian mà lõi không in (cặp join và ILP, thứ tự truy vấn) do ui/worker.py bọc các hàm của lõi và
ghi ra stdout các dòng "[ui-data] {json}". Tracker nhận chúng, không đưa vào hộp log.
"""
from __future__ import annotations

import collections
import copy
import json
import re
import time

STAGE_NAMES = {1: "Nén workload và tạo prompt", 2: "Gọi LLM sinh cấu hình",
               3: "Đánh giá và chọn cấu hình", 4: "Kết quả"}
PENDING, RUNNING, DONE, ERROR = "pending", "running", "done", "error"
MAX_EVENTS = 5000
DATA_PREFIX = "[ui-data] "

_PFX = r"^(?:[A-Z]+:[\w.]+:)?"  # tiền tố "INFO:root:" do định dạng log của worker
RE_START = re.compile(r"^\[ui\] bắt đầu:")
RE_SELECT_RETURNED = re.compile(r"^\[ui\] select_configuration\(\) đã trả về")
RE_PROMPT_START = re.compile(r"^(Recommend some configuration parameters for|Give me index recommendations)")
RE_JOIN_ROW = re.compile(r"^[\w$]+\.[\w$]+: \[.*\]\s*$")
RE_PROMPT_FMT = re.compile(r"^\s*commands: \[list of the SQL commands\]")
RE_DONE = re.compile(r"^Done: ")  # print() của compress_query_plans.py:282; không khớp "INFO:root:Done!"
RE_LOADING = re.compile(r"^Loading: (\S+)")
RE_INIT_SELECTOR = re.compile(_PFX + r"Initializing Configuration Selector")
RE_TRYING = re.compile(_PFX + r"Trying config: (\S+)")
RE_RUNNING_Q = re.compile(_PFX + r"Running query: (\S+) with timeout: (-?[\d.]+(?:e[-+]?\d+)?)")
RE_CREATING = re.compile(_PFX + r"Creating index: Index\((.*?), (.*?), (.*)\)\s*$")
RE_EXCEEDED = re.compile(_PFX + r"Config exceeded timeout")
RE_SUCCEEDED = re.compile(_PFX + r"Config (\S+) succeeded!")
RE_NEW_ORDER = re.compile(_PFX + r"New config order")
_ID_RE = re.compile(r"_(\d+)_(\d{9,})$")

HIDDEN = None  # feed() trả về giá trị này cho dòng dữ liệu nội bộ: không hiện trong hộp log


def config_label(config_id: str) -> str:
    m = _ID_RE.search(config_id)
    return f"Cấu hình {int(m.group(1)) + 1}" if m else config_id


class Tracker:
    def __init__(self, n_queries: int, k: int, step_mode: bool = False):
        self.n_queries, self.k = n_queries, k
        self.step_mode = step_mode
        self.paused_after: int | None = None
        self.next_stage: int | None = None
        self.status = {s: PENDING for s in STAGE_NAMES}
        self.stage = 0  # giai đoạn hiện tại; 0 = chưa bắt đầu
        self.events: collections.deque = collections.deque(maxlen=MAX_EVENTS)
        self._seq = 0
        self._ts = time.time()
        # dữ liệu giai đoạn 1-2
        self.join_rows: int | None = None
        self._in_prompt = False
        self._prompt_stage = 1
        self._rows_in_prompt = 0
        self._close_pending = False
        self._prompt_buf: list[str] = []
        self.prompt_text: str | None = None
        self.llm_calls = 0
        self.configs_received = 0
        self.conditions: list | None = None  # [[cặp, tần suất, chi phí]] do extract_conditions trả về
        self.ilp: dict | None = None  # {budget, grouped, selected} của optimize_with_dependencies
        # dữ liệu giai đoạn 3
        self.current_config: str | None = None
        self.timeout_left: float | None = None
        self.timeout_query: str | None = None
        self.ok: set[str] = set()
        self.exceeded = 0
        self.round = 1
        self.windows: list[dict] = []  # mỗi lần lõi thử một cấu hình trong một vòng
        self._cur_window: dict | None = None
        # giai đoạn 4 và lỗi
        self._result_lines: list[str] = []
        self._error_text: str | None = None
        self._error_stage: int | None = None

    # ------------------------------------------------------------------ phát sự kiện
    def _emit(self, stage: int, type_: str, text: str, source: str = "core") -> None:
        self._seq += 1
        self.events.append({"seq": self._seq, "t": self._ts, "stage": stage, "type": type_, "source": source,
                            "text": text[:300]})

    def _begin(self, stage: int, text: str, source: str = "core") -> None:
        """Bắt đầu một giai đoạn; các giai đoạn trước còn đang chạy được coi là xong vì pipeline đã đi tiếp."""
        if self.status[stage] != PENDING:
            return
        for s in range(1, stage):
            if self.status[s] == RUNNING:
                self.status[s] = DONE
                self._emit(s, "end", f"GĐ{stage} đã bắt đầu nên GĐ{s} kết thúc", source)
        self.status[stage] = RUNNING
        self.stage = stage
        self._emit(stage, "start", text, source)

    def _end(self, stage: int, text: str, source: str = "core") -> None:
        if self.status[stage] == RUNNING:
            self.status[stage] = DONE
            self._emit(stage, "end", text, source)

    # ------------------------------------------------------------------ dữ liệu nội bộ do worker ghi lại
    def _ingest(self, rec: dict) -> None:
        kind = rec.get("kind")
        if kind == "conditions":
            self.conditions = rec["pairs"]
            self._emit(1, "data", f"thu được {len(self.conditions)} cặp cột join từ kế hoạch thực thi", "adapter")
        elif kind == "ilp":
            self.ilp = rec
            total = sum(len(v) for v in rec["grouped"].values())
            kept = sum(len(v) for v in rec["selected"].values())
            self._emit(1, "data", f"ILP giữ {kept}/{total} cặp join", "adapter")
        elif kind == "order":
            if self._cur_window is not None:
                self._cur_window["order"] = rec
            dp = rec.get("dp")
            if dp:
                self._emit(3, "data", f"sắp xếp truy vấn: {len(rec['clusters'])} nhóm, chi phí kỳ vọng "
                                      f"{dp['before']:,.0f} → {dp['after']:,.0f}", "adapter")
            else:
                self._emit(3, "data", f"sắp xếp truy vấn: {len(rec['clusters'])} nhóm (không chạy quy hoạch động)",
                           "adapter")
        elif kind == "pause":
            after_s = int(rec["after_stage"])
            next_s = int(rec["next_stage"])
            self._end(after_s, f"đã xong GĐ{after_s}, tạm dừng chờ tiếp tục sang GĐ{next_s}", "adapter")
            self.paused_after = after_s
            self.next_stage = next_s
            self._emit(after_s, "pause",
                       f"tạm dừng sau GĐ{after_s} ({STAGE_NAMES[after_s]}) — chờ người dùng bấm tiếp tục sang GĐ{next_s}",
                       "adapter")
        elif kind == "resume":
            stage = int(rec["stage"])
            self.paused_after = None
            self.next_stage = None
            if stage == 2:
                self.llm_calls += 1
                self._begin(2, f"gọi LLM cho cấu hình {self.llm_calls}/{self.k}", "adapter")
            elif stage == 3:
                self._begin(3, "tiếp tục sang GĐ3: đánh giá và chọn cấu hình", "adapter")
            elif stage == 4:
                self._emit(4, "info", "tiếp tục sang GĐ4: tổng hợp kết quả", "adapter")

    # ------------------------------------------------------------------ xử lý một dòng
    def feed(self, line: str, ts: float | None = None):
        """Xử lý một dòng stdout. Trả về số giai đoạn để gắn nhãn dòng log (0 = trước giai đoạn 1), hoặc HIDDEN."""
        self._ts = ts if ts is not None else time.time()
        s = line.rstrip("\r\n")
        tag = self.stage

        if s.startswith(DATA_PREFIX):
            try:
                self._ingest(json.loads(s[len(DATA_PREFIX):]))
            except (ValueError, KeyError, TypeError) as e:
                self._emit(self.stage, "info", f"dữ liệu nội bộ không đọc được: {type(e).__name__}", "adapter")
            return HIDDEN

        if RE_START.match(s):
            self._begin(1, s, "adapter")
            return self.stage

        if self._in_prompt:
            ps = self._prompt_stage  # prompt đầu tiên thuộc GĐ1; các lần in lại trước mỗi lần gọi LLM thuộc GĐ2
            if RE_JOIN_ROW.match(s):
                self._rows_in_prompt += 1
                self._emit(ps, "info", s)
                if ps == 1:
                    self._prompt_buf.append(s)
                return ps
            if RE_PROMPT_FMT.match(s):
                self._close_pending = True
                self._emit(ps, "info", s)
                if ps == 1:
                    self._prompt_buf.append(s)
                return ps
            if self._close_pending and s.strip() == "}":
                self._in_prompt = False
                self._close_pending = False
                if ps == 1:
                    self._prompt_buf.append(s)
                    self.prompt_text = "\n".join(self._prompt_buf)
                    self.join_rows = self._rows_in_prompt
                    self._emit(1, "data", f"prompt có {self.join_rows} dòng join")
                    self._end(1, "prompt đã tạo xong (gpt4.py:139)")
                    if not self.step_mode:
                        self.llm_calls += 1
                        self._begin(2, f"gọi LLM cho cấu hình {self.llm_calls}/{self.k}")
                else:
                    self.llm_calls += 1
                    self._emit(2, "data", f"gọi LLM cho cấu hình {self.llm_calls}/{self.k}")
                return ps
            if re.match(r"^(Done: |INFO:|\[ui\])", s):  # mất khối prompt: thoát để không nuốt dòng khác
                self._in_prompt = False
            else:
                self._emit(ps, "info", s)
                if ps == 1:
                    self._prompt_buf.append(s)
                return ps

        if RE_PROMPT_START.match(s):
            self._in_prompt = True
            self._close_pending = False
            self._rows_in_prompt = 0
            self._prompt_stage = 1 if self.join_rows is None else 2
            if self.status[1] == PENDING:  # không thấy dòng bắt đầu của worker: vẫn ghi nhận GĐ1
                self._begin(1, "thấy prompt đầu tiên", "core")
            self._prompt_buf = [s] if self._prompt_stage == 1 else []
            self._emit(self._prompt_stage, "info", s)
            return self._prompt_stage

        if RE_DONE.match(s):
            self.configs_received += 1
            self._emit(2, "data", f"đã nhận {self.configs_received}/{self.k} cấu hình")
            if self.configs_received >= self.k:
                self._end(2, f"nhận đủ {self.k} cấu hình")
            return 2

        m = RE_LOADING.match(s)
        if m:
            self._begin(3, s)
            self._emit(3, "info", s)
            return 3

        if RE_INIT_SELECTOR.match(s):
            self._begin(3, s)
            self._emit(3, "info", s)
            return 3

        m = RE_TRYING.match(s)
        if m:
            self._begin(3, s)
            self.current_config = m.group(1)
            self.timeout_left = self.timeout_query = None
            self._cur_window = {"config_id": self.current_config, "round": self.round, "t_start": self._ts,
                                "t_end": None, "outcome": None, "queries": [], "indexes": [], "order": None}
            self.windows.append(self._cur_window)
            self._emit(3, "data", f"vòng {self.round}: đang đánh giá {config_label(self.current_config)}")
            return 3

        m = RE_RUNNING_Q.match(s)
        if m:
            self._begin(3, s)
            self.timeout_query, self.timeout_left = m.group(1), float(m.group(2))
            if self._cur_window is not None:
                self._cur_window["queries"].append({"q": self.timeout_query, "t": self._ts, "budget": self.timeout_left})
            self._emit(3, "data", f"query {self.timeout_query}, ngân sách còn lại {self.timeout_left:.1f}s")
            return 3

        m = RE_CREATING.match(s)
        if m:
            if self._cur_window is not None:
                self._cur_window["indexes"].append({"name": m.group(1), "table": m.group(2), "column": m.group(3),
                                                    "t": self._ts, "query": self.timeout_query})
            self._emit(3, "info", s)
            return 3

        if RE_EXCEEDED.match(s):
            self.exceeded += 1
            if self._cur_window is not None:
                self._cur_window["outcome"], self._cur_window["t_end"] = "exceeded", self._ts
            who = config_label(self.current_config) if self.current_config else "?"
            self._emit(3, "data", f"{who} vượt timeout (lần {self.exceeded})")
            return 3

        m = RE_SUCCEEDED.match(s)
        if m:
            self.ok.add(m.group(1))
            if self._cur_window is not None:
                self._cur_window["outcome"], self._cur_window["t_end"] = "done", self._ts
            self._emit(3, "data", f"{config_label(m.group(1))} chạy hết workload ({len(self.ok)}/{self.k})")
            return 3

        if RE_NEW_ORDER.match(s):
            self._emit(3, "data", f"hết vòng {self.round}")
            self.round += 1
            self._cur_window = None
            return 3

        if RE_SELECT_RETURNED.match(s):
            self._end(3, "select_configuration() đã trả về", "adapter")
            self._emit(3, "info", s, "adapter")
            return 3

        self._emit(self.stage, "info", s, "adapter" if s.startswith("[ui]") else "core")
        return tag

    # ------------------------------------------------------------------ kết thúc tiến trình, giai đoạn 4
    def process_failed(self, message: str) -> None:
        self._ts = time.time()
        self.paused_after = None
        self.next_stage = None
        stage = self.stage or 1
        self.status[stage] = ERROR
        self._error_stage, self._error_text = stage, message
        self._emit(stage, "error", message, "adapter")

    def process_cancelled(self) -> None:
        self._ts = time.time()
        self.paused_after = None
        self.next_stage = None
        stage = self.stage or 1
        self._emit(stage, "end", "người dùng đã dừng quy trình", "adapter")

    def process_ok(self) -> None:
        self._ts = time.time()
        for s in (1, 2, 3):
            if self.status[s] == RUNNING:
                self.status[s] = DONE
                self._emit(s, "end", "tiến trình kết thúc (mã 0)", "adapter")
        self.stage = 4
        self.status[4] = RUNNING
        self._emit(4, "start", "đọc out/reports.json và áp tiêu chí chọn của lõi (lõi không có bước này)", "adapter")

    def result_ready(self, result: dict) -> None:
        self._ts = time.time()
        configs = {c["id"]: c for c in result["configs"]}
        lines = []
        best = configs.get(result["best_id"]) if result["best_id"] else None
        if best:
            m = best["metrics"]
            lines.append(f"Tốt nhất: {best['name']}")
            lines.append(f"{m['queries_done']}/{m['queries_total']} query trong {m['query_time_s']:.2f}s")
            if len(result["reasons"]) > 1:
                lines.append(result["reasons"][1])
            self._emit(4, "data", f"cấu hình tốt nhất: {best['id']}", "adapter")
        else:
            lines.append("Không chọn được cấu hình tốt nhất")
            self._emit(4, "data", "không chọn được cấu hình tốt nhất", "adapter")
        self._result_lines = lines
        self.status[4] = DONE
        self._emit(4, "end", "đã dựng kết quả", "adapter")

    def result_failed(self, message: str) -> None:
        self._ts = time.time()
        self.status[4] = ERROR
        self._error_stage, self._error_text = 4, message
        self._emit(4, "error", message, "adapter")

    # ------------------------------------------------------------------ ảnh chụp trạng thái cho giao diện
    def _lines(self, stage: int) -> list[str]:
        st = self.status[stage]
        if st == PENDING:
            return []
        out: list[str] = []
        if stage == 1:
            out.append(f"{self.n_queries} query")
            if self.join_rows is not None:
                out.append(f"{self.join_rows} dòng join trong prompt")
            out.append("Token: không có dữ liệu")
        elif stage == 2:
            out.append(f"Đã nhận {self.configs_received}/{self.k} cấu hình")
            if st == RUNNING and self.llm_calls > self.configs_received:
                out.append(f"Đang gọi LLM cho cấu hình {self.llm_calls}/{self.k}")
        elif stage == 3:
            if st == RUNNING and self.current_config:
                out.append(f"Đang đánh giá: {config_label(self.current_config)}")
            if st == RUNNING and self.timeout_left is not None:
                out.append(f"Ngân sách còn lại: {self.timeout_left:.1f}s (query {self.timeout_query})")
            out.append(f"Chạy hết workload: {len(self.ok)}/{self.k}; vượt timeout: {self.exceeded} lần")
        elif stage == 4:
            out.extend(self._result_lines)
        if st == ERROR and self._error_stage == stage and self._error_text:
            out.append(f"Lỗi: {self._error_text[:160]}")
        return out[:4] if st == ERROR else out[:3]

    def snapshot(self) -> dict:
        snap = {}
        for s, name in STAGE_NAMES.items():
            lines = self._lines(s)
            if self.status[s] in (RUNNING, DONE) and not lines:
                lines = ["không có dữ liệu"]
            snap[s] = {"name": name, "status": self.status[s], "lines": lines}
        return snap

    def flow_state(self) -> dict:
        """Bản sao dữ liệu thô cho tab 'Quy trình chạy' (ui/flow.py). Gọi khi đang giữ khóa của lần chạy."""
        return {
            "status": dict(self.status),
            "prompt": self.prompt_text,
            "conditions": copy.deepcopy(self.conditions),
            "ilp": copy.deepcopy(self.ilp),
            "windows": copy.deepcopy(self.windows),
            "round": self.round,
            "llm_calls": self.llm_calls,
            "configs_received": self.configs_received,
            "events": list(self.events),
        }
