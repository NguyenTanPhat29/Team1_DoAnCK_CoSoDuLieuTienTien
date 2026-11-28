# λ-Tune UI: 4 giai đoạn và code tương ứng

> Các vị trí ghi theo dạng `file:dòng`. Đường dẫn tính từ thư mục gốc `lambda-tune-main/`.

## 1. Tổng quan luồng chạy

```
ui/app.py  (Streamlit, nút "Chạy")
   │  runner.start_run()                      ui/runner.py:270
   │    ├─ ghi ui/runs/<id>/params.json (workload, k, cores, RAM, timeout…)
   │    └─ chạy tiến trình con: python ui/worker.py params.json
   ▼
ui/worker.py  main()  ui/worker.py:169   ← gọi các hàm lõi trong lambdatune/
   │  stdout: log của lõi + dòng "[ui-data] {json}" (dữ liệu trung gian)
   │  stdin : "continue" / "abort" (chế độ chạy từng bước)
   ▼
ui/runner.py  _pump()  ui/runner.py:388   ← đọc từng dòng stdout
   │  → events.Tracker.feed()  ui/events.py:171   (gán dòng vào GĐ1..4)
   ▼
ui/flow.py build() → ui/flow_view.py render_*() → hiển thị trên ui/app.py
```

| Thành phần | Vai trò |
|---|---|
| `ui/app.py` | Giao diện: khối 1 "Đầu vào", khối 2 "Tiến trình" (thanh 4 giai đoạn), khối 3 "Kết quả" và tab "Quy trình chạy" |
| `ui/runner.py` | Quản lý lần chạy: tạo tiến trình con, đọc stdout, tạm dừng/tiếp tục/hủy, dựng kết quả GĐ4 |
| `ui/worker.py` | Tiến trình con: gọi lõi theo đúng thứ tự như `lambdatune/run_lambdatune.py`, nhưng lấy query từ file SQL người dùng tải lên. Bọc (probe) một số hàm lõi để lấy dữ liệu trung gian, **không sửa lõi** |
| `ui/events.py` | Dùng regex nhận diện dòng log, chuyển trạng thái GĐ1→4 |
| `ui/flow.py`, `ui/flow_view.py` | Dựng dữ liệu và HTML cho 4 card trong tab "Quy trình chạy" |
| `lambdatune/…` | Lõi thuật toán λ-Tune (code gốc) |

Thư mục mỗi lần chạy `ui/runs/<id>/` gồm: `params.json`, `configs/` (k cấu hình LLM trả về), `out/reports.json` (kết quả đo), `run.log`, `stream.jsonl`, `events.jsonl`.

---

## 2. Bảng ánh xạ giai đoạn → code

| GĐ | Tên | Lõi (`lambdatune/`) | Phía UI (`ui/`) |
|---|---|---|---|
| 1 | Nén workload và tạo prompt | `prompt_generator/compress_query_plans.py`, `plan_utils/join_collector.py`, `prompt_generator/ilp_solver.py`, `llm/gpt4.py` | `worker.py` (probe), `events.py`, `flow.py::_card1`, `flow_view.py::render_card1` |
| 2 | Gọi LLM sinh k cấu hình | `compress_query_plans.py` (vòng lặp k), `llm/gpt4.py::get_response` | `events.py` (đếm "Done:"), `flow.py::_card2`, `app.py::render_card2_native` |
| 3 | Đánh giá và chọn cấu hình | `config_selection/configuration_selector.py`, `query_cluster.py`, `query_order_dp.py`, `query_to_index.py`, `drivers/postgres.py` | `worker.py` (probe), `events.py`, `flow.py::_card3_rounds`, `_card4`, `flow_view.py::render_card3/4` |
| 4 | Kết quả | **Lõi không có bước này** (chỉ ghi `reports.json`) | `runner.py::_build_result`, `_reasons`, `app.py::render_results` |

---

## 3. Chi tiết từng giai đoạn

### GĐ1 – Nén workload và tạo prompt

Điểm vào: `worker.py:189` gọi `get_configurations_with_compression()` (`compress_query_plans.py:253`).

