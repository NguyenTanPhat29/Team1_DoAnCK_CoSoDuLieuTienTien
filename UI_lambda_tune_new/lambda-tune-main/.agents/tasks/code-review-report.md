# Báo cáo review code toàn bộ dự án λ-Tune

Phạm vi: 46 file Python trong `lambdatune/` và `tests/`, cùng `README.md`, `CLAUDE.md`, `requirements.txt`, `.gitignore`, `lambdatune/resources/config.ini`. Review chỉ đọc, không sửa file nào. Số dòng ghi `file:line` có thể lệch ±1.

Ngoài các thư mục trong brief, dự án còn có: `lambdatune/prompt_generator/`, `lambdatune/llm/`, `lambdatune/plan_utils/`, `lambdatune/drivers/`, `lambdatune/resources/`, `tests/`, `.vscode/`. Tất cả đều đã được review.

## Tóm tắt

Thuật toán lõi (DP sắp thứ tự cluster ở `query_order_dp.py`) đúng: khớp brute-force 200/200 ca thử ngẫu nhiên. Phần bao quanh thì có nhiều lỗi thật về bảo mật, độ đúng và khả năng chạy:

1. **Lộ secret (Critical).** `lambdatune/resources/config.ini`, khoá `openai_key`, chứa một OpenAI project key thật (tiền tố `sk-p`, dài 164 ký tự; giá trị không ghi ở đây). File có trong `.gitignore`. Tuy nhiên đường dẫn `G:\Other computers\My Computer\...` là kiểu thư mục sao lưu của Google Drive (đây là suy luận), nên nên coi key đã lộ và **thu hồi ngay**.
2. **SQL do LLM sinh ra được thực thi nguyên văn** với quyền cao. Lệnh restart hard-code mật khẩu sudo (`dbbert`) và chạy qua shell (`os.popen`).
3. **Hành vi phá huỷ.** Ở mỗi config, mỗi round, tool xoá **mọi** index không phải PK có sẵn trong DB và chạy `ALTER SYSTEM RESET ALL`.
4. **Lỗi làm sai kết quả hoặc crash quá trình chọn cấu hình:**
   - Timeout âm làm crash.
   - Index nhiều cột hoặc có `USING` không bao giờ được tạo.
   - `CREATE UNIQUE INDEX` bị coi là knob.
   - Cấu hình tốt nhất không được trả về hay in ra.
5. **ILP nén prompt đọc nghiệm sai biến.** Trong pipeline chính, budget lại là `sys.maxsize` nên ILP gần như vô tác dụng mà vẫn bắt buộc có Gurobi.
6. **Những phần không chạy được:**
   - MySQL driver và cả 2 trang Streamlit hỏng.
   - Không chạy trên Windows (máy hiện tại của bạn).
   - `--api-key` bị ghi đè bởi key trong config.ini.
7. **Không có test thật.** `tests/prompt_generator.py` không được test runner tự phát hiện, và không có test cho selector/DP/parse.

**Đã kiểm chứng:**
- Parse AST 46/46 file OK, không có lỗi cú pháp.
- Đọc toàn bộ source.
- Chạy thử in-memory các hàm thuần (DP, `Configuration`, `queries_to_index`, `hide_table_column_names`).

**Không kiểm chứng được:**
- `.venv` (Python 3.14.7) chưa cài package nào (không có pyflakes, psycopg2, litellm, gurobipy, sklearn, sqlglot, streamlit), nên không chạy được pyflakes/unittest.
- Không có `.git`, nên không xem được lịch sử commit của `config.ini`.
- Không kết nối DB hay LLM, theo đúng yêu cầu.

---

## 1. Tổng quan kiến trúc

