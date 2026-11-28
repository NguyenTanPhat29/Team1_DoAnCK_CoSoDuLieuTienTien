# Hướng dẫn chạy λ-Tune trên Windows (PostgreSQL + TPC-H)

Tài liệu này mô tả cách dựng môi trường và chạy λ-Tune từ đầu trên Windows, dùng PostgreSQL chạy trong Docker và dữ liệu TPC-H SF1. Các lệnh đều là PowerShell và đã được chạy thử trên máy dưới đây.

| Thành phần | Phiên bản đã kiểm chứng |
|---|---|
| Hệ điều hành | Windows 11, CPU 6 nhân / 12 luồng, RAM 32 GB |
| Docker Desktop | 29.7.2 (cấp cho container ~15.5 GB RAM) |
| uv | 0.13.6 |
| Python | 3.12.16 (do uv tải về, không cần cài Python riêng) |
| PostgreSQL | 16.15 (image `postgres:16-bookworm`) |

Thời gian tham khảo trên máy này: dựng DB và nạp dữ liệu khoảng 2–3 phút, một lần chạy pipeline với 5 cấu hình có sẵn khoảng 4–5 phút.

> **Cảnh báo.** λ-Tune **xóa mọi index không phải khóa chính** và chạy `ALTER SYSTEM RESET ALL` rồi restart DB ở mỗi cấu hình. Chỉ trỏ nó vào một DB dành riêng như container dưới đây, tuyệt đối không trỏ vào DB đang dùng thật.

---

## Bước 0. Điều kiện cần

1. **Docker Desktop** đã cài và đang chạy. Kiểm tra: `docker info`.
2. **uv** (trình quản lý Python). Kiểm tra: `uv --version`. Nếu chưa có, xem hướng dẫn cài tại trang của uv.
3. Còn trống khoảng 10 GB ổ đĩa.
4. Cổng **5440** chưa bị dùng. Cổng 5432 thường bị PostgreSQL cài trực tiếp trên Windows chiếm, nên hướng dẫn này cố ý dùng cổng 5440.
5. Chỉ cần API key LLM nếu chạy giai đoạn sinh cấu hình (Bước 6B). Bước 6A không cần key.

Mọi lệnh bên dưới chạy trong PowerShell, tại thư mục gốc của project.

---

## Bước 1. Tạo môi trường Python

```powershell
# Tạo venv Python 3.12 (uv tự tải Python 3.12 nếu máy chưa có).
# --clear sẽ XÓA .venv cũ nếu đã tồn tại.
uv venv --python 3.12 --clear .venv

# Tạo bản requirements dành cho Windows:
#  - psycopg2 phải đổi thành psycopg2-binary (bản thường phải build từ source, cần MSVC và pg_config)
#  - thêm psutil (utils.py có import)
$req = Join-Path $env:TEMP "req_windows.txt"
(Get-Content requirements.txt) -replace '^psycopg2>=', 'psycopg2-binary>=' | Set-Content $req -Encoding ascii
Add-Content $req "psutil" -Encoding ascii

# Cài đặt. constraints.txt ghim openai/litellm để tránh xung đột với httpx và click đã ghim.
uv pip install --python .\.venv\Scripts\python.exe -r $req -c constraints.txt
```

Kích hoạt môi trường. Làm lại ở **mỗi terminal mới**:

```powershell
.\.venv\Scripts\Activate.ps1
$env:PYTHONUTF8 = "1"            # tránh lỗi mã hóa khi in tiếng Việt hoặc ký tự đặc biệt
$env:PYTHONPATH = $PWD.Path      # cần cho `python -m unittest` và `python -c ...`
```

Nếu PowerShell báo `running scripts is disabled`, chạy một lần `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`, hoặc bỏ qua việc kích hoạt và gọi thẳng `.\.venv\Scripts\python.exe` thay cho `python`.

Kiểm tra: `python --version` phải ra `3.12.x`, và `uv pip check` phải báo `All installed packages are compatible`.

---

## Bước 2. Tạo file cấu hình

Tạo `lambdatune/resources/config.ini` (file này nằm trong `.gitignore`, không bị commit):

