INSERT INTO checks SELECT json_type(body)='object' FROM input;
INSERT OR REPLACE INTO ap_stats
 SELECT ts,value->>'serialNumber',value->>'deviceName',value->>'siteName',value->>'model',
 value->>'status',value->>'clientCount',@pct(cpuUtilization),@pct(memoryUtilization)
 FROM input,json_each(body,'$.aps') WHERE value->>'serialNumber'<>'';
INSERT OR REPLACE INTO radio_stats
 SELECT ts,value->>'serialNumber',value->>'radioNumber',a.ap_name,a.site_name,
 value->>'band',value->>'channel',value->>'bandwidth',value->>'status',
 @pct(channelUtilization),@pct(txUtilization),@pct(rxUtilization),@pct(nonWifiInterference),
 cast(value->>'noiseFloor' AS REAL),@pct(retries),@pct(drops),@pct(channelQuality),value->>'clientCount'
 FROM input,json_each(body,'$.radios') LEFT JOIN ap_stats a ON a.snapshot_ts=ts AND a.serial=value->>'serialNumber'
 WHERE value->>'serialNumber'<>'' AND value->>'radioNumber' IS NOT NULL;
WITH sites AS (
 SELECT '(all sites)' site,body->'tenant_client_health' metrics FROM input
 UNION ALL SELECT value->>'siteName',value FROM input,json_each(body,'$.sites_client_health')
)
INSERT OR REPLACE INTO client_health
 SELECT ts,site,c.value->>'name',upper(substr(g.value->>'name',1,1))||lower(substr(g.value->>'name',2)),
 cast(g.value->>'value' AS INTEGER) FROM sites,input,json_each(metrics,'$.clientTypes') c,
 json_each(c.value,'$.health.groups') g
 WHERE site<>'' AND c.value->>'name'<>'' AND g.value->>'name'<>'' AND g.value->>'value' IS NOT NULL;
WITH scores AS (
 SELECT 'overall' stage,body->>'$.onboarding.overallScore' score FROM input
 UNION ALL SELECT value->>'stage',value->>'score' FROM input,json_each(body,'$.onboarding.items')
)
INSERT OR REPLACE INTO onboarding_scores SELECT ts,stage,cast(score AS REAL) FROM scores,input
 WHERE stage<>'' AND cast(score AS REAL)>=0;
WITH samples AS (
 SELECT value->>'ts' t,value->'data' vals,coalesce(body->'$.usage.keys','["txUsage","rxUsage"]') labels
 FROM input,json_each(body,'$.usage.samples')
), traffic AS (
 SELECT @time moment,json_extract(vals,'$['||(SELECT key FROM json_each(labels) WHERE value='txUsage')||']') tx,
 json_extract(vals,'$['||(SELECT key FROM json_each(labels) WHERE value='rxUsage')||']') rx FROM samples
)
INSERT OR REPLACE INTO usage_samples SELECT * FROM traffic WHERE moment IS NOT NULL AND (tx IS NOT NULL OR rx IS NOT NULL);
WITH clients AS (
 SELECT upper(replace(replace(replace(value->>'macAddress',':',''),'-',''),'.','')) m,value v
 FROM input,json_each(body,'$.top_clients')
)
INSERT OR REPLACE INTO top_clients
 SELECT ts,substr(m,1,2)||':'||substr(m,3,2)||':'||substr(m,5,2)||':'||substr(m,7,2)||':'||substr(m,9,2)||':'||substr(m,11),
 v->>'clientName',v->>'siteName',v->>'usage' FROM clients,input WHERE length(m)=12 AND m NOT GLOB '*[^A-F0-9]*';
INSERT INTO ingested_metric_files SELECT file,size,ts,loaded FROM input;
