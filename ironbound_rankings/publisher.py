"""Orchestrate ranking, rendering, previews, and independent Forum publishing."""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import ROOT, load_leagues
from .discord import build_message, parse_tag_ids, post_forum_ranking
from .engine import rank_league
from .forecast import attach_playoff_forecast
from .weekly_forecast import (
    attach_remaining_schedule_strength,
    attach_weekly_matchup_forecast,
)
from .http import DataSourceError, HttpClient
from .mailer import send_power_rankings_email
from .models import LeagueConfig, RankingResult
from .render import render_chart, render_playoff_chart
from .ros import fetch_ros_team_values
from .sleeper import fetch_unavailable_players
from .sleeper import fetch_league_snapshot, fetch_weekly_projections
from .sources import MarketData, fetch_market_data
from .state import load_state, save_state
from .handoff import write_editorial_handoff


EASTERN = ZoneInfo("America/New_York")


def run(
    *,
    league_selection: str,
    publish: bool,
    force: bool,
    scheduled: bool,
    scheduled_cron: str | None = None,
    email: bool = False,
) -> int:
    now = datetime.now(EASTERN)
    if publish and email:
        raise ValueError("Discord publishing and email delivery must be separate runs")

    schedule_is_valid = (
        is_tuesday_email_schedule(now, scheduled_cron)
        if email
        else is_noon_eastern_schedule(now, scheduled_cron)
    )
    if scheduled and not schedule_is_valid:
        trigger = scheduled_cron or "unknown"
        intended = "Tuesday 11:07 AM" if email else "Saturday noon"
        print(
            f"Schedule guard: trigger {trigger!r} is not this week's {intended} "
            f"Eastern schedule ({now:%A %-I:%M %p %Z}); nothing to deliver."
        )
        _, missed = _scheduled_window(
            now, scheduled_cron, 1 if email else 5, 11 if email else 12
        )
        if missed:
            print("Correct seasonal trigger missed its delivery window; manual recovery required.")
            return 1
        return 0

    configs = load_leagues()
    selected = list(configs.values()) if league_selection == "all" else [configs[league_selection]]
    client = HttpClient()
    market_cache: dict[tuple[bool, int, float, str], MarketData] = {}
    failures: list[str] = []
    completed: list[tuple[LeagueConfig, RankingResult]] = []

    for config in selected:
        try:
            print(f"\n[{config.key}] Loading Sleeper league {config.league_id}...")
            snapshot = fetch_league_snapshot(client, config)
            completed_games = max((team.games for team in snapshot.teams), default=0)
            starter_metric = "ros" if completed_games else "adp"
            cache_key = (
                snapshot.is_superflex,
                len(snapshot.teams),
                snapshot.ppr,
                starter_metric,
            )
            if cache_key not in market_cache:
                market_cache[cache_key] = fetch_market_data(
                    client,
                    is_superflex=snapshot.is_superflex,
                    num_teams=len(snapshot.teams),
                    ppr=snapshot.ppr,
                    starter_metric=starter_metric,
                )
            market_data = market_cache[cache_key]
            for warning in market_data.warnings:
                print(f"[{config.key}] Warning: {warning}")
            outcome, result = publish_league(
                client=client,
                config=config,
                market_data=market_data,
                snapshot=snapshot,
                now=now,
                publish=publish,
                force=force,
            )
            completed.append((config, result))
            print(f"[{config.key}] {outcome}")
        except Exception as exc:  # isolate one league from the other
            failures.append(config.key)
            print(f"[{config.key}] FAILED: {exc}")

    if failures:
        print(f"Completed with failures: {', '.join(failures)}")
        return 1
    if email:
        try:
            print(send_power_rankings_email(selected, generated_at=now))
        except Exception as exc:
            print(f"Email delivery FAILED: {exc}")
            return 1
        if scheduled:
            for config, result in completed:
                save_state(
                    _state_path(config),
                    result,
                    _post_key(result, now),
                    publication="email",
                )
            print("Saved the latest ranking to the shared publication history.")
    return 0


