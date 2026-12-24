-- Daily clients and peak load
SELECT date(snapshot_ts) Day, count(*) Polls, round(avg(clients),1) Average,
       max(clients) Peak, min(clients) Minimum
FROM snapshots WHERE snapshot_ts BETWEEN @start AND @end GROUP BY Day ORDER BY Day;
-- Sessions and roaming
SELECT count(*) Sessions, count(DISTINCT mac) Devices, count(DISTINCT name) Users,
       sum((SELECT count(*) FROM session_aps a WHERE a.session_id=s.session_id)>1) Roaming,
       round(avg((unixepoch(last_seen)-unixepoch(first_seen))/60.),1) "Average minutes"
FROM client_sessions s WHERE last_seen>=@start AND first_seen<=@end;
-- Busiest access points
WITH loads AS (
 SELECT ap_name,snapshot_ts,sum(clients) clients FROM snapshot_counts
 WHERE snapshot_ts BETWEEN @start AND @end GROUP BY ap_name,snapshot_ts)
SELECT ap_name "Access point", round(avg(clients),1) "Average clients",max(clients) Peak,count(*) Polls
FROM loads GROUP BY ap_name ORDER BY 2 DESC LIMIT 50;
-- Roles and networks
SELECT * FROM role_essid_daily WHERE day BETWEEN date(@start) AND date(@end) ORDER BY day DESC,devices DESC;
