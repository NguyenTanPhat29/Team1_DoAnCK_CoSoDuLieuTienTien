"""Sinh dữ liệu TPC-H ra các file CSV (dấu phân cách '|', không header) bằng DuckDB.

Dùng:  uv run --no-project --with duckdb python -I scripts/tpch/gen_tpch.py <thư_mục_ra> [scale_factor]
Xem HUONG_DAN_CHAY.md (Bước 3) để biết cách nạp các file này vào PostgreSQL.
"""
import os
import sys
import time

import duckdb

out_dir = sys.argv[1]
sf = float(sys.argv[2]) if len(sys.argv) > 2 else 1.0
os.makedirs(out_dir, exist_ok=True)

con = duckdb.connect()
con.execute("INSTALL tpch")
con.execute("LOAD tpch")

t0 = time.time()
con.execute(f"CALL dbgen(sf={sf})")
print(f"dbgen sf={sf} done in {time.time() - t0:.1f}s")

for (table,) in con.execute("SELECT table_name FROM information_schema.tables ORDER BY 1").fetchall():
    path = os.path.join(out_dir, f"{table}.csv").replace("\\", "/")
    con.execute(f"COPY {table} TO '{path}' (DELIMITER '|', HEADER false)")
    n = con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    print(f"{table:10} rows={n:>9}  file={os.path.getsize(path) / 1e6:8.1f} MB")
