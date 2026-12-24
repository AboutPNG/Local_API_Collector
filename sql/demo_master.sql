DELETE FROM ap_status;
INSERT INTO ap_status(snapshot_ts,ap_name,is_up,status,ap_group,model)
 SELECT ts,ap,up,iif(up,'Up','Down'),site,'AP-505' FROM aps;
