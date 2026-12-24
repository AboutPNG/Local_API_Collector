-- Device sessions
SELECT name "User",mac Device,ip IP,first_seen "First seen",last_seen "Last seen",first_ap "First AP",ap_name "Last AP",
essid Network,role Role,site_name Site,band Band,snr SNR
FROM client_sessions WHERE first_seen<=@end AND last_seen>=@start
AND instr(lower(coalesce(name,'')||' '||mac||' '||coalesce(ip,'')||' '||coalesce(essid,'')||' '||coalesce(ap_name,'')),lower(@search))>0
ORDER BY last_seen DESC;
