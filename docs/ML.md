# Prediction models, sentiment and events (Phase 5)

What the AI layer does, how it avoids look-ahead bias, how a model gets from
training to use, and what it cannot do. Code: `backend/ai/`.

> **Model outputs are statistical estimates from historical data, not
> recommendations or promises of returns.** They are research outputs and
> strategy inputs only. Models require explicit approval/promotion; optional,
> default-off paper automation applies stricter evidence gates against an
> existing champion. Every order still passes the risk engine, and no
> model, prediction or score can change a risk limit, a halt or the kill
> switch (enforced by architecture tests, `tests/unit/test_architecture.py`).

**Effect on trading today:** none. The daily scanner attaches forecasts to its
candidates for display and monitoring, but its `objective-2` scoring gives them 0
points. Strategies, the risk engine and the order path never read them. See
[How it works § 7](HOW_IT_WORKS.md#7-where-ai-is-used-and-where-it-is-not).

Every result in this repository's tests was produced on **synthetic** data
(random walks and AR(1) series with an injected, known effect). No model has
been trained or evaluated on real market data in this repository, and nothing
here says any model would be profitable.

The browser's **Settings → Advisory model lifecycle** enables weekly paper
research and, separately, guarded automatic paper promotion. **AI analysis →
Review** exposes validation, comparison/history, human approval/promotion and
one-click expected-champion rollback. See [the user guide](USER_GUIDE.md#models-and-events)
for the exact gates. Weekly work records a partial result rather than repeatedly
creating new versions when individual suite members fail; the next weekly slot
tries fresh data again. Unknown/CSV provenance and regression targets require
human review. New controls and automation refuse live mode; legacy manual
research interfaces retain their existing semantics.

## 1. Overview

```
stored bars (available_at <= as_of)            news / earnings / SEC filings
        │                                                  │
        ▼                                                  ▼
 feature store (tech-v1, tech-sent-v1)        lexicon sentiment, provider sentiment,
        │                                      rule-based event detection
        ▼                                                  │
 labels (next-open entry) ─► purged walk-forward ◄─────────┘ (tech-sent-v1)
        │                     evaluation vs baseline
        ▼
 calibration on held-out data ─► validation gate ─► candidate (signed, stored)
                                                     │ admin approve (passed checks only)
                                                     ▼
                                                  approved ─► compare vs champion
                                                     │ admin promote (won comparison)
                                                     ▼
                                                  production ─► predict (labelled, explained)
                                                     │ admin rollback / retire
                                                     ▼
                                                  retired
```

| Module | Responsibility |
|---|---|
| `features.py` | versioned, point-in-time feature sets |
| `labels.py` | targets and labels with their label-window end times |
| `splits.py` | walk-forward folds with purge and embargo; calibration holdout |
| `estimators.py` | baselines, logistic, ridge, gradient boosting; parameter validation |
| `metrics.py` | out-of-sample metrics, calibrators (Platt, isotonic), reliability tables |
| `training.py` | datasets, walk-forward evaluation, final fit, validation gate (pure, no I/O) |
| `artifacts.py` | signed model artifacts |
| `service.py` | training jobs, model registry, comparisons, predictions (database) |
| `sentiment.py`, `events.py` | lexicon sentiment, aggregation, event rules (pure) |
| `text.py` | scoring, symbol sentiment, event detection, filings (database) |

## 2. Point-in-time features

A feature row for bar *t* is known at that bar's `available_at`. Bars are cut at
the training or prediction time (`as_of`) **before** anything is computed, so
even a faulty feature could not see data that did not exist yet.

Every feature is a pure function of a fixed window ending at *t* (at most 61
bars). No recursive smoothing (EMA, Wilder RSI) is used, so a value does not
depend on where the loaded history starts: training (full history) and
prediction (the last 61 bars) compute identical values. A test checks this.

`tech-v1` (20 features): log returns over 1/5/10/20/60 bars; realized volatility
over 10/20/60 bars and the 10/60 ratio; 14-bar RSI (simple averages); distance
from the 20- and 50-bar SMAs and their ratio; 14-bar ATR as a fraction of
price; bar range; close location in the range; overnight gap; 20-bar volume
z-score; 60-bar drawdown; share of up bars over 10. Each feature's description
is returned with every prediction.

`tech-sent-v1` adds `sent_score` (time-decayed mean news sentiment over the
look-back window, −1…1) and `sent_count` (log(1 + articles)), computed only from
articles whose `available_at` is at or before the bar's `available_at`.

## 3. Targets and labels

Every label describes what happens **after** the decision at bar *t*, trading at
the next bar's open as the backtester and paper trading do (h = horizon):

| Target | Kind | Label | Output |
|---|---|---|---|
| `direction` | classification | 1 if close[t+h] > open[t+1] | probability the price is higher h sessions after the next open |
| `volatility` | regression | log std of daily log returns over t+1..t+h (h ≥ 2) | expected daily volatility over the next h sessions, with an 80 % interval |
| `trend` | classification | 1 if the move open[t+1]→close[t+h] continues the trailing 20-bar trend | probability of continuation (vs reversal) |
| `momentum` | regression | log move open[t+1]→close[t+h] ÷ (20-bar volatility of daily log returns × √h) | expected risk-adjusted return, with an 80 % interval |

Each label stores `label_end` (the bar whose close completes it) and when that
bar became available. Rows whose label is not yet known at `as_of` are never
used for training.

## 4. Walk-forward validation with purge and embargo

Folds are defined on the sorted unique sessions (many symbols share sessions).
Each test block is a run of `test_sessions` consecutive sessions after an
expanding training window of at least `min_train_sessions`.

* **Purge**: a training row whose label window ends at or after the test
  block's start is dropped (its label overlaps the test period).
* **Embargo**: `embargo_sessions` more are dropped: a training row is kept only
  if its label ends before `test_start − embargo`.
* **Calibration holdout**: the last `holdout_fraction` of each training window
  is held out (purged the same way) for calibration; the model never sees it.

Per fold: fit on the training window minus the holdout, calibrate on the
holdout, predict the test block. The **baseline is fitted on the same window**.
All reported metrics are pooled out-of-sample predictions plus per-fold
figures. The deployable model is then fitted the same way on all rows.

## 5. Models

Baselines first — a model is only interesting if it beats them out of sample:

| Algorithm | Classification | Regression |
|---|---|---|
| `baseline` | training base rate | training mean; for volatility: trailing 20-bar volatility + mean bias (persistence, a hard baseline) |
| `logistic` / `ridge` | standardized L2 logistic regression | standardized ridge regression |
| `gbm` | `HistGradientBoostingClassifier` (shallow, conservative defaults) | `HistGradientBoostingRegressor` |

Parameters are validated (unknown keys and out-of-range values are rejected).
Training is deterministic for a given seed (`ai.seed`).

**Deviation from the original plan:** the architecture named XGBoost. The
implementation uses scikit-learn's histogram gradient boosting instead: same
model family, no extra native dependency, and one library for every algorithm,
which keeps signed artifacts loadable across a single pinned version. A PyTorch
sequence model was optional and is not implemented.

## 6. Calibration and metrics

Classifier outputs are calibrated **only on held-out data**:

* `platt` — logistic regression on the model's logit;
* `isotonic` — isotonic regression, bounded to 0.01–0.99 so no output is ever
  0 or 1;
* `auto` — isotonic with at least `isotonic_min_samples` holdout rows,
  otherwise Platt (isotonic overfits small holdouts);
* `none` — scores stay uncalibrated. They are **labelled "uncalibrated score"**
  everywhere (model, prediction, API, CLI), returned as `score` rather than
  `probability`, and such a model fails validation, so it cannot be approved.

Reported out of sample: log loss, Brier score, AUC, accuracy, expected
calibration error (ECE) and a reliability table (predicted vs observed
frequency per bin) for classifiers; MSE, MAE, Spearman rank correlation and
residual quantiles (used for 80 % prediction intervals) for regressors.
**Skill** = 1 − model loss / baseline loss on the primary metric (log loss for
classifiers, MSE for regressors), pooled and per fold.

## 7. The validation gate

A model is stored as a candidate whatever its results; it can be approved only
if **every** check passes (`ai.validation` in `config/trading.yaml`):

| Check | Passes when |
|---|---|
| `candidate_model` | the algorithm is not a baseline (baselines are references, not candidates) |
| `oos_samples` | at least `min_oos_samples` out-of-sample predictions |
| `beats_baseline` | pooled skill > `min_skill` (default 0: strictly better than the baseline) |
| `fold_consistency` | beats the baseline in ≥ `min_fold_win_rate` of folds (default 60 %) |
| `calibrated` | (classifiers) probabilities were calibrated on held-out data |
| `calibration_error` | (classifiers) out-of-sample ECE ≤ `max_calibration_error` |
| `plausibility` | (classifiers) out-of-sample AUC ≤ `max_plausible_auc` (0.75): higher is treated as **suspected leakage**, not skill |
| `real_data` | the training data is not synthetic, unless `allow_synthetic_data` (tests and demos only; `false` in the shipped config) |

## 8. Leakage tests (acceptance criteria)

* **Shuffled future** (`tests/unit/test_ai_features.py`): permuting every bar
  after *t* leaves every feature at or before *t* unchanged, for technical and
  sentiment features.
* **Timestamp shift** (`tests/unit/test_ai_features.py`): delaying a bar's
  `available_at` past the decision time hides it from the features; an article
  available one minute after a row is not in that row's sentiment features, and
  point-in-time symbol sentiment excludes articles not yet available
  (`tests/integration/test_ai_text.py`).
* **Shifted features are caught** (`tests/unit/test_ai_training.py`): features
  shifted one bar into the future produce an implausible AUC and fail the
  `plausibility` check.
* **Shuffled labels** (`tests/unit/test_ai_training.py`): with labels permuted,
  out-of-sample skill disappears (anything left would be pipeline leakage).
* **Purge/embargo** (`tests/unit/test_ai_features.py`): for several horizons
  and embargoes, no training row's label window reaches the embargo before its
  test block; the calibration holdout is later than, and purged from, the
  fitting rows.
* **Labels** (`tests/unit/test_ai_features.py`): direction labels trade at the
  next open, and changing bars outside a label's window does not change it.
* **Warm-up independence**: features computed from the full history equal those
  computed from only the last 61 bars.

## 9. Model registry

Stored in PostgreSQL (`ml_models`, `ml_model_events`, `ml_model_comparisons`);
artifacts live in the row, signed.

| Status | Meaning | Who moves it |
|---|---|---|
| `candidate` | trained and evaluated; not used by anything | training (trader) |
| `approved` | passed every validation check; reviewed by an administrator | **admin**, with reason and confirmation |
| `production` | the one model of its family (e.g. `direction-5d`) that predictions use | **admin**, with reason and confirmation |
| `retired` | no longer used | admin (retire, rollback) or a promotion that replaced it |

Rules, enforced in the service **and** by database constraints:

* only a candidate that passed validation can be approved;
* promotion needs an approved model and a **won comparison** created after the
  current champion was promoted: challenger and champion are re-evaluated on
  **identical rows and folds**, and the challenger's pooled loss must be lower
  by more than `min_challenger_improvement`. With no champion, the challenger
  must beat the baseline;
* at most one production model per family (partial unique index);
* promotion retires the champion and records it as `replaces_id`; **rollback**
  retires the production model and restores the one it replaced (a status
  change, no retraining);
* every transition is recorded in `ml_model_events` and the audit log with the
  actor and reason. Nothing is promoted, retrained or retuned automatically.

**Artifacts** are pickled scikit-learn objects. Pickle can execute code on
load, so an artifact is only deserialized after its HMAC-SHA256 signature
(keyed by `MODEL_SIGNING_KEY`) and SHA-256 verify, and it is refused if it was
written by a different scikit-learn major.minor version (retrain instead).
Without `MODEL_SIGNING_KEY` (development only) an ephemeral key is used and
models cannot be loaded after a restart; production refuses to start without
the key.

Each model stores its specification, data range and fingerprint (providers,
symbols, sessions, rows), per-fold and pooled evaluation, calibration report,
validation checks, permutation importance, library versions and warnings
(including a SYNTHETIC warning when applicable).

## 10. Predictions

`predict(symbol, name | model_id, as_of)` computes features from bars available
at `as_of` (default now) and returns:

* `probability` (calibrated classifiers), `score` (uncalibrated, labelled) or
  `value` with an 80 % interval (regressors; volatility in daily units);
* `meaning` — what the number estimates, in words;
* `stale` — whether the latest bar is older than the last completed session;
* the feature values with descriptions, and an explanation: per-feature
  contributions for linear models (coefficient × standardized value), global
  out-of-sample permutation importance for gradient boosting;
* warnings (not approved for use, synthetic data, stale) and a disclaimer.

Without `model_id` the family's production model is used; there is no fallback
to a non-production model.

## 11. Sentiment

* **Provider sentiment** where the news provider supplies it (Alpha Vantage
  per-ticker scores; Polygon labels mapped to 1/0/−1).
* **Local sentiment** (`lex-v1`): a transparent finance word list with negation
  handling. It is **not a language model**: it misses context and sarcasm
  ("cuts costs" counts as negative). Every score stores the words that produced
  it. A finance transformer (e.g. FinBERT) can replace it behind the same
  interface; none is bundled, to avoid a large model download and GPU/CPU cost.
* **Combined** = the plain average of the two where both exist.
* **Symbol sentiment** is point in time: articles available in
  `(as_of − lookback, as_of]`, weighted by exponential decay (half-life
  `ai.sentiment.half_life_hours`), plus recent scored filings and detected events.
* **Filing sentiment**: the primary document of configured forms (8-K by
  default) is downloaded (size-capped), scored, and only the score and matched
  words are stored, never the document.

## 12. Event detection (`rules-v1`)

| Source | Events | Confidence |
|---|---|---|
| news headlines | earnings report, beat, miss; guidance raised/lowered; M&A; analyst upgrade/downgrade; price target raised/lowered | 0.4–0.6 |
| earnings records | EPS surprise (beat / miss / matched) when estimate and actual are known | 1.0 |
| SEC filings | 8-K items (results 2.02, material agreement 1.01, acquisition 2.01, bankruptcy 1.03, impairment 2.06, delisting notice 3.01, auditor change 4.01, restatement 4.02, executive change 5.02); merger forms (S-4, DEFM14A, PREM14A); activist stake (SC 13D) | 0.9 |

Each event keeps when its source became available. Earnings actuals are
assumed available at 09:30 ET (before open), 16:00 (during market hours),
18:00 (after close) or 23:59 (time unknown) on the report date — conservative
estimates, flagged `available_at_estimated`. `direction` is ±1 only where the
event is unambiguous for shareholders. Headline rules are keyword matches and
will mislabel some stories; the matched text is stored with each event.
Detection is idempotent (unique per source, event type and detector version).

## 13. SEC EDGAR

See `docs/DATA_PROVIDERS.md`. Filing metadata (form, items, acceptance time,
primary document) comes from EDGAR's submissions API; `SEC_EDGAR_USER_AGENT`
(name and contact e-mail) is required by the SEC and the client is rate limited
below the SEC's 10 requests per second.

## 14. Using it

API (`/api/v1/ai`, roles in brackets):

| Endpoint | |
|---|---|
| `POST /models/train` (trader) | queue training; result is a candidate |
| `GET /models`, `/models/production`, `/models/{id}` (viewer) | registry |
| `POST /models/{id}/compare` (trader) | queue a champion/challenger comparison |
| `POST /models/{id}/approve`, `/promote`, `/retire` (admin) | body `{"reason": "...", "confirm": true}` |
| `POST /families/{name}/rollback` (admin) | same body |
| `GET /predict/{symbol}?name=direction-5d` (viewer) | production model output |
| `GET /sentiment/{symbol}`, `POST /sentiment/score` | symbol sentiment; score articles (trader) |
| `POST /events/detect` (trader), `GET /events` | event detection |
| `POST /filings/score` (trader), `GET /filings` | filing sentiment (EDGAR) |
| `POST /api/v1/ingestion/filings` (trader) | filing metadata (EDGAR) |

CLI:

```bash
trading ingest bars --start 2015-01-02            # real data from a configured provider
trading ai train direction logistic --start 2016-01-04 --end 2024-06-28 --horizon 5
trading ai model 1                                # evaluation, calibration, validation checks
trading ai approve 1 --reason "reviewed"          # asks you to type APPROVE 1
trading ai compare 1                              # vs champion (or baseline)
trading ai promote 1 --reason "beats champion"    # asks you to type PROMOTE 1
trading ai predict AAPL --name direction-5d
trading ai rollback direction-5d --reason "..."   # asks you to type ROLLBACK direction-5d
trading ingest filings --symbols AAPL,MSFT        # needs SEC_EDGAR_USER_AGENT
trading ai filings score && trading ai events detect && trading ai sentiment show AAPL
```

## 15. Limitations

* Daily-bar models of liquid US equities face very low signal-to-noise; most
  specifications should be expected to **fail** the validation gate on real
  data. That is the gate working, not a bug.
* Validation is out of sample but still historical: regime changes, survivorship
  in the chosen universe and data-provider revisions are not modelled. Passing
  validation is necessary, not sufficient — paper trading (Phase 6) comes next.
* Repeatedly training variations until one passes is data snooping; every
  trained model is kept and visible in the registry so this can be reviewed.
* Training and comparisons use every core and run one at a time per process;
  concurrent training in separate processes oversubscribes the CPU (more than
  20-fold slower in testing) unless `OMP_NUM_THREADS` splits the cores.
* Lexicon sentiment and keyword event rules are crude; treat them as filters,
  not forecasts.
* Model outputs are not yet consumed by any strategy; wiring them in as features
  or filters (still behind the risk engine) is future work.