```
run_lambdatune.py (CLI, argparse)
 ├─ utils.py            đọc config.ini, chọn driver, cấu hình LiteLLM, dò CPU/RAM
 ├─ benchmarks/*.py     đọc resources/queries/*.sql → list[(query_id, sql)]
 ├─ [--config_gen] prompt_generator/compress_query_plans.py
 │     ├─ driver.explain(FORMAT JSON) → plan_utils.JoinCollectorVisitor → join conditions + cost
 │     ├─ group_join_conditions → ilp_solver.ILPSolver (Gurobi knapsack có ràng buộc phụ thuộc)
 │     └─ llm/gpt4.py (litellm.completion) → JSON {"commands": [...]} → ghi file vào --configs
 └─ config_selection/configuration_selector.py
       ├─ load_configs → llm_response.LLMResponse → Configuration (tách CREATE INDEX / knob)
       ├─ query_to_index.py (split + regex) → query → set[Index]
       ├─ query_cluster.py (nhóm theo tập index; KMeans nếu > 13 nhóm)
       ├─ query_order_dp.py (DP bitmask sắp thứ tự cluster theo chi phí tạo index)
       └─ vòng round: timeout tăng ×timeout_interval; tạo index lazy trước mỗi query;
          query đã xong được giữ sang round sau; dừng ở round đầu tiên có ≥1 config chạy hết workload
drivers/    postgres.py (chính), mysqldriver.py (thiếu method), duckdb_driver.py (không dùng)
ui/         Streamlit: Home, 1_Tune, 2_Configuration_Generator
```

Về khái niệm, luồng end-to-end khớp README/CLAUDE.md và ý tưởng bài báo. Có một điểm lệch: CLAUDE.md mô tả "tightens timeout per query", còn code thực tế siết ngân sách theo **config**, tức thời gian còn lại của cả workload (`configuration_selector.py:229-231`).

---

## 2. Các vấn đề theo mức độ nghiêm trọng

### Critical

**C1. API key thật trong config.ini.** `lambdatune/resources/config.ini:3` (khoá `openai_key`)
- Vấn đề: key OpenAI dạng `sk-proj` nằm dạng plaintext. File có trong `.gitignore`, nhưng thư mục nằm trong vùng đồng bộ cloud (suy luận). Không có `.git` nên không biết key từng bị commit hay chưa.
- Sửa: thu hồi key trên OpenAI dashboard ngay. Chỉ đọc key từ biến môi trường `OPENAI_API_KEY`. Thêm `config.ini.example` không chứa secret.

**C2. Mật khẩu sudo hard-code và lệnh shell.**
- Vị trí: `drivers/postgres.py:421`, `drivers/mysqldriver.py:34`, `utils.py:180-181`.
- Vấn đề: `echo dbbert | sudo -S service ... restart` chạy qua `os.popen` và không kiểm tra exit code, nên restart thất bại vẫn bị coi là thành công. `reset_system_indexes()` cũng hard-code user/password `dbbert`.
- Sửa: đưa lệnh restart vào config (vd `restart_cmd`). Dùng `subprocess.run([...], check=True, timeout=...)` không qua shell. Cấu hình sudoers NOPASSWD cho đúng một lệnh. Xoá `reset_system_indexes`.

**C3. SQL do LLM sinh ra được thực thi nguyên văn.**
- Vị trí: `drivers/postgres.py:384-396` (`set_configuration`), `configuration_selector.py:217, 254`.
- Vấn đề: mọi chuỗi trong `commands` đều được `cursor.execute`, thường bằng superuser (vì `ALTER SYSTEM` cần quyền đó). Hallucination hoặc prompt injection có thể sinh ra `DROP TABLE`, `ALTER ROLE`, `COPY ... PROGRAM`.
- Sửa: chỉ chấp nhận theo whitelist:
  - `ALTER SYSTEM SET <guc> = <value>` với `guc` có trong `pg_settings`.
  - `CREATE INDEX` đã parse bằng `sqlglot` (có sẵn trong requirements), với bảng/cột đối chiếu `get_db_schema()`.
  - Mọi lệnh khác: ghi log rồi bỏ qua.

