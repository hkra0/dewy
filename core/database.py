"""数据访问层（DAL）。

对外只暴露 get_conn() 与下面的 query_* / insert_* 函数，
业务代码（core/logic.py、api/routers.py）不应再直接 import sqlite3。

并发约定：所有连接都在 state.db_lock 保护下创建与关闭，
单个 with get_conn() 块即一个事务——正常退出自动 commit，
抛异常自动 rollback，任何路径下都保证 close（含提前 return）。
"""

from contextlib import contextmanager
from itertools import groupby
import logging
import math
import os
import sqlite3

import core.state as state

logger = logging.getLogger(__name__)

# node_data 的保留窗口。采样每 10 分钟一轮、每节点每天约 144 行，
# 不清理的话表会无限增长，而全表扫描的日均查询会随之逐年变慢。
# 应用本身最远只读 30 天（/api/history 的 daily 视图），365 天是留给
# 将来做长期分析的余量。设为 0 表示不清理。
_RETENTION_DEFAULT_DAYS = 365
try:
    NODE_DATA_RETENTION_DAYS = int(os.environ.get("DEWY_DATA_RETENTION_DAYS", _RETENTION_DEFAULT_DAYS))
except ValueError:
    logger.error("DEWY_DATA_RETENTION_DAYS=%r 非法，退回默认 %d 天",
                 os.environ.get("DEWY_DATA_RETENTION_DAYS"), _RETENTION_DEFAULT_DAYS)
    NODE_DATA_RETENTION_DAYS = _RETENTION_DEFAULT_DAYS

PRUNE_BATCH_SIZE = 500  # 每批删除的行数，避免长时间独占 db_lock

# node_data 的固定列。驱动 read() 返回的其它字段落到 node_metrics 长表，
# 这样新增一个测量量（照度、EC、CO₂…）不必改 schema。
NODE_DATA_FIELDS = ("temperature", "humidity", "soil_moisture", "soil_adc_raw", "pressure", "voltage", "current")

# 采样字典里不属于测量值、不该被当作指标存起来的键
_NON_METRIC_KEYS = frozenset({"node_id", "timestamp", "is_anomaly"})


_active_conn = None
_active_depth = 0
_active_db_file = None


@contextmanager
def get_conn():
    """获取一个受锁保护、自动提交/回滚/关闭的可重入连接。

    - 单层调用：打开连接并设置内存与 WAL 友好的 PRAGMA（cache_size=-512、
      mmap_size=0、temp_store=MEMORY、synchronous=NORMAL、busy_timeout=5000），退出时提交并关闭。
      显式设置 temp_store=MEMORY 可避免 Debian/RPi OS 默认 TEMP_STORE=1 将 GROUP BY/ORDER BY
      临时 B-tree 写到 SD 卡的 /var/tmp（ext4），消除只读查询产生的磁盘元数据磨损并显著提速。
    - 嵌套调用（同一锁内、同一 DB_FILE）：复用外层连接与事务，减少 /api/history
      等组合查询重复建连与解析 schema 的开销。
    """
    global _active_conn, _active_depth, _active_db_file
    with state.db_lock:
        if _active_conn is not None and _active_db_file == state.DB_FILE:
            _active_depth += 1
            try:
                yield _active_conn
            finally:
                _active_depth -= 1
            return

        conn = sqlite3.connect(state.DB_FILE, timeout=5.0)
        prev_conn, prev_depth, prev_file = _active_conn, _active_depth, _active_db_file
        try:
            conn.execute("PRAGMA cache_size = -512")
            conn.execute("PRAGMA mmap_size = 0")
            conn.execute("PRAGMA temp_store = MEMORY")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA busy_timeout = 5000")
            _active_conn, _active_depth, _active_db_file = conn, 1, state.DB_FILE
            yield conn
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            _active_conn, _active_depth, _active_db_file = prev_conn, prev_depth, prev_file
            conn.close()


def query(sql, params=()):
    """只读查询，返回全部行。"""
    with get_conn() as conn:
        return conn.execute(sql, params).fetchall()


def execute(sql, params=()):
    """单条写入，返回受影响行数。"""
    with get_conn() as conn:
        return conn.execute(sql, params).rowcount


def wal_checkpoint():
    """在低峰维护期执行 WAL 截断检查点，防止长期运行后 WAL 文件持续占用空间。"""
    try:
        with get_conn() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except Exception as e:
        logger.warning("SQLite WAL checkpoint 失败: %s", e)


# ==================== 建表 ====================

