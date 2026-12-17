"""Generate a crisp, minimal animated terminal + graph demo GIF for the Gita landing page."""

from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

W, H = 960, 520
OUT_PATH = Path(__file__).parent / "assets" / "gita-demo.gif"

FONT_MONO_PATH = r"C:\Windows\Fonts\CascadiaMono.ttf"
FONT_SANS_PATH = r"C:\Windows\Fonts\segoeui.ttf"
FONT_SANS_BOLD_PATH = r"C:\Windows\Fonts\segoeuib.ttf"

F_MONO = ImageFont.truetype(FONT_MONO_PATH, 15)
F_MONO_SM = ImageFont.truetype(FONT_MONO_PATH, 13)
F_MONO_XS = ImageFont.truetype(FONT_MONO_PATH, 12)
F_SANS = ImageFont.truetype(FONT_SANS_PATH, 13)
F_SANS_SM = ImageFont.truetype(FONT_SANS_PATH, 12)
F_SANS_BOLD = ImageFont.truetype(FONT_SANS_BOLD_PATH, 13)
F_SANS_TITLE = ImageFont.truetype(FONT_SANS_BOLD_PATH, 14)

# Palette (warm paper outer frame + crisp slate-ink terminal + Okabe-Ito accents)
BG_OUTER = (244, 242, 236)
BG_TERM = (21, 24, 30)
BG_BAR = (30, 34, 43)
BG_CARD = (29, 34, 44)
BG_CARD_HI = (31, 43, 58)
BORDER_TERM = (49, 55, 68)
BORDER_HI = (56, 139, 214)

FG_TEXT = (232, 236, 242)
FG_MUTED = (138, 148, 166)
FG_DIM = (92, 102, 120)
ACCENT_BLUE = (86, 174, 245)
ACCENT_TEAL = (72, 199, 154)
ACCENT_AMBER = (242, 166, 73)
ACCENT_ROSE = (238, 118, 118)
ACCENT_GOLD = (230, 200, 104)

DOT_RED = (235, 105, 95)
DOT_YELLOW = (240, 190, 78)
DOT_GREEN = (98, 196, 110)

