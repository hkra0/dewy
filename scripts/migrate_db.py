import sqlite3
import os
import sys

# 让脚本能直接 python scripts/migrate_db.py 运行
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.paths import DB_FILE  # noqa: E402  (core.paths 无副作用，不会初始化硬件)

def migrate_database(db_path):
    if not os.path.exists(db_path):
        print(f"Error: Database file '{db_path}' not found.")
        sys.exit(1)

    print(f"Connecting to database: {db_path}")
    conn = sqlite3.connect(db_path)
    try:
        cursor = conn.cursor()

        # Create new unified node_data table
        print("Creating new table 'node_data'...")
        cursor.execute('''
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

        # Check if node_id exists in watering_log, if not, add it
        cursor.execute("PRAGMA table_info(watering_log)")
        columns = [col[1] for col in cursor.fetchall()]
        if columns and 'node_id' not in columns:
            print("Adding 'node_id' column to 'watering_log'...")
            cursor.execute("ALTER TABLE watering_log ADD COLUMN node_id TEXT DEFAULT 'main'")

        # Migrate env_log to node_data as node 'main'
        print("Migrating 'env_log' -> 'node_data' (node_id = 'main')...")
        migrated_env = False
        try:
            cursor.execute('''
                INSERT INTO node_data (timestamp, node_id, temperature, humidity, soil_moisture, voltage, current, is_anomaly)
                SELECT timestamp, 'main', temperature, humidity, soil_moisture, voltage, current, is_anomaly FROM env_log
            ''')
            migrated_env = True
            print(f"  Inserted {cursor.rowcount} rows for node 'main'.")
        except sqlite3.OperationalError as e:
            print(f"  Skipping env_log migration: {e}")

        # Migrate esp32_env_log to node_data as node 'sub1'
        print("Migrating 'esp32_env_log' -> 'node_data' (node_id = 'sub1')...")
        migrated_esp = False
        try:
            cursor.execute('''
                INSERT INTO node_data (timestamp, node_id, temperature, humidity, pressure)
                SELECT timestamp, 'sub1', temperature, humidity, pressure FROM esp32_env_log
            ''')
            migrated_esp = True
            print(f"  Inserted {cursor.rowcount} rows for node 'sub1'.")
        except sqlite3.OperationalError as e:
            print(f"  Skipping esp32_env_log migration: {e}")

        # Rename each migrated table independently so one missing table never leaves the other unrenamed
        for migrated, old_name, backup_name in (
            (migrated_env, "env_log", "env_log_backup"),
            (migrated_esp, "esp32_env_log", "esp32_env_log_backup"),
        ):
            if not migrated:
                continue
            try:
                cursor.execute(f"ALTER TABLE {old_name} RENAME TO {backup_name}")
                print(f"  Renamed {old_name} -> {backup_name}")
            except sqlite3.OperationalError as e:
                print(f"  Note ({old_name}): {e}")

        conn.commit()
        print("\n✅ Migration completed successfully!")
        print("The historical data is now ready for the new node-based architecture.")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

if __name__ == "__main__":
    db_file = sys.argv[1] if len(sys.argv) > 1 else DB_FILE
    print(f"Using DB file: {db_file}")
    print("You can pass a custom DB path as an argument: python scripts/migrate_db.py <path_to_db>")
    print("-" * 50)
    
    migrate_database(db_file)
