import os
import sys
import json
import yaml
import random
import hashlib
import requests
from calendar import monthrange
from datetime import datetime, date, timedelta, timezone
from pathlib import Path
from time import sleep

SCRIPT_DIR = Path(__file__).parent
ROOT_DIR = SCRIPT_DIR.parent

ART_CANVAS_LINES = 40          # vertical slots for art (increased to center with 14px height)
ART_CANVAS_COLS = 56           # horizontal character slots
FONT_SIZE = 16
LINE_HEIGHT = 22
ART_LINE_HEIGHT = 16           # Tighter line height for the ASCII art to eliminate gaps
CHAR_WIDTH = 9.6               # monospace char width at 16px

SVG_W = 1250
SVG_H = 700
PAD_TOP = 28
PAD_LEFT = 18
RIGHT_START_X = (ART_CANVAS_COLS + 4) * CHAR_WIDTH + PAD_LEFT + 10
SEP_X = RIGHT_START_X - 12

GLITCH_CHARS = list("░!@#$%&*?/|")


def load_config():
    with open(ROOT_DIR / "profile.yml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def compute_uptime(birthdate_str):
    birthdate = datetime.strptime(birthdate_str, "%Y-%m-%d").date()
    today = date.today()

    def anniversary(year, month):
        return date(year, month, min(birthdate.day, monthrange(year, month)[1]))

    completed_months = (today.year - birthdate.year) * 12 + today.month - birthdate.month
    last_anniversary = anniversary(today.year, today.month)
    if last_anniversary > today:
        completed_months -= 1
        previous_month = today.replace(day=1) - timedelta(days=1)
        last_anniversary = anniversary(previous_month.year, previous_month.month)

    years, months = divmod(completed_months, 12)
    days = (today - last_anniversary).days
    return f"{years} years {months} months {days} days"


# ──────────────────────────────────────────────
# GitHub API
# ──────────────────────────────────────────────
GRAPHQL_URL = "https://api.github.com/graphql"
STATS_QUERY = """
query($login: String!) {
  user(login: $login) {
    repositories(first: 100, ownerAffiliations: OWNER, privacy: PUBLIC) {
      totalCount
      nodes { stargazerCount }
    }
    followers { totalCount }
    contributionsCollection { contributionYears }
  }
}
"""

CONTRIBUTIONS_QUERY = """
query($login: String!, $from: DateTime!, $to: DateTime!) {
  user(login: $login) {
    contributionsCollection(from: $from, to: $to) {
      totalCommitContributions
      contributionCalendar { totalContributions }
    }
  }
}
"""


def query_github_user(query, variables, headers):
    response = requests.post(GRAPHQL_URL, json={"query": query, "variables": variables},
                             headers=headers, timeout=30)
    response.raise_for_status()
    data = response.json()
    if data.get("errors"):
        raise ValueError(f"GraphQL errors: {data['errors']}")
    return data["data"]["user"]


def fetch_github_stats(username, token):
    if not token:
        print("WARN: No GITHUB_TOKEN, using fallback stats")
        return None
    headers = {"Authorization": f"bearer {token}", "Content-Type": "application/json"}
    try:
        user = query_github_user(STATS_QUERY, {"login": username}, headers)
        repos = user["repositories"]
        years = user["contributionsCollection"]["contributionYears"]
        today = datetime.now(timezone.utc).date()
        visible_commits = contributions = 0
        for year in years:
            last_day = min(date(year, 12, 31), today)
            variables = {"login": username, "from": f"{year}-01-01T00:00:00Z",
                         "to": f"{last_day.isoformat()}T23:59:59Z"}
            collection = query_github_user(CONTRIBUTIONS_QUERY, variables, headers)["contributionsCollection"]
            visible_commits += collection["totalCommitContributions"]
            contributions += collection["contributionCalendar"]["totalContributions"]

        return {
            "repos": repos["totalCount"],
            "stars": sum(n["stargazerCount"] for n in repos["nodes"]),
            "followers": user["followers"]["totalCount"],
            "visible_commits_all_time": visible_commits,
            "contributions_all_time": contributions,
        }
    except Exception as e:
        print(f"WARN: GitHub API failed: {e}")
        return None


def fetch_loc_stats(username, token, cache_file):
    cache_path = ROOT_DIR / cache_file
    cache = {}
    if cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text())
        except Exception:
            cache = {}
    if not token:
        return cache.get("total", 0), cache.get("additions", 0), cache.get("deletions", 0)

    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github.v3+json"}
    try:
        page, repos = 1, []
        while True:
            r = requests.get(f"https://api.github.com/users/{username}/repos?per_page=100&page={page}&type=owner",
                             headers=headers, timeout=30)
            r.raise_for_status()
            batch = r.json()
            if not batch:
                break
            repos.extend(batch)
            page += 1

        previous_stats = cache.get("repos", {})
        repo_cache = {}
        total_add = total_del = 0
        for repo in repos:
            if repo.get("fork") or repo.get("private"):
                continue
            fn = repo["full_name"]
            endpoint = f"https://api.github.com/repos/{fn}/stats/contributors"
            repo_stats = previous_stats.get(fn, {})
            try:
                r = requests.get(endpoint, headers=headers, timeout=30)
                # GitHub may need time to calculate statistics after a push.
                if r.status_code == 202:
                    sleep(3)
                    r = requests.get(endpoint, headers=headers, timeout=30)
                if r.status_code == 200:
                    weeks = next((c["weeks"] for c in r.json()
                                  if (c.get("author") or {}).get("login", "").lower() == username.lower()), [])
                    repo_stats = {"additions": sum(w["a"] for w in weeks),
                                  "deletions": sum(w["d"] for w in weeks)}
                elif r.status_code != 204:
                    print(f"WARN: Contributor statistics for {fn} returned {r.status_code}")
                else:
                    repo_stats = {"additions": 0, "deletions": 0}
            except (requests.RequestException, ValueError, KeyError) as e:
                print(f"WARN: Contributor statistics for {fn} unavailable: {e}")

            if repo_stats:
                repo_cache[fn] = repo_stats
                total_add += repo_stats["additions"]
                total_del += repo_stats["deletions"]

        total = total_add + total_del
        cache.update({"total": total, "additions": total_add, "deletions": total_del,
                       "repos": repo_cache, "updated": datetime.now().isoformat()})
        cache_path.write_text(json.dumps(cache, indent=2))
        return total, total_add, total_del
    except Exception as e:
        print(f"WARN: LOC failed: {e}")
        return cache.get("total", 0), cache.get("additions", 0), cache.get("deletions", 0)


