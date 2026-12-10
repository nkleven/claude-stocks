const DOCS = "https://github.com/nkleven/claude-stocks/blob/main/docs";

/** First-run orientation: what setup asks for, how keys are kept, what happens after Start. */
export function SetupWelcome({ fresh }: { fresh: boolean }) {
  return <details className="panel setup-welcome" open={fresh}>
    <summary><strong>How setup and paper trading work</strong> <span className="muted small">(about 10 minutes)</span></summary>
    <div className="stack">
      <p>This app is a paper-trading autopilot. You connect a free Alpaca <strong>paper</strong> account, choose
        risk limits and strategies, then press <strong>Start autopilot</strong>. A background worker trades
        on paper during market hours. Every order must pass a risk engine first. No real money is used.</p>

      <h3>What to have ready</h3>
      <ul>
        <li><strong>Required: Alpaca paper API keys</strong> (key ID and secret). Create a free account, switch to
          <em> Paper Trading</em> and generate keys on the{" "}
          <a href="https://app.alpaca.markets/paper/dashboard/overview" target="_blank" rel="noreferrer">paper dashboard</a>.
          The same keys also provide free price history (IEX feed).</li>
        <li>Optional: an authenticator app for two-factor sign-in.</li>
        <li>Optional data keys:{" "}
          <a href="https://finnhub.io/register" target="_blank" rel="noreferrer">Finnhub</a> (earnings dates and news),{" "}
          <a href="https://polygon.io/dashboard/signup" target="_blank" rel="noreferrer">Polygon</a> (company information),{" "}
          <a href="https://www.alphavantage.co/support/#api-key" target="_blank" rel="noreferrer">Alpha Vantage</a> (economic data).
          You can add these later in Connections.</li>
        <li>Optional alerts: SMTP mail settings, or a Slack, Discord, ntfy, Pushover or generic webhook URL.</li>
      </ul>

      <h3>How your keys are stored</h3>
      <p>Keys are sent once over this connection and encrypted on this host with its credential encryption key
        before they are saved. They are never kept in your browser and never shown again. Only an administrator
        can replace or remove them, in <strong>Connections</strong>. If the host has no persistent encryption key,
        setup says so and will not accept keys. The host owner then runs <code>python3 scripts/init_env.py</code>.</p>

      <h3>After you press Start</h3>
      <ol>
        <li><strong>Within a minute:</strong> the worker checks the paper account. If the latest session&apos;s price
          history is missing (for example on a new install or a weekend), it downloads that now. Before the next
          open, it also runs the daily scan.</li>
        <li><strong>Before the open:</strong> the session&apos;s watchlist is frozen from the configured stocks plus the
          scanner&apos;s top picks.</li>
        <li><strong>09:45 to 15:45 New York time, every 15 minutes:</strong> a trading cycle. Strategies look for
          setups, the risk engine approves or rejects each one, and approved entries go to Alpaca paper with
          protective stops.</li>
        <li><strong>17:00 / 17:30:</strong> price history refresh, market regime, the scan for tomorrow and the daily
          report.</li>
      </ol>
      <p>Home shows a first-session checklist until the first trading cycle completes. A day with no trades is
        normal: an entry needs both a signal and risk approval.</p>

      <h3>Where AI fits</h3>
      <p>Stock picks are rule-based. The daily scanner scores trend, momentum, relative strength, volume,
        reward/risk, regime and liquidity, and strategies decide entries and exits. Machine-learning forecasts
        are shown next to picks once an administrator has promoted a validated model. They add no points to
        the score and never place orders or change risk limits. A new installation has no such model.{" "}
        <a href={`${DOCS}/HOW_IT_WORKS.md`} target="_blank" rel="noreferrer">Read how it works</a>.</p>
    </div>
  </details>;
}
