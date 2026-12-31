from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from html import escape
from pathlib import Path
from string import Template

from _posts import Post, load_posts
from build_roundup import domain_for, has_annotation

DAY = timedelta(days=1)
EST = timezone(-timedelta(hours=5), 'EST')


def source_for(url: str | None) -> str:
    domain = domain_for(url)
    return 'substack.com' if domain.endswith('.substack.com') else domain


def render_links(posts: list[Post]) -> str:
    if not posts:
        return '<p class="day-empty">No links saved.</p>'
    return '<ul>' + ''.join(
        f'<li><a href="{escape(post.permalink)}">{escape(post.title)}</a></li>' for post in posts
    ) + '</ul>'


def day_label(day: date, count: int) -> str:
    return f'{day:%B} {day.day}, {day.year} ({count} {"link" if count == 1 else "links"})'


def render_year(year: int, days: dict[date, list[Post]], *, today: date, expanded: bool) -> str:
    start = date(year, 1, 1)
    last_day = date(year, 12, 31)
    end = min(last_day, today)
    offset = (start.weekday() + 1) % 7
    weeks = ((last_day - start).days + offset) // 7 + 1
    selected = max(days, default=end)
    selected_label = day_label(selected, len(days.get(selected, ())))
    count = sum(map(len, days.values()))
    cells = ['<span></span>'] * offset
    months = []
    templates = []
    day = start
    while day <= end:
        index = (day - start).days + offset
        if day.day == 1:
            months.append(f'<span style="grid-column:{index // 7 + 1}">{day:%b}</span>')
        posts = days.get(day, [])
        level = min(len(posts), 4)
        label = day_label(day, len(posts))
        active = day == selected
        cells.append(
            f'<button type="button" data-day="{day}" data-level="{level}" aria-label="{label}" '
            f'aria-pressed="{str(active).lower()}" tabindex="{0 if active else -1}"></button>'
        )
        if posts:
            templates.append(f'<template id="links-{day}">{render_links(posts)}</template>')
        day += DAY

    return f'''
      <details class="stats-year"{' open' if expanded else ''}>
        <summary><span>{year}</span><span>{count:,} {'link' if count == 1 else 'links'}</span></summary>
        <div class="calendar-scroll">
          <div class="calendar" style="--weeks:{weeks}">
            <div class="weekdays" aria-hidden="true"><span>Mon</span><span>Wed</span><span>Fri</span></div>
            <div class="months" aria-hidden="true">{''.join(months)}</div>
            <div class="days" role="group" aria-label="Daily saves in {year}">{''.join(cells)}</div>
          </div>
        </div>
        <div class="day-detail">
          <h3>{selected_label}</h3>
          <div class="day-links">{render_links(days.get(selected, []))}</div>
        </div>
        {''.join(templates)}
      </details>'''


def render_months(counts: Counter[date], month: date) -> str:
    series = []
    for _ in range(12):
        series.append((month, counts[month]))
        month = (month - DAY).replace(day=1)
    peak = max(1, max(count for _, count in series))
    return ''.join(
        f'<li><time datetime="{month:%Y-%m}">{month:%b %Y}</time>'
        f'<span class="month-track" aria-hidden="true"><span style="width:{100 * count / peak:.2f}%"></span></span>'
        f'<span>{count:,}</span></li>'
        for month, count in reversed(series)
    )


def render_hours(counts: list[int], days: int) -> str:
    if not days:
        return '<p>No completed days yet.</p>'

    peak = max(counts)
    bars = []
    for hour, count in enumerate(counts):
        label = f'{hour % 12 or 12} {"AM" if hour < 12 else "PM"}: {count / days:.3f} links per day'
        bars.append(
            f'<li title="{label}" aria-label="{label}">'
            f'<span style="height:{100 * count / peak:.2f}%"></span></li>'
        )
    return f'''
        <div class="hourly-chart">
          <div class="hourly-scale" aria-hidden="true"><span>{peak / days:.3f}</span><span>0</span></div>
          <ol class="hourly-bars" role="list">{''.join(bars)}</ol>
          <div class="hourly-ticks" aria-hidden="true"><span>Midnight</span><span>6 AM</span><span>Noon</span><span>6 PM</span></div>
        </div>'''


def render_stats(posts: list[Post], *, today: date, base_path: str) -> str:
    domains = Counter()
    years: dict[int, dict[date, list[Post]]] = defaultdict(dict)
    notes = 0
    monthly = Counter()
    hourly = [0] * 24
    first_day = today
    month_start = today.replace(day=1)
    for post in posts:
        if domain := source_for(post.url):
            domains[domain] += 1
        notes += has_annotation(post)
        saved_at = datetime.fromtimestamp(post.epoch, EST)
        day = saved_at.date()
        if day <= today:
            years[day.year].setdefault(day, []).append(post)
            monthly[day.replace(day=1)] += 1
        if day < today:
            first_day = min(first_day, day)
            hourly[saved_at.hour] += 1

    years.setdefault(today.year, {})
    latest = max(years)
    activity = ''.join(
        render_year(year, years[year], today=today, expanded=year == latest)
        for year in sorted(years, reverse=True)
    )
    sources = ''.join(
        f'<tr><th scope="row">{escape(domain)}</th><td>{count:,}</td></tr>'
        for domain, count in sorted(domains.items(), key=lambda item: (-item[1], item[0]))[:10]
    )
    if not sources:
        sources = '<tr><td colspan="2">No sources yet.</td></tr>'

    template = Template(Path(__file__).with_name('stats.html').read_text(encoding='utf-8'))
    return template.substitute(
        home=escape(base_path + '/'), total=f'{len(posts):,}', notes=f'{notes:,}',
        this_month=f'{monthly[month_start]:,}', sources=sources, activity=activity,
        months=render_months(monthly, month_start),
        hours=render_hours(hourly, (today - first_day).days),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description='Build the readlog stats page.')
    parser.add_argument('pages_dir', type=Path)
    parser.add_argument('--base-path', default='')
    parser.add_argument('-o', '--output', type=Path, required=True)
    args = parser.parse_args()
    if not args.pages_dir.is_dir():
        parser.error(f'{args.pages_dir} is not a directory')

    posts = load_posts(args.pages_dir, site_url='', base_path=args.base_path, types={'link'})
    html = render_stats(posts, today=datetime.now(EST).date(), base_path=args.base_path)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(html, encoding='utf-8')
    print(f'Wrote stats for {len(posts):,} links to {args.output}')


if __name__ == '__main__':
    main()