def init_db():
    with get_conn() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA journal_size_limit=2097152")
        conn.execute('''
            CREATE TABLE IF NOT EXISTS node_data (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                node_id TEXT NOT NULL,
                temperature REAL,
                humidity REAL,
                soil_moisture REAL,
                soil_adc_raw REAL,
                pressure REAL,
                voltage REAL,
                current REAL,
                is_anomaly INTEGER DEFAULT 0
            )
        ''')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS watering_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                node_id TEXT DEFAULT 'main',
                duration REAL,
                soil_before REAL
            )
        ''')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_node_data_query ON node_data (node_id, is_anomaly, timestamp)')
        # (node_id, timestamp) 索引支撑含 (is_anomaly=0 OR is_anomaly IS NULL) 的时间窗范围扫描，
        # 避免 SQLite 退化为扫描该节点全部历史行。
        conn.execute('CREATE INDEX IF NOT EXISTS idx_node_data_node_ts ON node_data (node_id, timestamp)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_watering_log_node ON watering_log (node_id, timestamp)')
        # 水泵安全状态必须跨服务重启保留。人工急停和传感器联锁分开存：
        # 自动恢复只能清后者，绝不能替用户解除人工急停。
        conn.execute('''
            CREATE TABLE IF NOT EXISTS watering_safety (
                node_id TEXT PRIMARY KEY,
                manual_stop INTEGER NOT NULL DEFAULT 0,
                sensor_interlock INTEGER NOT NULL DEFAULT 0,
                interlock_reason TEXT,
                interlock_since DATETIME,
                recovery_count INTEGER NOT NULL DEFAULT 0,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS photo_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                date TEXT NOT NULL UNIQUE,
                filename TEXT NOT NULL,
                file_size INTEGER,
                thumb_size INTEGER
            )
        ''')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_photo_log_date ON photo_log (date)')
        # node_data 之外的测量量。长表而非加列：第三方驱动能返回什么字段
        # 事先不可知，加一个传感器不应该要求改 schema 和迁移脚本
        conn.execute('''
            CREATE TABLE IF NOT EXISTS node_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                node_id TEXT NOT NULL,
                key TEXT NOT NULL,
                value REAL
            )
        ''')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_node_metrics_query ON node_metrics (node_id, key, timestamp)')
        # (node_id, timestamp) 索引支撑不带 key 条件的 24h/7d/daily 指标时间窗范围扫描。
        conn.execute('CREATE INDEX IF NOT EXISTS idx_node_metrics_node_ts ON node_metrics (node_id, timestamp)')

        # ---- 轻量级 schema 迁移 ----
        # CREATE TABLE IF NOT EXISTS 不会给已存在的表加新列。
        # 幂等：PRAGMA table_info 检查列是否已存在，存在则跳过。
        cols = [row[1] for row in conn.execute("PRAGMA table_info(node_data)")]
        if "soil_adc_raw" not in cols:
            conn.execute("ALTER TABLE node_data ADD COLUMN soil_adc_raw REAL")
            logger.info("已为 node_data 添加 soil_adc_raw 列（校准功能）")

        # 脉冲式浇水新增列：pulse_count（脉冲数）和 soil_after（浇后湿度）
        water_cols = [row[1] for row in conn.execute("PRAGMA table_info(watering_log)")]
        if "pulse_count" not in water_cols:
            conn.execute("ALTER TABLE watering_log ADD COLUMN pulse_count INTEGER DEFAULT 1")
            logger.info("已为 watering_log 添加 pulse_count 列（脉冲浇水）")
        if "soil_after" not in water_cols:
            conn.execute("ALTER TABLE watering_log ADD COLUMN soil_after REAL")
            logger.info("已为 watering_log 添加 soil_after 列（脉冲浇水）")

        # 每日照片补光状态列：1=正常或无需补拍，0=拍摄时补光失败待同日恢复后补拍
        photo_cols = [row[1] for row in conn.execute("PRAGMA table_info(photo_log)")]
        if "lit" not in photo_cols:
            conn.execute("ALTER TABLE photo_log ADD COLUMN lit INTEGER DEFAULT 1")
            logger.info("已为 photo_log 添加 lit 列（补光失败自动补拍）")


# ==================== node_data（传感器归档） ====================

def _finite_or_none(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    return None


def _extra_metric_rows(record):
    """一条采样里不属于 node_data 固定列的数值字段。

    只收有限数值：驱动返回状态字符串（"ok"、设备型号之类）是常见写法，
    把它们塞进 value REAL 列没有意义。None 与 NaN/Inf 也跳过。
    """
    from core.metric_metadata import SNAPSHOT_METADATA
    node_id = record.get("node_id")
    rows = []
    for key, value in record.items():
        if key in _NON_METRIC_KEYS or key in NODE_DATA_FIELDS or key in SNAPSHOT_METADATA:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        fval = float(value)
        if not math.isfinite(fval):
            continue
        rows.append((node_id, key, fval))
    return rows


def insert_node_data(records):
    """批量写入一轮采样。records 为 dict 列表，需含 node_id。

    固定列进 node_data，其余数值字段进 node_metrics——两张表同一个事务，
    以免一半写进去一半没写。
    """
    if not records:
        return

    extra_rows = []
    for d in records:
        extra_rows.extend(_extra_metric_rows(d))

    with get_conn() as conn:
        conn.executemany('''
            INSERT INTO node_data (node_id, temperature, humidity, soil_moisture, soil_adc_raw, pressure, voltage, current)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''', [
            (d.get("node_id"),
             _finite_or_none(d.get("temperature")),
             _finite_or_none(d.get("humidity")),
             _finite_or_none(d.get("soil_moisture")),
             _finite_or_none(d.get("soil_adc_raw")),
             _finite_or_none(d.get("pressure")),
             _finite_or_none(d.get("voltage")),
             _finite_or_none(d.get("current")))
            for d in records
        ])
        if extra_rows:
            conn.executemany(
                "INSERT INTO node_metrics (node_id, key, value) VALUES (?, ?, ?)",
                extra_rows,
            )


def query_recent_soil(node_id, limit=5):
    """取最近 N 条土壤读数，用于离群值判定。返回 [(id, soil_moisture), ...] 倒序。"""
    return query(
        "SELECT id, soil_moisture FROM node_data WHERE node_id=? ORDER BY id DESC LIMIT ?",
        (node_id, limit),
    )


def query_latest_soil(node_id):
    """最近一条可用、未标异常的土壤湿度；没有历史时返回 None。"""
    rows = query('''
        SELECT soil_moisture
        FROM node_data
        WHERE node_id=? AND soil_moisture IS NOT NULL
          AND (is_anomaly = 0 OR is_anomaly IS NULL)
        ORDER BY id DESC LIMIT 1
    ''', (node_id,))
    return rows[0][0] if rows else None


def query_soil_adc_series(node_id, days=30):
    """过去 days 天内的 (本地日期, soil_adc_raw) 序列，供离线 ABC 校准使用。

    排除离群值行与 NULL 读数；按 timestamp 收窄，走 idx_node_data_query 索引。
    """
    return query('''
        SELECT date(timestamp, 'localtime'), soil_adc_raw
        FROM node_data
        WHERE node_id=? AND (is_anomaly = 0 OR is_anomaly IS NULL)
          AND soil_adc_raw IS NOT NULL
          AND timestamp >= datetime('now', ?)
        ORDER BY timestamp ASC
    ''', (node_id, f"-{int(days)} days"))


def prune_node_data(retention_days=None):
    """删除超出保留窗口的采样行，返回删除条数。

    只清 node_data 与 node_metrics——浇水与照片记录是稀疏的人类可读事件，全部保留。
    分批删除：单条 DELETE 删掉几十万行会长时间持有 db_lock，
    把 /api/monitor 一起卡住。

    不执行 VACUUM：SQLite 会复用释放的页，文件不缩小但也不再增长，
    而 VACUUM 需要重写整库，在 SD 卡上代价过高。
    """
    days = NODE_DATA_RETENTION_DAYS if retention_days is None else retention_days
    if days <= 0:
        return 0

    cutoff = f"-{int(days)} days"

    # 每批都带上 timestamp 条件，删除范围只由它决定。
    # ORDER BY id 是为了让 SQLite 顺着主键扫、凑够一批就停：正常情况下
    # 过期行都在 id 低位，扫几百行即可，不会每批全表扫。
    # 不要改成先取 MAX(id) 再按 id 区间删——那要求 id 与 timestamp 同向
    # 递增，而 scripts/migrate_db.py 会写入带历史时间戳的行，一旦顺序
    # 不成立就会连未过期的数据一起删掉。
    total = 0
    for table in ("node_data", "node_metrics"):
        while True:
            deleted = execute(f'''
                DELETE FROM {table} WHERE id IN (
                    SELECT id FROM {table} WHERE timestamp < datetime('now', ?)
                    ORDER BY id LIMIT ?
                )
            ''', (cutoff, PRUNE_BATCH_SIZE))
            total += deleted
            if deleted < PRUNE_BATCH_SIZE:
                break
    return total


# ==================== node_metrics（固定列之外的测量量） ====================

def query_metric_keys(node_id):
    """该节点存过哪些额外指标，按名字排序。"""
    rows = query(
        "SELECT DISTINCT key FROM node_metrics WHERE node_id=? ORDER BY key",
        (node_id,),
    )
    return [r[0] for r in rows]


def query_metric_history(node_id, key, hours=24, limit=2000):
    """某个额外指标的近期序列，返回 [(本地时间, 值), ...] 正序。

    limit 是兜底：调用方给了很大的 hours 时，仍不至于把几万行塞进一次响应。
    """
    rows = query('''
        SELECT strftime('%H:%M', timestamp, 'localtime'), value, strftime('%s', timestamp)
        FROM node_metrics
        WHERE node_id=? AND key=? AND timestamp >= datetime('now', ?)
        ORDER BY id DESC LIMIT ?
    ''', (node_id, key, f"-{int(hours)} hours", limit))
    return [(r[0], r[1]) for r in reversed(rows)]


def query_24h_metrics(node_id):
    """24 小时内的额外指标，返回 [(时刻, key, 值), ...]。

    时刻的格式与 query_24h_history 一致，调用方据此并进同一条时间轴。
    """
    return query('''
        SELECT strftime('%H:%M', timestamp, 'localtime'), key, value
        FROM node_metrics
        WHERE node_id=? AND timestamp >= datetime('now', '-24 hours')
        ORDER BY timestamp ASC
    ''', (node_id,))


def query_daily_metrics(node_id, days=30):
    """按天聚合的额外指标，返回 [(日期, key, 均值), ...]。

    与 query_daily_history 一样必须带时间窗口：按 date() 分组是表达式分组，
    索引用不上，没有 WHERE 就是全表扫描且逐年变慢。
    """
    return query('''
        SELECT date(timestamp, 'localtime') as day, key, AVG(value)
        FROM node_metrics
        WHERE node_id=? AND timestamp >= datetime('now', ?)
        GROUP BY day, key
        ORDER BY day ASC
    ''', (node_id, f"-{int(days)} days"))


def query_7d_metrics(node_id, days=7):
    """过去 days 天按小时聚合的额外指标，返回 [(时刻桶, key, 聚合值), ...]。

    时刻桶格式为 'YYYY-MM-DD HH:00'，调用方据此切片并进同一条时间轴。
    离散事件（如 fed / skipped）按 MAX 聚合避免被 0 冲淡，连续测量量按 AVG 聚合。
    """
    return query('''
        SELECT strftime('%Y-%m-%d %H:00', timestamp, 'localtime') as hour_bucket,
               key,
               CASE WHEN key IN ('fed', 'skipped') THEN MAX(value) ELSE AVG(value) END
        FROM node_metrics
        WHERE node_id=? AND timestamp >= datetime('now', ?)
        GROUP BY hour_bucket, key
        ORDER BY hour_bucket ASC
    ''', (node_id, f"-{int(days)} days"))


def query_today_first_fed_time(node_id):
    """查询指定节点今日首次上报喂食 (fed >= 1.0) 的本地时刻字符串 (如 '07:40')。"""
    rows = query('''
        SELECT strftime('%H:%M', timestamp, 'localtime')
        FROM node_metrics
        WHERE node_id=? AND key='fed' AND value >= 1.0
          AND date(timestamp, 'localtime') = date('now', 'localtime')
        ORDER BY timestamp ASC LIMIT 1
    ''', (node_id,))
    return rows[0][0] if rows else None


def clear_today_feeding_metrics(node_id):
    """清除指定节点今日已归档的 fed / skipped 指标，供撤销今日喂食/跳过记录时保持历史图表一致。"""
    with get_conn() as conn:
        conn.execute(
            """UPDATE node_metrics SET value = 0.0
               WHERE node_id = ? AND key IN ('fed', 'skipped') AND value > 0
                 AND date(timestamp, 'localtime') = date('now', 'localtime')""",
            (node_id,),
        )


def query_latest_metrics(node_id):
    """该节点每个额外指标的最新值，返回 {key: value}。"""
    rows = query('''
        SELECT key, value FROM node_metrics
        WHERE id IN (SELECT MAX(id) FROM node_metrics WHERE node_id=? GROUP BY key)
    ''', (node_id,))
    return {r[0]: r[1] for r in rows}


def mark_anomalies(row_ids):
    """把指定行标记为离群值，后续统计与图表会跳过。"""
    if not row_ids:
        return
    placeholders = ','.join('?' * len(row_ids))
    execute(f"UPDATE node_data SET is_anomaly = 1 WHERE id IN ({placeholders})", tuple(row_ids))


# ==================== watering_log（浇水） ====================

def query_last_watering_time(node_id):
    """最近一次实际出水浇水的 UTC 时间字符串；从未成功出水返回 None。

    排除 duration<=0 或 pulse_count=0 的空记录，避免单次水泵启动失败锁死 12 小时冷却。
    """
    rows = query(
        "SELECT timestamp FROM watering_log WHERE node_id=? "
        "AND COALESCE(duration, 0) > 0 AND COALESCE(pulse_count, 1) > 0 "
        "ORDER BY id DESC LIMIT 1",
        (node_id,),
    )
    return rows[0][0] if rows else None


def insert_watering(node_id, duration, soil_before, pulse_count=1, soil_after=None):
    execute(
        "INSERT INTO watering_log (node_id, duration, soil_before, pulse_count, soil_after) VALUES (?, ?, ?, ?, ?)",
        (node_id, duration, soil_before, pulse_count, soil_after),
    )


def query_watering_response_samples(
    node_id, days=60, limit=12,
    settle_start_min=120, settle_end_min=180,
    min_rise=3.0, min_settle_samples=2,
):
    """取近期有效自动浇水的"泵了多久 → 瞬时读数 → 稳态湿度"样本，供浇水响应模型学习。

    过滤条件：
      1. 仅自动脉冲浇水（soil_before / soil_after 非空且 pulse_count >= 1）；
      2. 有效进水：以**稳态**上升 >= min_rise 判定，剔除水瓶空转。不能用瞬时上升判定——
         探头离出水口远时停泵那一刻读数几乎不动，那样会把这类安装的样本全部丢光；
      3. 浇后 settle_end_min 分钟内没有紧接着发生下一次浇水，避免手动补水污染稳态窗；
      4. 稳态窗 [settle_start_min, settle_end_min] 内至少有 min_settle_samples 条
         正常归档样本（自然剔除刚浇完尚未稳定或树莓派离线期间的记录）。

    返回 [{"seconds", "before", "after", "settled", "age_days"}, ...]（按时间倒序，最多 limit 条）。
    """
    days = max(1, int(days))
    limit = max(1, int(limit))
    settle_start_min = max(1, int(settle_start_min))
    settle_end_min = max(settle_start_min + 1, int(settle_end_min))
    min_settle_samples = max(1, int(min_settle_samples))

    results = []
    with get_conn() as conn:
        candidates = conn.execute('''
            SELECT w.timestamp, w.duration, w.soil_before, w.soil_after,
                   julianday('now') - julianday(w.timestamp)
            FROM watering_log w
            WHERE w.node_id = ?
              AND w.timestamp >= datetime('now', ?)
              AND w.duration > 0
              AND w.soil_before IS NOT NULL
              AND w.soil_after IS NOT NULL
              AND COALESCE(w.pulse_count, 1) >= 1
              AND NOT EXISTS (
                  SELECT 1 FROM watering_log w2
                  WHERE w2.node_id = w.node_id
                    AND w2.id != w.id
                    AND w2.timestamp >= w.timestamp
                    AND w2.timestamp <= datetime(w.timestamp, ?)
              )
            ORDER BY w.timestamp DESC
            LIMIT ?
        ''', (
            node_id, f"-{days} days", f"+{settle_end_min} minutes", limit * 4,
        )).fetchall()

        start_mod = f"+{settle_start_min} minutes"
        end_mod = f"+{settle_end_min} minutes"
        for ts, seconds, before, after, age_days in candidates:
            rows = conn.execute('''
                SELECT soil_moisture
                FROM node_data
                WHERE node_id = ?
                  AND (is_anomaly = 0 OR is_anomaly IS NULL)
                  AND soil_moisture IS NOT NULL
                  AND timestamp >= datetime(?, ?)
                  AND timestamp <= datetime(?, ?)
                ORDER BY soil_moisture ASC
            ''', (node_id, ts, start_mod, ts, end_mod)).fetchall()
            if len(rows) < min_settle_samples:
                continue
            vals = [r[0] for r in rows]
            mid = len(vals) // 2
            settled = vals[mid] if len(vals) % 2 == 1 else (vals[mid - 1] + vals[mid]) / 2.0
            if settled - before < min_rise:
                continue
            results.append({
                "seconds": float(seconds), "before": float(before), "after": float(after),
                "settled": round(float(settled), 2), "age_days": max(0.0, float(age_days)),
            })
            if len(results) >= limit:
                break
    return results


def query_daily_temperature(node_id, days):
    """最近 days 天每天的平均气温：{几天前(本地日期): 均温}，供季节调节。

    先按天平均再由调用方跨天平均：省电模式一小时才归档一次，直接对行取平均
    会让采样密的那几天权重过大。
    """
    rows = query('''
        SELECT CAST(julianday(date('now', 'localtime'))
                    - julianday(date(timestamp, 'localtime')) AS INTEGER), AVG(temperature)
        FROM node_data
        WHERE node_id=? AND (is_anomaly = 0 OR is_anomaly IS NULL)
          AND temperature IS NOT NULL AND timestamp >= datetime('now', ?)
        GROUP BY 1
    ''', (node_id, f"-{int(days)} days"))
    return {int(ago): value for ago, value in rows}


def query_dry_downs(node_id, limit=40, days=120, skip_hours=4):
    """最近几次浇水之间的变干过程（旧 → 新），每段为 [(天, 湿度, 气温)]，按小时平均。

    最后一段是上次浇水至今、还没走完的那段。浇完头几个小时水还在渗，不计入。
    每段末尾补上触发下一次浇水的那个读数：它只记在浇水日志里，归档曲线停在它前面
    一两个点，缺了它就永远看不到"曾经降到触发线"。
    """
    with get_conn() as conn:
        waterings = conn.execute('''
            SELECT CAST(julianday(timestamp) * 24 AS INTEGER), soil_before FROM watering_log
            WHERE node_id=? AND timestamp >= datetime('now', ?)
              AND COALESCE(duration, 0) > 0 AND COALESCE(pulse_count, 1) > 0
            ORDER BY timestamp DESC LIMIT ?
        ''', (node_id, f"-{int(days)} days", int(limit) + 1)).fetchall()[::-1]
        if not waterings:
            return []
        marks = [hour for hour, _ in waterings]
        hours = conn.execute('''
            SELECT CAST(julianday(timestamp) * 24 AS INTEGER) AS h, AVG(soil_moisture), AVG(temperature)
            FROM node_data
            WHERE node_id=? AND (is_anomaly = 0 OR is_anomaly IS NULL)
              AND soil_moisture IS NOT NULL
              AND timestamp >= datetime(? / 24.0)
            GROUP BY h ORDER BY h
        ''', (node_id, marks[0])).fetchall()

    segments = [[] for _ in marks]
    i = 0
    for hour, value, temperature in hours:
        while i + 1 < len(marks) and hour >= marks[i + 1]:
            i += 1
        if hour >= marks[i] + skip_hours:
            segments[i].append((hour / 24.0, value, temperature))
    for segment, (hour, soil_before) in zip(segments, waterings[1:]):
        if segment and soil_before is not None:
            segment.append((hour / 24.0, soil_before, None))
    return segments


def query_recent_auto_waterings(node_id, limit=10):
    """最近几次自动浇水会话（倒序），供水泵空转判定。

    手动浇水没有 soil_after，不在其列。epoch 为 UTC 秒。
    """
    rows = query('''
        SELECT timestamp, CAST(strftime('%s', timestamp) AS INTEGER),
               (julianday('now') - julianday(timestamp)) * 24.0, soil_before, soil_after
        FROM watering_log
        WHERE node_id=? AND soil_before IS NOT NULL AND soil_after IS NOT NULL
          AND COALESCE(pulse_count, 1) >= 1
        ORDER BY id DESC LIMIT ?
    ''', (node_id, int(limit)))
    return [{"timestamp": ts, "epoch": epoch, "age_hours": age, "before": before, "after": after}
            for ts, epoch, age, before, after in rows]


def query_peak_soil(node_id, since, until=None):
    """[since, until) 之间归档过的最高土壤湿度；没有样本返回 None。时间为 UTC 字符串。"""
    rows = query('''
        SELECT MAX(soil_moisture) FROM node_data
        WHERE node_id=? AND (is_anomaly = 0 OR is_anomaly IS NULL)
          AND timestamp >= ? AND timestamp < COALESCE(?, '9999-12-31')
    ''', (node_id, since, until))
    return rows[0][0] if rows else None


# ==================== watering_safety（水泵安全联锁） ====================

def query_watering_safety(node_id):
    rows = query('''
        SELECT manual_stop, sensor_interlock, interlock_reason,
               interlock_since, recovery_count, updated_at
        FROM watering_safety WHERE node_id=?
    ''', (node_id,))
    if not rows:
        return {
            "manual_stop": False, "sensor_interlock": False,
            "interlock_reason": None, "interlock_since": None,
            "recovery_count": 0, "updated_at": None,
        }
    row = rows[0]
    return {
        "manual_stop": bool(row[0]), "sensor_interlock": bool(row[1]),
        "interlock_reason": row[2], "interlock_since": row[3],
        "recovery_count": int(row[4] or 0), "updated_at": row[5],
    }


def set_manual_watering_stop(node_id, active):
    execute('''
        INSERT INTO watering_safety (node_id, manual_stop, updated_at)
        VALUES (?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(node_id) DO UPDATE SET
            manual_stop=excluded.manual_stop,
            updated_at=CURRENT_TIMESTAMP
    ''', (node_id, int(bool(active))))
    return query_watering_safety(node_id)


def latch_soil_sensor_interlock(node_id, reason):
    execute('''
        INSERT INTO watering_safety
            (node_id, sensor_interlock, interlock_reason, interlock_since,
             recovery_count, updated_at)
        VALUES (?, 1, ?, CURRENT_TIMESTAMP, 0, CURRENT_TIMESTAMP)
        ON CONFLICT(node_id) DO UPDATE SET
            sensor_interlock=1,
            interlock_reason=excluded.interlock_reason,
            interlock_since=COALESCE(watering_safety.interlock_since, CURRENT_TIMESTAMP),
            recovery_count=0,
            updated_at=CURRENT_TIMESTAMP
    ''', (node_id, reason))
    return query_watering_safety(node_id)


def set_soil_sensor_recovery(node_id, count):
    execute('''
        INSERT INTO watering_safety
            (node_id, sensor_interlock, recovery_count, updated_at)
        VALUES (?, 1, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(node_id) DO UPDATE SET
            recovery_count=excluded.recovery_count,
            updated_at=CURRENT_TIMESTAMP
    ''', (node_id, max(0, int(count))))
    return query_watering_safety(node_id)


def clear_soil_sensor_interlock(node_id):
    execute('''
        INSERT INTO watering_safety
            (node_id, sensor_interlock, recovery_count, updated_at)
        VALUES (?, 0, 0, CURRENT_TIMESTAMP)
        ON CONFLICT(node_id) DO UPDATE SET
            sensor_interlock=0,
            interlock_reason=NULL,
            interlock_since=NULL,
            recovery_count=0,
            updated_at=CURRENT_TIMESTAMP
    ''', (node_id,))
    return query_watering_safety(node_id)


# ==================== photo_log（每日照片） ====================

def photo_exists(date_str):
    return bool(query("SELECT id FROM photo_log WHERE date = ?", (date_str,)))


def photo_needs_lit_retry(date_str):
    """当天已拍的照片是否因补光离线/失败而标记为待补拍（lit=0）。"""
    rows = query("SELECT lit FROM photo_log WHERE date = ?", (date_str,))
    return bool(rows and rows[0][0] == 0)


def insert_photo(date_str, filename, file_size, thumb_size, lit=1):
    """写入照片记录。并发重复插入时静默忽略（date 有 UNIQUE 约束）。"""
    try:
        execute(
            "INSERT INTO photo_log (date, filename, file_size, thumb_size, lit) VALUES (?, ?, ?, ?, ?)",
            (date_str, filename, file_size, thumb_size, int(bool(lit))),
        )
    except sqlite3.IntegrityError:
        pass


def upsert_photo(date_str, filename, file_size, thumb_size, lit=1):
    """写入照片记录，当天已有记录时覆盖（重新拍摄或补光补拍用）。

    timestamp 一并刷新：前端拿 `timestamp_size_thumbSize` 当版本号来失效
    缩略图缓存（timeline.js 的 getPhotoVersion），不更新它的话重拍出一张
    体积恰好相同的照片就会继续显示旧缩略图。
    """
    execute(
        """
        INSERT INTO photo_log (date, filename, file_size, thumb_size, lit) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(date) DO UPDATE SET
            filename = excluded.filename,
            file_size = excluded.file_size,
            thumb_size = excluded.thumb_size,
            lit = excluded.lit,
            timestamp = CURRENT_TIMESTAMP
        """,
        (date_str, filename, file_size, thumb_size, int(bool(lit))),
    )


def query_photos_desc():
    """照片列表，供 /api/photos 使用。"""
    return query("SELECT date, file_size, thumb_size, timestamp FROM photo_log ORDER BY date DESC")


def query_photos_asc():
    """按日期正序的 (date, filename)，供稀疏化清理遍历。"""
    return query("SELECT date, filename FROM photo_log ORDER BY date ASC")


def delete_photos(date_strs):
    """批量删除照片记录（文件本身由调用方删除）。"""
    if not date_strs:
        return
    placeholders = ','.join('?' * len(date_strs))
    execute(f"DELETE FROM photo_log WHERE date IN ({placeholders})", tuple(date_strs))


# ==================== 历史数据（/api/history） ====================

def query_watering_history(node_id, limit=30):
    return query('''
        SELECT datetime(timestamp, 'localtime'), duration, soil_before, pulse_count, soil_after
        FROM watering_log
        WHERE node_id=?
        ORDER BY timestamp DESC LIMIT ?
    ''', (node_id, limit))


def query_daily_history(node_id, limit=30):
    """返回 (逐日环境均值, 逐日浇水时长合计)。

    两条查询都先按 timestamp 收窄再分组。分组键是 date(timestamp,'localtime')
    这个表达式，索引帮不上分组的忙——没有 WHERE 上的时间条件时，
    LIMIT 只作用于分组之后，等于每次都全表扫描，且随数据积累逐年变慢。

    窗口比 limit 多取一天：最旧的那天多半只有半天数据，
    ORDER BY ... DESC LIMIT 会把它挡在结果之外。
    """
    window = f"-{int(limit) + 1} days"
    with get_conn():
        rows = query('''
            SELECT date(timestamp, 'localtime') as day, AVG(temperature), AVG(humidity), AVG(soil_moisture), AVG(pressure)
            FROM node_data
            WHERE node_id=? AND (is_anomaly = 0 OR is_anomaly IS NULL)
              AND timestamp >= datetime('now', ?)
            GROUP BY day ORDER BY day DESC LIMIT ?
        ''', (node_id, window, limit))
        water_rows = query('''
            SELECT date(timestamp, 'localtime') as day, SUM(duration)
            FROM watering_log
            WHERE node_id=? AND timestamp >= datetime('now', ?)
            GROUP BY day
        ''', (node_id, window))
    return rows, water_rows


def query_daily_temp_distribution(node_id, limit=30):
    """返回过去 limit 天内逐日温度分布 {day: {'min': ..., 'p25': ..., 'p75': ..., 'max': ...}}。

    排除离群值与 NULL。利用 ORDER BY day ASC, temperature ASC 由 SQLite 先行排序，
    按天流式分组避免一次性在内存中缓存整月全部行列表，降低 512MB 树莓派峰值堆分配。
    """
    window = f"-{int(limit) + 1} days"
    result = {}
    with get_conn() as conn:
        cur = conn.execute('''
            SELECT date(timestamp, 'localtime') as day, temperature
            FROM node_data
            WHERE node_id=? AND (is_anomaly = 0 OR is_anomaly IS NULL)
              AND temperature IS NOT NULL
              AND timestamp >= datetime('now', ?)
            ORDER BY day ASC, temperature ASC
        ''', (node_id, window))

        for day, group in groupby(cur, key=lambda r: r[0]):
            vals = [row[1] for row in group]
            n = len(vals)
            if not n:
                continue

            def _pct(q):
                if n == 1:
                    return vals[0]
                k = q * (n - 1)
                f = int(k)
                c = f + 1 if f + 1 < n else f
                return vals[f] * (c - k) + vals[c] * (k - f)

            result[day] = {
                "min": round(vals[0], 1),
                "p25": round(_pct(0.25), 1),
                "p75": round(_pct(0.75), 1),
                "max": round(vals[-1], 1),
            }
    return result



def query_24h_history(node_id):
    """返回 (24 小时内环境采样, 24 小时内浇水记录)。"""
    with get_conn():
        sensor_rows = query('''
            SELECT strftime('%H:%M', timestamp, 'localtime'), temperature, humidity, soil_moisture, pressure, strftime('%s', timestamp)
            FROM node_data
            WHERE node_id=? AND (is_anomaly = 0 OR is_anomaly IS NULL)
              AND timestamp >= datetime('now', '-24 hours')
            ORDER BY timestamp ASC
        ''', (node_id,))
        water_rows = query('''
            SELECT strftime('%H:%M', timestamp, 'localtime'), duration, soil_before, strftime('%s', timestamp)
            FROM watering_log
            WHERE node_id=? AND timestamp >= datetime('now', '-24 hours')
            ORDER BY timestamp ASC
        ''', (node_id,))
    return sensor_rows, water_rows


def query_7d_history(node_id, days=7):
    """返回 (过去 days 天按小时聚合的环境采样, 过去 days 天按小时聚合的浇水记录)。

    按 strftime('%Y-%m-%d %H:00', timestamp, 'localtime') 分组保证跨年单调递增，
    每小时返回 (hour_bucket, avg_temp, avg_hum, avg_soil, avg_pres, min_epoch)。
    """
    window = f"-{int(days)} days"
    with get_conn():
        sensor_rows = query('''
            SELECT strftime('%Y-%m-%d %H:00', timestamp, 'localtime') as hour_bucket,
                   AVG(temperature), AVG(humidity), AVG(soil_moisture), AVG(pressure),
                   MIN(strftime('%s', timestamp))
            FROM node_data
            WHERE node_id=? AND (is_anomaly = 0 OR is_anomaly IS NULL)
              AND timestamp >= datetime('now', ?)
            GROUP BY hour_bucket
            ORDER BY hour_bucket ASC
        ''', (node_id, window))
        water_rows = query('''
            SELECT strftime('%Y-%m-%d %H:00', timestamp, 'localtime') as hour_bucket,
                   SUM(duration), AVG(soil_before), MIN(strftime('%s', timestamp))
            FROM watering_log
            WHERE node_id=? AND timestamp >= datetime('now', ?)
            GROUP BY hour_bucket
            ORDER BY hour_bucket ASC
        ''', (node_id, window))
    return sensor_rows, water_rows
