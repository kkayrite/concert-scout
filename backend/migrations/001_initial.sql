-- Initial SQLite schema. The application creates the same schema through SQLAlchemy.
CREATE TABLE IF NOT EXISTS institutions (id INTEGER PRIMARY KEY, name VARCHAR(400) NOT NULL, category VARCHAR(120) NOT NULL, locality VARCHAR(160), address VARCHAR(500), website VARCHAR(1000), score INTEGER DEFAULT 0, completeness INTEGER DEFAULT 0);
