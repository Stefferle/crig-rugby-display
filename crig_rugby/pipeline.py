"""Orchestration : scrape chaque compétition, avec repli sur le cache en cas d'échec."""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone

from . import cache
from .config import Competition, Config
from .dates import parse_date_label
from .models import CompetitionData, Match
from .overrides import (
    MatchOverride,
    StandingCorrections,
    apply_overrides,
    apply_standing_corrections,
    load_overrides,
    load_standing_corrections,
)
from .scraper import (
    ScrapeError,
    fetch_html,
    find_classement_url,
    parse_poule_preview,
    parse_poule_recent_results,
    parse_standings,
    parse_team_page,
)

logger = logging.getLogger(__name__)


def _apply_overrides_to_data(
    data: CompetitionData,
    overrides: list[MatchOverride],
    corrections: StandingCorrections,
) -> None:
    apply_standing_corrections(data, corrections)
    apply_overrides(data.results, data.slug, overrides)
    apply_overrides(data.calendar, data.slug, overrides)
    if data.first_match is not None:
        apply_overrides([data.first_match], data.slug, overrides)


def scrape_competition(
    competition: Competition,
    config: Config,
    overrides: list[MatchOverride],
    corrections: StandingCorrections,
) -> CompetitionData:
    try:
        resultats_html = fetch_html(competition.resultats_url, config)
        classement_url = find_classement_url(resultats_html, competition.resultats_url)

        classement_html = fetch_html(classement_url, config)
        standings, team_page_url = parse_standings(classement_html, config.team_name)

        # Selon la compétition, coeurdurugby.com représente une saison pas
        # encore commencée de deux façons différentes : tableau vide (aucune
        # ligne, ex. Fédérale 2) ou tableau prérempli avec toutes les équipes
        # à 0 partout (ex. Top 14, Juniors U18 — voir test_parse_standings_
        # prefilled_table). Dans les deux cas, personne n'a encore joué.
        season_not_started = not standings or all(row.played == "0" for row in standings)

        if season_not_started:
            # On affiche à la place les clubs engagés et le premier match,
            # tirés de la page résultats (voir docstring de `parse_poule_preview`).
            engaged_clubs, first_match = parse_poule_preview(resultats_html, config.team_name)
            data = CompetitionData(
                slug=competition.slug,
                label=competition.label,
                engaged_clubs=engaged_clubs,
                first_match=first_match,
                updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                stale=False,
                error=None,
            )
            _apply_overrides_to_data(data, overrides, corrections)
            cache.save(config.cache_dir, data)
            return data

        if team_page_url is None:
            raise ScrapeError(
                f"Équipe '{config.team_name}' introuvable dans le classement de "
                f"{competition.label}"
            )

        team_html = fetch_html(team_page_url, config)
        results, upcoming = parse_team_page(team_html)

        # Repli : une journée jouée peut apparaître sur la page de poule
        # (déjà récupérée ci-dessus) avant que la fiche équipe n'ait
        # synchronisé le score (voir docstring de `parse_poule_recent_results`).
        # Clé (domicile, extérieur) seule : la page de poule ne répète pas la
        # date sur chaque match d'une section, seul le premier l'a.
        known = {(m.home_team, m.away_team) for m in results}
        upcoming_by_key = {(m.home_team, m.away_team): m for m in upcoming}
        for extra in parse_poule_recent_results(resultats_html, config.team_name):
            key = (extra.home_team, extra.away_team)
            if key not in known:
                # La journée en cours de la page de poule ne donne ni numéro
                # de journée ni heure lisible : on les reprend du calendrier
                # de la fiche équipe, qui liste encore ce match comme à venir.
                planned = upcoming_by_key.get(key)
                if planned is not None:
                    extra.journee = extra.journee or planned.journee
                    extra.heure = extra.heure or planned.heure
                results.append(extra)
                known.add(key)
        upcoming = [m for m in upcoming if (m.home_team, m.away_team) not in known]

        # Le site liste les résultats du plus récent au plus ancien ; on les
        # trie par date croissante pour que `results[-1]` (le plus récent,
        # utilisé pour le bandeau "Dernier résultat") soit toujours correct.
        results.sort(key=lambda m: parse_date_label(m.date_label) or date.min)

        data = CompetitionData(
            slug=competition.slug,
            label=competition.label,
            standings=standings,
            results=results,
            calendar=upcoming,
            updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            stale=False,
            error=None,
        )
        _apply_overrides_to_data(data, overrides, corrections)
        cache.save(config.cache_dir, data)
        return data

    except ScrapeError as exc:
        logger.error("Échec du scraping pour %s : %s", competition.label, exc)
        previous = cache.load(config.cache_dir, competition.slug)
        if previous is not None:
            previous.stale = True
            previous.error = str(exc)
            _apply_overrides_to_data(previous, overrides, corrections)
            return previous
        return CompetitionData(
            slug=competition.slug,
            label=competition.label,
            error=str(exc),
            stale=True,
        )


