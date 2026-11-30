from __future__ import annotations

import argparse
import json
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

from .client import ResultaterClient
from .exporter import export_json
from .paths import DEFAULT_CACHE_DIR, DEFAULT_CONFIG_PATH, DEFAULT_EXPORT_DIR
from .scraper import GENDERS, LeagueFilters, VolleyballScraper
from .storage import Repository
from .wrangling import frame_filter


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Refresh current-season volleyball results.")
    parser.add_argument("--export-dir", type=Path, default=DEFAULT_EXPORT_DIR, help="JSON export directory.")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR, help="Raw HTML cache directory.")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Path to config file.")
    parser.add_argument("--district", action="append", default=None, help="District to scrape; may be repeated.")
    parser.add_argument("--throttle", type=float, default=0.25, help="Seconds to pause after live requests.")
    parser.add_argument("--refresh-cache", action="store_true", help="Fetch fresh HTML instead of reusing cached pages.")
    args = parser.parse_args(argv)

    client = ResultaterClient(
        cache_dir=args.cache_dir,
        throttle_seconds=args.throttle,
        refresh_cache=args.refresh_cache,
    )
    scraper = VolleyballScraper(client)
    with open(args.config) as f:
        config = json.load(f)

    # Find current season
    season_overview = scraper._get_season_overview()
    current_season = season_overview.set_index('value')['year']['0']
    

    # Load data from leagues JSON
    index_path = args.export_dir / "leagues.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))

    leagues = pd.json_normalize(index['leagues'])
    pools = pd.json_normalize(index['pools'])
    current_pools = pools.loc[
        pools['league_id'].isin(
            leagues.loc[leagues['season'].eq(str(current_season)), 'id']
        )
    ]

    print(f"{pd.Timestamp.now(): %Y-%m-%d %H:%M:%S}: Loading current-season JSON")
    json_matches = []
    for pool_id in current_pools['id']:
        pool_path = args.export_dir / f"{pool_id}.json"
        with open(pool_path, encoding="utf-8") as file:
            pool_data = json.load(file)
        json_matches.extend(pool_data.get("matches", []))

    match_rename = {
        "kamp_id": "match_id",
        "starts_at": "match_time",
        "result_home_sets": "home_sets",
        "result_away_sets": "away_sets",
        "result_note": "note",
    }
    matches_from_json = pd.DataFrame(json_matches).rename(columns=match_rename)
    match_columns = [
        "pool_id", "match_id", "match_number", "match_time", "home_team", "away_team",
        "venue", "court", "address", "referee1", "referee2", "home_sets", "away_sets",
        "home_points", "away_points", "home_balls1", "away_balls1", "home_balls2",
        "away_balls2", "home_balls3", "away_balls3", "home_balls4", "away_balls4",
        "home_balls5", "away_balls5", "note",
    ]
    for column in match_columns:
        if column not in matches_from_json:
            matches_from_json[column] = pd.NA
    matches_from_json = matches_from_json[match_columns]
    matches_from_json["pool_id"] = matches_from_json["pool_id"].astype(int)
    matches_from_json["match_id"] = matches_from_json["match_id"].astype(int)
    matches_from_json["match_time"] = pd.to_datetime(matches_from_json["match_time"])
    numeric_columns = [column for column in match_columns if column.endswith(("_sets", "_points", "_balls1", "_balls2", "_balls3", "_balls4", "_balls5"))]
    matches_from_json[numeric_columns] = matches_from_json[numeric_columns].astype("Int64")
    matches_from_json["note"] = matches_from_json["note"].replace('', pd.NA)
    matches_from_json.sort_values(by='match_id', ignore_index=True, inplace=True)

    now = pd.Timestamp.now(tz='CET').tz_localize(None)
    recent_matches = matches_from_json.loc[
        matches_from_json['match_time'].ge(now - pd.DateOffset(days=1)) &
        matches_from_json['match_time'].le(now)
    ]
    if recent_matches.empty:
        print(f"{pd.Timestamp.now(): %Y-%m-%d %H:%M:%S}: Nor recent matches found. Exiting")
        return 0


    district_options = scraper.get_filter_options(LeagueFilters.District)
    if set(args.district).difference(district_options["text"]):
        print("One or more districts not found.")
        return 2

    print(f"{pd.Timestamp.now(): %Y-%m-%d %H:%M:%S}: Getting leagues")
    league_list = [
        scraper.get_league_ids(district, gender, current_season, "Senior")
        for district, gender in product(args.district, GENDERS)
    ]
    leagues = pd.concat(league_list).reset_index(drop=True)
    leagues_filtered = frame_filter(leagues, config["league_filter"])

    print(f"{pd.Timestamp.now(): %Y-%m-%d %H:%M:%S}: Getting pools")
    pool_list = [scraper.get_pool_ids(league_id) for league_id in leagues_filtered["league_id"]]
    pools = pd.concat(pool_list).reset_index(drop=True)

    print(f"{pd.Timestamp.now(): %Y-%m-%d %H:%M:%S}: Getting rankings and schedules")
    rankings = pd.concat(
        [scraper.scrape_pool_ranking(pool_id) for pool_id in pools["pool_id"]],
        ignore_index=True,
    )
    schedules = pd.concat(
        [scraper.scrape_pool_schedule(pool_id) for pool_id in recent_matches["pool_id"].drop_duplicates()],
        ignore_index=True,
    )

    # now = pd.Timestamp.now(tz="Europe/Copenhagen").tz_localize(None)
    # cutoff = now - pd.Timedelta(days=1)
    # recent_schedules = schedules.loc[
    #     schedules["match_time"].notna()
    #     & schedules["match_time"].ge(cutoff)
    #     & schedules["match_time"].le(now)
    # ]
    # print(
    #     f"{len(schedules)} matches found; fetching details for "
    #     f"{len(recent_schedules)} matches from the last two days."
    # )
    detail_frames = [
        scraper.scrape_match_details(match_id)
        for match_id in recent_matches["match_id"]
    ]
    match_details = pd.concat(detail_frames, ignore_index=True) if detail_frames else pd.DataFrame()

    matches = schedules.merge(match_details, on='match_id', how='inner')
    matches.loc[matches['venue'].notna(), 'address'] = matches.loc[matches['venue'].notna()].apply(
        func=lambda x: x['address'].removeprefix(x['venue']).lstrip(), axis=1
    )

    matches_updated = pd.concat(
        [
            matches_from_json,
            matches,
        ]
    ).drop_duplicates(subset=['match_id'], keep='last').sort_values(by='match_id', ignore_index=True)

    if matches_from_json.equals(matches_updated):
        print(f"{pd.Timestamp.now(): %Y-%m-%d %H:%M:%S}: No updates found. Exiting")
        return 0

    # cols = ['match_id', 'match_time', 'home_team', 'away_team', 'home_sets', 'away_sets']
    # cols = matches_from_json.columns
    # df1 = matches_from_json.loc[matches_from_json['match_id'].isin(matches['match_id'])][cols].reset_index(drop=True)
    # df2 = matches.sort_values('match_id')[cols].reset_index(drop=True)
    # df1.equals(df2)

    with TemporaryDirectory(prefix="volleyball-live-") as temporary_directory:
        repo = Repository(Path(temporary_directory) / "volleyball.sqlite")
        try:
            repo.upsert_leagues(leagues_filtered)
            repo.upsert_pools(pools)
            repo.upsert_rankings(rankings)
            repo.upsert_matches(matches_from_json)
            repo.commit()
        finally:
            repo.close()

        print(f"{pd.Timestamp.now(): %Y-%m-%d %H:%M:%S}: Exporting JSON")
        export_json(Path(temporary_directory) / "volleyball.sqlite", args.export_dir, args.config)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
