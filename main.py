from fastapi import FastAPI, HTTPException, Query
from nba_api.stats.static import players
from nba_api.stats.endpoints import PlayerGameLogs, BoxScoreTraditionalV2
from nba_api.live.nba.endpoints import boxscore
import pandas as pd
from concurrent.futures import ThreadPoolExecutor, as_completed
import time, os
from nba_api.stats.library.http import NBAStatsHTTP

NBAStatsHTTP._default_headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.nba.com/",
    "Origin": "https://www.nba.com",
    "Accept-Language": "en-US,en;q=0.9",
})


app = FastAPI()

def flatten_team(team_dict, opponent_dict, gid, home_or_away):
    rows = []
    for p in team_dict.get("players", []):
        stats = p.get("statistics", {}) or {}
        rows.append({
            "gameId": gid,
            "homeOrAway": home_or_away,
            "playerTeamName": team_dict.get("teamName"),
            "playerTeamTricode": team_dict.get("teamTricode"),
            "playerTeamId": team_dict.get("teamId"),
            "opponentTeamName": opponent_dict.get("teamName"),
            "opponentTeamTricode": opponent_dict.get("teamTricode"),
            "opponentTeamId": opponent_dict.get("teamId"),
            "playerId": p.get("personId"),
            "playerName": p.get("name"),
            "position": p.get("position"),
            "starter": p.get("starter"),
            **stats,
        })
    return rows

def fetch_live_box(gid: str):
    """Return flattened home+away live rows or raise."""
    live = boxscore.BoxScore(game_id=gid).get_dict()
    game = live.get("game", {})
    home, away = game.get("homeTeam", {}), game.get("awayTeam", {})
    return flatten_team(home, away, gid, "Home") + flatten_team(away, home, gid, "Away")

def fetch_traditional_box(gid: str):
    """Fallback for completed games: per-player traditional stats."""
    b = BoxScoreTraditionalV2(game_id=gid)
    df = b.get_data_frames()[0]
    # Normalize a few fields to match live output shape roughly
    keep = [
        "GAME_ID","TEAM_ID","TEAM_ABBREVIATION","PLAYER_ID","PLAYER_NAME",
        "START_POSITION","MIN","PTS","REB","AST","STL","BLK","TOV","PF","FGM","FGA","FG3M","FG3A","FTM","FTA","OREB","DREB","PLUS_MINUS"
    ]
    df = df[keep].copy()
    df.rename(columns={
        "GAME_ID":"gameId",
        "TEAM_ID":"playerTeamId",
        "TEAM_ABBREVIATION":"playerTeamTricode",
        "PLAYER_ID":"playerId",
        "PLAYER_NAME":"playerName",
        "START_POSITION":"position"
    }, inplace=True)
    # We don't have opponent/team names here; leave empty or enrich elsewhere
    return df.to_dict(orient="records")

@app.get("/player-boxscore")
def get_player_boxscore(
    player_name: str = Query(...),
    season: str = Query("2025-26"),
    season_type: str = Query("Regular Season"),
    include_all_rows: bool = Query(False),
    last_n_games: int = Query(10, ge=1, le=40, description="Limit to the most recent N games to avoid timeouts"),
    parallelism: int = Query(4, ge=1, le=8, description="Concurrent fetches for boxscores"),
    use_live: bool = Query(True, description="Try live feed first, then fallback")
):
    # resolve player
    matches = players.find_players_by_full_name(player_name) or []
    if not matches:
        raise HTTPException(404, f"No player found for '{player_name}'")
    p = next((m for m in matches if m.get("full_name","").lower()==player_name.lower()), matches[0])
    player_id = str(p["id"])

    # logs -> game ids (most recent first)
    try:
        logs = PlayerGameLogs(season_nullable=season, player_id_nullable=player_id, season_type_nullable=season_type)
        logs_df = logs.get_data_frames()[0]
    except Exception as e:
        raise HTTPException(502, f"Failed to fetch logs: {e}")

    if logs_df.empty:
        return {"playerId": player_id, "playerName": p["full_name"], "season": season, "seasonType": season_type, "count": 0, "data": []}

    game_ids = logs_df.sort_values("GAME_DATE", ascending=False)["GAME_ID"].astype(str).head(last_n_games).tolist()

    # fetch boxscores with small parallelism
    rows = []
    def fetch_one(gid):
        # try live, fallback to traditional
        if use_live:
            try:
                return fetch_live_box(gid)
            except Exception:
                pass
        try:
            return fetch_traditional_box(gid)
        except Exception:
            return []  # skip silently

    with ThreadPoolExecutor(max_workers=parallelism) as ex:
        futures = {ex.submit(fetch_one, gid): gid for gid in game_ids}
        for fut in as_completed(futures):
            try:
                rows.extend(fut.result())
            except Exception:
                continue

    df = pd.DataFrame(rows)
    if df.empty:
        return {"playerId": player_id, "playerName": p["full_name"], "season": season, "seasonType": season_type, "count": 0, "data": []}

    # filter to the requested player unless include_all_rows
    if not include_all_rows and "playerId" in df.columns:
        df = df[df["playerId"].astype(str) == player_id]

    return {
        "playerId": player_id,
        "playerName": p["full_name"],
        "season": season,
        "seasonType": season_type,
        "count": len(df),
        "data": df.to_dict(orient="records")
    }
