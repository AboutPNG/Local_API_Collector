DELETE FROM snapshots;
DELETE FROM snapshot_counts;
DELETE FROM snapshot_role_counts;
DELETE FROM client_sessions;
CREATE TEMP TABLE aps AS
WITH RECURSIVE numbers(k) AS (VALUES(0) UNION ALL SELECT k+1 FROM numbers WHERE k+1<@count),
inventory AS (
 SELECT ts,site,k,n,site||'-AP-'||printf('%02d',k+1) ap,
 NOT ((k=5 AND n<5) OR (k=10 AND n BETWEEN 29 AND 36)) up,load
 FROM polls,numbers JOIN sites ON i=k%4)
SELECT *,cast((4+load*36+(k*n)%5)*(0.6+k%5/5.0)*up AS integer) clients FROM inventory;
INSERT INTO snapshots SELECT ts,sum(clients) FROM aps GROUP BY ts;
INSERT INTO snapshot_counts SELECT ts,ap,'Staff',clients-clients/3 FROM aps WHERE clients>0
 UNION ALL SELECT ts,ap,'Guest',clients/3 FROM aps WHERE clients>2;
INSERT INTO snapshot_role_counts SELECT snapshot_ts,CASE essid WHEN 'Guest' THEN 'Visitor' ELSE 'Employee' END,essid,sum(clients)
 FROM snapshot_counts GROUP BY snapshot_ts,essid;
WITH RECURSIVE devices(id) AS (VALUES(0) UNION ALL SELECT id+1 FROM devices WHERE id+1<(SELECT max(clients) FROM snapshots))
INSERT INTO client_sessions(day,mac,first_seen,last_seen,snapshots_seen)
 SELECT date(min(snapshot_ts)),'demo-'||id,min(snapshot_ts),max(snapshot_ts),count(*) FROM devices JOIN snapshots ON id<clients GROUP BY id;