```ini
[LAMBDA_TUNE]
llm = openai/gpt-5.5
openai_key = <OPENAI_API_KEY>

[POSTGRES]
host = 127.0.0.1
port = 5440
user = postgres
password = <MAT_KHAU_TUY_CHON>
docker_container = lambdatune-pg16
```

Lưu ý:

- **Không viết comment cùng dòng với giá trị.** `configparser` không bỏ phần sau dấu `;`, nên `llm = gpt-4 ; ghi chú` cho ra giá trị `gpt-4 ; ghi chú`, và `anthropic_key = ; optional` cho ra key là `; optional`. Ví dụ trong README và CLAUDE.md của repo mắc lỗi này. Hãy đặt comment ở dòng riêng, bắt đầu bằng `#`.
- Chuỗi `llm` theo định dạng LiteLLM: `gpt-4o`, `anthropic/claude-sonnet-4-6`, `ollama/llama3`, ...
- `docker_container` là **tên** container ở Bước 3. Tool dùng nó để `docker restart` sau mỗi lần đổi tham số.
- Đặt `host = 127.0.0.1` thay vì `localhost` để tránh thông báo `connection refused (::1)` ngay sau khi restart, vì cổng Docker chỉ mở trên IPv4.
- Mật khẩu chỉ có tác dụng **lúc tạo container lần đầu** (Bước 3). Đổi `password` trong file về sau không đổi mật khẩu của DB.

---

## Bước 3. Dựng PostgreSQL và nạp dữ liệu TPC-H

### 3.1. Tạo container

```powershell
$C = "lambdatune-pg16"; $PORT = 5440; $VOL = "lambdatune_pgdata"

# Đọc mật khẩu từ config.ini (không in ra màn hình)
$pw = (Select-String -Path lambdatune\resources\config.ini -Pattern '^password\s*=\s*(.+)$').Matches[0].Groups[1].Value.Trim()

docker run -d --name $C --restart unless-stopped --shm-size=2g `
  -e POSTGRES_PASSWORD=$pw -e POSTGRES_DB=tpch `
  -p "127.0.0.1:${PORT}:5432" -v "${VOL}:/var/lib/postgresql/data" `
  postgres:16-bookworm

# Đợi DB sẵn sàng (kiểm tra qua TCP, vì lúc khởi tạo lần đầu server tạm chỉ nghe socket nội bộ)
for ($i = 0; $i -lt 30; $i++) {
  docker exec $C pg_isready -h 127.0.0.1 -U postgres -d tpch *> $null
  if ($LASTEXITCODE -eq 0) { break }
  Start-Sleep -Seconds 2
}
```

Hai tùy chọn quan trọng:

- `--shm-size=2g`: mặc định Docker chỉ cấp 64 MB `/dev/shm`, các truy vấn song song lớn sẽ lỗi `could not resize shared memory segment`.
- Tên DB phải là `tpch`: `run_lambdatune.py` lấy tên DB bằng đúng tên benchmark (`--benchmark tpch` thì DB là `tpch`).

### 3.2. Sinh dữ liệu và nạp vào DB

Script sinh dữ liệu dùng DuckDB (extension `tpch`), chạy trong môi trường tạm của uv nên không cài thêm gì vào `.venv`. Cần Internet để tải extension.

```powershell
# Chạy trong cùng phiên PowerShell với Bước 3.1 (dùng lại biến $C). Nếu mở terminal mới, khai báo lại: $C = "lambdatune-pg16"
$SF   = 1                                   # scale factor; đặt 0.01 để thử nhanh
$DATA = Join-Path $env:TEMP "lambdatune_tpch"

# Sinh 8 file CSV (SF=1 khoảng 1.1 GB)
uv run --no-project --with duckdb python -I scripts\tpch\gen_tpch.py $DATA $SF

# Tạo schema (chỉ có khóa chính, đúng trạng thái ban đầu mà tool yêu cầu)
docker cp scripts\tpch\tpch_schema.sql "${C}:/tmp/tpch_schema.sql"
docker cp $DATA "${C}:/tmp/tpch_data"
docker exec $C psql -U postgres -d tpch -v ON_ERROR_STOP=1 -q -f /tmp/tpch_schema.sql

