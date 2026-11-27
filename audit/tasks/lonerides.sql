-- Do top jockeys win more when they travel to a meeting for just one ride?
-- A "ride" is a runner that was not scratched. Duplicate uploads of the same
-- meeting are collapsed by date + track + race number + horse.

-- @names
-- Check how each jockey's name is spelt in the data.
select h.jockey, count(*) as rides
from horses h
where h.jockey ~* '(lloyd|donald|clark|rawiller|lane|shinn|williams|holder|pike|jmac)'
group by 1 having count(*) >= 20 order by 2 desc limit 100;

-- @summary
with rides as (
  select distinct on (m.date, lower(coalesce(m.track, m.meeting_name)), rc.race_number, lower(h.horse_name))
         m.date, lower(coalesce(m.track, m.meeting_name)) as venue, rc.race_number,
         case
           when h.jockey ~* 'zac lloyd' then 'Zac Lloyd'
           when h.jockey ~* '^(james|j\.?)( b\.?)? ?mc ?donald$' then 'James McDonald'
           when h.jockey ~* 'tim clark' then 'Tim Clark'
           when h.jockey ~* '^(nash|n\.?) ?rawiller$' then 'Nash Rawiller'
           when h.jockey ~* 'damian lane|damien lane' then 'Damian Lane'
           when h.jockey ~* 'shinn' then 'Blake Shinn'
           when h.jockey ~* 'craig williams' then 'Craig Williams'
           when h.jockey ~* '^(jason|j\.?) ?holder$' then 'Jason Holder'
           when h.jockey ~* '^(william|w\.?) ?pike$' then 'William Pike'
         end as jockey,
         res.finish_position as fp, res.sp, res.bsp,
         coalesce(rc.results_incomplete, false) as incomplete
  from horses h join races rc on rc.id = h.race_id join meetings m on m.id = rc.meeting_id
  left join results res on res.horse_id = h.id
  where not coalesce(h.is_scratched, false) and coalesce(res.finish_position, -1) <> 0
  order by m.date, lower(coalesce(m.track, m.meeting_name)), rc.race_number, lower(h.horse_name), h.id),
j as (select * from rides where jockey is not null),
day as (select jockey, date, venue, count(*) as rides_that_day from j group by 1, 2, 3),
s as (
  select j.*, d.rides_that_day, case when d.rides_that_day = 1 then 'a one ride' else 'b two or more' end as grp
  from j join day d using (jockey, date, venue)
  where j.fp > 0 and not j.incomplete)
select coalesce(jockey, 'ALL NINE') as jockey, grp, count(*) as rides,
       sum((fp = 1)::int) as wins,
       round(100.0 * avg((fp = 1)::int), 1) as win_pct,
       round(100.0 * avg((fp <= 3)::int), 1) as place_pct,
       count(sp) filter (where sp > 1) as rides_with_sp,
       round(100.0 * avg(case when sp > 1 then case when fp = 1 then sp - 1 else -1 end end)::numeric, 1) as roi_sp_pct,
       count(bsp) filter (where bsp > 1) as rides_with_bsp,
       round(100.0 * avg(case when bsp > 1 then case when fp = 1 then (bsp - 1) * 0.92 else -1 end end)::numeric, 1) as roi_bsp_pct,
       round(percentile_cont(0.5) within group (order by sp)::numeric, 2) as median_sp,
       round(100.0 * avg(case when sp > 1 then 1.0 / sp end)::numeric, 1) as market_win_pct,
       min(date) as first_day, max(date) as last_day
from s group by grouping sets ((jockey, grp), (grp)) order by jockey nulls first, grp;

