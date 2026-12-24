DELETE FROM ups_sensors;
DELETE FROM ups_status;
INSERT INTO ups_status(snapshot_ts,device_id,name,location,is_up,status_reason,uptime_s,avail_1d,avail_7d,avail_30d)
 SELECT ts,i,site||' UPS',site,up,iif(up,NULL,'ICMP'),572400+86400*i-900*n,iif(up,100,98),99.7,99.9
 FROM (SELECT *,NOT ((i=2 AND n BETWEEN 9 AND 12) OR (i=3 AND n<=1)) up FROM sites,polls);
INSERT INTO ups_sensors(snapshot_ts,sensor_id,device_id,sensor_class,descr,value,warn_high,limit_high)
 SELECT ts,device_id*2+j,device_id,iif(j,'humidity','temperature'),'Room',
 iif(is_up,iif(j,37+2*device_id+(n%10)*0.35,20+device_id+load*4+(n%7)*0.16),NULL),
 iif(j,60,27),iif(j,70,32) FROM ups_status JOIN polls ON ts=snapshot_ts CROSS JOIN (SELECT 0 j UNION ALL SELECT 1);
