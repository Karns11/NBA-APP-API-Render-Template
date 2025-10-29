# app.py
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from nba_api.stats.static import players
from nba_api.stats.endpoints import PlayerGameLogs
from nba_api.live.nba.endpoints import boxscore
import pandas as pd
import time
import os

NBA_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.nba.com/",
    "Origin": "https://www.nba.com",
    "Accept-Language": "en-US,en;q=0.9",
}

app = FastAPI(title="NBA Player Boxscore API")

def flatten_team(team_dict: dict, opponent_dict: dict, gid: str, home_or_away: str):
    """Flatten one team's player stats from the live boxscore payload."""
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

@app.get("/player-boxscore")
def get_player_boxscore(
    player_name: str = Query(..., description="Full name of the player"),
    season: str = Query("2025-26", description="Season string, e.g. '2025-26'"),
    season_type: str = Query("Regular Season", description="Regular Season or Playoffs"),
    include_all_rows: bool = Query(False, description="If true, returns both teams' rows; otherwise only the player's rows"),
):
    # Resolve player
    matches = players.find_players_by_full_name(player_name) or []
    if not matches:
        raise HTTPException(status_code=404, detail=f"No player found for '{player_name}'")
    # If multiple matches, pick the first exact (or first best match)
    player = next((m for m in matches if m.get("full_name","").lower() == player_name.lower()), matches[0])
    player_id = str(player["id"])

    # Pull game logs for this season
    try:
        logs = PlayerGameLogs(
            season_nullable=season,
            player_id_nullable=player_id,
            season_type_nullable=season_type,
            headers=NBA_HEADERS,  # ← pass headers here
            timeout=60            # ← bump timeout
        )
        logs_df = logs.get_data_frames()[0]
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to fetch logs: {e}")

    if logs_df.empty:
        return JSONResponse(content={
            "playerId": player_id,
            "playerName": player["full_name"],
            "season": season,
            "seasonType": season_type,
            "count": 0,
            "data": []
        })

    game_ids = logs_df["GAME_ID"].astype(str).tolist()

    all_rows = []
    for gid in game_ids:
        try:
            live = boxscore.BoxScore(game_id=gid).get_dict()
            game_data = live.get("game", {})
            home_team = game_data.get("homeTeam", {})
            away_team = game_data.get("awayTeam", {})

            # Flatten both teams for this game
            all_rows.extend(flatten_team(home_team, away_team, gid, "Home"))
            all_rows.extend(flatten_team(away_team, home_team, gid, "Away"))

            # polite delay for the live endpoint
            time.sleep(0.35)
        except Exception as e:
            # live endpoint can fail for older/ended games; skip gracefully
            # (optionally: fall back to BoxScoreTraditionalV2 here)
            continue

    df = pd.DataFrame(all_rows)

    if df.empty:
        return JSONResponse(content={
            "playerId": player_id,
            "playerName": player["full_name"],
            "season": season,
            "seasonType": season_type,
            "count": 0,
            "data": []
        })

    if not include_all_rows:
        df = df[df["playerId"].astype(str) == player_id].reset_index(drop=True)

    records = df.to_dict(orient="records")

    return {
        "playerId": player_id,
        "playerName": player["full_name"],
        "season": season,
        "seasonType": season_type,
        "count": len(records),
        "data": records
    }

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8000")),
        reload=False
    )
