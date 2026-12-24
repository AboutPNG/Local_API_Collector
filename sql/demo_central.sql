DELETE FROM ap_stats;
DELETE FROM radio_stats;
DELETE FROM client_health;
DELETE FROM usage_samples;
DELETE FROM onboarding_scores;
INSERT INTO ap_stats SELECT ts,ap,ap,site,'AP-515',iif(up,'ONLINE','OFFLINE'),clients,clients+11,37+k FROM aps;
INSERT INTO radio_stats(snapshot_ts,serial,radio_number,ap_name,site_name,band,channel,status,channel_util,noise_floor,clients)
 SELECT ts,ap,r,ap,site,iif(r,'5 GHz','2.4 GHz'),iif(r,36,6),iif(up,'ONLINE','OFFLINE'),
 iif(up,min(100,6+clients*1.3+(n*k)%15),NULL),-92+(k*n)%4,clients/2
 FROM aps CROSS JOIN (SELECT 0 r UNION ALL SELECT 1);
INSERT INTO client_health SELECT snapshot_ts,'(all sites)','Wireless',grade,
 CASE grade WHEN 'Good' THEN clients-clients/7-clients/35 WHEN 'Fair' THEN clients/7 ELSE clients/35 END
 FROM snapshots CROSS JOIN (SELECT 'Good' grade UNION ALL SELECT 'Fair' UNION ALL SELECT 'Poor');
INSERT INTO usage_samples SELECT snapshot_ts,clients*38000000,clients*13000000 FROM snapshots;
INSERT INTO onboarding_scores SELECT ts,column1,99-(n+length(column1))%4-3*load FROM polls
 CROSS JOIN (VALUES('overall'),('assoc'),('auth'),('dhcp'),('dns'));
