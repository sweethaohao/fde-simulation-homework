#!/usr/bin/env bash
# 云端启动入口：给「发布为应用」沙箱 / 任意单端口容器使用。
#
# 与 run_prod.sh 的区别：
#   1) 不探 Ollama——云端没有本地模型，缺失时走设计内的规则基线降级，不是故障
#   2) 监听注入的 $PORT（平台只给一个公开端口），绑定 0.0.0.0
#   3) 数据库不存在时自动从 data/seed 重建（库文件不入库，README 已说明可复现）
#   4) 单 worker——Windows 下 --workers 2 会因 spawn 端口竞态报 WinError 10022
#
# 用法：PORT=8000 bash scripts/start_cloud.sh
set -euo pipefail

cd "$(dirname "$0")/.." || exit 1

# 1) 选一个可用的解释器（沙箱里通常是 python3）
PY="${PYTHON:-python3}"
if ! command -v "$PY" >/dev/null 2>&1; then
  PY=python
fi

# 2) JWT 密钥：R4 要求无密钥不得启动。
#    演示环境固定写死，不用 ${VAR:-默认} 形式——沙箱可能给不同进程注入不同随机值，
#    导致「签发的 token 在另一个进程校验失败」。固定值保证签发与校验必然一致。
#    真实生产应从密钥管理服务注入，不要用这里的值。
export APP_JWT_SECRET="cloud-demo-store-replenishment-2026-fixed-key-not-for-production"
# 3) 模型不可达时压缩超时，让降级立即发生，避免请求挂满 120 秒
export APP_LLM_TIMEOUT="${APP_LLM_TIMEOUT:-30}"
export APP_ENV="${APP_ENV:-prod}"
# 4) 文件时间戳统一 UTC，避免容器时区导致的日期错位
export TZ="${TZ:-UTC}"

DB="${APP_DB_PATH:-data/mvp.db}"

# 5) 首次启动建库：建表 + 灌种子 + 灌图谱（实测约 5 秒）
if [ ! -f "$DB" ]; then
  echo "[cloud] 数据库不存在，从 data/seed 重建：$DB"
  "$PY" scripts/init_db.py --db "$DB"
  "$PY" scripts/seed_graph.py --db "$DB"
else
  echo "[cloud] 复用已有数据库：$DB"
fi

# 5.1) 知识库：表为空则灌（切片 1–2 秒；线上无嵌入模型，走 FTS5 关键词检索）
KB_ROWS=$("$PY" - <<PY
import sqlite3
try:
    conn = sqlite3.connect("$DB")
    print(conn.execute("select count(*) from kb_chunks").fetchone()[0])
except Exception:
    print(0)
PY
)
if [ "${KB_ROWS:-0}" = "0" ]; then
  echo "[cloud] 知识库为空，灌入文档片段（不生成向量）"
  "$PY" scripts/seed_kb.py --db "$DB" --no-embed || echo "[cloud] 知识库灌入失败，问答将只返回单据与指标事实"
else
  echo "[cloud] 复用已有知识库：${KB_ROWS} 条片段"
fi

PORT="${PORT:-8000}"
echo "[cloud] 启动 http://0.0.0.0:${PORT} （单 worker）"

# 6) 反代后面需要信任转发头，否则审计里的来源 IP 全是 127.0.0.1
exec "$PY" -m uvicorn src.app.main:app \
  --host 0.0.0.0 \
  --port "$PORT" \
  --workers 1 \
  --proxy-headers \
  --forwarded-allow-ips="*"
