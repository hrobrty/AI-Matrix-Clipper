import sqlite3
from pathlib import Path

DB_FILE = Path("/Users/hrobrty/Desktop/教学视频/video_clipper/data/analytics.db")

conn = sqlite3.connect(DB_FILE)
cursor = conn.cursor()

# Rename old table
cursor.execute("ALTER TABLE mvt_weights RENAME TO mvt_weights_old;")

# Create new table with correct composite primary key including emotion_type
cursor.execute("""
CREATE TABLE mvt_weights (
    genre TEXT NOT NULL,
    emotion_type TEXT DEFAULT 'neutral',
    feature_name TEXT NOT NULL,
    feature_value TEXT NOT NULL,
    weight REAL DEFAULT 1.0,
    PRIMARY KEY (genre, emotion_type, feature_name, feature_value)
);
""")

# Copy data over
cursor.execute("""
INSERT INTO mvt_weights (genre, emotion_type, feature_name, feature_value, weight)
SELECT genre, emotion_type, feature_name, feature_value, weight FROM mvt_weights_old;
""")

cursor.execute("DROP TABLE mvt_weights_old;")

conn.commit()
conn.close()
print("Migration complete.")
