-- Probe coverage
SELECT d.name Probe,d.device_group "Group",count(*) Samples,round(avg(temp_f),1) "Mean °F",
round(max(temp_f),1) "High °F",round((max(temp_f)-32)*5/9,1) "High °C",
min(100,round(count(*)*30000.0/max(1,unixepoch(@end)-unixepoch(@start)),1)) "Coverage %"
FROM temp_readings r JOIN temp_devices d USING(device_id)
WHERE ts BETWEEN @start AND @end GROUP BY device_id ORDER BY 5 DESC;
-- Hot spells
WITH readings AS (
 SELECT device_id,ts,temp_f,unixepoch(ts)-unixepoch(lag(ts) OVER(PARTITION BY device_id ORDER BY ts)) gap
 FROM temp_readings WHERE ts BETWEEN @start AND @end AND temp_f>=@warn),
spells AS (
 SELECT *,sum(gap IS NULL OR gap>660) OVER(PARTITION BY device_id ORDER BY ts) spell FROM readings)
SELECT name Probe,min(ts) "First hot",max(ts) "Last hot",round(max(temp_f),1) "Peak °F",
 round((max(unixepoch(ts))-min(unixepoch(ts)))/60.,1) Minutes
FROM spells JOIN temp_devices USING(device_id) GROUP BY device_id,spell ORDER BY 4 DESC;
-- Reading gaps longer than 30 minutes
WITH samples AS (
 SELECT device_id,ts,lag(ts) OVER(PARTITION BY device_id ORDER BY ts) previous
 FROM temp_readings WHERE ts BETWEEN @start AND @end)
SELECT name Probe,previous "Last seen",ts Resumed,round((unixepoch(ts)-unixepoch(previous))/60.,1) "Gap minutes"
FROM samples JOIN temp_devices USING(device_id) WHERE unixepoch(ts)-unixepoch(previous)>1800 ORDER BY 4 DESC;
-- Probe temperature by day
SELECT date(ts) Day,count(DISTINCT device_id) Probes,min(temp_f) "Low °F",round(avg(temp_f),1) "Mean °F",
max(temp_f) "High °F",sum(temp_f>=@warn) "Hot samples" FROM temp_readings
WHERE ts BETWEEN @start AND @end GROUP BY Day;
