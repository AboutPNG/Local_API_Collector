-- The input relation holds one poll. The last row for a MAC wins.
CREATE TEMP TABLE clients AS
WITH rows AS (
 SELECT j.id AS ordinal,j.value AS raw FROM input,json_tree(input.body) j
 WHERE j.type='object' AND j.value ->> '@mac' IS NOT NULL AND @connected
), normalized AS (
 SELECT ordinal, upper(replace(replace(replace(replace(trim(raw ->> '@mac'),':',''),'-',''),'.',''),' ','')) AS digits,
 @columns FROM rows
), ranked AS (
 SELECT *,row_number() OVER(PARTITION BY digits ORDER BY ordinal DESC) AS r
 FROM normalized WHERE length(digits)=12 AND digits NOT GLOB '*[^A-F0-9]*'
)
SELECT substr(digits,1,2)||':'||substr(digits,3,2)||':'||substr(digits,5,2)||':'||
       substr(digits,7,2)||':'||substr(digits,9,2)||':'||substr(digits,11,2) AS mac, *
FROM ranked WHERE r=1;
UPDATE clients SET ip=NULL WHERE ip LIKE '0.0.0.0%';

-- Refuse a historical backfill rather than folding it into later sessions.
INSERT INTO checks SELECT ts >= coalesce((SELECT max(snapshot_ts) FROM snapshots),ts) FROM input;
INSERT INTO snapshots SELECT ts,(SELECT count(*) FROM clients) FROM input;
INSERT INTO snapshot_counts
 SELECT ts,coalesce(ap_name,'unknown'),coalesce(essid,'unknown'),count(*)
 FROM clients,input GROUP BY 2,3;
INSERT INTO snapshot_role_counts
 SELECT ts,coalesce(role,'unknown'),coalesce(essid,'unknown'),count(*)
 FROM clients,input GROUP BY 2,3;

CREATE TEMP TABLE visits AS
 SELECT c.*,ts,(SELECT session_id FROM client_sessions s
 WHERE s.mac=c.mac AND s.last_seen>=datetime(ts,'-@gap minutes')
 ORDER BY s.last_seen DESC, session_id DESC LIMIT 1) AS previous
 FROM clients c,input;
INSERT INTO client_sessions(session_id,day,mac,first_ap,first_seen,last_seen,snapshots_seen,@names)
 SELECT previous,date(ts),mac,ap_name,ts,ts,1,@names FROM visits WHERE true
 ON CONFLICT(session_id) DO UPDATE SET last_seen=excluded.last_seen,
 first_ap=coalesce(client_sessions.first_ap,excluded.first_ap),
 snapshots_seen=client_sessions.snapshots_seen+1, @updates;
CREATE TEMP TABLE seen AS
 SELECT s.session_id,v.role,v.essid,v.ap_name,v.ts FROM visits v
 JOIN client_sessions s ON s.mac=v.mac AND s.last_seen=v.ts;
INSERT OR IGNORE INTO session_aps SELECT session_id,ap_name FROM seen WHERE ap_name IS NOT NULL;
INSERT INTO session_assignments
 SELECT session_id,coalesce(role,'unknown'),coalesce(essid,'unknown'),ts,ts,1 FROM seen WHERE true
 ON CONFLICT(session_id,role,essid) DO UPDATE SET last_seen=excluded.last_seen,
 snapshots_seen=session_assignments.snapshots_seen+1;
INSERT INTO ingested_files SELECT file,size,ts,(SELECT count(*) FROM clients),loaded FROM input;
