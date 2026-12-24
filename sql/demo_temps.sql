DELETE FROM temp_poll_status;
DELETE FROM temp_readings;
DELETE FROM temp_devices;
CREATE TEMP TABLE probes AS
 SELECT ts,n,i,j,site,site||'-'||(j+1) id,load,NOT (i=3 AND j=1 AND n<4) ok FROM sites,polls,(SELECT 0 j UNION ALL SELECT 1);
INSERT INTO temp_devices SELECT id,site||' IDF '||(j+1),site,ts FROM probes WHERE n=0;
INSERT INTO temp_poll_status SELECT ts,id,ok,iif(ok,NULL,'Timeout') FROM probes;
INSERT INTO temp_readings SELECT id,datetime(ts,printf('-%d minutes',column1)),67+2*i+3*j+load*4+abs(6-n%12)*0.36+iif(i=1 AND j=1,max(0,16-n*1.25),0) FROM probes CROSS JOIN (VALUES(0),(5),(10)) WHERE ok;