# Nạp dữ liệu (lineitem mất khoảng 80 giây ở SF1)
foreach ($t in "region","nation","supplier","part","partsupp","customer","orders","lineitem") {
  docker exec $C psql -U postgres -d tpch -v ON_ERROR_STOP=1 -q -c "\copy $t FROM '/tmp/tpch_data/$t.csv' WITH (FORMAT csv, DELIMITER '|')"
  if ($LASTEXITCODE -ne 0) { Write-Output "NAP LOI: $t"; break }
}

docker exec $C psql -U postgres -d tpch -q -c "ANALYZE"

# Dọn file tạm
docker exec $C rm -rf /tmp/tpch_data /tmp/tpch_schema.sql
Remove-Item -Recurse -Force $DATA
```

### 3.3. Kiểm tra DB

```powershell
docker exec lambdatune-pg16 psql -U postgres -d tpch -c "select count(*) from lineitem"
docker exec lambdatune-pg16 psql -U postgres -d tpch -c "select tablename, indexname from pg_indexes where schemaname='public' order by 1"
```

Kết quả đúng ở SF1: `lineitem` có **6001215** dòng, và chỉ có **8 index**, tất cả kết thúc bằng `_pkey`.

---

## Bước 4. Kiểm tra nhanh trước khi chạy

**Kiểm tra Python kết nối được DB** (qua đúng driver của dự án):

```powershell
python -c "import logging; logging.disable(logging.CRITICAL); from lambdatune.utils import get_dbms_driver as g; c=g('POSTGRES',db='tpch').get_cursor(); c.execute('select count(*) from lineitem'); print(c.fetchone())"
```

Kết quả đúng: `(6001215,)`.

**Chạy unit test:**

```powershell
python -m unittest tests.prompt_generator -v
```

Hiện tại kết quả là `Ran 6 tests ... FAILED (failures=3, errors=1)`. Đây là tình trạng **đã biết của repo, không phải lỗi môi trường**:

- 3 test `test_optimize_with_dependencies_*` fail vì kỳ vọng của test lệch với code. Trọng số trong test đều bằng 1 nên budget 300 không bao giờ ràng buộc, solver chọn hết.
- `test_hide_table_columns_2` báo lỗi vì thiếu file `./resources/test_config_hidden_cols.json`.

---

## Bước 5. Hiểu 2 giai đoạn của pipeline

| Giai đoạn | Cờ | Làm gì | Cần LLM |
|---|---|---|---|
| 1. Sinh cấu hình | `--config_gen` | Lấy plan của các query, nén thành các điều kiện join, gọi LLM sinh `--num-configs` cấu hình (index và tham số hệ thống), lưu vào thư mục `--configs` | Có |
| 2. Chọn cấu hình | luôn chạy | Thử từng cấu hình trên DB thật với adaptive timeout, tạo index theo thứ tự và chỉ khi query cần, đo thời gian | Không |

Nếu không có `--config_gen`, tool bỏ qua giai đoạn 1 và chỉ chạy giai đoạn 2 trên các file `.json` có sẵn trong `--configs`.

---

## Bước 6. Chạy

### 6A. Chạy với 5 cấu hình có sẵn (không gọi LLM, không tốn token)

```powershell
python lambdatune/run_lambdatune.py `
  --configs ./cau_hinh_ung_vien `
  --out ./ket_qua_chay_thu `
  --system POSTGRES --benchmark tpch
```

Luôn dùng một thư mục `--out` **mới** cho mỗi lần chạy: `reports.json` được cộng dồn vào file cũ nếu thư mục đã tồn tại.

### 6B. Sinh cấu hình mới bằng LLM rồi chạy

Lần đầu nên chạy thử với **1 cấu hình** để kiểm tra key và model trước khi tốn nhiều token hơn:

```powershell
python lambdatune/run_lambdatune.py `
  --configs ./cau_hinh_moi --out ./ket_qua_moi `
  --system POSTGRES --benchmark tpch `
  --config_gen --num-configs 1 --memory 16 --cores 12
```

Rồi chạy đủ, ví dụ 5 cấu hình:

```powershell
python lambdatune/run_lambdatune.py `
  --configs ./cau_hinh_moi5 --out ./ket_qua_moi5 `
  --system POSTGRES --benchmark tpch `
  --config_gen --num-configs 5 --memory 16 --cores 12
```

