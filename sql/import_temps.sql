INSERT INTO checks SELECT json_type(body,'$.devices')='array' FROM input;
CREATE TEMP TABLE devices AS SELECT value d,trim(value->>'device_id') id
 FROM input,json_each(body,'$.devices') WHERE trim(value->>'device_id')<>'';
INSERT INTO temp_devices
 SELECT id,coalesce(nullif(d->>'name',''),id),d->>'group',ts FROM input,devices WHERE true
 ON CONFLICT(device_id) DO UPDATE SET name=excluded.name,device_group=excluded.device_group,
 last_seen=excluded.last_seen WHERE excluded.last_seen>=temp_devices.last_seen;
CREATE TEMP TABLE readings AS
 WITH samples AS (
 SELECT devices.id AS probe,value->>'pollTime' t,
 CASE WHEN json_type(value,'$.oid0_1') IN ('integer','real') AND value->>'oid0_1' BETWEEN 40 AND 140 THEN value->>'oid0_1'
      WHEN json_type(value,'$.oid1_1') IN ('integer','real') AND value->>'oid1_1' BETWEEN 40 AND 140 THEN value->>'oid1_1' END AS temp
 FROM devices,json_each(d,'$.data') WHERE type='object' AND json_type(value,'$.pollTime') IN ('integer','real','text')
 )
 SELECT probe, @time AS moment,temp FROM samples WHERE temp IS NOT NULL AND moment IS NOT NULL;
INSERT OR REPLACE INTO temp_readings SELECT * FROM readings;
INSERT OR REPLACE INTO temp_poll_status
 SELECT ts,id,json_type(d,'$.ok')='true' AND probe IS NOT NULL,
 CASE WHEN json_type(d,'$.ok') IS NOT 'true' THEN d->>'error'
 WHEN probe IS NULL THEN 'answered, but sent no usable readings' END
 FROM devices,input LEFT JOIN (SELECT DISTINCT probe FROM readings) ON id=probe;
INSERT INTO ingested_temp_files
 SELECT file,ts,(SELECT count(*) FROM temp_poll_status WHERE collected_at=ts AND ok=1),
 (SELECT count(*) FROM temp_poll_status WHERE collected_at=ts AND ok=0),loaded FROM input;