| Bước | Code | Làm gì |
|---|---|---|
| 1. Lấy kế hoạch thực thi | `compress_query_plans.py:89` `extract_conditions()` | `EXPLAIN (FORMAT JSON)` từng query qua `drivers/postgres.py:112` (không thực thi) |
| 2. Thu cặp join + chi phí | `plan_utils/join_collector.py:47` `visit()`, `:112-114` | Duyệt cây plan, đếm tần suất mỗi điều kiện join và lấy `cost_estim` của node làm giá trị V(p) |
| 3. Gom nhóm theo khóa trái | `compress_query_plans.py:19` `group_join_conditions()` | `{A: [[B, V], [C, V], …]}` |
| 4. Chọn cặp bằng ILP | `prompt_generator/ilp_solver.py:108` `optimize_with_dependencies()` | Bài toán ba lô (Gurobi): tối đa tổng V(p), ràng buộc trọng số ≤ ngân sách B; phải chọn khóa trái thì mới chọn được khóa phải (`:131-153`) |
| 5. Điền mẫu prompt | `llm/gpt4.py:87` `get_config_recommendations_with_compression()` | Ghép yêu cầu + danh sách join + cấu hình máy (RAM, cores) + định dạng JSON đầu ra (`gpt4.py:79`) và `print(prompt)` tại `gpt4.py:139` |

**Phía UI**
- Bắt đầu GĐ1: dòng `[ui] bắt đầu:` do `worker.py:179` in ra → `events.py:184`.
- Probe lấy dữ liệu: `worker.py:106` (cặp join) và `worker.py:115` (đầu vào/kết quả ILP) → `events.py:129` `_ingest()`.
- Kết thúc GĐ1: gặp dòng `}` cuối prompt → `events.py:202-210`.
- Hiển thị: `flow.py:62` `_card1()` → `flow_view.py:120` `render_card1()` (bảng cặp join, Giữ/Bỏ, ngân sách B, prompt).
- Chạy từng bước: `worker.py:127` chặn lần gọi LLM đầu tiên → `wait_for_continue(1→2)` (`worker.py:62`).

> Lưu ý: mặc định `token_budget = sys.maxsize` (`compress_query_plans.py:254`), nên ILP thực tế **giữ hết** các cặp. Trọng số là **số ký tự** khóa trái, không phải số token (`ilp_solver.py:87,104`).

### GĐ2 – Gọi LLM sinh k cấu hình

| Bước | Code | Làm gì |
|---|---|---|
| 1. Lặp k lần | `compress_query_plans.py:268` | Mỗi lần tạo lại prompt (giống nhau) và gọi LLM |
| 2. Gọi LLM | `llm/gpt4.py:43` `get_response()` | `litellm.completion()`, temperature 0.2, tự thử lại nếu model không nhận `max_tokens`/`temperature` |
| 3. Parse JSON | `llm/gpt4.py:10` `_parse_llm_json()` | Lấy `{"commands": [...]}` (SET … và CREATE INDEX …) |
| 4. Lưu file | `compress_query_plans.py:278-282` | Ghi `configs/config_custom_..._<i>_<ts>.json`, in `Done: …` |

**Phía UI**
- Mỗi dòng `Done:` → đếm 1 cấu hình (`events.py:237-242`); đủ k → kết thúc GĐ2.
- Hiển thị: `flow.py:92` `_card2()` → `app.py:486` `render_card2_native()` (bấm vào ô để xem lệnh SQL, `app.py:442`).
- Chạy từng bước: `worker.py:201` dừng sau GĐ2, cho phép **sửa timeout ban đầu và hệ số α** trước khi sang GĐ3 (`runner.py:313` `resume_run()`).

### GĐ3 – Đánh giá và chọn cấu hình

Điểm vào: `worker.py:208` `load_configs()` → `worker.py:211` tạo `ConfigurationSelector` → `worker.py:226` `select_configuration()`.

