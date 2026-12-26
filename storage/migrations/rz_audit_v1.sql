BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS rz_events (
    config_hash TEXT, event_id TEXT, as_of_utc TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY (config_hash,event_id)
);
CREATE TABLE IF NOT EXISTS rz_decisions (
    candidate_id TEXT, stage TEXT, filter_id TEXT, config_version TEXT,
    payload TEXT NOT NULL, PRIMARY KEY(candidate_id,stage,filter_id,config_version)
);
CREATE TABLE IF NOT EXISTS rz_plans (
    plan_ref TEXT PRIMARY KEY, candidate_id TEXT NOT NULL, config_hash TEXT NOT NULL,
    synthetic_plan INTEGER NOT NULL CHECK(synthetic_plan=1),
    decision_utc TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rz_outcomes (
    plan_ref TEXT REFERENCES rz_plans(plan_ref), model_version TEXT,
    status TEXT NOT NULL, as_of_utc TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(plan_ref,model_version)
);
CREATE INDEX IF NOT EXISTS rz_unfinished ON rz_outcomes(status,as_of_utc);
CREATE TABLE IF NOT EXISTS rz_legs (
    plan_ref TEXT REFERENCES rz_plans(plan_ref), bar_open_utc TEXT, leg_no INTEGER,
    payload TEXT NOT NULL, PRIMARY KEY(plan_ref,bar_open_utc,leg_no)
);
CREATE TABLE IF NOT EXISTS rz_watermarks (
    stream_id TEXT, symbol TEXT, tf TEXT, config_hash TEXT,
    segment_id TEXT NOT NULL, as_of_utc TEXT NOT NULL,
    PRIMARY KEY(stream_id,symbol,tf,config_hash)
);
PRAGMA user_version=1;
COMMIT;