def _scheduled_window(now: datetime, cron: str | None, weekday: int, hour: int) -> tuple[bool, bool]:
    """Return (valid delivery, correct seasonal trigger outside its window)."""
    if not cron:
        return now.weekday() == weekday and now.hour == hour, False
    if now.utcoffset() is None:
        return False, False
    local = now.astimezone(EASTERN)
    intended = (local - timedelta(days=(local.weekday() - weekday) % 7)).replace(
        hour=hour, minute=7, second=0, microsecond=0
    )
    utc_hour = (hour - int(intended.utcoffset().total_seconds() // 3600)) % 24
    if cron.strip() != f"7 {utc_hour} * * {(weekday + 1) % 7}":
        return False, False
    valid = intended <= local < intended.replace(minute=0) + timedelta(days=1)
    return valid, not valid


def is_noon_eastern_schedule(now: datetime, scheduled_cron: str | None) -> bool:
    """Accept the correct Saturday trigger until Sunday noon Eastern."""
    return _scheduled_window(now, scheduled_cron, 5, 12)[0]


def is_tuesday_email_schedule(now: datetime, scheduled_cron: str | None) -> bool:
    """Accept the correct Tuesday trigger until Wednesday 11 AM Eastern."""
    return _scheduled_window(now, scheduled_cron, 1, 11)[0]


def publish_league(
    *,
    client: HttpClient,
    config: LeagueConfig,
    market_data: MarketData,
    snapshot,
    now: datetime,
    publish: bool,
    force: bool,
) -> tuple[str, RankingResult]:
    state_path = _state_path(config)
    state = load_state(state_path)
    previous_ranks = state.get("rank_by_roster_id") or {}
    generated_at = now.isoformat(timespec="seconds")
    ros_values, ros_weeks, ros_warnings = fetch_ros_team_values(
        client,
        snapshot,
        market_data.players,
    )
    for warning in ros_warnings:
        print(f"[{config.key}] Warning: {warning}")
    if not ros_values:
        print(
            f"[{config.key}] Warning: projection-based ROS coverage unavailable; "
            "using the legacy starter-ranking fallback."
        )
    result = rank_league(
        snapshot,
        market_data.players,
        market_data.books,
        previous_ranks=previous_ranks,
        generated_at=generated_at,
        ros_team_values=ros_values,
        ros_projection_weeks=ros_weeks,
        market_mode=config.market_mode,
    )
    attach_playoff_forecast(result)
    attach_remaining_schedule_strength(result)
    try:
        unavailable = fetch_unavailable_players(client)
        projections = fetch_weekly_projections(client, snapshot.season, snapshot.week)
    except DataSourceError as exc:
        projections = {}
        print(
            f"[{config.key}] Warning: weekly Sleeper projections unavailable; "
            f"matchup line/total handoff omitted: {exc}"
        )
    if projections:
        attach_weekly_matchup_forecast(
            result,
            market_data.players,
            projections,
            scoring_settings=snapshot.scoring_settings,
            unavailable_player_ids=unavailable,
        )

    post_key = _post_key(result, now)
    output_dir = ROOT / "exports" / config.key
    image_path = output_dir / "latest.png"
    playoff_image_path = output_dir / "latest-playoffs.png"
    render_chart(result, config, image_path)
    render_playoff_chart(result, config, playoff_image_path)
    _write_preview(result, config, output_dir)
    write_editorial_handoff(
        config,
        result,
        ROOT / "handoff" / f"{config.key}.json",
        power_rankings_image=image_path,
        playoff_forecast_image=playoff_image_path,
    )

    if not publish:
        return (
            (
                "Dry run complete: "
                f"{image_path.relative_to(ROOT)} and "
                f"{playoff_image_path.relative_to(ROOT)}"
            ),
            result,
        )
    last_discord_key = state.get("last_discord_published_key") or state.get(
        "last_published_key"
    )
    if last_discord_key == post_key and not force:
        return f"Already published {post_key}; skipped duplicate.", result

    webhook_url = (os.getenv(config.webhook_env) or "").strip()
    if not webhook_url:
        raise ValueError(f"GitHub secret {config.webhook_env} is not configured")
    tag_ids = parse_tag_ids(os.getenv(config.tags_env) or "")
    response = post_forum_ranking(
        client,
        webhook_url=webhook_url,
        result=result,
        config=config,
        image_path=image_path,
        playoff_image_path=playoff_image_path,
        tag_ids=tag_ids,
    )
    save_state(state_path, result, post_key, publication="discord")
    thread_id = response.get("channel_id") or response.get("id") or "created"
    return f"Published {post_key} to a new Forum thread ({thread_id}).", result


def _write_preview(result: RankingResult, config: LeagueConfig, output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    thread_name, message = build_message(result, config)
    (output_dir / "latest.txt").write_text(
        f"THREAD: {thread_name}\n\n{message}\n", encoding="utf-8"
    )
    payload = {
        "league": {
            "id": result.league.league_id,
            "name": result.league.league_name,
            "season": result.league.season,
            "week": result.league.week,
            "format": "superflex" if result.league.is_superflex else "1QB",
        },
        "generated_at": result.generated_at,
        "dynasty_sources": result.dynasty_sources,
        "lineup_sources": result.lineup_sources,
        "ros_projection_weeks": result.ros_projection_weeks,
        "has_season_results": result.has_season_results,
        "forecast_simulations": result.forecast_simulations,
        "forecast_model": result.forecast_model,
        "remaining_schedule_strength": result.remaining_schedule_strength,
        "weekly_matchup_simulations": result.weekly_matchup_simulations,
        "weekly_matchup_model": result.weekly_matchup_model,
        "weekly_matchup_forecast": result.weekly_matchup_forecast,
        "teams": [asdict(team) for team in result.teams],
    }
    (output_dir / "latest.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def _post_key(result: RankingResult, now: datetime) -> str:
    days_since_saturday = (now.weekday() - 5) % 7
    publication_saturday = (now - timedelta(days=days_since_saturday)).date()
    if result.league.week > 0:
        return (
            f"{result.league.season}-week-{result.league.week}"
            f"-sat-{publication_saturday:%Y-%m-%d}"
        )
    return f"{result.league.season}-preseason-sat-{publication_saturday:%Y-%m-%d}"


def _state_path(config: LeagueConfig) -> Path:
    return ROOT / "state" / f"{config.key}.json"
