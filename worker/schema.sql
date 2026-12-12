CREATE TABLE IF NOT EXISTS viewers (
  id TEXT PRIMARY KEY,          -- the token in the personal link
  name TEXT NOT NULL,
  note TEXT DEFAULT '',
  created_at INTEGER NOT NULL,
  expires_at INTEGER,           -- NULL = permanent
  revoked INTEGER DEFAULT 0,
  last_seen INTEGER, last_kind TEXT, last_channel TEXT, last_ip TEXT, last_place TEXT, last_ua TEXT
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  viewer_id TEXT NOT NULL, ts INTEGER NOT NULL,
  kind TEXT NOT NULL,           -- playlist | channel | message
  channel TEXT DEFAULT '', ip TEXT, place TEXT, ua TEXT
);
CREATE INDEX IF NOT EXISTS events_viewer_ts ON events (viewer_id, ts);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at INTEGER NOT NULL,
  target TEXT NOT NULL,         -- all | some
  headline TEXT, text TEXT, group_label TEXT,
  expires_at INTEGER, active INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS message_targets (
  message_id INTEGER NOT NULL, viewer_id TEXT NOT NULL,
  PRIMARY KEY (message_id, viewer_id)
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