# ──────────────────────────────────────────────
# ASCII Art Loading — no distortion
# ──────────────────────────────────────────────
def load_ascii_art(art_dir):
    """Load all .txt files, center on fixed canvas WITHOUT scaling.
    Only B-2 class wide art gets proportionally sampled."""
    art_path = ROOT_DIR / art_dir
    art = []

    for fpath in sorted(art_path.glob("*.txt")):
        with open(fpath) as f:
            raw = f.read().rstrip("\n").split("\n")

        lines = [l.rstrip() for l in raw]
        # Trim leading/trailing blank lines
        while lines and not lines[0].strip():
            lines.pop(0)
        while lines and not lines[-1].strip():
            lines.pop()
        if not lines:
            continue

        stem = fpath.stem
        parts = stem.split("_")
        color = None
        if len(parts) > 1:
            hex_part = parts[-1].lstrip("#")
            if len(hex_part) == 6:
                try:
                    int(hex_part, 16) # check if valid hex
                    color = "#" + hex_part
                    name = parts[0].upper() if len(parts) == 2 else parts[1].upper()
                except ValueError:
                    name = stem.upper().replace("_", "-")
            else:
                name = stem.upper().replace("_", "-")
        else:
            name = stem.upper().replace("_", "-")

        # Find the actual content bounding box
        min_left = min((len(l) - len(l.lstrip()) for l in lines if l.strip()), default=0)
        max_right = max((len(l) for l in lines if l.strip()), default=0)
        content_w = max_right - min_left

        # Extract content region (remove common leading whitespace)
        trimmed = []
        for l in lines:
            if len(l) > min_left:
                trimmed.append(l[min_left:])
            else:
                trimmed.append("")
        lines = trimmed
        content_w = max((len(l) for l in lines if l.strip()), default=0)

        # Only scale if content is wider than canvas
        if content_w > ART_CANVAS_COLS:
            ratio = content_w / ART_CANVAS_COLS
            new_lines = []
            for line in lines:
                new_line = []
                for ci in range(ART_CANVAS_COLS):
                    src = int(ci * ratio)
                    # Sample the nearest char, prefer non-space
                    src2 = min(src + 1, len(line) - 1) if src < len(line) - 1 else src
                    if src < len(line) and line[src] != " ":
                        new_line.append(line[src])
                    elif src2 < len(line) and line[src2] != " ":
                        new_line.append(line[src2])
                    else:
                        new_line.append(" ")
                new_lines.append("".join(new_line))
            lines = new_lines
            content_w = ART_CANVAS_COLS

        # Vertical normalization: center within ART_CANVAS_LINES
        h = len(lines)
        if h > ART_CANVAS_LINES:
            start = (h - ART_CANVAS_LINES) // 2
            lines = lines[start:start + ART_CANVAS_LINES]
        elif h < ART_CANVAS_LINES:
            pad_top = (ART_CANVAS_LINES - h) // 2
            pad_bot = ART_CANVAS_LINES - h - pad_top
            lines = [""] * pad_top + lines + [""] * pad_bot

        # Horizontal: center the entire block within ART_CANVAS_COLS
        normalized = []
        pad_l_block = max(0, (ART_CANVAS_COLS - content_w) // 2)
        for line in lines:
            line = " " * pad_l_block + line
            # Pad to exact width
            line = line.ljust(ART_CANVAS_COLS)
            if len(line) > ART_CANVAS_COLS:
                line = line[:ART_CANVAS_COLS]
            normalized.append(line)

        art.append({"name": name, "lines": normalized, "color": color})

    return art


def xml_esc(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("'", "&apos;").replace('"', "&quot;")


# ──────────────────────────────────────────────
# Morph Frame Generation
# ──────────────────────────────────────────────
NUM_MORPH_FRAMES = 5


def generate_morph_frames(src_lines, dst_lines, seed_str):
    """Generate 5 intermediate morph frames between two art:
       0. Deconstruct-light  (40% random, rest source)
       1. Deconstruct-heavy  (75% random, rest source)
       2. Full Scramble      (95% random)
       3. Reconstruct-heavy  (75% random, rest dest)
       4. Reconstruct-light  (40% random, rest dest)
    """
    rng = random.Random(hashlib.md5(seed_str.encode()).hexdigest())

    # (random_ratio, prefer_source)
    frame_specs = [
        (0.40, True),   # light deconstruct — mostly source still visible
        (0.75, True),   # heavy deconstruct — source breaking apart
        (0.95, True),   # full scramble — near-total glitch
        (0.75, False),  # heavy reconstruct — destination forming
        (0.40, False),  # light reconstruct — destination nearly clear
    ]

    frames = []
    for rand_ratio, prefer_src in frame_specs:
        frame_lines = []
        for li in range(ART_CANVAS_LINES):
            s_line = src_lines[li] if li < len(src_lines) else " " * ART_CANVAS_COLS
            d_line = dst_lines[li] if li < len(dst_lines) else " " * ART_CANVAS_COLS
            result = []
            for ci in range(ART_CANVAS_COLS):
                s_ch = s_line[ci] if ci < len(s_line) else " "
                d_ch = d_line[ci] if ci < len(d_line) else " "

                if s_ch == " " and d_ch == " ":
                    result.append(" ")
                elif rng.random() < rand_ratio:
                    if s_ch != " " or d_ch != " ":
                        result.append(rng.choice(GLITCH_CHARS))
                    else:
                        result.append(" ")
                else:
                    if prefer_src:
                        result.append(s_ch if s_ch != " " else d_ch)
                    else:
                        result.append(d_ch if d_ch != " " else s_ch)
            frame_lines.append("".join(result))
        frames.append(frame_lines)
    return frames


# ──────────────────────────────────────────────
# SVG Generation
# ──────────────────────────────────────────────
def generate_svg(config, stats, loc_stats, art_list, theme="dark"):
    is_dark = theme == "dark"

    # Color palette
    C = {
        "bg":       "#0d1117" if is_dark else "#ffffff",
        "fg":       "#c9d1d9" if is_dark else "#24292f",
        "accent":   "#58a6ff" if is_dark else "#0969da",
        "green":    "#3fb950" if is_dark else "#1a7f37",
        "red":      "#f85149" if is_dark else "#cf222e",
        "dim":      "#8b949e" if is_dark else "#57606a",
        "yellow":   "#d29922" if is_dark else "#9a6700",
        "border":   "#30363d" if is_dark else "#d0d7de",
        "label":    "#79c0ff" if is_dark else "#0550ae",
        "title":    "#58a6ff" if is_dark else "#0969da",
        "glitch":   "#d29922" if is_dark else "#9a6700",
        "art":      "#3fb950" if is_dark else "#1a7f37",
    }

    display_s = config.get("art_display_seconds", 4)
    trans_s = config.get("transition_seconds", 1.5)
    n = len(art_list)

    # Each art cycle: display + transition (5 morph frames)
    morph_frame_s = trans_s / NUM_MORPH_FRAMES
    phase_s = display_s + trans_s
    cycle_s = n * phase_s

    username = config["username"]
    hostname = config["hostname"]   
    uptime = compute_uptime(config["birthdate"])

    # Stats
    s = stats or {}
    repos = s.get("repos", 0)
    stars = s.get("stars", 0)
    followers = s.get("followers", 0)
    commits = s.get("visible_commits_all_time")
    contribs = s.get("contributions_all_time")
    loc_total, loc_add, loc_del = loc_stats

    def fmt(n):
        if n >= 1_000_000: return f"{n/1_000_000:.1f}M"
        if n >= 1_000: return f"{n/1_000:.1f}K"
        return f"{n:,}"

    # ── Build animation keyframes ──
    css_parts = []

    # For each art: visible during its display window
    for i in range(n):
        t0 = i * phase_s                    # display starts
        t1 = t0 + display_s                 # display ends, morph starts
        # Convert to percentages
        p_show = (t0 / cycle_s) * 100
        p_hide = (t1 / cycle_s) * 100
        # Small fade-in window
        p_fadein = max(0, p_show - 0.5)

        css_parts.append(f"""
    @keyframes show{i} {{
      0% {{ opacity: 0; }}
      {p_fadein:.2f}% {{ opacity: 0; }}
      {p_show:.2f}% {{ opacity: 1; }}
      {p_hide:.2f}% {{ opacity: 1; }}
      {min(p_hide + 1, 100):.2f}% {{ opacity: 0; }}
      100% {{ opacity: 0; }}
    }}
    .show{i} {{ animation: show{i} {cycle_s}s ease infinite; }}""")

    # For each morph transition (art i → art (i+1)%n)
    for i in range(n):
        next_i = (i + 1) % n
        t_morph_start = i * phase_s + display_s

        for f_idx in range(NUM_MORPH_FRAMES):
            t0 = t_morph_start + f_idx * morph_frame_s
            t1 = t0 + morph_frame_s
            p0 = (t0 / cycle_s) * 100
            p1 = (t1 / cycle_s) * 100
            p_pre = max(0, p0 - 0.3)

            anim_name = f"morph{i}f{f_idx}"
            css_parts.append(f"""
    @keyframes {anim_name} {{
      0% {{ opacity: 0; }}
      {p_pre:.2f}% {{ opacity: 0; }}
      {p0:.2f}% {{ opacity: 1; }}
      {p1:.2f}% {{ opacity: 1; }}
      {min(p1 + 0.3, 100):.2f}% {{ opacity: 0; }}
      100% {{ opacity: 0; }}
    }}
    .{anim_name} {{ animation: {anim_name} {cycle_s}s step-start infinite; }}""")

    # Cursor blink
    css_parts.append("""
    @keyframes blink {
      0%, 100% { opacity: 1; }
      50% { opacity: 0; }
    }
    .cursor { animation: blink 1s step-end infinite; }""")

    # ── Build art display groups ──
    art_groups = []
    for i, craft in enumerate(art_list):
        c_art = craft.get("color")
        fill_attr = f' style="fill: {c_art}"' if c_art else ' class="art"'
        lines_svg = []
        for li, line in enumerate(craft["lines"]):
            y = PAD_TOP + li * ART_LINE_HEIGHT
            lines_svg.append(f'      <text x="{PAD_LEFT}" y="{y}"{fill_attr} xml:space="preserve">{xml_esc(line)}</text>')
        art_groups.append(f'    <g class="show{i}">\n' + "\n".join(lines_svg) + "\n    </g>")

    # ── Build morph transition groups ──
    morph_groups = []
    for i in range(n):
        next_i = (i + 1) % n
        frames = generate_morph_frames(
            art_list[i]["lines"],
            art_list[next_i]["lines"],
            f"{art_list[i]['name']}-{art_list[next_i]['name']}"
        )
        for f_idx, frame_lines in enumerate(frames):
            lines_svg = []
            for li, line in enumerate(frame_lines):
                y = PAD_TOP + li * ART_LINE_HEIGHT
                lines_svg.append(f'      <text x="{PAD_LEFT}" y="{y}" class="glitch" xml:space="preserve">{xml_esc(line)}</text>')
            morph_groups.append(f'    <g class="morph{i}f{f_idx}">\n' + "\n".join(lines_svg) + "\n    </g>")

    # ── Build right panel info ──
    title_line = f"{username}@{hostname}"
    separator = "─" * len(title_line)

    info = []
    li = 0

    def txt(y, content, cls=""):
        c = f' class="{cls}"' if cls else ""
        return f'    <text x="{RIGHT_START_X}" y="{y}"{c}>{content}</text>'

    def field(label, value, color=None):
        nonlocal li
        y = PAD_TOP + li * LINE_HEIGHT
        vc = color or C["fg"]
        info.append(
            f'    <text x="{RIGHT_START_X}" y="{y}">'
            f'<tspan class="label">{xml_esc(label)}: </tspan>'
            f'<tspan fill="{vc}" class="val">{xml_esc(str(value))}</tspan></text>'
        )
        li += 1

    def spacer():
        nonlocal li
        li += 1

    # Title
    info.append(txt(PAD_TOP + li * LINE_HEIGHT, xml_esc(title_line), "title"))
    li += 1
    info.append(txt(PAD_TOP + li * LINE_HEIGHT, separator, "dim"))
    li += 1

    spacer()
    field("OS", config["os"])
    field("Host", config["host"])
    field("Uptime", uptime)
    spacer()
    field("Languages", config.get("languages", ""))
    field("Frameworks", config.get("frameworks", ""))
    field("Cloud/DevOps", config.get("cloud", ""))
    field("Databases", config.get("databases", ""))
    spacer()
    field("Spoken Langs", config.get("spoken_languages", ""))
    spacer()
    if config.get("email"): field("Email", config["email"])
    if config.get("linkedin"): field("LinkedIn", config["linkedin"])
    if config.get("discord"): field("Discord", config["discord"])
    spacer()
    
    field("Repositories", f"{fmt(repos)} public")
    field("Visible commits", fmt(commits) if commits is not None else "—")
    field("Stars received", fmt(stars))
    field("Followers", fmt(followers))
    field("Contributions", fmt(contribs) if contribs is not None else "—")

    # LOC with colored +/- 
    y = PAD_TOP + li * LINE_HEIGHT
    info.append(
        f'    <text x="{RIGHT_START_X}" y="{y}">'
        f'<tspan class="label">Lines changed: </tspan>'
        f'<tspan fill="{C["fg"]}" class="val">{fmt(loc_total)}</tspan>'
        f'<tspan fill="{C["dim"]}" class="val"> (</tspan>'
        f'<tspan fill="{C["green"]}" class="val">{fmt(loc_add)}++</tspan>'
        f'<tspan fill="{C["dim"]}" class="val">, </tspan>'
        f'<tspan fill="{C["red"]}" class="val">{fmt(loc_del)}--</tspan>'
        f'<tspan fill="{C["dim"]}" class="val">)</tspan></text>'
    )
    li += 1

    spacer()
    field("Shell", config.get("shell", "bash"))

    # ── Assemble final SVG ──
    svg = f"""<svg width="{SVG_W}" height="{SVG_H}" viewBox="0 0 {SVG_W} {SVG_H}"
     xmlns="http://www.w3.org/2000/svg">
  <style>
    .bg {{ fill: {C["bg"]}; stroke: {C["border"]}; stroke-width: 1; rx: 8; ry: 8; }}
    text {{ font-family: 'JetBrains Mono','Cascadia Code','Fira Code','SF Mono','Consolas','Courier New',monospace;
           font-size: {FONT_SIZE}px; fill: {C["fg"]}; white-space: pre; }}
    .art {{ fill: {C["art"]}; }}
    .glitch {{ fill: {C["glitch"]}; }}
    .label {{ fill: {C["label"]}; font-weight: bold; }}
    .title {{ fill: {C["title"]}; font-weight: bold; }}
    .val {{ font-weight: bold; }}
    .dim {{ fill: {C["dim"]}; }}
{"".join(css_parts)}
  </style>

  <rect class="bg" x="0.5" y="0.5" width="{SVG_W - 1}" height="{SVG_H - 1}" />

  <!-- art Art -->
  <g id="art-panel">
{chr(10).join(art_groups)}
{chr(10).join(morph_groups)}
  </g>

  <!-- Separator -->
  <line x1="{SEP_X}" y1="12" x2="{SEP_X}" y2="{SVG_H - 12}"
        stroke="{C["border"]}" stroke-width="1" stroke-dasharray="4,4" opacity="0.4"/>

  <!-- Info Panel -->
  <g id="info-panel">
{chr(10).join(info)}
  </g>

  <!-- Blinking cursor -->
  <text x="{RIGHT_START_X + len(title_line) * CHAR_WIDTH + 3}" y="{PAD_TOP}"
        class="title cursor">_</text>
</svg>"""
    return svg


# ──────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────
def main():
    config = load_config()
    token = os.environ.get("GITHUB_TOKEN", "")
    username = config["username"]
    api_user = config.get("github_username", username)

    print(f"[*] Generating dashboard for {api_user} (display: {username})")

    art_list = load_ascii_art(config.get("art_dir", "art"))
    if not art_list:
        print("ERROR: No art in art/ directory")
        sys.exit(1)
    print(f"[*] Loaded {len(art_list)} art: {[a['name'] for a in art_list]}")

    # Fetch stats (with fallback to cache)
    stats = fetch_github_stats(api_user, token)
    cache_path = ROOT_DIR / ".stats-cache.json"
    if stats:
        print(f"[*] Stats: {stats}")
        cache_path.write_text(json.dumps(stats, indent=2))
    elif cache_path.exists():
        stats = json.loads(cache_path.read_text())
        print("[*] Using cached stats")
    else:
        stats = {"repos": 0, "stars": 0, "followers": 0}

    loc_stats = fetch_loc_stats(api_user, token, config.get("loc_cache_file", ".loc-cache.json"))
    print(f"[*] LOC: total={loc_stats[0]}, add={loc_stats[1]}, del={loc_stats[2]}")

    for theme in ["dark", "light"]:
        svg = generate_svg(config, stats, loc_stats, art_list, theme)
        if "<svg" not in svg or "</svg>" not in svg:
            print(f"ERROR: {theme} SVG invalid, skipping")
            continue
        out = ROOT_DIR / f"profile-{theme}.svg"
        out.write_text(svg, encoding="utf-8")
        print(f"[✓] {out.name} ({len(svg):,} bytes)")

    print("[✓] Done!")


if __name__ == "__main__":
    main()
