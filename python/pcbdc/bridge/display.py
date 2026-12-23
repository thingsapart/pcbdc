# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The bridge's terminal monitor: what `serve`, `watch` and `wait` print while jobs run.

Finished jobs leave a permanent summary in ordinary scrollback; queued and running jobs are shown as compact
blocks at the bottom that are redrawn in place. On a terminal the blocks get framing, colour and spinners;
redirected output, `TERM=dumb` and `NO_COLOR` fall back to plain appended lines, so saved logs never contain
terminal control sequences. When the blocks no longer fit the screen the monitor switches to appended updates
without hiding any job.

    monitor = Monitor()
    monitor.start(job_id, job, directory)                 # one line in scrollback with the full job id
    monitor.progress(job_id, 'running', levels, describe)  # replaces the job's live block
    monitor.finish(job_id, 'finished', '3m10s', 0, summary)

The names a reader needs: `Monitor`, `job_title`, `clipped`.

Parts:
1. job titles and text cleaning
2. the Monitor: live blocks, spinner animation, phase timing, completion summaries
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import time
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, ClassVar, TextIO

if TYPE_CHECKING:
    from pathlib import Path


# ---- Part 1: job titles and text cleaning ---------------------------------------------------------------------


def _seeds(values):
    """'1 2 3 4 6' -> 's1-4,6'."""
    try:
        nums = sorted({int(v) for v in values})
    except ValueError:
        return 's' + ','.join(values)
    runs, start = [], None
    for i, v in enumerate(nums):
        if start is None:
            start = v
        if i + 1 == len(nums) or nums[i + 1] != v + 1:
            runs.append(str(start) if start == v else '%d-%d' % (start, v))
            start = None
    return 's' + ','.join(runs)


def job_title(job: Mapping[str, Any]) -> str:
    """Readable job title: the script without its folder, then what it works on, taken from the arguments:
    boards (--boards/--board), seeds (--seeds) and the output folder (--output), e.g.
    'source_to_board · core_v5 s1-4 → runs/v5-route-core-g'. An explicit label wins for the name."""
    target = job.get('target') or 'job'
    args, flags, key = list(job.get('args') or []), {}, None
    if target == 'pcbdc' and args:
        target = 'pcbdc ' + args[0]
    name = job.get('label') or re.sub(r'\.py$', '', target.split('/')[-1])
    for a in args:
        if a.startswith('--'):
            key, value = (a[2:].split('=', 1) + [None])[:2]
            flags[key] = [] if value is None else [value]
        elif key is not None:
            flags[key].append(a)
    boards = flags.get('boards') or flags.get('board') or []
    parts = [' '.join(boards)] if boards else []
    if flags.get('seeds'):
        parts.append(_seeds(flags['seeds']))
    title = name + (' · ' + ' '.join(parts) if parts else '')
    if flags.get('output'):
        title += ' → ' + flags['output'][0]
    elif target in ('unittest',) and args:
        title += ' ' + ' '.join(args[:3])
    return title


def clean(value: object) -> str:
    # Job labels and log tails may contain ANSI sequences or control characters.
    text = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', str(value))
    return ' '.join(''.join(c for c in text if c.isprintable() or c.isspace()).split())


def clipped(text: str, width: int) -> str:
    """Fit one physical terminal row, including wide/combining Unicode."""
    result, used = [], 0
    for char in text:
        cells = 0 if unicodedata.combining(char) else 2 if unicodedata.east_asian_width(char) in ('W', 'F') else 1
        if used + cells > width:
            while result and used > width - 3:
                last = result.pop()
                used -= (
                    0 if unicodedata.combining(last) else 2 if unicodedata.east_asian_width(last) in ('W', 'F') else 1
                )
            return ''.join(result) + '.' * min(3, width)
        result.append(char)
        used += cells
    return ''.join(result)


# ---- Part 2: the Monitor ---------------------------------------------------------------------------------------