-- @one_ride_by_price
-- One-ride trips only, all nine jockeys, split by starting price.
with rides as (
  select distinct on (m.date, lower(coalesce(m.track, m.meeting_name)), rc.race_number, lower(h.horse_name))
         m.date, lower(coalesce(m.track, m.meeting_name)) as venue,
         case
           when h.jockey ~* 'zac lloyd' then 'Zac Lloyd'
           when h.jockey ~* '^(james|j\.?)( b\.?)? ?mc ?donald$' then 'James McDonald'
           when h.jockey ~* 'tim clark' then 'Tim Clark'
           when h.jockey ~* '^(nash|n\.?) ?rawiller$' then 'Nash Rawiller'
           when h.jockey ~* 'damian lane|damien lane' then 'Damian Lane'
           when h.jockey ~* 'shinn' then 'Blake Shinn'
           when h.jockey ~* 'craig williams' then 'Craig Williams'
           when h.jockey ~* '^(jason|j\.?) ?holder$' then 'Jason Holder'
           when h.jockey ~* '^(william|w\.?) ?pike$' then 'William Pike'
         end as jockey,
         res.finish_position as fp, res.sp, res.bsp,
         coalesce(rc.results_incomplete, false) as incomplete
  from horses h join races rc on rc.id = h.race_id join meetings m on m.id = rc.meeting_id
  left join results res on res.horse_id = h.id
  where not coalesce(h.is_scratched, false) and coalesce(res.finish_position, -1) <> 0
  order by m.date, lower(coalesce(m.track, m.meeting_name)), rc.race_number, lower(h.horse_name), h.id),
j as (select * from rides where jockey is not null),
day as (select jockey, date, venue, count(*) as n from j group by 1, 2, 3)
select case when sp < 3 then 'a under $3' when sp < 6 then 'b $3-$6' when sp < 12 then 'c $6-$12' else 'd $12+' end as sp_band,
       case when d.n = 1 then 'one ride' else 'two or more' end as grp,
       count(*) as rides, sum((fp = 1)::int) as wins,
       round(100.0 * avg((fp = 1)::int), 1) as win_pct,
       round(100.0 * avg(case when fp = 1 then sp - 1 else -1 end)::numeric, 1) as roi_sp_pct,
       round(100.0 * avg(case when bsp > 1 then case when fp = 1 then (bsp - 1) * 0.92 else -1 end end)::numeric, 1) as roi_bsp_pct
from j join day d using (jockey, date, venue)
where j.fp > 0 and not j.incomplete and j.sp > 1
group by 1, 2 order by 1, 2;

-- @one_ride_list
-- Every one-ride trip, newest first.
with rides as (
  select distinct on (m.date, lower(coalesce(m.track, m.meeting_name)), rc.race_number, lower(h.horse_name))
         m.date, coalesce(m.track, m.meeting_name) as venue, rc.race_number, h.horse_name, h.trainer,
         case
           when h.jockey ~* 'zac lloyd' then 'Zac Lloyd'
           when h.jockey ~* '^(james|j\.?)( b\.?)? ?mc ?donald$' then 'James McDonald'
           when h.jockey ~* 'tim clark' then 'Tim Clark'
           when h.jockey ~* '^(nash|n\.?) ?rawiller$' then 'Nash Rawiller'
           when h.jockey ~* 'damian lane|damien lane' then 'Damian Lane'
           when h.jockey ~* 'shinn' then 'Blake Shinn'
           when h.jockey ~* 'craig williams' then 'Craig Williams'
           when h.jockey ~* '^(jason|j\.?) ?holder$' then 'Jason Holder'
           when h.jockey ~* '^(william|w\.?) ?pike$' then 'William Pike'
         end as jockey,
         res.finish_position as fp, res.sp, res.bsp
  from horses h join races rc on rc.id = h.race_id join meetings m on m.id = rc.meeting_id
  left join results res on res.horse_id = h.id
  where not coalesce(h.is_scratched, false) and coalesce(res.finish_position, -1) <> 0
  order by m.date, lower(coalesce(m.track, m.meeting_name)), rc.race_number, lower(h.horse_name), h.id),
j as (select * from rides where jockey is not null),
day as (select jockey, date, lower(venue) as v, count(*) as n from j group by 1, 2, 3)
select j.date, j.jockey, j.venue, j.race_number, j.horse_name, j.trainer, j.fp, j.sp, j.bsp
from j join day d on d.jockey = j.jockey and d.date = j.date and d.v = lower(j.venue)
where d.n = 1 order by j.date desc;