**C4. Xoá index có sẵn của người dùng.**
- Vị trí: `drivers/postgres.py:250-263`, gọi từ `configuration_selector.py:78` (mỗi config × mỗi round) và `:369`.
- Vấn đề: `drop_all_non_pk_indexes()` xoá mọi index có tên không kết thúc bằng `_pkey`, trên mọi schema, và không khôi phục lại. Scenario mặc định lại tên là `original_indexes`. Index của ràng buộc UNIQUE làm `DROP INDEX` lỗi, mà lỗi không được bắt nên crash. Tên index không có schema và không được quote.
- Sửa: snapshot danh sách index trước khi chạy và chỉ xoá index do λ-Tune tạo (đặt tiền tố riêng, vd `lt_`). Quote bằng `psycopg2.sql.Identifier`. Bọc `try/except` cho từng index.

### High

**H1. Timeout ≤ 0 làm crash hoặc chạy không giới hạn.**
- Vị trí: `configuration_selector.py:229-231, 271`; `drivers/postgres.py:156-157`.
- Vấn đề: `current_timeout = best_execution_time - total_completed[config]` có thể âm. Khi đó `SET statement_timeout=-...` báo lỗi "outside valid range"; lệnh này nằm **ngoài** `try` nên `select_configuration` crash. Khi đúng bằng 0, `if timeout:` sai nên query chạy **không có timeout**.
- Sửa: nếu `remaining_time <= 0` thì đánh dấu timeout và bỏ qua config. Truyền `int(max(1, ms))`. Đưa lệnh `SET` vào trong `try`.

**H2. Parse CREATE INDEX bằng split/regex rất mong manh.**
- Vị trí: `config_selection/query_to_index.py:32-44`, `configuration.py:10-14`.
- Vấn đề (đã chạy thử in-memory):
  - `ON lineitem(l_orderkey, l_partkey)` cho ra column `"l_orderkey, l_partkey"`, regex không khớp nên **index nhiều cột không bao giờ được tạo**.
  - `USING btree` bị dính vào tên bảng.
  - `IF NOT EXISTS` làm tên index thành `IF_n`.
  - `CREATE UNIQUE INDEX` không chứa chuỗi `"CREATE INDEX"` nên bị coi là knob và được thực thi lúc set cấu hình, nằm ngoài cơ chế lazy và không được tính giờ.
  - Chữ `on` viết thường gây `IndexError`.
  - Regex không dùng `re.escape` và phân biệt hoa/thường, nên gán index thừa (JOB có `id`, `movie_id` ở khắp nơi) hoặc gán thiếu.
- Sửa: parse bằng `sqlglot` (hỗ trợ nhiều cột, UNIQUE, USING, IF NOT EXISTS). Ánh xạ query → cột bằng `plan_utils/column_collector.py` (dựa trên sqlglot, có sẵn nhưng chưa được dùng).

**H3. Không trả về cấu hình tốt nhất.**
- Vị trí: `configuration_selector.py:367-371`.
- Vấn đề: `completed_configs` được sort rồi bỏ đi, không return/in/ghi. Nếu hết `max_rounds` mà không config nào xong thì cũng im lặng.
- Sửa: return `(best_config_id, time)`, in ra màn hình, ghi `best_config.json`, và cảnh báo khi không config nào hoàn thành.

**H4. ILP đọc nghiệm sai biến.**
- Vị trí: `prompt_generator/ilp_solver.py:55` và `:164-183`.
- Vấn đề:
  - `extract_dependencies` gán id theo `sorted(conditions.items())`, còn `optimize_with_dependencies` đọc nghiệm theo thứ tự chèn của dict, dùng `key_counter`. Dữ liệu thật từ `group_join_conditions` không được sort, nên đọc nhầm biến.
  - Ngay cả khi input đã sort: khi left key **không** được chọn (`x[left]==0`), counter của các right key thuộc nó không được tăng. Các lần xuất hiện sau của cùng key vì thế bị lệch chỉ số (suy luận từ code).
  - `:104` dùng `len(left_key)` làm trọng số cho right key (đúng ra là `len(key)`).
  - Trọng số tính theo ký tự chứ không theo token (`tiktoken` được import nhưng không dùng).
  - `x.x == 1` so sánh số thực.
  - Hàm `optimize()` dùng `len(condition)` trên một tuple.
