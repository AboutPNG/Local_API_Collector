INSERT INTO checks SELECT json_type(body,'$.devices')='array' FROM input;
CREATE TEMP TABLE devices AS SELECT value d,cast(value->>'device_id' AS INTEGER) id
 FROM input,json_each(body,'$.devices') WHERE (value->>'device_id') IS NOT NULL;
INSERT OR REPLACE INTO ups_status
 SELECT ts,devices.id,coalesce(nullif(d->>'name',''),'device '||devices.id),d->>'hostname',d->>'hardware',
 coalesce(d->>'$.location.location',d->>'location'),
 CASE cast(d->>'status' AS TEXT) WHEN '1' THEN 1 WHEN '0' THEN 0 END,
 d->>'status_reason',d->>'uptime',
 max(CASE cast(a.value->>'duration' AS INTEGER) WHEN 86400 THEN a.value->>'availability_perc' END),
 max(CASE cast(a.value->>'duration' AS INTEGER) WHEN 604800 THEN a.value->>'availability_perc' END),
 max(CASE cast(a.value->>'duration' AS INTEGER) WHEN 2592000 THEN a.value->>'availability_perc' END),
 max(CASE cast(a.value->>'duration' AS INTEGER) WHEN 31536000 THEN a.value->>'availability_perc' END)
 FROM devices,input LEFT JOIN json_each(d,'$.availability') a GROUP BY devices.id;
INSERT OR REPLACE INTO ups_sensors
 SELECT ts,value->>'sensor_id',devices.id,lower(value->>'sensor_class'),value->>'sensor_descr',
 value->>'group',value->>'sensor_current',value->>'sensor_limit',value->>'sensor_limit_low',
 value->>'sensor_limit_warn',value->>'sensor_limit_low_warn'
 FROM devices,input,json_each(d,'$.sensors') WHERE value->>'sensor_id' IS NOT NULL AND value->>'sensor_class'<>'';
INSERT INTO ingested_ups_files SELECT file,size,ts,loaded FROM input;
