SCHEMA = """
CREATE TABLE IF NOT EXISTS teams (
    id TEXT PRIMARY KEY, goal TEXT NOT NULL, report TEXT
);
CREATE TABLE IF NOT EXISTS agents (
    team_id TEXT NOT NULL REFERENCES teams(id),
    name TEXT NOT NULL, role TEXT NOT NULL, briefing TEXT NOT NULL,
    thread_id TEXT NOT NULL UNIQUE, history TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (team_id, name)
);
CREATE TABLE IF NOT EXISTS tasks (
    team_id TEXT NOT NULL REFERENCES teams(id),
    id TEXT NOT NULL, description TEXT NOT NULL, assignee TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'in_progress', 'completed')),
    result TEXT, PRIMARY KEY (team_id, id),
    FOREIGN KEY (team_id, assignee) REFERENCES agents(team_id, name)
);
CREATE TABLE IF NOT EXISTS dependencies (
    team_id TEXT NOT NULL, task_id TEXT NOT NULL, prerequisite TEXT NOT NULL,
    PRIMARY KEY (team_id, task_id, prerequisite),
    FOREIGN KEY (team_id, task_id) REFERENCES tasks(team_id, id),
    FOREIGN KEY (team_id, prerequisite) REFERENCES tasks(team_id, id)
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY, team_id TEXT NOT NULL, sender TEXT NOT NULL,
    recipient TEXT NOT NULL, content TEXT NOT NULL, processed INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (team_id, sender) REFERENCES agents(team_id, name),
    FOREIGN KEY (team_id, recipient) REFERENCES agents(team_id, name)
);
"""
