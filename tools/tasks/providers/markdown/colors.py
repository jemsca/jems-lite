"""markdown's node-color encoding: same abstract names, same numeric
codes as providers/dynalist/colors.py (none=0, red=1, orange=2, yellow=3,
green=4, blue=5) - not because this provider talks to Dynalist, but because
task_systems/*.json (kanban.json in particular) already names colors
abstractly and this repo's former backlog documentation had already
settled on orange/yellow/green with that same meaning before this provider
existed. Kept as its own table, not an import from providers/dynalist/,
so the two providers stay independent - a future provider is free to pick
different codes without this one having to follow.
"""

COLOR_CODES = {
    "none": 0,
    "red": 1,
    "orange": 2,
    "yellow": 3,
    "green": 4,
    "blue": 5,
}