- `--memory 16` nên đặt theo **RAM cấp cho Docker**, không phải RAM của máy. Tool tự dò ra 31 GB, nhưng container chỉ có ~15.5 GB, nên LLM sẽ đề xuất `shared_buffers` quá lớn. Xem RAM của Docker bằng `docker info --format "{{.MemTotal}}"` (đơn vị byte).
- `--configs` ở đây là tên thư mục **mới** để lưu các file cấu hình do LLM sinh ra.
- Đổi nhà cung cấp LLM bằng `--provider` và `--model`, ví dụ `--provider anthropic --model claude-sonnet-4-6 --api-key $env:ANTHROPIC_API_KEY`.
- Giai đoạn gọi LLM đã chạy được với `llm = openai/gpt-5.5` (lần chạy `--num-configs 1` ghi ra `cau_hinh_moi/` và `ket_qua_moi/`, 58 lệnh SQL, chạy hết 22/22 query). Nếu bước này lỗi trên máy khác, lỗi gần như chắc chắn nằm ở key hoặc model, không phải ở DB.

Tham số khác: `--indexes-only` (chỉ sinh index, bỏ qua tham số hệ thống), `--benchmark tpcds|job` (chưa thử, cần nạp dữ liệu và DB tương ứng, tên DB phải trùng tên benchmark).

---

## Bước 7. Xem kết quả

Tool **không tự in cấu hình tốt nhất** ra màn hình. Dùng script tóm tắt:

```powershell
python scripts/summarize_reports.py ./ket_qua_chay_thu
```

Ví dụ kết quả (chạy 6A trên máy kiểm chứng):

```
config           xong    query     index   t_index   t_query
..._0_1795176503 False    9/22     13/17     8.86s    10.05s
..._1_1795176544 False   21/22     15/15    18.97s    10.02s
..._2_1795176566 True    22/22     17/17    18.96s    11.23s
..._3_1795176609 True    22/22       9/9    10.14s    10.39s
..._4_1795176641 True    22/22     19/19    18.30s     9.24s

Cấu hình tốt nhất: config_tpch_tokens_9223372036854775807_0.2_4_1795176641
Tổng thời gian query: 9.24s
```

Ý nghĩa các cột: `xong` là cấu hình có chạy hết 22 query trong timeout hay không, `index` là số index đã tạo trên số index được đề xuất, `t_index` là thời gian tạo index, `t_query` là thời gian chạy query.

Cấu trúc thư mục kết quả:

- `<out>/reports.json`: số liệu từng cấu hình theo từng round.
- `<out>/<config_id>/<query_id>.json`: thời gian và plan của từng query.
- `<configs>/<config_id>.json`: nội dung cấu hình (prompt, danh sách lệnh SQL) cần áp dụng nếu bạn muốn dùng cấu hình tốt nhất.

**Kết quả không ổn định giữa các lần chạy.** Cũng với 5 cấu hình trên, một lần chạy cho cấu hình `_4` thắng (9.24 s), lần khác cho `_3` thắng (12.46 s). Nguyên nhân (suy luận từ cách tool hoạt động) là thời gian đo bằng đồng hồ thật nên nhiễu theo cache và tải máy, đồng thời tool dừng ở round đầu tiên có cấu hình chạy hết workload và cắt sớm các cấu hình sau bằng timeout. Nếu cần so sánh nghiêm túc, hãy chạy nhiều lần và đối chiếu kết quả.

Sau khi chạy xong, tool tự đưa DB về trạng thái gốc (không còn index ngoài PK, tham số về mặc định).

---

## Bước 8. Quản lý container

```powershell
docker stop lambdatune-pg16      # tạm dừng, dữ liệu vẫn còn
docker start lambdatune-pg16     # bật lại (container có sẵn restart policy unless-stopped)

# Xóa hoàn toàn (mất dữ liệu, phải làm lại Bước 3):
docker rm -f lambdatune-pg16
docker volume rm lambdatune_pgdata
```

