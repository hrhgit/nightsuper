# HPD grouped sample source

[NYC Open Data, Housing Maintenance Code Complaints and Problems](https://data.cityofnewyork.us/d/ygpa-z7cr), dataset `ygpa-z7cr`, published by NYC Housing Preservation and Development. The maintainer supplied the aggregate CSV locally. It contains 186 category combinations and no addresses, apartments, or case IDs.

The reported query grouped counts from 2026-06-01 onward. The original query text and date-column identifier were absent from the supplied directory. This is the SoQL query shape reconstructed from the maintainer's description.

```sql
SELECT type, major_category, minor_category, problem_code, count(*) AS n
WHERE <complaint_date_column> >= '2026-06-01T00:00:00'
GROUP BY type, major_category, minor_category, problem_code
```

| HPD type | Combinations | Problems |
|---|---:|---:|
| IMMEDIATE EMERGENCY | 24 | 19,691 |
| EMERGENCY | 83 | 218,291 |
| NON EMERGENCY | 79 | 185,717 |

SHA-256 of the supplied `combos.csv` is `0d0549f097adb404ec54454090970f694349fb08b522cd47bb149e5c67860951`.
