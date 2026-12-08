export const GLOSSARY = {
  "r-multiple": ["R multiple", "Price gain or loss divided by the original entry-to-stop distance. 1R means one original unit of risk, before costs and price gaps. It is not a guaranteed maximum loss."],
  atr: ["ATR", "Average true range: a recent average of daily price movement, including gaps. It helps set volatility-aware stops; it does not predict direction."],
  drawdown: ["Drawdown", "The fall from a previous equity peak. A 5% drawdown means an account worth $100 at its peak is now worth $95."],
  regime: ["Market regime", "A summary of market conditions from price trend, breadth and related scores. Its human-set policy may block entries or reduce exposure; it cannot relax risk limits."],
  expectancy: ["Expectancy", "Average profit or loss per closed trade after modeled costs. Small samples are uncertain, and a positive average does not promise future profit."],
  "profit-factor": ["Profit factor", "Total winning-trade gains divided by total losing-trade losses, after modeled costs. Without losses the ratio is unknown, not infinite evidence of success."],
  "win-rate": ["Win rate", "The fraction of priced closed trades with a profit. Always read it with the sample size and the size of wins and losses."],
  "open-risk": ["Open risk", "Estimated loss from current prices to working stops, plus pending entries. Unknown protection counts conservatively; gaps, costs and failed execution can make losses larger."],
  exposure: ["Exposure", "The dollar amount of invested positions. Gross exposure adds the absolute value of all positions; it is different from loss-to-stop risk."],
  calibration: ["Calibration", "Whether predictions labeled, for example, 60% actually occur about 60% of the time on unseen data. It is not a guarantee for one prediction."],
  brier: ["Brier score", "The average squared error of probability predictions on unseen outcomes. Lower is better; compare only matching evaluation periods and targets."],
  "protective-stop": ["Protective stop", "A broker order intended to exit if a price crosses a threshold. A recorded plan alone is not a confirmed working stop, and gaps can fill worse than its level."],
  "trailing-stop": ["Trailing stop", "A level raised as a trade moves favorably. Here the additional trailing rule is checked on completed daily closes; it does not replace the original broker stop."],
  "paper-validation": ["Paper validation", "A minimum program of time, trades, after-cost performance, controls and stable operation. Meeting criteria does not mean profitable and never enables live trading."],
} as const;
export type TradingTerm = keyof typeof GLOSSARY;
