INSERT INTO checks SELECT json_type(body,'$.aps')='array' FROM input;
WITH fields AS (
 SELECT a.key AS id,json_group_object(lower(trim(f.key)),f.value) AS d
 FROM input,json_each(body,'$.aps') a,json_each(a.value) f GROUP BY a.key
)
INSERT OR REPLACE INTO ap_status
 SELECT ts,coalesce(d->>'name',d->>'ap name'),lower(d->>'status') LIKE 'up%',d->>'status',
 coalesce(d->>'group',d->>'ap group'),coalesce(d->>'ap type',d->>'model'),
 coalesce(d->>'ip address',d->>'ip'),coalesce(d->>'switch ip',d->>'controller ip'),
 coalesce(d->>'serial #',d->>'serial',d->>'serial number'),d->>'flags'
 FROM fields,input WHERE coalesce(d->>'name',d->>'ap name','')<>'' AND d->>'status'<>'';
INSERT INTO ap_groups SELECT ap_name,ap_group,snapshot_ts FROM ap_status,input
 WHERE snapshot_ts=ts AND ap_group IS NOT NULL ON CONFLICT(ap_name)
 DO UPDATE SET ap_group=excluded.ap_group,last_seen=excluded.last_seen
 WHERE excluded.last_seen>=ap_groups.last_seen;
INSERT INTO ingested_ap_files SELECT file,size,ts,loaded FROM input;