class Monitor:
    """Ordinary scrollback above compact, replaceable blocks for unfinished jobs."""

    COLORS: ClassVar[dict[str, str]] = {
        'finished': '32',
        'queued': '94',
        'claimed': '94',
        'running': '33',
        'building': '33',
        'waiting-build': '33',
        'waiting-children': '38;5;208',
        'detached': '33',
        'cancelled': '31',
        'failed': '31',
        'build-failed': '31',
        'rejected': '31',
        'skipped': '31',
        'abandoned': '31',
        'mixed': '33',
    }
    SPINNING: ClassVar[tuple[str, ...]] = ('running', 'building', 'waiting-build', 'detached')
    FRAME_SECONDS: ClassVar[float] = 0.2

    def __init__(self, stream: TextIO | None = None, interval: float = 60) -> None:
        self.stream = stream if stream is not None else sys.stdout
        self.live = self.stream.isatty() and os.environ.get('TERM', 'dumb') not in ('dumb', 'unknown')
        self.color = self.live and 'NO_COLOR' not in os.environ
        self.unicode = self.live
        try:
            '╭─│╰✓⠹◷✗'.encode(self.stream.encoding or 'utf-8')
        except (UnicodeError, LookupError):
            self.unicode = False
        self.top, self.side, self.bottom = ('╭─', '│ ', '╰─') if self.unicode else ('+-', '| ', '+-')
        self.interval = interval
        self.rows, self.jobs, self.paths, self.last, self.tags = {}, {}, {}, {}, {}
        self.phases, self.phase_current = {}, {}
        self.drawn, self.size = 0, None
        self.append_only = False
        self.batch_depth = 0
        self.frame = 0

    def tag(self, job_id: str) -> str:
        if job_id not in self.tags:
            self.tags[job_id] = len(self.tags) + 1
        return '#%d' % self.tags[job_id]

    def text(self, value: object) -> str:
        text = clean(value)
        if self.unicode:
            return text.replace(' | ', ' · ')
        # Keep the output usable on a terminal whose encoding lacks these characters.
        encoding = self.stream.encoding or 'utf-8'
        return text.encode(encoding, errors='replace').decode(encoding)

    def status(self, state: str) -> str:
        if state == 'waiting-children':
            return 'Awaiting Children'
        symbol = (
            '✓'
            if state == 'finished'
            else '◷'
            if state in ('queued', 'claimed', 'waiting-children')
            else self.spinner()
            if state in self.SPINNING
            else '◐'
            if state == 'mixed'
            else '✗'
        )
        prefix = symbol + ' ' if self.unicode or (self.live and state in self.SPINNING) else ''
        return prefix + state.replace('-', ' ').title()

    def spinner(self) -> str:
        frames = '⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏' if self.unicode else '|/-\\'
        return frames[self.frame % len(frames)]

    def animate(self) -> None:
        """Update only spinner cells; leave progress, scrollback and polling alone."""
        if not self.live or self.append_only or not self.drawn or self.batch_depth:
            return
        if self.size != shutil.get_terminal_size((100, 24)):
            self.clear()
            self.draw()
            return
        self.frame += 1
        updates = []
        for index, (state, _, _) in enumerate(self.rows.values()):
            if state not in self.SPINNING:
                continue
            # The cursor rests immediately below the live blocks. Each header's
            # status is right-aligned, so its spinner occupies a known cell.
            up = self.drawn - 4 * index
            column = self.size.columns - len(self.status(state))
            glyph = self.spinner()
            if self.color:
                glyph = '\x1b[%sm%s\x1b[0m' % (self.COLORS[state], glyph)
            updates.append('\x1b[%dA\x1b[%dG%s\x1b[%dB\r' % (up, column, glyph, up))
        if updates:
            self.stream.write(''.join(updates))
            self.stream.flush()

    def pause(self, seconds: float) -> None:
        """Animate between normal worker/client polls without adding file reads."""
        if not self.live or self.append_only or not any(row[0] in self.SPINNING for row in self.rows.values()):
            time.sleep(seconds)
            return
        deadline = time.monotonic() + seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(self.FRAME_SECONDS, remaining))
            self.animate()

    def write(self, line: str, state: str | None = None, width: int | None = None) -> None:
        if width is not None:
            line = clipped(line, width)
        if state and self.color:
            status = self.status(state)
            line = line.replace(status, '\x1b[%sm%s\x1b[0m' % (self.COLORS.get(state, '33'), status), 1)
        self.stream.write(line + '\n')

    def header(self, job_id: str, state: str, width: int | None = None) -> str:
        label = self.text(self.jobs.get(job_id, {}).get('label', job_id))
        suffix = self.status(state)
        parent = self.jobs.get(job_id, {}).get('parent')
        depth = 0
        ancestor = parent
        seen = {job_id}
        while ancestor and ancestor not in seen:
            seen.add(ancestor)
            depth += 1
            ancestor = self.jobs.get(ancestor, {}).get('parent')
        prefix = '%s %s%s ' % (
            self.top,
            ('  ' * depth + ('↳ ' if self.unicode else '-> ')) if parent else '',
            self.tag(job_id),
        )
        if parent:
            label += ' [' + self.tag(parent) + ']'
        if width:
            label = clipped(label, max(1, width - len(prefix) - len(suffix) - 3))
        padding = 3
        if width:
            cells = sum(
                0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in ('W', 'F') else 1
                for c in prefix + label + suffix
            )
            padding = max(3, width - cells)
        return '%s%s%s%s' % (prefix, label, ' ' * padding, suffix)

    def clear(self) -> None:
        if self.drawn:
            # After resize rows may have reflowed: never erase into scrollback.
            if self.size == shutil.get_terminal_size((100, 24)):
                self.stream.write('\r\x1b[%dA\x1b[J' % self.drawn)
            self.drawn = 0

    def begin(self) -> None:
        self.clear()
        self.batch_depth += 1

    def end(self) -> None:
        self.batch_depth -= 1
        self.draw()

    def block(self, job_id: str, width: int | None = None) -> list[tuple[str, str | None]]:
        state, detail, progress = self.rows[job_id]
        return [
            (self.header(job_id, state, width), state),
            (self.side + ' ' + self.text(detail), None),
            (self.bottom + ' ' + self.text(progress), None),
            ('', None),
        ]

    def draw(self) -> None:
        if self.batch_depth:
            return
        if self.live and not self.append_only and self.rows:
            self.size = shutil.get_terminal_size((100, 24))
            if 4 * len(self.rows) > self.size.lines - 3 or self.size.columns < 35:
                # Once overflowing, remain an ordinary append-only log. Never
                # hide jobs, occupy the entire screen or rewrite old results.
                self.append_only = True
                self.write('Live blocks no longer fit; appending progress updates.')
                for job_id in self.rows:
                    for line, state in self.block(job_id):
                        self.write(line, state)
            else:
                width = self.size.columns - 1
                for job_id in self.rows:
                    for line, state in self.block(job_id, width):
                        self.write(line, state, width)
                self.drawn = 4 * len(self.rows)
        self.stream.flush()

    def event(self, *lines: str) -> None:
        self.clear()
        for line in lines:
            self.write(self.text(line))
        self.draw()

    def start(self, job_id: str, job: Mapping[str, Any], directory: Path) -> None:
        if job_id in self.jobs:
            return
        self.jobs[job_id] = dict(
            label=job_title(job),
            directory=directory,
            parent=job.get('parent'),
            coordinator=job.get('coordinator', False),
        )
        # Keep the complete identity in scrollback, regardless of card clipping.
        self.event('%s %s | %s' % (self.tag(job_id), self.jobs[job_id]['label'], job_id))

    def observe(self, job_id: str, state: str, levels: Sequence[Mapping[str, Any]], now: float) -> None:
        # Sample the deepest active path. Parent/child durations never overlap.
        name = (
            ' > '.join(str(x.get('name', '?')) for x in levels) if levels else 'build' if state == 'building' else None
        )
        previous = self.phase_current.get(job_id)
        if previous and previous[0] != name:
            totals = self.phases.setdefault(job_id, {})
            totals[previous[0]] = totals.get(previous[0], 0) + max(0, now - previous[1])
            self.phase_current.pop(job_id, None)
        if name and job_id not in self.phase_current:
            self.phase_current[job_id] = (name, now)

    def phase_summary(self, job_id: str) -> list[str]:
        self.observe(job_id, 'finished', [], time.monotonic())
        totals = self.phases.pop(job_id, {})
        return (
            [
                'Observed phases (approx.): '
                + ' | '.join('%s ~%.1fs' % (name, seconds) for name, seconds in totals.items())
            ]
            if totals
            else []
        )

    def progress(self, job_id: str, state: str, levels: Sequence[Mapping[str, Any]], description: str) -> None:
        now = time.monotonic()
        self.observe(job_id, state, levels, now)
        path = [(state,)] + [(x.get('name'), x.get('step'), x.get('total'), x.get('started')) for x in levels]
        changed = path != self.paths.get(job_id)
        self.paths[job_id] = path
        labels = []
        for level in levels:
            count = (
                '%s/%s ' % (level['step'], level['total'])
                if level.get('step') is not None and level.get('total')
                else ''
            )
            labels.append(count + str(level.get('name', '?')))
        detail = (' › ' if self.unicode else ' > ').join(labels)
        # describe() puts elapsed/ETA first. Stage names live on their own row.
        pieces = description.split(' | ')
        if pieces and pieces[0] == state:
            pieces = pieces[1:]
        if levels and pieces:
            pieces = pieces[:-1]
            fraction = levels[-1].get('fraction')
            if isinstance(fraction, (int, float)):
                fraction = max(0, min(1, fraction))
                filled = round(12 * fraction)
                bar = '█' * filled + '░' * (12 - filled) if self.unicode else '#' * filled + '-' * (12 - filled)
                pieces.insert(0, '%s %d%%' % (bar, round(100 * fraction)))
        if state == 'waiting-children':
            detail = 'Awaiting children'
        if not detail:
            tail = pieces[-1] if pieces else ''
            if tail.startswith('log: '):
                detail = tail[5:]
                pieces.pop()
            else:
                detail = 'Waiting for progress' if state != 'queued' else 'Waiting to be scheduled'
        progress = ' | '.join(pieces) or state
        self.clear()
        self.rows[job_id] = (state, detail, progress)

        def tree_key(item):
            chain = []
            seen = set()
            while item and item not in seen:
                seen.add(item)
                self.tag(item)
                chain.append(self.tags[item])
                item = self.jobs.get(item, {}).get('parent')
            return tuple(reversed(chain))

        self.rows = dict(sorted(self.rows.items(), key=lambda item: tree_key(item[0])))
        if (not self.live or self.append_only) and (
            changed or now - self.last.get(job_id, -float('inf')) >= self.interval
        ):
            self.write(
                '%s %s | %s | %s' % (self.tag(job_id), self.status(state), self.text(detail), self.text(progress)),
                state,
            )
            self.last[job_id] = now
        self.draw()

    def finish(
        self, job_id: str, state: str, elapsed: str, returncode: int | None = None, summary: Iterable[str] = ()
    ) -> None:
        self.clear()
        self.rows.pop(job_id, None)
        self.paths.pop(job_id, None)
        self.last.pop(job_id, None)
        self.phase_current.pop(job_id, None)
        self.phases.pop(job_id, None)
        lines = list(summary)
        metrics = next((line[len('Metrics: ') :] for line in lines if line.startswith('Metrics: ')), '')
        lines = [line for line in lines if not line.startswith('Metrics: ')]
        report = next((line for line in lines if line.startswith('Report: ')), None)
        lines = [line for line in lines if not line.startswith('Report: ')]
        footer = report or (
            'Log: ' + str(self.jobs[job_id]['directory'] / 'output.log') if job_id in self.jobs else 'Job: ' + job_id
        )
        if state == 'failed' and any(line.startswith('Mixed result:') for line in lines):
            state = 'mixed'  # shown only: the job stays failed for the jobs that wait on it
        self.write(self.header(job_id, state), state)
        runtime = 'total %s | exit %s' % (elapsed, returncode if returncode is not None else '-')
        self.write(self.side + ' ' + self.text((metrics + ' | ' if metrics else '') + runtime))
        for line in lines:
            self.write(self.side + ' ' + self.text(line))
        self.write(self.bottom + ' ' + self.text(footer))
        self.write('')
        self.draw()

    def close(self, message: str) -> None:
        self.clear()
        self.rows.clear()
        self.event(message)
