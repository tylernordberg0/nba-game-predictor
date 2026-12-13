"""Daily pipeline: score past picks, retrain, predict today's games.

    python -m src.run_daily                 # normal daily run
    python -m src.run_daily --dry-run       # print picks, write nothing
    python -m src.run_daily --date 2026-02-13 --dry-run
        # replay a past date: only games before that date are used to train and
        # build features, so it shows what the model would have picked then

Steps:
  1. Load game logs (cached) and fill in results for earlier unscored picks.
  2. Retrain logistic regression on every completed game.
  3. Predict today's games from each team's last-10-game form.
     Games that have already tipped off are skipped.
  4. Append the picks to results/predictions.csv, unless today is already
     saved or yesterday's games aren't all final (then features would be stale).
"""
import argparse
import logging
from datetime import date, datetime, timedelta, timezone

import pandas as pd

from src import config
from src.data import get_schedule, load_game_logs, scoreboard_winners, team_abbreviations
from src.features import build_game_table, current_team_form
from src.model import home_win_probability, train
from src.auto_bet import run_auto_bets
from src.betting import load_bets, print_record, save_bets, settle
from src.tracking import (fill_results, fill_results_from, is_regular_season, load_predictions,
                          print_results, record, save_predictions)


def rating(conf: float) -> str:
    if conf >= 0.65:
        return "BEST BET"
    if conf >= 0.58:
        return "Good"
    if conf >= 0.52:
        return "Lean"
    return "Toss-up"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--date", type=date.fromisoformat, help="predict this date instead of today (YYYY-MM-DD)")
    parser.add_argument("--dry-run", action="store_true", help="don't write results/predictions.csv")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    real_today = config.today_eastern()
    day = args.date or real_today
    replay = day != real_today
    dry_run = args.dry_run or replay  # never write a replayed date into the live record

    print("Loading game logs...")
    logs = load_game_logs(config.seasons_through(day), real_today)
    logs = logs[logs["GAME_DATE"].dt.date < day]  # only games already played by `day`

    # 1. Score earlier picks
    preds = load_predictions()
    unscored = preds["winner"].isna().copy()
    preds = fill_results(preds, logs)
    # Games outside the regular-season logs (the NBA Cup championship) get
    # their result from that day's scoreboard instead.
    other = preds["winner"].isna() & ~is_regular_season(preds["game_id"]) & (preds["date"] < day.isoformat())
    for d in sorted(preds.loc[other, "date"].unique()):
        try:
            preds = fill_results_from(preds, scoreboard_winners(date.fromisoformat(d)))
        except Exception as e:  # a missing result here never blocks today's picks
            logging.warning("Couldn't get results for %s from the scoreboard (%s)", d, type(e).__name__)
    print_results(preds, unscored & preds["winner"].notna())
    yesterday = (day - timedelta(days=1)).isoformat()
    y = preds[preds["date"] == yesterday]
    # Only regular-season games feed team form, so only they must be final
    # before today's picks are saved.
    y_regular = y.loc[is_regular_season(y["game_id"])]
    yesterday_complete = y_regular["winner"].notna().all()
    if not yesterday_complete:
        print(f"  ({int(y_regular['winner'].isna().sum())} game(s) from {yesterday} not final yet)")
    elif y["winner"].isna().any():
        print(f"  ({int(y['winner'].isna().sum())} non-regular-season game(s) from {yesterday} without a result yet)")
    bets = settle(load_bets(), preds)  # settles and prints any bets on those games

    # 2. Train
    games = build_game_table(logs)
    model = train(games)
    print(f"Model trained on {len(games):,} games")

    # 3. Predict
    schedule = get_schedule(day)
    if not replay:
        # Only games that haven't tipped off count as predictions. Matters when
        # a scheduled run fires late (e.g. the laptop was asleep at 10am).
        started = schedule["GAME_STATUS_ID"] != 1
        if started.any():
            print(f"\nSkipping {started.sum()} game(s) that already started.")
        schedule = schedule[~started]
    new_rows = []
    if schedule.empty:
        print(f"\nNo games left to predict on {day}.")
    else:
        form = current_team_form(logs)
        abbr = team_abbreviations()
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for g in schedule.itertuples():
            p = home_win_probability(model, form, g.HOME_TEAM_ID, g.VISITOR_TEAM_ID)
            home, away = abbr.get(g.HOME_TEAM_ID, "UNK"), abbr.get(g.VISITOR_TEAM_ID, "UNK")
            new_rows.append({
                "date": day.isoformat(), "game_id": g.GAME_ID, "away": away, "home": home,
                "pick": home if p > 0.5 else away, "home_win_prob": p, "confidence": max(p, 1 - p),
                "model_version": config.MODEL_VERSION, "predicted_at": now,
                "winner": None, "correct": None,
            })
        new_rows.sort(key=lambda r: r["confidence"], reverse=True)

        print(f"\nPredictions for {day}")
        print(f"{'Matchup':<14}{'Pick':<7}{'Conf':>7}  Rating")
        for r in new_rows:
            print(f"{r['away'] + ' @ ' + r['home']:<14}{r['pick']:<7}{r['confidence']:>7.1%}  {rating(r['confidence'])}")

    # 4. Save
    already_saved = (preds["date"] == day.isoformat()).any()
    if dry_run:
        print("\n(dry run: nothing written)")
    else:
        if new_rows and already_saved:
            print("\nPredictions for today were already saved earlier; keeping the originals.")
        elif new_rows and not yesterday_complete:
            print("\nNOT saving today's picks: yesterday's results aren't all final, so team form "
                  "would be stale. Run again later.")
        elif new_rows:
            preds = pd.concat([preds, pd.DataFrame(new_rows)], ignore_index=True)
            print(f"\nSaved {len(new_rows)} predictions.")
        save_predictions(preds)  # also persists any newly filled results
        save_bets(bets)  # and any newly settled bets

    # 5. Automatic $10 bets on today's saved picks (a dry run only previews them)
    if not replay:
        saved = preds[preds["date"] == day.isoformat()]
        picks = saved if len(saved) or not dry_run else pd.DataFrame(new_rows)
        bets = run_auto_bets(picks, bets, day.isoformat(), dry_run)
        if not dry_run:
            save_bets(bets)

    c, n = record(preds)
    if n:
        print(f"\nLive record: {c}-{n - c} ({c / n:.1%}) over {preds.dropna(subset=['correct'])['date'].nunique()} days")
    print_record(bets)


if __name__ == "__main__":
    main()