- Sửa: lưu map `(left_key, right_key) → var_idx` ngay khi tạo biến rồi đọc nghiệm qua map đó. Dùng `litellm.token_counter` cho trọng số. So sánh `> 0.5`.

**H5. `--api-key` bị ghi đè.**
- Vị trí: `llm/gpt4.py:39` + `utils.py:110-140`.
- Vấn đề: `get_response()` gọi `configure_llm()` không truyền key, nên mỗi lần gọi LLM, key trong env/config.ini lại ghi đè key truyền qua CLI. Điều này trái với README.
- Sửa: chỉ cấu hình một lần trong `run_lambdatune.py`, hoặc truyền `api_key=` thẳng vào `litellm.completion`.

**H6. MySQL không chạy được.**
- Vị trí: `drivers/mysqldriver.py`.
- Vấn đề:
  - Không kế thừa `Driver`.
  - Thiếu `get_current_global_config()` (gọi ở `configuration_selector.py:234`), `get_all_indexes()` (`:325`) và `get_db_schema()`.
  - `explain()` không nhận `explain_json` (cần cho `compress_query_plans.py:94`).
  - `explain_json` tạo câu `EXPLAIN FORMAT=JSON ... )` sai cú pháp.
  - Kết nối thất bại 20 lần thì `self.conn` không được gán.
  - `query.replace("select", ...)` chèn hint vào cả subquery.
- Sửa: tạo `Driver` dạng ABC với đủ các method, và cài đặt đầy đủ cho MySQL. Nếu chưa làm được thì ghi rõ "experimental" trong README.

**H7. Không chạy trên Windows; RAM dò sai.**
- Vị trí: `drivers/postgres.py:416-424`, `utils.py:152-176`.
- Vấn đề: `restart_system()` raise trên Windows, mà luồng chính luôn gọi `set_configuration(restart=True)`. `detect_memory_gb()` trên Windows rơi về 4 GB (vì `psutil` không có trong requirements), nên LLM nhận sai thông số RAM.
- Sửa: cho phép cấu hình lệnh restart (vd `pg_ctl restart -D ...` hoặc `net stop/start`). Thêm `psutil`. Ghi yêu cầu OS vào README.

**H8. UI Streamlit hỏng.**
- Vị trí: `ui/pages/1_Tune.py:122, 134-138`; `ui/pages/2_Configuration_Generator.py:118-120`.
- Vấn đề:
  - Trang Tune đọc `drop_indexes`/`results_path` từ `[LAMBDA_TUNE]`, nhưng config hiện tại không có hai khoá này nên báo `NoOptionError`.
  - `shutil.rmtree("../../results")` xoá theo cwd.
  - Trang Generator truy cập `conf["choices"]` trong khi `response` giờ đã là dict `{"commands": ...}` được parse sẵn, nên báo `KeyError`.
  - `generate_conditions` hard-code `"POSTGRES"` và chỉ chọn giữa TPC-H/JOB (`compress_query_plans.py:36-40`).
- Sửa: dùng đường dẫn tuyệt đối dựa trên `__file__`, đồng bộ định dạng response, bỏ `rmtree`.

### Medium

