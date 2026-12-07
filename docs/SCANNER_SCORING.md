# Daily scanner scoring

Status: implementation in progress; not approved for trading or production.

The configured daily scoring path uses eight categories totaling 100 points.
Each raw fraction is clipped to [0, 1] and multiplied by its configured maximum.
Ties sort by symbol. AI forecasts and heuristic strategy confidence do not
change objective scores.

| Category | Points | Fraction |
|---|---:|---|
| Relative strength | 20 | 63-session relative return versus benchmark / 20% |
| Trend | 15 | Fraction passing: close above SMA20, SMA20 above SMA50, SMA50 above SMA200, EMA9 above EMA21, ADX14 at least 25 |
| Momentum | 15 | Mean of clipped 20-session return / 10%, clipped 5-session return / 3%, positive MACD histogram |
| Volume | 15 | (Relative volume versus previous 20 sessions - 0.5) / 1.5 |
| Setup | 15 | 0.5 + 0.5 times number of independent strategy matches / 4 |
| Risk/reward | 10 | (Cost-adjusted reward/risk - 1) / 2 |
| Regime | 5 | Configured regime exposure multiplier |
| Liquidity | 5 | Dollar volume / $100m, clipped, discounted for spread |

The unconfigured `score(candidates)` interface is retained solely for
compatibility with the original Phase 9 research score and its tests.
The daily service supplies `ScannerConfig.weights` explicitly, selecting the
objective scoring path. Historical Phase 9 scores are not comparable to the new
`objective-2` scores.

The proposed default quality threshold is 60 points and nominal reward/risk
at least 2. Costs must leave positive reward/risk. The independent risk engine
may reject a setup even if its score passes. No threshold is lowered to fill
20 rows. Cost-adjusted reward/risk is shown separately from nominal reward/risk.
