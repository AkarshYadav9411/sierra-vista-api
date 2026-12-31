CREATE TABLE IF NOT EXISTS tenants (
  tenant text PRIMARY KEY, expires timestamptz, last_ingest timestamptz
);
CREATE TABLE IF NOT EXISTS today_settings (
  tenant text PRIMARY KEY REFERENCES tenants ON DELETE CASCADE,
  today_enabled boolean NOT NULL DEFAULT true,
  boost_enabled boolean NOT NULL DEFAULT true
);
CREATE TABLE IF NOT EXISTS sessions (
  digest text PRIMARY KEY, tenant text REFERENCES tenants ON DELETE CASCADE,
  expires timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
  tenant text REFERENCES tenants ON DELETE CASCADE,
  source text, kind text, member_key text, event_time timestamptz,
  fingerprint text, payload jsonb NOT NULL,
  PRIMARY KEY (tenant,source,kind,member_key,event_time,fingerprint)
);
CREATE TABLE IF NOT EXISTS receipts (
  tenant text REFERENCES tenants ON DELETE CASCADE, digest text, report jsonb NOT NULL,
  PRIMARY KEY (tenant,digest)
);
CREATE TABLE IF NOT EXISTS golden (
  tenant text REFERENCES tenants ON DELETE CASCADE, gid text,
  record jsonb NOT NULL, manager text, gaps text[], eligible boolean,
  risk int, last_contact timestamptz, review boolean,
  PRIMARY KEY (tenant,gid)
);
CREATE INDEX IF NOT EXISTS priority_idx ON golden
 (tenant,risk DESC,last_contact ASC NULLS FIRST,gid) WHERE eligible;
CREATE INDEX IF NOT EXISTS manager_idx ON golden (tenant,manager);
CREATE TABLE IF NOT EXISTS aliases (
  tenant text, source text, member_key text, gid text NOT NULL,
  PRIMARY KEY (tenant,source,member_key),
  FOREIGN KEY (tenant,gid) REFERENCES golden ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS bookmarks (
  tenant text REFERENCES tenants ON DELETE CASCADE, reference text,
  source text NOT NULL, member_key text NOT NULL,
  PRIMARY KEY (tenant,reference)
);