Nếu chỉ cần tạo lại container mà giữ dữ liệu (ví dụ quên `--shm-size`), chỉ chạy `docker rm -f lambdatune-pg16` rồi chạy lại lệnh `docker run` ở Bước 3.1 (không xóa volume). Khi đó mật khẩu cũ trong volume vẫn được giữ, và `POSTGRES_PASSWORD` mới bị bỏ qua.

---

## Xử lý lỗi thường gặp

| Triệu chứng | Nguyên nhân và cách xử lý |
|---|---|
| `python` mở Microsoft Store hoặc báo không tìm thấy | Windows chỉ có shortcut của Store. Dùng Python trong venv (Bước 1), hoặc gọi `.\.venv\Scripts\python.exe`. |
| `running scripts is disabled` khi kích hoạt venv | `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`, hoặc gọi thẳng `.\.venv\Scripts\python.exe`. |
| Lỗi build `psycopg2` (thiếu `pg_config` hoặc MSVC) | Dùng `psycopg2-binary` như Bước 1, đừng cài thẳng `requirements.txt`. |
| `error during connect` hoặc `docker: ... pipe` | Docker Desktop chưa chạy. Mở Docker Desktop và đợi nó sẵn sàng. |
| `port is already allocated` khi `docker run` | Cổng 5440 đang bị dùng. Đổi `$PORT` ở Bước 3.1 và `port` trong `config.ini` cho khớp. Tránh 5432 (PostgreSQL trên Windows). |
| `password authentication failed` | Mật khẩu trong `config.ini` khác mật khẩu lúc tạo container. Đổi bằng `docker exec lambdatune-pg16 psql -U postgres -c "ALTER USER postgres PASSWORD '<mật khẩu mới>'"`, hoặc tạo lại container và volume. |
| `Failed to restart Postgres Docker container` | `docker_container` trong `config.ini` sai tên. Kiểm tra bằng `docker ps -a`. |
| `connection refused` ngay sau khi restart, rồi tự hết | Bình thường: tool thử kết nối lại 3 lần, mỗi lần cách 10 giây. Đặt `host = 127.0.0.1` để giảm thông báo này. |
| `could not resize shared memory segment` | Container tạo thiếu `--shm-size`. Tạo lại container theo mục "Quản lý container". |
| Postgres không khởi động lại sau khi áp tham số | Theo code, tool sẽ tự xóa `postgresql.auto.conf` trong container rồi restart. Nếu vẫn lỗi: `docker logs lambdatune-pg16`. |
| `UnicodeEncodeError` | Đặt `$env:PYTHONUTF8 = "1"` (Bước 1). |
| `ModuleNotFoundError: lambdatune` | Chạy từ thư mục gốc project và đặt `$env:PYTHONPATH = $PWD.Path`. |
| In ra `Restricted license` của Gurobi | Bình thường: bản `gurobipy` từ pip dùng license giới hạn kích thước model (đủ cho TPC-H). Với TPC-DS hoặc JOB chưa kiểm chứng có vượt giới hạn hay không. |
| Lỗi 401 hoặc `AuthenticationError` ở giai đoạn 1 | Key LLM sai hoặc hết hạn. Kiểm tra `openai_key` (hoặc dùng `--api-key`). Lưu ý `--api-key` hiện bị ghi đè bởi key trong `config.ini` và biến môi trường mỗi lần gọi LLM (lỗi đã biết của repo), nên cách chắc chắn là sửa `config.ini`. |
| Kết quả `--out` có gấp đôi số dòng | Dùng lại thư mục `--out` cũ, `reports.json` được cộng dồn. Dùng thư mục mới cho mỗi lần chạy. |

---

## Giao diện web

Giao diện mới nằm ở `ui/` (một trang: nhập workload và tham số, xem log khi chạy, xem kết quả):

```powershell
.\.venv\Scripts\Activate.ps1
streamlit run ui\app.py
```

Cần DB đã dựng (Bước 3) và khóa LLM trong `config.ini` hoặc biến môi trường `OPENAI_API_KEY`. Workload chỉ nhận câu `SELECT`/`WITH`. Mỗi lần chạy lưu log và kết quả ở `ui/runs/<id>/`.

