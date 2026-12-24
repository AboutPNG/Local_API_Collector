-- Device availability
SELECT name UPS,location Location,round(avg(is_up)*100,2) "Observed %",sum(is_up=0) "Offline polls",
sum(is_up IS NULL) Unknown,CASE WHEN avg(is_up) IS NULL THEN 'Unknown' WHEN avg(is_up)<0.999 THEN 'Below target' ELSE 'OK' END "99.9% target"
FROM ups_status WHERE snapshot_ts BETWEEN @start AND @end GROUP BY device_id ORDER BY 3;
-- Down events
WITH status AS (
 SELECT name,device_id,snapshot_ts,is_up,status_reason,
 sum(is_up IS 1) OVER(PARTITION BY device_id ORDER BY snapshot_ts) AS episode
 FROM ups_status WHERE snapshot_ts BETWEEN @start AND @end)
SELECT name UPS,snapshot_ts "First down",max_time "Last down",
 (SELECT min(n.snapshot_ts) FROM status n WHERE n.device_id=s.device_id AND n.is_up AND n.snapshot_ts>max_time) "Back up",
 reason Reason FROM (
 SELECT name,device_id,episode,min(snapshot_ts) snapshot_ts,max(snapshot_ts) max_time,status_reason reason
 FROM status WHERE is_up=0 GROUP BY device_id,episode) s ORDER BY 2 DESC;
-- Sensor history
SELECT device_id Device,descr Sensor,sensor_class Type,min(value) Low,round(avg(value),1) Average,max(value) High,
sum(value>=warn_high) "High warnings",sum(value>=limit_high) "Over limit"
FROM ups_sensors WHERE snapshot_ts BETWEEN @start AND @end GROUP BY sensor_id ORDER BY Device;
-- Availability by day
SELECT date(snapshot_ts) Day,count(DISTINCT device_id) Devices,round(avg(is_up)*100,2) "Availability %",sum(is_up=0) "Offline polls"
FROM ups_status WHERE snapshot_ts BETWEEN @start AND @end GROUP BY Day;
