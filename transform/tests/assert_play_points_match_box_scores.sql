-- Play-level fantasy points must add up to the weekly box score.
--
-- For every league and every player-week, the offensive points in fct_play_points
-- (return TDs aside: the box score files them separately) summed over the week must
-- equal nflverse's weekly box score scored with the same league weights. A miss
-- means a play is crediting the wrong player or dropping one -- the case that found
-- laterals (a pitch after the catch credits the second carrier, not the receiver).
-- Returns the offending player-weeks; passes when empty.
--
-- Left out: the players of a team, for a week, in which it ran a play with two or more
-- laterals. nflverse keeps one lateral carrier per play (the last one, with the
-- chain's final run), so the middle carriers' yards exist only in the box score and
-- no play can split them: 2026 week 10, SF at DAL, last play (five laterals; Cooper
-- Beebe's -6 yards) and week 12, CHI at DET, last play (St. Brown, J. Williams, Gibbs,
-- Goff, Gibbs). The miss is nflverse's, not a play crediting the wrong player.

with weights as (

    select * from {{ ref('league_scoring') }}

),

plays as (

    select p.league, p.player_id, p.season, p.week,
           sum(p.offense_points) - sum(coalesce(p.return_td, 0)) * max(w.return_td) as pts
    from {{ ref('fct_play_points') }} p
    join weights w using (league)
    where p.season_type = 'REG'
    group by p.league, p.player_id, p.season, p.week

),

lateral_chains as (

    -- (season, week, team) that ran a play with two or more laterals
    select distinct season, week, offense_team as team_abbr
    from {{ ref('stg_nflverse__pbp') }}
    where len(play_description) - len(replace(play_description, 'Lateral to', '')) >= 2 * len('Lateral to')

),

box as (

    select
        w.league, s.player_id, s.season, s.week, s.team_abbr,
          coalesce(s.passing_yards, 0) * w.pass_yd + coalesce(s.passing_tds, 0) * w.pass_td
        + coalesce(s.rushing_yards, 0) * w.rush_yd + coalesce(s.rushing_tds, 0) * w.rush_td
        + coalesce(s.receiving_yards, 0) * w.rec_yd + coalesce(s.receptions, 0) * w.reception
        + coalesce(s.receiving_tds, 0) * w.rec_td                                   as pts
    from {{ ref('stg_nflverse__player_stats_weekly') }} s
    cross join weights w
    where s.season_type = 'REG'
      and s.season >= (select min(season) from {{ ref('stg_nflverse__pbp') }})

)

select box.league, box.player_id, box.season, box.week,
       round(box.pts, 2) as box_points, round(coalesce(plays.pts, 0), 2) as play_points
from box
left join plays using (league, player_id, season, week)
where not exists (select 1 from lateral_chains c
                  where c.season = box.season and c.week = box.week and c.team_abbr = box.team_abbr)
  and abs(coalesce(plays.pts, 0) - box.pts) >= 0.05