| # | Vị trí | Vấn đề | Đề xuất |
|---|---|---|---|
| M1 | `configuration_selector.py:286-296` vs `ui/pages/1_Tune.py` | Thước đo "best" không thống nhất: CLI dùng `total_query_execution_time` (gồm cả query bị timeout), timeout lại trừ phần completed, còn UI dùng completed. Thời gian tạo index không được tính vào so sánh. | Định nghĩa một metric (đối chiếu bài báo) và dùng nhất quán. |
| M2 | `configuration_selector.py:89-121` | `frequencies` được tính nhưng truyền `frequency=None` (`:115`), nên DP coi mọi cluster có trọng số như nhau. Chi phí index chỉ là `n_live_tup` của bảng. Bảng không có trong `table_cardinalities` (khác hoa/thường, schema) thì index không vào `cost_map`, dẫn tới `raise` ở `query_order_dp.py:115`. | Truyền `frequency=frequencies`. Dùng chi phí mặc định thay vì raise. |
| M3 | `query_order_dp.py:124-127, 149` | Khi có `frequency`, `n = sum(frequency)` vừa dùng để chuẩn hoá vừa làm cận `range(2, n+1)`. Nếu tổng nhỏ hơn số query thì DP dừng sớm và bỏ sót cluster. `best_order/best_cost/add_new_order` là code chết (gọi sẽ KeyError). | Dùng `len(queries)` làm cận vòng lặp. Xoá code chết. |
| M4 | `drivers/postgres.py:160-175` | Mọi exception (lỗi cú pháp, mất kết nối, OOM) đều bị ghi là `"TIMEOUT"`. Lệnh `EXPLAIN` chạy trước đó cũng bị tính vào thời gian query trong selector (`configuration_selector.py:266-271`). | Bắt riêng `psycopg2.errors.QueryCanceled`. Đo thời gian ngay quanh `execute`. |
| M5 | `drivers/postgres.py:278, 402`; `mysqldriver.py:51,73` | `self.__init__(self.config)` mở kết nối mới mà không đóng kết nối cũ, nên rò rỉ kết nối mỗi config × round (LLM hay đề xuất giảm `max_connections`). | Thêm `close()`/`reconnect()`. |
| M6 | `llm/gpt4.py:39-49` | Không có `timeout`/retry cho `litellm.completion`. JSON lỗi làm dừng cả vòng sinh config và mất raw response. Không validate schema. `max_tokens`/`temperature` cố định có thể bị reasoning model từ chối (`llm = openai/gpt-5.5` trong config, chưa kiểm chứng). | Dùng `num_retries`, `timeout`, `drop_params=True`. Lưu raw trước khi parse. Validate bằng pydantic. |
| M7 | `compress_query_plans.py:254`, `run_lambdatune.py` | `token_budget=sys.maxsize` và CLI không có tham số budget, nên "nén theo token budget" không xảy ra mà Gurobi vẫn bắt buộc. Bản pip `gurobipy` có license giới hạn kích thước model (chưa kiểm chứng với TPC-DS/JOB). | Thêm `--token-budget`. Bỏ qua ILP khi budget ≥ tổng trọng số. Cân nhắc OR-Tools hoặc greedy. |
| M8 | `configuration_selector.py:446-466` | `os.listdir` đọc mọi file (vd `.DS_Store`). `command.replace("SET", "ALTER SYSTEM SET")` biến `RESET work_mem;` thành `REALTER SYSTEM SET work_mem;` (đã thử). `--configs` không bắt buộc, nên `os.listdir(None)` liệt kê cwd. | Lọc `*.json`. Thay bằng regex `^\s*SET\s+`. Đặt `required=True`. |
| M9 | `plan_utils/join_collector.py:101-112, 138` | `cond1..cond4` (lọc theo schema) được tính nhưng không dùng. Truy cập defaultdict sinh key rác. `resolve_aliases` cộng `+= 1` thay vì cộng tần suất gốc. | Áp dụng filter, dùng `.get()`, cộng đúng tần suất. |
| M10 | `configuration_selector.py:249-264` | Tạo index lỗi vẫn bị đánh dấu là đã tạo. `CREATE INDEX` không bị giới hạn bởi timeout. | Chỉ add khi thành công. Đưa thời gian tạo index vào ngân sách. |
| M11 | `run_lambdatune.py:99` | `"... {tpch, tpcds, job}"%(benchmark)` không có `%s`, nên ném `TypeError` thay cho thông báo mong muốn. | Dùng `choices=[...]` trong argparse. |
| M12 | `run_lambdatune.py:93` | `get_dbms_driver(system, db=benchmark)`: tên DB bị ép bằng tên benchmark. Section configparser phân biệt hoa thường, nên `--system postgres` không đọc được `[POSTGRES]` và user thành `None`. | Thêm `--db`. Chuẩn hoá `system.upper()` khi đọc config. |