SCENES = [
    {
        "step": 1,
        "badge": "1 / 3  SEMANTIC DIFF",
        "latency": "indexed",
        "cmd": "gita diff base..head --budget 2800",
        "lines": [
            [("  diff ", FG_MUTED), ("ClickHouse#75218 (C++, 204 LOC)", ACCENT_BLUE), ("  |  ", FG_DIM), ("-42% uncached tok", ACCENT_TEAL)],
            [("  filtered: ", FG_MUTED), ("formatting noise stripped  |  1-based head line #s", FG_DIM)],
            [("", FG_TEXT)],
            [("  M ", ACCENT_AMBER), ("IdentifierView::popFirst / popWord", FG_TEXT), ("    ", FG_TEXT), ("[assert -> chassert]", ACCENT_TEAL)],
            [("  M ", ACCENT_AMBER), ("IdentifierView::popLast", FG_TEXT), ("               ", FG_TEXT), ("[assert UNCHANGED!]", ACCENT_ROSE)],
            [("      unmodified refs: ", FG_DIM), ("3 external callers verified (0 file dumps)", ACCENT_GOLD)],
            [("      eid: ", FG_DIM), ("eid1_8c2b4f10", ACCENT_BLUE), ("  |  digest: ", FG_DIM), ("blake2b-256 verified", ACCENT_TEAL)],
            [("  review outcome: ", FG_MUTED), ("0% -> 50% F1  |  100% precision  |  5 turns", ACCENT_TEAL)],
        ],
        "graph_title": "4-Step Ablation (PR #75218)",
        "graph_items": [
            ("Raw Git (0% F1)", "12.4k tok", ACCENT_ROSE, 0.65),
            ("+ AST Diff (50% F1)", "19.0k tok", ACCENT_AMBER, 1.00),
            ("Full Gita (50% F1)", "7.2k tok", ACCENT_TEAL, 0.38),
        ],
        "graph_note": "Entity diff catches popLast; caller\nalerts cut context -62% vs patch-only.",
    },
    {
        "step": 2,
        "badge": "2 / 3  CO-CHANGE IMPACT",
        "latency": "causal <= t",
        "cmd": "gita impact base..head",
        "lines": [
            [("  evolutionary impact ", FG_MUTED), ("(strict <= head_sha, zero future commits)", ACCENT_TEAL)],
            [("  surfaces coupled files & tests NOT modified in current PR", FG_DIM)],
            [("", FG_TEXT)],
            [("  1. ", ACCENT_BLUE), ("config/rate_limits.yaml::checkout", FG_TEXT), ("  ", FG_TEXT), ("conf 0.86", ACCENT_AMBER)],
            [("      co-changed in ", FG_DIM), ("6 / 7", FG_TEXT), (" prior edits to place_order", FG_DIM)],
            [("      static grep/AST: ", FG_DIM), ("UNREACHABLE (zero symbol reference)", ACCENT_ROSE)],
            [("  2. ", ACCENT_BLUE), ("tests/e2e/test_billing.ts::quota", FG_TEXT), ("   ", FG_TEXT), ("conf 0.74", ACCENT_AMBER)],
            [("      co-changed in ", FG_DIM), ("5 / 7", FG_TEXT), (" prior edits  |  recency 0.91", FG_DIM)],
        ],
        "graph_title": "Grep-Blind Co-Change",
        "graph_items": [
            ("orders::place_order", "changed", ACCENT_BLUE, 0.94),
            ("rate_limits::checkout", "0.86", ACCENT_AMBER, 0.86),
            ("test_billing::quota", "0.74", ACCENT_TEAL, 0.74),
        ],
        "graph_note": "Surfaces YAML configs & cross-lang\ntests invisible to static call graphs.",
    },
    {
        "step": 3,
        "badge": "3 / 3  ENTITY BRIEFING",
        "latency": "1-call ctx",
        "cmd": "gita context Task::checkTimeout",
        "lines": [
            [("  entity: ", FG_MUTED), ("eid1_9f4a7c21", ACCENT_BLUE), ("  |  ", FG_DIM), ("blake2b-256 verified", ACCENT_TEAL)],
            [("  lineage: ", FG_MUTED), ("core/runner.ts::watch", FG_DIM), (" -> ", ACCENT_AMBER), ("core/task/index.ts", FG_TEXT)],
            [("", FG_TEXT)],
            [("  pre-edit briefing (source + churn + lineage + coupled tests):", FG_MUTED)],
            [("    c8a21f  ", ACCENT_BLUE), ("fix: pause timer on user prompt", FG_TEXT), ("   +task.test.ts", ACCENT_AMBER)],
            [("    91d04e  ", ACCENT_BLUE), ("refactor: move watch -> Task", FG_TEXT), ("      [exact body]", ACCENT_TEAL)],
            [("    4f77b2  ", ACCENT_BLUE), ("fix: stuck-buffer race guard", FG_TEXT), ("      [churn: high]", ACCENT_ROSE)],
            [("  packed: ", FG_MUTED), ("523 tok (vs full file dump)", ACCENT_TEAL), ("  |  leakage: ", FG_MUTED), ("0 / 40 PRs", ACCENT_TEAL)],
        ],
        "graph_title": "Persistent Entity Lineage",
        "graph_items": [
            ("core/runner::watch", "origin", FG_MUTED, 0.45),
            ("Task::checkTimeout", "same eid1", ACCENT_BLUE, 0.78),
            ("Zero-leakage index", "40/40 PRs", ACCENT_TEAL, 1.00),
        ],
        "graph_note": "Guarded lineage ledger tracks code\nidentity across renames & file moves.",
    },
]


def draw_rounded_rect(draw: ImageDraw.ImageDraw, xy, radius: int, fill, outline=None, width: int = 1):
    draw.rounded_rectangle(xy, radius=radius, fill=fill, outline=outline, width=width)