| Bước | Code (`config_selection/configuration_selector.py`) | Làm gì |
|---|---|---|
| 1. Nạp cấu hình | `:452` `load_configs()` | Đọc các file JSON (`llm_response.py`), đổi `SET` → `ALTER SYSTEM SET` cho Postgres |
| 2. Vòng lặp chính | `:129` `select_configuration()`, `:160` | Mỗi vòng thử lần lượt từng cấu hình |
| 3. Reset DB | `:185` → `:74` `reset_configuration()` | Xóa mọi index không phải PK, `ALTER SYSTEM RESET ALL` |
| 4. Ánh xạ query → index | `:189` → `query_to_index.py:21` | Index nào phục vụ query nào |
| 5. Áp tham số hệ thống | `:193` → `drivers/postgres.py:402` `set_configuration()` | Đặt tham số và restart DB |
| 6. Nhóm + sắp xếp query | `:205` `generate_query_clusters()` (`query_cluster.py:71`), `:206` → `:88` `sort_query_clusters()` → `query_order_dp.py:121` `compute_optimal_order()` | Quy hoạch động tìm thứ tự nhóm query sao cho chi phí tạo index kỳ vọng nhỏ nhất |
| 7. Timeout thích ứng | `:233-237`, `:352-358` | Khi đã có cấu hình chạy xong: timeout = thời gian tốt nhất − thời gian đã chạy |
| 8. Chạy query | `:243-292` | Tạo index **ngay trước** query cần nó (`:252-269`), chạy query với timeout (`:274`), hết giờ → dừng cấu hình (`:284`) |
| 9. Ghi báo cáo | `:308-348` | Thêm 1 bản ghi (config, vòng) vào `out/reports.json` |
| 10. Kết thúc vòng | `:360-370` | Sắp lại thứ tự cấu hình; nếu đã có cấu hình chạy hết workload → **dừng**; nếu chưa → `timeout *= α` |
| 11. Dọn dẹp | `:374` | Reset DB lần cuối |

**Phía UI**
- Regex các dòng log: `Loading:`, `Trying config`, `Running query … with timeout`, `Creating index`, `Config exceeded timeout`, `Config … succeeded!`, `New config order` (`events.py:50-57`, xử lý tại `events.py:244-303`).
- Probe: `worker.py:154` (nhóm query, thứ tự gốc/tối ưu) và `worker.py:139` (chi phí DP trước/sau).
- Kết thúc GĐ3: dòng `[ui] select_configuration() đã trả về` (`worker.py:228` → `events.py:305`).
- Hiển thị:
  - Card 3 "Chọn theo vòng timeout": `flow.py:145` `_card3_rounds()`, `flow.py:182` `_window_row()` → `flow_view.py:270` `render_card3()`.
  - Card 4 "Thứ tự truy vấn": `flow.py:232` `_card4()` → `flow_view.py:309` `render_card4()`.

> Lưu ý: biến `rounds_ran` **không bao giờ tăng** (`:130`, `:160`), nên `max_rounds=5` không có tác dụng; vòng lặp chỉ dừng khi có cấu hình chạy hết workload.

### GĐ4 – Kết quả

Lõi sắp xếp `completed_configs` rồi bỏ đi (`configuration_selector.py:372`), không trả về cấu hình tốt nhất. UI tự làm bước này:

| Bước | Code | Làm gì |
|---|---|---|
| 1. Tiến trình con thoát mã 0 | `runner.py:429` → `events.py:330` `process_ok()` | Bật GĐ4 |
| 2. Đọc kết quả | `runner.py:505` `_build_result()` | Đọc `out/reports.json`, gộp theo cấu hình, lấy bản ghi cuối cùng |
| 3. Chọn tốt nhất | `runner.py:546-547` | Trong các cấu hình `completed = true`, chọn cấu hình có `total_query_execution_time` nhỏ nhất (tiêu chí `CRITERION`, `runner.py:65`) |
| 4. Sinh lý do | `runner.py:553` `_reasons()` | So với hạng 2, liệt kê cấu hình không chạy xong, thời gian tạo index (không tính vào tiêu chí) |
| 5. Hiển thị | `events.py:340` `result_ready()`, `app.py:392` `render_results()` | Tab "Kết quả": cấu hình tốt nhất, bảng so sánh, lệnh SQL từng cấu hình |

---

## 4. Cơ chế "chạy từng bước"

| Thời điểm dừng | Code dừng (worker) | Code tiếp tục (UI) |
|---|---|---|
| Sau GĐ1, trước lần gọi LLM đầu tiên | `worker.py:127-132` | `app.py:274` `render_step_controls()` → `runner.py:313` `resume_run()` ghi `continue` vào stdin |
| Sau GĐ2, trước GĐ3 (có thể đổi timeout, α) | `worker.py:201-206` | như trên, gửi `continue {"initial_timeout":…, "timeout_interval":…}` |
| Hủy | `worker.py:72` nhận `abort` | `runner.py:353` `cancel_run()` |

Sau GĐ3 không dừng; GĐ4 chạy tự động.
