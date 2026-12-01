"""
blitzDraft — score_week.py
Scores everyone's picks for a week and saves results to the scores table.
"""

import os
from dotenv import load_dotenv
from supabase import create_client

load_dotenv()

SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_SECRET_KEY"]   # secret key = sees ALL picks, bypasses RLS

WEEK = 1   # fallback only — main() overwrites this from the settings table

supabase = create_client(SUPABASE_URL, SUPABASE_KEY)


# read the current week from the settings table (set by pull_games.py)
def get_current_week():
    result = supabase.table("settings").select("value").eq("key", "current_week").single().execute()
    return int(result.data["value"])


# fetch games and build the winners lookup.
def get_winners():
    """Returns { game_id: winning_abbr } for finished games this week."""
    result = supabase.table("games").select("id, winner, final").eq("week", WEEK).execute()

    winners = {}
    for game in result.data:
        if game["final"] and game["winner"]:
            winners[game["id"]] = game["winner"]
    return winners


# fetch everyone's picks and count wins per player.
def score_everyone(winners):
    """Returns { user_id: win_count } for all players (this week's games only)."""
    # only fetch picks for this week's finished games — avoids the 1000-row cap
    game_ids = list(winners.keys())
    if not game_ids:
        games = supabase.table("games").select("id").eq("week", WEEK).execute()
        game_ids = [g["id"] for g in games.data]

    result = supabase.table("picks").select("user_id, game_id, picked_team").in_("game_id", game_ids).execute()

    tally = {}
    for pick in result.data:
        user = pick["user_id"]
        tally.setdefault(user, 0)
        if winners.get(pick["game_id"]) == pick["picked_team"]:
            tally[user] += 1
    return tally


def get_tiebreaker_data(week):
    """Returns each player's guesses, plus the actual results to compare against."""
    # everyone's tiebreaker guesses for this week
    tb = supabase.table("tiebreakers").select("user_id, guess, most_points_team").eq("week", week).execute()
    guesses = {row["user_id"]: row for row in tb.data}

    # all finished games this week (for computing actuals)
    games = supabase.table("games").select("*").eq("week", week).eq("final", True).execute()

    return guesses, games.data


def compute_actuals(games):
    """Returns last game's total points, the top-scoring team abbr, a name->abbr map,
    and a team_points map { abbr: points scored this week }."""
    if not games:
        return None, None, {}, {}

    # name -> abbreviation map (so we can match full-name picks to abbreviations)
    name_to_abbr = {}
    for g in games:
        name_to_abbr[g["home_team"]] = g["home_abbr"]
        name_to_abbr[g["away_team"]] = g["away_abbr"]

    # last game of the week (latest kickoff) -> its total points
    last_game = max(games, key=lambda g: g["kickoff_utc"])
    last_total = None
    if last_game["home_score"] is not None and last_game["away_score"] is not None:
        last_total = last_game["home_score"] + last_game["away_score"]

    # team that scored the most points across all games this week
    # (top_team is only printed for reference; TB2 uses team_points below)
    top_team = None
    top_score = -1
    team_points = {}   # each team plays once a week, so abbr -> its points that week
    for g in games:
        for abbr, score in [(g["home_abbr"], g["home_score"]), (g["away_abbr"], g["away_score"])]:
            if score is not None:
                team_points[abbr] = score
            if score is not None and score > top_score:
                top_score = score
                top_team = abbr

    return last_total, top_team, name_to_abbr, team_points


def rank_players(tally, guesses, last_total, team_points, name_to_abbr):
    """Rank players: most wins first, break ties by closest total-points guess, then by
    whose most-points team actually scored more.
    Genuinely-tied players (identical sort_key) get the SAME rank (co-winners)."""

    def sort_key(user_id):
        wins = tally[user_id]
        g = guesses.get(user_id, {})

        # tiebreaker 1: how far off their total-points guess was (smaller = better)
        guess = g.get("guess")
        guess_diff = abs(guess - last_total) if (guess is not None and last_total is not None) else 9999

        # tiebreaker 2: how many points did their "most points" team actually score?
        # (higher = better). Convert their full-name pick to an abbreviation first.
        # No pick, or a team that didn't play, = -1 so it loses to any real score.
        picked_name = g.get("most_points_team")
        picked_abbr = name_to_abbr.get(picked_name) if picked_name else None
        picked_points = team_points.get(picked_abbr, -1) if picked_abbr else -1

        # sort: most wins, then smallest guess_diff, then most points by their picked team
        return (-wins, guess_diff, -picked_points)

    ranked = sorted(tally.keys(), key=sort_key)

    # assign ranks, giving TIED players (identical sort_key) the SAME rank
    ranks = {}
    prev_key = None
    prev_rank = 0
    for i, user_id in enumerate(ranked):
        key = sort_key(user_id)
        if key == prev_key:
            ranks[user_id] = prev_rank      # same as the player before = tie
        else:
            ranks[user_id] = i + 1          # new rank
            prev_rank = i + 1
            prev_key = key
    return ranks


# save the tally and run it.
def main():
    global WEEK
    # allow a week to be passed on the command line, else auto-detect
    import sys
    if len(sys.argv) > 1:
        WEEK = int(sys.argv[1])
    else:
        WEEK = get_current_week()

    winners = get_winners()
    tally = score_everyone(winners)

    # tiebreaker data + actuals
    guesses, finished_games = get_tiebreaker_data(WEEK)
    last_total, top_team, name_to_abbr, team_points = compute_actuals(finished_games)

    # rank everyone (wins, then tiebreakers)
    ranks = rank_players(tally, guesses, last_total, team_points, name_to_abbr)

    rows = [
        {"user_id": user_id, "week": WEEK, "wins": wins, "rank": ranks[user_id]}
        for user_id, wins in tally.items()
    ]

    if rows:
        supabase.table("scores").upsert(rows, on_conflict="user_id,week").execute()

    print(f"Scored week {WEEK} — {len(winners)} finished games")
    print(f"Last game total: {last_total}, top team: {top_team}")
    for user_id in sorted(tally, key=lambda u: ranks[u]):
        print(f"  Rank {ranks[user_id]}: {tally[user_id]} wins — {user_id}")


if __name__ == "__main__":
    main()