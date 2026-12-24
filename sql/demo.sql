-- Run only in the separate .grafana/demo databases.
BEGIN IMMEDIATE;
CREATE TEMP TABLE polls AS
WITH RECURSIVE ticks(n) AS (VALUES(0) UNION ALL SELECT n+1 FROM ticks WHERE n<96),
times AS (SELECT n,datetime(strftime('%Y-%m-%d %H:%M:00','now','localtime'),printf('-%d minutes',2+n*15)) ts FROM ticks)
SELECT ts,n,max(0,1-abs(13-(strftime('%H',ts)+strftime('%M',ts)/60.0))/9) AS load FROM times;
CREATE TEMP TABLE sites(i,site);
INSERT INTO sites VALUES(0,'North'),(1,'Library'),(2,'Commons'),(3,'East');