def scrape_all(config: Config) -> list[CompetitionData]:
    overrides = load_overrides(config.overrides_path)
    corrections = load_standing_corrections(config.overrides_path)
    return [
        scrape_competition(comp, config, overrides, corrections) for comp in config.competitions
    ]


def load_all_from_cache(config: Config) -> list[CompetitionData | None]:
    """Comme `scrape_all`, mais sans requête réseau : relit le dernier
    snapshot en cache pour chaque catégorie (utilisé par `generate`).
    Les corrections de `overrides.yaml` sont réappliquées à chaque appel,
    donc un changement y prend effet même sans relancer `scrape`."""
    overrides = load_overrides(config.overrides_path)
    corrections = load_standing_corrections(config.overrides_path)
    result: list[CompetitionData | None] = []
    for comp in config.competitions:
        data = cache.load(config.cache_dir, comp.slug)
        if data is not None:
            _apply_overrides_to_data(data, overrides, corrections)
        result.append(data)
    return result


AgendaEntry = tuple[list[Match], str | None, bool]  # (matchs, updated_at, stale)


def scrape_agenda_matches(
    competition: Competition, config: Config, overrides: list[MatchOverride]
) -> AgendaEntry:
    """Calendrier complet de l'équipe, lu directement sur sa fiche
    (`equipe_url`), indépendamment de l'état du classement de sa poule.
    Alimente uniquement la page agenda multi-catégories — n'affecte pas les
    pages catégorie, qui gardent leur propre logique pré-saison/saison."""
    try:
        html = fetch_html(competition.equipe_url, config)
        _, calendar = parse_team_page(html)
        apply_overrides(calendar, competition.slug, overrides)
        updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        cache.save_agenda_matches(config.cache_dir, competition.slug, calendar, updated_at)
        return calendar, updated_at, False
    except ScrapeError as exc:
        logger.error("Échec du scraping agenda pour %s : %s", competition.label, exc)
        previous = cache.load_agenda_matches(config.cache_dir, competition.slug)
        if previous is not None:
            matches, updated_at = previous
            apply_overrides(matches, competition.slug, overrides)
            return matches, updated_at, True
        return [], None, True


def scrape_all_agenda(config: Config) -> dict[str, AgendaEntry]:
    overrides = load_overrides(config.overrides_path)
    return {comp.slug: scrape_agenda_matches(comp, config, overrides) for comp in config.competitions}


def load_all_agenda_from_cache(config: Config) -> dict[str, AgendaEntry]:
    """Comme `scrape_all_agenda`, mais sans requête réseau (voir
    `load_all_from_cache`)."""
    overrides = load_overrides(config.overrides_path)
    result: dict[str, AgendaEntry] = {}
    for comp in config.competitions:
        cached = cache.load_agenda_matches(config.cache_dir, comp.slug)
        if cached is None:
            result[comp.slug] = ([], None, False)
        else:
            matches, updated_at = cached
            apply_overrides(matches, comp.slug, overrides)
            result[comp.slug] = (matches, updated_at, False)
    return result