### Low

- **Logging/print:** `configuration_selector.py:20` và `ui/Home.py` gọi `logging.basicConfig(DEBUG)` ngay lúc import. `print` dùng tràn lan (`configuration.py:11`, `gpt4.py:112`, `postgres.py:396`...).
- **`configuration_selector.py` lặt vặt:**
  - `round_results: set = {}` thực ra là dict và không được dùng.
  - Log "throughput" dùng `round_completed_queries` của config cuối cho mọi config.
  - `reports.json` được đọc/ghi lại toàn bộ sau mỗi config (O(n²), không atomic) và cộng dồn với kết quả cũ nếu dùng lại thư mục `--out`.
- **`evaluate()`** (`configuration_selector.py:373-444`): code chết, sai key (thiếu `.json`), dùng `SELECT @@` (cú pháp MySQL).
- **`configuration.py`:** default mutable `set()`. `add_index` gọi `.add` trên dict nên `AttributeError` (đã thử). Biến class `idx` toàn cục làm tên index phụ thuộc thứ tự load.
- **`llm_response.py`:**
  - `:37` `cfg.split("ON")` (thiếu khoảng trắng) dễ cắt nhầm.
  - `response=None` dẫn tới `json.loads("null")["commands"]`, nên `TypeError`.
- **`compress_query_plans.py`:**
  - `hide_table_column_names` (`:142-188`) kiểm tra `left_table not in tables` trong khi `tables` có key là tên giả, nên mỗi lần xuất hiện lại sinh tên giả mới (đã thử: `orders` thành `tbl_2` và `tbl_4`).
  - `get_configurations_with_full_queries` và `..._hidden_columns` dùng biến toàn cục không tồn tại, nên `NameError`.
  - `get_configurations(prompt)` gọi sai chữ ký.
- **Không đóng file:** `json.dump(..., open(...))` ở `compress_query_plans.py:212,248,279`, `postgres.py:189,230`, `mysqldriver.py:111,149`. `benchmarks/*.py` dùng `open(...).read()`.
- **`gpt4.py`:**
  - `get_config_recommendations_with_ranked_conditions` và `get_configs` gọi `get_response(prompt)` thiếu `temperature`, nên `TypeError`.
  - Prompt mâu thuẫn ("JSON" nhưng lại "Return just a python-compatible list") và thiếu dấu cách ("a" + "python").
  - Phần system specs thiếu xuống dòng.
- **`llm/client.py`:** không được dùng ở đâu. Trùng tên `LLMResponse`. `timestamp = time.time()` chỉ được tính một lần lúc import.
- **Code trùng lặp:** ba bản `extract_*_from_plan` (`plan_utils/indices.py`, `postgres_plan_utils.py`, `drivers/postgres.py`), hai class `PostgresPlan`, hai `JoinCollectorVisitor`. `postgres_plan_utils.py:19` tham chiếu `self.info` không tồn tại.
- **SQL ghép bằng f-string** (nguồn nội bộ, rủi ro thấp nhưng nên parameterize): `postgres.py` (`enable_index`, `inject_*`, `get_num_distinct_values`), `mysqldriver.py` (`get_configuration`, `get_table_cardinalities`...). DSN ghép bằng `%` (`postgres.py:63`).
- **`ANALYZE` toàn DB** trong constructor của selector (`postgres.py:305`), chậm với DB lớn.
- **Code không dùng trong luồng chính:**
  - `duckdb_driver.py`; `duckdb` cũng không có trong requirements.
  - `sample_configs.py`, `prompt_generator/global_vars.py`, `plan_utils/plan_files.py`, `column_collector.py`, `compute_order_cost`.
  - `config_explorer.py`: script chạy code ở cấp module với đường dẫn tương đối cứng.
  - `config_selection/tmp/config_select_dp.py`: prototype brute-force, có `dependencies_3["Q6"] = F` là chuỗi chứ không phải set.
  - Nên chuyển những file này sang `scripts/` hoặc xoá.
