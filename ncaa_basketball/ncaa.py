import asyncio
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import AsyncIterator, Dict, List, Set, Tuple

import aiohttp

from ncaa_basketball.util import get_url

gamelist_url = (
    'https://sdataprod.ncaa.com/?meta=GetContests_web&extensions=%7B"persistedQuery":%7B"version":1,"sha256Hash":"4bcb5e6432fa9da365c0c19af01b1f9015cc7eb5c21e7af2dba308784a166df7"%7D%7D&queryName=GetContests_web&variables=%7B"sportCode":"MBB","division":{},"seasonYear":{},"contestDate":"{}"%7D'
)

play_by_play_url = 'https://sdataprod.ncaa.com/?meta=NCAA_GetGamecenterPbpBasketballById_web&extensions=%7B"persistedQuery":%7B"version":1,"sha256Hash":"6b1232714a3598954c5bacabc0f81570e16d6ee017c9a6b93b601a3d40dafb98"%7D%7D&variables=%7B"contestId":"{}"%7D'

foul_capture = re.compile(r".*?'s ?([^\)]+) \((.+) draws the foul\)")
player_capture = re.compile(r".*?(?:'s ?|-)(.+)")
alt_player_capture = re.compile(r".*? by (.+)")
player_sanitize = re.compile(r"(.+), (.+)")


# Get all game IDs between the two dates, inclusive.
async def get_game_list(
    session: aiohttp.ClientSession,
    division: str,
    start_date: date,
    end_date: date,
) -> Set[str]:
    games: Set[str] = set()

    delta = end_date - start_date

    # For each day between the inputs.
    for i in range(delta.days + 1):
        day = start_date + timedelta(days=i)

        # The API needs the season, even though it should be able to figure it
        # out from the date. It uses the start year of the season as the key,
        # so simply shift backward by longer than the length of the season to
        # find when it started.
        season = (day - timedelta(days=150)).strftime("%Y")

        data = json.loads(
            await get_url(
                session, gamelist_url.format(division, season, day.strftime("%m/%d/%Y"))
            )
        )

        gamelist = data.get("data", {}).get("contests", [])
        for game in gamelist:
            games.add(game["url"].removeprefix("/game/"))

    return games


# Get all game data for the given ID.
async def get_pbp_data(
    session: aiohttp.ClientSession, game_id: str
) -> AsyncIterator[List[Dict[str, str]]]:
    data = json.loads(await get_url(session, play_by_play_url.format(game_id)))
    data = data.get("data", {}).get("playbyplay", {})

    game_data = dict()
    game_data["gameID"] = game_id

    for team in data.get("teams", {}):
        if team["isHome"]:
            game_data["homeTeamID"] = team["teamId"]
            game_data["homeTeamName"] = team["nameShort"]
        else:
            game_data["visitorTeamID"] = team["teamId"]
            game_data["visitorTeamName"] = team["nameShort"]

    periods = data.get("periods", {})

    for period in periods:
        events = list()
        game_data["period"] = period["periodNumber"]
        for event in period["playbyplayStats"]:
            events.append(event | game_data)

        yield events


@dataclass
class EventPlayers:
    event: Dict[str, str]
    active_home_players: Set[str]
    active_away_players: Set[str]


def expand_pbp_data(events: List[Dict[str, str]], mirror: bool) -> List[Dict[str, str]]:
    working_list: List[EventPlayers] = list()
    active_home_players: Set[str] = set()
    active_away_players: Set[str] = set()

    previous_score = "0-0"

    for event in events:
        if event["score"]:
            previous_score = event["score"]
        else:
            event["score"] = previous_score

        if event["clock"]:
            time = event["clock"].split(":")
            event["timeSeconds"] = str(int(time[0]) * 60 + int(time[1]))

        if event["isHome"] and (text := event["homeText"]):
            event["eventType"], event["shotMade"], with_player = get_event_type(text)
            if with_player:
                event["homePlayer"], event["visitorPlayer"] = get_player_from_event(
                    text, event["homeTeamName"]
                )
        elif text := event["visitorText"]:
            event["eventType"], event["shotMade"], with_player = get_event_type(text)
            if with_player:
                event["visitorPlayer"], event["homePlayer"] = get_player_from_event(
                    text, event["visitorTeamName"]
                )

        if player := event.get("homePlayer"):
            if "Subbing out" in event["homeText"]:
                active_home_players.discard(player)
            else:
                active_home_players.add(player)

        if player := event.get("visitorPlayer"):
            if "Subbing out" in event["visitorText"]:
                active_away_players.discard(player)
            else:
                active_away_players.add(player)

        working_list.append(
            EventPlayers(
                event,
                active_home_players.copy(),
                active_away_players.copy(),
            )
        )

    for event_player in reversed(working_list):
        event = event_player.event

        if player := event.get("homePlayer"):
            if "Subbing in" in event["homeText"]:
                active_home_players.discard(player)
            else:
                active_home_players.add(player)

        if player := event.get("visitorPlayer"):
            if "Subbing in" in event["visitorText"]:
                active_away_players.discard(player)
            else:
                active_away_players.add(player)

        event_player.active_home_players.update(active_home_players)
        event_player.active_away_players.update(active_away_players)

    results = list()
    for event_player in working_list:
        event = event_player.event

        # if (
        #    len(event_player.active_home_players) != 5
        #    or len(event_player.active_away_players) != 5
        # ):
        #    print(
        #        "WARNING: record does not have exactly 10 players: {}".format(
        #            event_player
        #        )
        #    )

        ordered_home_players = sorted(event_player.active_home_players)
        ordered_away_players = sorted(event_player.active_away_players)

        for i, player in enumerate(ordered_home_players, start=1):
            event[f"homePlayer{i}"] = player
        for i, player in enumerate(ordered_away_players, start=1):
            event[f"visitorPlayer{i}"] = player

        home_player_hash = hashlib.sha256()
        for player in ordered_home_players:
            home_player_hash.update(player.encode("utf-8"))
        event["homePlayerUID"] = home_player_hash.hexdigest()

        away_player_hash = hashlib.sha256()
        for player in ordered_away_players:
            away_player_hash.update(player.encode("utf-8"))
        event["visitorPlayerUID"] = away_player_hash.hexdigest()

        event["isMirroredEvent"] = "FALSE"
        results.append(event)

        if mirror:
            mirrored_event = dict()
            for k, v in event.items():
                if k.startswith("home"):
                    key = "visitor" + k.removeprefix("home")
                    mirrored_event[key] = v
                elif k.startswith("visitor"):
                    key = "home" + k.removeprefix("visitor")
                    mirrored_event[key] = v
                else:
                    mirrored_event[k] = v

            mirrored_event["isHome"] = not mirrored_event.get("isHome")

            mirrored_event["isMirroredEvent"] = "TRUE"
            results.append(mirrored_event)

    return results