Khi chạy, khối "2. Tiến trình" có thanh 4 ô (nén workload và tạo prompt, gọi LLM, đánh giá và chọn, kết quả), mỗi ô có trạng thái chờ / đang chạy / xong / lỗi và 1–3 dòng số liệu rút từ log thật. Hộp log bên dưới tự cuộn xuống cuối, mỗi dòng gắn nhãn `[GĐ1]`..`[GĐ4]` (`[--]` là dòng trước giai đoạn 1). Lõi không có dòng log báo bắt đầu GĐ1, kết thúc GĐ3 và toàn bộ GĐ4, nên các mốc đó do giao diện tự đánh dấu và ô GĐ1 ghi "Token: không có dữ liệu" vì lõi không đếm token. Danh sách sự kiện của mỗi lần chạy lưu ở `ui/runs/<id>/events.jsonl`.

Khối "3. Kết quả" có hai tab. Tab **Kết quả** là cấu hình tốt nhất, bảng so sánh và lý do chọn. Tab **Quy trình chạy** là 4 thẻ cho thấy bài toán của từng bước và đầu ra thật của nó: (1) các cặp cột join với giá trị V(p), cặp nào được giữ hay bỏ, ngân sách B và prompt đã điền; (2) k cấu hình LLM sinh ra; (3) từng vòng timeout, mỗi cấu hình một thanh gồm truy vấn xong, đoạn tạo index và truy vấn bị ngắt (di chuột vào đoạn để xem tên truy vấn và số giây); (4) thứ tự truy vấn gốc so với thứ tự tối ưu và chi phí index kỳ vọng. Dưới cùng là nhật ký 60 sự kiện gần nhất. Tab tự làm mới mỗi 2 giây khi đang chạy.

Những gì cần đọc đúng nghĩa trong tab này:
- **Ngân sách B không phải token.** Lõi tính trọng số bằng số ký tự của khóa join và không đếm token, B mặc định là `sys.maxsize` nên ILP không loại cặp nào vì ngân sách.
- **Thời gian tạo index là ước lượng.** Lõi chỉ ghi tổng thời gian tạo index của mỗi vòng. Từng đoạn được suy ra từ mốc thời gian lúc đọc các dòng log và giây truy vấn do lõi đo; tổng ước lượng và tổng lõi ghi nhận được in cạnh nhau ở mỗi hàng để bạn tự đối chiếu.
- **Số vòng được suy ra** từ dòng log `New config order`, vì lõi không tự đếm vòng (`max_rounds` không có tác dụng).
- **Chi phí index "trước"** do giao diện tính bằng hàm `compute_order_cost` có sẵn trong lõi, trên đúng dữ liệu mà quy hoạch động đã dùng; lõi không tự tính con số này.
- Thẻ 1 và 4 cần các giá trị trung gian mà lõi không in ra, nên `ui/worker.py` bọc 4 hàm của lõi trong tiến trình con để ghi lại tham số và kết quả của chúng (không sửa file nào trong `lambdatune/`).

Chạy từ **thư mục gốc project**: file `.streamlit/config.toml` ở đó đặt giao diện chỉ nghe trên `localhost`. Giao diện không có xác thực và mỗi lần chạy tiêu token LLM cùng tải DB, nên đừng mở ra mạng LAN (ví dụ bằng `--server.address 0.0.0.0`).

Giao diện cũ `lambdatune/ui/Home.py` vẫn còn nguyên. Báo cáo review trong `.agents/tasks/code-review-report.md` ghi 2 trang `1_Tune` và `2_Configuration_Generator` của nó đang lỗi, và tôi chưa chạy thử.

---

## Bảo mật

- `config.ini` chứa API key và mật khẩu DB dạng văn bản thường. Đừng commit, đừng gửi lên nơi chia sẻ.
- Nếu thư mục project nằm trong vùng đồng bộ cloud (Google Drive, OneDrive), hãy coi key trong `config.ini` là đã lộ và **thu hồi, tạo key mới**. Báo cáo review cũ đã khuyến nghị việc này.
- SQL do LLM sinh ra được chạy nguyên văn trên DB bằng tài khoản superuser. Vì vậy chỉ chạy trên container riêng như hướng dẫn này.