- **`run_lambdatune.py`:** `--scenario`, `compressor`, `no_queries_in_prompt`, `enable_query_scheduler`... được gán nhưng không dùng (giá trị bị hard-code khi gọi). Vòng `for timeout in [10]` thừa. Thiếu `--out` thì ghi vào thư mục `None/`.
- **Import thừa (AST check):** `configuration_selector.py:10 MySQLDriver`, `mysqldriver.py:6 subprocess`, `ilp_solver.py:3 tiktoken, :5 get_llm`, `duckdb_driver.py json`, `client.py Union/Path`, `postgres_plan_utils.py sys`, các import trong UI.
- **`utils.py:52-69`:** đọc config.ini hai lần liên tiếp.
- **Style:** type hint không nhất quán, nhiều chỗ sai (`queries: list[str]` thực ra là list tuple; `round_results: set`). Gần như không có docstring ở drivers và plan_utils. Tên `gpt4.py` gây hiểu nhầm vì file dùng LiteLLM cho mọi provider.

---

## 3. Kiểm thử, phụ thuộc, tái lập thí nghiệm

**Testability:**
- `tests/prompt_generator.py` không khớp pattern `test*.py`, nên `unittest discover`/pytest không tự tìm thấy.
- Phụ thuộc Gurobi.
- `test_hide_table_columns_2` trỏ tới file resource không tồn tại.
- Không có test cho selector, DP, parse index hay LLM parsing.
- Phần lớn logic gắn chặt vào `PostgresDriver` thật. Nên tách interface `Driver` để mock được.

**requirements.txt:**
- Pin không nhất quán (`==` lẫn `>=`; `litellm>=1.0.0`, `openai>=1.0.0` quá lỏng).
- Lẫn tool dev (`black`, `isort`) vào runtime.
- Thiếu `mysqlclient` (cho `import MySQLdb`), `psutil`, `duckdb`.
- Chứa nhiều dependency bắc cầu (transitive) được pin tay.
- `gurobipy` cần license.
- `.venv` hiện là Python 3.14. Một số pin cũ (`protobuf==4.25.3`, `tornado==6.4.1`, `sqlglot==25.0.3`) có thể không có wheel cho 3.14 (chưa kiểm chứng).
- Đề xuất: Python 3.11/3.12, `pyproject.toml` hoặc `requirements.in` kèm lock file, tách `requirements-dev.txt`.

**Tái lập thí nghiệm bài báo:**
- Thư mục `lambdatune/configs/` mà ví dụ trong README trỏ tới không tồn tại, nên không có config LLM gốc để tái lập kết quả.
- LLM output không tất định: temperature 0.2, model thay đổi theo thời gian, raw response không được lưu khi parse lỗi.
- Kết quả phụ thuộc vào cache OS và việc restart DB. Code không xoá OS cache giữa các config.
- README thiếu:
  - Yêu cầu OS (chỉ macOS/Linux).
  - Quyền sudo.
  - License Gurobi.
  - Tên DB phải trùng tên benchmark.
  - Cảnh báo việc xoá index và `ALTER SYSTEM RESET ALL`.
- Không ghi lại version PostgreSQL, phần cứng hay seed (KMeans trong `query_cluster.py` cần `random_state` cố định).

---

## 4. Điểm tốt

- Ý tưởng lõi được cài đặt rõ ràng và khớp bài báo:
  - Timeout tăng theo cấp số nhân qua các round.
  - Tạo index lazy ngay trước query cần nó.
  - Giữ tiến độ query đã xong giữa các round (`completed_queries`).
  - Dừng sớm khi có config chạy hết workload.