def get_event_type(event: str) -> Tuple[str, str, bool]:
    event = event.lower()
    shot_made = ""
    with_player = True

    if event.startswith("subbing"):
        event_type = "Sub"
    elif any([x in event for x in ["turnover", "steal", "possesion", "possession"]]):
        event_type = "Turnover"
    elif "rebound" in event:
        event_type = "Rebound"
    elif "block" in event:
        event_type = "Block"
    elif event.startswith("end of"):
        event_type = "End of period"
        with_player = False
    elif "free throw" in event:
        event_type = "Free throw"
        shot_made = "TRUE"
    elif "layup" in event:
        event_type = "Layup"
        shot_made = "TRUE"
    elif "2 point" in event or "two point" in event:
        event_type = "2 pointer"
        shot_made = "TRUE"
    elif "3 point" in event or "three point" in event:
        event_type = "3 pointer"
        shot_made = "TRUE"
    elif "jump" in event:
        event_type = "Jumper"
        shot_made = "TRUE"
    elif "dunk" in event:
        event_type = "Dunk"
        shot_made = "TRUE"
    elif "assist" in event:
        event_type = "Assist"
    elif "time out" in event or "timeout" in event:
        with_player = False
        if "short" in event or "30" in event:
            event_type = "Short timeout"
        elif "media" in event:
            event_type = "Media timeout"
        else:
            event_type = "Full timeout"
    elif "foul" in event:
        if "offensive" in event:
            event_type = "Offensive foul"
        elif "technical" in event:
            event_type = "Technical foul"
        else:
            event_type = "Personal foul"
    else:
        print("WARNING: Unknown event type: '{}'".format(event))
        event_type = ""

    if shot_made == "TRUE" and ("missed" in event or "misses" in event):
        shot_made = "FALSE"

    return (event_type, shot_made, with_player)


def get_player_from_event(event: str, team_name: str) -> Tuple[str, str]:
    fouled_player = ""
    remainder = event.split(sep=team_name, maxsplit=1)[-1]

    if capture := foul_capture.match(remainder):
        player = capture.group(1)
        fouled_player = capture.group(2)

    elif capture := player_capture.match(remainder):
        player = capture.group(1)

    elif capture := alt_player_capture.match(remainder):
        player = capture.group(1)

    else:
        # print("WARNING: no player match on '{}'. Team name '{}'".format(event, team_name))
        return ("", "")

    if player == team_name:
        # I found this a few times in poor data.
        # Eg: "Foul on Illinois'sIllinois"
        player = ""

    return (sanitize_name(player), sanitize_name(fouled_player))


def sanitize_name(name: str) -> str:
    name = name.strip()
    # Special case for  Viktor Rajković.
    name = name.replace("Ä\u0087", "ć")
    if not name or name == "team" or "shot clock" in name:
        return ""
    elif capture := player_sanitize.match(name):
        return "{} {}".format(capture.group(2), capture.group(1))
    else:
        return name


async def get_games_pbp(
    division: str, start_date: date, end_date: date, mirror: bool
) -> List[Dict[str, str]]:
    games_data: List[Dict[str, str]] = list()

    async def gather_game_data(game: str):
        data = get_pbp_data(session, game)
        async for period in data:
            games_data.extend(expand_pbp_data(period, mirror=mirror))

    async with aiohttp.ClientSession() as session:
        games = await get_game_list(session, division, start_date, end_date)

        # Run all game gathering tasks at the same time.
        tasks = [gather_game_data(game) for game in games]
        await asyncio.gather(*tasks)

    return games_data
