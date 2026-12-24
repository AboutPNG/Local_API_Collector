CASE WHEN typeof(t) IN ('integer','real') OR (length(t)>0 AND t NOT GLOB '*[^0-9]*')
THEN datetime(CASE WHEN cast(t AS REAL)>1e11 THEN t/1000.0 ELSE t END,'unixepoch','localtime')
ELSE datetime(t,'localtime') END