- `query_order_dp.py` là DP bitmask O(2ᵏ·k) đúng (khớp brute-force 200/200). KMeans chặn k ≤ 13 để DP không bùng nổ.
- Phần cấu hình LLM qua LiteLLM (`utils.resolve_model`, `_PROVIDER_CONFIG`) gọn, hỗ trợ nhiều provider. `_parse_llm_json` xử lý được code fence.
- Postgres driver luôn `RESET statement_timeout` sau khi chạy và dùng autocommit nhất quán.
- `reports.json` ghi rất nhiều số liệu theo round (thời gian reset, tạo index, query), hữu ích cho phân tích.
- Benchmark đọc SQL theo `__file__`, không phụ thuộc cwd (22 TPC-H, 99 TPC-DS, 113 JOB).
- `plan_utils/column_collector.py` (dùng sqlglot) là nền tốt để thay cho cách parse regex.
- README và CLAUDE.md mô tả pipeline và tham số CLI khá đầy đủ.

---

## 5. Đề xuất ưu tiên

1. **Thu hồi OpenAI key** trong `config.ini` ngay. Chỉ dùng biến môi trường và thêm `config.ini.example` (C1).
2. **Bỏ mật khẩu sudo hard-code.** Cho phép cấu hình lệnh restart, dùng `subprocess.run(check=True)`, hỗ trợ Windows hoặc ghi rõ yêu cầu OS (C2, H7).
3. **Validate SQL từ LLM theo whitelist** (`ALTER SYSTEM SET` với GUC hợp lệ, `CREATE INDEX` parse bằng sqlglot) trước khi thực thi (C3).
4. **Chỉ xoá index do λ-Tune tạo** (tiền tố riêng, snapshot trước khi chạy) (C4).
5. **Sửa timeout ≤ 0** và đưa `SET statement_timeout` vào `try`. Phân biệt timeout với lỗi khác (H1, M4).
6. **Parse index bằng sqlglot và map query → cột bằng `ColumnCollector`**, để hỗ trợ index nhiều cột, UNIQUE, USING (H2).
7. **Trả về và ghi cấu hình tốt nhất.** Thống nhất metric giữa CLI và UI, truyền `frequency` vào DP và sửa cận vòng lặp (H3, M1-M3).
8. **Sửa ILP:** map biến theo cặp key, trọng số theo token, `> 0.5`. Thêm `--token-budget` (H4, M7).
9. **Sửa luồng LLM:** không ghi đè `--api-key`, thêm `timeout`/`num_retries`, lưu raw response, validate schema (H5, M6).
10. **Dọn dẹp và kiểm thử:**
    - Xoá code chết (`tmp/`, `config_explorer.py`, `client.py`, `evaluate`, các hàm `NameError`) và gộp `plan_utils` trùng lặp.
    - Sửa hoặc đánh dấu experimental cho MySQL và UI (H6, H8).
    - Đổi tên thành `tests/test_*.py`, thêm unit test cho DP, parse index, selector (mock driver).
    - Chuẩn hoá requirements và README (OS, Gurobi, tên DB, cảnh báo hành vi phá huỷ, config mẫu).

---

## Phụ lục: những gì đã chạy

- `.venv\Scripts\python.exe` là Python 3.14.7. Parse AST in-memory: **46/46 file OK**.
- `importlib.util.find_spec` cho pyflakes, psycopg2, litellm, gurobipy, sklearn, sqlglot, streamlit: **đều không có**. Vì vậy không chạy được pyflakes hay unittest.
- Thực nghiệm in-memory chỉ dùng thư viện chuẩn:
  - DP so với brute-force: 0/200 sai lệch.
  - `Configuration` + `queries_to_index` với các biến thể UNIQUE / IF NOT EXISTS / USING / nhiều cột: tái hiện đúng các lỗi ở H2.
  - `add_index`: `AttributeError`.
  - Workaround `RESET`: tái hiện lỗi ở M8.
  - `hide_table_column_names`: tái hiện lỗi sinh tên giả trùng.
- Giá trị secret trong config.ini đã được che khi đọc (chỉ xem tiền tố và độ dài).
- Không kết nối DB hay LLM, không cài package, không sửa file nguồn.