def render_frame(scene: dict, typed_chars: int, visible_lines: int, cursor_on: bool, progress_frac: float) -> Image.Image:
    img = Image.new("RGB", (W, H), BG_OUTER)
    draw = ImageDraw.Draw(img)

    # Terminal outer window
    pad = 18
    win = (pad, pad, W - pad, H - pad)
    draw_rounded_rect(draw, win, 14, BG_TERM, outline=BORDER_TERM, width=2)

    # Top chrome bar
    bar_h = 42
    draw_rounded_rect(draw, (pad + 1, pad + 1, W - pad - 1, pad + bar_h), 13, BG_BAR)
    draw.rectangle((pad + 1, pad + bar_h - 12, W - pad - 1, pad + bar_h), fill=BG_BAR)
    draw.line((pad + 1, pad + bar_h, W - pad - 1, pad + bar_h), fill=BORDER_TERM, width=1)

    # Window traffic dots
    cy = pad + bar_h // 2
    for idx, col in enumerate((DOT_RED, DOT_YELLOW, DOT_GREEN)):
        cx = pad + 22 + idx * 18
        draw.ellipse((cx - 5, cy - 5, cx + 5, cy + 5), fill=col)

    # Window title
    draw.text((pad + 86, pad + 12), "gita-mcp  —  evolutionary retrieval memory (SQLite Schema v4)", font=F_SANS, fill=FG_MUTED)

    # Right-side scene pill + mode pill (exact dynamic width so zero clipping)
    badge_text = scene["badge"]
    lat_text = scene["latency"]
    lat_w = draw.textbbox((0, 0), lat_text, font=F_MONO_XS)[2] + 20
    badge_w = draw.textbbox((0, 0), badge_text, font=F_MONO_XS)[2] + 20

    lat_x2 = W - pad - 14
    lat_x1 = lat_x2 - lat_w
    badge_x2 = lat_x1 - 8
    badge_x1 = badge_x2 - badge_w

    draw_rounded_rect(draw, (badge_x1, pad + 9, badge_x2, pad + 33), 6, BG_CARD_HI, outline=BORDER_HI, width=1)
    draw.text((badge_x1 + 10, pad + 14), badge_text, font=F_MONO_XS, fill=ACCENT_BLUE)
    draw_rounded_rect(draw, (lat_x1, pad + 9, lat_x2, pad + 33), 6, BG_CARD, outline=BORDER_TERM, width=1)
    draw.text((lat_x1 + 10, pad + 14), lat_text, font=F_MONO_XS, fill=ACCENT_TEAL)

    # Left terminal pane & right visual summary card
    left_x = pad + 22
    split_x = W - pad - 284
    top_y = pad + bar_h + 22

    # Command prompt
    prompt = "$ "
    cmd_shown = scene["cmd"][:typed_chars]
    draw.text((left_x, top_y), prompt, font=F_MONO, fill=ACCENT_TEAL)
    draw.text((left_x + 20, top_y), cmd_shown, font=F_MONO, fill=FG_TEXT)
    if cursor_on:
        bbox = draw.textbbox((left_x + 20, top_y), cmd_shown, font=F_MONO)
        cx = bbox[2] + 2 if cmd_shown else left_x + 20
        draw.rectangle((cx, top_y + 2, cx + 8, top_y + 18), fill=ACCENT_BLUE)

    # Subtle separator under prompt
    draw.line((left_x, top_y + 30, split_x - 18, top_y + 30), fill=(36, 41, 52), width=1)

    # Output lines
    y = top_y + 44
    line_h = 31
    for i in range(min(visible_lines, len(scene["lines"]))):
        x = left_x
        for text_seg, color in scene["lines"][i]:
            if not text_seg:
                continue
            draw.text((x, y), text_seg, font=F_MONO_SM, fill=color)
            seg_box = draw.textbbox((x, y), text_seg, font=F_MONO_SM)
            x = seg_box[2]
        y += line_h

    # Right-side visual inspector panel
    card_rect = (split_x, top_y - 4, W - pad - 18, H - pad - 44)
    draw_rounded_rect(draw, card_rect, 10, BG_CARD, outline=BORDER_TERM, width=1)

    cx0 = split_x + 16
    cy0 = top_y + 12
    draw.text((cx0, cy0), "LIVE ENGINE VIEW", font=F_MONO_XS, fill=ACCENT_BLUE)
    draw.text((cx0, cy0 + 20), scene["graph_title"], font=F_SANS_TITLE, fill=FG_TEXT)
    draw.line((cx0, cy0 + 46, W - pad - 34, cy0 + 46), fill=BORDER_TERM, width=1)

    # Animated bars / items
    bar_w = (W - pad - 34) - cx0
    item_y = cy0 + 62
    reveal_ratio = min(1.0, visible_lines / max(1, len(scene["lines"])))
    for label, val, col, frac in scene["graph_items"]:
        draw.text((cx0, item_y), label, font=F_SANS_BOLD, fill=FG_TEXT)
        val_box = draw.textbbox((0, 0), val, font=F_MONO_XS)
        draw.text((cx0 + bar_w - (val_box[2] - val_box[0]), item_y + 1), val, font=F_MONO_XS, fill=col)
        # Track
        track_y = item_y + 22
        draw_rounded_rect(draw, (cx0, track_y, cx0 + bar_w, track_y + 8), 4, (20, 23, 30))
        fill_w = max(8, int(bar_w * frac * reveal_ratio))
        if reveal_ratio > 0.05:
            draw_rounded_rect(draw, (cx0, track_y, cx0 + fill_w, track_y + 8), 4, col)
        item_y += 52

    # Note box inside card
    note_y = card_rect[3] - 66
    draw.line((cx0, note_y - 10, W - pad - 34, note_y - 10), fill=BORDER_TERM, width=1)
    for idx, nline in enumerate(scene["graph_note"].split("\n")):
        draw.text((cx0, note_y + idx * 18), nline, font=F_SANS_SM, fill=FG_MUTED)

    # Bottom status bar inside terminal
    foot_y = H - pad - 30
    draw.line((pad + 1, foot_y - 6, W - pad - 1, foot_y - 6), fill=BORDER_TERM, width=1)
    draw.text((left_x, foot_y), "zero-LLM  ·  zero-embeddings  ·  zero-LSP  ·  read-only MCP (6 tools)", font=F_MONO_XS, fill=FG_DIM)

    # Progress dots on bottom right
    for s_idx in range(3):
        dot_x = W - pad - 74 + s_idx * 20
        is_cur = (s_idx + 1) == scene["step"]
        col = ACCENT_BLUE if is_cur else (62, 68, 82)
        draw_rounded_rect(draw, (dot_x, foot_y + 4, dot_x + (14 if is_cur else 7), foot_y + 11), 3, col)

    # Thin progress line at very bottom of terminal
    prog_w = int((W - 2 * pad - 24) * progress_frac)
    if prog_w > 2:
        draw.rectangle((pad + 12, H - pad - 3, pad + 12 + prog_w, H - pad - 1), fill=ACCENT_BLUE)

    return img


