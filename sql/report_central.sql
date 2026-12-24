-- Radio performance
SELECT site_name Site,ap_name "Access point",band Band,round(avg(channel_util),1) "Average %",
max(channel_util) "Peak %",sum(channel_util>=80) "Busy polls",round(avg(noise_floor),1) "Noise dBm"
FROM radio_stats WHERE snapshot_ts BETWEEN @start AND @end
GROUP BY serial,radio_number ORDER BY 5 DESC LIMIT 100;
-- Account traffic by day
SELECT date(sample_ts) Day,sum(tx_bytes) "Transmitted bytes",sum(rx_bytes) "Received bytes"
FROM usage_samples WHERE sample_ts BETWEEN @start AND @end GROUP BY Day;
-- Top client sample by site
SELECT coalesce(site_name,'Unassigned') Site,count(DISTINCT mac) Devices,sum(usage_bytes) "Sampled bytes"
FROM top_clients WHERE snapshot_ts BETWEEN @start AND @end GROUP BY Site ORDER BY 3 DESC;