def main() -> None:
    frames: list[Image.Image] = []
    durations: list[int] = []

    total_scenes = len(SCENES)
    for s_idx, scene in enumerate(SCENES):
        cmd = scene["cmd"]
        n_lines = len(scene["lines"])

        # Typing phase (in crisp chunks so GIF stays compact & snappy)
        step_chars = 4
        typed_steps = list(range(0, len(cmd), step_chars)) + [len(cmd)]
        for t_idx, tc in enumerate(typed_steps):
            frac = (s_idx + 0.25 * (t_idx / max(1, len(typed_steps)))) / total_scenes
            frames.append(render_frame(scene, tc, 0, cursor_on=True, progress_frac=frac))
            durations.append(75)

        # Short pause before output appears
        frac = (s_idx + 0.30) / total_scenes
        frames.append(render_frame(scene, len(cmd), 0, cursor_on=False, progress_frac=frac))
        durations.append(180)

        # Progressive output reveal
        for vl in range(1, n_lines + 1):
            frac = (s_idx + 0.30 + 0.45 * (vl / n_lines)) / total_scenes
            frames.append(render_frame(scene, len(cmd), vl, cursor_on=False, progress_frac=frac))
            durations.append(130)

        # Hold completed scene so readers can absorb the numbers (2 blinks)
        for hold_idx in range(4):
            frac = (s_idx + 0.75 + 0.25 * ((hold_idx + 1) / 4)) / total_scenes
            frames.append(render_frame(scene, len(cmd), n_lines, cursor_on=(hold_idx % 2 == 0), progress_frac=frac))
            durations.append(650)

    # Build shared global palette from all 3 completed scenes so every accent color is exact
    sample_scenes = [
        render_frame(sc, len(sc["cmd"]), len(sc["lines"]), True, 0.5)
        for sc in SCENES
    ]
    strip = Image.new("RGB", (W, H * len(sample_scenes)))
    for i, sf in enumerate(sample_scenes):
        strip.paste(sf, (0, i * H))
    master_palette = strip.convert("P", palette=Image.Palette.ADAPTIVE, colors=96)
    pal_frames = [f.quantize(palette=master_palette, dither=Image.Dither.NONE) for f in frames]
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    pal_frames[0].save(
        OUT_PATH,
        save_all=True,
        append_images=pal_frames[1:],
        duration=durations,
        loop=0,
        optimize=True,
    )
    size_kb = OUT_PATH.stat().st_size / 1024
    print(f"Wrote {OUT_PATH} ({len(frames)} frames, {size_kb:.1f} KB)")


if __name__ == "__main__":
    main()
