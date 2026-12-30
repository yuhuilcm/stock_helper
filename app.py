from __future__ import annotations

import ctypes
from datetime import date, datetime
import json
import re
from pathlib import Path
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any
import webbrowser

from article_client import fetch_article_summary
from tracking_client import SelectionTracker, TrackingPick, TrackingReport
from news_client import NewsItem, fetch_all
from paths import DATA_DIR, RESOURCE_DIR
from premarket_client import PremarketQuote, fetch_board
from screening_client import STRATEGIES
from stock_client import StockQuote, fetch_stock, fetch_stocks


BASE_DIR = RESOURCE_DIR
CONFIG_PATH = RESOURCE_DIR / "config.json"
WATCHLIST_PATH = DATA_DIR / "watchlist.json"
ALERTS_PATH = WATCHLIST_PATH.with_name("alerts.json")
PATROL_POOL_PATH = WATCHLIST_PATH.with_name("patrol_pool.json")
STOCK_PLANS_PATH = WATCHLIST_PATH.with_name("stock_plans.json")
SECTOR_VIEWS = {"昨日ETF": "昨日跟踪", "今日板块": "今日候选", "历史统计": "历史统计"}
MINI_KEY_COLOR = "#010203"


FONT_FAMILY = "Microsoft YaHei UI"
UI_BG = "#F3F5F9"
UI_CARD = "#FFFFFF"
UI_SUBTLE = "#F8FAFC"
UI_BORDER = "#E2E8F0"
UI_TEXT = "#0F172A"
UI_MUTED = "#64748B"
UI_PRIMARY = "#2563EB"
UI_PRIMARY_DARK = "#1D4ED8"
UI_PRIMARY_SOFT = "#EFF6FF"
UI_UP = "#DC2626"
UI_DOWN = "#16A34A"

BUTTON_PALETTES = {
    "primary": ("#2563EB", "#FFFFFF", "#1D4ED8", "#1E40AF"),
    "secondary": ("#F1F5F9", "#334155", "#E2E8F0", "#CBD5E1"),
    "ghost": ("#FFFFFF", "#475569", "#F1F5F9", "#E2E8F0"),
    "danger": ("#FEF2F2", "#DC2626", "#FEE2E2", "#FECACA"),
    "dark": ("#1E293B", "#E2E8F0", "#334155", "#475569"),
}


class ThemedButton(tk.Button):
    """禁用态自动置灰、恢复态自动还原主题背景色的扁平按钮。"""

    def configure(self, cnf=None, **kw):
        state = kw.get("state")
        if isinstance(cnf, dict) and "state" in cnf:
            state = cnf["state"]
        result = super().configure(cnf, **kw)
        palette = getattr(self, "_ui_palette", None)
        if palette is not None:
            if str(super().cget("state")) == "disabled":
                super().configure(bg="#E2E8F0")
            elif state is not None:
                super().configure(bg=palette[0])
        return result

    config = configure


def styled_button(
    parent: tk.Misc,
    text: str,
    command,
    kind: str = "secondary",
    small: bool = False,
) -> tk.Button:
    bg, fg, hover_bg, active_bg = BUTTON_PALETTES.get(kind, BUTTON_PALETTES["secondary"])
    button = ThemedButton(
        parent,
        text=text,
        command=command,
        font=(FONT_FAMILY, 9, "bold" if kind == "primary" else "normal"),
        fg=fg,
        bg=bg,
        activeforeground=fg,
        activebackground=active_bg,
        disabledforeground="#94A3B8",
        relief="flat",
        bd=0,
        highlightthickness=0,
        cursor="hand2",
        padx=12 if small else 16,
        pady=4 if small else 7,
    )
    button._ui_palette = (bg, hover_bg)  # type: ignore[attr-defined]

    def on_enter(_event=None):
        if str(button.cget("state")) != "disabled":
            button.configure(bg=hover_bg)

    def on_leave(_event=None):
        button.configure(bg=bg)

    button.bind("<Enter>", on_enter)
    button.bind("<Leave>", on_leave)
    return button


def wrap_label(label: tk.Label, minimum: int = 160) -> None:
    label.bind(
        "<Configure>",
        lambda event: label.configure(wraplength=max(event.width - 6, minimum)),
    )


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as file:
        config = json.load(file)

    refresh_minutes = config.get("refresh_minutes", 10)
    timeout = config.get("request_timeout_seconds", 20)
    quote_refresh_seconds = config.get("quote_refresh_seconds", 1)
    limit = config.get("max_items_per_category", 40)
    if not isinstance(refresh_minutes, (int, float)) or not 1 <= refresh_minutes <= 1440:
        raise ValueError("refresh_minutes 必须是 1 到 1440 之间的数字")
    if not isinstance(timeout, int) or not 5 <= timeout <= 120:
        raise ValueError("request_timeout_seconds 必须是 5 到 120 之间的整数")
    if not isinstance(quote_refresh_seconds, int) or not 1 <= quote_refresh_seconds <= 300:
        raise ValueError("quote_refresh_seconds 必须是 1 到 300 之间的整数")
    if not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("max_items_per_category 必须是 1 到 100 之间的整数")

    feeds = config.get("feeds")
    if not isinstance(feeds, list) or not feeds:
        raise ValueError("feeds 至少需要配置一个新闻分类")
    categories: set[str] = set()
    for feed in feeds:
        if not isinstance(feed, dict):
            raise ValueError("每个新闻分类都必须是 JSON 对象")
        category = str(feed.get("category", "")).strip()
        if not category or category in categories:
            raise ValueError("新闻分类名称不能为空或重复")
        if not str(feed.get("url", "")).strip() and not str(feed.get("query", "")).strip():
            raise ValueError(f"分类“{category}”必须配置 query 或 url")
        categories.add(category)

    config["refresh_minutes"] = refresh_minutes
    config["request_timeout_seconds"] = timeout
    config["quote_refresh_seconds"] = quote_refresh_seconds
    config["max_items_per_category"] = limit
    return config


def format_price(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:.3f}".rstrip("0").rstrip(".")


def format_percent(value: float | None, signed: bool = True) -> str:
    if value is None:
        return "—"
    return f"{value:+.2f}%" if signed else f"{value:.2f}%"


def format_large_number(value: float | None) -> str:
    if value is None:
        return "—"
    absolute = abs(value)
    if absolute >= 1_0000_0000_0000:
        return f"{value / 1_0000_0000_0000:.2f} 万亿"
    if absolute >= 1_0000_0000:
        return f"{value / 1_0000_0000:.2f} 亿"
    if absolute >= 1_0000:
        return f"{value / 1_0000:.2f} 万"
    return f"{value:.0f}"


import math
import tkinter.font as tkfont

FONT_FAMILY = "Microsoft YaHei UI"
MONO_FAMILY = "Consolas"
UI_BG = "#0D121A"
UI_CARD = "#131A25"
UI_SUBTLE = "#182230"
UI_BORDER = "#232F42"
UI_TEXT = "#E8EEF7"
UI_MUTED = "#8E9EB5"
UI_PRIMARY = "#2478E5"
UI_PRIMARY_DARK = "#4DA3FF"
UI_PRIMARY_SOFT = "#152C4B"
UI_UP = "#F6465D"
UI_DOWN = "#14C88A"

SIDEBAR_BG = "#090D14"
SIDEBAR_HOVER = "#141D2B"
SIDEBAR_ACTIVE = "#17273E"
SIDEBAR_ACCENT = "#2D8CF0"
SIDEBAR_TEXT = "#C7D3E3"
SIDEBAR_MUTED = "#72839C"
SIDEBAR_LINE = "#182131"

BUTTON_PALETTES = {
    "primary": (UI_PRIMARY, "#FFFFFF", "#3A8FF2", "#1B63C4"),
    "secondary": ("#1B2534", "#D5E0F0", "#253248", "#1E2A3D"),
    "ghost": (UI_CARD, "#9FB0C8", "#1F2B3E", "#182230"),
    "danger": ("#2B1921", "#FF7585", "#3B212D", "#492834"),
}


def _hex_rgb(value: str) -> tuple[int, int, int]:
    value = value.lstrip("#")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def _lerp_color(c1: str, c2: str, t: float) -> str:
    r1, g1, b1 = _hex_rgb(c1)
    r2, g2, b2 = _hex_rgb(c2)
    return "#{:02X}{:02X}{:02X}".format(
        round(r1 + (r2 - r1) * t),
        round(g1 + (g2 - g1) * t),
        round(b1 + (b2 - b1) * t),
    )


def rounded_points(x0: float, y0: float, x1: float, y1: float, r: float) -> list[float]:
    r = max(0.0, min(r, (x1 - x0) / 2.0, (y1 - y0) / 2.0))
    if r <= 0.5:
        return [x0, y0, x1, y0, x1, y1, x0, y1]
    pts: list[float] = []
    corners = (
        (x1 - r, y0 + r, -90, 0),
        (x1 - r, y1 - r, 0, 90),
        (x0 + r, y1 - r, 90, 180),
        (x0 + r, y0 + r, 180, 270),
    )
    for cx, cy, a0, a1 in corners:
        for i in range(7):
            angle = math.radians(a0 + (a1 - a0) * i / 6.0)
            pts.extend((round(cx + r * math.cos(angle), 2), round(cy + r * math.sin(angle), 2)))
    return pts


def draw_round_rect(canvas: tk.Canvas, x0, y0, x1, y1, r, fill, outline="", width=1, tags=()):
    return canvas.create_polygon(
        rounded_points(x0, y0, x1, y1, r),
        smooth=False,
        fill=fill,
        outline=outline,
        width=width,
        tags=tags,
    )


def draw_icon(canvas: tk.Canvas, name: str, cx: float, cy: float, color: str, size: float = 18, lw: float = 1.6) -> None:
    s = size / 2.0

    def line(pts, width=lw):
        canvas.create_line(*[v for p in pts for v in (cx + p[0] * s, cy + p[1] * s)], fill=color, width=width, capstyle="round", joinstyle="round")

    def oval(x0, y0, x1, y1, width=lw):
        canvas.create_oval(cx + x0 * s, cy + y0 * s, cx + x1 * s, cy + y1 * s, outline=color, width=width)

    if name == "news":
        line([(-0.8, -0.8), (0.55, -0.8), (0.8, -0.55), (0.8, 0.8), (-0.8, 0.8), (-0.8, -0.8)])
        line([(-0.45, -0.35), (0.45, -0.35)])
        line([(-0.45, 0.05), (0.45, 0.05)])
        line([(-0.45, 0.45), (0.2, 0.45)])
    elif name == "chart":
        line([(-0.85, 0.85), (-0.85, -0.85)])
        line([(-0.85, 0.85), (0.85, 0.85)])
        line([(-0.55, 0.35), (-0.1, -0.15), (0.2, 0.1), (0.72, -0.55)])
    elif name == "globe":
        oval(-0.85, -0.85, 0.85, 0.85)
        oval(-0.4, -0.85, 0.4, 0.85)
        line([(-0.82, 0), (0.82, 0)])
    elif name == "search":
        oval(-0.8, -0.8, 0.35, 0.35)
        line([(0.2, 0.2), (0.8, 0.8)], width=lw + 0.2)
    elif name == "star":
        pts = []
        for i in range(10):
            r = 0.88 if i % 2 == 0 else 0.38
            a = math.radians(-90 + i * 36)
            pts.extend((cx + r * s * math.cos(a), cy + r * s * math.sin(a)))
        canvas.create_polygon(pts, outline=color, fill="", width=lw, joinstyle="round")
    elif name == "clock":
        oval(-0.85, -0.85, 0.85, 0.85)
        line([(0, -0.5), (0, 0), (0.42, 0.25)])
    elif name == "grid":
        for gx in (-0.85, 0.1):
            for gy in (-0.85, 0.1):
                canvas.create_rectangle(cx + gx * s, cy + gy * s, cx + (gx + 0.75) * s, cy + (gy + 0.75) * s, outline=color, width=lw)
    elif name == "bell":
        line([(-0.8, 0.5), (-0.55, 0.15), (-0.55, -0.25), (-0.35, -0.65), (0, -0.8), (0.35, -0.65), (0.55, -0.25), (0.55, 0.15), (0.8, 0.5), (-0.8, 0.5)])
        line([(-0.2, 0.75), (0.2, 0.75)], width=lw + 0.2)
    elif name == "funnel":
        line([(-0.85, -0.75), (0.85, -0.75), (0.25, 0.05), (0.25, 0.8), (-0.25, 0.8), (-0.25, 0.05), (-0.85, -0.75)])
    elif name == "layers":
        line([(0, -0.85), (0.85, -0.4), (0, 0.05), (-0.85, -0.4), (0, -0.85)])
        line([(-0.85, 0.05), (0, 0.5), (0.85, 0.05)])
        line([(-0.85, 0.45), (0, 0.9), (0.85, 0.45)])
    elif name == "mini":
        line([(-0.85, -0.65), (0.85, -0.65), (0.85, 0.65), (-0.85, 0.65), (-0.85, -0.65)])
        line([(-0.85, -0.25), (0.85, -0.25)], width=lw)
        line([(-0.4, 0.2), (0.4, 0.2)], width=lw)
    elif name == "help":
        oval(-0.85, -0.85, 0.85, 0.85)
        canvas.create_text(cx, cy + 0.5, text="?", fill=color, font=(FONT_FAMILY, max(7, int(size * 0.5)), "bold"))
    elif name == "refresh":
        end_deg = 350.0
        canvas.create_arc(cx - 0.78 * s, cy - 0.78 * s, cx + 0.78 * s, cy + 0.78 * s, start=65, extent=285, style="arc", outline=color, width=lw)
        r = 0.78 * s
        th = math.radians(end_deg)
        ex, ey = cx + r * math.cos(th), cy - r * math.sin(th)
        tx, ty = -math.sin(th), -math.cos(th)
        nx, ny = -ty, tx
        tip = (ex + tx * 4.2, ey + ty * 4.2)
        left = (ex + nx * 3.2, ey + ny * 3.2)
        right = (ex - nx * 3.2, ey - ny * 3.2)
        canvas.create_polygon(tip[0], tip[1], left[0], left[1], right[0], right[1], fill=color, outline=color, joinstyle="round")
    elif name == "link":
        line([(-0.35, 0.85), (0.85, -0.35)])
        line([(0.15, -0.35), (0.85, -0.35), (0.85, 0.35)])
        line([(-0.85, -0.2), (-0.85, 0.85), (-0.2, 0.85)], width=lw)
    elif name == "copy":
        draw_round_rect(canvas, cx - 0.35 * s, cy - 0.75 * s, cx + 0.85 * s, cy + 0.45 * s, 2, "", outline=color, width=lw)
        draw_round_rect(canvas, cx - 0.85 * s, cy - 0.3 * s, cx + 0.35 * s, cy + 0.85 * s, 2, SIDEBAR_BG if color == SIDEBAR_ACCENT else UI_CARD, outline=color, width=lw)
    else:
        oval(-0.7, -0.7, 0.7, 0.7)


class RoundedButton(tk.Canvas):
    """深色扁平按钮：兼容 configure(text=..., state=...) 与 cget。"""

    PALETTES = {
        "primary": {
            "bg": "#1E6FD9", "fg": "#FFFFFF", "hover": "#2D8CF0", "press": "#1A5FC0",
            "border": "#1E6FD9", "hover_border": "#2D8CF0",
            "dis_bg": "#18212E", "dis_fg": "#55637A", "dis_border": "#232F42",
        },
        "secondary": {
            "bg": "#1B2534", "fg": "#D5E0F0", "hover": "#253248", "press": "#1E2A3D",
            "border": "#2D3A4F", "hover_border": "#425573",
            "dis_bg": "#161D28", "dis_fg": "#55637A", "dis_border": "#202A3A",
        },
        "ghost": {
            "bg": "#131A25", "fg": "#9FB0C8", "hover": "#1F2B3E", "press": "#182230",
            "border": "#131A25", "hover_border": "#2D3A4F",
            "dis_bg": "#131A25", "dis_fg": "#55637A", "dis_border": "#131A25",
        },
        "danger": {
            "bg": "#2B1921", "fg": "#FF7585", "hover": "#3B212D", "press": "#492834",
            "border": "#512B38", "hover_border": "#7A3B4C",
            "dis_bg": "#161D28", "dis_fg": "#55637A", "dis_border": "#202A3A",
        },
    }

    def __init__(self, master: tk.Misc, text: str, command=None, kind: str = "secondary", small: bool = False, icon: str | None = None, bg: str | None = None, height: int | None = None):
        try:
            parent_bg = bg or master.cget("bg")
        except tk.TclError:
            parent_bg = UI_CARD
        self._kind = kind if kind in self.PALETTES else "secondary"
        self._small = small
        self._text = text
        self._command = command
        self._state = "normal"
        self._hover = False
        self._pressed = False
        self._icon = icon
        self._parent_bg = parent_bg
        self._font = tkfont.Font(family=FONT_FAMILY, size=9 if small else 10, weight="bold" if kind == "primary" else "normal")
        self._h = height or (29 if small else 34)
        self._anim_job = None
        self._bg_current = self._target_colors()[0]
        super().__init__(master, width=self._calc_width(), height=self._h, bg=parent_bg, highlightthickness=0, bd=0, cursor="hand2")
        self.bind("<Configure>", lambda _e: self._redraw())
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self._redraw()

    def _calc_width(self) -> int:
        icon_w = 30 if self._icon else 0
        pad = 12 if self._small else 16
        return max(54, int(self._font.measure(self._text)) + pad * 2 + icon_w)

    def configure(self, cnf=None, **kw):
        opts = {}
        if isinstance(cnf, dict):
            opts.update(cnf)
        opts.update(kw)
        changed = False
        if "text" in opts:
            self._text = str(opts.pop("text"))
            changed = True
        if "state" in opts:
            self._state = str(opts.pop("state"))
            changed = True
        if opts:
            super().configure(opts)
        if changed:
            self._bg_current = self._target_colors()[0]
            self._hover = False
            self._pressed = False
            tk.Canvas.configure(self, width=self._calc_width(), cursor="arrow" if self._state == "disabled" else "hand2")
            self._redraw()
        return None if changed or opts else {"text": self._text, "state": self._state}

    config = configure

    def cget(self, key):
        if key == "text":
            return self._text
        if key == "state":
            return self._state
        return super().cget(key)

    def _target_colors(self):
        p = self.PALETTES[self._kind]
        if self._state == "disabled":
            bg = self._parent_bg if self._kind == "ghost" else p["dis_bg"]
            bd = self._parent_bg if self._kind == "ghost" else p["dis_border"]
            return bg, bd, p["dis_fg"]
        if self._pressed:
            return p["press"], p["border"], p["fg"]
        if self._hover:
            return p["hover"], p["hover_border"], p["fg"]
        bg = self._parent_bg if self._kind == "ghost" else p["bg"]
        bd = self._parent_bg if self._kind == "ghost" else p["border"]
        return bg, bd, p["fg"]

    def _animate_to(self, target_bg, target_border, steps=3):
        if self._anim_job is not None:
            try:
                self.after_cancel(self._anim_job)
            except tk.TclError:
                pass
            self._anim_job = None
        start_bg, start_border, fg = self._bg_current, target_border, self._target_colors()[2]

        def tick(i):
            if not self.winfo_exists():
                return
            t = i / steps
            self._bg_current = _lerp_color(start_bg, target_bg, t)
            self._redraw(target_border, fg)
            if i < steps:
                self._anim_job = self.after(22, lambda: tick(i + 1))
            else:
                self._anim_job = None

        tick(1)

    def _redraw(self, border_color=None, fg_color=None):
        if not self.winfo_exists():
            return
        bg, border, fg = self._target_colors()
        if border_color is not None:
            border = border_color
        if fg_color is not None:
            fg = fg_color
        self._bg_current = bg
        self.delete("all")
        w = max(self.winfo_width(), int(self.cget("width")))
        h = max(self.winfo_height(), int(self.cget("height")))
        draw_round_rect(self, 0.5, 0.5, w - 0.5, h - 0.5, 5, bg, outline=border, width=1)
        if self._icon:
            draw_icon(self, self._icon, 18 if not self._small else 17, h / 2.0, fg, size=13 if self._small else 14, lw=1.5)
            self.create_text(32 if not self._small else 30, h / 2.0, text=self._text, font=self._font, fill=fg, anchor="w")
        else:
            self.create_text(w / 2.0, h / 2.0, text=self._text, font=self._font, fill=fg, anchor="center")

    def _on_enter(self, _event=None):
        self._hover = True
        if self._state != "disabled":
            bg, border, _ = self._target_colors()
            self._animate_to(bg, border)

    def _on_leave(self, _event=None):
        self._hover = False
        self._pressed = False
        if self._state != "disabled":
            bg, border, _ = self._target_colors()
            self._animate_to(bg, border)

    def _on_press(self, _event=None):
        if self._state == "disabled":
            return
        self.focus_set()
        self._pressed = True
        bg, border, fg = self._target_colors()
        self._bg_current = bg
        self._redraw(border, fg)

    def _on_release(self, event=None):
        if self._state == "disabled":
            return
        was_pressed = self._pressed
        self._pressed = False
        bg, border, fg = self._target_colors()
        self._bg_current = bg
        self._redraw(border, fg)
        if was_pressed and event is not None and 0 <= event.x <= self.winfo_width() and 0 <= event.y <= self.winfo_height():
            if self._command is not None:
                self._command()


class ToggleSwitch(tk.Canvas):
    """深色侧栏用的圆角滑动开关。"""

    def __init__(self, master: tk.Misc, variable: tk.BooleanVar, command=None, bg: str = SIDEBAR_BG):
        super().__init__(master, width=40, height=22, bg=bg, highlightthickness=0, bd=0, cursor="hand2")
        self.variable = variable
        self._command = command
        self._knob_x = 29.0 if variable.get() else 11.0
        self._anim_job = None
        self.bind("<Button-1>", self._on_click)
        self.variable.trace_add("write", lambda *_: self._animate())
        self._draw()

    def _draw(self):
        if not self.winfo_exists():
            return
        on = bool(self.variable.get())
        track = "#2478E5" if on else "#2B384C"
        self.delete("all")
        draw_round_rect(self, 1, 1, 39, 21, 10, track, outline="", width=0)
        self.create_oval(self._knob_x - 8, 3, self._knob_x + 8, 19, fill="#FFFFFF", outline="")

    def _animate(self):
        target = 29.0 if self.variable.get() else 11.0
        if self._anim_job is not None:
            try:
                self.after_cancel(self._anim_job)
            except tk.TclError:
                pass

        def step(i):
            if not self.winfo_exists():
                return
            self._knob_x += (target - self._knob_x) * 0.45
            if abs(target - self._knob_x) < 0.4 or i >= 8:
                self._knob_x = target
                self._draw()
                return
            self._draw()
            self._anim_job = self.after(16, lambda: step(i + 1))

        step(1)

    def _on_click(self, _event=None):
        self.variable.set(not bool(self.variable.get()))
        if self._command is not None:
            self._command()

    def configure(self, cnf=None, **kw):
        if isinstance(cnf, dict):
            kw = {**cnf, **kw}
        kw.pop("text", None)
        if kw:
            super().configure(kw)

    config = configure

    def cget(self, key):
        if key == "text":
            return "自动刷新"
        return super().cget(key)


class NavItem(tk.Canvas):
    """专业终端侧边栏导航：扁平选中块 + 左侧高亮条 + 图标 + 徽标。"""

    def __init__(self, master: tk.Misc, text: str, icon: str, command, badge: str = ""):
        super().__init__(master, height=40, bg=SIDEBAR_BG, highlightthickness=0, bd=0, cursor="hand2")
        self._text = text
        self._icon = icon
        self._badge = badge
        self._command = command
        self._active = False
        self._hover = False
        self._font = tkfont.Font(family=FONT_FAMILY, size=10, weight="normal")
        self._bold_font = tkfont.Font(family=FONT_FAMILY, size=10, weight="bold")
        self._badge_font = tkfont.Font(family=MONO_FAMILY, size=9, weight="bold")
        self.bind("<Configure>", lambda _e: self._redraw())
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_click)

    def set_active(self, flag: bool):
        flag = bool(flag)
        if flag != self._active:
            self._active = flag
            self._redraw()

    def set_badge(self, text: str):
        if str(text) != self._badge:
            self._badge = str(text)
            self._redraw()

    def configure(self, cnf=None, **kw):
        if isinstance(cnf, dict):
            kw = {**cnf, **kw}
        if "text" in kw:
            self._text = str(kw.pop("text"))
        super().configure(kw)
        self._redraw()

    config = configure

    def cget(self, key):
        if key == "text":
            return self._text
        return super().cget(key)

    def _redraw(self):
        if not self.winfo_exists():
            return
        self.delete("all")
        w = max(self.winfo_width(), 140)
        h = max(self.winfo_height(), 40)
        bg = SIDEBAR_ACTIVE if self._active else (SIDEBAR_HOVER if self._hover else SIDEBAR_BG)
        if bg != SIDEBAR_BG:
            self.create_rectangle(0, 0, w, h, fill=bg, outline="")
        if self._active:
            self.create_rectangle(0, 7, 3, h - 7, fill=SIDEBAR_ACCENT, outline="")
        icon_color = SIDEBAR_ACCENT if self._active else (SIDEBAR_TEXT if self._hover else SIDEBAR_MUTED)
        draw_icon(self, self._icon, 22, h / 2.0, icon_color, size=16, lw=1.6)
        text_color = "#FFFFFF" if self._active else (SIDEBAR_TEXT if self._hover else "#B7C5D8")
        self.create_text(42, h / 2.0, text=self._text, font=self._bold_font if self._active else self._font, fill=text_color, anchor="w")
        if self._badge:
            if self._active:
                bw = max(22, self._badge_font.measure(self._badge) + 10)
                bx1 = w - 12
                bx0 = bx1 - bw
                draw_round_rect(self, bx0, h / 2.0 - 9, bx1, h / 2.0 + 9, 4, "#1F3D63", outline="", width=0)
                self.create_text((bx0 + bx1) / 2.0, h / 2.0 + 0.5, text=self._badge, font=self._badge_font, fill="#7CC4FF", anchor="center")
            else:
                self.create_text(w - 12, h / 2.0, text=self._badge, font=self._badge_font, fill=SIDEBAR_MUTED, anchor="e")

    def _on_enter(self, _event=None):
        self._hover = True
        self._redraw()

    def _on_leave(self, _event=None):
        self._hover = False
        self._redraw()

    def _on_click(self, _event=None):
        self.focus_set()
        if self._command is not None:
            self._command()


def wrap_text_px(text: str, font: tkfont.Font, max_width: int, max_lines: int = 2) -> list[str]:
    import re as _re

    max_width = max(60, int(max_width))
    tokens = _re.findall(r"[A-Za-z0-9_.:/+%\-]+|\s+|.", text or "")
    lines: list[str] = []
    cur = ""
    truncated = False
    for tok in tokens:
        if tok.isspace():
            if cur and not cur.endswith(" "):
                cur += " "
            continue
        if font.measure(cur + tok) <= max_width:
            cur += tok
            continue
        if cur.strip():
            lines.append(cur.strip())
        if len(lines) >= max_lines:
            truncated = True
            break
        if font.measure(tok) > max_width:
            piece = ""
            for ch in tok:
                if font.measure(piece + ch) > max_width:
                    lines.append(piece)
                    piece = ch
                    if len(lines) >= max_lines:
                        truncated = True
                        break
                else:
                    piece += ch
            if truncated:
                break
            cur = piece
        else:
            cur = tok
    if not truncated and cur.strip() and len(lines) < max_lines:
        lines.append(cur.strip())
    if truncated and lines:
        last = lines[-1].rstrip()
        while last and font.measure(last + "…") > max_width:
            last = last[:-1]
        lines[-1] = (last + "…") if last else "…"
    return lines or [""]


class NewsFeedView(tk.Frame):
    """自绘卡片新闻流：接口兼容原 ttk.Treeview 在本模块中的全部调用方式。"""

    def __init__(self, master: tk.Misc, category: str):
        super().__init__(master, bg=UI_BG, highlightthickness=0, bd=0)
        self.category = category
        self.canvas = tk.Canvas(self, bg=UI_BG, highlightthickness=0, bd=0, cursor="arrow", takefocus=1)
        self.canvas.pack(fill="both", expand=True)
        self._items: list[dict[str, Any]] = []
        self._by_iid: dict[str, dict[str, Any]] = {}
        self._selected: list[str] = []
        self._focus_iid = ""
        self._hover_iid = ""
        self._offset = 0
        self._slots: list[tuple[str, int, int, int]] = []
        self._total_h = 0
        self._select_cbs: list = []
        self._drag_y0 = 0
        self._drag_off0 = 0
        self._dragging_thumb = False
        self._title_font = tkfont.Font(family=FONT_FAMILY, size=11, weight="normal")
        self._title_sel_font = tkfont.Font(family=FONT_FAMILY, size=11, weight="bold")
        self._meta_font = tkfont.Font(family=FONT_FAMILY, size=9)
        self._pill_font = tkfont.Font(family=FONT_FAMILY, size=9, weight="bold")

        c = self.canvas
        c.bind("<Configure>", lambda _e: self._redraw())
        c.bind("<Motion>", self._on_motion)
        c.bind("<Leave>", self._on_leave)
        c.bind("<Button-1>", self._on_click)
        c.bind("<B1-Motion>", self._on_drag)
        c.bind("<ButtonRelease-1>", self._on_release)
        c.bind("<MouseWheel>", self._on_wheel)
        c.bind("<Up>", lambda _e: self._move_selection(-1))
        c.bind("<Down>", lambda _e: self._move_selection(1))

    # ---- Treeview 兼容接口 ----
    def insert(self, parent, index="end", iid=None, values=(), tags=()):
        iid = str(iid if iid is not None else len(self._items))
        record = {"iid": iid, "values": tuple(values), "tags": tuple(tags or ()), "lines": None}
        if index == "end" or not isinstance(index, int):
            self._items.append(record)
        else:
            self._items.insert(index, record)
        self._by_iid[iid] = record
        return iid

    def delete(self, *items):
        ids = {str(i) for i in items}
        if not ids:
            return
        self._items = [r for r in self._items if r["iid"] not in ids]
        self._by_iid = {r["iid"]: r for r in self._items}
        removed_sel = [s for s in self._selected if s in ids]
        self._selected = [s for s in self._selected if s not in ids]
        if self._focus_iid in ids:
            self._focus_iid = ""
        self._hover_iid = ""
        self._clamp_offset()
        self._redraw()
        if removed_sel:
            self._notify_select()

    def get_children(self, item=""):
        return tuple(r["iid"] for r in self._items)

    def selection(self):
        return tuple(self._selected)

    def selection_set(self, *items):
        flat: list[str] = []
        for it in items:
            if isinstance(it, (list, tuple)):
                flat.extend(str(x) for x in it)
            else:
                flat.append(str(it))
        valid = [i for i in flat if i in self._by_iid]
        if valid != self._selected:
            self._selected = valid[:1]
            if self._selected:
                self._focus_iid = self._selected[0]
            self._redraw()
            self._notify_select()

    def focus(self, item=None):
        if item is None:
            return self._focus_iid
        item = str(item)
        if item in self._by_iid:
            self._focus_iid = item
        return None

    def see(self, item):
        item = str(item)
        self.update_idletasks()
        view_h = max(self.canvas.winfo_height(), 100)
        for iid, top, bottom, _ in self._slots:
            if iid == item:
                if top < self._offset:
                    self._offset = top
                elif bottom > self._offset + view_h:
                    self._offset = bottom - view_h
                self._clamp_offset()
                self._redraw()
                return

    def yview(self, *args):
        if not args:
            total = max(1, self._total_h)
            h = max(1, self.canvas.winfo_height())
            return (self._offset / total, min(1.0, (self._offset + h) / total))
        if args[0] == "moveto":
            self._offset = float(args[1]) * max(0, self._total_h - self.canvas.winfo_height())
        elif args[0] == "scroll":
            amount = int(args[1])
            step = max(40, self.canvas.winfo_height() // 4) if args[2] == "pages" else 48
            self._offset += amount * step
        self._clamp_offset()
        self._redraw()

    def tag_configure(self, *args, **kwargs):
        return None

    def heading(self, *args, **kwargs):
        return None

    def column(self, *args, **kwargs):
        return None

    def configure(self, cnf=None, **kw):
        kw.pop("yscrollcommand", None)
        kw.pop("xscrollcommand", None)
        if kw:
            super().configure(cnf, **kw)
        else:
            return None

    config = configure

    def bind(self, sequence=None, func=None, add=None):
        if sequence == "<<TreeviewSelect>>":
            if func is not None:
                self._select_cbs.append(func)
            return None
        if sequence in {"<Double-1>", "<Return>", "<Button-3>"}:
            return self.canvas.bind(sequence, func, add)
        return super().bind(sequence, func, add)

    def _forward_key(self, event):
        for cb in list(getattr(self, "_key_cbs", [])):
            cb(event)

    def _forward_double(self, event):
        return None

    # ---- 内部绘制与事件 ----
    def _notify_select(self):
        for cb in self._select_cbs:
            cb(None)

    def _layout(self):
        w = max(self.canvas.winfo_width(), 200)
        card_w = max(120, w - 28)
        gap = 8
        y = 10
        slots = []
        max_tw = card_w - 32
        for r in self._items:
            if r["lines"] is None or r.get("_wrap_w") != max_tw:
                r["lines"] = wrap_text_px(str(r["values"][2] if len(r["values"]) > 2 else ""), self._title_font, max_tw, max_lines=2)
                r["_wrap_w"] = max_tw
            lines = r["lines"]
            h = 76 + (len(lines) - 1) * 24
            slots.append((r["iid"], y, y + h, card_w))
            r["_top"] = y
            r["_h"] = h
            y += h + gap
        self._slots = slots
        self._total_h = y + 6 if slots else 0

    def _clamp_offset(self):
        self.update_idletasks()
        view_h = self.canvas.winfo_height()
        max_off = max(0, self._total_h - view_h)
        self._offset = max(0, min(self._offset, max_off))

    def _redraw(self):
        if not self.canvas.winfo_exists():
            return
        c = self.canvas
        self._layout()
        self._clamp_offset()
        c.delete("all")
        w = max(c.winfo_width(), 200)
        h = max(c.winfo_height(), 100)
        if not self._items:
            draw_icon(c, "news", w / 2, h / 2 - 32, "#94A3B8", size=34, lw=1.4)
            c.create_text(w / 2, h / 2 + 8, text="当前列表暂无内容", font=(FONT_FAMILY, 10, "bold"), fill=UI_MUTED)
            c.create_text(w / 2, h / 2 + 32, text="可点击右上角“立即刷新”或调整筛选条件", font=(FONT_FAMILY, 9), fill="#64748B")
            return
        for r in self._items:
            y = r["_top"] - self._offset
            ch = r["_h"]
            if y + ch < 0 or y > h:
                continue
            iid = r["iid"]
            x0, x1 = 14, w - 14
            selected = iid in self._selected
            hovered = iid == self._hover_iid
            fill = UI_PRIMARY_SOFT if selected else ("#172231" if hovered else "#121A26")
            outline = UI_PRIMARY if selected else ("#2D3E57" if hovered else "#1E2A3B")
            draw_round_rect(c, x0, y, x1, y + ch, 4, fill, outline=outline, width=1.5 if selected else 1)
            if selected:
                draw_round_rect(c, x0, y + 12, x0 + 4, y + ch - 12, 2, UI_PRIMARY, outline="", width=0)
            values = r["values"]
            published = str(values[0]) if len(values) > 0 else ""
            source = str(values[1]) if len(values) > 1 else ""
            # 来源与时间：纯文字标签，避免重复胶囊徽章堆砌
            c.create_text(x0 + 16, y + 22, text=source, font=self._pill_font, fill="#7CC4FF" if selected else "#9FB0C8", anchor="w")
            c.create_text(x1 - 16, y + 22, text=published, font=self._meta_font, fill=UI_MUTED, anchor="e")
            # 标题（逐行精确行距，选中项加粗）
            tfont = self._title_sel_font if selected else self._title_font
            for idx, line in enumerate(r["lines"]):
                c.create_text(x0 + 16, y + 43 + idx * 24, text=line, font=tfont, fill=UI_TEXT, anchor="nw")

        # 极简滚动条
        view_h = h
        if self._total_h > view_h:
            track_h = view_h - 16
            thumb_h = max(32, track_h * view_h / self._total_h)
            max_off = self._total_h - view_h
            thumb_y = 8 + (track_h - thumb_h) * (self._offset / max_off if max_off else 0)
            self._thumb_geom = (w - 9, thumb_y, w - 4, thumb_y + thumb_h)
            draw_round_rect(c, w - 9, thumb_y, w - 4, thumb_y + thumb_h, 3, "#4A6280" if self._dragging_thumb else "#2E3D54", outline="", width=0)
        else:
            self._thumb_geom = None

    def identify_row(self, y):
        cy = y + self._offset
        for iid, top, bottom, _ in self._slots:
            if top <= cy < bottom:
                return iid
        return ""

    def _on_motion(self, event):
        if self._dragging_thumb:
            return
        iid = self.identify_row(event.y)
        if iid != self._hover_iid:
            self._hover_iid = iid
            self.canvas.configure(cursor="hand2" if iid else "arrow")
            self._redraw()

    def _on_leave(self, _event=None):
        if self._hover_iid:
            self._hover_iid = ""
            self._redraw()

    def _on_click(self, event):
        self.canvas.focus_set()
        tg = getattr(self, "_thumb_geom", None)
        if tg and tg[0] - 4 <= event.x <= tg[2] + 4:
            if tg[1] <= event.y <= tg[3]:
                self._dragging_thumb = True
                self._drag_y0 = event.y
                self._drag_off0 = self._offset
                return
        iid = self.identify_row(event.y)
        if iid:
            self.selection_set(iid)
            self.focus(iid)
            self.see(iid)

    def _on_drag(self, event):
        if not self._dragging_thumb:
            return
        view_h = max(1, self.canvas.winfo_height() - 16)
        max_off = max(1, self._total_h - self.canvas.winfo_height())
        thumb_h = max(32, view_h * self.canvas.winfo_height() / self._total_h)
        denom = max(1, view_h - thumb_h)
        self._offset = self._drag_off0 + (event.y - self._drag_y0) * (max_off / denom)
        self._clamp_offset()
        self._redraw()

    def _on_release(self, _event=None):
        self._dragging_thumb = False

    def _on_wheel(self, event):
        self._offset += int(-event.delta / 120.0) * 60
        self._clamp_offset()
        self._redraw()
        return "break"

    def _move_selection(self, delta: int):
        ids = [r["iid"] for r in self._items]
        if not ids:
            return
        cur = self._selected[0] if self._selected else ""
        idx = ids.index(cur) if cur in ids else -1
        idx = max(0, min(len(ids) - 1, idx + delta))
        self.selection_set(ids[idx])
        self.focus(ids[idx])
        self.see(ids[idx])


class FlatPanedWindow(tk.PanedWindow):
    """无把手无斜角的扁平横向分栏，兼容 ttk.Panedwindow 的 add(weight=) 与 sashpos()。"""

    def __init__(self, master, bg=UI_BG, sashwidth=14):
        super().__init__(
            master,
            orient="horizontal",
            bg=bg,
            sashwidth=sashwidth,
            sashpad=0,
            sashrelief="flat",
            bd=0,
            opaqueresize=True,
        )

    def add(self, child, **kw):
        weight = kw.pop("weight", 1)
        kw["stretch"] = "always" if weight else "never"
        kw.setdefault("sticky", "nsew")
        super().add(child, **kw)

    def sashpos(self, index, newpos=None):
        if newpos is None:
            try:
                return int(self.sash_coord(index)[0])
            except tk.TclError:
                return 0
        self.sash_place(index, int(newpos), 0)


MA_COLORS = {
    5: "#F0B90B",    # 金黄
    10: "#C084FC",   # 紫色
    20: "#38BDF8",   # 天蓝
    21: "#FF8A3D",   # 橙色
    30: "#60A5FA",   # 宝蓝
    34: "#F472B6",   # 粉红
    55: "#2DD4BF",   # 青碧
    60: "#94A3B8",   # 银灰
    120: "#E2E8F0",  # 亮白
    250: "#D97706",  # 铜棕
    610: "#818CF8",  # 靛蓝紫
}


MA_AVAILABLE_PERIODS = (5, 10, 20, 21, 30, 34, 55, 60, 120, 250, 610)


DEFAULT_MA_PERIODS = (5, 21, 34, 55)


def build_strict_chart_overlay(plan: dict) -> dict:
    se = sanitize_strict_exit(plan.get("strict_exit") or {}, plan)
    lines = []
    zones = []
    hs = float(se.get("hard_stop") or 0)
    if hs > 0:
        lines.append({
            "price": hs, "label": f"硬止损清仓 {hs:.3f}",
            "color": "#FF4D5E", "dash": (5, 2), "width": 1.6, "prio": 120,
        })
    for i, lv in enumerate(se.get("tp_levels") or []):
        if not lv.get("done"):
            pr = float(lv["price"])
            lines.append({
                "price": pr, "label": f"止盈T{i+1} {pr:.3f} 减{lv['cut']:.0f}点",
                "color": "#3DD68C", "dash": (4, 2), "width": 1.3, "prio": 110 - i * 3,
            })
    ep = float(se.get("entry_price") or 0)
    if ep > 0:
        lines.append({"price": ep, "label": f"成本基准 {ep:.3f}", "color": "#7CC4FF", "dash": (2, 2), "width": 1.0, "prio": 60})
    re_p = float(se.get("re_entry_price") or 0)
    if re_p > 0:
        lines.append({
            "price": re_p, "label": f"再入场 {re_p:.3f}",
            "color": "#A78BFA", "dash": (2, 3), "width": 1, "prio": 50,
        })
    for lv in (plan.get("levels") or [])[:2]:
        zl, zh = float(lv.get("zone_low") or 0), float(lv.get("zone_high") or 0)
        if zl > 0 and zh >= zl:
            zones.append({"low": zl, "high": zh, "fill": "#111C2C", "outline": "#243B5A",
                          "label": f"参考区 {zl:.3f}–{zh:.3f}", "color": "#8FA3C2", "cur": False})
    zones.sort(key=lambda z: z["low"])
    return {"lines": lines, "zones": zones}


def build_plan_chart_overlay(plan: dict) -> dict:
    """根据操作策略生成 K线/分时图叠加层：反抽区间底带 + 关键价位线（按优先级去重）。"""
    if not plan:
        return {"lines": [], "zones": []}
    se_ov = plan.get("strict_exit")
    if isinstance(se_ov, dict) and se_ov.get("enabled"):
        return build_strict_chart_overlay(plan)
    levels = list(plan.get("levels") or [])
    lines: list[dict] = []
    zones: list[dict] = []

    def near(a: float, b: float) -> bool:
        return abs(a - b) <= max(0.0008, abs(b) * 0.0012)

    stop_l = float(plan.get("stop_line") or 0)
    stop_r = float(plan.get("stop_cut_ratio") or (1.0 / 3.0))
    if stop_l > 0:
        cut_txt = "1/3" if abs(stop_r - 1 / 3) < 0.01 else f"{stop_r * 100:.0f}%"
        lines.append({
            "price": stop_l,
            "label": f"保命 {stop_l:.3f} 砍{cut_txt}",
            "color": "#FF4D5E", "dash": (4, 2), "width": 1.4, "prio": 100,
        })

    cur_idx = int(plan.get("active_level") or 0)
    cur_idx = max(0, min(len(levels) - 1, cur_idx)) if levels else 0

    # 先放当前档位的回落减仓线，再放站稳线，最后放其它档位参考线（同价位去重）
    ordered = []
    for i, lv in enumerate(levels):
        is_cur = (i == cur_idx)
        prio_base = 80 if is_cur else 40
        ordered.append((prio_base, i, is_cur, lv))
    ordered.sort(key=lambda t: -t[0])

    for prio, i, is_cur, lv in ordered:
        zl = float(lv.get("zone_low") or 0)
        zh = float(lv.get("zone_high") or zl)
        fb = float(lv.get("fallback_line") or 0)
        cp = float(lv.get("confirm_price") or zl)
        if zl > 0 and zh >= zl:
            zones.append({
                "low": zl, "high": zh,
                "fill": "#162A44" if is_cur else "#111C2C",
                "outline": "#3B82F6" if is_cur else "#2C4366",
                "label": f"{'当前' if is_cur else f'第{i+1}档'}反抽区 {zl:.3f}–{zh:.3f}",
                "color": "#7CC4FF" if is_cur else "#8FA3C2",
                "cur": is_cur,
            })
        # 回落减仓线：不与更高优先级的已有线或当前区间上下沿重复
        if fb > 0:
            dup = any(near(fb, ln["price"]) for ln in lines)
            if not dup and not is_cur:
                # 非当前档回落线若与当前反抽区边界重合（如0.85同时是1档下沿与2档回落线），跳过避免标签挤在一起
                for z in zones:
                    if z["cur"] and (near(fb, z["low"]) or near(fb, z["high"])):
                        dup = True
                        break
            if not dup:
                lines.append({
                    "price": fb,
                    "label": (f"回落减仓 {fb:.3f}" if is_cur else f"第{i+1}档回落 {fb:.3f}"),
                    "color": "#FFB020" if is_cur else "#B08A3E", "dash": (4, 3),
                    "width": 1.2 if is_cur else 1, "prio": prio - 5,
                })
        if cp > 0 and abs(cp - zl) > 1e-6 and not any(near(cp, ln["price"]) for ln in lines):
            lines.append({
                "price": cp,
                "label": f"站稳线 {cp:.3f}",
                "color": "#3DD68C", "dash": (2, 2), "width": 1, "prio": prio - 10,
            })

    zones.sort(key=lambda z: z["low"])
    return {"lines": lines, "zones": zones}


class KlineChart(tk.Canvas):
    """自绘金融图表：支持前复权日K（蜡烛 + MA5/10/20 + 成交量 + 十字光标）与分时图（价格 + 均价 + 成交量）。"""

    def __init__(self, master: tk.Misc, height: int = 240):
        super().__init__(master, bg="#0A1018", height=height, highlightthickness=0, bd=0)
        self.mode = "daily"
        self.daily: list = []
        self.minute: list = []
        self.prev_close: float | None = None
        self.message = "正在加载 K 线数据…"
        self.period_label = "日K"
        self.ma_periods: tuple[int, ...] = DEFAULT_MA_PERIODS
        self.compact = False
        self.strategy_overlay = None
        self.show_strategy_overlay = True
        self._hover_x: float | None = None
        self._visible_count = 65
        self._font = tkfont.Font(family=MONO_FAMILY, size=8)
        self._font9 = tkfont.Font(family=MONO_FAMILY, size=9)
        self.bind("<Configure>", lambda _e: self._draw())
        self.bind("<Motion>", self._on_motion)
        self.bind("<Leave>", self._on_leave)
        self.bind("<MouseWheel>", self._on_wheel)

    def set_mode(self, mode: str):
        self.mode = mode
        self._draw()

    def set_data(self, daily=None, minute=None, prev_close=None, message: str = ""):
        if daily is not None:
            self.daily = list(daily)
        if minute is not None:
            self.minute = list(minute)
        if prev_close is not None:
            self.prev_close = prev_close
        self.message = message
        self._draw()

    def set_strategy_overlay(self, overlay, show: bool = True):
        sig = (bool(show), repr(overlay))
        if sig == getattr(self, "_ov_sig", None):
            return
        self._ov_sig = sig
        self.strategy_overlay = overlay
        self.show_strategy_overlay = bool(show)
        self._draw()

    def _active_strategy_overlay(self):
        if self.show_strategy_overlay and isinstance(self.strategy_overlay, dict):
            if self.strategy_overlay.get("lines") or self.strategy_overlay.get("zones"):
                return self.strategy_overlay
        return None

    @staticmethod
    def _overlay_price_points(ov):
        pts = []
        for ln in ov.get("lines", []):
            p = ln.get("price")
            if isinstance(p, (int, float)) and p > 0:
                pts.append(float(p))
        for z in ov.get("zones", []):
            for k in ("low", "high"):
                p = z.get(k)
                if isinstance(p, (int, float)) and p > 0:
                    pts.append(float(p))
        return pts

    def _expand_range_for_strategy(self, vmin: float, vmax: float, ov) -> tuple[float, float]:
        if not ov:
            return vmin, vmax
        raw_min, raw_max = vmin, vmax
        raw_span = max(raw_max - raw_min, 1e-6)
        for lv in self._overlay_price_points(ov):
            # 仅纳入距离当前价格区间合理的策略位，防止极端误设参数把K线压扁
            if raw_min - raw_span * 0.85 <= lv <= raw_max + raw_span * 0.85:
                vmin = min(vmin, lv)
                vmax = max(vmax, lv)
        return vmin, vmax

    def _draw_strategy_zones(self, ov, px0: float, px1: float, top: float, py_split: float, y_of):
        band_labels = []
        for z in ov.get("zones", []):
            yt = y_of(z["high"])
            yb = y_of(z["low"])
            if yb < top or yt > py_split:
                continue
            cy0, cy1 = max(top, yt), min(py_split, yb)
            self.create_rectangle(px0, cy0, px1, cy1, fill=z.get("fill", "#162A44"), outline="")
            col = z.get("outline", "#3B82F6")
            self.create_line(px0, cy0, px1, cy0, fill=col, dash=(2, 3))
            self.create_line(px0, cy1, px1, cy1, fill=col, dash=(2, 3))
            band_labels.append(((cy0 + cy1) / 2.0, z.get("label", ""), z.get("color", "#7CC4FF")))
        return band_labels

    def _draw_strategy_lines_labels(self, ov, px0: float, px1: float, top: float, py_split: float, y_of, extra_labels=None):
        items = list(extra_labels or [])
        for ln in ov.get("lines", []):
            p = ln.get("price")
            if not isinstance(p, (int, float)) or p <= 0:
                continue
            y = y_of(p)
            if y < top - 1 or y > py_split + 1:
                continue
            yc = max(top, min(py_split, y))
            self.create_line(px0, yc, px1, yc, fill=ln.get("color", "#7CC4FF"), dash=ln.get("dash", (4, 3)), width=ln.get("width", 1))
            items.append([yc, ln.get("label", ""), ln.get("color", "#7CC4FF")])
        items = [list(it) for it in items if it[1]]
        if not items:
            return
        items.sort(key=lambda x: x[0])
        min_gap = 15
        for k in range(1, len(items)):
            if items[k][0] - items[k - 1][0] < min_gap:
                items[k][0] = items[k - 1][0] + min_gap
        if items[-1][0] > py_split - 8:
            shift = items[-1][0] - (py_split - 8)
            for it in items:
                it[0] -= shift
        if items[0][0] < top + 8:
            shift = (top + 8) - items[0][0]
            for it in items:
                it[0] += shift
            for k in range(1, len(items)):
                if items[k][0] - items[k - 1][0] < min_gap:
                    items[k][0] = items[k - 1][0] + min_gap
        for ty, txt, col in items:
            tw = self._font.measure(txt) + 8
            xl = px0 + 4
            self.create_rectangle(xl, ty - 7, xl + tw, ty + 7, fill="#0B1420", outline=col, width=1)
            self.create_text(xl + 4, ty, text=txt, font=self._font, fill=col, anchor="w")

    def _dp(self, price: float) -> int:
        return 3 if abs(price) < 10 else 2

    def _fmt(self, value: float | None) -> str:
        if value is None:
            return "--"
        return f"{value:.{self._dp(value)}f}"

    @staticmethod
    def _ma_series(closes: list[float], period: int) -> list[float | None]:
        result: list[float | None] = []
        acc = 0.0
        for i, v in enumerate(closes):
            acc += v
            if i >= period:
                acc -= closes[i - period]
            result.append(acc / period if i >= period - 1 else None)
        return result

    def _on_motion(self, event):
        self._hover_x = event.x
        self._draw()

    def _on_leave(self, _event=None):
        self._hover_x = None
        self._draw()

    def _on_wheel(self, event):
        if self.mode != "minute" or len(self.minute) < 20:
            step = -8 if event.delta > 0 else 8
            self._visible_count = max(20, min(300, self._visible_count + step))
            self._draw()
        return "break"

    def _draw(self):
        if not self.winfo_exists():
            return
        self.delete("all")
        w = self.winfo_width()
        h = self.winfo_height()
        if w < 60 or h < 60:
            return
        if self.mode == "minute" and len(self.minute) >= 20:
            self._draw_minute(w, h)
        elif self.daily:
            self._draw_daily(w, h)
        else:
            self.create_text(w / 2, h / 2, text=self.message or "正在加载 K 线数据…", font=(FONT_FAMILY, 10), fill=UI_MUTED)

    def _axes(self, w: int, h: int, top: int = 30):
        px0, px1 = 10, w - 62
        py1 = h - 24
        py_split = int(top + (py1 - top) * 0.78)
        return px0, px1, top, py1, py_split

    def _draw_minute(self, w: int, h: int):
        px0, px1, top, py1, py_split = self._axes(w, h)
        rows = self.minute
        prices = [r[1] for r in rows]
        pc = self.prev_close or prices[0]
        # 累计成交均价（VWAP），兼容成交量为 0 的指数快照
        vwap: list[float] = []
        cum_pv = 0.0
        cum_v = 0.0
        for (_t, p, v) in rows:
            cum_pv += p * v
            cum_v += v
            vwap.append(cum_pv / cum_v if cum_v > 0 else p)

        vmin = min(min(prices), min(vwap), pc)
        vmax = max(max(prices), max(vwap), pc)
        ov = self._active_strategy_overlay()
        vmin, vmax = self._expand_range_for_strategy(vmin, vmax, ov)
        pad = max((vmax - vmin) * 0.12, abs(pc) * 0.002, 0.001)
        vmin -= pad
        vmax += pad
        span = vmax - vmin

        def y_of(p):
            return top + (vmax - p) / span * (py_split - top)

        def x_of(i):
            return px0 + (px1 - px0) * i / max(1, len(rows) - 1)

        # 网格与右侧刻度
        for k in range(5):
            val = vmax - span * k / 4
            y = y_of(val)
            self.create_line(px0, y, px1, y, fill="#1A2433", dash=(2, 3))
            col = UI_UP if val > pc * 1.0001 else UI_DOWN if val < pc * 0.9999 else UI_MUTED
            self.create_text(px1 + 5, y, text=self._fmt(val), font=self._font, fill=col, anchor="w")

        # 昨收参考虚线
        y_pc = y_of(pc)
        if top <= y_pc <= py_split:
            self.create_line(px0, y_pc, px1, y_pc, fill="#5B6B82", dash=(4, 4))

        # 副图分隔线与成交量柱
        self.create_line(px0, py_split + 4, px1, py_split + 4, fill="#232F42")
        max_v = max((r[2] for r in rows), default=1) or 1
        bw = max(1.0, (px1 - px0) / len(rows) * 0.72)
        for i, (_t, p, v) in enumerate(rows):
            x = x_of(i)
            bh = (py1 - py_split - 8) * (v / max_v)
            ref = rows[i - 1][1] if i else pc
            col = UI_UP if p >= ref else UI_DOWN
            self.create_rectangle(x - bw / 2, py1 - bh, x + bw / 2, py1, fill=col, outline="")

        # 均价线与价格线 + 面积填充
        vw_pts = []
        p_pts = []
        for i, p in enumerate(prices):
            x = x_of(i)
            vw_pts.extend((x, y_of(vwap[i])))
            p_pts.extend((x, y_of(p)))
        poly = [px0, py_split] + p_pts + [px1, py_split]
        self.create_polygon(*poly, fill="#132238", outline="")
        self.create_line(*vw_pts, fill="#F0B90B", width=1.4)
        self.create_line(*p_pts, fill="#EEF3FB", width=1.4)

        band_lbls = self._draw_strategy_zones(ov, px0, px1, top, py_split, y_of) if ov else []

        # 顶部图例与读数
        last_p = prices[-1]
        last_vw = vwap[-1]
        chg_pct = (last_p - pc) / pc * 100 if pc else 0.0
        pct_col = UI_UP if chg_pct >= 0 else UI_DOWN
        self.create_text(px0, 11, text=f"最新 {self._fmt(last_p)}  ({chg_pct:+.2f}%)", font=self._font9, fill=pct_col, anchor="w")
        self.create_text(px0 + 172, 11, text=f"均价 {self._fmt(last_vw)}", font=self._font9, fill="#F0B90B", anchor="w")
        if ov:
            self._draw_strategy_lines_labels(ov, px0, px1, top, py_split, y_of, band_lbls)

        # 时间刻度
        def fmt_t(raw):
            return f"{raw[:2]}:{raw[2:]}" if len(raw) == 4 else raw
        self.create_text(px0, h - 10, text=fmt_t(rows[0][0]), font=self._font, fill=UI_MUTED, anchor="w")
        mid_i = len(rows) // 2
        self.create_text((px0 + px1) / 2, h - 10, text=fmt_t(rows[mid_i][0]), font=self._font, fill=UI_MUTED, anchor="center")
        self.create_text(px1, h - 10, text=fmt_t(rows[-1][0]), font=self._font, fill=UI_MUTED, anchor="e")

        # 十字光标
        if self._hover_x is not None and px0 <= self._hover_x <= px1:
            idx = int(round((self._hover_x - px0) / (px1 - px0) * (len(rows) - 1)))
            idx = max(0, min(len(rows) - 1, idx))
            t, p, _v = rows[idx]
            x, y = x_of(idx), y_of(p)
            self.create_line(x, top, x, py1, fill="#64748B", dash=(3, 3))
            self.create_line(px0, y, px1, y, fill="#64748B", dash=(3, 3))
            self.create_oval(x - 3, y - 3, x + 3, y + 3, fill=pct_col, outline="#FFFFFF")
            pcol = UI_UP if p >= pc else UI_DOWN
            self.create_rectangle(px1 + 1, y - 9, w - 1, y + 9, fill=pcol, outline="")
            self.create_text(px1 + 4, y, text=self._fmt(p), font=self._font, fill="#FFFFFF", anchor="w")
            info = f"{fmt_t(t)}  价 {self._fmt(p)}  均 {self._fmt(vwap[idx])}"
            self.create_rectangle(px0, 19, px0 + self._font9.measure(info) + 10, 36, fill="#172336", outline="#2A3B55")
            self.create_text(px0 + 5, 27, text=info, font=self._font9, fill=UI_TEXT, anchor="w")

    def _draw_daily(self, w: int, h: int):
        total = len(self.daily)
        if total < 1:
            return
        px0 = 10
        px1 = w - 62
        closes_all = [r[2] for r in self.daily]
        periods = tuple(p for p in getattr(self, "ma_periods", DEFAULT_MA_PERIODS) if isinstance(p, int) and p > 0)
        compact = h < 210 or bool(getattr(self, "compact", False))

        # 可视范围（px0/px1 不随 top 变化，可提前精确算出 start）
        count = max(10, min(total, self._visible_count, int((px1 - px0) // 4)))
        start = max(0, total - count)
        view = self.daily[start:]
        step = (px1 - px0) / max(1, len(view))

        # 十字光标所在位置对应的完整序列下标（图例显示该根K线的均线值，类同花顺/通达信）
        hover_vi = None
        if self._hover_x is not None and px0 <= self._hover_x <= px1:
            hi = max(0, min(len(view) - 1, int((self._hover_x - px0) / step)))
            hover_vi = start + hi

        ma_all = {p: self._ma_series(closes_all, p) for p in periods}
        ma_view = {p: ma_all[p][start:] for p in periods}

        right_hint = self.period_label
        reserve_right = self._font.measure(right_hint) + 14
        avail_w = max(100, px1 - px0 - reserve_right)

        legend_rows = []
        cur_row = []
        cur_w = 0.0
        for p in periods:
            col = MA_COLORS.get(p, "#D5E0F0")
            s = ma_all[p]
            val = s[hover_vi] if (hover_vi is not None and hover_vi < len(s)) else (s[-1] if s else None)
            txt = f"{p}" if compact else f"MA{p} {self._fmt(val)}"
            tw = self._font.measure(txt)
            adv = tw + 24
            if cur_row and cur_w + adv > avail_w:
                legend_rows.append(cur_row)
                cur_row, cur_w = [], 0.0
            cur_row.append((txt, col, tw))
            cur_w += adv
        if cur_row:
            legend_rows.append(cur_row)
        n_rows = max(1, len(legend_rows))
        top = 14 + n_rows * 14

        px0, px1, top, py1, py_split = self._axes(w, h, top=top)

        vmin = min(r[4] for r in view)
        vmax = max(r[3] for r in view)
        for series in ma_view.values():
            vals = [v for v in series if v is not None]
            if vals:
                vmin = min(vmin, min(vals))
                vmax = max(vmax, max(vals))
        ov = self._active_strategy_overlay()
        vmin, vmax = self._expand_range_for_strategy(vmin, vmax, ov)
        pad = max((vmax - vmin) * 0.06, vmax * 0.002, 0.001)
        vmin -= pad
        vmax += pad
        span = vmax - vmin

        def y_of(p):
            return top + (vmax - p) / span * (py_split - top)

        def x_of(i):
            return px0 + (i + 0.5) * step

        # 横向网格与价格刻度
        for k in range(5):
            val = vmax - span * k / 4
            y = y_of(val)
            self.create_line(px0, y, px1, y, fill="#1A2433", dash=(2, 3))
            self.create_text(px1 + 5, y, text=self._fmt(val), font=self._font, fill=UI_MUTED, anchor="w")

        band_lbls = self._draw_strategy_zones(ov, px0, px1, top, py_split, y_of) if ov else []

        # 成交量副图
        self.create_line(px0, py_split + 4, px1, py_split + 4, fill="#232F42")
        max_v = max((r[5] for r in view), default=1) or 1
        body_w = max(2.0, min(14.0, step * 0.68))
        for i, (_d, o, c, hgh, low, vol) in enumerate(view):
            x = x_of(i)
            col = UI_UP if c >= o else UI_DOWN
            bh = (py1 - py_split - 8) * (vol / max_v)
            self.create_rectangle(x - body_w / 2, py1 - bh, x + body_w / 2, py1, fill=col, outline="")

        # K 线蜡烛（阳线红色空心、阴线绿色实心）
        for i, (_d, o, c, hgh, low, _vol) in enumerate(view):
            x = x_of(i)
            col = UI_UP if c >= o else UI_DOWN
            self.create_line(x, y_of(hgh), x, y_of(low), fill=col, width=1)
            y_o, y_c = y_of(o), y_of(c)
            y0, y1 = min(y_o, y_c), max(y_o, y_c)
            if y1 - y0 < 1.2:
                y1 = y0 + 1.2
            if c >= o:
                self.create_rectangle(x - body_w / 2, y0, x + body_w / 2, y1, outline=col, fill="#0A1018", width=1)
            else:
                self.create_rectangle(x - body_w / 2, y0, x + body_w / 2, y1, fill=col, outline=col, width=1)

        # 均线（每条使用固定周期专属颜色）
        for p in periods:
            series = ma_view[p]
            col = MA_COLORS.get(p, "#D5E0F0")
            pts = []
            for i, v in enumerate(series):
                if v is not None:
                    pts.extend((x_of(i), y_of(v)))
            if len(pts) >= 4:
                self.create_line(*pts, fill=col, width=1.5, joinstyle="round")

        # 最新价虚线
        last = view[-1]
        y_last = y_of(last[2])
        if top <= y_last <= py_split:
            self.create_line(px0, y_last, px1, y_last, fill=UI_UP if last[2] >= last[1] else UI_DOWN, dash=(3, 3))

        if ov:
            self._draw_strategy_lines_labels(ov, px0, px1, top, py_split, y_of, band_lbls)

        # 线尾周期标签（同色文字 + 深色描边底框，自动防重叠，直接标明这条线是哪条均线）
        if not compact:
            tag_items = []
            for p in periods:
                lv = ma_view[p][-1]
                if lv is not None:
                    ty = y_of(lv)
                    if top - 10 <= ty <= py_split + 10:
                        tag_items.append([ty, p, MA_COLORS.get(p, "#D5E0F0")])
            tag_items.sort(key=lambda t: t[0])
            for k in range(1, len(tag_items)):
                if tag_items[k][0] - tag_items[k - 1][0] < 14:
                    tag_items[k][0] = tag_items[k - 1][0] + 14
            if tag_items and tag_items[-1][0] > py_split - 8:
                shift = tag_items[-1][0] - (py_split - 8)
                for t in tag_items:
                    t[0] -= shift
            if tag_items and tag_items[0][0] < top + 8:
                shift = (top + 8) - tag_items[0][0]
                for t in tag_items:
                    t[0] += shift
            for ty, p, col in tag_items:
                label = f"{p}日" if compact else f"{p}"
                tw = self._font.measure(label) + 8
                xr = px1 - 2
                self.create_rectangle(xr - tw, ty - 7, xr, ty + 7, fill="#0A1018", outline=col, width=1)
                self.create_text(xr - tw / 2, ty, text=label, font=self._font, fill=col, anchor="center")

        # 顶部同色图例：每条均线画一段对应颜色的色条 + 同色 MAxx 数值文字
        if legend_rows:
            for r_idx, row in enumerate(legend_rows):
                yy = 11 + r_idx * 14
                xx = px0
                for txt, col, tw in row:
                    self.create_line(xx, yy, xx + 11, yy, fill=col, width=2)
                    self.create_text(xx + 14, yy, text=txt, font=self._font, fill=col, anchor="w")
                    xx += tw + 24
        else:
            self.create_text(px0, 11, text="均线未开启（点击上方“均线”按钮开启）", font=(FONT_FAMILY, 8), fill=UI_MUTED, anchor="w")
        self.create_text(px1, 11, text=right_hint, font=(FONT_FAMILY, 8), fill=UI_MUTED, anchor="e")

        # 日期刻度
        self.create_text(px0, h - 10, text=view[0][0][5:], font=self._font, fill=UI_MUTED, anchor="w")
        self.create_text((px0 + px1) / 2, h - 10, text=view[len(view) // 2][0][5:], font=self._font, fill=UI_MUTED, anchor="center")
        self.create_text(px1, h - 10, text=view[-1][0][5:], font=self._font, fill=UI_MUTED, anchor="e")

        # 十字光标与 OHLC 浮窗（放在成交量副图左上角，避免遮挡多行均线图例）
        if self._hover_x is not None and px0 <= self._hover_x <= px1:
            idx = int((self._hover_x - px0) / step)
            idx = max(0, min(len(view) - 1, idx))
            d, o, c, hgh, low, _vol = view[idx]
            x = x_of(idx)
            ref = view[idx - 1][2] if idx > 0 else (self.prev_close or o)
            chg = (c - ref) / ref * 100 if ref else 0.0
            col = UI_UP if chg >= 0 else UI_DOWN
            self.create_line(x, top, x, py1, fill="#64748B", dash=(3, 3))
            self.create_rectangle(x - body_w / 2 - 1, y_of(max(o, c)) - 1, x + body_w / 2 + 1, y_of(min(o, c)) + 1, outline="#FFFFFF", width=1)
            info = f"{d}  开{self._fmt(o)}  高{self._fmt(hgh)}  低{self._fmt(low)}  收{self._fmt(c)}  {chg:+.2f}%"
            tw = self._font.measure(info) + 12
            self.create_rectangle(px0 + 2, py_split + 8, px0 + 2 + tw, py_split + 25, fill="#131E2E", outline="#2A3B55")
            self.create_text(px0 + 8, py_split + 16, text=info, font=self._font, fill=col, anchor="w")


class IndexTickerBar(tk.Frame):
    """顶部大盘指数实时行情条（支持一键收起成低调细条）。"""

    INDICES = (
        ("1.000001", "上证指数"),
        ("0.399001", "深证成指"),
        ("0.399006", "创业板指"),
        ("1.000300", "沪深300"),
        ("1.000688", "科创50"),
        ("116.HSI", "恒生指数"),
    )

    def __init__(self, master: tk.Misc, on_select=None, on_toggle=None):
        super().__init__(master, bg=SIDEBAR_BG, height=54, highlightthickness=0, bd=0)
        self.pack_propagate(False)
        self._on_select = on_select
        self._on_toggle = on_toggle
        self._collapsed = False
        self._cells: dict[str, dict] = {}

        # ---------- 展开主体 ----------
        self._body = tk.Frame(self, bg=SIDEBAR_BG)
        left = tk.Frame(self._body, bg=SIDEBAR_BG, width=86)
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        tk.Label(left, text="大盘指数", font=(FONT_FAMILY, 9, "bold"), fg=UI_TEXT, bg=SIDEBAR_BG).pack(anchor="w", padx=(14, 0), pady=(10, 0))
        tk.Label(left, text="实时行情", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=SIDEBAR_BG).pack(anchor="w", padx=(14, 0))

        grid = tk.Frame(self._body, bg=SIDEBAR_BG)
        grid.pack(side="left", fill="both", expand=True)
        for col in range(len(self.INDICES)):
            grid.columnconfigure(col, weight=1, uniform="idx")

        for col, (secid, name) in enumerate(self.INDICES):
            cell = tk.Frame(grid, bg=SIDEBAR_BG, cursor="hand2" if on_select else "arrow")
            cell.grid(row=0, column=col, sticky="nsew", padx=(0, 1), pady=1)
            tk.Frame(cell, bg=UI_BORDER, width=1).pack(side="left", fill="y")
            inner = tk.Frame(cell, bg=SIDEBAR_BG)
            inner.pack(side="left", fill="both", expand=True, padx=10, pady=5)
            r1 = tk.Frame(inner, bg=SIDEBAR_BG)
            r1.pack(fill="x")
            name_lbl = tk.Label(r1, text=name, font=(FONT_FAMILY, 8, "bold"), fg="#9FB0C8", bg=SIDEBAR_BG)
            name_lbl.pack(side="left")
            pct_lbl = tk.Label(r1, text="--", font=(MONO_FAMILY, 9, "bold"), fg=UI_MUTED, bg=SIDEBAR_BG)
            pct_lbl.pack(side="right")
            r2 = tk.Frame(inner, bg=SIDEBAR_BG)
            r2.pack(fill="x", pady=(2, 0))
            price_lbl = tk.Label(r2, text="--", font=(MONO_FAMILY, 12, "bold"), fg=UI_TEXT, bg=SIDEBAR_BG)
            price_lbl.pack(side="left")
            chg_lbl = tk.Label(r2, text="", font=(MONO_FAMILY, 8), fg=UI_MUTED, bg=SIDEBAR_BG)
            chg_lbl.pack(side="right", pady=(3, 0))

            self._cells[secid] = {
                "price": price_lbl, "pct": pct_lbl, "chg": chg_lbl,
                "widgets": (cell, inner, r1, r2, name_lbl, pct_lbl, price_lbl, chg_lbl),
            }
            if on_select is not None:
                for wdg in (cell, inner, r1, r2, name_lbl, pct_lbl, price_lbl, chg_lbl):
                    wdg.bind("<Button-1>", lambda _e, sid=secid: self._clicked(sid))

        collapse_wrap = tk.Frame(self._body, bg=SIDEBAR_BG, width=54)
        collapse_wrap.pack(side="right", fill="y")
        collapse_wrap.pack_propagate(False)
        collapse_btn = tk.Label(collapse_wrap, text="收起 ▴", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=SIDEBAR_BG, cursor="hand2")
        collapse_btn.pack(anchor="center", pady=(18, 0))
        collapse_btn.bind("<Button-1>", lambda _e: self._trigger_toggle())
        collapse_wrap.bind("<Button-1>", lambda _e: self._trigger_toggle())

        # ---------- 收起后的低调细条 ----------
        self._strip = tk.Frame(self, bg=UI_BG, height=24, cursor="hand2")
        strip_lbl = tk.Label(self._strip, text="大盘指数已收起  ·  点击细条或按 F8 展开", font=(FONT_FAMILY, 8), fg="#5A6B82", bg=UI_BG, cursor="hand2")
        strip_lbl.pack(side="left", padx=(14, 0))
        strip_expand = tk.Label(self._strip, text="展开 ▾", font=(FONT_FAMILY, 8), fg="#5A6B82", bg=UI_BG, cursor="hand2")
        strip_expand.pack(side="right", padx=(0, 14))
        for wdg in (self._strip, strip_lbl, strip_expand):
            wdg.bind("<Button-1>", lambda _e: self._trigger_toggle())

        self._body.pack(fill="both", expand=True)

    def _trigger_toggle(self):
        if self._on_toggle is not None:
            self._on_toggle()
        else:
            self.set_collapsed(not self._collapsed)

    def set_collapsed(self, collapsed: bool) -> None:
        collapsed = bool(collapsed)
        self._collapsed = collapsed
        self.configure(height=24 if collapsed else 54)
        if collapsed:
            self._body.pack_forget()
            self._strip.pack(fill="both", expand=True)
        else:
            self._strip.pack_forget()
            self._body.pack(fill="both", expand=True)

    def is_collapsed(self) -> bool:
        return self._collapsed

    def _clicked(self, secid: str):
        if self._on_select is not None:
            self._on_select(secid)

    def set_active(self, secid: str | None):
        for sid, refs in self._cells.items():
            bg = "#162238" if sid == secid else SIDEBAR_BG
            for wdg in refs["widgets"]:
                wdg.configure(bg=bg)

    def set_quotes(self, quotes: dict):
        for secid, refs in self._cells.items():
            q = quotes.get(secid)
            if q is None:
                continue
            price = q.price
            chg = q.change
            pct = q.change_percent
            col = UI_UP if (pct is not None and pct > 0) else UI_DOWN if (pct is not None and pct < 0) else UI_TEXT
            refs["price"].configure(text=format_price(price), fg=col)
            refs["pct"].configure(text=format_percent(pct), fg=col)
            chg_text = f"{chg:+.{3 if price is not None and price < 10 else 2}f}" if chg is not None else ""
            refs["chg"].configure(text=chg_text, fg=col)


SCREEN_STRATEGIES = (
    ("macd_gold", "MACD金叉", "DIF 由下向上穿越 DEA（今日刚形成金叉），适合捕捉趋势启动初期信号。"),
    ("ma_bull", "均线多头", "MA5 > MA10 > MA20 且收盘价站上 MA20、当日上涨，属于标准右侧多头形态。"),
    ("vol_break", "放量突破", "收盘价突破前 20 个交易日最高价，且当日成交量大于此前 5 日均量的 1.8 倍。"),
    ("rsi_rebound", "超卖反弹", "RSI14 从 35 以下超卖区向上拐头且当日收红，博弈短线超跌修复。"),
    ("inflow_strong", "主力抢筹", "当日主力净流入 ≥ 5000 万元且占成交额 ≥ 4%（按净流入额排序，无需拉K线，秒级出结果）。"),
    ("strong_trend", "强势趋势", "20 日涨幅 ≥ 12%，5 日涨幅非负，股价位于 MA20 上方且 MA20 高于 5 日前。"),
    ("five_ma_bull", "五线多头", "标准五线多头排列：现价 > MA5 > MA21 > MA34 > MA55 > MA610，股价站上全部五条均线（需计算长周期均线，全池扫描约10~40秒）。"),
    ("ma610_break", "突破MA610", "放量突破长期牛熊线：现价站上 MA610 且近 5 个交易日内刚从均线下方突破上来，当日上涨且量能放大（量比或成交量放大 ≥1.2 倍）。"),
)


SCREEN_POOLS = (
    ("active300", "成交额前 250 活跃股"),
    ("inflow200", "主力净流入前 200 股"),
    ("watchlist", "我的自选股"),
)


# ---------------- 策略加减仓预警（S1/S2/S3 组合 + 减仓信号，参数可在界面修改） ----------------
STRATEGY_S3_UP_OPTIONS = (
    ("sh_up", "上证指数收涨"),
    ("sz_up", "深证成指收涨"),
    ("both_up", "沪深同时收涨"),
    ("either_up", "沪深任一收涨"),
    ("none", "不要求上涨"),
)
STRATEGY_S3_VOL_OPTIONS = (
    ("vs_prev", "大于前一日(环比放量)"),
    ("ma5", "大于近5日均额"),
    ("none", "只看成交额阈值"),
)
STRATEGY_S3_UP_MAP = dict(STRATEGY_S3_UP_OPTIONS)
STRATEGY_S3_VOL_MAP = dict(STRATEGY_S3_VOL_OPTIONS)
_STRATEGY_S3_UP_REV = {v: k for k, v in STRATEGY_S3_UP_OPTIONS}
_STRATEGY_S3_VOL_REV = {v: k for k, v in STRATEGY_S3_VOL_OPTIONS}

STRATEGY_ALERT_DEFAULTS = {
    "add_on": True,
    "cut_on": False,
    "muted": True,
    "turnover_wan": 1.4,
    "s1_period": 610,
    "s1_days": 3,
    "s2_board": "半导体设备",
    "s2_days": 2,
    "s3_days": 2,
    "s3_up_mode": "sh_up",
    "s3_vol_mode": "vs_prev",
    "last_add_sig": "",
    "last_cut_sig": "",
}

_STRAT_KLINE_CACHE: dict[str, tuple[float, list]] = {}
_STRAT_KLINE_LOCK = threading.Lock()
_STRAT_BK_CACHE: dict[str, tuple[float, str, str]] = {}


def clean_strategy_params(raw: dict | None) -> dict:
    sp = dict(STRATEGY_ALERT_DEFAULTS)
    if isinstance(raw, dict):
        for k in sp:
            if k in raw:
                sp[k] = raw[k]

    def _num(val, default, lo, hi, is_int=False):
        try:
            x = int(round(float(val))) if is_int else float(val)
            if not lo <= x <= hi:
                return default
            return x
        except (TypeError, ValueError):
            return default

    sp["turnover_wan"] = _num(sp["turnover_wan"], 1.4, 0.1, 30.0)
    sp["s1_period"] = _num(sp["s1_period"], 610, 20, 1500, is_int=True)
    sp["s1_days"] = _num(sp["s1_days"], 3, 1, 10, is_int=True)
    sp["s2_days"] = _num(sp["s2_days"], 2, 1, 10, is_int=True)
    sp["s3_days"] = _num(sp["s3_days"], 2, 1, 10, is_int=True)
    q = str(sp.get("s2_board") or "").strip()[:20]
    sp["s2_board"] = q or "半导体设备"
    if sp.get("s3_up_mode") not in STRATEGY_S3_UP_MAP:
        sp["s3_up_mode"] = "sh_up"
    if sp.get("s3_vol_mode") not in STRATEGY_S3_VOL_MAP:
        sp["s3_vol_mode"] = "vs_prev"
    for bk in ("add_on", "cut_on", "muted"):
        sp[bk] = bool(sp[bk])
    sp["last_add_sig"] = str(sp.get("last_add_sig") or "")
    sp["last_cut_sig"] = str(sp.get("last_cut_sig") or "")
    return sp


def compose_strategy_advice(s1, s2, s3):
    """纯函数：按用户规则组合 S1/S2/S3（True/False/None未知）返回 (key, 建议文本, 相关ETF secids)。"""
    if s1 is True and s2 is True and s3 is True:
        return ("s123", "S1+S2+S3 全部满足：512100、159327 两个都可加仓", ["1.512100", "0.159327"])
    if s1 is True and s2 is True and s3 is False:
        return ("s12", "S1+S2（科技修复主导、量能未回）：159327 可加仓", ["0.159327"])
    if s1 is True and s3 is True and s2 is False:
        return ("s13", "S1+S3（宽基/量能修复、半导体资金没转正）：512100 可加仓", ["1.512100"])
    if s2 is True and s3 is True and s1 is False:
        return ("s23", "S2+S3（板块资金转正+放量，但科创50没收回长线）：偏 512100，159327 不加或只加零头", ["1.512100"])
    return ("", "未满足 S1/S2/S3 组合条件：暂不加仓，继续观察", [])


def compose_cut_advice(r1, r2, ma_period: int = 610, board_name: str = "半导体设备"):
    """纯函数：减仓信号 C1（科创50连续2日收在均线下方）/ C2（板块主力连续2日净流出）。"""
    ma_name = f"MA{ma_period}"
    if r1 is True and r2 is True:
        return ("r12", f"破位+资金退潮（C1+C2）：159327 建议减 1/3~1/2 并严守止损；512100 可减 1/3")
    if r1 is True and r2 is not True:
        return ("r1", f"C1 破位信号（科创50连续2日收在{ma_name}下方）：159327 建议减仓 1/3 并检查止损位")
    if r2 is True and r1 is not True:
        return ("r2", f"C2 资金退潮信号（{board_name}主力连续2日净流出）：159327 暂停加仓，短线仓可减 1/3")
    return ("", "未触发减仓信号（C1/C2 未满足）")


def _tx_sym_for_secid(secid: str) -> str:
    mkt, code = secid.split(".", 1)
    return ("sh" if mkt == "1" else "sz") + code


def _is_cn_trading_time_now() -> bool:
    now = datetime.now()
    if now.weekday() >= 5:
        return False
    hm = now.hour * 60 + now.minute
    return 9 * 60 + 25 <= hm <= 15 * 60 + 5


def _tx_daily_kline_rows(secid: str, limit: int = 700, timeout: float = 8.0) -> list[tuple[str, float, float | None]]:
    """日K缓存 + 互斥串行 + 多次直连重试 + 新浪兜底，避免并发/瞬时抖动导致偶发异常。"""
    import requests
    import time as _time
    limit = int(limit)
    ttl = 45.0 if _is_cn_trading_time_now() else 600.0
    now_m = _time.monotonic()

    with _STRAT_KLINE_LOCK:
        ent = _STRAT_KLINE_CACHE.get(secid)
        if ent and now_m - ent[0] < ttl and len(ent[1]) >= min(limit, 600):
            return list(ent[1])

        symbol = _tx_sym_for_secid(secid)
        url = "https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get"
        params = {"param": f"{symbol},day,,,{limit},"}
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/122.0", "Referer": "https://gu.qq.com/"}
        last_err = None

        for trust_env, delay in ((False, 0.0), (False, 0.5), (False, 0.9), (True, 0.3)):
            if delay:
                _time.sleep(delay)
            try:
                sess = requests.Session()
                sess.trust_env = trust_env
                r = sess.get(url, params=params, headers=headers, timeout=5.5)
                j = r.json() or {}
                if j.get("code") != 0:
                    raise RuntimeError(f"code={j.get('code')}")
                d = (j.get("data") or {}).get(symbol) or {}
                raw = d.get("day") or d.get("qfqday") or []
                out = []
                for p in raw:
                    try:
                        amt = None
                        if len(p) > 8 and str(p[8]) not in ("", "-", "None"):
                            amt = float(p[8]) * 1e4
                        c = float(p[2])
                        if c > 0:
                            out.append((str(p[0]), c, amt))
                    except (ValueError, IndexError):
                        continue
                if out:
                    _STRAT_KLINE_CACHE[secid] = (_time.monotonic(), list(out))
                    return out
            except Exception as exc:
                last_err = exc
                continue

        # 新浪日K兜底（无历史成交额，S1 可用）
        try:
            import stock_client
            sina = stock_client._fetch_sina_daily(secid, limit, 6.0) or []
            out = []
            for row in sina:
                try:
                    c = float(row[2])
                    if c > 0:
                        out.append((str(row[0]), c, None))
                except (IndexError, ValueError):
                    continue
            if out:
                return out
        except Exception as exc:
            last_err = exc
        raise RuntimeError(f"腾讯与新浪日K均未返回：{type(last_err).__name__}")


def calc_s1_kc50_ma610(timeout: float = 8.0, ma_period: int = 610, consec_days: int = 3) -> dict:
    import stock_client
    period = max(20, min(1500, int(ma_period)))
    days = max(1, min(10, int(consec_days)))
    raw_rows = _tx_daily_kline_rows("1.000688", max(period + days + 20, 700), timeout)
    clean_rows = [[d, c] for d, c, _a in raw_rows if c and c > 0]
    today_str = datetime.now().strftime("%Y-%m-%d")
    try:
        q = stock_client._fetch_tencent_quotes(["1.000688"], 5).get("1.000688")
        if q and q.price and clean_rows and clean_rows[-1][0] == today_str:
            clean_rows[-1][1] = float(q.price)
    except Exception:
        pass
    closes = [r[1] for r in clean_rows]
    if len(closes) < period + days - 1:
        return {"known": False, "ok": None, "c1": None, "text": f"S1 科创50连{days}日收MA{period}上：日K不足（{len(closes)}根）"}
    close_flags = []
    for idx in range(len(closes) - days, len(closes)):
        ma = sum(closes[idx - period + 1:idx + 1]) / float(period)
        close_flags.append((clean_rows[idx][0][5:], closes[idx], ma, closes[idx] > ma, closes[idx] < ma))
    ok = all(x[3] for x in close_flags)
    c1 = (len(close_flags) >= 2 and all(x[4] for x in close_flags[-2:]))
    day_str = " ".join(f"{d}{'✓' if ab else '✗'}" for d, _c, _m, ab, _b in close_flags)
    ma_last = close_flags[-1][2]
    txt = f"S1 科创50连{days}日收MA{period}上：{'✓ 满足' if ok else '✗ 不满足'}（{day_str}，MA{period}≈{ma_last:.1f}）"
    return {"known": True, "ok": ok, "c1": c1, "ma_last": round(ma_last, 2), "text": txt}


def _resolve_bk_board(board_query: str, timeout: float = 6.0) -> tuple[str | None, str]:
    """把板块名称或 BK 代码解析为 (东财 secid 如 90.BK1326, 板块名称)。"""
    import re as _re
    import time as _time
    import requests
    q = (board_query or "半导体设备").strip()
    key = q.lower()
    now_m = _time.monotonic()
    ent = _STRAT_BK_CACHE.get(key)
    if ent and now_m - ent[0] < 3600:
        return ent[1], ent[2]
    m = _re.match(r"^(?:90\.)?(BK\d{4})$", q, _re.I)
    if m:
        code = m.group(1).upper()
        pair = ("90." + code, code)
        _STRAT_BK_CACHE[key] = (now_m, pair[0], pair[1])
        return pair
    if q == "半导体设备":
        pair = ("90.BK1326", "半导体设备")
        _STRAT_BK_CACHE[key] = (now_m, pair[0], pair[1])
        return pair

    for trust_env in (False, True):
        try:
            sess = requests.Session()
            sess.trust_env = trust_env
            r = sess.get("https://searchapi.eastmoney.com/api/suggest/get", params={"input": q, "type": 14, "count": 15},
                         headers={"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}, timeout=6)
            arr = ((r.json() or {}).get("QuotationCodeTable") or {}).get("Data") or []
            bks = [(str(x.get("QuoteID")), str(x.get("Name") or q)) for x in arr if x.get("Classify") == "BK" and x.get("QuoteID")]
            exact = [p for p in bks if p[1] == q] or bks
            if exact:
                _STRAT_BK_CACHE[key] = (now_m, exact[0][0], exact[0][1])
                return exact[0]
        except Exception:
            continue
    return None, q


def calc_s2_semi_flow(timeout: float = 8.0, board_query: str = "半导体设备", consec_days: int = 2) -> dict:
    import requests
    import time as _time
    days = max(1, min(10, int(consec_days)))
    secid, bname = _resolve_bk_board(board_query, timeout)
    if not secid:
        return {"known": False, "ok": None, "c2": None, "text": f"S2 板块「{board_query}」未找到对应BK板块代码，请点修改参数检查名称"}

    url = "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get"
    params = {"secid": secid, "lmt": max(6, days + 3), "klt": 101, "fields1": "f1,f2,f3,f7", "fields2": "f51,f52"}
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}
    for trust_env, delay in ((False, 0.0), (False, 0.4), (True, 0.3)):
        if delay:
            _time.sleep(delay)
        try:
            sess = requests.Session()
            sess.trust_env = trust_env
            r = sess.get(url, params=params, headers=headers, timeout=6.0)
            j = r.json() or {}
            flow = []
            for line in (j.get("data") or {}).get("klines") or []:
                p = str(line).split(",")
                try:
                    flow.append((str(p[0]), float(p[1])))
                except (ValueError, IndexError):
                    continue
            if len(flow) >= max(days, 2):
                lastn = flow[-days:]
                ok = all(v > 0 for _d, v in lastn)
                c2 = all(v < 0 for _d, v in flow[-2:])
                detail = " / ".join(f"{d[5:]} {v/1e8:+.2f}亿" for d, v in (lastn if len(lastn) <= 4 else [lastn[0], lastn[-1]]))
                txt = f"S2 {bname}主力连{days}日净流入：{'✓ 满足' if ok else '✗ 不满足'}（{detail}）"
                return {"known": True, "ok": ok, "c2": c2, "text": txt}
        except Exception:
            continue
    return {"known": False, "ok": None, "c2": None, "text": f"S2 {bname}主力连{days}日净流入：资金流接口暂未响应，15秒后自动补刷"}


def calc_s3_alla_turnover(min_amt_yuan: float, timeout: float = 8.0, days: int = 2, up_mode: str = "sh_up", vol_mode: str = "vs_prev") -> dict:
    import stock_client
    days = max(1, min(10, int(days)))
    sh_rows = _tx_daily_kline_rows("1.000001", max(20, days + 10), timeout)
    sz_rows = _tx_daily_kline_rows("0.399001", max(20, days + 10), timeout)
    sh_map = {d: (float(c), float(a)) for d, c, a in sh_rows if a is not None and a > 0 and c > 0}
    sz_map = {d: (float(c), float(a)) for d, c, a in sz_rows if a is not None and a > 0 and c > 0}
    today_str = datetime.now().strftime("%Y-%m-%d")
    try:
        q = stock_client._fetch_tencent_quotes(["1.000001", "0.399001"], 5)
        if q.get("1.000001") and q["1.000001"].price and today_str in sh_map:
            sh_map[today_str] = (float(q["1.000001"].price), sh_map[today_str][1])
        if q.get("0.399001") and q["0.399001"].price and today_str in sz_map:
            sz_map[today_str] = (float(q["0.399001"].price), sz_map[today_str][1])
    except Exception:
        pass
    dates = sorted(d for d in sh_map if d in sz_map)
    if len(dates) < days + 6:
        return {"known": False, "ok": None, "text": f"S3 全A成交额规则：历史成交额数据不足（{len(dates)}天），稍后补刷"}
    bars = [(d, sh_map[d][0], sh_map[d][1], sz_map[d][0], sz_map[d][1]) for d in dates]
    idx_list = list(range(len(bars) - days, len(bars)))
    day_parts = []
    ok_flags = []
    for i in idx_list:
        d, sh_c, sh_a, sz_c, sz_a = bars[i]
        prev = bars[i - 1]
        amt = sh_a + sz_a
        sh_pct = (sh_c / prev[1] - 1.0) * 100.0
        sz_pct = (sz_c / prev[3] - 1.0) * 100.0
        if up_mode == "sh_up":
            up_ok = sh_pct > 0
        elif up_mode == "sz_up":
            up_ok = sz_pct > 0
        elif up_mode == "both_up":
            up_ok = sh_pct > 0 and sz_pct > 0
        elif up_mode == "either_up":
            up_ok = sh_pct > 0 or sz_pct > 0
        else:
            up_ok = True
        if vol_mode == "vs_prev":
            vol_ok = amt > (prev[2] + prev[4])
        elif vol_mode == "ma5":
            prev5 = bars[i - 5:i]
            avg5 = sum(x[2] + x[4] for x in prev5) / 5.0
            vol_ok = amt > avg5
        else:
            vol_ok = True
        ok = (amt >= min_amt_yuan) and up_ok and vol_ok
        ok_flags.append(ok)
        day_parts.append(f"{d[5:]}{'✓' if ok else '✗'}{amt/1e12:.2f}万亿(沪{sh_pct:+.1f}%深{sz_pct:+.1f}%)")

    ok_all = all(ok_flags)
    th_wan = min_amt_yuan / 1e12
    up_short = STRATEGY_S3_UP_MAP.get(up_mode, up_mode)
    vol_short = STRATEGY_S3_VOL_MAP.get(vol_mode, vol_mode)
    txt = f"S3 ≥{th_wan:.2f}万亿·{up_short}·{vol_short}连{days}日：{'✓满足' if ok_all else '✗否'}（{' '.join(day_parts)}）"
    return {"known": True, "ok": ok_all, "text": txt}


def evaluate_strategy_signals(turnover_min_yuan: float | None = None, timeout: float = 8.0, params: dict | None = None) -> dict:
    from concurrent.futures import ThreadPoolExecutor
    sp = clean_strategy_params(params)
    if turnover_min_yuan is not None:
        sp["turnover_wan"] = float(turnover_min_yuan) / 1e12
    min_amt = float(sp["turnover_wan"]) * 1e12
    ma_p = int(sp["s1_period"])
    bq = str(sp["s2_board"])
    sd = int(sp["s2_days"])

    s1 = {"known": False, "ok": None, "c1": None, "text": f"S1 科创50连{sp['s1_days']}日收MA{ma_p}上：暂未返回，15秒后补刷"}
    s2 = {"known": False, "ok": None, "c2": None, "text": f"S2 {bq}资金流：暂未返回，15秒后补刷"}
    s3 = {"known": False, "ok": None, "text": f"S3 全A≥{sp['turnover_wan']}万亿规则：暂未返回，15秒后补刷"}
    with ThreadPoolExecutor(max_workers=3) as ex:
        f1 = ex.submit(calc_s1_kc50_ma610, timeout, ma_p, int(sp["s1_days"]))
        f2 = ex.submit(calc_s2_semi_flow, timeout, bq, sd)
        f3 = ex.submit(calc_s3_alla_turnover, min_amt, timeout, int(sp["s3_days"]), sp["s3_up_mode"], sp["s3_vol_mode"])
        for key, fut in (("s1", f1), ("s2", f2), ("s3", f3)):
            try:
                val = fut.result(timeout=timeout + 25)
                if key == "s1":
                    s1 = val
                elif key == "s2":
                    s2 = val
                else:
                    s3 = val
            except Exception as exc:
                reason = f"{type(exc).__name__} {str(exc)[:28]}".strip()
                if key == "s1":
                    s1 = {"known": False, "ok": None, "c1": None, "text": f"S1 科创50 MA{ma_p}：异常 {reason}（15秒后重试）"}
                elif key == "s2":
                    s2 = {"known": False, "ok": None, "c2": None, "text": f"S2 {bq} 资金流：异常 {reason}（15秒后重试）"}
                else:
                    s3 = {"known": False, "ok": None, "text": f"S3 全A成交额：异常 {reason}（15秒后重试）"}
    add_key, add_text, add_targets = compose_strategy_advice(s1.get("ok"), s2.get("ok"), s3.get("ok"))
    cut_key, cut_text = compose_cut_advice(s1.get("c1"), s2.get("c2"), ma_period=ma_p, board_name=s2.get("bname") or bq)
    unknown_cnt = sum(1 for x in (s1, s2, s3) if not x.get("known"))
    return {
        "ok": True, "s1": s1, "s2": s2, "s3": s3,
        "s1_ok": s1.get("ok") is True, "s2_ok": s2.get("ok") is True, "s3_ok": s3.get("ok") is True,
        "add_key": add_key, "add_text": add_text, "add_targets": add_targets,
        "cut_key": cut_key, "cut_text": cut_text, "unknown_cnt": unknown_cnt,
        "params_used": sp,
    }


# ---------------- 大盘情绪温度 与 自选板块拥挤度预警 ----------------
CS_DEFAULTS = {
    "senti_on": True,
    "crowd_on": True,
    "muted": True,
    "low_threshold": 20.0,      # 情绪值 <= 该值视为冰点（默认20）
    "crowd_threshold": 85.0,    # 拥挤度 >= 该值视为过度拥挤（默认85）
    "custom_boards": [],        # 手动添加的监控板块名称
    "excluded_boards": [],      # 兼容保留字段
    "item_board_overrides": {}, # 指定某个自选 secid 绑定哪个板块名（"" 表示手动解绑）
    "last_senti_date": "",
    "last_senti_level": 0,
    "crowd_sig_date": "",
    "crowd_codes": [],
}

_STOCK_THEME_HINTS = {
    "老窖": "白酒", "茅台": "白酒", "五粮液": "白酒", "汾酒": "白酒", "洋河": "白酒",
    "比亚迪": "乘用车", "宁德": "电池", "隆基": "光伏", "中芯": "半导体", "寒武纪": "半导体",
}


def clean_cs_prefs(raw: dict | None) -> dict:
    sp = dict(CS_DEFAULTS)
    if isinstance(raw, dict):
        for k in sp:
            if k in raw:
                sp[k] = raw[k]
    for bk in ("senti_on", "crowd_on", "muted"):
        sp[bk] = bool(sp[bk])
    try:
        lt = float(sp["low_threshold"])
        sp["low_threshold"] = round(lt, 1) if 1.0 <= lt <= 50.0 else 20.0
    except (TypeError, ValueError):
        sp["low_threshold"] = 20.0
    try:
        ct = float(sp["crowd_threshold"])
        sp["crowd_threshold"] = round(ct, 1) if 50.0 <= ct <= 99.0 else 85.0
    except (TypeError, ValueError):
        sp["crowd_threshold"] = 85.0
    for lk, cap in (("custom_boards", 40), ("excluded_boards", 200), ("crowd_codes", 60)):
        vals = sp.get(lk)
        vals = vals if isinstance(vals, list) else []
        sp[lk] = [str(x)[:40] for x in vals if str(x).strip()][:cap]
    sp["last_senti_date"] = str(sp.get("last_senti_date") or "")
    try:
        sp["last_senti_level"] = max(0, min(2, int(sp.get("last_senti_level") or 0)))
    except (TypeError, ValueError):
        sp["last_senti_level"] = 0
    sp["crowd_sig_date"] = str(sp.get("crowd_sig_date") or "")
    raw_ov = sp.get("item_board_overrides")
    if isinstance(raw_ov, dict):
        sp["item_board_overrides"] = {str(k): str(v)[:40] for k, v in raw_ov.items() if str(k).strip() and len(str(k)) < 24}
    else:
        sp["item_board_overrides"] = {}
    return sp


def compute_market_sentiment(up: int, down: int, limit_up: int, limit_down: int, avg_index_pct: float, rsi14: float | None, low_threshold: float = 20.0) -> dict:
    """纯函数：合成 0~100 大盘情绪温度。越低越冰，极度冰点容易酝酿超跌反弹。"""
    tot = max(1, int(up) + int(down))
    breadth = (float(up) / tot) * 100.0
    limit_score = max(0.0, min(100.0, 50.0 + (int(limit_up) - int(limit_down)) * 1.2))
    mom_score = max(0.0, min(100.0, 50.0 + float(avg_index_pct) * 16.0))
    rsi_s = max(0.0, min(100.0, float(rsi14 if rsi14 is not None else 50.0)))
    score = round(0.35 * breadth + 0.20 * limit_score + 0.25 * mom_score + 0.20 * rsi_s, 1)
    score = max(0.0, min(100.0, score))
    if score <= 12:
        band, color, desc = "极度冰点", "#00D4FF", "恐慌充分释放、超卖严重，属于情绪冰点区，容易酝酿超跌反弹"
        level = 2
    elif score <= low_threshold:
        band, color, desc = "情绪冰点", "#4DA3FF", "市场情绪进入冰点区，继续下杀动能趋缓，易出现超跌反弹"
        level = 1
    elif score < 40:
        band, color, desc = "偏冷低迷", "#7CC4FF", "跌多涨少、情绪偏弱但未到冰点阈值，观望等待修复信号"
        level = 0
    elif score < 65:
        band, color, desc = "中性震荡", "#C7D3E3", "多空力量相对均衡，按个股/板块自身节奏操作"
        level = 0
    elif score < 80:
        band, color, desc = "活跃偏热", "#F5B544", "市场情绪较活跃，注意控制追高节奏"
        level = 0
    else:
        band, color, desc = "过热亢奋", "#F6465D", "情绪过热，谨防高位获利盘兑现与退潮"
        level = 0
    # 若阈值本身高于12但分数<=12且<=阈值，也标为 level 2（更深冰点的信号）
    if score <= low_threshold and score <= 12:
        level = 2
    return {
        "score": score, "band": band, "color": color, "desc": desc, "level": level,
        "up_ratio": round(breadth, 1), "rsi14": round(rsi_s, 1), "avg_pct": round(avg_index_pct, 2),
        "up": int(up), "down": int(down), "limit_up": int(limit_up), "limit_down": int(limit_down),
    }


def compute_crowding_score(amt_pctile: float, turnover_rate: float, volume_ratio: float, change_d20: float) -> float:
    """纯函数：板块拥挤度 0~100 = 成交额分位(30%) + 换手率(25%) + 量比(20%) + 20日涨幅透支(25%)。"""
    to_s = max(0.0, min(100.0, float(turnover_rate or 0.0) / 8.0 * 100.0))
    vr_s = max(0.0, min(100.0, (float(volume_ratio or 1.0) - 0.6) / 1.9 * 100.0))
    tr_s = max(0.0, min(100.0, 20.0 + float(change_d20 or 0.0) * 2.5))
    ap = max(0.0, min(100.0, float(amt_pctile or 0.0)))
    return round(0.30 * ap + 0.25 * to_s + 0.20 * vr_s + 0.25 * tr_s, 1)


def clean_board_short(name: str) -> str:
    n = str(name or "").strip()
    for suf in ("概念", "指数"):
        if n.endswith(suf) and len(n) > len(suf):
            n = n[:-len(suf)]
            break
    for suf in ("Ⅱ", "Ⅲ", "II", "III"):
        if n.endswith(suf) and len(n) > len(suf):
            n = n[:-len(suf)]
            break
    return n.strip()


def match_tencent_board(query: str, boards_pool: list[dict]) -> dict | None:
    """把板块关键词/名称匹配到腾讯板块列表（优先精确清洗名、再行业优先与最长重合）。"""
    q = clean_board_short(query)
    if not q:
        return None
    exact = []
    partial = []
    for b in boards_pool:
        bn = str(b.get("name") or "")
        cb = clean_board_short(bn)
        if not cb:
            continue
        is_hy = 1 if b.get("_btype") == "hy2" else 0
        if cb == q or bn == query:
            exact.append((is_hy, -len(bn), b))
        elif (len(cb) >= 2 and cb in q) or (len(q) >= 2 and q in cb):
            overlap = min(len(q), len(cb))
            partial.append((overlap, is_hy, -abs(len(cb) - len(q)), b))
    if exact:
        exact.sort(key=lambda x: (-x[0], x[1]))
        return exact[0][2]
    if partial:
        partial.sort(key=lambda x: (-x[0], -x[1], x[2]))
        return partial[0][3]
    return None


def etf_theme_candidates(name: str) -> list[str]:
    n = str(name or "").strip()
    out = []
    if "ETF" in n.upper():
        idx = n.upper().find("ETF")
        theme = n[:idx].strip()
    elif "基金" in n:
        theme = n.split("基金")[0].strip()
    else:
        theme = n
    if theme:
        out.append(theme)
        for pre in ("港股通", "港股", "恒生", "沪港深", "中证", "国证", "MSCI", "创业板"):
            if theme.startswith(pre) and len(theme) > len(pre) + 1:
                sub = theme[len(pre):]
                if sub not in out:
                    out.append(sub)
                break
    # 常见简称映射
    for alias in list(out) + [n]:
        if alias == "酒" and "白酒" not in out:
            out.append("白酒")
        if "创新药" in alias and "创新药" not in out:
            out.append("创新药")
    if not out and n:
        for k, v in _STOCK_THEME_HINTS.items():
            if k in n:
                out.append(v)
    else:
        for k, v in _STOCK_THEME_HINTS.items():
            if k in n and v not in out:
                out.append(v)
    return out


def build_crowding_rows(target_boards: dict[str, dict], all_boards: list[dict], board_watch_map: dict[str, str], high_threshold: float) -> list[dict]:
    """纯函数：计算各监控板块拥挤度、等级与风险说明，按拥挤度降序排列。"""
    amts = sorted(float(b.get("amount_yuan") or 0.0) for b in all_boards)
    n = len(amts)
    import bisect
    rows = []
    for code, meta in target_boards.items():
        amt = float(meta.get("amount_yuan") or 0.0)
        pctile = (bisect.bisect_right(amts, amt) / n * 100.0) if n else 50.0
        to_r = float(meta.get("turnover_rate") or 0.0)
        vr = float(meta.get("volume_ratio") or 1.0)
        d20 = float(meta.get("change_d20") if meta.get("change_d20") is not None else 0.0)
        score = compute_crowding_score(pctile, to_r, vr, d20)
        chg = meta.get("change_pct")
        inflow = meta.get("main_inflow")
        if score >= high_threshold:
            if (inflow is not None and inflow < 0) or (chg is not None and chg < 0):
                lv, col = "过度拥挤·变盘风险", "#FF7585"
                note = "高拥挤+资金/价格走弱"
            else:
                lv, col = "过度拥挤·防变盘", "#FF7585"
                note = "交易拥挤度过高"
        elif score >= min(75.0, high_threshold - 5):
            lv, col, note = "偏拥挤", "#F5B544", "热度偏高"
        elif score >= 60:
            lv, col, note = "较活跃", "#F5B544", ""
        elif score >= 40:
            lv, col, note = "正常", "#7CC4FF", ""
        else:
            lv, col, note = "冷清", "#8E9EB5", ""
        rows.append({
            "code": code, "name": meta.get("name", code),
            "watch": board_watch_map.get(code, "--"),
            "crowd": score, "level": lv, "color": col, "note": note,
            "change_pct": chg, "turnover_rate": to_r, "volume_ratio": vr, "change_d20": d20,
            "main_inflow": inflow, "amount_yuan": amt,
        })
    rows.sort(key=lambda r: r["crowd"], reverse=True)
    return rows


# ---------------- ETF 真实跟踪指数识别与中证官网官方数据 ----------------
_ETF_INDEX_MAP_CACHE: dict[str, tuple[float, dict]] = {}
_INDEX_PERF_CACHE: dict[str, tuple[float, dict]] = {}
_ETF_INDEX_FILE_LOCK = threading.Lock()

# 常见跟踪标的直查表（无表中条目也会自动走搜索+官网全名核验）
_ETF_TRACK_KNOWN_CODES = {
    "中证半导体材料设备主题指数": "931743",
    "中证1000指数": "000852",
    "中证酒指数": "399987",
    "中证香港创新药港币指数": "931787",
    "中证香港创新药指数": "931787",
    "沪深300指数": "000300",
    "中证500指数": "000905",
    "科创50指数": "000688",
    "创业板指数": "399006",
}


def _etf_index_disk_cache_path() -> Path:
    return Path(CONFIG_PATH).with_name("etf_track_index_cache.json")


def fetch_etf_tracking_meta(fund_code: str) -> dict | None:
    """获取 ETF 的跟踪标的名称与对应中证指数代码（优先本地7天缓存）。"""
    now = time.time()
    if fund_code in _ETF_INDEX_MAP_CACHE and now - _ETF_INDEX_MAP_CACHE[fund_code][0] < 12 * 3600:
        return _ETF_INDEX_MAP_CACHE[fund_code][1]

    cache_file = _etf_index_disk_cache_path()
    disk = {}
    with _ETF_INDEX_FILE_LOCK:
        try:
            if cache_file.exists():
                import json as _json
                disk = _json.loads(cache_file.read_text(encoding="utf-8")) or {}
        except Exception:
            disk = {}
    ent = disk.get(fund_code)
    if isinstance(ent, dict) and ent.get("index_code") and now - float(ent.get("ts") or 0) < 7 * 86400:
        _ETF_INDEX_MAP_CACHE[fund_code] = (now, ent)
        return ent

    import requests as _req
    sess = _req.Session()
    sess.trust_env = False
    sess.headers.update({"User-Agent": "Mozilla/5.0"})

    track_name = ""
    try:
        html = sess.get(f"https://fundf10.eastmoney.com/jbgk_{fund_code}.html", timeout=6).text
        m = re.search(r"跟踪标的</th><td>([^<]+)</td>", html)
        if m:
            track_name = m.group(1).strip()
    except Exception:
        track_name = ""

    if not track_name:
        return None

    known_code = _ETF_TRACK_KNOWN_CODES.get(track_name)
    if known_code:
        ent = {"track_name": track_name, "index_code": known_code, "ts": now}
        _ETF_INDEX_MAP_CACHE[fund_code] = (now, ent)
        with _ETF_INDEX_FILE_LOCK:
            try:
                disk[fund_code] = ent
                cache_file.write_text(json.dumps(disk, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
        return ent

    # 通用解析：东财搜索候选代码 -> 中证官网 index-perf 全名相似度核验
    def norm_t(n: str) -> str:
        n = str(n or "")
        for tok in ("收益率", "指数", "主题", "港币", "港元", "人民币", "（", "）", "(", ")"):
            n = n.replace(tok, "")
        return n.strip()

    keywords = []
    t0 = norm_t(track_name)
    if t0:
        keywords.append(t0)
        keywords.append(t0.replace("中证", "", 1) if t0.startswith("中证") else t0)
    candidates: list[str] = []
    for kw in keywords:
        if len(kw) < 2:
            continue
        try:
            r = sess.get(
                "https://searchapi.eastmoney.com/api/suggest/get",
                params={"input": kw, "type": "14", "token": "D43BF722C8E33BDC906FB0160C6D9303", "count": 10},
                timeout=5,
            ).json()
            for x in ((r.get("QuotationCodeTable") or {}).get("Data") or []):
                c = str(x.get("Code") or "")
                if re.fullmatch(r"\d{6}", c) and c not in candidates:
                    candidates.append(c)
        except Exception:
            continue
    best = None
    best_score = -1.0
    nt = norm_t(track_name)
    for c in candidates[:8]:
        try:
            data = fetch_csindex_index_perf(c)
            if not data:
                continue
            full_nm = str(data.get("index_name_all") or "")
            nf = norm_t(full_nm)
            if nf == nt and nt:
                score = 100.0
            elif nt and (nt in nf or nf in nt):
                score = 80.0
            else:
                # 字符重合度兜底
                inter = len(set(nt) & set(nf))
                score = inter / max(1, len(set(nt) | set(nf))) * 50.0
            if score > best_score:
                best_score = score
                best = c
        except Exception:
            continue
    if best and best_score >= 45.0:
        ent = {"track_name": track_name, "index_code": best, "ts": now}
        _ETF_INDEX_MAP_CACHE[fund_code] = (now, ent)
        with _ETF_INDEX_FILE_LOCK:
            try:
                disk[fund_code] = ent
                cache_file.write_text(json.dumps(disk, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
        return ent
    return None


def fetch_csindex_index_perf(index_code: str, days_back: int = 75) -> dict | None:
    """从中证指数官网拉取官方日行情序列（含收盘价、涨跌幅、成交额(亿元)、成分股数）。"""
    now = time.time()
    ck = f"{index_code}:{days_back}"
    if ck in _INDEX_PERF_CACHE and now - _INDEX_PERF_CACHE[ck][0] < 60.0:
        return _INDEX_PERF_CACHE[ck][1]
    import requests as _req
    from datetime import timedelta
    end_d = datetime.now()
    start_d = end_d - timedelta(days=days_back)
    sess = _req.Session()
    sess.trust_env = False
    sess.headers.update({"User-Agent": "Mozilla/5.0", "Referer": "https://www.csindex.com.cn/"})
    r = sess.get(
        "https://www.csindex.com.cn/csindex-home/perf/index-perf",
        params={"indexCode": index_code, "startDate": start_d.strftime("%Y%m%d"), "endDate": end_d.strftime("%Y%m%d")},
        timeout=8,
    ).json()
    raw_rows = r.get("data") or []
    if not raw_rows:
        return None
    rows = sorted(raw_rows, key=lambda x: str(x.get("tradeDate") or ""))
    closes = [float(x["close"]) for x in rows if x.get("close") is not None]
    amounts = [float(x["tradingValue"]) * 1e8 for x in rows if x.get("tradingValue") is not None]
    last = rows[-1]
    today_str = datetime.now().strftime("%Y%m%d")
    is_today_official = str(last.get("tradeDate") or "") == today_str
    d20 = (closes[-1] / closes[-21] - 1.0) * 100.0 if len(closes) >= 21 else None
    amt_last = amounts[-1] if amounts else 0.0
    prev5_amts = amounts[-6:-1] if len(amounts) >= 6 else amounts[:-1]
    vol_ratio_5 = (amt_last / (sum(prev5_amts) / len(prev5_amts))) if prev5_amts and sum(prev5_amts) > 0 else 1.0
    prev20_amts = amounts[-21:-1] if len(amounts) >= 21 else amounts[:-1]
    act_ratio_20 = (amt_last / (sum(prev20_amts) / len(prev20_amts))) if prev20_amts and sum(prev20_amts) > 0 else 1.0
    out = {
        "index_code": index_code,
        "index_name_all": last.get("indexNameCnAll") or last.get("indexNameCn") or index_code,
        "index_name_cn": last.get("indexNameCn") or index_code,
        "trade_date": str(last.get("tradeDate") or ""),
        "is_today_official": is_today_official,
        "change_pct": float(last["changePct"]) if last.get("changePct") is not None else None,
        "amount_yuan": amt_last,
        "change_d20": d20,
        "volume_ratio": vol_ratio_5,
        "act_ratio_20": act_ratio_20,
        "cons_number": last.get("consNumber"),
    }
    _INDEX_PERF_CACHE[ck] = (now, out)
    return out


def compute_index_crowding(amt_pctile: float, act_ratio_20: float, vol_ratio_5: float, change_d20: float) -> float:
    """跟踪指数拥挤度(0~100)：成交额排名分位30% + 20日量能放大(2倍封顶)25% + 5日量比(0.6~2.5映射)20% + 20日涨幅透支25%。"""
    act_s = max(0.0, min(100.0, (float(act_ratio_20 or 1.0) - 0.6) / 1.4 * 100.0))
    vr_s = max(0.0, min(100.0, (float(vol_ratio_5 or 1.0) - 0.6) / 1.9 * 100.0))
    tr_s = max(0.0, min(100.0, 20.0 + float(change_d20 or 0.0) * 2.5))
    ap = max(0.0, min(100.0, float(amt_pctile or 0.0)))
    return round(0.30 * ap + 0.25 * act_s + 0.20 * vr_s + 0.25 * tr_s, 1)


def fetch_sentiment_and_crowding(watchlist_secids: list[str], cs_prefs: dict) -> dict:
    """后台工作线程：大盘情绪温度 + 自选逐行对齐。ETF 用真实跟踪指数官方数据，个股用所属板块数据。"""
    import stock_client
    from concurrent.futures import ThreadPoolExecutor

    sp = clean_cs_prefs(cs_prefs)
    snap = stock_client.fetch_market_snapshot(10, False) or {}
    up = int(snap.get("up") or 0)
    down = int(snap.get("down") or 0)
    lu = int(snap.get("limit_up") or 0)
    ld = int(snap.get("limit_down") or 0)

    idx_ids = ["1.000001", "0.399001", "0.399006", "1.000688"]
    try:
        qs = stock_client._fetch_tencent_quotes(idx_ids + list(watchlist_secids or [])[:50], 6) or {}
    except Exception:
        qs = {}
    pcts = [float(qs[s].change_percent) for s in idx_ids if qs.get(s) and qs[s].change_percent is not None]
    avg_pct = sum(pcts) / len(pcts) if pcts else 0.0

    rsi14 = None
    try:
        sh_rows = _tx_daily_kline_rows("1.000001", 45, 8.0)
        closes = [float(c) for _d, c, _a in sh_rows if c and c > 0]
        if closes:
            rsi14 = stock_client.calculate_technicals(closes).get("rsi14")
    except Exception:
        rsi14 = None

    senti = compute_market_sentiment(up, down, lu, ld, avg_pct, rsi14, sp["low_threshold"])
    senti["up"], senti["down"], senti["limit_up"], senti["limit_down"] = up, down, lu, ld

    # 板块池仅用于个股行与手动绑定匹配（ETF 默认走真实跟踪指数，不再用同名概念板块凑数）
    pool = []
    try:
        hy2 = stock_client.fetch_boards("hy2", timeout=8, force=False) or []
        gn = stock_client.fetch_boards("gn", timeout=8, force=False) or []
        gn_clean = [b for b in gn if not any(w in str(b.get("name", "")) for w in NON_THEME_BOARD_WORDS) and (b.get("total_count") or 0) > 0]
        for b in hy2:
            row = dict(b)
            row["_btype"] = "hy2"
            pool.append(row)
        for b in gn_clean:
            row = dict(b)
            row["_btype"] = "gn"
            pool.append(row)
    except Exception:
        pool = []

    wset = list(dict.fromkeys(list(watchlist_secids or [])))

    # 并发解析自选中的 ETF 跟踪指数
    etf_idx_map: dict[str, dict] = {}

    def _resolve_one(sid: str):
        fund_code = sid.split(".", 1)[1] if "." in sid else sid
        try:
            meta = fetch_etf_tracking_meta(fund_code)
            if not meta:
                return sid, None
            perf = fetch_csindex_index_perf(meta["index_code"])
            if not perf:
                return sid, None
            return sid, perf
        except Exception:
            return sid, None

    with ThreadPoolExecutor(max_workers=5) as ex:
        for sid, perf in ex.map(_resolve_one, wset):
            if perf is not None:
                etf_idx_map[sid] = perf

    # 先组装原始行，并收集用到的板块 code 计算板块级拥挤度
    raw_items = []
    board_refs: dict[str, dict] = {}
    pool_by_code = {str(b["code"]): b for b in pool}

    for sid in wset:
        q = qs.get(sid)
        sec_name = q.name if (q and q.name) else str(sid)
        sec_price = q.price if q else None
        sec_chg = q.change_percent if q else None
        is_fund = "ETF" in sec_name.upper() or "基金" in sec_name

        # 手动绑定优先（支持输 6 位指数代码直接绑定指数）
        ov = None
        has_ov = sid in sp["item_board_overrides"]
        if has_ov:
            ov = str(sp["item_board_overrides"].get(sid) or "").strip()

        idx_perf = None
        board = None
        board_label = ""
        if has_ov and not ov:
            board_label = "未绑定板块"
        elif has_ov and ov:
            if re.fullmatch(r"\d{6}", ov):
                try:
                    idx_perf = fetch_csindex_index_perf(ov)
                except Exception:
                    idx_perf = None
            if idx_perf is not None:
                board_label = f"{idx_perf['index_name_cn']}({ov})"
            else:
                board = match_tencent_board(ov, pool)
                board_label = str(board["name"]) if board else f"未找到「{ov[:5]}」"
        else:
            # 自动模式：是 ETF 且成功识别跟踪指数 -> 用真实跟踪指数；否则用名称匹配板块
            if is_fund and sid in etf_idx_map:
                idx_perf = etf_idx_map[sid]
                board_label = str(idx_perf["index_name_cn"])
            else:
                for c in etf_theme_candidates(sec_name):
                    board = match_tencent_board(c, pool)
                    if board:
                        break
                board_label = str(board["name"]) if board else "未匹配板块"

        if board is not None:
            board_refs[str(board["code"])] = board

        raw_items.append({
            "secid": sid, "is_extra": False, "sec_name": sec_name, "sec_price": sec_price, "sec_chg": sec_chg,
            "idx_perf": idx_perf, "board": board, "board_label": board_label,
        })

    extra_items = []
    for bname in sp["custom_boards"]:
        mb = match_tencent_board(bname, pool)
        extra_items.append({"custom_label": bname, "board": mb, "board_label": str(mb["name"]) if mb else f"未找到「{bname[:5]}」"})
        if mb:
            board_refs[str(mb["code"])] = mb

    crowd_by_board = {}
    if board_refs:
        for r in build_crowding_rows(board_refs, pool, {}, sp["crowd_threshold"]):
            crowd_by_board[str(r["code"])] = r

    # 计算所有指数行的成交额分位（在监控的指数集合内部比较）
    idx_amts = sorted(v["amount_yuan"] for v in (it["idx_perf"] for it in raw_items if it["idx_perf"] is not None) if v["amount_yuan"] > 0)
    import bisect

    def make_row_from_item(secid, is_extra, sec_name, sec_price, sec_chg, idx_perf, board, board_label, custom_label=""):
        base = {
            "secid": secid, "is_extra": is_extra, "sec_name": sec_name,
            "sec_price": sec_price, "sec_chg": sec_chg, "custom_label": custom_label,
            "board_name": board_label, "is_index": bool(idx_perf is not None),
        }
        if idx_perf is not None:
            amt = float(idx_perf.get("amount_yuan") or 0.0)
            pctile = (bisect.bisect_right(idx_amts, amt) / len(idx_amts) * 100.0) if idx_amts else 50.0
            d20 = idx_perf.get("change_d20")
            score = compute_index_crowding(pctile, idx_perf.get("act_ratio_20"), idx_perf.get("volume_ratio"), d20 or 0.0)
            chg_disp = idx_perf.get("change_pct") if idx_perf.get("is_today_official") else sec_chg
            base.update({
                "code": f"IDX_{idx_perf['index_code']}",
                "index_code": idx_perf["index_code"],
                "crowd": score,
                "change_pct": chg_disp,
                "change_d20": d20,
                "volume_ratio": idx_perf.get("volume_ratio"),
                "amount_yi": round(amt / 1e8, 1),
                "turnover_rate": None,
                "main_inflow": None,
                "amount_yuan": amt,
            })
        elif board is not None and str(board["code"]) in crowd_by_board:
            cr = crowd_by_board[str(board["code"])]
            base.update(cr)
            base.update({
                "board_name": board_label,
                "code": str(board["code"]),
                "is_index": False,
                "amount_yi": round(float(cr.get("amount_yuan") or 0.0) / 1e8, 1),
            })
        else:
            base.update({
                "code": f"NOBOARD_{secid}" if secid else f"NOBOARD_X_{custom_label}",
                "crowd": None, "level": "未计算拥挤度", "color": "#8E9EB5", "note": "",
                "change_pct": None, "turnover_rate": None, "volume_ratio": None,
                "change_d20": None, "main_inflow": None, "amount_yuan": 0, "amount_yi": None,
            })
            return base

        # 拥挤状态等级文字（指数与板块统一口径）
        sc = base["crowd"]
        hi_th = float(sp["crowd_threshold"])
        if sc >= hi_th:
            lv = "过度拥挤·防变盘"
        elif sc >= min(75.0, hi_th - 5):
            lv = "偏拥挤"
        elif sc >= 60:
            lv = "较活跃"
        elif sc >= 40:
            lv = "正常"
        else:
            lv = "冷清"
        base["level"] = lv
        return base

    rows = [
        make_row_from_item(it["secid"], False, it["sec_name"], it["sec_price"], it["sec_chg"], it["idx_perf"], it["board"], it["board_label"])
        for it in raw_items
    ]
    extra_rows = [
        make_row_from_item("", True, f"额外监控：{it['custom_label']}", None, None, None, it["board"], it["board_label"], it["custom_label"])
        for it in extra_items
    ]
    extra_rows.sort(key=lambda r: (r["crowd"] is None, -(r["crowd"] or 0.0)))
    all_rows = rows + extra_rows

    seen_codes = set()
    hot_rows = []
    for r in all_rows:
        if r["crowd"] is not None and r["crowd"] >= sp["crowd_threshold"] and r["code"] not in seen_codes:
            seen_codes.add(r["code"])
            hot_rows.append(r)

    unmapped = [it["sec_name"] for it in raw_items if it["idx_perf"] is None and it["board"] is None]
    return {
        "ok": True, "time": datetime.now().strftime("%H:%M:%S"),
        "senti": senti, "crowd_rows": all_rows, "hot_rows": hot_rows, "unmapped": unmapped[:8],
        "monitored_count": sum(1 for r in all_rows if r["crowd"] is not None), "prefs": sp,
    }


ALERT_CONDITIONS = (
    ("price_above", "价格高于"),
    ("price_below", "价格低于"),
    ("pct_above", "涨幅超过(%)"),
    ("pct_below", "跌幅超过(%)"),
    ("ma_price_cross_up", "股价上穿均线"),
    ("ma_price_cross_down", "股价下穿均线"),
    ("ma_price_above", "股价高于均线"),
    ("ma_price_below", "股价低于均线"),
    ("ma_gold_cross", "均线金叉(短,长)"),
    ("ma_dead_cross", "均线死叉(短,长)"),
)


ALERT_COND_MAP = dict(ALERT_CONDITIONS)


ALERT_COND_LABEL_TO_KEY = {label: key for key, label in ALERT_CONDITIONS}


def _fmt_wan_price(value):
    return f"{value:.3f}".rstrip("0").rstrip(".") if value is not None else "—"


def _rsi_prev_value(closes, period=14):
    if len(closes) <= period + 1:
        return None
    from stock_client import calculate_technicals
    return calculate_technicals(closes[:-1])["rsi14"]


def evaluate_screen_strategy(strategy_key, bars, item):
    """纯函数：判断个股是否命中策略，返回 (是否命中, 关键数值展示, 入选理由)。bars 为日K六元组列表。"""
    pct = item.get("change_pct") or 0.0
    main_inflow = item.get("main_inflow")
    amount = item.get("amount_yuan") or 0.0

    if strategy_key == "inflow_strong":
        if main_inflow is None or main_inflow < 50_000_000:
            return False, "", ""
        ratio = (main_inflow / amount * 100) if amount > 0 else 0.0
        if ratio < 4.0:
            return False, "", ""
        metric = f"{main_inflow / 1e8:.2f} 亿 ({ratio:.1f}%)"
        reason = f"主力净流入超 5000 万，占成交额 {ratio:.1f}%"
        return True, metric, reason

    if strategy_key in ("five_ma_bull", "ma610_break"):
        # 五线多头 / 突破MA610 需要至少 616 根日K计算 MA610 及其 5 日前数值
        if not bars or len(bars) < 616:
            return False, "", ""
        closes_long = []
        vols_long = []
        for r in bars:
            try:
                c, v = float(r[2]), float(r[5])
            except (TypeError, ValueError, IndexError):
                continue
            if c > 0:
                closes_long.append(c)
                vols_long.append(max(0.0, v))
        if len(closes_long) < 616:
            return False, "", ""
        lc = closes_long[-1]
        ma5_l = sum(closes_long[-5:]) / 5
        ma21_l = sum(closes_long[-21:]) / 21
        ma34_l = sum(closes_long[-34:]) / 34
        ma55_l = sum(closes_long[-55:]) / 55
        ma610_l = sum(closes_long[-610:]) / 610

        if strategy_key == "five_ma_bull":
            if lc > ma5_l > ma21_l > ma34_l > ma55_l > ma610_l:
                dev610 = (lc / ma610_l - 1.0) * 100.0
                metric = f"离MA610 +{dev610:.1f}%"
                reason = f"股价站上5/21/34/55/610五线且严格多头排列（MA610 {ma610_l:.2f}）"
                return True, metric, reason
            return False, "", ""

        # ma610_break：今日或近5日内从MA610下方突破到上方，且放量上攻
        if lc <= ma610_l or pct <= 0:
            return False, "", ""
        ma610_prev1 = sum(closes_long[-611:-1]) / 610
        ma610_prev5 = sum(closes_long[-615:-5]) / 610
        today_cross = closes_long[-2] <= ma610_prev1
        recent_cross = today_cross or (closes_long[-6] <= ma610_prev5)
        if not recent_cross:
            return False, "", ""
        prev5_vols = [v for v in vols_long[-6:-1] if v > 0]
        avg_v5 = sum(prev5_vols) / len(prev5_vols) if prev5_vols else 0.0
        vol_x = (vols_long[-1] / avg_v5) if avg_v5 > 0 else 0.0
        vr = item.get("volume_ratio")
        vr_val = float(vr) if vr and float(vr) > 0 else 0.0
        vol_ok = (vr_val >= 1.2) or (vol_x >= 1.2)
        if not vol_ok:
            return False, "", ""
        cross_lbl = "今日上穿" if today_cross else "近5日上穿"
        metric = f"量比 {max(vr_val, vol_x):.2f}"
        reason = f"{cross_lbl} MA610（{ma610_l:.2f}）并站稳，量能放大确认"
        return True, metric, reason

    if strategy_key in ("break_ma21", "ma_dead_cross"):
        if not bars or len(bars) < 24:
            return False, "", ""
        cl_r = []
        for r in bars:
            try:
                c = float(r[2])
            except (TypeError, ValueError, IndexError):
                continue
            if c > 0:
                cl_r.append(c)
        if len(cl_r) < 23:
            return False, "", ""
        lc = cl_r[-1]
        ma21_now = sum(cl_r[-21:]) / 21
        ma21_prev = sum(cl_r[-22:-1]) / 21

        if strategy_key == "break_ma21":
            if lc < ma21_now:
                dev = (lc / ma21_now - 1.0) * 100.0
                just_today = cl_r[-2] >= ma21_prev
                metric = f"{dev:+.2f}%"
                prefix = "今日刚跌破" if just_today else "运行于下方"
                reason = f"{prefix} MA21（{ma21_now:.2f}），偏离 {dev:+.2f}%，注意中线走弱风险"
                return True, metric, reason
            return False, "", ""

        # ma_dead_cross：MA5 死叉 MA21（patrol 差集机制保证仅新进入死叉状态时角标提醒）
        ma5_now = sum(cl_r[-5:]) / 5
        ma5_prev = sum(cl_r[-6:-1]) / 5
        if ma5_now < ma21_now:
            crossed_today = ma5_prev >= ma21_prev
            diff_pct = (ma5_now / ma21_now - 1.0) * 100.0
            metric = f"{ma5_now:.2f}/{ma21_now:.2f}"
            lbl = "今日形成死叉" if crossed_today else "死叉状态延续"
            reason = f"MA5/MA21 死叉（{lbl}）：MA5 {ma5_now:.2f} 低于 MA21 {ma21_now:.2f}（{diff_pct:+.2f}%）"
            return True, metric, reason
        return False, "", ""

    if not bars or len(bars) < 26:
        return False, "", ""
    closes = [r[2] for r in bars]
    highs = [r[3] for r in bars]
    vols = [r[5] for r in bars]
    last_close = closes[-1]

    from stock_client import calculate_technicals, _ema
    t_now = calculate_technicals(closes)
    ma5, ma10, ma20 = t_now["ma5"], t_now["ma10"], t_now["ma20"]
    if None in (ma5, ma10, ma20):
        return False, "", ""

    if strategy_key == "macd_gold":
        t_prev = calculate_technicals(closes[:-1])
        dif, dea = t_now["macd_dif"], t_now["macd_signal"]
        pdif, pdea = t_prev["macd_dif"], t_prev["macd_signal"]
        if None in (dif, dea, pdif, pdea):
            return False, "", ""
        if pdif <= pdea and dif > dea:
            metric = f"DIF {dif:.3f} / DEA {dea:.3f}"
            return True, metric, f"MACD 金叉形成，柱体 {t_now['macd_hist']:+.3f}"
        return False, "", ""

    if strategy_key == "ma_bull":
        if ma5 > ma10 > ma20 and last_close > ma20 and pct > 0:
            metric = f"{ma5:.2f}/{ma10:.2f}/{ma20:.2f}"
            return True, metric, f"MA5>MA10>MA20，股价站上 MA20（涨 {pct:+.2f}%）"
        return False, "", ""

    if strategy_key == "vol_break":
        prior_high = max(highs[-21:-1]) if len(highs) >= 21 else max(highs[:-1])
        prior_vols = vols[-6:-1] if len(vols) >= 6 else vols[:-1]
        avg_vol = sum(prior_vols) / len(prior_vols) if prior_vols else 0.0
        vol_ratio_x = (vols[-1] / avg_vol) if avg_vol > 0 else 0.0
        if last_close >= prior_high and prior_high > 0 and vol_ratio_x >= 1.8 and pct > 0:
            metric = f"放量 {vol_ratio_x:.2f} 倍"
            return True, metric, f"成交量放大 {vol_ratio_x:.2f} 倍，收盘创 20 日新高"
        return False, "", ""

    if strategy_key == "rsi_rebound":
        rsi_now = t_now["rsi14"]
        rsi_prev = _rsi_prev_value(closes)
        if rsi_now is None or rsi_prev is None:
            return False, "", ""
        if rsi_prev < 35 and rsi_now > rsi_prev and pct > 0:
            metric = f"RSI14 {rsi_prev:.1f}→{rsi_now:.1f}"
            return True, metric, f"RSI 超卖区（{rsi_prev:.1f}）回升至 {rsi_now:.1f}，当日收红"
        return False, "", ""

    if strategy_key == "strong_trend":
        closes_ma20_prev = closes[:-5]
        ma20_prev = sum(closes_ma20_prev[-20:]) / 20 if len(closes_ma20_prev) >= 20 else None
        chg20 = item.get("change_d20")
        chg5 = item.get("change_d5")
        # 若接口快照没有多日涨幅，则用K线收盘价直接计算，保证口径准确
        chg20_calc = (last_close / closes[-21] - 1) * 100 if len(closes) >= 21 and closes[-21] else None
        chg5_calc = (last_close / closes[-6] - 1) * 100 if len(closes) >= 6 and closes[-6] else None
        c20 = chg20_calc if chg20_calc is not None else chg20
        c5 = chg5_calc if chg5_calc is not None else chg5
        if None in (c20, c5, ma20_prev):
            return False, "", ""
        if c20 >= 12 and c5 >= 0 and last_close > ma20 and ma20 > ma20_prev:
            metric = f"20日 {c20:+.1f}%"
            return True, metric, f"20日涨 {c20:+.1f}%、5日涨 {c5:+.1f}%，MA20 持续上行"
        return False, "", ""

    return False, "", ""


def _quote_to_screener_item(q) -> dict:
    """将 StockQuote 转为选股策略兼容的 item 字典（供自选股/自定义名单巡检使用）。"""
    return {
        "secid": q.secid,
        "symbol": q.symbol,
        "name": q.name,
        "market": q.market or "A股",
        "price": q.price,
        "change": q.change,
        "previous_close": q.previous_close,
        "change_pct": q.change_percent or 0.0,
        "turnover_rate": q.turnover_rate,
        "volume_ratio": q.volume_ratio,
        "amplitude": q.amplitude,
        "amount_yuan": q.amount or 0.0,
        "main_inflow": None,
        "pe": q.pe,
        "pb": q.pb,
        "market_cap": q.total_market_cap,
    }


def _tag_for_pct(pct):
    if pct is None:
        return "flat"
    return "up" if pct > 0 else "down" if pct < 0 else "flat"


def _pct_col(pct):
    if pct is None:
        return UI_MUTED
    return UI_UP if pct > 0 else UI_DOWN if pct < 0 else UI_TEXT


def _fmt_inflow(value):
    if value is None:
        return "—"
    sign = "+" if value > 0 else ""
    return sign + format_large_number(value)


def _sort_dicts(rows: list, key: str, desc: bool) -> list:
    present = [r for r in rows if r.get(key) is not None and r.get(key) != ""]
    missing = [r for r in rows if r.get(key) is None or r.get(key) == ""]
    try:
        present.sort(key=lambda r: r.get(key), reverse=desc)
    except TypeError:
        present.sort(key=lambda r: str(r.get(key)), reverse=desc)
    return present + missing


"""技术面深度诊断模块：纯函数指标计算引擎 + NewsApp 界面方法（构建脚本合并进 app.py）。"""


def _diag_clamp(v, lo, hi):
    return max(lo, min(hi, v))


def _diag_sma_series(vals: list[float], n: int) -> list[float | None]:
    out: list[float | None] = []
    s = 0.0
    for i, v in enumerate(vals):
        s += v
        if i >= n:
            s -= vals[i - n]
        out.append(s / n if i >= n - 1 else None)
    return out


def _diag_ema_series(vals: list[float], n: int) -> list[float]:
    if not vals:
        return []
    alpha = 2.0 / (n + 1.0)
    out = [float(vals[0])]
    for v in vals[1:]:
        out.append(out[-1] + alpha * (float(v) - out[-1]))
    return out


def _diag_kdj_series(highs: list[float], lows: list[float], closes: list[float], n: int = 9):
    ks, ds, js = [], [], []
    k = d = 50.0
    for i, c in enumerate(closes):
        lo = min(lows[max(0, i - n + 1): i + 1])
        hi = max(highs[max(0, i - n + 1): i + 1])
        rsv = (c - lo) / (hi - lo) * 100.0 if hi > lo else 50.0
        k = (2.0 / 3.0) * k + (1.0 / 3.0) * rsv
        d = (2.0 / 3.0) * d + (1.0 / 3.0) * k
        j = 3.0 * k - 2.0 * d
        ks.append(k)
        ds.append(d)
        js.append(j)
    return ks, ds, js


def _diag_rsi_series(closes: list[float], n: int = 14) -> list[float | None]:
    if len(closes) <= n:
        return [None] * len(closes)
    gains = []
    losses = []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(0.0, diff))
        losses.append(max(0.0, -diff))
    avg_g = sum(gains[:n]) / n
    avg_l = sum(losses[:n]) / n
    out: list[float | None] = [None] * n

    def _calc(g, l):
        if l == 0:
            return 100.0 if g > 0 else 50.0
        rs = g / l
        return 100.0 - 100.0 / (1.0 + rs)

    out.append(_calc(avg_g, avg_l))
    for i in range(n, len(gains)):
        avg_g = (avg_g * (n - 1) + gains[i]) / n
        avg_l = (avg_l * (n - 1) + losses[i]) / n
        out.append(_calc(avg_g, avg_l))
    return out


def _diag_atr(highs: list[float], lows: list[float], closes: list[float], n: int = 14) -> float:
    if len(closes) < 2:
        return 0.0
    trs = []
    for i in range(1, len(closes)):
        trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    if not trs:
        return 0.0
    m = min(n, len(trs))
    atr = sum(trs[:m]) / m
    for tr in trs[m:]:
        atr = (atr * (n - 1) + tr) / n
    return atr


def _diag_fp(v: float | None) -> str:
    if v is None:
        return "--"
    return f"{v:.3f}" if abs(v) < 10 else f"{v:.2f}"


def _diag_cross_up(a: list[float], b: list[float], within: int = 1) -> bool:
    n = len(a)
    for i in range(max(1, n - within), n):
        if a[i] > b[i] and a[i - 1] <= b[i - 1]:
            return True
    return False


def _diag_cross_down(a: list[float], b: list[float], within: int = 1) -> bool:
    n = len(a)
    for i in range(max(1, n - within), n):
        if a[i] < b[i] and a[i - 1] >= b[i - 1]:
            return True
    return False


def compute_ma_position(daily: list, price=None, periods=(5, 21, 34, 55, 610)) -> dict:
    """计算实时股价相对指定周期均线的数值、偏离幅度、均线方向与多空排列状态。

    与预警口径一致：剔除当日未完结K线后，用历史收盘价叠加最新实时价计算当前均线值。
    """
    pts = []
    for r in daily or []:
        try:
            d, c = str(r[0]), float(r[2])
            if c > 0:
                pts.append((d, c))
        except (TypeError, ValueError, IndexError):
            continue
    today_str = datetime.now().strftime("%Y-%m-%d")
    q_price = float(price) if price and float(price) > 0 else None
    if pts and pts[-1][0] >= today_str:
        base = [c for _, c in pts[:-1]]
        ref_price = q_price if q_price is not None else pts[-1][1]
    else:
        base = [c for _, c in pts]
        ref_price = q_price if q_price is not None else (pts[-1][1] if pts else None)
    if not ref_price or ref_price <= 0 or not base:
        return {
            "price": ref_price or 0.0, "rows": [], "above_count": 0, "total_valid": 0,
            "align_label": "数据不足", "align_tone": "neutral",
            "summary_text": "均线样本数据不足，暂无法计算位置分布。",
            "support_text": "--", "resistance_text": "--",
        }
    today_closes = base + [ref_price]
    raw_rows = []
    for n in periods:
        n = int(n)
        ma_now = sum(today_closes[-n:]) / n if len(today_closes) >= n else None
        slope_pct = None
        if ma_now is not None and len(base) >= n + 5:
            prev = sum(base[-n - 5:-5]) / n
            if prev > 0:
                slope_pct = (ma_now - prev) / prev * 100.0
        elif ma_now is not None and len(base) >= n + 1:
            prev = sum(base[-n - 1:-1]) / n
            if prev > 0:
                slope_pct = (ma_now - prev) / prev * 100.0
        if slope_pct is None:
            slope_text, slope_dir = "--", 0
        elif slope_pct > 0.12:
            slope_text, slope_dir = "向上 ↑", 1
        elif slope_pct < -0.12:
            slope_text, slope_dir = "向下 ↓", -1
        else:
            slope_text, slope_dir = "走平 →", 0
        dev_pct = (ref_price - ma_now) / ma_now * 100.0 if ma_now else None
        above = (ref_price >= ma_now) if ma_now is not None else None
        raw_rows.append({
            "period": n, "ma": ma_now, "ma_text": _diag_fp(ma_now),
            "dev_pct": dev_pct, "dev_text": (f"{dev_pct:+.2f}%" if dev_pct is not None else "--"),
            "above": above, "pos_text": ("上方" if above else "下方") if above is not None else "--",
            "slope5_pct": slope_pct, "slope_text": slope_text, "slope_dir": slope_dir,
            "role": "--", "is_nearest_support": False, "is_nearest_resistance": False,
        })
    valid = [r for r in raw_rows if r["ma"] is not None]
    # 股价在某均线上方（r["above"]为True）→ 该均线在股价下方，构成支撑；下方则构成压力
    sup_candidates = sorted([r for r in valid if r["above"] is True], key=lambda r: r["ma"], reverse=True)
    res_candidates = sorted([r for r in valid if r["above"] is False], key=lambda r: r["ma"])
    nearest_sup = sup_candidates[0] if sup_candidates else None
    nearest_res = res_candidates[0] if res_candidates else None
    for r in raw_rows:
        if r["ma"] is None:
            continue
        if r["above"]:
            if r is nearest_sup:
                r["role"] = "最近支撑 ★"
                r["is_nearest_support"] = True
            else:
                r["role"] = "下方支撑"
        else:
            if r is nearest_res:
                r["role"] = "最近压力 ★"
                r["is_nearest_resistance"] = True
            else:
                r["role"] = "上方压力"
    above_count = sum(1 for r in valid if r["above"])
    total_valid = len(valid)
    mas_in_order = [r["ma"] for r in sorted(valid, key=lambda r: r["period"])]
    strict_bull = total_valid >= 3 and all(mas_in_order[i] > mas_in_order[i + 1] for i in range(total_valid - 1))
    strict_bear = total_valid >= 3 and all(mas_in_order[i] < mas_in_order[i + 1] for i in range(total_valid - 1))
    if strict_bull and above_count == total_valid:
        align_label, align_tone = "标准多头排列", "strong"
    elif strict_bull:
        align_label, align_tone = "均线多头排列", "bullish"
    elif strict_bear:
        align_label, align_tone = "均线空头排列", "bad"
    else:
        align_label, align_tone = "均线交织震荡", "warn"
    sup_txt = f"MA{nearest_sup['period']} {_diag_fp(nearest_sup['ma'])}" if nearest_sup else "无（低于全部均线）"
    res_txt = f"MA{nearest_res['period']} {_diag_fp(nearest_res['ma'])}" if nearest_res else "无（站上全部均线）"
    summary_text = f"站上 {above_count}/{total_valid} 条均线 ｜ 最近支撑 {sup_txt} · 最近压力 {res_txt}"
    return {
        "price": ref_price, "rows": raw_rows,
        "above_count": above_count, "total_valid": total_valid,
        "align_label": align_label, "align_tone": align_tone,
        "summary_text": summary_text, "support_text": sup_txt, "resistance_text": res_txt,
    }


def draw_ma_position_strip(canvas, mp: dict) -> None:
    """在画布上绘制股价与 MA5/21/34/55/610 的相对位置标尺（上：现价；下：彩色均线刻度）。"""
    if canvas is None:
        return
    try:
        canvas.delete("all")
    except tk.TclError:
        return
    rows = [r for r in (mp.get("rows") or []) if r.get("ma") is not None]
    price = mp.get("price")
    w = max(260, int(canvas.winfo_width() or 1020))
    h = 58
    bg = "#0F1621"
    canvas.configure(height=h, bg=bg)
    if not rows or not price:
        canvas.create_text(w // 2, h // 2, text="均线位置标尺加载中…", font=(FONT_FAMILY, 9), fill=UI_MUTED)
        return
    vals = [r["ma"] for r in rows] + [price]
    pmin, pmax = min(vals), max(vals)
    span = (pmax - pmin) if pmax > pmin else max(price * 0.02, 0.001)
    lo, hi = pmin - span * 0.08, pmax + span * 0.08

    def x_of(v):
        return 36 + (v - lo) / (hi - lo) * (w - 72)

    y_line = 31
    canvas.create_line(x_of(lo), y_line, x_of(hi), y_line, fill="#2A3648", width=2)

    # 均线刻度与标签（自动拉开最小间距防重叠）
    items = sorted(rows, key=lambda r: r["ma"])
    labels = []
    for r in items:
        tx = x_of(r["ma"])
        col = MA_COLORS.get(r["period"], "#D5E0F0")
        canvas.create_line(tx, y_line - 10, tx, y_line + 9, fill=col, width=2)
        labels.append([tx, tx, f"MA{r['period']}", col])
    min_gap = 52
    for _ in range(12):
        for i in range(1, len(labels)):
            if labels[i][1] - labels[i - 1][1] < min_gap:
                mid = (labels[i][1] + labels[i - 1][1]) / 2.0
                labels[i - 1][1] = mid - min_gap / 2.0
                labels[i][1] = mid + min_gap / 2.0
    for tx, lx, txt, col in labels:
        lx = max(34, min(w - 34, lx))
        if abs(lx - tx) > 2:
            canvas.create_line(tx, y_line + 9, lx, y_line + 17, fill=col, width=1)
        canvas.create_text(lx, y_line + 18, text=txt, font=(MONO_FAMILY, 8, "bold"), fill=col, anchor="n")

    px = x_of(price)
    canvas.create_line(px, 12, px, y_line + 11, fill="#E8EEF7", width=1, dash=(3, 2))
    canvas.create_polygon(px, y_line - 6, px + 5, y_line, px, y_line + 6, px - 5, y_line, fill="#FFFFFF", outline="")
    lpx = max(62, min(w - 62, px))
    canvas.create_text(lpx, 2, text=f"现价 {_diag_fp(price)}", font=(MONO_FAMILY, 9, "bold"), fill="#F0B90B", anchor="n")


def compute_technical_diagnosis(daily: list, quote=None) -> dict:
    """基于日K元组 (date, open, close, high, low, vol) 计算综合技术诊断。

    返回结构化字典（评分/评级/买卖与风险信号/六维体检/支撑压力与止损/操作策略）。
    所有结论仅为规则化技术指标参考，不构成投资建议。
    """
    import math as _math

    rows = []
    for r in daily or []:
        try:
            d, o, c, h, l, v = r[0], float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])
            if c > 0 and h > 0 and l > 0:
                rows.append((str(d), o, c, h, l, max(0.0, v)))
        except (TypeError, ValueError, IndexError):
            continue

    if len(rows) < 30:
        return {
            "insufficient": True,
            "score": None,
            "rating": "K线样本不足",
            "tone": "neutral",
            "summary": f"仅获取到 {len(rows)} 根有效日K线（至少需 30 根），暂无法给出可靠技术诊断。",
            "signals": [{"kind": "info", "title": "历史数据不足", "detail": "新股、次新股或长期停牌复牌标的指标参考意义有限，建议结合公告与基本面观察。", "strength": 50}],
            "dimensions": [],
            "levels": {},
            "plan": {"buy": "样本不足，暂不给出买入参考条件。", "hold": "样本不足，请结合成本与仓位控制风险。"},
            "bar_count": len(rows),
            "last_date": rows[-1][0] if rows else "--",
            "ma_position": compute_ma_position(rows, getattr(quote, "price", None)),
        }

    closes = [r[2] for r in rows]
    highs = [r[3] for r in rows]
    lows = [r[4] for r in rows]
    vols = [r[5] for r in rows]

    q_price = getattr(quote, "price", None) if quote is not None else None
    price = float(q_price) if q_price and q_price > 0 else closes[-1]
    ma_vals = {n: _diag_sma_series(closes, n) for n in (5, 6, 10, 20, 60)}
    ma5 = ma_vals[5][-1] or price
    ma10 = ma_vals[10][-1] or price
    ma20 = ma_vals[20][-1] or price
    ma60 = ma_vals[60][-1] if len(closes) >= 60 else None
    ma20_prev5 = ma_vals[20][-6] or ma20
    ma6 = ma_vals[6][-1] or price

    e12 = _diag_ema_series(closes, 12)
    e26 = _diag_ema_series(closes, 26)
    dif = [a - b for a, b in zip(e12, e26)]
    dea = _diag_ema_series(dif, 9)
    hist = [2.0 * (a - b) for a, b in zip(dif, dea)]
    k_list, d_list, j_list = _diag_kdj_series(highs, lows, closes, 9)
    rsi6_s = _diag_rsi_series(closes, 6)
    rsi14_s = _diag_rsi_series(closes, 14)
    rsi6 = rsi6_s[-1] if rsi6_s[-1] is not None else 50.0
    rsi6_prev = rsi6_s[-2] if len(rsi6_s) > 1 and rsi6_s[-2] is not None else rsi6
    rsi14 = rsi14_s[-1] if rsi14_s[-1] is not None else 50.0
    k, d, j = k_list[-1], d_list[-1], j_list[-1]

    last20_closes = closes[-20:]
    mid = sum(last20_closes) / len(last20_closes)
    std20 = _math.sqrt(sum((c - mid) ** 2 for c in last20_closes) / len(last20_closes))
    boll_mid, boll_up, boll_low = mid, mid + 2 * std20, mid - 2 * std20

    atr14 = _diag_atr(highs, lows, closes, 14) or (price * 0.02)
    prev5_vols = [v for v in vols[-6:-1] if v > 0]
    avg5_vol = sum(prev5_vols) / len(prev5_vols) if prev5_vols else (vols[-1] or 1.0)
    bar_vol_ratio = (vols[-1] / avg5_vol) if avg5_vol > 0 and vols[-1] > 0 else 1.0
    q_vr = getattr(quote, "volume_ratio", None) if quote is not None else None
    vol_ratio5 = float(q_vr) if q_vr and q_vr > 0 else bar_vol_ratio
    vol_ratio_bar = bar_vol_ratio

    prev_high_20 = max(highs[-21:-1]) if len(highs) >= 21 else max(highs[:-1])
    prev_low_20 = min(lows[-21:-1]) if len(lows) >= 21 else min(lows[:-1])
    high_20, low_20 = max(highs[-20:] + [price]), min(lows[-20:] + [price])
    high_60 = max(highs[-60:] + [price])
    low_60 = min(lows[-60:] + [price])

    chg1 = (price / closes[-2] - 1.0) * 100.0 if closes[-2] else 0.0
    chg5 = (price / closes[-6] - 1.0) * 100.0 if len(closes) >= 6 and closes[-6] else 0.0
    chg20 = (price / closes[-21] - 1.0) * 100.0 if len(closes) >= 21 and closes[-21] else 0.0
    bias20 = (price - ma20) / ma20 * 100.0 if ma20 else 0.0
    bias6 = (price - ma6) / ma6 * 100.0 if ma6 else 0.0

    rets = [closes[i] / closes[i - 1] - 1.0 for i in range(len(closes) - 19, len(closes)) if closes[i - 1] > 0]
    if len(rets) >= 2:
        mean_r = sum(rets) / len(rets)
        vol_20d = _math.sqrt(sum((r - mean_r) ** 2 for r in rets) / (len(rets) - 1)) * _math.sqrt(252) * 100.0
    else:
        vol_20d = 0.0

    peak = closes[-21] if len(closes) >= 21 else closes[0]
    mdd20 = 0.0
    for c in closes[-20:] + [price]:
        if c > peak:
            peak = c
        if peak > 0:
            mdd20 = max(mdd20, (peak - c) / peak * 100.0)

    amp = getattr(quote, "amplitude", None) if quote is not None else None
    if not amp:
        prev_c = closes[-2] if closes[-2] else price
        amp = (highs[-1] - lows[-1]) / prev_c * 100.0 if prev_c else 0.0
    turnover = getattr(quote, "turnover_rate", None) if quote is not None else None
    pe = getattr(quote, "pe", None) if quote is not None else None

    macd_gold = _diag_cross_up(dif, dea, within=3)
    macd_dead = _diag_cross_down(dif, dea, within=3)
    kdj_gold = _diag_cross_up(k_list, d_list, within=2)
    kdj_dead = _diag_cross_down(k_list, d_list, within=2)
    bull_align = ma5 > ma10 > ma20
    bear_align = ma5 < ma10 < ma20
    ma20_up = ma20 > ma20_prev5 * 1.002
    ma20_down = ma20 < ma20_prev5 * 0.998

    # ---- 评分模型（50 分基准，趋势24 / MACD19 / KDJ-RSI16 / 量价12 / 风险扣减） ----
    trend_pts = 0.0
    if bull_align:
        trend_pts += 12
    elif bear_align:
        trend_pts -= 12
    else:
        trend_pts += 3 if ma5 > ma20 else -3
    trend_pts += 6 if price > ma20 else -6
    trend_pts += 6 if ma20_up else (-6 if ma20_down else 0)
    trend_pts = _diag_clamp(trend_pts, -24, 24)

    macd_pts = (7 if dif[-1] > dea[-1] else -7) + (7 if macd_gold else (-7 if macd_dead else 0)) + (5 if dif[-1] > 0 else -5)

    kdj_pts = (4 if k > d else -4) + (4 if j < 10 else (-4 if j > 105 else 0))
    rsi_pts = 0.0
    if rsi6 < 20:
        rsi_pts += 4
    elif rsi6 > 82:
        rsi_pts -= 4
    elif 50 <= rsi6 <= 72:
        rsi_pts += 4
    elif rsi6 < 40:
        rsi_pts -= 2
    rsi_pts += 2 if rsi14 > 55 else (-2 if rsi14 < 45 else 0)
    kdj_rsi_pts = _diag_clamp(kdj_pts + rsi_pts, -16, 16)

    vol_pts = 0.0
    if chg5 > 2 and vol_ratio5 >= 1.3:
        vol_pts += 6
    elif chg5 < -2 and vol_ratio5 >= 1.3:
        vol_pts -= 6
    elif price >= high_20 * 0.995 and vol_ratio5 < 0.85:
        vol_pts -= 4
    elif abs(chg5) <= 2 and vol_ratio5 < 0.8:
        vol_pts += 1
    else:
        vol_pts += 2 if chg5 > 0 else -2
    vol_pts += 3 if price > boll_mid else -3
    vol_pts = _diag_clamp(vol_pts, -12, 12)

    risk_pen = 0.0
    if bias20 > 12:
        risk_pen -= 6
    elif bias20 > 8:
        risk_pen -= 3
    if mdd20 > 25:
        risk_pen -= 5
    elif mdd20 > 15:
        risk_pen -= 2
    if vol_20d > 65:
        risk_pen -= 4
    elif vol_20d > 45:
        risk_pen -= 2
    if amp and amp > 9:
        risk_pen -= 2
    if rsi6 > 85:
        risk_pen -= 3
    risk_pen = _diag_clamp(risk_pen, -12, 0)

    raw_score = 50.0 + trend_pts + macd_pts + kdj_rsi_pts + vol_pts + risk_pen
    score = int(round(_diag_clamp(raw_score, 5, 98)))
    if score >= 80:
        rating, tone = "强势多头", "strong"
    elif score >= 68:
        rating, tone = "偏多运行", "bullish"
    elif score >= 55:
        rating, tone = "震荡偏强", "mild"
    elif score >= 45:
        rating, tone = "中性震荡", "neutral"
    elif score >= 34:
        rating, tone = "偏弱整理", "warn"
    else:
        rating, tone = "弱势空头", "bad"

    signals = []

    def add_sig(kind, title, detail, strength=50):
        signals.append({"kind": kind, "title": title, "detail": detail, "strength": strength})

    # 买入/偏多信号
    if macd_gold:
        pos_txt = "位于零轴上方，多头动能增强" if dif[-1] > 0 else "仍在零轴下方，属于超跌反弹金叉，需量能配合确认"
        add_sig("buy", "MACD 金叉形成", f"DIF（{dif[-1]:.3f}）近3日内上穿 DEA（{dea[-1]:.3f}），{pos_txt}。", 92 if dif[-1] > 0 else 78)
    if bull_align and price > ma20:
        add_sig("buy", "均线多头排列", f"MA5（{_diag_fp(ma5)}）> MA10（{_diag_fp(ma10)}）> MA20（{_diag_fp(ma20)}）呈向上发散，股价站稳中短期均线上方。", 88)
    elif ma20_up and price > ma20:
        add_sig("buy", "站稳上行 MA20", f"现价运行于 MA20（{_diag_fp(ma20)}）上方，且 MA20 保持上行斜率，中线趋势支撑良好。", 68)
    if kdj_gold and k < 35:
        add_sig("buy", "KDJ 低位金叉", f"K 值（{k:.1f}）低位上穿 D 值（{d:.1f}），J 值 {j:.1f}，短线超卖修复动能显现。", 84)
    if rsi6_prev < 25 and rsi6 > rsi6_prev:
        add_sig("buy", "RSI 超卖拐头回升", f"RSI6 由 {rsi6_prev:.1f} 回升至 {rsi6:.1f}，短线超卖后有技术性反弹需求，需趋势配合。", 70)
    if price >= prev_high_20 * 0.998 and chg1 > 0 and (vol_ratio5 >= 1.5 or vol_ratio_bar >= 1.5):
        add_sig("buy", "放量突破阶段新高", f"股价放量（参考量比 {vol_ratio5:.2f}）突破近20日平台高点 {_diag_fp(prev_high_20)}，多头进攻信号，关注能否站稳。", 95)
    elif abs(lows[-1] - ma20) / ma20 <= 0.02 and price >= ma20 and ma20_up and vol_ratio_bar < 0.9:
        add_sig("buy", "缩量回踩 MA20 企稳", f"盘中回踩 MA20（{_diag_fp(ma20)}）未有效跌破且成交缩量，中线上升趋势中的低吸观察点。", 76)

    # 风险/卖出警示
    if macd_dead:
        add_sig("risk", "MACD 死叉走弱", f"DIF（{dif[-1]:.3f}）近3日内下穿 DEA（{dea[-1]:.3f}），空头动能释放，反弹压力加大。", 92)
    if bear_align:
        add_sig("risk", "均线空头排列", f"MA5/MA10/MA20 呈空头排列（{_diag_fp(ma5)}/{_diag_fp(ma10)}/{_diag_fp(ma20)}），下跌趋势未扭转，不宜盲目抄底。", 90)
    elif price < ma20 and ma20_down:
        add_sig("risk", "跌破走弱 MA20 生命线", f"现价低于下行中的 MA20（{_diag_fp(ma20)}），中线趋势转弱，反弹易受均线压制。", 84)
    elif price < ma20:
        add_sig("risk", "股价失守 MA20", f"现价位于 MA20（{_diag_fp(ma20)}）下方，短线需先收复该均线才能确认转强。", 68)
    if kdj_dead and k > 70:
        add_sig("risk", "KDJ 高位死叉", f"K 值（{k:.1f}）自高位下穿 D 值（{d:.1f}），J 值 {j:.1f}，短线冲高回落风险较高。", 80)
    if bias20 > 10:
        add_sig("risk", "20日乖离偏大，谨防追高", f"股价高于 MA20 达 {bias20:.1f}%，偏离度过大，获利盘兑现压力积聚，不宜情绪化追高。", 86)
    if rsi6 > 80 or j > 105:
        add_sig("risk", "短线指标超买过热", f"RSI6 为 {rsi6:.1f}，KDJ-J 为 {j:.1f}，短线情绪偏热，高位震荡或急回风险上升。", 82)
    if chg1 <= -2.5 and vol_ratio5 >= 1.3:
        add_sig("risk", "放量下跌，抛压明显", f"当日跌幅约 {chg1:.2f}%，参考量比 {vol_ratio5:.2f}，放量下行说明资金兑现意愿较强。", 85)
    elif chg5 < -4 and vol_ratio5 >= 1.2:
        add_sig("risk", "阶段放量下挫", f"近5日累计下跌 {abs(chg5):.1f}% 且量能放大，弱势格局下需防范继续探底。", 76)
    if price >= high_20 * 0.99 and vol_ratio5 < 0.8 and chg5 > 2:
        add_sig("risk", "缩量新高，量价背离", f"股价逼近20日高点但量能不足（量比 {vol_ratio5:.2f}），突破持续性存疑，谨防假突破回落。", 74)
    if vol_20d > 50 or mdd20 > 18 or (amp and amp > 8):
        add_sig("risk", "波动与回撤风险偏高", f"近20日年化波动率约 {vol_20d:.0f}%，区间最大回撤约 {mdd20:.1f}%，当日振幅 {amp or 0:.1f}%，注意控制仓位。", 66 + min(20, int(mdd20 / 2)))
    if turnover and turnover > 20:
        add_sig("risk", "换手率偏高，筹码剧烈交换", f"当前换手率约 {turnover:.1f}%，短线投机情绪浓厚，高位高换手常伴随剧烈分歧。", 72)
    if pe is not None and pe <= 0:
        add_sig("info", "基本面参考：市盈率为负", "标的当前滚动市盈率为负（亏损或微利边缘），纯技术交易更需控制仓位并留意业绩公告。", 40)

    buy_sigs = sorted([s for s in signals if s["kind"] == "buy"], key=lambda s: -s["strength"])
    risk_sigs = sorted([s for s in signals if s["kind"] == "risk"], key=lambda s: -s["strength"])
    info_sigs = [s for s in signals if s["kind"] == "info"]

    # 支撑 / 压力 / 风控位（严格保证 支撑2 < 支撑1 < 现价 < 压力1 < 压力2，风控位 < 支撑1）
    res_pool = sorted([v for v in (boll_up, high_20, high_60) if v and v > price * 1.002])
    resistance1 = res_pool[0] if res_pool else price + max(1.5 * atr14, price * 0.02)
    if len(res_pool) > 1 and res_pool[1] > resistance1 * 1.002:
        resistance2 = res_pool[1]
    else:
        resistance2 = max(resistance1 + 1.5 * atr14, resistance1 * 1.025)
    sup_pool = sorted([v for v in (ma10, ma20, boll_low, low_20) if v and v < price * 0.998], reverse=True)
    support1 = sup_pool[0] if sup_pool else max(price * 0.95, price - 2.0 * atr14)
    if support1 >= price:
        support1 = price * 0.97
    smaller_sups = [v for v in sup_pool if v < support1 * 0.997]
    if smaller_sups:
        support2 = max(smaller_sups)
    else:
        support2 = min(support1 - 1.5 * atr14, support1 * 0.97)
    support2 = max(0.01, min(support2, support1 - max(0.3 * atr14, support1 * 0.005)))
    stop_ref = max(0.01, min(support1 - 0.5 * atr14, price - 2.0 * atr14, support1 * 0.99))

    if not risk_sigs:
        add_sig("risk", "常规市场波动风险", f"暂未触发极端超买或破位信号，但技术指标存在滞后性，仍需防范大盘系统性回调与突发利空，参考风控位 {_diag_fp(stop_ref)}。", 30)
        risk_sigs = [s for s in signals if s["kind"] == "risk"]
    if not buy_sigs:
        add_sig("info", "暂无明确共振买点", f"当前未出现高确定性买入共振信号，可耐心等待回踩支撑 {_diag_fp(support1)} 企稳或放量突破压力 {_diag_fp(resistance1)}。", 50)
        info_sigs = [s for s in signals if s["kind"] == "info"]

    # 六维体检
    if bull_align and ma20_up:
        t_grade, t_tone, t_detail = "多头排列", "bullish", f"MA5/10/20 多头发散，现价{'高于' if price > ma20 else '低于'} MA20，MA20 上行。"
    elif bear_align and ma20_down:
        t_grade, t_tone, t_detail = "空头排列", "bad", f"MA5/10/20 空头发散，MA20 下行，趋势结构偏弱。"
    elif price >= ma20:
        t_grade, t_tone, t_detail = "震荡偏多", "mild", f"股价站上 MA20（{_diag_fp(ma20)}），均线纠缠偏多，趋势仍在构筑。"
    else:
        t_grade, t_tone, t_detail = "震荡偏弱", "warn", f"股价位于 MA20 下方，均线方向不明，处于弱势震荡阶段。"
    dimensions = [{"name": "趋势结构", "grade": t_grade, "tone": t_tone, "detail": t_detail}]

    if dif[-1] > dea[-1] and hist[-1] >= (hist[-2] if len(hist) > 1 else 0):
        m_grade, m_tone = "红柱放大", "bullish"
    elif dif[-1] > dea[-1]:
        m_grade, m_tone = "红柱收敛", "mild"
    elif hist[-1] > (hist[-2] if len(hist) > 1 else 0):
        m_grade, m_tone = "绿柱收窄", "mild"
    else:
        m_grade, m_tone = "绿柱放大", "bad"
    dimensions.append({"name": "MACD 动能", "grade": m_grade, "tone": m_tone, "detail": f"DIF {dif[-1]:.3f} / DEA {dea[-1]:.3f} / 柱 {hist[-1]:+.3f}，{'零轴上方' if dif[-1] > 0 else '零轴下方'}运行。"})

    if j > 100 or rsi6 > 80:
        kr_grade, kr_tone = "高位超买", "warn"
    elif j < 0 or rsi6 < 25:
        kr_grade, kr_tone = "低位超卖", "bullish"
    elif k >= d and rsi14 >= 50:
        kr_grade, kr_tone = "强势区运行", "mild"
    else:
        kr_grade, kr_tone = "中性偏弱", "neutral"
    dimensions.append({"name": "KDJ / RSI", "grade": kr_grade, "tone": kr_tone, "detail": f"K {k:.1f} / D {d:.1f} / J {j:.1f}；RSI6 {rsi6:.1f}，RSI14 {rsi14:.1f}。"})

    if chg5 > 2 and vol_ratio5 >= 1.3:
        v_grade, v_tone = "放量上攻", "bullish"
    elif chg5 < -2 and vol_ratio5 >= 1.3:
        v_grade, v_tone = "放量下跌", "bad"
    elif price >= high_20 * 0.99 and vol_ratio5 < 0.85:
        v_grade, v_tone = "量价背离", "warn"
    elif vol_ratio5 < 0.85:
        v_grade, v_tone = "缩量整理", "neutral"
    else:
        v_grade, v_tone = "量能平稳", "mild"
    dimensions.append({"name": "量价配合", "grade": v_grade, "tone": v_tone, "detail": f"5日涨跌 {chg5:+.2f}%，参考量比 {vol_ratio5:.2f}（当日量比值 {vol_ratio_bar:.2f}）。"})

    if price > boll_up:
        b_grade, b_tone = "突破上轨过热", "warn"
    elif price > boll_mid:
        b_grade, b_tone = "中轨上方运行", "bullish"
    elif price >= boll_low:
        b_grade, b_tone = "中下轨之间偏弱", "warn"
    else:
        b_grade, b_tone = "跌破下轨超卖", "mild"
    dimensions.append({"name": "布林与乖离", "grade": b_grade, "tone": b_tone, "detail": f"上轨 {_diag_fp(boll_up)} / 中轨 {_diag_fp(boll_mid)} / 下轨 {_diag_fp(boll_low)}；BIAS20 {bias20:+.2f}%。"})

    if vol_20d > 55 or mdd20 > 20:
        vol_grade, vol_tone = "高波动高风险", "bad"
    elif vol_20d > 35 or mdd20 > 12:
        vol_grade, vol_tone = "波动偏高", "warn"
    else:
        vol_grade, vol_tone = "波动相对温和", "mild"
    dimensions.append({"name": "波动与回撤", "grade": vol_grade, "tone": vol_tone, "detail": f"年化波动率 {vol_20d:.1f}%，20日最大回撤 {mdd20:.1f}%，ATR14 {_diag_fp(atr14)}（{atr14 / price * 100:.2f}%）。"})

    s1, s2, r1, r2, st = _diag_fp(support1), _diag_fp(support2), _diag_fp(resistance1), _diag_fp(resistance2), _diag_fp(stop_ref)
    if score >= 68:
        plan_buy = f"趋势偏多但忌追高：激进者可在回踩第一支撑 {s1} 缩量企稳时分批关注；稳健者等待放量突破并站稳压力 {r1} 后确认。若有效跌破风控参考 {st}，则放弃本次介入计划。"
        plan_hold = f"持股为主，以 MA10（{_diag_fp(ma10)}）或风控参考位 {st} 作为移动止盈防线；上方压力 {r1}~{r2} 区间若出现放量滞涨或长上影线，可适当分批兑现利润。"
    elif score >= 45:
        plan_buy = f"震荡结构方向未明，不宜重仓押注：可等待回踩 {s2}~{s1} 支撑带出现止跌信号（缩量企稳/下影线），或放量突破 {r1} 后再右侧跟随。"
        plan_hold = f"轻仓持有观察，紧盯区间上下沿（支撑 {s1} / 压力 {r1}）。跌破 {s1} 且当日无法收回可考虑减仓；跌破风控位 {st} 严格执行止损。"
    else:
        plan_buy = f"技术面偏弱，不建议盲目左侧抄底：以观望为主，至少等待股价重新站回 MA20（{_diag_fp(ma20)}）且 MACD 绿柱持续收敛后再评估。"
        plan_hold = f"控制回撤优先：若反弹至压力 {r1} 附近受阻可主动降低仓位；若直接跌破风控参考 {st}，建议严格止损，避免深套。"

    top_buy = buy_sigs[0]["title"] if buy_sigs else "暂无共振买点"
    top_risk = risk_sigs[0]["title"] if risk_sigs else "常规波动风险"
    buy_part = f"偏多信号「{top_buy}」" if buy_sigs else "暂无明确买入共振信号"
    summary = f"{rating}（{score}分）：{buy_part}；首要风险关注「{top_risk}」。关键支撑 {s1}，上方压力 {r1}，风控参考 {st}。"

    levels = {
        "support1": support1, "support2": support2, "resistance1": resistance1, "resistance2": resistance2, "stop_ref": stop_ref,
        "support1_text": s1, "support2_text": s2, "resistance1_text": r1, "resistance2_text": r2, "stop_ref_text": st,
        "ma5": ma5, "ma10": ma10, "ma20": ma20, "ma60": ma60,
        "boll_up": boll_up, "boll_mid": boll_mid, "boll_low": boll_low,
        "dif": dif[-1], "dea": dea[-1], "hist": hist[-1],
        "kdj_k": k, "kdj_d": d, "kdj_j": j, "rsi6": rsi6, "rsi14": rsi14,
        "bias20": bias20, "bias6": bias6, "vol_ratio": vol_ratio5, "vol_ratio_bar": vol_ratio_bar,
        "atr14": atr14, "atr_pct": atr14 / price * 100.0, "volatility_20d": vol_20d, "mdd20": mdd20,
        "high_20": high_20, "low_20": low_20, "high_60": high_60, "low_60": low_60,
        "chg5": chg5, "chg20": chg20, "amp": amp or 0.0, "price": price,
    }
    return {
        "insufficient": False,
        "score": score,
        "rating": rating,
        "tone": tone,
        "summary": summary,
        "buy_signals": buy_sigs,
        "risk_signals": risk_sigs,
        "info_signals": info_sigs,
        "signals": buy_sigs + risk_sigs + info_sigs,
        "dimensions": dimensions,
        "levels": levels,
        "plan": {"buy": plan_buy, "hold": plan_hold},
        "bar_count": len(rows),
        "last_date": rows[-1][0],
        "ma_position": compute_ma_position(rows, price),
    }


def _diag_tone_color(tone: str) -> str:
    return {
        "strong": "#FF5C73",
        "bullish": "#F6465D",
        "mild": "#F39C6B",
        "neutral": "#7CC4FF",
        "warn": "#F5B544",
        "bad": "#14C88A",
    }.get(tone, "#E8EEF7")


TRADE_ADVICE_SORT_RANK = {"buy_dip": 0, "buy_batch": 1, "hold": 2, "take_profit": 3, "reduce": 4, "watch": 5, "stop": 6}

_PLAIN_SIGNAL_MAP = (
    ("MACD 金叉", "短期上涨动能在增强，资金开始做多"),
    ("MACD 死叉", "短期上涨动能衰竭，空方力量开始占优"),
    ("均线多头排列", "短中期均线一起向上发散，处于顺势上涨格局"),
    ("站稳上行 MA20", "股价站在20日生命线上方且均线向上，中线趋势向好"),
    ("走弱 MA20", "20日均线向下且股价被压在下方，反弹容易遇阻"),
    ("股价失守 MA20", "股价跌破20日生命线，短线走势转弱"),
    ("均线空头排列", "均线集体向下压，下跌趋势中盲目抄底容易被套"),
    ("KDJ 低位金叉", "短线跌过头后指标转暖，有超跌反弹机会"),
    ("KDJ 高位死叉", "短线涨多后指标掉头向下，小心冲高回落"),
    ("RSI 超卖", "短线跌得太急出现超卖，存在反弹修复需求"),
    ("超买过热", "短线涨得太急、指标过热，随时可能回调洗盘"),
    ("放量突破", "成交量明显放大并突破阶段高点，上涨有资金配合"),
    ("缩量回踩", "回调时成交缩量、抛压不大，属于上升趋势里的回踩"),
    ("放量下跌", "下跌时成交量放大，资金兑现意愿强、抛压较重"),
    ("放量下挫", "近几日下跌伴随成交放大，弱势格局需防继续探底"),
    ("量价背离", "价格逼近新高但成交量跟不上，警惕假突破回落"),
    ("乖离偏大", "股价短期涨得离均线太远，获利盘容易集中卖出"),
    ("波动与回撤", "近期上下波动幅度偏大，仓位不宜过重"),
    ("换手率偏高", "筹码交换剧烈、多空分歧大，短线波动可能加剧"),
    ("市盈率为负", "公司当前盈利为负，基本面有瑕疵，仓位要轻"),
    ("暂无明确共振买点", "暂时没有足够强的买入信号，宁可等待也不追高"),
    ("常规市场波动", "未触发极端风险信号，但仍需防大盘整体回调"),
)


def _plain_signal_text(sig: dict) -> str:
    """把专业指标信号翻译成不懂技术面也能看懂的一句话。"""
    title = str((sig or {}).get("title") or "")
    detail = str((sig or {}).get("detail") or "")
    for key, plain in _PLAIN_SIGNAL_MAP:
        if key in title:
            return plain
    if detail:
        txt = re.sub(r"[（(][^）)]*[）)]", "", detail).split("，")[0].strip()
        return txt if txt else title
    return title or "常规波动"


def build_trade_advice(diag: dict, quote_price: float | None = None) -> dict:
    """根据技术诊断（趋势/MACD/KDJ/量能/波动/支撑压力）自动生成大白话买卖建议与止损止盈点位。"""
    base = {
        "available": False, "action_code": "watch", "action_label": "观望等待",
        "short_label": "观望", "action_color": "#94A5BD",
        "position_advice": "K线数据不足，暂不给出买卖建议",
        "price": None, "buy_low": None, "buy_high": None, "buyout_price": None,
        "stop_loss": None, "tp1": None, "tp2": None, "trail_stop": None,
        "stop_pct": 0.0, "tp1_pct": 0.0, "tp2_pct": 0.0,
        "opportunities": [], "risks": ["日K线数据不足，无法可靠计算支撑压力与买卖点位"],
        "reason": "数据不足", "one_liner": "数据不足，暂不给出买卖点位",
    }
    if not isinstance(diag, dict) or diag.get("insufficient"):
        return base
    lv = diag.get("levels") or {}
    price = float(quote_price) if (quote_price and quote_price > 0) else float(lv.get("price") or 0)
    if price <= 0:
        return base

    atr = float(lv.get("atr14") or 0) or price * 0.02
    ma10 = float(lv.get("ma10") or price)
    ma20 = float(lv.get("ma20") or price)
    s1 = float(lv.get("support1") or price * 0.96)
    r1 = float(lv.get("resistance1") or price * 1.04)
    r2 = float(lv.get("resistance2") or price * 1.08)
    stop_ref = float(lv.get("stop_ref") or s1 * 0.99)
    vr = float(lv.get("vol_ratio") or 1.0)
    score = int(diag.get("score") or 50)

    # 止损点：第一支撑下方 + 波动幅度缓冲，且至少低于现价 0.8%
    stop_loss = min(stop_ref, s1 - 0.4 * atr, price - 0.8 * atr)
    if stop_loss <= 0 or stop_loss >= price * 0.995:
        stop_loss = max(0.01, price - 2.0 * atr)

    # 止盈点：第一/第二压力位，确保高于现价且间距合理
    tp1 = max(r1, price + max(0.9 * atr, price * 0.012))
    tp2 = max(r2, tp1 + max(1.2 * atr, price * 0.018))

    # 买入参考区：回踩第一支撑（均线/布林）附近的低吸带
    anchor = min(max(s1, stop_loss + 0.5 * atr), price * 0.999)
    buy_high = min(price * 0.998, max(anchor * 1.006, stop_loss + 0.8 * atr))
    buy_low = max(stop_loss + 0.35 * atr, anchor - 0.5 * atr)
    if buy_low >= buy_high:
        buy_low = max(stop_loss + 0.2 * atr, buy_high - max(0.8 * atr, price * 0.01))
    buyout_price = r1  # 放量突破第一压力可右侧跟随

    trail_stop = ma10 if (price >= ma10 and ma10 > stop_loss) else stop_loss

    b = lambda v: _diag_fp(v)
    stop_txt, buy_l_txt, buy_h_txt = b(stop_loss), b(buy_low), b(buy_high)
    tp1_txt, tp2_txt, buyout_txt = b(tp1), b(tp2), b(buyout_price)
    trail_txt = b(trail_stop)
    stop_pct = (stop_loss / price - 1.0) * 100.0
    tp1_pct = (tp1 / price - 1.0) * 100.0
    tp2_pct = (tp2 / price - 1.0) * 100.0

    buys = diag.get("buy_signals") or []
    real_risks = [r for r in (diag.get("risk_signals") or []) if r.get("title") != "常规市场波动风险"]
    strong_buy = any(s.get("strength", 0) >= 80 for s in buys)
    hard_titles = ("MACD 死叉", "均线空头排列", "放量下跌", "放量下挫", "走弱 MA20", "股价失守 MA20")
    hard_risk = any(any(k in r.get("title", "") for k in hard_titles) for r in real_risks) or (
        any("KDJ 高位死叉" in r.get("title", "") for r in real_risks) and (price < ma20 or score < 58)
    )
    critical_risk = any(any(k in r.get("title", "") for k in ("均线空头排列", "放量下跌", "放量下挫")) for r in real_risks) or (
        price < ma20 and hard_risk and len(real_risks) >= 2
    )
    bias20_now = float(lv.get("bias20") or 0)
    overbought = (lv.get("rsi6") or 0) > 80 or bias20_now > 10
    near_pressure = price >= r1 * 0.99

    if price <= stop_loss * 1.005 or (price < ma20 and score <= 30 and critical_risk):
        code, label, short, col = "stop", "止损卖出", "止损卖出", "#14C88A"
        if price <= stop_loss * 1.005:
            pos_adv = f"持仓者：已触及止损位，执行清仓离场、不补仓摊薄；空仓者：继续观望，不接下跌中的飞刀。重新入场至少等收回20日线 {b(ma20)}。"
        else:
            pos_adv = f"持仓者：已严重破位且走弱（跌破20日线、空头/放量信号共振），不必苦等反弹，现价附近坚决止损离场；空仓者切勿抄底。重新入场至少等站回20日线 {b(ma20)}。"
    elif overbought and price >= ma20 and (near_pressure or bias20_now > 12):
        code, label, short, col = "take_profit", "分批止盈", "止盈减仓", "#F5B544"
        pos_adv = f"短线涨得急、指标偏热：持仓者先减约 1/3 落袋利润，剩余用移动防守 {trail_txt} 保护；空仓者坚决别追高，等回踩 {buy_l_txt}~{buy_h_txt}。"
    elif ((score >= 64 and price >= ma20) or (score >= 58 and strong_buy and price >= ma20)) and not hard_risk and not overbought:
        if buy_low * 0.99 <= price <= buy_high * 1.02:
            code, label, short, col = "buy_dip", "回踩低吸", "低吸关注", "#F6465D"
            pos_adv = f"现价正处低吸参考区：可先建 2~3 成仓试单，企稳再加至 4~5 成；严格止损 {stop_txt}，跌到这里无条件认错。"
        else:
            code, label, short, col = "buy_batch", "分批买入", "买入关注", "#F6465D"
            pos_adv = f"趋势与买点共振偏多：别一次满仓追，等回踩 {buy_l_txt}~{buy_h_txt} 分批买；或放量突破 {buyout_txt} 小仓右侧跟进。"
    elif score < 45 or critical_risk:
        code, label, short, col = "reduce", "减仓避险", "减仓风险", "#F5B544"
        pos_adv = f"走势偏弱或抛压较重：持仓者趁反弹至 {tp1_txt} 附近、或跌破支撑 {b(s1)} 先减 1/3~1/2 控风险；空仓者暂不介入。"
    elif score >= 45 and price > stop_loss and price >= ma20 * 0.99:
        code, label, short, col = "hold", "持有观察", "持有观察", "#7CC4FF"
        if hard_risk:
            pos_adv = f"趋势未坏但有短线回调信号：持仓先拿着看，跌破移动防守 {trail_txt} 再减、收盘破 {stop_txt} 清；空仓先别急着进，等回踩 {buy_l_txt}~{buy_h_txt} 企稳。"
        else:
            pos_adv = f"持仓者可继续持有：跌破 {trail_txt} 适当减仓、收盘跌破 {stop_txt} 清仓。空仓者等回踩 {buy_l_txt}~{buy_h_txt} 企稳或突破 {buyout_txt} 再动手。"
    else:
        code, label, short, col = "watch", "观望等待", "观望等待", "#94A5BD"
        pos_adv = f"方向不明朗，多看少动：等股价站稳20日线 {b(ma20)} 或放量突破 {buyout_txt} 后再考虑买入。"

    why_parts = ["股价站在20日线上方" if price > ma20 else "股价仍在20日线下方"]
    if vr >= 1.3:
        why_parts.append(f"成交放量（量比 {vr:.2f}）")
    elif vr < 0.8:
        why_parts.append(f"成交缩量（量比 {vr:.2f}）")
    if buys:
        why_parts.append("偏多信号：" + _plain_signal_text(buys[0]))
    elif real_risks:
        why_parts.append("主要风险：" + _plain_signal_text(real_risks[0]))
    reason = "；".join(why_parts[:3]) + "。"

    opps = [_plain_signal_text(s) for s in buys[:3]] or ["暂无强共振买点，耐心等待回踩支撑企稳或放量突破"]
    rk_list = [_plain_signal_text(s) for s in real_risks[:3]]
    if not rk_list:
        rk_list.append(f"常规波动风险：止损防守设在 {stop_txt}（距现价 {stop_pct:.1f}%），不要满仓硬扛")

    if code == "stop":
        one_liner = f"{label}：破位风险优先，执行止损离场；原防守线 {stop_txt}，上方反弹压力 {tp1_txt}，重新入场至少等收回20日线 {b(ma20)}。"
    elif code == "reduce":
        one_liner = f"{label}：先控制仓位防回撤（严格止损线 {stop_txt}），上方反弹压力 {tp1_txt}，买入需等回踩企稳或重新站稳20日线 {b(ma20)}。"
    else:
        one_liner = (
            f"{label}：买入参考 {buy_l_txt}~{buy_h_txt}（或突破 {buyout_txt}），"
            f"止损 {stop_txt}（{stop_pct:.1f}%），止盈 {tp1_txt} / {tp2_txt}（+{tp1_pct:.1f}% / +{tp2_pct:.1f}%）。"
        )
    return {
        "available": True, "action_code": code, "action_label": label,
        "short_label": short, "action_color": col, "position_advice": pos_adv,
        "price": price, "buy_low": buy_low, "buy_high": buy_high, "buyout_price": buyout_price,
        "stop_loss": stop_loss, "tp1": tp1, "tp2": tp2, "trail_stop": trail_stop,
        "stop_pct": stop_pct, "tp1_pct": tp1_pct, "tp2_pct": tp2_pct,
        "opportunities": opps, "risks": rk_list, "reason": reason, "one_liner": one_liner,
    }


def build_strict_from_advice(plan: dict | None, advice: dict, cur_price: float | None = None) -> dict:
    """把技术建议点位直接转成严格止损止盈自动盯盘配置（无需用户手动填写参数）。"""
    base_plan = plan or {}
    pos_now = _plan_num(base_plan.get("position_pct"), 60.0)
    init_pos = pos_now if pos_now > 1e-6 else 60.0
    entry = _plan_num(cur_price, 0.0) or _plan_num(advice.get("price"), 0.0) or _plan_num(base_plan.get("ref_high"), 1.0)
    if entry <= 0:
        entry = 1.0
    digits = 3 if entry < 5 else 2
    hard_stop = round(float(advice["stop_loss"]), digits)
    if hard_stop >= entry:
        hard_stop = round(entry * 0.96, digits)
    tp1 = round(float(advice["tp1"]), digits)
    tp2 = round(float(advice["tp2"]), digits)
    if tp1 <= entry:
        tp1 = round(entry * 1.04, digits)
    if tp2 <= tp1:
        tp2 = round(tp1 * 1.04, digits)
    stop_dist_pct = max(1.5, (entry - hard_stop) / entry * 100.0)
    trail_dd = round(min(8.0, max(3.0, stop_dist_pct * 0.55)), 2)
    be_pct = round(min(6.0, max(2.5, trail_dd * 0.8)), 2)
    trail_start = round(min(8.0, max(3.0, trail_dd * 1.1)), 2)
    cut_unit = round(init_pos / 3.0, 2)
    re_entry = round(float(advice.get("buy_high") or entry * 1.01), digits)
    return sanitize_strict_exit({
        "enabled": True,
        "initial_position_pct": init_pos,
        "entry_price": round(entry, digits),
        "hard_stop": hard_stop,
        "emergency_stop": 0.0,
        "breakeven_pct": be_pct,
        "trail_start_pct": trail_start,
        "trail_dd_pct": trail_dd,
        "re_entry_price": re_entry,
        "tp_levels": [
            {"price": tp1, "cut": cut_unit, "done": False},
            {"price": tp2, "cut": cut_unit, "done": False},
        ],
        "peak_close": round(entry, digits),
        "position_since": datetime.now().strftime("%Y-%m-%d"),
    }, base_plan)


CHECKUP_BUCKET_META = {
    "buy": ("该买", "该买 · 买入机会", 0, "#FF7585"),
    "hold": ("该拿", "该拿 · 持有观望", 1, "#7CC4FF"),
    "cut": ("该减", "该减 · 止盈/减仓", 2, "#F5B544"),
    "stop": ("该止损", "该止损 · 卖出离场", 3, "#14C88A"),
    "pending": ("计算中", "计算中 · 数据准备中", 4, "#94A5BD"),
}


def classify_checkup_bucket(action_code: str) -> str:
    if action_code in ("buy_batch", "buy_dip"):
        return "buy"
    if action_code in ("take_profit", "reduce"):
        return "cut"
    if action_code == "stop":
        return "stop"
    return "hold"


def build_checkup_row(secid: str, quote, diag, plan, quote_price=None) -> dict:
    """生成一行自选股体检结果（纯数据、无 UI 依赖）。"""
    q_name = getattr(quote, "name", None) if quote is not None else None
    q_sym = getattr(quote, "symbol", None) if quote is not None else None
    name = q_name or secid.split(".")[-1]
    symbol = q_sym or secid.split(".")[-1]
    label = f"{name}（{symbol}）"
    lv = (diag or {}).get("levels") or {}
    price = quote_price or (getattr(quote, "price", None) if quote is not None else None) or lv.get("price")
    pct = getattr(quote, "change_percent", None) if quote is not None else None
    vol_ratio = getattr(quote, "volume_ratio", None) if quote is not None else None
    if vol_ratio is None:
        vol_ratio = lv.get("vol_ratio")
    strict_on = bool(plan and isinstance(plan.get("strict_exit"), dict) and plan["strict_exit"].get("enabled"))
    strict_text = "已开启" if strict_on else ("原策略树" if plan else "未开启")

    common = {
        "secid": secid, "symbol": symbol, "name": name, "label": label,
        "price": price, "price_text": format_price(price), "pct": pct, "pct_text": format_percent(pct),
        "vol_ratio": vol_ratio, "vol_ratio_text": f"{vol_ratio:.2f}" if isinstance(vol_ratio, (int, float)) else "--",
        "strict_on": strict_on, "strict_text": strict_text,
    }
    if not diag or diag.get("insufficient"):
        return {
            **common, "bucket": "pending", "bucket_label": "计算中", "group_label": "计算中 · 数据准备中",
            "rank": 4, "action_label": "计算中…", "score": None, "score_text": "--",
            "buy_zone_text": "--", "stop_text": "--", "stop_loss": None, "tp_text": "--",
            "reason": "正在拉取日K线并计算技术点位，稍后自动填入…",
            "one_liner": "数据计算中", "position_advice": "请稍候，或点击「立即体检全部」手动刷新。",
            "opportunities": [], "risks": [], "row_tag": "pending",
        }
    adv = build_trade_advice(diag, price)
    if not adv.get("available"):
        return {
            **common, "bucket": "pending", "bucket_label": "计算中", "group_label": "计算中 · 数据准备中",
            "rank": 4, "action_label": "数据不足", "score": None, "score_text": "--",
            "buy_zone_text": "--", "stop_text": "--", "stop_loss": None, "tp_text": "--",
            "reason": "K线样本不足，暂不评级", "one_liner": "数据不足", "position_advice": adv["position_advice"],
            "opportunities": [], "risks": adv["risks"], "row_tag": "pending",
        }
    bucket = classify_checkup_bucket(adv["action_code"])
    short_b, group_label, rank, col = CHECKUP_BUCKET_META[bucket]
    score = diag.get("score")
    if bucket == "buy":
        tip = "机会：" + adv["opportunities"][0]
    elif bucket in ("cut", "stop"):
        tip = "风险：" + adv["risks"][0]
    else:
        tip = adv["reason"]
    return {
        **common, "bucket": bucket, "bucket_label": short_b, "group_label": group_label,
        "rank": rank, "action_label": adv["action_label"], "score": score, "score_text": str(score) if score is not None else "--",
        "buy_zone_text": f"{_diag_fp(adv['buy_low'])}~{_diag_fp(adv['buy_high'])}",
        "stop_text": f"{_diag_fp(adv['stop_loss'])} ({adv['stop_pct']:.1f}%)", "stop_loss": adv["stop_loss"],
        "tp_text": f"{_diag_fp(adv['tp1'])} / {_diag_fp(adv['tp2'])}",
        "reason": tip, "one_liner": adv["one_liner"], "position_advice": adv["position_advice"],
        "opportunities": adv["opportunities"], "risks": adv["risks"], "row_tag": bucket,
    }


def summarize_checkup(rows: list[dict]) -> dict:
    out = {"total": len(rows), "buy": 0, "hold": 0, "cut": 0, "stop": 0, "pending": 0, "strict_on": 0, "computed": 0}
    for r in rows:
        b = r.get("bucket", "pending")
        out[b] = out.get(b, 0) + 1
        if b != "pending":
            out["computed"] += 1
        if r.get("strict_on"):
            out["strict_on"] += 1
    return out


def _ma_alert_mean(vals: list[float], n: int) -> float | None:
    if n <= 0 or len(vals) < n:
        return None
    return sum(vals[-n:]) / n


def _parse_ma_pair_text(raw: str) -> tuple[float, float] | None:
    txt = (raw or "").strip()
    for sep in ("，", "、", "/", "；", ";", "\t"):
        txt = txt.replace(sep, ",")
    txt = txt.replace(" ", ",")
    parts = [p for p in txt.split(",") if p]
    if len(parts) != 2:
        return None
    try:
        a, b = int(float(parts[0])), int(float(parts[1]))
    except (TypeError, ValueError):
        return None
    if a == b:
        return None
    short, long_ = (a, b) if a < b else (b, a)
    if not (2 <= short < long_ <= 610):
        return None
    return float(short), float(long_)


def _parse_ma_single_period_text(raw: str) -> float | None:
    txt = (raw or "").strip().rstrip("日").strip()
    try:
        v = float(txt)
    except (TypeError, ValueError):
        return None
    if v != int(v):
        return None
    n = int(v)
    if not (2 <= n <= 610):
        return None
    return float(n)


def evaluate_ma_alert(cond: str, value: float, value2, hist_closes: list, price: float | None) -> tuple[bool, str]:
    """基于已收盘日K收盘价序列 hist_closes（不含今日）与当前实时价 price 判定均线条件。

    返回 (是否触发, 当前均线数值说明字符串)。
    """
    if not hist_closes or price is None or price <= 0:
        return False, ""
    try:
        hist = [float(c) for c in hist_closes if c and float(c) > 0]
    except (TypeError, ValueError):
        return False, ""
    if not hist:
        return False, ""

    if cond in ("ma_price_cross_up", "ma_price_cross_down", "ma_price_above", "ma_price_below"):
        n = int(round(value))
        prev_ma = _ma_alert_mean(hist, n)
        cur_ma = _ma_alert_mean(hist + [float(price)], n)
        if prev_ma is None or cur_ma is None:
            return False, ""
        detail = f"MA{n}={format_price(cur_ma)}"
        if cond == "ma_price_cross_up":
            return (hist[-1] < prev_ma and price >= cur_ma), detail
        if cond == "ma_price_cross_down":
            return (hist[-1] >= prev_ma and price < cur_ma), detail
        if cond == "ma_price_above":
            return price >= cur_ma, detail
        return price < cur_ma, detail

    if cond in ("ma_gold_cross", "ma_dead_cross"):
        s = int(round(value))
        l = int(round(value2)) if value2 else 0
        if s < 2 or l <= s or l > 610:
            return False, ""
        ps = _ma_alert_mean(hist, s)
        pl = _ma_alert_mean(hist, l)
        cs = _ma_alert_mean(hist + [float(price)], s)
        cl = _ma_alert_mean(hist + [float(price)], l)
        if None in (ps, pl, cs, cl):
            return False, ""
        detail = f"MA{s}={format_price(cs)} / MA{l}={format_price(cl)}"
        if cond == "ma_gold_cross":
            return (ps <= pl and cs > cl), detail
        return (ps >= pl and cs < cl), detail

    return False, ""


PLAN_EPS = 1e-9


def _plan_num(val, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _fmt_pct_num(v: float) -> str:
    return f"{v:.0f}" if abs(v - round(v)) < 1e-6 else f"{v:.1f}"


def _parse_plan_ratio(text, default: float = 1.0 / 3.0) -> float:
    s = str(text).strip()
    if not s:
        return default
    if s.endswith("%"):
        v = float(s[:-1]) / 100.0
    elif "/" in s:
        a, b = s.split("/", 1)
        v = float(a) / float(b)
    else:
        v = float(s)
        if v > 1.0 and v <= 100.0:
            v = v / 100.0
    if not (0.01 <= v <= 1.0):
        raise ValueError("比例需在 1%~100% 之间")
    return v


PLAN_EXIT_SIG_CODES = ("reduce_fallback", "reduce_close_fail", "stop_loss", "strict_stop", "take_profit_tier")
PLAN_EXEC_CODES = PLAN_EXIT_SIG_CODES + ("re_entry_signal",)
PLAN_WARN_CODES = ("intraday_fallback_warn", "stop_intraday_warn", "strict_exit_warn")
PLAN_NOTIFY_CODES = PLAN_EXIT_SIG_CODES + ("hold_confirm", "re_entry_signal")
PLAN_ALARM_CODES = ("reduce_fallback", "reduce_close_fail", "stop_loss", "strict_stop")


def make_default_strict_exit(plan: dict, cur_price: float | None = None) -> dict:
    """根据现有策略生成一套推荐严格止损止盈参数（供设置窗口预填，保存后才生效）。"""
    pos = _plan_num(plan.get("position_pct"), 60.0)
    init_pos = pos if pos > 0 else 60.0
    entry = _plan_num(plan.get("ref_low"), 0.0) or (_plan_num(cur_price, 0.0) or 1.0)
    if entry <= 0:
        entry = 1.0
    hard_stop = _plan_num(plan.get("stop_line"), round(entry * 0.955, 3))
    if hard_stop <= 0 or hard_stop >= entry:
        hard_stop = round(entry * 0.955, 3)
    lvls = list(plan.get("levels") or [])
    t1_p = _plan_num(lvls[0].get("zone_high"), round(entry * 1.05, 3)) if lvls else round(entry * 1.05, 3)
    if t1_p <= entry:
        t1_p = round(entry * 1.05, 3)
    t2_p = _plan_num(lvls[1].get("zone_low"), round(entry * 1.09, 3)) if len(lvls) > 1 else round(entry * 1.09, 3)
    if t2_p <= t1_p:
        t2_p = round(t1_p * 1.04, 3)
    cut_unit = round(init_pos / 3.0, 2)
    re_entry = _plan_num(plan.get("ref_high"), round(entry * 1.01, 3)) or round(entry * 1.01, 3)
    return {
        "enabled": True,
        "initial_position_pct": round(init_pos, 2),
        "entry_price": round(entry, 3),
        "hard_stop": round(hard_stop, 3),
        "emergency_stop": 0.0,
        "breakeven_pct": 3.0,
        "trail_start_pct": 3.0,
        "trail_dd_pct": 4.0,
        "re_entry_price": round(re_entry, 3),
        "tp_levels": [
            {"price": round(t1_p, 3), "cut": cut_unit, "done": False},
            {"price": round(t2_p, 3), "cut": cut_unit, "done": False},
        ],
        "peak_close": 0.0,
        "position_since": "",
    }


def sanitize_strict_exit(raw: dict, plan: dict | None = None) -> dict:
    """清洗 strict_exit 配置，保证字段类型与数值范围安全。"""
    d = dict(raw or {})
    plan = plan or {}
    pos = _plan_num(plan.get("position_pct"), 60.0)
    init_pos = max(1.0, min(100.0, _plan_num(d.get("initial_position_pct"), pos if pos > 0 else 60.0)))
    entry = _plan_num(d.get("entry_price"), _plan_num(plan.get("ref_low"), 1.0) or 1.0)
    hard_stop = _plan_num(d.get("hard_stop"), round(entry * 0.95, 3))
    tps = []
    for x in (d.get("tp_levels") or [])[:4]:
        if not isinstance(x, dict):
            continue
        pr = _plan_num(x.get("price"), 0.0)
        cut = _plan_num(x.get("cut"), 0.0)
        if pr > 0:
            tps.append({"price": round(pr, 4), "cut": round(max(0.1, cut), 2), "done": bool(x.get("done", False))})
    tps.sort(key=lambda x: x["price"])
    return {
        "enabled": bool(d.get("enabled", True)),
        "initial_position_pct": round(init_pos, 2),
        "entry_price": round(entry, 4),
        "hard_stop": round(max(0.0, hard_stop), 4),
        "emergency_stop": round(max(0.0, _plan_num(d.get("emergency_stop"), 0.0)), 4),
        "breakeven_pct": max(0.0, min(100.0, _plan_num(d.get("breakeven_pct"), 3.0))),
        "trail_start_pct": max(0.0, min(100.0, _plan_num(d.get("trail_start_pct"), 3.0))),
        "trail_dd_pct": max(0.0, min(80.0, _plan_num(d.get("trail_dd_pct"), 4.0))),
        "re_entry_price": round(max(0.0, _plan_num(d.get("re_entry_price"), 0.0)), 4),
        "tp_levels": tps,
        "peak_close": max(0.0, _plan_num(d.get("peak_close"), 0.0)),
        "position_since": str(d.get("position_since") or ""),
    }


def compute_strict_effective_stop(se: dict, peak_close: float) -> tuple[float, str, dict]:
    """计算当前动态有效止损线：max(硬止损, 激活后的保本线, 激活后的移动止盈线)。"""
    entry = float(se.get("entry_price") or 0)
    hard_stop = float(se.get("hard_stop") or 0)
    eff_stop = hard_stop
    eff_kind = "hard_stop"
    info = {
        "hard_stop": hard_stop,
        "be_active": False, "be_line": entry,
        "trail_active": False, "trail_line": 0.0,
        "peak_close": peak_close,
        "peak_gain_pct": ((peak_close / entry - 1.0) * 100.0) if (entry > 0 and peak_close > 0) else 0.0,
    }
    be_pct = float(se.get("breakeven_pct") or 0)
    if entry > 0 and be_pct > 0 and peak_close >= entry * (1.0 + be_pct / 100.0) - PLAN_EPS:
        info["be_active"] = True
        if entry > eff_stop:
            eff_stop = entry
            eff_kind = "breakeven"
    trail_dd = float(se.get("trail_dd_pct") or 0)
    trail_start = float(se.get("trail_start_pct") or 0)
    if trail_dd > 0 and peak_close > 0 and peak_close >= entry * (1.0 + trail_start / 100.0) - PLAN_EPS:
        info["trail_active"] = True
        tl = round(peak_close * (1.0 - trail_dd / 100.0), 4)
        info["trail_line"] = tl
        if tl > eff_stop:
            eff_stop = tl
            eff_kind = "trail"
    info["eff_stop"] = eff_stop
    info["eff_kind"] = eff_kind
    return eff_stop, eff_kind, info


def _evaluate_strict_exit(plan: dict, se_raw: dict, confirmed: list, last_close, last_close_date: str, cur_price, intraday_hi, is_intraday: bool, asof_label: str) -> dict:
    se = sanitize_strict_exit(se_raw, plan)
    today_str = datetime.now().strftime("%Y-%m-%d")
    pos = max(0.0, float(_plan_num(plan.get("position_pct"), 0.0)))
    init_pos = float(se["initial_position_pct"])
    entry = float(se["entry_price"])
    hard_stop = float(se["hard_stop"])
    emergency = float(se["emergency_stop"])
    re_entry = float(se["re_entry_price"])

    # 持仓期最高收盘价（含持久化峰值，窗口按 position_since 过滤）
    since = se.get("position_since") or ""
    window_closes = []
    for r in confirmed[-60:]:
        d_str = str(r[0])[:10]
        if not since or d_str >= since:
            try:
                window_closes.append(float(r[2]))
            except (TypeError, ValueError, IndexError):
                pass
    candidates = [float(se.get("peak_close") or 0)] + window_closes
    if last_close is not None:
        candidates.append(float(last_close))
    if not since or not window_closes:
        # 无 position_since 记录时，用近20根收盘最高作参考
        for r in confirmed[-20:]:
            try:
                candidates.append(float(r[2]))
            except (TypeError, ValueError, IndexError):
                pass
    peak_close = max(candidates) if candidates else (cur_price or 0.0)
    eff_stop, eff_kind, info = compute_strict_effective_stop(se, peak_close)
    peak_gain = info["peak_gain_pct"]

    # 未完成止盈档
    next_tp_idx = None
    next_tp = None
    for i, lv in enumerate(se["tp_levels"]):
        if not lv.get("done"):
            next_tp_idx = i
            next_tp = lv
            break
    next_tp_price = float(next_tp["price"]) if next_tp else 0.0

    eff_label = {"hard_stop": "硬止损清仓线", "breakeven": "保本清仓线", "trail": "移动止盈清仓线"}[eff_kind]
    tp_plan_txt = "；".join(
        f"T{i+1} {lv['price']:.3f}减{lv['cut']:.0f}点{'(已执行)' if lv.get('done') else ''}"
        for i, lv in enumerate(se["tp_levels"])
    ) or "未设固定止盈档（仅由止损/移动止盈守护）"

    def base_res(code, title, detail, stage_text, tone, pos_after, sig_key, actionable, highlight_node="zone_cur"):
        res = {
            "code": code, "title": title, "action_detail": detail,
            "stage_text": stage_text, "tone": tone, "highlight_node": highlight_node,
            "level_idx": int(_plan_num(plan.get("active_level"), 0)), "next_level_idx": None,
            "pos_before": pos, "pos_after": pos_after,
            "consec_days": 0, "is_intraday_preview": is_intraday, "sig_key": sig_key,
            "actionable": actionable, "handled": False, "asof_label": asof_label,
            "eff_stop": eff_stop, "eff_kind": eff_kind, "next_tp_price": next_tp_price,
            "tp_index": next_tp_idx,
            "peak_close": peak_close, "be_active": info["be_active"], "trail_active": info["trail_active"],
        }
        if code in PLAN_EXEC_CODES and plan.get("handled_sig_key") and plan["handled_sig_key"] == sig_key:
            res["handled"] = True
            res["actionable"] = False
            if "（已标记执行）" not in res["title"]:
                res["title"] = res["title"] + "（已标记执行）"
        return res

    # ---- 状态 A：已清仓离场（空仓观望 / 重新入场） ----
    if pos <= 1e-6:
        if re_entry > 0 and last_close is not None and last_close >= re_entry - PLAN_EPS:
            return base_res(
                "re_entry_signal",
                f"重新入场信号：收盘站上 {re_entry:.3f}，可恢复 {init_pos:.0f}% 仓位",
                f"{last_close_date} 收盘 {last_close:.3f} 重新站上重新入场参考价 {re_entry:.3f}。确认建仓后跟踪仓位恢复为 {init_pos:.0f}%，止盈进度、保本与移动止盈峰值自动重置开启新一轮跟踪。",
                f"空仓结束 · 收盘重回 {re_entry:.3f} 上方", "ok", init_pos,
                f"re_entry:{re_entry:.3f}:{last_close_date}", True, "hold_cur",
            )
        dist_re = f"收盘站上 {re_entry:.3f} 可触发重新建仓（还差 {(re_entry / cur_price - 1) * 100:.2f}%）" if (re_entry > 0 and cur_price) else "可在设置里调整重新入场参考价"
        return base_res(
            "plan_closed",
            "空仓观望（前期止损/止盈已离场）",
            f"当前跟踪仓位已为 0%，本策略不再产生任何减仓信号，耐心等待下一次入场机会。{dist_re}。",
            f"空仓观望 · 硬止损 {hard_stop:.3f} / 再入场参考 {re_entry:.3f}", "info", 0.0,
            f"plan_closed:{last_close_date}", False, "flat",
        )

    # ---- 状态 B：持仓中 ----
    dist_stop_pct = (eff_stop / cur_price - 1.0) * 100.0 if (eff_stop > 0 and cur_price) else None
    stop_state_txt = (
        f"现价 {cur_price:.3f} 距{eff_label} {eff_stop:.3f} 还有 {-dist_stop_pct:.2f}% 安全垫" if dist_stop_pct is not None and dist_stop_pct < 0
        else f"现价 {cur_price:.3f} 紧贴{eff_label} {eff_stop:.3f}"
    )

    # P0：盘中紧急清仓线（急跌破位立即全清，不等收盘）
    if emergency > 0 and cur_price is not None and cur_price < emergency - PLAN_EPS:
        return base_res(
            "strict_stop",
            f"紧急止损：现价破紧急线 {emergency:.3f}，立即清仓离场",
            f"现价 {cur_price:.3f} 已跌破盘中紧急清仓线 {emergency:.3f}（不等收盘规则）→ 剩余 {pos:.0f}% 仓位全部退出至 0%。执行后点「已执行」同步仓位。",
            f"紧急止损清仓 · {pos:.0f}% → 0%", "danger", 0.0,
            f"strict_stop:emergency:{emergency:.3f}:{today_str}", True, "stop",
        )

    # P1：收盘跌破动态防线（硬止损 / 保本线 / 移动止盈线） -> 全清剩余仓位
    if last_close is not None and last_close < eff_stop - PLAN_EPS:
        if eff_kind == "hard_stop":
            title = f"硬止损清仓：收盘跌破 {hard_stop:.3f}"
            detail = f"{last_close_date} 收盘 {last_close:.3f} 已跌破硬止损清仓线 {hard_stop:.3f}（收盘破线规则，不走观察、不只砍零头）→ 剩余 {pos:.0f}% 仓位一次性清仓至 0%。"
        elif eff_kind == "breakeven":
            title = f"保本止损离场：收盘跌破成本线 {eff_stop:.3f}"
            detail = f"持仓期最高收盘浮盈曾达 {peak_gain:.2f}%（≥ {se['breakeven_pct']:.1f}% 保本触发线，保本保护已激活），但 {last_close_date} 收盘 {last_close:.3f} 跌回成本价 {entry:.3f} 下方 → 剩余 {pos:.0f}% 仓位全部退出保本。"
        else:
            title = f"移动止盈落袋：收盘回撤破 {eff_stop:.3f}"
            detail = f"阶段最高收盘 {peak_close:.3f}，按回撤 {se['trail_dd_pct']:.1f}% 计算移动止盈线 {eff_stop:.3f}；{last_close_date} 收盘 {last_close:.3f} 跌破该线 → 止盈清掉剩余底仓 {pos:.0f}% 落袋利润。"
        return base_res(
            "strict_stop", title, detail,
            f"{eff_label}触发 · 清仓至 0%", "danger" if eff_kind != "trail" else "warn", 0.0,
            f"strict_stop:{eff_kind}:{eff_stop:.3f}:{last_close_date}", True, "stop",
        )

    # P2：盘中实时价跌破动态防线但收盘未破 -> 静默盘中预警
    if is_intraday and cur_price is not None and cur_price < eff_stop - PLAN_EPS and last_close is not None and last_close >= eff_stop - PLAN_EPS:
        return base_res(
            "strict_exit_warn",
            f"盘中跌破{eff_label} {eff_stop:.3f} · 盯收盘是否清仓",
            f"现价 {cur_price:.3f} 盘中跌破{eff_label} {eff_stop:.3f}，但策略按收盘确认（最新收盘 {last_close:.3f}）。若今日收盘仍低于 {eff_stop:.3f} → 剩余 {pos:.0f}% 全部清仓至 0%；若收盘拉回上方则继续持有。",
            f"盘中破{eff_label}预警 · 待收盘确认", "warn", pos,
            f"strict_exit_warn:{eff_stop:.3f}:{today_str}", False, "reduce_cur",
        )

    # P3：固定目标分批止盈（现价触及目标价即可落袋）
    if next_tp is not None and next_tp_price > 0:
        tp_hit = (cur_price is not None and cur_price >= next_tp_price - PLAN_EPS) or (cur_price is None and last_close is not None and last_close >= next_tp_price - PLAN_EPS)
        if tp_hit:
            cut = float(next_tp["cut"])
            new_pos = max(0.0, round(pos - cut, 2))
            px_ref = cur_price if cur_price is not None else last_close
            return base_res(
                "take_profit_tier",
                f"止盈 T{next_tp_idx + 1} 到达 {next_tp_price:.3f}：减仓 {pos:.0f}% → {new_pos:.0f}%",
                f"现价/最新价 {px_ref:.3f} 已到达第 {next_tp_idx + 1} 档止盈目标 {next_tp_price:.3f}（较成本 {entry:.3f} 盈利 {(next_tp_price / entry - 1) * 100:+.2f}%）→ 按计划减持 {cut:.1f} 个百分点，仓位由 {pos:.0f}% 降至 {new_pos:.0f}% 落袋。剩余仓位继续由{eff_label} {eff_stop:.3f} 守护。",
                f"分批止盈 T{next_tp_idx + 1} · 落袋至 {new_pos:.0f}%", "ok", new_pos,
                f"tp_tier:{next_tp_idx}:{next_tp_price:.3f}", True, "hold_cur",
            )

    # P4：正常持仓守护状态
    tp_next_txt = f"下一止盈 T{next_tp_idx + 1} 目标 {next_tp_price:.3f}（触及减 {float(next_tp['cut']):.0f} 点至 {max(0.0, round(pos - float(next_tp['cut']), 2)):.0f}%）" if next_tp else "固定止盈档已全部完成，后续由移动止盈线守护剩余利润"
    extra_state = []
    extra_state.append(f"硬止损 {hard_stop:.3f}")
    extra_state.append(f"保本线 {'已激活 ' if info['be_active'] else '未激活 '}{entry:.3f}（最高收盘浮盈需 ≥{se['breakeven_pct']:.1f}%，当前 {peak_gain:.2f}%）")
    if float(se["trail_dd_pct"]) > 0:
        extra_state.append(f"移动止盈线 {info['trail_line']:.3f}（启动需浮盈 ≥{se['trail_start_pct']:.1f}%{'已启动' if info['trail_active'] else '未启动'}，回撤参数 {se['trail_dd_pct']:.1f}%）")
    detail = f"{stop_state_txt}。{tp_next_txt}。\n当前防线组合：" + "；".join(extra_state) + f"。\n止盈计划表：{tp_plan_txt}。规则：收盘破防线清全部剩余、止盈触及分批减、点「已执行」同步真实跟踪仓位。"
    return base_res(
        "strict_hold",
        f"持仓守护中 · 防线 {eff_stop:.3f}" + (f" / 止盈 {next_tp_price:.3f}" if next_tp_price else "（移动止盈中）"),
        detail,
        f"{eff_label} {eff_stop:.3f} · 成本 {entry:.3f} · 峰值收盘 {peak_close:.3f}", "info", pos,
        f"strict_hold:{eff_stop:.3f}:{next_tp_price:.3f}", False, "zone_cur",
    )


def make_stock_plan_159327(secid: str = "0.159327", name: str = "半导体设备ETF万家") -> dict:
    """用户为 159327 指定的原版操作策略树。"""
    return {
        "secid": secid,
        "symbol": secid.split(".")[-1] if "." in secid else secid,
        "name": name or "半导体设备ETF万家",
        "enabled": True,
        "ref_low": 0.812,
        "ref_high": 0.816,
        "position_pct": 60.0,
        "stop_line": 0.78,
        "stop_cut_ratio": 1.0 / 3.0,
        "reduce_fraction": 1.0 / 3.0,
        "active_level": 0,
        "levels": [
            {"zone_low": 0.85, "zone_high": 0.86, "fallback_line": 0.84, "confirm_price": 0.85, "confirm_days": 2},
            {"zone_low": 0.88, "zone_high": 0.90, "fallback_line": 0.85, "confirm_price": 0.88, "confirm_days": 2},
        ],
        "note": (
            "现价 0.812-0.816：不反抽 → 躺平不动；反抽到 0.85-0.86：收盘站不住 / 次日掉回 0.84 → 减 1/3（60%→40%），"
            "连续2天收盘 ≥ 0.85 → 继续持有，再冲 0.88-0.90 同样逻辑站稳留、站不住减；"
            "直接破 0.78 收盘不回 → 底仓砍 1/3（保命线，不走观察流程）。"
        ),
        "handled_sig_key": "",
        "last_notified_sig_key": "",
        "history": [],
    }


def make_default_stock_plan(secid: str, name: str = "", price: float | None = None) -> dict:
    if secid.split(".")[-1] == "159327":
        p = make_stock_plan_159327(secid, name)
        return p
    base = price if price and price > 0 else 1.0
    digits = 3 if base < 5 else 2
    z1 = round(base * 1.05, digits)
    z2 = round(base * 1.08, digits)
    return {
        "secid": secid,
        "symbol": secid.split(".")[-1] if "." in secid else secid,
        "name": name or secid,
        "enabled": True,
        "ref_low": round(base * 0.998, digits),
        "ref_high": round(base * 1.003, digits),
        "position_pct": 60.0,
        "stop_line": round(base * 0.96, digits),
        "stop_cut_ratio": 1.0 / 3.0,
        "reduce_fraction": 1.0 / 3.0,
        "active_level": 0,
        "levels": [
            {"zone_low": z1, "zone_high": round(z1 * 1.012, digits), "fallback_line": round(base * 1.03, digits), "confirm_price": z1, "confirm_days": 2},
            {"zone_low": z2, "zone_high": round(z2 * 1.023, digits), "fallback_line": round(z1, digits), "confirm_price": z2, "confirm_days": 2},
        ],
        "note": "",
        "handled_sig_key": "",
        "last_notified_sig_key": "",
        "history": [],
    }


def _sanitize_stock_plan(secid: str, raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    p = dict(raw)
    p["secid"] = secid
    p["symbol"] = str(p.get("symbol") or secid.split(".")[-1])
    p["name"] = str(p.get("name") or p["symbol"])
    p["enabled"] = bool(p.get("enabled", True))
    p["ref_low"] = _plan_num(p.get("ref_low"), 0.0)
    p["ref_high"] = _plan_num(p.get("ref_high"), 0.0)
    p["position_pct"] = _plan_num(p.get("position_pct"), 60.0)
    p["stop_line"] = _plan_num(p.get("stop_line"), 0.0)
    p["stop_cut_ratio"] = _plan_num(p.get("stop_cut_ratio"), 1.0 / 3.0)
    p["reduce_fraction"] = _plan_num(p.get("reduce_fraction"), 1.0 / 3.0)
    lvls = []
    for lv in (p.get("levels") or [])[:6]:
        if not isinstance(lv, dict):
            continue
        zl = _plan_num(lv.get("zone_low"), 0.0)
        zh = _plan_num(lv.get("zone_high"), zl)
        fb = _plan_num(lv.get("fallback_line"), zl)
        cp = _plan_num(lv.get("confirm_price"), zl)
        cd = int(_plan_num(lv.get("confirm_days"), 2))
        if zl <= 0 or zh < zl:
            continue
        lvls.append({"zone_low": zl, "zone_high": zh, "fallback_line": fb, "confirm_price": cp, "confirm_days": max(1, min(20, cd))})
    if not lvls:
        return None
    p["levels"] = lvls
    p["active_level"] = max(0, min(len(lvls) - 1, int(_plan_num(p.get("active_level"), 0))))
    p["note"] = str(p.get("note") or "")
    p["handled_sig_key"] = str(p.get("handled_sig_key") or "")
    p["last_notified_sig_key"] = str(p.get("last_notified_sig_key") or "")
    p["history"] = list(p.get("history") or [])[-120:]
    if isinstance(p.get("strict_exit"), dict):
        p["strict_exit"] = sanitize_strict_exit(p["strict_exit"], p)
    else:
        p.pop("strict_exit", None)
    return p


def load_stock_plans(path) -> dict:
    import json as _json
    try:
        if path.exists():
            data = _json.loads(path.read_text(encoding="utf-8"))
            raw_plans = data.get("plans", data) if isinstance(data, dict) else {}
            if isinstance(raw_plans, dict):
                out = {}
                for sid, raw in raw_plans.items():
                    p = _sanitize_stock_plan(str(sid), raw)
                    if p is not None:
                        out[p["secid"]] = p
                return out
    except (OSError, ValueError):
        pass
    return {}


def save_stock_plans(path, plans: dict) -> bool:
    import json as _json
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(_json.dumps({"plans": plans}, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        return True
    except OSError:
        return False


def evaluate_stock_plan(plan: dict, bars: list, price: float | None, now: datetime | None = None, today_high: float | None = None) -> dict:
    """评估单只股票的操作策略树。

    返回 dict 关键字段：
      code / title / action_detail / stage_text / tone(info,ok,warn,danger)
      highlight_node: flat | zone_cur | reduce_cur | hold_cur | next_zone | stop
      level_idx / next_level_idx / pos_before / pos_after / consec_days
      is_intraday_preview / sig_key / actionable / handled / asof_label
    """
    now = now or datetime.now()
    levels = list(plan.get("levels") or [])
    if not levels:
        return {
            "code": "invalid", "title": "策略未配置反抽档位", "action_detail": "请点「编辑策略」添加档位。",
            "stage_text": "未配置档位", "tone": "info", "highlight_node": "zone_cur", "level_idx": 0,
            "next_level_idx": None, "pos_before": 0.0, "pos_after": 0.0, "consec_days": 0,
            "is_intraday_preview": False, "sig_key": "", "actionable": False, "handled": False, "asof_label": "",
        }

    valid_bars = sorted([r for r in (bars or []) if len(r) >= 5], key=lambda r: str(r[0])[:10])
    today_str = now.strftime("%Y-%m-%d")
    hm = now.strftime("%H:%M")
    is_ashare = str(plan.get("secid", "")).startswith(("0.", "1."))
    last_bar_date = str(valid_bars[-1][0])[:10] if valid_bars else ""
    is_intraday = bool(valid_bars and last_bar_date == today_str and (not is_ashare or hm < "15:00"))
    if is_intraday:
        confirmed = valid_bars[:-1]
        forming = valid_bars[-1]
    else:
        confirmed = valid_bars
        forming = None

    last_close = float(confirmed[-1][2]) if confirmed else None
    last_close_date = str(confirmed[-1][0])[:10] if confirmed else today_str
    cur_price = float(price) if price is not None else (float(forming[2]) if forming is not None else last_close)
    intraday_hi = None
    if forming is not None:
        intraday_hi = float(forming[3])
    if today_high is not None:
        intraday_hi = max(intraday_hi, float(today_high)) if intraday_hi is not None else float(today_high)
    if intraday_hi is None and cur_price is not None:
        intraday_hi = cur_price

    asof_label = (
        f"盘中预览 {now.strftime('%H:%M')} · 收盘基准 {last_close_date}" if is_intraday
        else f"收盘/最新日K确认日 {last_close_date}"
    )

    pos = _plan_num(plan.get("position_pct"), 60.0)
    se_cfg = plan.get("strict_exit")
    if isinstance(se_cfg, dict) and se_cfg.get("enabled"):
        return _evaluate_strict_exit(plan, se_cfg, confirmed, last_close, last_close_date, cur_price, intraday_hi, is_intraday, asof_label)
    red_ratio = _plan_num(plan.get("reduce_fraction"), 1.0 / 3.0)
    stop_ratio = _plan_num(plan.get("stop_cut_ratio"), 1.0 / 3.0)
    stop_line = _plan_num(plan.get("stop_line"), 0.0)
    pos_after_red = round(pos * (1.0 - red_ratio), 1)
    pos_after_stop = round(pos * (1.0 - stop_ratio), 1)
    red_txt = f"减 1/3" if abs(red_ratio - 1 / 3) < 0.01 else f"减 {red_ratio * 100:.0f}%"

    idx = int(_plan_num(plan.get("active_level"), 0))
    idx = max(0, min(len(levels) - 1, idx))
    L = levels[idx]
    zl, zh = _plan_num(L.get("zone_low")), _plan_num(L.get("zone_high"))
    fb, cp = _plan_num(L.get("fallback_line")), _plan_num(L.get("confirm_price"), zl)
    cd = max(1, int(_plan_num(L.get("confirm_days"), 2)))
    next_idx = idx + 1 if idx + 1 < len(levels) else None

    streak = 0
    for r in reversed(confirmed):
        if float(r[2]) >= cp - PLAN_EPS:
            streak += 1
        else:
            break

    if stop_line > 0 and last_close is not None and last_close < stop_line - PLAN_EPS:
        title = f"保命线触发：底仓砍仓 {pos:.0f}%→{pos_after_stop:.0f}%"
        detail = f"{last_close_date} 收盘 {last_close:.3f} 已跌破保命线 {stop_line:.3f}（收盘不回，不走观察流程）→ 底仓砍 {stop_ratio * 100:.0f}%"
        res = {
            "code": "stop_loss", "title": title, "action_detail": detail,
            "stage_text": f"第{idx + 1}档跟踪中 · 但保命线优先触发", "tone": "danger", "highlight_node": "stop",
            "level_idx": idx, "next_level_idx": None, "pos_before": pos, "pos_after": pos_after_stop,
            "consec_days": streak, "is_intraday_preview": is_intraday, "sig_key": f"stop_loss:{last_close_date}",
            "actionable": True, "handled": False, "asof_label": asof_label,
        }
    elif cur_price is not None and stop_line > 0 and cur_price < stop_line - PLAN_EPS and last_close is not None:
        title = f"盘中破保命线 {stop_line:.3f} · 盯收盘"
        detail = f"现价 {cur_price:.3f} 已破 {stop_line:.3f}；策略要求「收盘不回」确认（最新收盘 {last_close:.3f}）。若收盘仍 < {stop_line:.3f} → 底仓砍仓至 {pos_after_stop:.0f}%，不走观察流程。"
        res = {
            "code": "stop_intraday_warn", "title": title, "action_detail": detail,
            "stage_text": f"第{idx + 1}档跟踪中 · 盘中破保命线预警", "tone": "danger", "highlight_node": "stop",
            "level_idx": idx, "next_level_idx": next_idx, "pos_before": pos, "pos_after": pos_after_stop,
            "consec_days": streak, "is_intraday_preview": is_intraday, "sig_key": f"stop_intraday_warn:{today_str}",
            "actionable": False, "handled": False, "asof_label": asof_label,
        }
    else:
        # 先判断当前档位的收盘确认信号（保命线未触发前提下）
        prior_closes = [float(r[2]) for r in confirmed[:-1]][-3:]
        had_closed_zone = any(c >= zl - PLAN_EPS for c in prior_closes)
        b_last = confirmed[-1] if confirmed else None
        b_high = float(b_last[3]) if b_last is not None else 0.0

        if last_close is not None and last_close < fb - PLAN_EPS and had_closed_zone:
            title = f"掉回 {fb:.3f} 下方 → {red_txt}"
            detail = f"前序收盘曾站上 {zl:.3f}，{last_close_date} 收盘 {last_close:.3f} 掉回回落线 {fb:.3f} 下方（次日掉回规则）→ {red_txt}（{pos:.0f}%→{pos_after_red:.0f}%）"
            res = {
                "code": "reduce_fallback", "title": title, "action_detail": detail,
                "stage_text": f"第{idx + 1}档 {zl:.3f}–{zh:.3f} · 触发掉回减仓", "tone": "warn", "highlight_node": "reduce_cur",
                "level_idx": idx, "next_level_idx": None, "pos_before": pos, "pos_after": pos_after_red,
                "consec_days": 0, "is_intraday_preview": is_intraday, "sig_key": f"reduce_fallback:{last_close_date}",
                "actionable": True, "handled": False, "asof_label": asof_label,
            }
        elif last_close is not None and b_high >= zl - PLAN_EPS and last_close < zl - PLAN_EPS:
            title = f"收盘站不住 → {red_txt}"
            detail = f"{last_close_date} 盘中最高 {b_high:.3f} 反抽进入 {zl:.3f}–{zh:.3f} 区间，但收盘 {last_close:.3f} 未站上 {zl:.3f} → {red_txt}（{pos:.0f}%→{pos_after_red:.0f}%）"
            res = {
                "code": "reduce_close_fail", "title": title, "action_detail": detail,
                "stage_text": f"第{idx + 1}档 {zl:.3f}–{zh:.3f} · 收盘站不住", "tone": "warn", "highlight_node": "reduce_cur",
                "level_idx": idx, "next_level_idx": None, "pos_before": pos, "pos_after": pos_after_red,
                "consec_days": 0, "is_intraday_preview": is_intraday, "sig_key": f"reduce_close_fail:{last_close_date}",
                "actionable": True, "handled": False, "asof_label": asof_label,
            }
        elif streak >= cd:
            if next_idx is not None:
                NL = levels[next_idx]
                nz_l, nz_h = _plan_num(NL.get("zone_low")), _plan_num(NL.get("zone_high"))
                detail = f"已连续 {streak} 天收盘 ≥ {cp:.3f}（要求 {cd} 天）→ 站稳继续持有；再冲下一档 {nz_l:.3f}–{nz_h:.3f} 同样逻辑：站稳留、站不住减。"
            else:
                detail = f"已连续 {streak} 天收盘 ≥ {cp:.3f}（要求 {cd} 天）→ 站稳继续持有；已到最后一档，后续按同样逻辑盯回落线 {fb:.3f}。"
            res = {
                "code": "hold_confirm", "title": f"站稳确认 · 继续持有（{streak}天≥{cp:.3f}）", "action_detail": detail,
                "stage_text": f"第{idx + 1}档 {zl:.3f}–{zh:.3f} · 已连续 {streak}/{cd} 天收盘达标", "tone": "ok", "highlight_node": "hold_cur",
                "level_idx": idx, "next_level_idx": next_idx, "pos_before": pos, "pos_after": pos,
                "consec_days": streak, "is_intraday_preview": is_intraday, "sig_key": f"hold_confirm:{last_close_date}:{idx}",
                "actionable": True, "handled": False, "asof_label": asof_label,
            }
        elif is_intraday and cur_price is not None and last_close is not None and cur_price < fb - PLAN_EPS and (last_close >= zl - PLAN_EPS or streak > 0):
            res = {
                "code": "intraday_fallback_warn", "title": f"盘中掉回 {fb:.3f} 下方 · 盯收盘确认",
                "action_detail": f"现价 {cur_price:.3f} 已低于回落线 {fb:.3f}，但策略按收盘确认（昨收 {last_close:.3f}）。若今日收盘仍 < {fb:.3f} → {red_txt}（{pos:.0f}%→{pos_after_red:.0f}%）；若收盘拉回 {fb:.3f} 上方 → 暂不执行。",
                "stage_text": f"第{idx + 1}档 {zl:.3f}–{zh:.3f} · 盘中破回落线预警", "tone": "warn", "highlight_node": "reduce_cur",
                "level_idx": idx, "next_level_idx": next_idx, "pos_before": pos, "pos_after": pos_after_red,
                "consec_days": streak, "is_intraday_preview": is_intraday, "sig_key": f"intraday_fallback_warn:{today_str}",
                "actionable": False, "handled": False, "asof_label": asof_label,
            }
        else:
            touched_now = (cur_price is not None and cur_price >= zl - PLAN_EPS) or (intraday_hi is not None and intraday_hi >= zl - PLAN_EPS and is_intraday)
            closed_in_zone_yesterday = last_close is not None and last_close >= zl - PLAN_EPS
            if streak > 0 or closed_in_zone_yesterday or touched_now:
                if cur_price is not None and cur_price >= zl - PLAN_EPS:
                    state_desc = f"现价 {cur_price:.3f} 位于/高于反抽区"
                elif is_intraday and intraday_hi is not None and intraday_hi >= zl - PLAN_EPS:
                    state_desc = f"今日盘中最高 {intraday_hi:.3f} 曾摸入反抽区，现价 {cur_price if cur_price is not None else last_close:.3f} 暂在区间下方"
                else:
                    fallback_px = last_close if last_close is not None else (cur_price if cur_price is not None else zl)
                    state_desc = f"最近参考价 {fallback_px:.3f} 在关口附近"
                title = f"反抽观察中 · 已达标 {streak}/{cd} 天（暂不动作）"
                detail = f"{state_desc}。收盘站不住 {zl:.3f} 或掉回 {fb:.3f} → {red_txt}（{pos:.0f}%→{pos_after_red:.0f}%）；连续 {cd} 天收盘 ≥ {cp:.3f}（还差 {max(0, cd - streak)} 天）→ 继续持有。"
                res = {
                    "code": "rebound_watch", "title": title, "action_detail": detail,
                    "stage_text": f"第{idx + 1}档 {zl:.3f}–{zh:.3f} 确认中 · 连续收盘达标 {streak}/{cd} 天", "tone": "info", "highlight_node": "zone_cur",
                    "level_idx": idx, "next_level_idx": next_idx, "pos_before": pos, "pos_after": pos,
                    "consec_days": streak, "is_intraday_preview": is_intraday, "sig_key": f"rebound_watch:{last_close_date}",
                    "actionable": False, "handled": False, "asof_label": asof_label,
                }
            else:
                ref_l, ref_h = _plan_num(plan.get("ref_low")), _plan_num(plan.get("ref_high"))
                dist_up = f"+{(zl / cur_price - 1) * 100:.2f}%" if cur_price and cur_price > 0 else "—"
                dist_stop = f"{(stop_line / cur_price - 1) * 100:.2f}%" if cur_price and cur_price > 0 and stop_line else "—"
                price_txt = f"{cur_price:.3f}" if cur_price is not None else "加载中"
                detail = f"现价 {price_txt}（参考区 {ref_l:.3f}–{ref_h:.3f}）尚未反抽到 {zl:.3f}，距反抽区还差 {dist_up}；距保命线 {stop_line:.3f} 还有 {dist_stop} → 不操作。"
                res = {
                    "code": "flat", "title": "躺平不动", "action_detail": detail,
                    "stage_text": f"未反抽 · 等待反抽 {zl:.3f}–{zh:.3f} 或保命线 {stop_line:.3f}", "tone": "info", "highlight_node": "flat",
                    "level_idx": idx, "next_level_idx": next_idx, "pos_before": pos, "pos_after": pos,
                    "consec_days": 0, "is_intraday_preview": is_intraday, "sig_key": f"flat:{last_close_date}",
                    "actionable": False, "handled": False, "asof_label": asof_label,
                }

    if res["code"] in PLAN_EXEC_CODES and plan.get("handled_sig_key") and plan["handled_sig_key"] == res["sig_key"]:
        res["handled"] = True
        res["actionable"] = False
        res["title"] = res["title"] + "（已标记执行）"
        res["tone"] = "info"
    return res



_PLAN_CAT_META = {
    "warn": ("盘中预警", "#FFB020"),
    "signal": ("收盘信号", "#7CC4FF"),
    "exec": ("已执行", "#3DD68C"),
    "stage": ("阶段变化", "#94A3B8"),
}


def _plan_default_cat(code: str) -> str:
    if code == "executed":
        return "exec"
    if code in ("intraday_fallback_warn", "stop_intraday_warn"):
        return "warn"
    if code in ("rebound_watch", "level_up"):
        return "stage"
    return "signal"


def normalize_plan_history_entry(e: dict) -> dict:
    """为历史记录补齐时间轴字段（兼容旧格式 {time, code, title, price}）。"""
    d = dict(e or {})
    t = str(d.get("time") or "")
    parts = t.split()
    now = datetime.now()
    if len(parts) >= 2 and ":" in parts[-1]:
        hms = parts[-1]
        date_str = d.get("date") or f"{now.year}-{parts[0]}"
    else:
        hms = d.get("hms") or now.strftime("%H:%M:%S")
        date_str = d.get("date") or now.strftime("%Y-%m-%d")
    d["hms"] = hms
    d["date"] = date_str
    code = str(d.get("code") or "")
    d["cat"] = d.get("cat") or _plan_default_cat(code)
    if d["cat"] not in _PLAN_CAT_META:
        d["cat"] = "stage"
    d["detail"] = str(d.get("detail") or "")
    d["dedup"] = str(d.get("dedup") or "")
    return d


def filter_plan_timeline(history, date_str=None, cat_filter="all") -> list:
    items = [normalize_plan_history_entry(e) for e in (history or [])]
    if date_str:
        items = [x for x in items if x.get("date") == date_str]
    if cat_filter in _PLAN_CAT_META:
        items = [x for x in items if x.get("cat") == cat_filter]
    items.sort(key=lambda x: (x.get("date", ""), x.get("hms", "")))
    return items


def summarize_plan_timeline(history, date_str) -> dict:
    today_items = filter_plan_timeline(history, date_str=date_str, cat_filter="all")
    out = {"warn": 0, "signal": 0, "exec": 0, "stage": 0, "total": len(today_items)}
    for x in today_items:
        c = x.get("cat")
        if c in ("warn", "signal", "exec", "stage"):
            out[c] += 1
    return out


def _wrap_plan_canvas_text(text: str, max_px: float) -> list[str]:
    """按估算像素宽度折行（中文按全宽计），返回行列表。"""
    lines = []
    cur = ""
    cur_w = 0.0
    for ch in str(text or ""):
        if ch == "\n":
            lines.append(cur)
            cur = ""
            cur_w = 0.0
            continue
        cw = 13.0 if ord(ch) > 127 else 7.0
        if cur and cur_w + cw > max_px:
            lines.append(cur)
            cur = ch
            cur_w = cw
        else:
            cur += ch
            cur_w += cw
    if cur or not lines:
        lines.append(cur)
    return lines


_PLAN_DISCIPLINE_SIG_CODES = PLAN_EXIT_SIG_CODES


def _plan_float_or_none(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _plan_parse_dt(date_str, hms_str):
    try:
        return datetime.strptime(f"{str(date_str)[:10]} {str(hms_str)[:8]}", "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return None


def format_plan_lag(sec: float, cross_day: bool = False) -> str:
    s = max(0, int(round(float(sec or 0))))
    if cross_day:
        if s >= 3600:
            short = f"{s // 3600}小时{(s % 3600) // 60}分"
        elif s >= 60:
            short = f"{s // 60}分{s % 60}秒" if s % 60 else f"{s // 60}分钟"
        else:
            short = f"{s}秒"
        return "跨日 · " + short
    if s < 60:
        return f"{s}秒"
    if s < 3600:
        m, ss = divmod(s, 60)
        return f"{m}分{ss}秒" if ss else f"{m}分钟"
    if s < 86400:
        h, rem = divmod(s, 3600)
        m = rem // 60
        return f"{h}小时{m}分" if m else f"{h}小时"
    d, rem = divmod(s, 86400)
    return f"{d}天{rem // 3600}小时"


def _plan_slip_label(slip_pct: float | None):
    if slip_pct is None:
        return ("无价格对比", "#94A3B8")
    if slip_pct >= -0.15:
        return ("滑点可控", "#3DD68C")
    if slip_pct >= -0.8:
        return ("小幅滑点", "#FFB020")
    return ("滑点偏大", "#F87171")


def _plan_lag_grade(lag_sec: float | None, cross_day: bool):
    if cross_day:
        return ("跨日确认", "#7CC4FF")
    if lag_sec is None:
        return ("耗时未知", "#94A3B8")
    if lag_sec <= 300:
        return ("及时", "#3DD68C")
    if lag_sec <= 1800:
        return ("偏慢", "#FFB020")
    return ("滞后", "#F87171")


def plan_discipline_review(history, now=None, cur_price=None) -> dict:
    """配对减仓/保命信号与随后的「已执行」记录，计算耗时、滑点与待执行项。

    返回 dict：sig_total / paired_count / pending_count / unmatched_exec / exec_rate /
    same_day_count / cross_day_count / timely_count / timely_rate / avg_lag_sec / avg_lag_text /
    min_lag_text / max_lag_text / avg_slip_pct / worst_slip_pct / items（最近信号在前）。
    跨日执行的耗时仅按自然时间展示，不计入 avg_lag_sec 与 timely_rate，避免隔夜时间拉偏均值。
    """
    now = now or datetime.now()
    norm = filter_plan_timeline(history, date_str=None, cat_filter="all")
    open_sigs = []
    items = []
    sig_total = 0
    unmatched_exec = 0

    for e in norm:
        cat = e.get("cat")
        code = str(e.get("code") or "")
        if cat == "signal" and code in _PLAN_DISCIPLINE_SIG_CODES:
            dedup = str(e.get("dedup") or "")
            sig_key = dedup[4:] if dedup.startswith("sig:") else f"{code}:{e['date']}:{e['hms']}"
            open_sigs.append({
                "key": sig_key,
                "code": code,
                "title": str(e.get("title") or ""),
                "date": str(e.get("date") or ""),
                "hms": str(e.get("hms") or "")[:8],
                "dt": _plan_parse_dt(e.get("date"), e.get("hms")),
                "price": _plan_float_or_none(e.get("price")),
            })
            sig_total += 1
        elif cat == "exec":
            ededup = str(e.get("dedup") or "")
            target_key = ""
            if ededup.startswith("exec:"):
                rest = ededup[5:]
                target_key = rest.rsplit(":", 1)[0] if ":" in rest else rest
            match_idx = None
            if target_key:
                for i, s in enumerate(open_sigs):
                    if s["key"] == target_key:
                        match_idx = i
                        break
            if match_idx is None and open_sigs:
                # 旧记录无 dedup 或跨窗口时，优先匹配标题包含的信号，否则匹配最近一笔待处理信号
                etxt = str(e.get("title") or "") + str(e.get("detail") or "")
                for i in range(len(open_sigs) - 1, -1, -1):
                    if open_sigs[i]["title"] and open_sigs[i]["title"] in etxt:
                        match_idx = i
                        break
                if match_idx is None:
                    match_idx = len(open_sigs) - 1
            if match_idx is None:
                unmatched_exec += 1
                continue
            s = open_sigs.pop(match_idx)
            ex_date = str(e.get("date") or "")
            ex_hms = str(e.get("hms") or "")[:8]
            ex_dt = _plan_parse_dt(ex_date, ex_hms)
            cross_day = bool(s["date"] and ex_date and s["date"] != ex_date)
            lag_sec = None
            if s["dt"] is not None and ex_dt is not None:
                lag_sec = max(0.0, (ex_dt - s["dt"]).total_seconds())
            ex_price = _plan_float_or_none(e.get("price"))
            slip_pct = None
            slip_abs = None
            if s["price"] and ex_price is not None:
                slip_abs = ex_price - s["price"]
                slip_pct = slip_abs / s["price"] * 100.0
            grade, grade_color = _plan_lag_grade(lag_sec, cross_day)
            slip_label, slip_color = _plan_slip_label(slip_pct)
            items.append({
                "kind": "paired",
                "sig_key": s["key"],
                "code": s["code"],
                "title": s["title"],
                "sig_date": s["date"], "sig_hms": s["hms"],
                "exec_date": ex_date, "exec_hms": ex_hms,
                "lag_sec": lag_sec,
                "lag_text": format_plan_lag(lag_sec, cross_day) if lag_sec is not None else "时间未知",
                "cross_day": cross_day,
                "sig_price": s["price"], "exec_price": ex_price, "cur_price": None,
                "slip_pct": slip_pct, "slip_abs": slip_abs,
                "grade": grade, "grade_color": grade_color,
                "slip_label": slip_label, "slip_color": slip_color,
            })

    # 仍未执行的信号 -> 待执行项
    for s in open_sigs:
        lag_sec = None
        if s["dt"] is not None:
            lag_sec = max(0.0, (now - s["dt"]).total_seconds())
        cur_slip_pct = None
        if s["price"] and cur_price is not None and float(cur_price) > 0:
            cur_slip_pct = (float(cur_price) - s["price"]) / s["price"] * 100.0
        items.append({
            "kind": "pending",
            "sig_key": s["key"],
            "code": s["code"],
            "title": s["title"],
            "sig_date": s["date"], "sig_hms": s["hms"],
            "exec_date": "", "exec_hms": "",
            "lag_sec": lag_sec,
            "lag_text": ("已等待 " + format_plan_lag(lag_sec)) if lag_sec is not None else "待执行",
            "cross_day": False,
            "sig_price": s["price"], "exec_price": None, "cur_price": _plan_float_or_none(cur_price),
            "slip_pct": cur_slip_pct, "slip_abs": (float(cur_price) - s["price"]) if (cur_slip_pct is not None and s["price"]) else None,
            "grade": "待执行", "grade_color": "#FFB020",
            "slip_label": "当前浮偏离", "slip_color": "#FFB020",
        })

    paired = [x for x in items if x["kind"] == "paired"]
    same_day_lags = [x["lag_sec"] for x in paired if not x["cross_day"] and x["lag_sec"] is not None]
    slips = [x["slip_pct"] for x in paired if x["slip_pct"] is not None]
    same_day_count = len(same_day_lags)
    avg_lag = (sum(same_day_lags) / same_day_count) if same_day_count else None
    timely_count = sum(1 for v in same_day_lags if v <= 300)
    denom = paired.__len__() + len(open_sigs)
    review = {
        "sig_total": sig_total,
        "paired_count": len(paired),
        "pending_count": len(open_sigs),
        "unmatched_exec": unmatched_exec,
        "exec_rate": (len(paired) / denom * 100.0) if denom else 0.0,
        "same_day_count": same_day_count,
        "cross_day_count": sum(1 for x in paired if x["cross_day"]),
        "timely_count": timely_count,
        "timely_rate": (timely_count / same_day_count * 100.0) if same_day_count else 0.0,
        "avg_lag_sec": avg_lag,
        "avg_lag_text": format_plan_lag(avg_lag) if avg_lag is not None else "",
        "min_lag_text": format_plan_lag(min(same_day_lags)) if same_day_lags else "",
        "max_lag_text": format_plan_lag(max(same_day_lags)) if same_day_lags else "",
        "avg_slip_pct": (sum(slips) / len(slips)) if slips else None,
        "worst_slip_pct": min(slips) if slips else None,
    }
    items.sort(key=lambda x: (x.get("sig_date", ""), x.get("sig_hms", "")), reverse=True)
    review["items"] = items
    return review

def build_plan_overview_row(secid: str, plan: dict, res: dict, price: float | None, change_pct: float | None, today_str: str) -> dict:
    """构建策略总览单行数据（纯函数，便于无界面测试）。"""
    hist = plan.get("history") or []
    s_today = summarize_plan_timeline(hist, today_str)
    code = str(res.get("code") or "")
    handled = bool(res.get("handled"))
    enabled = bool(plan.get("enabled", True))
    needs_exec = enabled and code in PLAN_EXEC_CODES and not handled
    hold_confirm = enabled and code == "hold_confirm"

    lv_idx = int(res.get("level_idx") or 0) + 1
    lvls = plan.get("levels") or []
    level_txt = f"第{lv_idx}档"
    if 1 <= lv_idx <= len(lvls):
        L = lvls[lv_idx - 1]
        level_txt = f"第{lv_idx}档 {float(L['zone_low']):.3f}–{float(L['zone_high']):.3f}"

    pos_pct = float(plan.get("position_pct") or 0)
    symbol = str(plan.get("symbol") or secid.split(".")[-1])
    name = str(plan.get("name") or symbol)

    if not enabled:
        row_tag = "paused"
        status_txt = "已暂停"
        pending_txt = "—"
    elif needs_exec:
        if code in ("stop_loss", "strict_stop"):
            row_tag = "danger_row"
        elif code == "take_profit_tier":
            row_tag = "tp_row"
        else:
            row_tag = "warn_row"
        status_txt = "运行中"
        if code == "strict_stop" and float(res.get("pos_after", 0)) <= 0:
            pending_txt = "止损/止盈清仓 → 0%"
        elif code == "take_profit_tier":
            pending_txt = f"止盈落袋 → {res.get('pos_after', pos_pct):.0f}%"
        elif code == "re_entry_signal":
            pending_txt = f"可建仓 → {res.get('pos_after', pos_pct):.0f}%"
        else:
            pending_txt = f"待执行 → {res.get('pos_after', pos_pct):.0f}%"
    elif hold_confirm:
        row_tag = "ok_row"
        status_txt = "运行中"
        pending_txt = "持有确认"
    else:
        row_tag = "normal_row"
        status_txt = "运行中"
        pending_txt = "—"

    asof_short = "盘中预览" if res.get("is_intraday_preview") else f"收盘确认 {str(res.get('asof_label', ''))[-10:]}"

    return {
        "secid": secid,
        "symbol": symbol,
        "name": name,
        "label": f"{name}  {symbol}",
        "enabled": enabled,
        "status_txt": status_txt,
        "price": price,
        "price_txt": f"{price:.3f}" if price is not None else "—",
        "pct": change_pct,
        "pct_txt": (f"{change_pct:+.2f}%" if change_pct is not None else "—"),
        "signal_txt": str(res.get("title") or ""),
        "stage_txt": str(res.get("stage_text") or ""),
        "detail_txt": str(res.get("action_detail") or ""),
        "level_txt": level_txt,
        "pos": pos_pct,
        "pos_txt": f"{pos_pct:.0f}%",
        "today_sig": int(s_today["signal"]),
        "today_warn": int(s_today["warn"]),
        "today_exec": int(s_today["exec"]),
        "today_txt": f"信{s_today['signal']}·预{s_today['warn']}",
        "needs_exec": needs_exec,
        "pending_txt": pending_txt,
        "asof_txt": asof_short,
        "row_tag": row_tag,
        "sort_pending": 1 if needs_exec else (0 if not enabled else -1),
    }


def summarize_plan_overview(rows: list[dict], today_str: str) -> dict:
    """汇总总览 KPI（纯函数）。"""
    run_cnt = sum(1 for r in rows if r["enabled"])
    pause_cnt = len(rows) - run_cnt
    todo_cnt = sum(1 for r in rows if r["needs_exec"])
    return {
        "total": len(rows),
        "running": run_cnt,
        "paused": pause_cnt,
        "todo": todo_cnt,
        "today_sig": sum(r["today_sig"] for r in rows),
        "today_warn": sum(r["today_warn"] for r in rows),
        "today_exec": sum(r["today_exec"] for r in rows),
    }


def _plan_round_box(cv, x1, y1, x2, y2, r=8, **kw):
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return cv.create_polygon(pts, smooth=True, **kw)




# ---------------- 手机端 ETF 板块选股辅助函数（纯网络与计算，不触碰 Tk） ----------------
ETF_BOARD_KW_OVERRIDES = {
    "非银金融": ["券商", "证券", "保险"],
    "银行": ["银行"],
    "电子": ["半导体", "芯片", "消费电子"],
    "半导体": ["半导体", "芯片"],
    "集成电路": ["半导体", "芯片"],
    "计算机": ["计算机", "软件", "人工智能"],
    "软件开发": ["软件", "人工智能"],
    "通信": ["通信", "5G"],
    "传媒": ["传媒", "游戏"],
    "游戏": ["游戏", "传媒"],
    "医药生物": ["创新药", "医药", "医疗"],
    "化学制药": ["创新药", "医药"],
    "中药": ["中药", "医药"],
    "生物制品": ["生物医药", "创新药"],
    "医疗器械": ["医疗器械", "医疗"],
    "医疗服务": ["医疗", "创新药"],
    "食品饮料": ["食品饮料", "酒", "消费"],
    "白酒": ["酒", "消费"],
    "家用电器": ["家电"],
    "白色家电": ["家电"],
    "汽车": ["汽车", "智能汽车", "新能源车"],
    "汽车零部件": ["汽车零部件", "汽车"],
    "电力设备": ["新能源", "电池", "光伏"],
    "电池": ["电池", "储能", "锂电"],
    "光伏设备": ["光伏"],
    "风电设备": ["风电", "新能源"],
    "电网设备": ["电力", "电网"],
    "机械设备": ["机器人", "工业母机", "机械"],
    "自动化设备": ["机器人", "智能制造"],
    "国防军工": ["军工", "国防"],
    "航天航空": ["航天", "军工"],
    "有色金属": ["有色", "黄金", "稀土"],
    "工业金属": ["有色", "工业金属"],
    "贵金属": ["黄金"],
    "小金属": ["稀土", "稀有金属"],
    "能源金属": ["锂", "电池"],
    "煤炭": ["煤炭"],
    "石油石化": ["石油", "油气"],
    "钢铁": ["钢铁"],
    "基础化工": ["化工"],
    "房地产": ["房地产", "地产"],
    "建筑材料": ["建材"],
    "建筑装饰": ["基建", "建筑"],
    "交通运输": ["交通", "物流"],
    "公用事业": ["电力", "公用"],
    "电力": ["电力", "绿电"],
    "农林牧渔": ["农业", "养殖"],
    "养殖业": ["养殖", "畜牧"],
    "纺织服饰": ["纺织", "服装"],
    "轻工制造": ["轻工", "家居"],
    "商贸零售": ["零售", "消费"],
    "社会服务": ["旅游", "消费"],
    "旅游及景区": ["旅游"],
    "美容护理": ["医美", "医疗"],
    "环保": ["环保"],
    "人工智能": ["人工智能", "AI"],
    "机器人": ["机器人"],
    "算力": ["算力", "人工智能", "通信"],
    "低空经济": ["低空", "军工"],
    "创新药": ["创新药", "港股创新药"],
    "稀土": ["稀土", "有色"],
    "黄金": ["黄金"],
}

ETF_KW_VOCAB = [
    "半导体设备", "半导体材料", "半导体", "芯片", "集成电路", "消费电子", "电子元件", "电子",
    "人工智能", "软件", "云计算", "大数据", "信创", "计算机", "数字经济",
    "通信设备", "5G", "通信", "光模块", "游戏", "传媒", "影视",
    "创新药", "生物医药", "医疗器械", "医疗", "医药", "中药",
    "食品饮料", "白酒", "食品", "消费", "家电",
    "新能源汽车", "智能汽车", "汽车零部件", "汽车",
    "光伏设备", "光伏", "风电", "储能", "锂电", "电池", "新能源", "电力", "电网",
    "工业母机", "机器人", "高端装备", "机械",
    "军工", "国防", "航天", "航空",
    "稀土", "黄金", "有色", "锂", "金属",
    "煤炭", "石油", "油气", "能源", "钢铁", "化工", "化纤",
    "房地产", "地产", "建材", "基建", "建筑",
    "银行", "券商", "证券", "保险", "金融",
    "交通", "物流", "港口", "农业", "养殖", "畜牧", "林业",
    "纺织", "服装", "家居", "轻工", "零售", "旅游", "教育",
    "医美", "环保", "红利", "央企", "国企",
    "恒生科技", "恒生互联网", "纳斯达克", "纳指", "标普", "沪深300", "中证500", "科创50", "创业板",
]

NON_THEME_BOARD_WORDS = (
    "昨日", "连板", "涨停", "跌停", "破净", "转融券", "深股通", "沪股通", "港股通", "融资融券",
    "纳入", "富时", "MSCI", "标普", "机构重仓", "基金重仓", "社保", "证金", "QFII", "预亏", "预盈",
    "ST股", "次新股", "注册制", "低价", "高价", "微盘", "大盘", "小盘", "中盘", "亏损股", "绩优",
    "股权激励", "员工持股", "定增", "回购", "壳资源", "举牌", "并购重组", "债转股", "B股", "AB股",
)


def _clean_board_name(name: str) -> str:
    n = re.sub(r"[ⅠⅡⅢⅣIVX]+", "", str(name or ""))
    n = n.replace("(申万)", "").replace("（申万）", "").strip()
    return n


def etf_keywords_for_board(board_name: str) -> list[str]:
    """把行业/概念板块名映射成腾讯智能搜索里能找到场内ETF的关键词（最多4个）。"""
    clean = _clean_board_name(board_name)
    kws: list[str] = []
    for k, vals in ETF_BOARD_KW_OVERRIDES.items():
        if k in clean or clean == k:
            for v in vals:
                if v not in kws:
                    kws.append(v)
            # 具体子行业词放在最前（例如 光伏设备 优先搜 光伏）
            if clean.startswith(k) or clean == k:
                kws = vals + [v for v in kws if v not in vals]
            break
    # 子串匹配词库补充（处理 国有大型银行 -> 银行 这类名称）
    found = [w for w in ETF_KW_VOCAB if w in clean]
    found.sort(key=lambda w: -len(w))
    for w in found:
        if w not in kws:
            kws.append(w)
    if clean and clean not in kws:
        kws.append(clean[:8])
        if clean.endswith("概念") and clean[:-2] not in kws:
            kws.append(clean[:-2])
    # 去重保序，最多4个
    out = []
    for w in kws:
        if w and w not in out:
            out.append(w)
    return out[:4]


def _search_etfs_by_keyword_raw(keyword: str) -> list[tuple[str, str, str]]:
    """腾讯智能搜索返回 tag='ETF' 的沪深场内ETF，返回 [(secid, symbol, name)]。"""
    import requests
    out = []
    try:
        r = requests.get(
            "https://smartbox.gtimg.cn/s3/",
            params={"v": 2, "q": keyword, "t": "all"},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=5,
        )
        r.encoding = "gbk"
        txt = r.text or ""
    except Exception:
        return out
    m = re.search(r'v_hint="([^"]*)"', txt)
    if not m:
        return out
    body = re.sub(r"\\u([0-9a-fA-F]{4})", lambda mm: chr(int(mm.group(1), 16)), m.group(1))
    for item in body.split("^"):
        parts = item.split("~")
        if len(parts) < 5:
            continue
        mk, code, name, tag = parts[0].strip().lower(), parts[1].strip(), parts[2].strip(), parts[4].strip().upper()
        if tag != "ETF" or mk not in ("sh", "sz") or not (len(code) == 6 and code.isdigit()):
            continue
        secid = ("1." if mk == "sh" else "0.") + code
        out.append((secid, code, name))
    return out


_KW_ETF_CACHE: dict[str, tuple[float, list]] = {}
_KW_ETF_LOCK = threading.Lock()
_BOARD_ETF_CAND_CACHE: dict[str, tuple[float, list]] = {}


def search_etfs_by_keyword(keyword: str) -> list[tuple[str, str, str]]:
    """带10分钟缓存的ETF关键词搜索，避免板块榜与筛选重复请求。"""
    kw = (keyword or "").strip()
    if not kw:
        return []
    now = time.monotonic()
    with _KW_ETF_LOCK:
        ent = _KW_ETF_CACHE.get(kw)
        if ent and now - ent[0] < 600:
            return list(ent[1])
    res = _search_etfs_by_keyword_raw(kw)
    with _KW_ETF_LOCK:
        if len(_KW_ETF_CACHE) > 400:
            _KW_ETF_CACHE.clear()
        _KW_ETF_CACHE[kw] = (now, list(res))
    return list(res)


_GENERIC_MATCH_WORDS = {"金融", "能源", "金属", "电子", "机械", "消费", "食品", "材料", "装备", "制造"}


def etf_match_tokens_for_board(board_name: str) -> list[str]:
    """板块名映射到ETF简称的精准匹配词，避免'非银金融'混入'金融科技ETF'等泛匹配。"""
    clean = _clean_board_name(board_name)
    if "非银金融" in clean:
        return ["券商", "证券", "保险", "非银"]
    tokens: list[str] = []

    def add(w):
        w = (w or "").strip()
        if len(w) >= 2 and w not in tokens:
            tokens.append(w)

    override_hit = False
    for k, vals in ETF_BOARD_KW_OVERRIDES.items():
        if k in clean:
            for v in vals:
                if v not in _GENERIC_MATCH_WORDS:
                    add(v)
            override_hit = True
    found_vocab = sorted([w for w in ETF_KW_VOCAB if w in clean], key=lambda x: -len(x))
    for w in found_vocab:
        if w not in _GENERIC_MATCH_WORDS:
            add(w)
    if not tokens:
        for w in found_vocab:
            add(w)
    if clean and clean not in _GENERIC_MATCH_WORDS:
        add(clean[:8])
        if clean.endswith("设备") and len(clean) >= 4:
            add(clean[:-2])
    return tokens


def fetch_board_etf_previews(boards_scored: list, wl_set: set, top_n: int = 30, per_board: int = 4) -> dict[str, list]:
    """为强势板块榜前N个板块各找出成交额靠前的主要场内ETF，直接挂在板块卡片下展示。"""
    import stock_client
    from concurrent.futures import ThreadPoolExecutor

    subset = [b for b in (boards_scored or [])[:top_n] if b.get("code") and b.get("name")]

    def one_board(b):
        bname = str(b.get("name") or "")
        now_m = time.monotonic()
        with _KW_ETF_LOCK:
            cent = _BOARD_ETF_CAND_CACHE.get(bname)
            if cent and now_m - cent[0] < 600:
                return str(b["code"]), bname, list(cent[1])
        kws = etf_keywords_for_board(bname)[:2]
        ordered: list[tuple[str, str]] = []
        seen = set()
        for kw in kws:
            try:
                res = search_etfs_by_keyword(kw)
            except Exception:
                res = []
            for secid, _code, name in res or []:
                if secid not in seen:
                    seen.add(secid)
                    ordered.append((secid, name))
        tokens = etf_match_tokens_for_board(bname)
        if tokens and ordered:
            strict = [(sid, nm) for sid, nm in ordered if any(t in nm for t in tokens)]
            if strict:
                ordered = strict
        # 剔除货币/债券类不相关ETF（除非板块本身就是对应主题）
        filtered = []
        for sid, nm in ordered:
            if any(w in nm for w in ("货币", "现金", "银华日利", "国债", "国开债", "信用债", "可转债")) and not any(
                t in nm for t in ("银行", "金融")
            ):
                continue
            filtered.append((sid, nm))
        result_list = filtered[:24]
        with _KW_ETF_LOCK:
            if len(_BOARD_ETF_CAND_CACHE) > 200:
                _BOARD_ETF_CAND_CACHE.clear()
            _BOARD_ETF_CAND_CACHE[bname] = (now_m, list(result_list))
        return str(b["code"]), bname, result_list

    raw_map: dict[str, tuple[str, list]] = {}
    with ThreadPoolExecutor(max_workers=14) as ex:
        futs = [ex.submit(one_board, b) for b in subset]
        for fut in futs:
            try:
                code, bname, items = fut.result(timeout=20)
                raw_map[code] = (bname, items)
            except Exception:
                pass

    all_secids: list[str] = []
    seen_all = set()
    for _c, (_bn, items) in raw_map.items():
        for sid, _nm in items:
            if sid not in seen_all:
                seen_all.add(sid)
                all_secids.append(sid)

    q_map: dict[str, object] = {}
    for i in range(0, len(all_secids), 40):
        chunk = all_secids[i:i + 40]
        try:
            qs = stock_client.fetch_quotes(chunk, 8)
        except Exception:
            qs = {}
        if not qs:
            try:
                qs = stock_client._fetch_tencent_quotes(chunk, 6)
            except Exception:
                qs = {}
        for sid, q in (qs or {}).items():
            if q is not None:
                q_map[sid] = q

    out: dict[str, list] = {}
    for code, (_bname, items) in raw_map.items():
        def rank_key(pair):
            idx, (sid, _nm) = pair
            q = q_map.get(sid)
            amt = (getattr(q, "amount", None) or 0.0) if q else 0.0
            return (-amt, idx)

        ranked = sorted(list(enumerate(items)), key=rank_key)
        rows = []
        for _idx, (sid, nm) in ranked[:per_board]:
            q = q_map.get(sid)
            price = getattr(q, "price", None) if q else None
            chg = getattr(q, "change_percent", None) if q else None
            rows.append({
                "secid": sid,
                "symbol": sid.split(".", 1)[1] if "." in sid else sid,
                "name": nm,
                "price": price,
                "change_pct": chg,
                "price_text": _diag_fp(price) if price else "--",
                "pct": chg,
                "pct_text": format_percent(chg) if chg is not None else "--",
                "in_watchlist": sid in (wl_set or set()),
            })
        out[code] = rows
    return out


def fetch_hot_etf_candidates(limit: int = 160) -> list[dict]:
    """从新浪场内ETF行情按成交额拉取热门ETF（剔除货币/现金管理类）。"""
    import requests
    rows = []
    pages = max(1, min(3, (limit + 99) // 100))
    for page in range(1, pages + 1):
        try:
            r = requests.get(
                "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData",
                params={"page": page, "num": 100, "sort": "amount", "asc": 0, "node": "etf_hq_fund"},
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=7,
            )
            data = r.json() or []
        except Exception:
            data = []
        for d in data:
            code = str(d.get("code") or "")
            name = str(d.get("name") or "")
            if len(code) != 6 or not code.isdigit():
                continue
            if any(w in name for w in ("货币", "银华日利", "添益", "短融", "理财", "现金")):
                continue
            mk = code.startswith("5") or code.startswith("6")
            secid = ("1." if mk else "0.") + code
            rows.append({"secid": secid, "symbol": code, "name": name, "tags": ["热门ETF"]})
            if len(rows) >= limit:
                break
        if len(rows) >= limit:
            break
    return rows[:limit]


def compute_strength_boards(boards: list) -> list[dict]:
    """按涨幅动能 + 主力净流入 + 上涨家数广度计算综合强度分（0~100）。"""
    def norm_list(vals):
        vv = [float(v) if v is not None else 0.0 for v in vals]
        if not vv:
            return []
        lo, hi = min(vv), max(vv)
        if hi - lo <= 1e-9:
            return [0.5 for _ in vv]
        return [(x - lo) / (hi - lo) for x in vv]

    n_pct = norm_list([b.get("change_pct") for b in boards])
    n_d5 = norm_list([b.get("change_d5") for b in boards])
    n_d20 = norm_list([b.get("change_d20") for b in boards])
    n_in = norm_list([b.get("main_inflow") for b in boards])
    n_in5 = norm_list([b.get("main_inflow_d5") for b in boards])

    out = []
    for i, b in enumerate(boards):
        tc = b.get("total_count") or 0
        uc = b.get("up_count") or 0
        breadth = (uc / tc) if tc > 0 else 0.5
        sc = 100.0 * (0.22 * n_pct[i] + 0.24 * n_d5[i] + 0.12 * n_d20[i] + 0.17 * n_in[i] + 0.12 * n_in5[i] + 0.13 * breadth)
        row = dict(b)
        row["strength_score"] = int(round(max(0, min(100, sc))))
        row["up_ratio_text"] = f"{uc}/{tc}" if tc else "--"
        out.append(row)
    return out


ETF_SCREEN_STRATEGIES = (
    ("etf_score_top", "综合评分优先", "把板块对应的场内ETF按技术综合评分排序，直接给出买入参考区、严格止损和止盈位（推荐）。"),
    ("etf_ma_bull", "均线多头", "MA5 > MA10 > MA20 且现价站上 MA20，右侧趋势多头形态。"),
    ("etf_macd_gold", "MACD金叉", "DIF 今日上穿 DEA 形成金叉，捕捉趋势启动初期信号。"),
    ("etf_vol_break", "放量突破", "突破前20日高点且成交量放大至5日均量1.8倍以上。"),
    ("etf_strong_trend", "强势趋势", "20日涨幅≥12%、MA20向上且现价在MA20上方。"),
    ("etf_five_ma", "五线多头", "现价 > MA5 > MA21 > MA34 > MA55 > MA610，站上全部五条均线（计算较慢）。"),
    ("etf_ma610_break", "突破MA610", "现价放量突破长期牛熊线 MA610 且近5日内刚站上。"),
)


ETF_STRAT_TO_SCREEN = {
    "etf_ma_bull": "ma_bull",
    "etf_macd_gold": "macd_gold",
    "etf_vol_break": "vol_break",
    "etf_strong_trend": "strong_trend",
    "etf_five_ma": "five_ma_bull",
    "etf_ma610_break": "ma610_break",
}
ETF_SCREEN_STRATEGY_KEYS = {"etf_score_top"} | set(ETF_STRAT_TO_SCREEN.keys())


def run_mobile_etf_screen_task(boards_sel: list, strategy: str, all_hot: bool, progress_cb=None, should_stop=None) -> tuple[list, int, str]:
    """匹配选中强势板块的场内ETF，拉实时行情与K线，计算技术评分与买卖/止损止盈点。"""
    import stock_client
    from concurrent.futures import ThreadPoolExecutor, as_completed

    cands: dict[str, dict] = {}
    if all_hot or not boards_sel:
        for c in fetch_hot_etf_candidates(160):
            cands[c["secid"]] = c
    else:
        boards_sel = boards_sel[:8]
        tasks = []
        for b in boards_sel:
            bname = str(b.get("name") or "")
            for kw in etf_keywords_for_board(bname):
                tasks.append((bname, kw))
        # 并发搜板块关键词，减少网络等待
        kw_results: dict[str, list] = {}

        def do_kw(kw):
            return kw, search_etfs_by_keyword(kw)

        with ThreadPoolExecutor(max_workers=10) as ex:
            futs = {ex.submit(do_kw, kw): kw for kw in dict.fromkeys([t[1] for t in tasks])}
            for fut in as_completed(futs):
                try:
                    kw, res = fut.result()
                    kw_results[kw] = res
                except Exception:
                    pass

        # 按板块逐个匹配，来源标签记录板块名
        for b in boards_sel:
            bname = str(b.get("name") or "")
            found_for_board = []
            for kw in etf_keywords_for_board(bname):
                for secid, code, name in kw_results.get(kw) or []:
                    if (secid, name) not in found_for_board:
                        found_for_board.append((secid, name))
            tokens = etf_match_tokens_for_board(bname)
            if tokens and found_for_board:
                strict_found = [x for x in found_for_board if any(t in x[1] for t in tokens)]
                if strict_found:
                    found_for_board = strict_found
            # 若第一个关键词命中太多（如 半导体 命中20只），最多取每个板块前 16 只按成交额再精筛
            for secid, name in found_for_board[:16]:
                if secid not in cands:
                    cands[secid] = {"secid": secid, "symbol": secid.split(".", 1)[1], "name": name, "tags": [bname]}
                elif bname not in cands[secid]["tags"]:
                    cands[secid]["tags"].append(bname)

    cand_list = list(cands.values())
    if not cand_list:
        return [], 0, "未从选中板块匹配到对应的场内ETF，可换个板块重试"

    # 拉实时行情（分批），剔除停牌/无报价，过滤成交额太小的冷门ETF
    q_map = {}
    for i in range(0, len(cand_list), 40):
        chunk = [c["secid"] for c in cand_list[i:i + 40]]
        try:
            qs = stock_client.fetch_quotes(chunk, 8)
        except Exception:
            qs = {}
        if not qs:
            try:
                qs = stock_client._fetch_tencent_quotes(chunk, 6)
            except Exception:
                qs = {}
        for sid, q in qs.items():
            if q is not None and getattr(q, "price", None):
                q_map[sid] = q

    cand_list = [c for c in cand_list if c["secid"] in q_map]
    cand_list.sort(key=lambda c: (q_map[c["secid"]].amount or 0), reverse=True)
    liquid = [c for c in cand_list if (q_map[c["secid"]].amount or 0) >= 1e7]
    if len(liquid) < 3:
        liquid = cand_list[:15]
    scan_list = liquid[:80]
    total = len(scan_list)
    if progress_cb:
        progress_cb(0, total)
    if total == 0:
        return [], 0, "匹配到的ETF暂无有效实时报价"

    mapped_strat = ETF_STRAT_TO_SCREEN.get(strategy)

    def scan_one(c):
        if should_stop and should_stop():
            return None
        sid = c["secid"]
        q = q_map[sid]
        k_limit = 680 if mapped_strat in ("five_ma_bull", "ma610_break") else 120
        try:
            data = stock_client.fetch_kline_data(sid, k_limit, 8, include_periods=False)
            daily = data.get("daily") or []
        except Exception:
            daily = []
        if not daily:
            return None
        diag = compute_technical_diagnosis(daily, q)
        score = diag.get("score")
        adv = build_trade_advice(diag, q.price)
        s_metric, s_reason = "", ""
        if mapped_strat:
            item_base = {
                "secid": sid, "symbol": c["symbol"], "name": c["name"],
                "price": q.price, "change_pct": q.change_percent or 0.0,
                "turnover_rate": q.turnover_rate, "volume_ratio": q.volume_ratio,
                "amount_yuan": q.amount or 0.0,
            }
            try:
                ok, s_metric, s_reason = evaluate_screen_strategy(mapped_strat, daily, item_base)
            except Exception:
                ok = False
            if not ok:
                return None
        elif diag.get("insufficient"):
            return None

        metric = s_metric or f"技术评分 {score} · {diag.get('rating', '')}"
        reason = adv.get("reason") or s_reason or adv.get("one_liner", "")
        tags_str = " / ".join(c["tags"][:2])
        item_out = {
            "secid": sid, "symbol": c["symbol"], "name": c["name"],
            "price": q.price, "change_pct": q.change_percent or 0.0,
            "amount_yuan": q.amount or 0.0, "main_inflow": None,
            "tech_score": score, "rating": diag.get("rating", ""),
            "action_label": adv.get("short_label") or adv.get("action_label") or "",
            "action_color": adv.get("action_color") or "#7CC4FF",
            "board_tags": tags_str,
            "buy_text": f"{_diag_fp(adv.get('buy_low'))}~{_diag_fp(adv.get('buy_high'))}" if adv.get("available") else "--",
            "stop_text": _diag_fp(adv.get("stop_loss")) if adv.get("available") else "--",
            "tp_text": f"{_diag_fp(adv.get('tp1'))} / {_diag_fp(adv.get('tp2'))}" if adv.get("available") else "--",
        }
        return {"item": item_out, "metric": metric, "reason": reason}

    matched = []
    done_count = 0
    import threading as _th
    lock = _th.Lock()
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(scan_one, c) for c in scan_list]
        for fut in as_completed(futs):
            with lock:
                done_count += 1
                dc = done_count
            if progress_cb and (dc % 3 == 0 or dc == total):
                try:
                    progress_cb(dc, total)
                except Exception:
                    pass
            try:
                r = fut.result()
                if r is not None:
                    matched.append(r)
            except Exception:
                pass

    matched.sort(key=lambda r: ((r["item"].get("tech_score") or 0), (r["item"].get("change_pct") or 0)), reverse=True)
    return matched[:60], total, ""


def _mobile_sma_series(closes: list, n: int) -> list:
    out = []
    s = 0.0
    for i, c in enumerate(closes):
        s += c
        if i >= n:
            s -= closes[i - n]
        out.append(round(s / n, 5) if i >= n - 1 else None)
    return out


def run_mobile_screen_task(strategy_key: str, pool_key: str, ex_st: bool, watchlist_snapshot: list, stocks_snapshot: dict, progress_cb=None, should_stop=None) -> tuple[list, int, str]:
    """在手机HTTP后台线程里执行与专业选股器完全一致的选股逻辑（纯数据，不碰Tk，不弹窗）。"""
    import stock_client
    valid_strats = {k for k, _l, _d in SCREEN_STRATEGIES}
    if strategy_key not in valid_strats:
        return [], 0, "不支持的选股策略"
    try:
        if pool_key == "watchlist":
            items = []
            flow_map = {}
            if strategy_key == "inflow_strong":
                try:
                    snap = stock_client.fetch_market_snapshot(10, False)
                    flow_map = {s["secid"]: s for s in snap.get("stocks", [])}
                except Exception:
                    flow_map = {}
            for sid in list(watchlist_snapshot or []):
                q = stocks_snapshot.get(sid)
                base = flow_map.get(sid) or {}
                items.append({
                    "secid": sid,
                    "symbol": sid.split(".", 1)[1],
                    "name": q.name if q else base.get("name", sid),
                    "price": q.price if q else base.get("price"),
                    "change": q.change if q else base.get("change"),
                    "previous_close": q.previous_close if q else base.get("previous_close"),
                    "change_pct": (q.change_percent if q else base.get("change_pct")) or 0.0,
                    "turnover_rate": q.turnover_rate if q else base.get("turnover_rate"),
                    "volume_ratio": q.volume_ratio if q else base.get("volume_ratio"),
                    "amplitude": q.amplitude if q else base.get("amplitude"),
                    "amount_yuan": (q.amount if q else base.get("amount_yuan")) or 0.0,
                    "main_inflow": base.get("main_inflow"),
                    "pe": q.pe if q else base.get("pe"),
                    "pb": q.pb if q else base.get("pb"),
                    "market_cap": q.total_market_cap if q else base.get("market_cap"),
                })
        elif pool_key == "inflow200":
            snap = stock_client.fetch_market_snapshot(10, False)
            stocks = sorted(snap.get("stocks", []), key=lambda x: x.get("main_inflow") or 0, reverse=True)
            items = stocks[:200]
        else:
            items = stock_client.fetch_board_stocks("aStock", "Turnover", 300, 8, force=True)
    except Exception as exc:
        return [], 0, f"股票池获取失败：{exc}"

    if ex_st:
        items = [it for it in items if "ST" not in str(it.get("name", "")).upper() and "退" not in str(it.get("name", ""))]
    items = items[:250]
    total = len(items)
    if progress_cb:
        progress_cb(0, total)
    if total == 0:
        return [], 0, "股票池为空或自选股为空，暂无可扫描标的"

    from concurrent.futures import ThreadPoolExecutor, as_completed
    matched = []
    if strategy_key == "inflow_strong":
        for it in items:
            if should_stop and should_stop():
                return [], total, "软件正在退出，已停止扫描"
            ok, metric, reason = evaluate_screen_strategy(strategy_key, None, it)
            if ok:
                matched.append({"item": it, "metric": metric, "reason": reason})
        if progress_cb:
            progress_cb(total, total)
        matched.sort(key=lambda r: r["item"].get("main_inflow") or 0, reverse=True)
    else:
        import threading as _th
        done_count = 0
        counter_lock = _th.Lock()

        def scan_one(it):
            nonlocal done_count
            if should_stop and should_stop():
                return None
            bars = None
            try:
                k_limit = 680 if strategy_key in ("five_ma_bull", "ma610_break") else 80
                k_timeout = 10 if strategy_key in ("five_ma_bull", "ma610_break") else 6
                data = stock_client.fetch_kline_data(it["secid"], k_limit, k_timeout, include_periods=False)
                bars = data.get("daily") or []
            except Exception:
                bars = None
            ok, metric, reason = False, "", ""
            try:
                ok, metric, reason = evaluate_screen_strategy(strategy_key, bars, it)
            except Exception:
                pass
            with counter_lock:
                done_count += 1
                dc = done_count
            if progress_cb and (dc % 5 == 0 or dc == total):
                try:
                    progress_cb(dc, total)
                except Exception:
                    pass
            return (it, metric, reason) if ok else None

        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(scan_one, it) for it in items]
            for fut in as_completed(futures):
                if should_stop and should_stop():
                    break
                try:
                    res = fut.result()
                    if res is not None:
                        it, metric, reason = res
                        matched.append({"item": it, "metric": metric, "reason": reason})
                except Exception:
                    pass
        matched.sort(key=lambda r: (r["item"].get("change_pct") or 0), reverse=True)

    return matched[:80], total, ""


class NewsApp(tk.Tk):
    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__()
        self.config_data = config
        self.feeds = config["feeds"]
        self.feed_categories = [str(feed["category"]) for feed in self.feeds]
        self.search_category = "搜索结果"
        self.categories = self.feed_categories + [self.search_category]
        self.active_search_query = ""
        self.search_requested = False
        self.news: dict[str, list[NewsItem]] = {category: [] for category in self.categories}
        self.trees: dict[str, ttk.Treeview] = {}
        self.category_tabs: dict[str, tk.Frame] = {}
        self.news_filter_entries: dict[str, tk.Entry] = {}
        self.filter_placeholders: dict[str, tk.Label] = {}
        self.cat_chip_widgets: dict[str, tk.Label] = {}
        self.stock_entry_placeholder: tk.Label | None = None
        self.current_item: NewsItem | None = None
        self.summary_cache: dict[str, str] = {}
        self.summary_errors: dict[str, str] = {}
        self.pending_summaries: set[str] = set()
        self.current_stock: StockQuote | None = None
        self.current_premarket: PremarketQuote | None = None
        self.premarket_sectors: list[PremarketQuote] = []
        self.premarket_companies: list[PremarketQuote] = []
        self.premarket_refreshing = False
        self.next_premarket_refresh_at: float | None = None
        self.screening_results: dict[tuple[str, str], TrackingReport] = {}
        self.current_screening: TrackingPick | None = None
        self.selection_tracker = SelectionTracker()
        self.sector_results: dict[str, TrackingReport] = {}
        self.current_sector_pick: TrackingPick | None = None
        self.sector_running = False
        self.sector_quote_running = False
        self.next_sector_quote_at: float | None = None
        self.screening_running = False
        self.screening_quote_running = False
        self.next_screening_quote_at: float | None = None
        self.stocks: dict[str, StockQuote] = {}
        self.mini_window: tk.Toplevel | None = None
        self.mini_tree: ttk.Treeview | None = None
        self.mini_drag_offset = (0, 0)
        self.mini_opacity_bar: tk.Frame | None = None
        self.mini_opacity_var: tk.DoubleVar | None = None
        self.mini_vopacity: tk.Scale | None = None
        self.mini_header: tk.Frame | None = None
        self.mini_index_label: tk.Label | None = None
        self.mini_title_label: tk.Label | None = None
        self.mini_hide_button: tk.Button | None = None
        self.mini_restore_button: tk.Button | None = None
        self.mini_close_button: tk.Button | None = None
        self.mini_hidden = False
        self.mini_hidden_height = 0
        self.mini_index_quote: StockQuote | None = None
        self.mini_index_inflight = False
        self.mini_index_fetched_at = 0.0
        self.mini_base_height = 0
        self.mini_selected = ""
        self.watchlist_path = WATCHLIST_PATH
        self.watchlist, self.watchlist_error = self._load_watchlist()
        self.stock_refreshing = False
        self.stock_adding = False
        self.quote_refresh_seconds = config["quote_refresh_seconds"]
        self.stock_refresh_started_at = 0.0
        self.next_stock_refresh_at: float | None = None
        self.stock_technical_updated_at = 0.0
        self.refreshing = False
        self.closed = False
        self.next_refresh_at: float | None = None
        self.detail_visible = False
        self.main_nav_buttons: dict[Any, tk.Button] = {}
        self.news_subnav_buttons: dict[str, tk.Button] = {}
        self.stock_subnav_buttons: list[tk.Button] = []
        self.stock_subtab_frames: list[tk.Frame] = []
        self._chromeless_notebooks: list[tk.Frame] = []
        self.news_filter_var = tk.StringVar()
        self.news_filter_after: str | None = None
        self.stock_sort_column = ""
        self.stock_sort_desc = False
        self._toast_job: str | None = None
        self._toast_label: tk.Label | None = None

        # 专业行情终端新增状态
        self.index_quotes: dict[str, StockQuote] = {}
        self._index_inflight = False
        self._active_index_secid: str | None = None
        self._kline_cache: dict[str, tuple[float, dict]] = {}
        self._kline_inflight: set[str] = set()
        self._chart_mode = "daily"
        self._detail_mode = "quote"
        self._chart_tab_labels: dict[str, tk.Label] = {}
        self._sash_ratio = 0.60
        self._last_news_category = self.feed_categories[0] if self.feed_categories else self.search_category

        self.title("全球要闻 · 专业行情终端")
        screen_width = self.winfo_screenwidth()
        screen_height = self.winfo_screenheight()
        width = min(1560, max(1200, screen_width - 70))
        height = min(960, max(760, screen_height - 100))
        pos_x = max(0, (screen_width - width) // 2)
        pos_y = max(0, (screen_height - height) // 2 - 12)
        self.geometry(f"{width}x{height}+{pos_x}+{pos_y}")
        self.minsize(1180, 720)
        self.configure(bg=UI_BG)
        self._set_app_icon()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self._configure_styles()
        self._init_pro_state()
        self._build_ui()
        self._bind_shortcuts()
        self.after(50, self._select_default_view)
        self.after(100, self.start_stock_refresh)
        self.after(180, self._fetch_index_quotes)
        self.after(700, self.start_refresh)
        self.after(500, self._tick)
        self.after(2500, self._start_mobile_web_server)


    def _make_xscroll_handler(self, scrollbar: ttk.Scrollbar):
        def handler(first: str, last: str) -> None:
            if float(first) <= 0.0 and float(last) >= 0.999:
                scrollbar.grid_remove()
            else:
                scrollbar.grid()
        return handler

    def _make_nav_button(self, parent: tk.Misc, text: str, command, sub: bool = False) -> tk.Button:
        return self._button(parent, text, command, kind="ghost", small=sub)

    def _update_nav_badges(self) -> None:
        if hasattr(self, "news_nav_item") and self.news_nav_item.winfo_exists():
            total = sum(len(self.news.get(c, [])) for c in self.feed_categories)
            self.news_nav_item.set_badge(str(total) if total else "")
        self._update_alert_badge()
        self._update_plan_overview_badge()
        nav = getattr(self, "daily_checkup_nav_item", None)
        if nav is not None:
            try:
                stop_n = int(getattr(self, "_checkup_last_summary", {}).get("stop", 0))
                nav.set_badge(str(stop_n) if stop_n else "")
            except Exception:
                pass



    def _refresh_nav_styles(self) -> None:
        if not hasattr(self, "notebook"):
            return
        try:
            is_stock = self.notebook.index("current") == self.notebook.index(self.stock_tab)
        except (tk.TclError, IndexError):
            is_stock = False
        active_key = None
        if is_stock:
            active_key = ("stock", self.stock_subnotebook.index("current"))
        else:
            try:
                cur_tab = self.news_notebook.nametowidget(self.news_notebook.select())
            except (tk.TclError, KeyError):
                cur_tab = None
            for category, tab in self.category_tabs.items():
                if tab == cur_tab:
                    active_key = ("news", category)
                    break

        for idx, item in enumerate(self.nav_stock_items):
            item.set_active(active_key == ("stock", idx))
        if hasattr(self, "news_nav_item"):
            self.news_nav_item.set_active(bool(active_key and active_key[0] == "news"))
        self._update_nav_badges()

        for category, chip in self.cat_chip_widgets.items():
            if active_key == ("news", category):
                chip.configure(bg=UI_PRIMARY, fg="#FFFFFF")
            else:
                chip.configure(bg=UI_SUBTLE, fg="#B7C5D8")

        if active_key is not None and active_key[0] == "news":
            category = active_key[1]
            if category != self.search_category:
                self._last_news_category = category
            title = f"搜索 · {self.active_search_query}" if category == self.search_category and self.active_search_query else category
            self.page_title_label.configure(text=title)
            self.page_subtitle_var.set("单击预览摘要  ·  双击打开原文  ·  右键更多")
        else:
            meta = {
                0: ("自选行情", "实时报价 · 五档盘口 · 分时/日K/周K/月K · 点击表头排序"),
                1: ("板块资金", "行业/概念涨跌与主力净流入 · 全市场涨跌家数与涨停统计"),
                2: ("智能选股", "技术形态 + 主力资金多策略扫描 · 单击看K线 · 双击加自选"),
                3: ("多股同列", "自选股多图并排实时盯盘 · 分时/日K切换 · 分组翻页"),
                4: ("预警中心", "到价与涨跌幅提醒 · 触发声音与弹窗通知 · 自动保存规则"),
                5: ("策略总览", "全部策略集中监控 · 单击预览策略逻辑 · 双击右侧看决策树 · 支持时间轴与执行复盘"),
                6: ("自选每日体检", "按「该买 / 该拿 / 该减 / 该止损」自动分组自选 · 自动算止损止盈点 · 收盘后静默更新，绝不弹窗"),
            }
            idx = active_key[1] if active_key is not None else 0
            title, sub = meta.get(idx, ("投资看板", ""))
            self.page_title_label.configure(text=title)
            self.page_subtitle_var.set(sub)

        if hasattr(self, "search_container"):
            if active_key is not None and active_key[0] == "news":
                if self.search_container.winfo_manager() != "pack":
                    self.search_container.pack(side="left", padx=(0, 8))
            else:
                if self.search_container.winfo_manager() == "pack":
                    self.search_container.pack_forget()
            if not self.refreshing:
                self.refresh_button.configure(text="立即刷新" if (active_key and active_key[0] == "news") else "刷新行情")

    def _select_main_tab(self, tab: tk.Frame) -> None:
        self.notebook.select(tab)
        self._on_tab_changed()
        self.after_idle(self._align_chromeless_notebooks)

    def _select_news_subtab(self, category: str) -> None:
        if category not in self.category_tabs:
            return
        self.notebook.select(self.news_tab)
        self.news_notebook.select(self.category_tabs[category])
        self._on_tab_changed()
        self.after_idle(self._align_chromeless_notebooks)

    def _select_stock_subtab(self, index: int) -> None:
        self.notebook.select(self.stock_tab)
        self.stock_subnotebook.select(index)
        self._on_tab_changed()
        self.after_idle(self._align_chromeless_notebooks)

    def _update_filter_placeholders(self) -> None:
        keyword = self.news_filter_var.get()
        focused = self.focus_get()
        for category, label in self.filter_placeholders.items():
            if not label.winfo_exists():
                continue
            entry = self.news_filter_entries[category]
            if keyword or focused is entry:
                label.place_forget()
            else:
                label.place(x=8, y=5)
        self._update_nav_badges()

    def _update_stock_placeholder(self) -> None:
        label = self.stock_entry_placeholder
        if label is None or not label.winfo_exists():
            return
        if self.stock_symbol_var.get() or self.focus_get() is self.stock_entry:
            label.place_forget()
        else:
            label.place(x=8, y=5)

    def _update_search_placeholder(self) -> None:
        if not hasattr(self, "search_placeholder"):
            return
        if self.search_var.get() or self.focus_get() == self.search_entry:
            self.search_placeholder.place_forget()
        else:
            self.search_placeholder.place(x=30, y=6)

    def _on_search_escape(self, _event=None):
        if self.search_var.get():
            self.search_var.set("")
            self._update_search_placeholder()
        else:
            self.search_entry.selection_range(0, 0)
            self.focus_set()
        return "break"

    def _clear_search(self) -> None:
        self.search_var.set("")
        self._update_search_placeholder()
        self.search_entry.focus_set()
        self.status_var.set("搜索框已清空；按回车或点击“搜索新闻”可重新搜索。")

    def _bind_shortcuts(self) -> None:
        self.bind("<Control-f>", lambda _e: self._focus_global_search())
        self.bind("<Control-k>", self._focus_context_filter)
        self.bind("<F5>", lambda _e: self._refresh_active_page())
        self.bind("<F1>", lambda _e: self._show_shortcuts_help())
        for i in range(5):
            self.bind(f"<Control-Key-{i+1}>", lambda _e, idx=i: self._select_stock_subtab(idx))
        self.bind("<Control-Key-6>", lambda _e: self._go_news_home())
        self.bind("<Control-c>", self._copy_shortcut)

    def _focus_global_search(self) -> str:
        self._go_news_home()
        self.search_entry.focus_set()
        self.search_entry.selection_range(0, "end")
        return "break"

    def _focus_context_filter(self, _event=None) -> str:
        if self.notebook.index("current") == self.notebook.index(self.news_tab):
            current_index = self.news_notebook.index("current")
            for category, entry in self.news_filter_entries.items():
                if self.news_notebook.index(self.category_tabs[category]) == current_index:
                    entry.focus_set()
                    entry.selection_range(0, "end")
                    break
        elif self._is_watchlist_visible():
            self.stock_entry.focus_set()
            self.stock_entry.selection_range(0, "end")
        return "break"

    def _copy_shortcut(self, _event=None):
        focus = self.focus_get()
        if focus is not None and focus.winfo_class() in {"Entry", "Text", "TEntry", "TCombobox"}:
            return None
        self.copy_current_link()
        return "break"

    def _refresh_active_page(self):
        if self._is_news_tab_active():
            self.start_refresh()
            return "break"
        sub_index = self.stock_subnotebook.index("current")
        if sub_index == 0:
            self.start_stock_refresh(True)
            self._ensure_kline_data(force=True)
            self._refresh_book_now(force=True)
        elif sub_index == 1:
            self.start_board_flow_refresh(force=True)
        elif sub_index == 2:
            self.start_pro_screen()
        elif sub_index == 3:
            self.start_multi_refresh(force=True)
        elif sub_index == 4:
            self._check_alerts_now()
            self._toast("已立即执行一次预警检测")
        elif sub_index == getattr(self, "_plan_overview_tab_index", 5):
            self._plan_overview_refresh_now()
        elif sub_index == getattr(self, "_daily_checkup_tab_index", 6):
            self._daily_checkup_refresh_all()
        return "break"

    def _sync_auto_button(self) -> None:
        if hasattr(self, "toggle_switch") and self.toggle_switch.winfo_exists():
            self.toggle_switch._draw()

    def _position_initial_sash(self) -> None:
        if self.closed or self._sash_tries > 25:
            return
        self._sash_tries += 1
        width = self.content.winfo_width()
        if width < 500:
            self.after(120, self._position_initial_sash)
            return
        try:
            self.content.sashpos(0, int(width * self._sash_ratio))
        except tk.TclError:
            pass
        self._align_chromeless_notebooks()

    def _set_detail_panel_visible(self, visible: bool | None = None) -> None:
        if visible is None:
            visible = not self.detail_visible
        self.detail_visible = bool(visible)
        panels = {str(panel) for panel in self.content.panes()}
        is_visible = str(self.detail_panel) in panels
        if self.detail_visible and not is_visible:
            self.content.add(self.detail_panel, weight=4)
            self.update_idletasks()
            try:
                self.content.sashpos(0, int(self.content.winfo_width() * self._sash_ratio))
            except tk.TclError:
                pass
        elif not self.detail_visible and is_visible:
            self.content.forget(self.detail_panel)
        else:
            return
        if hasattr(self, "detail_toggle_button"):
            self.detail_toggle_button.configure(text="收起详情" if self.detail_visible else "展开详情")
        self.after_idle(self._align_chromeless_notebooks)

    def _on_news_filter_changed(self, *_args) -> None:
        if self.news_filter_after is not None:
            try:
                self.after_cancel(self.news_filter_after)
            except tk.TclError:
                pass
        self.news_filter_after = self.after(220, self._apply_news_filter_now)

    def _apply_news_filter_now(self) -> None:
        self.news_filter_after = None
        self._update_filter_placeholders()
        if self.closed or not hasattr(self, "news_notebook"):
            return
        try:
            current_tab = self.news_notebook.nametowidget(self.news_notebook.select())
        except tk.TclError:
            return
        for category, tab in self.category_tabs.items():
            if tab == current_tab:
                self._render_category(category, preserve_selection=True)
                break

    def _clear_news_filter(self) -> None:
        self.news_filter_var.set("")
        self._update_filter_placeholders()

    def _show_news_menu(self, event: tk.Event, category: str) -> None:
        tree = self.trees[category]
        row = tree.identify_row(event.y)
        if row:
            tree.selection_set(row)
            tree.focus(row)
            self._on_select(category)
        has_item = bool(self.current_item)
        menu = tk.Menu(
            self,
            tearoff=0,
            bg=UI_CARD,
            fg=UI_TEXT,
            activebackground=UI_PRIMARY_SOFT,
            activeforeground=UI_PRIMARY_DARK,
            font=(FONT_FAMILY, 9),
        )
        menu.add_command(label="打开原文（双击 / Enter）", command=lambda: self.open_selected(category), state="normal" if has_item else "disabled")
        menu.add_command(label="复制链接", command=self.copy_current_link, state="normal" if has_item else "disabled")
        menu.add_command(label="复制标题", command=self.copy_current_title, state="normal" if has_item else "disabled")
        if has_item and self.current_item is not None:
            source = self.current_item.source
            menu.add_separator()
            menu.add_command(label=f"只看来源：{source}", command=lambda s=source: self.news_filter_var.set(s))
        if self.news_filter_var.get().strip():
            menu.add_command(label="清除本页筛选", command=self._clear_news_filter)
        menu.tk_popup(event.x_root, event.y_root)

    def _toggle_stock_technicals(self) -> None:
        columns = tuple(self.stock_tree.cget("columns"))
        if self.stock_show_technicals_var.get():
            self.stock_tree.configure(displaycolumns=columns)
        else:
            self.stock_tree.configure(displaycolumns=self.stock_core_columns)

    def _sort_stocks_by(self, column: str) -> None:
        if self.stock_sort_column == column:
            self.stock_sort_desc = not self.stock_sort_desc
        else:
            self.stock_sort_column = column
            self.stock_sort_desc = column not in {"symbol", "name", "trade_advice"}
        for col, heading in self.stock_headings.items():
            arrow = "  ↓" if col == self.stock_sort_column and self.stock_sort_desc else "  ↑" if col == self.stock_sort_column else ""
            self.stock_tree.heading(col, text=heading + arrow)
        self._render_stocks()
        if column in ("diag_score", "trade_advice"):
            self._schedule_watch_diag_batch(max_age=25, delay_ms=150)

    def _show_stock_menu(self, event: tk.Event) -> None:
        row = self.stock_tree.identify_row(event.y)
        if row:
            self.stock_tree.selection_set(row)
            self.stock_tree.focus(row)
            self._on_stock_select()
        has_selection = bool(self.stock_tree.selection())
        menu = tk.Menu(
            self,
            tearoff=0,
            bg=UI_CARD,
            fg=UI_TEXT,
            activebackground=UI_PRIMARY_SOFT,
            activeforeground=UI_PRIMARY_DARK,
            font=(FONT_FAMILY, 9),
        )
        menu.add_command(label="查看行情网页", command=self.open_selected_stock, state="normal" if has_selection else "disabled")
        menu.add_command(label="复制行情链接", command=self.copy_current_link, state="normal" if self.current_stock else "disabled")
        menu.add_command(label="复制名称与代码", command=self.copy_current_title, state="normal" if self.current_stock else "disabled")
        menu.add_separator()
        menu.add_command(label="刷新全部行情", command=lambda: self.start_stock_refresh(True))
        menu.add_command(label="技术面深度诊断", command=lambda r=row: self._open_diag_window(r) if r else None, state="normal" if has_selection else "disabled")
        menu.add_command(label="操作策略（决策树）", command=lambda r=row: self._open_plan_for_row(r), state="normal" if has_selection else "disabled")
        menu.add_command(label="按技术点位自动止损止盈", command=lambda r=row: self._apply_tech_levels_to_plan(r), state="normal" if has_selection else "disabled")
        menu.add_command(label="设置均线预警", command=lambda r=row: self._prefill_ma_alert_for_secid(r) if r else None, state="normal" if has_selection else "disabled")
        menu.add_command(label="设置价格预警", command=lambda: self._prefill_alert_for_secid(row) if row else None, state="normal" if has_selection else "disabled")
        menu.add_command(label="删除自选（Delete）", command=self.delete_selected_stock, state="normal" if has_selection else "disabled")
        menu.tk_popup(event.x_root, event.y_root)

    def copy_current_title(self) -> None:
        title = ""
        if self.current_item:
            title = self.current_item.title
        elif self.current_stock:
            title = f"{self.current_stock.name}（{self.current_stock.symbol}）"
        elif self.current_premarket:
            title = f"{self.current_premarket.name}（{self.current_premarket.symbol}）"
        if title:
            self.clipboard_clear()
            self.clipboard_append(title)
            self._toast("标题已复制到剪贴板")

    def _toast(self, message: str) -> None:
        if self.closed:
            return
        if self._toast_job is not None:
            try:
                self.after_cancel(self._toast_job)
            except tk.TclError:
                pass
            self._toast_job = None
        if self._toast_label is not None and self._toast_label.winfo_exists():
            self._toast_label.destroy()
        label = tk.Label(
            self, text=f"  ✓  {message}  ", font=(FONT_FAMILY, 9, "bold"),
            fg="#E8EEF7", bg="#1E3D63", padx=12, pady=8, cursor="arrow",
            highlightthickness=1, highlightbackground="#2D8CF0",
        )
        label.place(relx=0.985, rely=0.945, anchor="se")
        label.lift()
        self._toast_label = label
        self._toast_job = self.after(2100, self._dismiss_toast)

    def _dismiss_toast(self) -> None:
        self._toast_job = None
        if self._toast_label is not None and self._toast_label.winfo_exists():
            self._toast_label.destroy()
        self._toast_label = None

    def _show_shortcuts_help(self) -> None:
        existing = getattr(self, "shortcuts_window", None)
        if existing is not None and existing.winfo_exists():
            existing.lift()
            existing.focus_force()
            return
        window = tk.Toplevel(self)
        self.shortcuts_window = window
        window.title("键盘快捷键与操作提示")
        window.geometry("560x550")
        window.resizable(False, False)
        window.configure(bg=UI_BG)
        window.transient(self)

        header = tk.Frame(window, bg=SIDEBAR_BG, padx=24, pady=16)
        header.pack(fill="x")
        tk.Label(header, text="快捷键与高效操作", font=(FONT_FAMILY, 15, "bold"), fg=UI_TEXT, bg=SIDEBAR_BG).pack(anchor="w")
        tk.Label(header, text="专业看盘常用功能一键直达", font=(FONT_FAMILY, 9), fg=UI_MUTED, bg=SIDEBAR_BG).pack(anchor="w", pady=(4, 0))

        body = tk.Frame(window, bg=UI_CARD, padx=24, pady=14, highlightthickness=1, highlightbackground=UI_BORDER)
        body.pack(fill="both", expand=True, padx=20, pady=14)
        shortcuts = (
            ("Ctrl + 1~5", "切换 自选行情 / 板块资金 / 智能选股 / 多股同列 / 预警中心"),
            ("Ctrl + 6", "切换到资讯要闻"),
            ("Ctrl + F", "聚焦新闻搜索框并打开资讯页"),
            ("Ctrl + K", "聚焦当前页筛选框或股票代码输入框"),
            ("F5", "刷新当前页面数据"),
            ("K线图滚轮", "缩放K线显示蜡烛数量；鼠标悬停显示十字读数"),
            ("单击 / 双击", "单击看右侧行情K线；板块/选股结果双击加自选"),
            ("Delete / Esc", "删除选中自选 / 清空搜索框或退出盯盘小窗"),
        )
        for index, (key_text, desc) in enumerate(shortcuts):
            key_label = tk.Label(
                body,
                text=key_text,
                font=(FONT_FAMILY, 9, "bold"),
                fg="#7CC4FF",
                bg=UI_PRIMARY_SOFT,
                padx=10,
                pady=4,
            )
            key_label.grid(row=index, column=0, sticky="w", pady=4)
            tk.Label(body, text=desc, font=(FONT_FAMILY, 9), fg="#D5E0F0", bg=UI_CARD, anchor="w").grid(row=index, column=1, sticky="w", padx=(14, 0), pady=4)
        body.columnconfigure(1, weight=1)
        self._button(window, "知道了", window.destroy, kind="primary", small=True).pack(pady=(0, 12))

    def _load_watchlist(self) -> tuple[list[str], str]:
        if not self.watchlist_path.exists():
            return [], ""
        try:
            data = json.loads(self.watchlist_path.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                raise ValueError("自选股票文件格式不正确")
            secids = list(dict.fromkeys(item for item in data if isinstance(item, str) and "." in item))
            return secids[:50], ""
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return [], str(exc)

    def _save_watchlist(self) -> str:
        try:
            temporary_path = self.watchlist_path.with_suffix(".tmp")
            temporary_path.write_text(json.dumps(self.watchlist, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary_path.replace(self.watchlist_path)
            return ""
        except OSError as exc:
            return str(exc)

    def _button(self, parent: tk.Misc, text: str, command, kind: str = "secondary", small: bool = False, icon: str | None = None, height: int | None = None, bg: str | None = None):
        return RoundedButton(parent, text, command, kind=kind, small=small, icon=icon, height=height, bg=bg)

    def _embed_chromeless(self, notebook: ttk.Notebook, holder: tk.Frame) -> None:
        notebook.place(in_=holder, x=0, y=-28, relwidth=1.0, relheight=1.0, height=28)
        self._chromeless_notebooks.append(notebook)
        notebook.bind("<Map>", lambda _e, nb=notebook: self.after_idle(self._align_chromeless_notebooks))

    def _align_chromeless_notebooks(self) -> None:
        for notebook in self._chromeless_notebooks:
            if not notebook.winfo_exists():
                continue
            bar_height = getattr(notebook, "_measured_bar_h", None)
            try:
                current = notebook.nametowidget(notebook.select())
                if current.winfo_ismapped():
                    measured = current.winfo_rooty() - notebook.winfo_rooty()
                    if 15 <= measured <= 60:
                        bar_height = measured
            except (tk.TclError, KeyError):
                pass
            if bar_height is None:
                bar_height = 28
            notebook._measured_bar_h = bar_height
            notebook.place_configure(x=0, y=-bar_height, relwidth=1.0, relheight=1.0, height=bar_height)

    def _set_app_icon(self) -> None:
        try:
            icon = tk.PhotoImage(width=32, height=32)
            icon.put(UI_PRIMARY, to=(0, 0, 32, 32))
            icon.put("#FFFFFF", to=(7, 17, 11, 26))
            icon.put("#67E8F9", to=(13, 7, 19, 26))
            icon.put("#FFFFFF", to=(21, 12, 25, 26))
            self._app_icon = icon
            self.iconphoto(True, icon)
        except tk.TclError:
            pass

    def _configure_styles(self) -> None:
        style = ttk.Style(self)
        if "clam" in style.theme_names():
            style.theme_use("clam")

        style.configure(
            "Treeview",
            font=(FONT_FAMILY, 9),
            rowheight=32,
            background=UI_CARD,
            fieldbackground=UI_CARD,
            foreground=UI_TEXT,
            bordercolor=UI_BORDER,
            lightcolor=UI_BORDER,
            darkcolor=UI_BORDER,
            borderwidth=0,
            relief="flat",
        )
        style.map("Treeview", background=[("selected", "#1E3D63")], foreground=[("selected", "#FFFFFF")])
        style.configure(
            "Treeview.Heading",
            font=(FONT_FAMILY, 9, "bold"),
            foreground="#A9B8CD",
            background=UI_SUBTLE,
            relief="flat",
            borderwidth=0,
            padding=(8, 8),
        )
        style.map("Treeview.Heading", background=[("active", "#223046")], foreground=[("active", "#7CC4FF")])

        style.configure(
            "News.Treeview",
            font=(FONT_FAMILY, 9),
            rowheight=34,
            background=UI_CARD,
            fieldbackground=UI_CARD,
            foreground=UI_TEXT,
            bordercolor=UI_BORDER,
            lightcolor=UI_BORDER,
            darkcolor=UI_BORDER,
            borderwidth=0,
            relief="flat",
        )
        style.configure(
            "News.Treeview.Heading",
            font=(FONT_FAMILY, 9, "bold"),
            padding=(8, 8),
            background=UI_SUBTLE,
            foreground="#A9B8CD",
            relief="flat",
            borderwidth=0,
        )
        style.map("News.Treeview", background=[("selected", "#1E3D63")], foreground=[("selected", "#FFFFFF")])
        style.map("News.Treeview.Heading", background=[("active", "#223046")], foreground=[("active", "#7CC4FF")])

        style.configure(
            "Quote.Treeview",
            font=(MONO_FAMILY, 10),
            rowheight=33,
            background="#101722",
            fieldbackground="#101722",
            foreground=UI_TEXT,
            bordercolor="#101722",
            lightcolor="#101722",
            darkcolor="#101722",
            borderwidth=0,
            relief="flat",
        )
        style.map("Quote.Treeview", background=[("selected", "#1B3B63")])
        style.configure(
            "Quote.Treeview.Heading",
            font=(FONT_FAMILY, 9, "bold"),
            padding=(6, 8),
            background=UI_SUBTLE,
            foreground="#A9B8CD",
            relief="flat",
            borderwidth=0,
        )
        style.map("Quote.Treeview.Heading", background=[("active", "#223046")], foreground=[("active", "#7CC4FF")])

        style.configure(
            "Compact.Treeview",
            font=(FONT_FAMILY, 9),
            rowheight=31,
            background=UI_CARD,
            fieldbackground=UI_CARD,
            foreground=UI_TEXT,
            bordercolor=UI_BORDER,
            lightcolor=UI_BORDER,
            darkcolor=UI_BORDER,
            borderwidth=0,
            relief="flat",
        )
        style.configure(
            "Compact.Treeview.Heading",
            font=(FONT_FAMILY, 9, "bold"),
            padding=(8, 7),
            background=UI_SUBTLE,
            foreground="#A9B8CD",
            relief="flat",
            borderwidth=0,
        )
        style.map("Compact.Treeview", background=[("selected", "#1E3D63")], foreground=[("selected", "#FFFFFF")])
        style.map("Compact.Treeview.Heading", background=[("active", "#223046")], foreground=[("active", "#7CC4FF")])

        style.configure("Main.TNotebook", background=UI_CARD, borderwidth=0, tabmargins=(0, 0, 0, 0))
        style.configure("Sub.TNotebook", background=UI_CARD, borderwidth=0, tabmargins=(0, 0, 0, 0))

        style.configure(
            "TCombobox",
            font=(FONT_FAMILY, 9),
            padding=4,
            fieldbackground=UI_CARD,
            background=UI_CARD,
            foreground=UI_TEXT,
            arrowcolor=UI_MUTED,
            bordercolor=UI_BORDER,
            lightcolor=UI_BORDER,
            darkcolor=UI_BORDER,
        )
        style.map("TCombobox", fieldbackground=[("readonly", UI_CARD)], foreground=[("readonly", UI_TEXT)], bordercolor=[("focus", UI_PRIMARY)])
        self.option_add("*TCombobox*Listbox.background", UI_CARD)
        self.option_add("*TCombobox*Listbox.foreground", UI_TEXT)
        self.option_add("*TCombobox*Listbox.selectBackground", "#1E3D63")
        self.option_add("*TCombobox*Listbox.selectForeground", "#FFFFFF")

        for orient, w in (("Vertical.TScrollbar", 9), ("Horizontal.TScrollbar", 9)):
            style.configure(
                orient,
                background="#2B384C",
                troughcolor=UI_CARD,
                bordercolor=UI_CARD,
                arrowcolor=UI_MUTED,
                lightcolor="#2B384C",
                darkcolor="#2B384C",
                width=w,
            )
            style.map(orient, background=[("active", "#3E506B")])

        for st, bgc in (("Hidden.TNotebook", UI_BG), ("HiddenStock.TNotebook", UI_CARD)):
            style.configure(st, background=bgc, bordercolor=bgc, lightcolor=bgc, darkcolor=bgc, borderwidth=0, tabmargins=(0, 0, 0, 0), padding=0)
            style.layout(st, [("Notebook.client", {"sticky": "nswe"})])
        style.configure(
            "Modern.TPanedwindow",
            background=UI_BG,
            troughcolor=UI_BG,
            bordercolor=UI_BG,
            relief="flat",
            borderwidth=0,
            sashwidth=8,
        )

    def _build_ui(self) -> None:
        self.status_var = tk.StringVar(value="行情终端已就绪，正在连接实时行情…")
        self.countdown_var = tk.StringVar(value="")
        self.last_update_var = tk.StringVar(value="上次更新：—")
        self.clock_var = tk.StringVar(value=datetime.now().strftime("%H:%M:%S"))
        self.market_phase_var = tk.StringVar(value="")
        self.auto_var = tk.BooleanVar(value=True)

        # 底部状态栏
        tk.Frame(self, bg=UI_BORDER, height=1).pack(side="bottom", fill="x")
        status_bar = tk.Frame(self, bg=SIDEBAR_BG, padx=14, pady=5, bd=0)
        status_bar.pack(side="bottom", fill="x")
        self.status_dot = tk.Label(status_bar, text="●", font=(FONT_FAMILY, 8), fg=UI_PRIMARY, bg=SIDEBAR_BG)
        self.status_dot.pack(side="left", padx=(0, 6))
        tk.Label(status_bar, textvariable=self.status_var, font=(FONT_FAMILY, 9), fg="#B7C5D8", bg=SIDEBAR_BG, anchor="w").pack(side="left", fill="x", expand=True)
        tk.Label(status_bar, textvariable=self.countdown_var, font=(FONT_FAMILY, 9, "bold"), fg="#7CC4FF", bg=SIDEBAR_BG).pack(side="right", padx=(12, 12))
        tk.Label(status_bar, textvariable=self.last_update_var, font=(FONT_FAMILY, 9), fg=UI_MUTED, bg=SIDEBAR_BG).pack(side="right", padx=(12, 12))
        tk.Label(status_bar, text="红涨绿跌  ·  F5 刷新  ·  F1 帮助", font=(FONT_FAMILY, 9), fg=UI_MUTED, bg=SIDEBAR_BG).pack(side="right")

        body = tk.Frame(self, bg=UI_BG)
        body.pack(fill="both", expand=True)

        # ---------- 左侧终端导航栏 ----------
        sidebar = tk.Frame(body, width=176, bg=SIDEBAR_BG)
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)
        tk.Frame(body, bg=UI_BORDER, width=1).pack(side="left", fill="y")

        brand = tk.Frame(sidebar, bg=SIDEBAR_BG)
        brand.pack(fill="x", padx=14, pady=(16, 14))
        logo = tk.Canvas(brand, width=34, height=34, bg=SIDEBAR_BG, highlightthickness=0, bd=0)
        logo.pack(side="left")
        draw_round_rect(logo, 0.5, 0.5, 33.5, 33.5, 6, "#15243B", outline="#25446E", width=1)
        # 红绿K线图标
        logo.create_line(11, 8, 11, 25, fill=UI_UP, width=1)
        logo.create_rectangle(8, 13, 14, 21, fill=UI_UP, outline="")
        logo.create_line(23, 10, 23, 27, fill=UI_DOWN, width=1)
        logo.create_rectangle(20, 15, 26, 24, fill=UI_DOWN, outline="")
        brand_text = tk.Frame(brand, bg=SIDEBAR_BG)
        brand_text.pack(side="left", padx=(10, 0))
        tk.Label(brand_text, text="行情终端", font=(FONT_FAMILY, 14, "bold"), fg="#FFFFFF", bg=SIDEBAR_BG).pack(anchor="w")
        tk.Label(brand_text, text="PRO 实时交易台", font=(MONO_FAMILY, 8), fg=SIDEBAR_MUTED, bg=SIDEBAR_BG).pack(anchor="w", pady=(2, 0))

        tk.Frame(sidebar, bg=SIDEBAR_LINE, height=1).pack(fill="x", padx=14, pady=(0, 4))

        bottom_box = tk.Frame(sidebar, bg=SIDEBAR_BG)
        bottom_box.pack(side="bottom", fill="x")
        tk.Frame(bottom_box, bg=SIDEBAR_LINE, height=1).pack(fill="x", padx=14, pady=(8, 10))
        phase_row = tk.Frame(bottom_box, bg=SIDEBAR_BG)
        phase_row.pack(fill="x", padx=18, pady=(0, 6))
        tk.Label(phase_row, textvariable=self.market_phase_var, font=(FONT_FAMILY, 8, "bold"), fg="#7CC4FF", bg=SIDEBAR_BG, anchor="w").pack(side="left")
        auto_row = tk.Frame(bottom_box, bg=SIDEBAR_BG)
        auto_row.pack(fill="x", padx=18)
        tk.Label(auto_row, text="自动刷新", font=(FONT_FAMILY, 9), fg=SIDEBAR_TEXT, bg=SIDEBAR_BG).pack(side="left")
        self.toggle_switch = ToggleSwitch(auto_row, self.auto_var, self._toggle_auto, bg=SIDEBAR_BG)
        self.toggle_switch.pack(side="right")
        self.auto_button = self.toggle_switch
        tk.Label(bottom_box, textvariable=self.clock_var, font=(MONO_FAMILY, 14, "bold"), fg=UI_TEXT, bg=SIDEBAR_BG).pack(anchor="w", padx=18, pady=(8, 4))
        mini_nav = NavItem(bottom_box, "盯盘小窗", "mini", self.enter_mini_mode)
        mini_nav.pack(fill="x")
        help_nav = NavItem(bottom_box, "快捷键 F1", "help", self._show_shortcuts_help)
        help_nav.pack(fill="x", pady=(0, 10))

        def section_header(text):
            tk.Label(sidebar, text=text, font=(FONT_FAMILY, 8, "bold"), fg=SIDEBAR_MUTED, bg=SIDEBAR_BG, anchor="w").pack(fill="x", padx=18, pady=(12, 4))

        self.nav_stock_items: list[NavItem] = []
        self.nav_news_items: dict[str, NavItem] = {}
        section_header("行情看盘")
        stock_defs = (("自选行情", "star", 0), ("板块资金", "layers", 1), ("智能选股", "funnel", 2), ("多股同列", "grid", 3), ("预警中心", "bell", 4), ("策略总览", "chart", 5), ("每日体检", "star", 6))
        for label, icon_name, idx in stock_defs:
            item = NavItem(sidebar, label, icon_name, lambda i=idx: self._select_stock_subtab(i))
            item.pack(fill="x")
            self.nav_stock_items.append(item)
        self.alert_nav_item = self.nav_stock_items[4]
        self.plan_overview_nav_item = self.nav_stock_items[5]
        self.daily_checkup_nav_item = self.nav_stock_items[6]

        section_header("资讯中心")
        self.news_nav_item = NavItem(sidebar, "资讯要闻", "news", self._go_news_home)
        self.news_nav_item.pack(fill="x")

        # ---------- 右侧工作区 ----------
        workspace = tk.Frame(body, bg=UI_BG)
        workspace.pack(side="left", fill="both", expand=True)

        self.index_bar = IndexTickerBar(workspace, on_select=self._on_index_bar_select, on_toggle=self._toggle_index_bar_collapsed)
        self.index_bar.pack(fill="x")
        self.index_bar.set_collapsed(bool(self._load_ui_prefs().get("index_bar_collapsed", True)))
        self.bind("<F8>", self._toggle_index_bar_collapsed)
        tk.Frame(workspace, bg=UI_BORDER, height=1).pack(fill="x")

        header_bar = tk.Frame(workspace, bg=UI_BG)
        header_bar.pack(fill="x", padx=14, pady=(9, 8))

        header_right = tk.Frame(header_bar, bg=UI_BG)
        header_right.pack(side="right")

        # 新闻搜索容器（仅在资讯页显示）
        search_container = tk.Frame(header_right, bg=UI_BG)
        self.search_container = search_container
        search_box = tk.Frame(search_container, bg=UI_CARD, highlightthickness=1, highlightbackground=UI_BORDER, highlightcolor=UI_PRIMARY, bd=0)
        search_box.pack(side="left")
        icon_cv = tk.Canvas(search_box, width=26, height=29, bg=UI_CARD, highlightthickness=0, bd=0)
        icon_cv.pack(side="left")
        draw_icon(icon_cv, "search", 13, 15, UI_MUTED, size=14, lw=1.6)
        self.search_var = tk.StringVar()
        self.search_entry = tk.Entry(
            search_box, textvariable=self.search_var, width=15, font=(FONT_FAMILY, 9),
            fg=UI_TEXT, bg=UI_CARD, insertbackground=UI_PRIMARY, relief="flat", bd=0, highlightthickness=0,
        )
        self.search_entry.pack(side="left", ipady=5, padx=(0, 6))
        icon_cv.bind("<Button-1>", lambda _e: self.search_entry.focus_set())
        self.search_placeholder = tk.Label(search_box, text="搜索新闻关键词", font=(FONT_FAMILY, 9), fg=UI_MUTED, bg=UI_CARD, bd=0, cursor="xterm")
        self.search_placeholder.place(x=30, y=6)
        self.search_placeholder.bind("<Button-1>", lambda _e: self.search_entry.focus_set())
        self.search_entry.bind("<FocusIn>", lambda _e: self._update_search_placeholder())
        self.search_entry.bind("<FocusOut>", lambda _e: self._update_search_placeholder())
        self.search_entry.bind("<KeyRelease>", lambda _e: self._update_search_placeholder())
        self.search_entry.bind("<Return>", lambda _event: self.start_search())
        self.search_entry.bind("<Escape>", self._on_search_escape)
        self.search_button = self._button(search_container, "搜索", self.start_search, kind="secondary", small=True, height=30)
        self.search_button.pack(side="left", padx=(5, 0))
        clear_search = self._button(search_container, "清空", self._clear_search, kind="ghost", small=True, height=30, bg=UI_BG)
        clear_search.pack(side="left", padx=(3, 0))

        self.detail_toggle_button = self._button(header_right, "收起详情", lambda: self._set_detail_panel_visible(None), kind="secondary", small=True, height=30)
        self.detail_toggle_button.pack(side="left", padx=(0, 6))
        self.refresh_button = self._button(header_right, "刷新行情", self._refresh_active_page, kind="primary", small=True, height=30, icon="refresh")
        self.refresh_button.pack(side="left")

        title_box = tk.Frame(header_bar, bg=UI_BG)
        title_box.pack(side="left", fill="x", expand=True)
        self.page_title_label = tk.Label(title_box, text="自选行情", font=(FONT_FAMILY, 16, "bold"), fg=UI_TEXT, bg=UI_BG, anchor="w")
        self.page_title_label.pack(side="left", anchor="w")
        self.page_subtitle_var = tk.StringVar(value="实时报价")
        tk.Label(title_box, textvariable=self.page_subtitle_var, font=(FONT_FAMILY, 9), fg=UI_MUTED, bg=UI_BG, anchor="w").pack(side="left", padx=(12, 6), pady=(5, 0), anchor="w")

        content = FlatPanedWindow(workspace, bg=UI_BG, sashwidth=6)
        content.pack(fill="both", expand=True, padx=(12, 12), pady=(0, 10))
        self.content = content

        list_panel = tk.Frame(content, bg=UI_BG, bd=0)
        main_holder = tk.Frame(list_panel, bg=UI_BG)
        main_holder.pack(fill="both", expand=True)
        self.notebook = ttk.Notebook(main_holder, style="Hidden.TNotebook")
        self.news_tab = tk.Frame(self.notebook, bg=UI_BG)
        self.notebook.add(self.news_tab, text="资讯要闻")

        cat_bar = tk.Frame(self.news_tab, bg=UI_BG)
        cat_bar.pack(fill="x", padx=4, pady=(2, 5))
        for category in self.categories:
            chip = tk.Label(cat_bar, text=category, font=(FONT_FAMILY, 9, "bold"), bg=UI_SUBTLE, fg="#B7C5D8", padx=12, pady=4, cursor="hand2")
            chip.pack(side="left", padx=(0, 5))
            chip.bind("<Button-1>", lambda _e, c=category: self._select_news_subtab(c))
            self.cat_chip_widgets[category] = chip

        news_holder = tk.Frame(self.news_tab, bg=UI_BG)
        news_holder.pack(fill="both", expand=True)
        self.news_notebook = ttk.Notebook(news_holder, style="Hidden.TNotebook")
        self.feed_count_labels: dict[str, tk.Label] = {}
        for category in self.categories:
            self._create_category_tab(category)
        self._create_stock_tab()

        self._embed_chromeless(self.notebook, main_holder)
        self._embed_chromeless(self.news_notebook, news_holder)
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)
        self.news_notebook.bind("<<NotebookTabChanged>>", self._on_news_subtab_changed)
        content.add(list_panel, weight=6)

        self.news_filter_var.trace_add("write", self._on_news_filter_changed)

        detail_panel = tk.Frame(content, bg=UI_CARD, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        content.add(detail_panel, weight=4)
        self.detail_panel = detail_panel

        # 文本详情视图（新闻、盘前、选股、板块共用）
        text_view = tk.Frame(detail_panel, bg=UI_CARD)
        text_view.place(x=0, y=0, relwidth=1.0, relheight=1.0)
        self.text_view = text_view

        detail_top = tk.Frame(text_view, bg=UI_CARD)
        detail_top.pack(fill="x", padx=16, pady=(12, 0))
        self.detail_section_label = tk.Label(detail_top, text="内容梗概", font=(FONT_FAMILY, 9, "bold"), fg="#7CC4FF", bg=UI_CARD, anchor="w")
        self.detail_section_label.pack(side="left")
        collapse_btn = self._button(detail_top, "收起", lambda: self._set_detail_panel_visible(False), kind="ghost", small=True)
        collapse_btn.pack(side="right")

        self.detail_title = tk.Label(text_view, text="选择标的或新闻查看详情", font=(FONT_FAMILY, 13, "bold"), fg=UI_TEXT, bg=UI_CARD, justify="left", anchor="w", wraplength=420)
        self.detail_title.pack(fill="x", padx=16, pady=(10, 0))
        wrap_label(self.detail_title, 200)
        self.detail_meta = tk.Label(text_view, text="", font=(FONT_FAMILY, 9), fg=UI_MUTED, bg=UI_CARD, anchor="w", justify="left", wraplength=420)
        self.detail_meta.pack(fill="x", padx=16, pady=(6, 10))
        wrap_label(self.detail_meta, 200)

        detail_actions = tk.Frame(text_view, bg=UI_CARD)
        detail_actions.pack(fill="x", padx=16, pady=(0, 10))
        self.open_button = self._button(detail_actions, "打开原文", self.open_current, kind="primary", small=True)
        self.open_button.configure(state="disabled")
        self.open_button.pack(side="left")
        self.copy_button = self._button(detail_actions, "复制链接", self.copy_current_link, kind="secondary", small=True)
        self.copy_button.configure(state="disabled")
        self.copy_button.pack(side="left", padx=(6, 0))
        title_copy_btn = self._button(detail_actions, "复制标题", self.copy_current_title, kind="ghost", small=True)
        title_copy_btn.pack(side="left", padx=(4, 0))

        tk.Frame(text_view, bg=UI_BORDER, height=1).pack(fill="x", padx=16)

        summary_box = tk.Frame(text_view, bg=UI_CARD)
        summary_box.pack(fill="both", expand=True, padx=16, pady=(10, 6))
        self.summary = tk.Text(
            summary_box, height=8, wrap="word", font=(FONT_FAMILY, 10),
            fg="#D5E0F0", bg=UI_CARD, insertbackground=UI_TEXT,
            relief="flat", bd=0, highlightthickness=0, padx=2, pady=2,
            spacing1=3, spacing3=8, cursor="arrow",
        )
        summary_scroll = ttk.Scrollbar(summary_box, orient="vertical", command=self.summary.yview)
        self.summary.configure(yscrollcommand=summary_scroll.set)
        self.summary.pack(side="left", fill="both", expand=True)
        summary_scroll.pack(side="right", fill="y", padx=(6, 0))
        self.summary.tag_configure("section", font=(FONT_FAMILY, 10, "bold"), foreground=UI_TEXT, spacing1=8)
        self.summary.tag_configure("up", foreground=UI_UP)
        self.summary.tag_configure("down", foreground=UI_DOWN)
        self.summary.insert("1.0", "选择左侧自选股或上方大盘指数，即可在此查看实时盘口、分时走势与日K图。\n\n资讯页选中新闻后可阅读正文摘要。")
        self.summary.configure(state="disabled")

        tk.Label(text_view, text="单击预览  ·  双击打开原文  ·  Ctrl+C 复制链接", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_CARD, anchor="w").pack(fill="x", padx=16, pady=(0, 10))

        # 行情详情视图（自选个股、大盘指数）
        quote_view = tk.Frame(detail_panel, bg=UI_CARD)
        quote_view.place(x=0, y=0, relwidth=1.0, relheight=1.0)
        self.quote_view = quote_view
        self._build_quote_view(quote_view)

        self.notebook.select(self.stock_tab)
        self.stock_subnotebook.select(4)
        self._set_detail_panel_visible(False)
        self._sash_tries = 0
        self.after_idle(self._position_initial_sash)
        self.after(200, self._align_chromeless_notebooks)
        self.after(600, self._align_chromeless_notebooks)
        self._update_search_placeholder()
        self._refresh_nav_styles()



    def _create_category_tab(self, category: str) -> None:
        tab = tk.Frame(self.news_notebook, bg=UI_BG)
        self.category_tabs[category] = tab
        self.news_notebook.add(tab, text=f"{category}  0")

        filter_bar = tk.Frame(tab, bg=UI_BG, padx=6, pady=6)
        filter_bar.pack(fill="x")
        tk.Label(filter_bar, text="本页筛选", font=(FONT_FAMILY, 9), fg=UI_MUTED, bg=UI_BG).pack(side="left")
        entry = tk.Entry(
            filter_bar,
            textvariable=self.news_filter_var,
            width=22,
            font=(FONT_FAMILY, 9),
            fg=UI_TEXT,
            bg=UI_CARD,
            insertbackground=UI_PRIMARY,
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=UI_BORDER,
            highlightcolor=UI_PRIMARY,
        )
        entry.pack(side="left", padx=(8, 2), ipady=4)
        entry.bind("<Escape>", lambda _e: self._clear_news_filter())
        placeholder = tk.Label(entry, text="输入标题或来源关键词…", font=(FONT_FAMILY, 9), fg=UI_MUTED, bg=UI_CARD, bd=0, cursor="xterm")
        placeholder.place(x=8, y=5)
        placeholder.bind("<Button-1>", lambda _e, en=entry: en.focus_set())
        self.filter_placeholders[category] = placeholder
        for seq in ("<FocusIn>", "<FocusOut>", "<KeyRelease>"):
            entry.bind(seq, lambda _e: self._update_filter_placeholders())
        self.news_filter_entries[category] = entry
        clear_filter = tk.Label(filter_bar, text="×", font=(FONT_FAMILY, 12, "bold"), fg=UI_MUTED, bg=UI_BG, cursor="hand2", padx=4)
        clear_filter.pack(side="left")
        clear_filter.bind("<Button-1>", lambda _e: self._clear_news_filter())

        count_label = tk.Label(filter_bar, text="0 条", font=(FONT_FAMILY, 9, "bold"), fg=UI_MUTED, bg=UI_BG)
        count_label.pack(side="right")
        self.feed_count_labels[category] = count_label

        feed_box = tk.Frame(tab, bg=UI_BG)
        feed_box.pack(fill="both", expand=True)
        tree = NewsFeedView(feed_box, category)
        tree.pack(fill="both", expand=True)
        tree.bind("<<TreeviewSelect>>", lambda _event, name=category: self._on_select(name))
        tree.bind("<Double-1>", lambda _event, name=category: self.open_selected(name))
        tree.bind("<Return>", lambda _event, name=category: self.open_selected(name))
        tree.bind("<Button-3>", lambda event, name=category: self._show_news_menu(event, name))
        self.trees[category] = tree


    def _create_stock_tab(self) -> None:
        tab = tk.Frame(self.notebook, bg=UI_CARD)
        self.stock_tab = tab
        self.notebook.add(tab, text="投资看板")

        stock_holder = tk.Frame(tab, bg=UI_CARD)
        stock_holder.pack(fill="both", expand=True)
        self.stock_subnotebook = ttk.Notebook(stock_holder, style="HiddenStock.TNotebook")
        watchlist_tab = tk.Frame(self.stock_subnotebook, bg=UI_CARD)
        board_flow_tab = tk.Frame(self.stock_subnotebook, bg=UI_BG)
        pro_screener_tab = tk.Frame(self.stock_subnotebook, bg=UI_BG)
        multi_chart_tab = tk.Frame(self.stock_subnotebook, bg=UI_BG)
        alerts_tab = tk.Frame(self.stock_subnotebook, bg=UI_BG)
        overview_tab = tk.Frame(self.stock_subnotebook, bg=UI_BG)
        daily_checkup_tab = tk.Frame(self.stock_subnotebook, bg=UI_BG)
        self.stock_subtab_frames = [watchlist_tab, board_flow_tab, pro_screener_tab, multi_chart_tab, alerts_tab, overview_tab, daily_checkup_tab]
        for frame, label in zip(self.stock_subtab_frames, ("自选行情", "板块资金", "智能选股", "多股同列", "预警中心", "策略总览", "每日体检")):
            self.stock_subnotebook.add(frame, text=label)
        self._plan_overview_tab_index = 5
        self._daily_checkup_tab_index = 6
        self._build_plan_overview_tab(overview_tab)
        self._build_daily_checkup_tab(daily_checkup_tab)
        self._embed_chromeless(self.stock_subnotebook, stock_holder)
        self.stock_subnotebook.bind("<<NotebookTabChanged>>", self._on_stock_subtab_changed)

        toolbar_card = tk.Frame(watchlist_tab, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        toolbar_card.pack(fill="x", padx=10, pady=(8, 6))

        controls = tk.Frame(toolbar_card, bg=UI_SUBTLE, padx=10, pady=8)
        controls.pack(fill="x")
        tk.Label(controls, text="添加自选", font=(FONT_FAMILY, 9, "bold"), fg=UI_TEXT, bg=UI_SUBTLE).pack(side="left")
        self.stock_symbol_var = tk.StringVar()
        self.stock_entry = tk.Entry(
            controls, textvariable=self.stock_symbol_var, width=14, font=(FONT_FAMILY, 9),
            fg=UI_TEXT, bg=UI_CARD, insertbackground=UI_PRIMARY, relief="flat", bd=0,
            highlightthickness=1, highlightbackground=UI_BORDER, highlightcolor=UI_PRIMARY,
        )
        self.stock_entry.pack(side="left", padx=(8, 5), ipady=4)
        self.stock_entry.bind("<Return>", lambda _event: self.add_stock())
        self.stock_entry_placeholder = tk.Label(self.stock_entry, text="如 600519", font=(FONT_FAMILY, 9), fg=UI_MUTED, bg=UI_CARD, bd=0, cursor="xterm")
        self.stock_entry_placeholder.place(x=8, y=5)
        self.stock_entry_placeholder.bind("<Button-1>", lambda _e: self.stock_entry.focus_set())
        for seq in ("<FocusIn>", "<FocusOut>", "<KeyRelease>"):
            self.stock_entry.bind(seq, lambda _e: self._update_stock_placeholder())

        self.add_stock_button = self._button(controls, "添加", self.add_stock, kind="primary", small=True, height=28)
        self.add_stock_button.pack(side="left")
        self.delete_stock_button = self._button(controls, "删除", self.delete_selected_stock, kind="danger", small=True, height=28)
        self.delete_stock_button.configure(state="disabled")
        self.delete_stock_button.pack(side="left", padx=(5, 0))
        self.refresh_stock_button = self._button(controls, "刷新行情", self.start_stock_refresh, kind="secondary", small=True, height=28)
        self.refresh_stock_button.pack(side="left", padx=(5, 0))
        self.stock_plan_btn = self._button(controls, "操作策略", self._open_selected_stock_plan, kind="secondary", small=True, height=28)
        self.stock_plan_btn.pack(side="left", padx=(5, 0))

        self.stock_show_technicals_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            controls, text="技术列", variable=self.stock_show_technicals_var, command=self._toggle_stock_technicals,
            indicatoron=False, font=(FONT_FAMILY, 9, "bold"), fg="#C7D3E3", bg=UI_CARD,
            selectcolor="#1E4E86", activebackground=UI_CARD, activeforeground="#7CC4FF",
            relief="flat", bd=0, highlightthickness=1, highlightbackground=UI_BORDER, cursor="hand2", padx=9, pady=4,
        ).pack(side="left", padx=(6, 0))

        tk.Label(controls, text="秒", font=(FONT_FAMILY, 9), fg=UI_MUTED, bg=UI_SUBTLE).pack(side="right", padx=(4, 0))
        self.quote_interval_var = tk.StringVar(value=str(self.quote_refresh_seconds))
        quote_interval = ttk.Combobox(controls, textvariable=self.quote_interval_var, values=(1, 3, 5, 10, 30, 60), state="readonly", width=4, font=(FONT_FAMILY, 9))
        quote_interval.pack(side="right", ipady=2)
        quote_interval.bind("<<ComboboxSelected>>", self._update_quote_interval)
        tk.Label(controls, text="刷新间隔", font=(FONT_FAMILY, 9), fg=UI_MUTED, bg=UI_SUBTLE).pack(side="right", padx=(0, 4))

        status_row = tk.Frame(toolbar_card, bg=UI_SUBTLE, padx=10)
        status_row.pack(fill="x", pady=(0, 7))
        initial_status = self.watchlist_error or f"行情每 {self.quote_refresh_seconds} 秒自动更新；技术指标每 10 分钟更新。"
        self.stock_status_var = tk.StringVar(value=initial_status)
        self.stock_status_label = tk.Label(status_row, textvariable=self.stock_status_var, font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_SUBTLE, anchor="w")
        self.stock_status_label.pack(side="left", fill="x", expand=True, padx=(0, 8))
        tk.Label(status_row, text="A股 600519 · 港 00700 · 美 AAPL", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_SUBTLE).pack(side="right")

        tree_frame = tk.Frame(watchlist_tab, bg="#101722", highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        tree_frame.pack(fill="both", expand=True, padx=10, pady=(2, 10))
        self.stock_core_columns = ("symbol", "name", "price", "change_percent", "change", "turnover_rate", "amount", "volume_ratio", "diag_score", "trade_advice")
        tech_columns = ("open", "high", "low", "previous_close", "pe", "pb", "ma5", "ma10", "ma20", "ma60", "rsi14", "macd_hist")
        columns = self.stock_core_columns + tech_columns
        self.stock_headings = {
            "symbol": "代码", "name": "名称", "price": "最新价", "change_percent": "涨跌幅",
            "change": "涨跌额", "turnover_rate": "换手率", "amount": "成交额", "volume_ratio": "量比", "diag_score": "技术评分", "trade_advice": "操作提示",
            "open": "今开", "high": "最高", "low": "最低", "previous_close": "昨收",
            "pe": "市盈率", "pb": "市净率", "ma5": "MA5", "ma10": "MA10", "ma20": "MA20",
            "ma60": "MA60", "rsi14": "RSI14", "macd_hist": "MACD柱",
        }
        col_widths = {
            "symbol": 72, "name": 132, "price": 76, "change_percent": 80, "change": 74,
            "turnover_rate": 76, "amount": 86, "volume_ratio": 64, "diag_score": 96, "trade_advice": 84, "open": 74, "high": 74,
            "low": 74, "previous_close": 74, "pe": 64, "pb": 64, "ma5": 72, "ma10": 72,
            "ma20": 72, "ma60": 72, "rsi14": 62, "macd_hist": 76,
        }
        self.stock_tree = ttk.Treeview(tree_frame, columns=columns, displaycolumns=self.stock_core_columns, show="headings", selectmode="browse", style="Quote.Treeview")
        for column in columns:
            anchor = "w" if column == "name" else "center" if column in ("symbol", "diag_score", "trade_advice") else "e"
            self.stock_tree.heading(column, text=self.stock_headings[column], anchor=anchor, command=lambda col=column: self._sort_stocks_by(col))
            self.stock_tree.column(column, width=col_widths.get(column, 74), minwidth=54, stretch=False, anchor=anchor)
        vertical_scrollbar = ttk.Scrollbar(tree_frame, orient="vertical", command=self.stock_tree.yview)
        horizontal_scrollbar = ttk.Scrollbar(tree_frame, orient="horizontal", command=self.stock_tree.xview)
        horizontal_scrollbar.grid(row=1, column=0, sticky="ew")
        self.stock_tree.configure(yscrollcommand=vertical_scrollbar.set, xscrollcommand=self._make_xscroll_handler(horizontal_scrollbar))
        self.stock_tree.grid(row=0, column=0, sticky="nsew")
        vertical_scrollbar.grid(row=0, column=1, sticky="ns")
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)
        self.stock_tree.tag_configure("up", foreground=UI_UP)
        self.stock_tree.tag_configure("down", foreground=UI_DOWN)
        self.stock_tree.tag_configure("flat", foreground=UI_TEXT)
        self.stock_tree.bind("<<TreeviewSelect>>", self._on_stock_select)
        self.stock_tree.bind("<Double-1>", self.open_selected_stock)
        self.stock_tree.bind("<Return>", self.open_selected_stock)
        self.stock_tree.bind("<Delete>", lambda _event: self.delete_selected_stock())
        self.stock_tree.bind("<Button-3>", self._show_stock_menu)
        self._build_board_flow_tab(board_flow_tab)
        self._build_pro_screener_tab(pro_screener_tab)
        self._build_multi_chart_tab(multi_chart_tab)
        self._build_alerts_tab(alerts_tab)


    def _create_screening_tab(self, parent: tk.Frame) -> None:
        controls_card = tk.Frame(parent, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        controls_card.pack(fill="x", padx=12, pady=(10, 6))

        controls = tk.Frame(controls_card, bg=UI_SUBTLE, padx=12, pady=9)
        controls.pack(fill="x")
        tk.Label(controls, text="选股方法", font=(FONT_FAMILY, 9, "bold"), fg=UI_TEXT, bg=UI_SUBTLE).pack(side="left")
        self.screening_method_var = tk.StringVar(value="尾盘选股")
        method_box = ttk.Combobox(
            controls,
            textvariable=self.screening_method_var,
            values=tuple(STRATEGIES),
            state="readonly",
            width=12,
            font=(FONT_FAMILY, 9),
        )
        method_box.pack(side="left", padx=(8, 8), ipady=2)
        method_box.bind("<<ComboboxSelected>>", self._on_screening_method_changed)

        self.screening_view_var = tk.StringVar(value="昨日跟踪")
        view_box = ttk.Combobox(
            controls,
            textvariable=self.screening_view_var,
            values=("昨日跟踪", "今日候选", "历史统计"),
            state="readonly",
            width=9,
            font=(FONT_FAMILY, 9),
        )
        view_box.pack(side="left", padx=(0, 8), ipady=2)
        view_box.bind("<<ComboboxSelected>>", self._on_screening_view_changed)

        self.screening_button = self._button(controls, "开始选股", self.start_screening, kind="primary", small=True)
        self.screening_button.pack(side="left", ipady=2)

        self.screening_show_reasons_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            controls,
            text="评分依据",
            variable=self.screening_show_reasons_var,
            command=self._toggle_screening_reasons,
            indicatoron=False,
            font=(FONT_FAMILY, 9, "bold"),
            fg=UI_MUTED,
            bg=UI_CARD,
            selectcolor=UI_PRIMARY_SOFT,
            activebackground=UI_SUBTLE,
            relief="flat",
            bd=0,
            highlightthickness=1, highlightbackground=UI_BORDER,
            cursor="hand2",
            padx=9,
            pady=5,
        ).pack(side="left", padx=(8, 0))
        self._button(controls, "实现细节", self._show_strategy_details, kind="ghost", small=True).pack(side="left", padx=(5, 0))

        status_row = tk.Frame(controls_card, bg=UI_SUBTLE, padx=12)
        status_row.pack(fill="x", pady=(0, 8))
        self.screening_status_var = tk.StringVar(value="每种方法每天首次运行时保存 5 只；当天重复运行不改变名单。")
        status_label = tk.Label(
            status_row,
            textvariable=self.screening_status_var,
            font=(FONT_FAMILY, 9),
            fg=UI_MUTED,
            bg=UI_SUBTLE,
            anchor="w",
            justify="left",
        )
        status_label.pack(fill="x", anchor="w")
        wrap_label(status_label)

        self.screening_description_var = tk.StringVar(
            value=STRATEGIES["尾盘选股"] + " 从今天起每日真实记录，不回补历史；满 20 个交易日后形成统计。"
        )
        desc_label = tk.Label(
            parent,
            textvariable=self.screening_description_var,
            font=(FONT_FAMILY, 9),
            fg=UI_MUTED,
            bg=UI_CARD,
            anchor="w",
            justify="left",
            padx=14,
            pady=2,
        )
        desc_label.pack(fill="x")
        wrap_label(desc_label)

        summary_banner = tk.Frame(parent, bg=UI_PRIMARY_SOFT, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        summary_banner.pack(fill="x", padx=12, pady=(5, 8))
        self.screening_summary_var = tk.StringVar(value="已记录 0/20 个交易日；从今天开始累计，不回补历史")
        tk.Label(
            summary_banner,
            textvariable=self.screening_summary_var,
            font=(FONT_FAMILY, 10, "bold"),
            fg=UI_PRIMARY_DARK,
            bg=UI_PRIMARY_SOFT,
            anchor="w",
            justify="left",
            padx=12,
            pady=8,
        ).pack(fill="x")

        columns = ("rank", "symbol", "name", "baseline", "previous_close", "open", "current", "daily_change", "open_return", "return", "result", "reasons")
        headings = ("排名", "代码", "名称", "基准价", "昨收", "今开", "当前价", "当日涨幅", "开盘收益", "选股收益", "验证", "主要评分依据（可折叠）")
        widths = (42, 68, 90, 66, 64, 64, 68, 78, 78, 78, 54, 260)
        tree_frame = tk.Frame(parent, bg=UI_CARD, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        tree_frame.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        self.screening_tree = ttk.Treeview(tree_frame, columns=columns, show="headings", selectmode="browse", style="News.Treeview")
        self.screening_tree.configure(displaycolumns=tuple(column for column in columns if column != "reasons"))
        for column, heading, width in zip(columns, headings, widths):
            self.screening_tree.heading(column, text=heading)
            self.screening_tree.column(
                column,
                width=width,
                minwidth=42,
                stretch=column in {"name", "reasons"},
                anchor="w" if column in {"name", "reasons"} else "center",
            )
        scrollbar = ttk.Scrollbar(tree_frame, orient="vertical", command=self.screening_tree.yview)
        h_scrollbar = ttk.Scrollbar(tree_frame, orient="horizontal", command=self.screening_tree.xview)
        h_scrollbar.grid(row=1, column=0, sticky="ew")
        self.screening_tree.configure(yscrollcommand=scrollbar.set, xscrollcommand=self._make_xscroll_handler(h_scrollbar))
        self.screening_tree.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)
        self.screening_tree.tag_configure("up", foreground=UI_UP)
        self.screening_tree.tag_configure("down", foreground=UI_DOWN)
        self.screening_tree.tag_configure("flat", foreground=UI_TEXT)
        self.screening_tree.bind("<<TreeviewSelect>>", self._on_screening_select)
        self.screening_tree.bind("<Double-1>", self.open_selected_screening)
        self.screening_tree.bind("<Return>", self.open_selected_screening)


    def _show_strategy_details(self, method: str | None = None) -> None:
        method = method or self.screening_method_var.get()
        existing = getattr(self, "strategy_details_window", None)
        if existing and existing.winfo_exists():
            existing.destroy()
        try:
            with (BASE_DIR / "strategy_details.json").open("r", encoding="utf-8") as file:
                details = json.load(file)
            method_details = details["methods"][method]
        except (OSError, KeyError, json.JSONDecodeError) as exc:
            messagebox.showerror("无法打开实现细节", str(exc), parent=self)
            return

        window = tk.Toplevel(self)
        self.strategy_details_window = window
        window.title(f"{method} · 实现细节")
        window.geometry("840x680")
        window.minsize(680, 480)
        window.configure(bg=UI_BG)
        tk.Label(
            window,
            text=f"{method} · 算法实现细节",
            font=("Microsoft YaHei UI", 16, "bold"),
            fg=UI_TEXT,
            bg=UI_BG,
            anchor="w",
        ).pack(fill="x", padx=20, pady=(16, 2))
        tk.Label(
            window,
            text=f"版本 {details['version']}　更新日期 {details['updated']}　说明对应本地当前实现",
            font=("Microsoft YaHei UI", 9),
            fg=UI_MUTED,
            bg=UI_BG,
            anchor="w",
        ).pack(fill="x", padx=20, pady=(0, 10))

        body = tk.Frame(window, bg=UI_CARD)
        body.pack(fill="both", expand=True, padx=16, pady=(0, 12))
        text = tk.Text(
            body,
            wrap="word",
            font=("Microsoft YaHei UI", 10),
            fg="#D5E0F0",
            bg=UI_CARD,
            relief="flat",
            padx=16,
            pady=14,
            spacing1=3,
            spacing3=8,
        )
        scrollbar = ttk.Scrollbar(body, orient="vertical", command=text.yview)
        text.configure(yscrollcommand=scrollbar.set)
        text.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        text.tag_configure("heading", font=("Microsoft YaHei UI", 11, "bold"), foreground="#7CC4FF")
        text.tag_configure("summary", font=("Microsoft YaHei UI", 10, "bold"), foreground=UI_TEXT)

        text.insert("end", "方法概述\n", "heading")
        text.insert("end", method_details["summary"] + "\n\n", "summary")
        sections = (
            ("candidate_pool", "1. 候选股票池"),
            ("filters", "2. 初筛条件"),
            ("indicators", "3. 指标与公式"),
            ("scoring", "4. 评分规则"),
        )
        for key, title in sections:
            text.insert("end", title + "\n", "heading")
            for entry in method_details[key]:
                text.insert("end", f"• {entry}\n")
            text.insert("end", "\n")
        text.insert("end", "5. 最终排序\n", "heading")
        text.insert("end", method_details["ranking"] + "\n\n")
        text.insert("end", "6. 锁定、次日跟踪与统计\n", "heading")
        for entry in details["common_tracking"]:
            text.insert("end", f"• {entry}\n")
        text.insert("end", "\n7. 对应本地代码\n", "heading")
        text.insert("end", "、".join(method_details["source_files"]) + "\n")
        text.configure(state="disabled")
        tk.Button(
            window,
            text="关闭",
            command=window.destroy,
            font=("Microsoft YaHei UI", 9),
            padx=20,
            pady=6,
        ).pack(pady=(0, 12))

    def _toggle_screening_reasons(self) -> None:
        columns = tuple(self.screening_tree.cget("columns"))
        display = columns if self.screening_show_reasons_var.get() else tuple(column for column in columns if column != "reasons")
        self.screening_tree.configure(displaycolumns=display)

    def _screening_key(self) -> tuple[str, str]:
        return self.screening_method_var.get(), self.screening_view_var.get()

    def _on_screening_view_changed(self, _event: tk.Event | None = None) -> None:
        self.current_screening = None
        self._render_screening()
        self.start_screening()

    def _on_screening_method_changed(self, _event: tk.Event | None = None) -> None:
        method = self.screening_method_var.get()
        self.current_screening = None
        self.next_screening_quote_at = time.monotonic() + 10 if self._screening_key() in self.screening_results else None
        self.screening_description_var.set(STRATEGIES[method] + " 从今天起每日真实记录，不回补历史；满 20 个交易日后形成统计。")
        self._render_screening()

    def start_screening(self) -> None:
        if self.screening_running:
            return
        method, view = self._screening_key()
        self.screening_running = True
        self.screening_button.configure(state="disabled", text="加载中…")
        self.screening_status_var.set("正在读取真实记录并更新行情；今日候选首次运行时会保存 5 只…")
        thread = threading.Thread(target=self._screening_worker, args=(method, view), daemon=True)
        thread.start()

    def _screening_worker(self, method: str, view: str) -> None:
        try:
            results = self.selection_tracker.get_report(
                method,
                self.config_data["request_timeout_seconds"],
                view=view,
                allow_selection=True,
            )
            error = ""
        except Exception as exc:
            results = None
            error = str(exc) or exc.__class__.__name__
        if self.closed:
            return
        try:
            self.after(0, lambda: self._finish_screening(method, view, results, error))
        except tk.TclError:
            pass

    def _finish_screening(self, method: str, view: str, report: TrackingReport | None, error: str) -> None:
        if self.closed:
            return
        self.screening_running = False
        self.screening_button.configure(state="normal", text="开始选股")
        if error or report is None:
            self.screening_status_var.set(f"加载失败：{error or '没有可用结果'}")
            return
        self.screening_results[(method, view)] = report
        self.next_screening_quote_at = time.monotonic() + 10
        lock_status = "真实记录统计" if view == "历史统计" else "已锁定" if report.picks and report.picks[0].locked else "预览，尚未锁定"
        date_status = " · 今日记录，次日 9:25 后补充今开" if view == "昨日跟踪" and report.target_date == date.today().isoformat() else ""
        self.screening_status_var.set(f"{datetime.now().strftime('%H:%M:%S')} 更新 · {view} · {lock_status}{date_status}；当前价每 10 秒刷新。")
        if self._screening_key() == (method, view):
            self._render_screening()

    def _render_screening(self) -> None:
        method, view = self._screening_key()
        report = self.screening_results.get((method, view))
        is_history = view == "历史统计"
        rows = report.daily_stats if report and is_history else report.picks if report else []
        if report:
            progress = "20 日统计已完成" if report.complete else f"已记录 {report.recorded_days}/20 个交易日"
            self.screening_summary_var.set(
                f"{progress}　｜　次日开盘正式胜率 {report.success_rate:.1f}%　"
                f"成功 {report.wins}　失败 {report.losses}　持平 {report.neutral}　"
                f"已结算样本 {report.total_picks}　｜　{report.period_start} 起"
            )
        else:
            self.screening_summary_var.set("已记录 0/20 个交易日；从今天开始累计，不回补历史")
        previous_selection = self.screening_tree.selection()[0] if self.screening_tree.selection() else "0"
        self.screening_tree.delete(*self.screening_tree.get_children())
        for index, item in enumerate(rows):
            if is_history:
                result = item.average_return
                values = (
                    index + 1, item.day, "5只/日", "—", "—", "—", "—", "—",
                    format_percent(item.average_return), "—",
                    f"{item.wins}胜/{item.losses}负", "",
                )
            else:
                quote = item.current_quote
                result = item.return_percent
                values = (
                    index + 1, quote.symbol, quote.name, format_price(item.baseline_price),
                    format_price(quote.previous_close), format_price(item.open_price), format_price(item.current_price),
                    format_percent(quote.change_percent), format_percent(item.open_return), format_percent(result),
                    "成功" if result is not None and result > 0 else "失败" if result is not None and result < 0 else "持平" if result is not None else "暂无",
                    "；".join(item.selected.reasons),
                )
            tag = "up" if result is not None and result > 0 else "down" if result is not None and result < 0 else "flat"
            self.screening_tree.insert("", "end", iid=str(index), values=values, tags=(tag,))
        if rows and self._is_screening_visible():
            selected_index = int(previous_selection) if previous_selection.isdigit() and int(previous_selection) < len(rows) else 0
            self.screening_tree.selection_set(str(selected_index))
            if is_history:
                self._show_daily_stat(rows[selected_index])
            else:
                self._show_screened(rows[selected_index])
        elif not rows and self._is_screening_visible():
            messages = {
                "今日候选": "点击“开始选股”生成今日预览；14:45～14:55 点击可将 5 只股票正式锁定。",
                "昨日跟踪": "暂无可跟踪的已锁定记录。今日尾盘锁定后，明天早盘即可在这里查看。",
                "历史统计": "暂无已结算记录。正式胜率按次日开盘价计算，满 20 个真实记录日后形成统计。",
            }
            self._show_message(view, messages[view])

    def _is_screening_visible(self) -> bool:
        return (
            self.notebook.index("current") == self.notebook.index(self.stock_tab)
            and self.stock_subnotebook.index("current") == 2
        )

    def _on_screening_select(self, _event: tk.Event | None = None) -> None:
        if not self._is_screening_visible():
            return
        selection = self.screening_tree.selection()
        report = self.screening_results.get(self._screening_key())
        rows = report.daily_stats if report and report.view == "历史统计" else report.picks if report else []
        if selection and int(selection[0]) < len(rows):
            if report.view == "历史统计":
                self._show_daily_stat(rows[int(selection[0])])
            else:
                self._show_screened(rows[int(selection[0])])

    def _show_daily_stat(self, item) -> None:
        self.current_item = None
        self.current_stock = None
        self.current_premarket = None
        self.current_screening = None
        self.detail_section_label.configure(text="每日真实记录统计")
        self.detail_title.configure(text=f"{item.day}　平均次日开盘收益 {format_percent(item.average_return)}")
        self.detail_meta.configure(text=f"成功 {item.wins}　失败 {item.losses}　持平 {item.neutral}　已结算 {item.total}/5")
        self._set_summary("正式成绩按锁定价格到次日开盘价计算。未锁定预览、停牌及缺少行情的数据不计入正式胜率。")
        self.open_button.configure(state="disabled")
        self.copy_button.configure(state="disabled")

    def _show_screened(self, item: TrackingPick) -> None:
        self.current_item = None
        self.current_premarket = None
        self.current_stock = item.current_quote
        self.current_screening = item
        method = self.screening_method_var.get()
        selected = item.selected
        quote = item.current_quote
        result_text = "成功" if item.return_percent is not None and item.return_percent > 0 else "失败" if item.return_percent is not None and item.return_percent < 0 else "持平"
        self.detail_section_label.configure(text="每日选股记录与评分依据（不构成投资建议）")
        self.open_button.configure(state="normal", text="查看行情")
        self.copy_button.configure(state="normal")
        self.detail_title.configure(text=f"{quote.name}（{quote.symbol}）　选股收益 {format_percent(item.return_percent)}（{result_text}）")
        lock_text = "已锁定" if item.locked else "预览未锁定"
        self.detail_meta.configure(text=f"{method}　|　选股日 {item.selection_date}　|　{lock_text}　|　综合评分 {selected.score:.0f}")
        reasons = "\n".join(f"{index}. {reason}" for index, reason in enumerate(selected.reasons, 1))
        content = (
            f"选股时记录价格：{format_price(item.baseline_price)}　　昨收：{format_price(quote.previous_close)}\n"
            f"选股时最高/最低：{format_price(selected.quote.high)} / {format_price(selected.quote.low)}　　换手率：{format_percent(selected.quote.turnover_rate, False)}　　量比：{format_price(selected.quote.volume_ratio)}\n"
            f"次日开盘价：{format_price(item.open_price)}　　开盘涨幅：{format_percent(item.open_return)}\n"
            f"当前价：{format_price(item.current_price)}　　当日涨幅：{format_percent(quote.change_percent)}\n"
            f"选股收益：{format_percent(item.return_percent)}　　实时状态：{result_text}\n\n"
            f"当时主要评分依据：\n{reasons}\n\n"
            f"当时换手率：{format_percent(selected.quote.turnover_rate, False)}　　量比：{format_price(selected.quote.volume_ratio)}　　RSI14：{format_price(selected.quote.rsi14)}\n"
            f"MA5：{format_price(selected.quote.ma5)}　　MA10：{format_price(selected.quote.ma10)}　　MA20：{format_price(selected.quote.ma20)}　　MA60：{format_price(selected.quote.ma60)}\n\n"
            "记录从首次使用之日开始，不回补历史。实时红绿只表示当前价相对基准价的状态；正式胜率按已锁定名单的次日开盘价结算。程序需在次日 9:25 后运行一次以保存开盘价；预览不计入统计。"
        )
        self._set_summary(content)

    def open_selected_screening(self, _event: tk.Event | None = None) -> None:
        self._on_screening_select()
        self.open_current()

    def start_screening_quote_refresh(self) -> None:
        key = self._screening_key()
        report = self.screening_results.get(key)
        if self.screening_quote_running or self.screening_running or self.closed or not report:
            return
        self.screening_quote_running = True
        thread = threading.Thread(target=self._screening_quote_worker, args=(key, report), daemon=True)
        thread.start()

    def _screening_quote_worker(self, key: tuple[str, str], report: TrackingReport) -> None:
        method, view = key
        try:
            updated_report = self.selection_tracker.get_report(
                method,
                self.config_data["request_timeout_seconds"],
                view=view,
                allow_selection=False,
            )
            error = ""
        except Exception as exc:
            updated_report = None
            error = str(exc) or exc.__class__.__name__
        if self.closed:
            return
        try:
            self.after(0, lambda: self._finish_screening_quote_refresh(key, report, updated_report, error))
        except tk.TclError:
            pass

    def _finish_screening_quote_refresh(
        self,
        key: tuple[str, str],
        report: TrackingReport,
        updated_report: TrackingReport | None,
        error: str,
    ) -> None:
        if self.closed:
            return
        self.screening_quote_running = False
        self.next_screening_quote_at = time.monotonic() + 10
        if self.screening_results.get(key) is not report:
            return
        if updated_report is None:
            self.screening_status_var.set(f"当前价暂未更新：{error}")
            return
        self.screening_results[key] = updated_report
        if self._screening_key() == key:
            self._render_screening()
            self.screening_status_var.set(f"当前价更新于 {datetime.now().strftime('%H:%M:%S')}；每 10 秒刷新，当天名单不变。")

    def _create_sector_tab(self, parent: tk.Frame) -> None:
        controls_card = tk.Frame(parent, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        controls_card.pack(fill="x", padx=12, pady=(10, 6))

        controls = tk.Frame(controls_card, bg=UI_SUBTLE, padx=12, pady=9)
        controls.pack(fill="x")
        tk.Label(controls, text="行业ETF轮动", font=(FONT_FAMILY, 10, "bold"), fg=UI_TEXT, bg=UI_SUBTLE).pack(side="left")
        self.sector_view_var = tk.StringVar(value="昨日ETF")
        view_box = ttk.Combobox(
            controls,
            textvariable=self.sector_view_var,
            values=tuple(SECTOR_VIEWS),
            state="readonly",
            width=10,
            font=(FONT_FAMILY, 9),
        )
        view_box.pack(side="left", padx=8, ipady=2)
        view_box.bind("<<ComboboxSelected>>", self._on_sector_view_changed)

        self.sector_button = self._button(controls, "计算板块", self.start_sector, kind="primary", small=True)
        self.sector_button.pack(side="left", ipady=2)

        self.sector_show_reasons_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            controls,
            text="评分依据",
            variable=self.sector_show_reasons_var,
            command=self._toggle_sector_reasons,
            indicatoron=False,
            font=(FONT_FAMILY, 9, "bold"),
            fg=UI_MUTED,
            bg=UI_CARD,
            selectcolor=UI_PRIMARY_SOFT,
            activebackground=UI_SUBTLE,
            relief="flat",
            bd=0,
            highlightthickness=1, highlightbackground=UI_BORDER,
            cursor="hand2",
            padx=9,
            pady=5,
        ).pack(side="left", padx=(8, 0))
        self._button(controls, "实现细节", lambda: self._show_strategy_details("板块轮动"), kind="ghost", small=True).pack(side="left", padx=(5, 0))

        status_row = tk.Frame(controls_card, bg=UI_SUBTLE, padx=12)
        status_row.pack(fill="x", pady=(0, 8))
        self.sector_status_var = tk.StringVar(value="以9个行业ETF计算轮动强度，记录5个；真实成绩按ETF次日开盘价结算。")
        status_label = tk.Label(
            status_row,
            textvariable=self.sector_status_var,
            font=(FONT_FAMILY, 9),
            fg=UI_MUTED,
            bg=UI_SUBTLE,
            anchor="w",
            justify="left",
        )
        status_label.pack(fill="x")
        wrap_label(status_label)

        note_label = tk.Label(
            parent,
            text="轮动强度 = 当日30% + 5日25% + 20日15% + 成交量10% + 日内位置10% + 近3日持续性10%（各项按横截面百分位）。",
            font=(FONT_FAMILY, 9),
            fg=UI_MUTED,
            bg=UI_CARD,
            anchor="w",
            justify="left",
            padx=14,
            pady=2,
        )
        note_label.pack(fill="x")
        wrap_label(note_label)

        summary_banner = tk.Frame(parent, bg=UI_PRIMARY_SOFT, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        summary_banner.pack(fill="x", padx=12, pady=(5, 8))
        self.sector_summary_var = tk.StringVar(value="板块真实记录 0/20；不回补历史")
        tk.Label(
            summary_banner,
            textvariable=self.sector_summary_var,
            font=(FONT_FAMILY, 10, "bold"),
            fg=UI_PRIMARY_DARK,
            bg=UI_PRIMARY_SOFT,
            anchor="w",
            justify="left",
            padx=12,
            pady=8,
        ).pack(fill="x")

        columns = ("rank", "symbol", "name", "baseline", "previous_close", "open", "current", "daily_change", "open_return", "return", "result", "reasons")
        headings = ("排名", "ETF代码", "ETF名称", "基准价", "昨收", "今开", "当前价", "当日涨幅", "开盘收益", "轮动收益", "验证", "板块与评分依据（可折叠）")
        widths = (42, 72, 106, 66, 64, 64, 68, 78, 78, 78, 54, 260)
        tree_frame = tk.Frame(parent, bg=UI_CARD, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        tree_frame.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        self.sector_tree = ttk.Treeview(tree_frame, columns=columns, show="headings", selectmode="browse", style="News.Treeview")
        self.sector_tree.configure(displaycolumns=tuple(column for column in columns if column != "reasons"))
        for column, heading, width in zip(columns, headings, widths):
            self.sector_tree.heading(column, text=heading)
            self.sector_tree.column(column, width=width, minwidth=42, stretch=column in {"name", "reasons"}, anchor="w" if column in {"name", "reasons"} else "center")
        scrollbar = ttk.Scrollbar(tree_frame, orient="vertical", command=self.sector_tree.yview)
        h_scrollbar = ttk.Scrollbar(tree_frame, orient="horizontal", command=self.sector_tree.xview)
        h_scrollbar.grid(row=1, column=0, sticky="ew")
        self.sector_tree.configure(yscrollcommand=scrollbar.set, xscrollcommand=self._make_xscroll_handler(h_scrollbar))
        self.sector_tree.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)
        self.sector_tree.tag_configure("up", foreground=UI_UP)
        self.sector_tree.tag_configure("down", foreground=UI_DOWN)
        self.sector_tree.tag_configure("flat", foreground=UI_TEXT)
        self.sector_tree.bind("<<TreeviewSelect>>", self._on_sector_select)
        self.sector_tree.bind("<Double-1>", self.open_selected_sector)
        self.sector_tree.bind("<Return>", self.open_selected_sector)


    def _toggle_sector_reasons(self) -> None:
        columns = tuple(self.sector_tree.cget("columns"))
        self.sector_tree.configure(
            displaycolumns=columns if self.sector_show_reasons_var.get() else tuple(column for column in columns if column != "reasons")
        )

    def _on_sector_view_changed(self, _event: tk.Event | None = None) -> None:
        self.current_sector_pick = None
        self._render_sector()
        self.start_sector()

    def start_sector(self) -> None:
        if self.sector_running:
            return
        view = SECTOR_VIEWS[self.sector_view_var.get()]
        self.sector_running = True
        self.sector_button.configure(state="disabled", text="计算中…")
        self.sector_status_var.set("正在读取真实板块记录并更新行业 ETF 行情…")
        thread = threading.Thread(target=self._sector_worker, args=(view,), daemon=True)
        thread.start()

    def _sector_worker(self, view: str) -> None:
        try:
            report = self.selection_tracker.get_report(
                "板块轮动", self.config_data["request_timeout_seconds"], view=view, allow_selection=True
            )
            error = ""
        except Exception as exc:
            report = None
            error = str(exc) or exc.__class__.__name__
        if self.closed:
            return
        try:
            self.after(0, lambda: self._finish_sector(view, report, error))
        except tk.TclError:
            pass

    def _finish_sector(self, view: str, report: TrackingReport | None, error: str) -> None:
        if self.closed:
            return
        self.sector_running = False
        self.sector_button.configure(state="normal", text="计算板块")
        if error or report is None:
            self.sector_status_var.set(f"板块加载失败：{error or '没有可用结果'}")
            return
        self.sector_results[view] = report
        self.next_sector_quote_at = time.monotonic() + 10
        self.sector_status_var.set(f"{datetime.now().strftime('%H:%M:%S')} 更新 · {view} · 当前价每10秒刷新")
        if SECTOR_VIEWS[self.sector_view_var.get()] == view:
            self._render_sector()

    def _render_sector(self) -> None:
        view = SECTOR_VIEWS[self.sector_view_var.get()]
        report = self.sector_results.get(view)
        is_history = view == "历史统计"
        rows = report.daily_stats if report and is_history else report.picks if report else []
        if report:
            progress = "20日统计已完成" if report.complete else f"真实记录 {report.recorded_days}/20"
            self.sector_summary_var.set(
                f"{progress}　｜　ETF次日开盘胜率 {report.success_rate:.1f}%　"
                f"成功 {report.wins}　失败 {report.losses}　持平 {report.neutral}　样本 {report.total_picks}"
            )
        else:
            self.sector_summary_var.set("板块真实记录 0/20；不回补历史")
        self.sector_tree.delete(*self.sector_tree.get_children())
        for index, item in enumerate(rows):
            if is_history:
                result = item.average_return
                values = (index + 1, item.day, "5只/日", "—", "—", "—", "—", "—", format_percent(item.average_return), "—", f"{item.wins}胜/{item.losses}负", "")
            else:
                quote = item.current_quote
                result = item.return_percent
                values = (
                    index + 1, quote.symbol, quote.name, format_price(item.baseline_price),
                    format_price(quote.previous_close), format_price(item.open_price), format_price(item.current_price),
                    format_percent(quote.change_percent), format_percent(item.open_return), format_percent(result),
                    "成功" if result is not None and result > 0 else "失败" if result is not None and result < 0 else "持平" if result is not None else "暂无",
                    "；".join(item.selected.reasons),
                )
            tag = "up" if result is not None and result > 0 else "down" if result is not None and result < 0 else "flat"
            self.sector_tree.insert("", "end", iid=str(index), values=values, tags=(tag,))
        if rows and self._is_sector_visible():
            self.sector_tree.selection_set("0")
            if is_history:
                self._show_daily_stat(rows[0])
            else:
                self._show_sector_pick(rows[0])
        elif not rows and self._is_sector_visible():
            self._show_message("板块轮动", "选择“今日板块”并点击“计算板块”；次日通过“昨日ETF”跟踪真实收益。")

    def _is_sector_visible(self) -> bool:
        return (
            self.notebook.index("current") == self.notebook.index(self.stock_tab)
            and self.stock_subnotebook.index("current") == 3
        )

    def _on_sector_select(self, _event: tk.Event | None = None) -> None:
        if not self._is_sector_visible():
            return
        report = self.sector_results.get(SECTOR_VIEWS[self.sector_view_var.get()])
        selection = self.sector_tree.selection()
        rows = report.daily_stats if report and report.view == "历史统计" else report.picks if report else []
        if selection and int(selection[0]) < len(rows):
            if report.view == "历史统计":
                self._show_daily_stat(rows[int(selection[0])])
            else:
                self._show_sector_pick(rows[int(selection[0])])

    def _show_sector_pick(self, item: TrackingPick) -> None:
        self.current_item = None
        self.current_premarket = None
        self.current_stock = item.current_quote
        self.current_sector_pick = item
        quote = item.current_quote
        self.detail_section_label.configure(text="行业ETF轮动记录与评分依据")
        self.open_button.configure(state="normal", text="查看ETF行情")
        self.copy_button.configure(state="normal")
        self.detail_title.configure(text=f"{quote.name}（{quote.symbol}）　选股收益 {format_percent(item.return_percent)}")
        self.detail_meta.configure(text=f"板块轮动　|　记录日 {item.selection_date}　|　轮动评分 {item.selected.score:.0f}")
        reasons = "\n".join(f"{index}. {reason}" for index, reason in enumerate(item.selected.reasons, 1))
        self._set_summary(
            f"基准价：{format_price(item.baseline_price)}　昨收：{format_price(quote.previous_close)}\n"
            f"今开：{format_price(item.open_price)}　开盘涨幅：{format_percent(item.open_return)}\n"
            f"当前价：{format_price(item.current_price)}　当日涨幅：{format_percent(quote.change_percent)}　选股收益：{format_percent(item.return_percent)}\n\n"
            f"评分依据：\n{reasons}\n\n"
            "行业ETF同时作为板块代理和收益标的，不代表官方行业指数。实时红绿不修改已保存的次日开盘成绩。"
        )

    def open_selected_sector(self, _event: tk.Event | None = None) -> None:
        self._on_sector_select()
        self.open_current()

    def start_sector_quote_refresh(self) -> None:
        view = SECTOR_VIEWS[self.sector_view_var.get()]
        report = self.sector_results.get(view)
        if self.sector_quote_running or self.sector_running or self.closed or not report:
            return
        self.sector_quote_running = True
        thread = threading.Thread(target=self._sector_quote_worker, args=(view, report), daemon=True)
        thread.start()

    def _sector_quote_worker(self, view: str, report: TrackingReport) -> None:
        try:
            updated = self.selection_tracker.get_report(
                "板块轮动", self.config_data["request_timeout_seconds"], view=view, allow_selection=False
            )
            error = ""
        except Exception as exc:
            updated = None
            error = str(exc) or exc.__class__.__name__
        if self.closed:
            return
        try:
            self.after(0, lambda: self._finish_sector_quote_refresh(view, report, updated, error))
        except tk.TclError:
            pass

    def _finish_sector_quote_refresh(self, view: str, report: TrackingReport, updated: TrackingReport | None, error: str) -> None:
        if self.closed:
            return
        self.sector_quote_running = False
        self.next_sector_quote_at = time.monotonic() + 10
        if self.sector_results.get(view) is not report:
            return
        if updated is None:
            self.sector_status_var.set(f"ETF当前价暂未更新：{error}")
            return
        self.sector_results[view] = updated
        if SECTOR_VIEWS[self.sector_view_var.get()] == view:
            self._render_sector()

    def _create_premarket_tab(self, parent: tk.Frame) -> None:
        controls_card = tk.Frame(parent, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        controls_card.pack(fill="x", padx=12, pady=(10, 6))
        controls = tk.Frame(controls_card, bg=UI_SUBTLE, padx=12, pady=8)
        controls.pack(fill="x")
        self.refresh_premarket_button = self._button(controls, "刷新盘前数据", self.start_premarket_refresh, kind="primary", small=True)
        self.refresh_premarket_button.pack(side="left")
        tk.Label(
            controls,
            text="每 60 秒自动更新 · Yahoo 美股分钟行情 · 可能有延迟",
            font=(FONT_FAMILY, 9),
            fg=UI_MUTED,
            bg=UI_SUBTLE,
        ).pack(side="left", padx=(12, 0))
        self.premarket_status_var = tk.StringVar(value="正在准备美股盘前行情…")
        tk.Label(
            controls,
            textvariable=self.premarket_status_var,
            font=(FONT_FAMILY, 9, "bold"),
            fg=UI_PRIMARY_DARK,
            bg=UI_SUBTLE,
        ).pack(side="right")

        note_label = tk.Label(
            parent,
            text="板块以美国行业 ETF 为代理；CPO/光通信为 COHR、LITE、FN、AAOI 等权组合，并非官方板块指数。单击任意行可在右侧查看详情。",
            font=(FONT_FAMILY, 9),
            fg=UI_MUTED,
            bg=UI_CARD,
            anchor="w",
            justify="left",
            padx=14,
            pady=3,
        )
        note_label.pack(fill="x")
        wrap_label(note_label)

        paned = FlatPanedWindow(parent, bg=UI_CARD, sashwidth=12)
        paned.pack(fill="both", expand=True, padx=12, pady=(4, 10))
        sector_panel = tk.Frame(paned, bg=UI_CARD, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        company_panel = tk.Frame(paned, bg=UI_CARD, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        self.premarket_sector_tree = self._create_premarket_table(sector_panel, "主要板块 ETF", "sector")
        self.premarket_company_tree = self._create_premarket_table(company_panel, "热门公司 Top 20（按活跃度）", "company")
        paned.add(sector_panel, weight=2)
        paned.add(company_panel, weight=3)


    def _create_premarket_table(self, parent: tk.Frame, title: str, kind: str) -> ttk.Treeview:
        header = tk.Frame(parent, bg=UI_CARD, padx=12, pady=8)
        header.pack(fill="x")
        tk.Label(header, text=title, font=(FONT_FAMILY, 10, "bold"), fg=UI_TEXT, bg=UI_CARD).pack(side="left")
        tk.Label(header, text="红涨绿跌", font=(FONT_FAMILY, 9), fg=UI_MUTED, bg=UI_CARD).pack(side="right")
        tk.Frame(parent, bg=UI_BORDER, height=1).pack(fill="x")

        tree_box = tk.Frame(parent, bg=UI_CARD)
        tree_box.pack(fill="both", expand=True)
        columns = ("name", "change_percent")
        headings = ("名称" if kind == "sector" else "公司名称", "涨跌幅")
        tree = ttk.Treeview(tree_box, columns=columns, show="headings", selectmode="browse", style="Compact.Treeview")
        widths = (230, 95)
        for column, heading, width in zip(columns, headings, widths):
            tree.heading(column, text=heading)
            tree.column(column, width=width, minwidth=90, stretch=column == "name", anchor="w" if column == "name" else "center")
        scrollbar = ttk.Scrollbar(tree_box, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        tree.tag_configure("up", foreground=UI_UP)
        tree.tag_configure("down", foreground=UI_DOWN)
        tree.tag_configure("flat", foreground=UI_TEXT)
        tree.bind("<<TreeviewSelect>>", lambda _event, group=kind: self._on_premarket_select(group))
        tree.bind("<Double-1>", lambda _event, group=kind: self.open_selected_premarket(group))
        tree.bind("<Return>", lambda _event, group=kind: self.open_selected_premarket(group))
        return tree


    def start_premarket_refresh(self) -> None:
        if self.premarket_refreshing or self.closed:
            return
        self.premarket_refreshing = True
        self.refresh_premarket_button.configure(state="disabled", text="刷新中…")
        self.premarket_status_var.set("正在获取美股板块及公司行情…")
        thread = threading.Thread(target=self._premarket_worker, daemon=True)
        thread.start()

    def _premarket_worker(self) -> None:
        try:
            sectors, companies, errors = fetch_board(self.config_data["request_timeout_seconds"])
        except Exception as exc:
            sectors, companies = [], []
            errors = {"全部": str(exc)}
        if self.closed:
            return
        try:
            self.after(0, lambda: self._finish_premarket_refresh(sectors, companies, errors))
        except tk.TclError:
            pass

    def _finish_premarket_refresh(
        self,
        sectors: list[PremarketQuote],
        companies: list[PremarketQuote],
        errors: dict[str, str],
    ) -> None:
        if self.closed:
            return
        self.premarket_refreshing = False
        self.refresh_premarket_button.configure(state="normal", text="刷新盘前数据")
        if sectors:
            self.premarket_sectors = sectors
        if companies:
            self.premarket_companies = companies
        self.next_premarket_refresh_at = time.monotonic() + 60
        self._render_premarket()
        sessions = {quote.session_label for quote in companies if quote.session != "error"}
        session_text = "、".join(sorted(sessions)) or "暂无数据"
        status = f"{datetime.now().strftime('%H:%M:%S')} 更新 · 时段：{session_text}"
        if errors:
            status += f" · {len(errors)} 项未更新"
        self.premarket_status_var.set(status)

    def _render_premarket(self) -> None:
        for group, tree, rows in (
            ("sector", self.premarket_sector_tree, self.premarket_sectors),
            ("company", self.premarket_company_tree, self.premarket_companies),
        ):
            selected = tree.selection()
            selected_symbol = rows[int(selected[0])].symbol if selected and int(selected[0]) < len(rows) else ""
            tree.delete(*tree.get_children())
            selected_iid = ""
            for index, quote_data in enumerate(rows):
                if quote_data.change_percent is not None and quote_data.change_percent > 0:
                    tag = "up"
                elif quote_data.change_percent is not None and quote_data.change_percent < 0:
                    tag = "down"
                else:
                    tag = "flat"
                tree.insert(
                    "",
                    "end",
                    iid=str(index),
                    values=(quote_data.name, format_percent(quote_data.change_percent)),
                    tags=(tag,),
                )
                if quote_data.symbol == selected_symbol:
                    selected_iid = str(index)
            if selected_iid:
                tree.selection_set(selected_iid)
        if self._is_premarket_visible() and self.premarket_companies and not self.premarket_company_tree.selection():
            self.premarket_company_tree.selection_set("0")
            self.premarket_company_tree.focus("0")
            self._show_premarket(self.premarket_companies[0])


    def _on_premarket_select(self, group: str) -> None:
        if not self._is_premarket_visible():
            return
        tree = self.premarket_sector_tree if group == "sector" else self.premarket_company_tree
        rows = self.premarket_sectors if group == "sector" else self.premarket_companies
        selection = tree.selection()
        if selection and int(selection[0]) < len(rows):
            self._show_premarket(rows[int(selection[0])])

    def _show_premarket(self, quote_data: PremarketQuote) -> None:
        self.current_item = None
        self.current_stock = None
        self.current_premarket = quote_data
        self.detail_section_label.configure(text="美股扩展时段行情")
        self.detail_title.configure(text=f"{quote_data.name}（{quote_data.symbol}）")
        updated = quote_data.updated.astimezone().strftime("%Y-%m-%d %H:%M:%S") if quote_data.updated else "时间未知"
        self.detail_meta.configure(text=f"美股{quote_data.session_label}　|　行情时间：{updated}")
        if quote_data.components:
            content = (
                f"当前等权涨跌幅：{format_percent(quote_data.change_percent)}\n"
                f"成分：{quote_data.components}\n\n"
                "该数值为成分股涨跌幅的算术平均，用于观察 CPO/光通信方向，不是官方指数，也不代表可交易产品价格。"
            )
        else:
            content = (
                f"当前时段：{quote_data.session_label}\n"
                f"最新价：{format_price(quote_data.price)} USD　　涨跌额：{format_price(quote_data.change)}　　涨跌幅：{format_percent(quote_data.change_percent)}\n"
                f"最近正式交易时段价格：{format_price(quote_data.regular_price)} USD\n\n"
                "盘前、盘后和休市状态由数据源交易时段判断；非盘前时段不会标记为盘前。行情可能延迟，仅供参考。"
            )
        self._set_summary(content)
        can_open = bool(quote_data.page_url)
        self.open_button.configure(state="normal" if can_open else "disabled", text="查看行情")
        self.copy_button.configure(state="normal" if can_open else "disabled")

    def open_selected_premarket(self, group: str) -> None:
        self._on_premarket_select(group)
        self.open_current()

    def _is_premarket_visible(self) -> bool:
        return (
            self.notebook.index("current") == self.notebook.index(self.stock_tab)
            and self.stock_subnotebook.index("current") == 1
        )

    def _on_stock_subtab_changed(self, _event: tk.Event | None = None) -> None:
        self._refresh_nav_styles()
        try:
            if self.notebook.index("current") != self.notebook.index(self.stock_tab):
                return
            idx = self.stock_subnotebook.index("current")
        except (tk.TclError, IndexError):
            return

        # 多股同列 / 策略总览采用全宽模式（隐藏右侧详情栏），离开时自动恢复
        if idx in (3, getattr(self, "_plan_overview_tab_index", 5), getattr(self, "_daily_checkup_tab_index", 6)):
            if not self._multi_hid_detail:
                self._multi_saved_detail = self.detail_visible
                self._set_detail_panel_visible(False)
                self._multi_hid_detail = True
        else:
            if self._multi_hid_detail:
                self._multi_hid_detail = False
                self._set_detail_panel_visible(self._multi_saved_detail)
            self._set_detail_panel_visible(self.detail_visible)

        if idx == 0:
            self._on_stock_select()
            if not self.stock_tree.selection():
                self._show_message("暂无自选股票", "在上方输入股票代码并点击“添加”，可同时添加多只股票。")
        elif idx == 1:
            if self.detail_visible and getattr(self, "_detail_mode", "") != "quote":
                self._show_message("板块与资金", "顶部查看全市场涨跌家数与主力净流入；左侧切换行业/概念板块或主力资金榜。单击任意股票，在右侧查看五档盘口与分时/K线。")
            if not self.boards_data and not self._board_loading and self._board_mode != "fund":
                self.start_board_flow_refresh()
            elif self._board_mode == "fund" and not self.board_fund_list:
                self.start_board_flow_refresh()
        elif idx == 2:
            if getattr(self, "pro_screener_mode", "stock") == "etf":
                if not self._etf_board_loading:
                    self._ensure_etf_boards_loaded(force=False)
            else:
                if self._display_unseen_patrol_if_any():
                    return
                if self.detail_visible and getattr(self, "_detail_mode", "") != "quote" and not self.screener_rows:
                    self._show_message("智能选股", "选择策略与股票池后点击“开始选股”。首次进入本页会自动扫描一次；结果出来后单击任意行即可在右侧查看它的K线。")
                if not self.screener_rows and not self.screener_running and not self._screener_auto_ran:
                    self._screener_auto_ran = True
                    self.start_pro_screen()
        elif idx == 3:
            self.refresh_multi_cards_layout()
            self.start_multi_refresh(force=False)
        elif idx == 4:
            self._render_alerts_table()
            self._update_alert_form_watchlist_choices()
            try:
                self._cs_tick(force=False)
            except Exception:
                pass
        elif idx == getattr(self, "_plan_overview_tab_index", 5):
            self._render_plan_overview()
            self._update_alert_badge()
            self._check_alerts_now()
        elif idx == getattr(self, "_daily_checkup_tab_index", 6):
            self._render_daily_checkup()
            self._schedule_watch_diag_batch(max_age=90, delay_ms=120)


    def enter_mini_mode(self) -> None:
        if not self.stocks:
            self.stock_status_var.set("请先添加自选股票，再进入摸鱼模式。")
            return
        if self.mini_window and self.mini_window.winfo_exists():
            self.mini_window.lift()
            return

        window = tk.Toplevel(self)
        self.mini_window = window
        window.title("迷你行情")
        window.overrideredirect(True)
        window.attributes("-topmost", True)
        window.attributes("-alpha", 0.88)
        # 背景使用色键透明：该颜色像素完全透出后面窗口，文字保持实色，仅列表区透明，
        # 标题栏与透明度条保持深色以保证可点击（色键像素在 Windows 上同时会穿透鼠标）。
        window.attributes("-transparentcolor", MINI_KEY_COLOR)
        window.configure(bg=MINI_KEY_COLOR, bd=1, highlightthickness=1, highlightbackground="#475569")
        window.protocol("WM_DELETE_WINDOW", self.exit_mini_mode)
        window.bind("<Escape>", lambda _event: self.exit_mini_mode())

        header = tk.Frame(window, bg="#111827", height=28)
        header.pack(fill="x")
        self.mini_header = header
        title = tk.Label(
            header,
            text="股票 / 当日涨幅",
            font=("Microsoft YaHei UI", 8, "bold"),
            fg="#cbd5e1",
            bg="#111827",
        )
        title.pack(side="left", padx=8, pady=5)
        self.mini_title_label = title
        self.mini_hidden = False
        self.mini_hide_button = tk.Button(
            header,
            text="隐藏",
            command=self._toggle_mini_hide,
            font=("Microsoft YaHei UI", 8, "bold"),
            fg="#cbd5e1",
            bg="#111827",
            activebackground="#1f2937",
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            padx=4,
            pady=0,
        )
        self.mini_hide_button.pack(side="left", padx=(2, 0), pady=3)
        self.mini_index_label = tk.Label(
            header,
            text="—",
            font=("Microsoft YaHei UI", 8, "bold"),
            fg="#94a3b8",
            bg="#111827",
        )
        self.mini_index_label.pack(side="left", padx=(6, 0), pady=5)
        # 先 pack 右上角 X 关闭按钮（side=right 占据最右端），还原按钮随后排在它左侧；
        # X 在隐藏/展开两种状态下均保持显示，点击直接退出整个软件；还原仅退出小窗回到主窗口。
        self.mini_close_button = tk.Button(
            header,
            text="✕",
            command=self.on_close,
            font=("Segoe UI", 10, "bold"),
            fg="#cbd5e1",
            bg="#111827",
            activebackground="#E81123",
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            width=3,
            padx=0,
            pady=0,
        )
        self.mini_close_button.pack(side="right", padx=(0, 1), pady=0)
        self.mini_close_button.bind(
            "<Enter>",
            lambda _e: self.mini_close_button.configure(bg="#E81123", fg="#ffffff")
            if self.mini_close_button is not None and self.mini_close_button.winfo_exists()
            else None,
        )
        self.mini_close_button.bind(
            "<Leave>",
            lambda _e: self.mini_close_button.configure(bg="#111827", fg="#cbd5e1")
            if self.mini_close_button is not None and self.mini_close_button.winfo_exists()
            else None,
        )
        self.mini_restore_button = tk.Button(
            header,
            text="还原",
            command=self.exit_mini_mode,
            font=("Microsoft YaHei UI", 8),
            fg="#cbd5e1",
            bg="#1f2937",
            activebackground="#374151",
            relief="flat",
            cursor="hand2",
            padx=7,
            pady=1,
        )
        self.mini_restore_button.pack(side="right", padx=(2, 4), pady=3)
        for widget in (header, title):
            widget.bind("<ButtonPress-1>", self._start_mini_drag)
            widget.bind("<B1-Motion>", self._drag_mini_window)
            widget.bind("<ButtonRelease-1>", self._snap_mini_window)

        style = ttk.Style(window)
        style.configure(
            "Mini.Treeview",
            font=("Microsoft YaHei UI", 9),
            rowheight=24,
            background=MINI_KEY_COLOR,
            fieldbackground=MINI_KEY_COLOR,
            foreground="#e5e7eb",
            borderwidth=0,
        )
        style.map("Mini.Treeview", background=[("selected", "#1f2937")])
        rows = min(max(len(self.stocks), 1), 10)
        tree = ttk.Treeview(
            window,
            columns=("name", "change"),
            show="",
            height=rows,
            selectmode="browse",
            style="Mini.Treeview",
        )
        tree.column("name", width=215, minwidth=100, stretch=True, anchor="w")
        tree.column("change", width=95, minwidth=70, stretch=True, anchor="e")
        tree.tag_configure("up", foreground="#f87171")
        tree.tag_configure("down", foreground="#4ade80")
        tree.tag_configure("flat", foreground="#cbd5e1")
        tree.pack(fill="both", expand=True, padx=(5, 0))
        tree.bind("<<TreeviewSelect>>", self._on_mini_select)
        self.mini_tree = tree

        opacity_bar = tk.Frame(window, bg="#111827")
        opacity_bar.pack(fill="x", padx=7, pady=4)
        self.mini_opacity_bar = opacity_bar
        tk.Label(
            opacity_bar,
            text="透明度",
            font=("Microsoft YaHei UI", 8),
            fg="#94a3b8",
            bg="#111827",
        ).pack(side="left")
        self.mini_opacity_label = tk.Label(
            opacity_bar,
            text="88%",
            font=("Microsoft YaHei UI", 8),
            fg="#94a3b8",
            bg="#111827",
            width=4,
        )
        self.mini_opacity_label.pack(side="right")
        self.mini_opacity_var = tk.DoubleVar(value=88)
        opacity = tk.Scale(
            opacity_bar,
            from_=35,
            to=100,
            orient="horizontal",
            variable=self.mini_opacity_var,
            command=self._set_mini_opacity,
            bg="#111827",
            fg="#94a3b8",
            troughcolor="#1f2937",
            activebackground="#374151",
            highlightthickness=0,
            bd=0,
            relief="flat",
            showvalue=0,
            width=8,
            sliderlength=12,
            resolution=1,
        )
        opacity.pack(side="left", fill="x", expand=True, padx=6)
        self.mini_vopacity = tk.Scale(
            window,
            from_=35,
            to=100,
            orient="vertical",
            variable=self.mini_opacity_var,
            command=self._set_mini_opacity,
            bg="#111827",
            fg="#94a3b8",
            troughcolor="#1f2937",
            activebackground="#374151",
            highlightthickness=0,
            bd=0,
            relief="flat",
            showvalue=0,
            width=6,
            sliderlength=8,
            resolution=1,
        )

# 策略状态紧凑条（有绑定策略的股票时才显示；摸鱼“隐藏”模式下自动收起）
        plan_bar = tk.Frame(window, bg="#111827", highlightthickness=1, highlightbackground="#263248")
        self.mini_plan_bar = plan_bar
        height = 32 + rows * 24 + 30
        self._mini_plain_base_height = height
        self._mini_plan_focus_sid = None
        self.mini_plan_left_var = tk.StringVar(value="")
        self.mini_plan_right_var = tk.StringVar(value="")
        self.mini_plan_left_lbl = tk.Label(
            plan_bar, textvariable=self.mini_plan_left_var,
            font=("Microsoft YaHei UI", 8, "bold"), fg="#7CC4FF", bg="#111827", anchor="w",
        )
        self.mini_plan_left_lbl.pack(side="left", padx=(7, 2), pady=3)
        self.mini_plan_right_lbl = tk.Label(
            plan_bar, textvariable=self.mini_plan_right_var,
            font=("Microsoft YaHei UI", 8), fg="#94a3b8", bg="#111827", anchor="e",
        )
        self.mini_plan_right_lbl.pack(side="right", padx=(2, 7), pady=3)
        for w in (plan_bar, self.mini_plan_left_lbl, self.mini_plan_right_lbl):
            w.bind("<Button-1>", self._on_mini_plan_bar_click)
            w.bind("<Double-1>", self._on_mini_plan_bar_dblclick)
        self.mini_base_height = height
        self.mini_hidden_height = 32 + rows * 24 + 4
        x = 16
        y = max(8, window.winfo_screenheight() - height - 56)
        window.geometry(f"360x{height}+{x}+{y}")
        self._update_mini_quotes()
        self._sync_mini_plan_bar()
        self.withdraw()
        window.lift()

    def exit_mini_mode(self) -> None:
        if self.mini_window and self.mini_window.winfo_exists():
            self.mini_window.destroy()
        self.mini_window = None
        self.mini_tree = None
        self.mini_opacity_bar = None
        self.mini_plan_bar = None
        self.mini_opacity_var = None
        self.mini_vopacity = None
        self.mini_header = None
        self.mini_index_label = None
        self.mini_title_label = None
        self.mini_hide_button = None
        self.mini_restore_button = None
        self.mini_close_button = None
        self.mini_hidden = False
        self.mini_selected = ""
        self.deiconify()
        self.lift()

    def _toggle_mini_hide(self) -> None:
        window = self.mini_window
        tree = self.mini_tree
        if not window or not window.winfo_exists() or not tree or not tree.winfo_exists():
            return
        self.mini_hidden = not self.mini_hidden
        if self.mini_hidden:
            tree.configure(displaycolumns=("change",))
            if self.mini_title_label is not None:
                self.mini_title_label.pack_forget()
            if self.mini_opacity_bar is not None:
                self.mini_opacity_bar.pack_forget()
            if self.mini_vopacity is not None:
                self.mini_vopacity.pack(side="left", fill="y", padx=(4, 2), pady=2, before=tree)
            if self.mini_hide_button is not None:
                self.mini_hide_button.configure(text="显示")
            if self.mini_restore_button is not None:
                self.mini_restore_button.pack_forget()
            self._render_mini_index()
            self._sync_mini_plan_bar()
            window.update_idletasks()
            button_width = self.mini_hide_button.winfo_reqwidth() if self.mini_hide_button is not None else 40
            index_width = self.mini_index_label.winfo_reqwidth() if self.mini_index_label is not None else 60
            close_width = self.mini_close_button.winfo_reqwidth() if self.mini_close_button is not None else 26
            width = max(button_width + index_width + close_width + 26, 130)
            tree.column("change", width=max(width - 23, 60))
            window.after(10, lambda: self._apply_mini_hidden_size(width))
        else:
            tree.configure(displaycolumns=("name", "change"))
            if self.mini_title_label is not None and self.mini_hide_button is not None:
                self.mini_title_label.pack(side="left", padx=8, pady=5, before=self.mini_hide_button)
            if self.mini_index_label is not None and self.mini_hide_button is not None:
                self.mini_index_label.pack(side="left", padx=(6, 0), pady=5, after=self.mini_hide_button)
            if self.mini_vopacity is not None:
                self.mini_vopacity.pack_forget()
            if self.mini_opacity_bar is not None:
                self.mini_opacity_bar.pack(fill="x", padx=7, pady=4)
            if self.mini_restore_button is not None:
                if self.mini_close_button is not None and self.mini_close_button.winfo_exists():
                    self.mini_restore_button.pack(side="right", padx=(2, 4), pady=3, before=self.mini_close_button)
                else:
                    self.mini_restore_button.pack(side="right", padx=4, pady=3)
            if self.mini_hide_button is not None:
                self.mini_hide_button.configure(text="隐藏")
            window.geometry(f"360x{self.mini_base_height}")
            window.update_idletasks()
            tree.column("change", width=95)
            tree.column("name", width=max(tree.winfo_width() - 95, 100))
            self._render_mini_index()
            self._sync_mini_plan_bar()

    def _apply_mini_hidden_size(self, width: int) -> None:
        window = self.mini_window
        if not self.mini_hidden or not window or not window.winfo_exists():
            return
        window.geometry(f"{width}x{self.mini_hidden_height}")

    def _set_mini_opacity(self, value: str) -> None:
        if self.mini_window and self.mini_window.winfo_exists():
            opacity = int(float(value))
            self.mini_window.attributes("-alpha", opacity / 100)
            self.mini_opacity_label.configure(text=f"{opacity}%")

    def _start_mini_drag(self, event: tk.Event) -> None:
        if self.mini_window:
            self.mini_drag_offset = (
                event.x_root - self.mini_window.winfo_x(),
                event.y_root - self.mini_window.winfo_y(),
            )

    def _drag_mini_window(self, event: tk.Event) -> None:
        if self.mini_window:
            x = event.x_root - self.mini_drag_offset[0]
            y = event.y_root - self.mini_drag_offset[1]
            self.mini_window.geometry(f"+{x}+{y}")

    def _snap_mini_window(self, _event: tk.Event | None = None) -> None:
        # 不再吸附屏幕边角：松手后保持拖到的任意位置，支持跨显示器拖动。
        return

    def _mini_plan_bar_candidates(self) -> list[str]:
        """小窗里有策略且已启用的自选股票代码列表。"""
        self._ensure_stock_plans_loaded()
        return [sid for sid in self.watchlist if sid in self._stock_plans and self._stock_plans[sid].get("enabled", True)]

    def _pick_mini_plan_secid(self) -> str | None:
        cands = self._mini_plan_bar_candidates()
        if not cands:
            return None
        sel_sid = None
        tree = getattr(self, "mini_tree", None)
        if tree is not None and tree.winfo_exists():
            sel = tree.selection()
            if sel:
                sel_sid = sel[0]
        # 若用户当前选中的小窗行本身有策略，优先跟随该行
        if sel_sid in cands:
            return sel_sid
        # 手动点击策略条循环切换指定标的时，优先用手动焦点（若仍在候选里）
        focus_sid = getattr(self, "_mini_plan_focus_sid", None)
        if focus_sid in cands and sel_sid is None:
            return focus_sid
        # 否则挑信号最紧急的一只展示（danger > warn > ok > info）
        rank = {"danger": 3, "warn": 2, "ok": 1, "info": 0}
        best_sid, best_rank = cands[0], -1
        for sid in cands:
            try:
                _p, res = self._get_plan_eval_for(sid)
                rk = rank.get(res.get("tone", "info"), 0)
                if rk > best_rank:
                    best_sid, best_rank = sid, rk
            except Exception:
                pass
        return best_sid

    def _sync_mini_plan_bar(self) -> None:
        win = getattr(self, "mini_window", None)
        tree = getattr(self, "mini_tree", None)
        bar = getattr(self, "mini_plan_bar", None)
        if win is None or not win.winfo_exists() or tree is None or not tree.winfo_exists():
            return
        base_h = getattr(self, "_mini_plain_base_height", None)
        if base_h is None:
            return
        sid = self._pick_mini_plan_secid()
        hidden_mode = bool(getattr(self, "mini_hidden", False))
        show_bar = bool(sid and not hidden_mode)

        if not show_bar:
            if bar is not None and bar.winfo_exists() and bar.winfo_manager():
                bar.pack_forget()
            self.mini_base_height = base_h
            if not hidden_mode:
                cur_geo = win.geometry().split("+")[0]
                _w, _h = cur_geo.split("x")
                # 保持底边位置不变（向上收/向下展），避免小窗底边跳动
                y_old = win.winfo_y() if win.winfo_y() > -10000 else max(8, win.winfo_screenheight() - base_h - 56)
                win.geometry(f"{_w}x{base_h}+{win.winfo_x()}+{max(0, y_old + int(_h) - base_h)}")
            return

        plan, res = self._get_plan_eval_for(sid)
        code = res.get("code", "flat")
        lv0 = plan["levels"][min(int(plan.get("active_level", 0)), len(plan["levels"]) - 1)]
        short_map = {
            "flat": "躺平不动",
            "rebound_watch": f"反抽观察 {res['consec_days']}/{lv0['confirm_days']}天",
            "reduce_close_fail": "收盘站不住·减1/3",
            "reduce_fallback": f"掉回{lv0['fallback_line']:.2f}·减1/3",
            "intraday_fallback_warn": f"盘中破{lv0['fallback_line']:.2f}·盯收盘",
            "hold_confirm": "站稳持有·继续拿",
            "stop_loss": "破保命线·砍底仓1/3",
            "stop_intraday_warn": "盘中破保命线·盯收盘",
            "strict_stop": "止损/防线触发·清仓离场",
            "take_profit_tier": "到达止盈目标·落袋减仓",
            "re_entry_signal": "重新入场建仓信号",
            "strict_hold": "持仓守护·防线跟踪中",
            "plan_closed": "空仓观望·等待再入场",
            "strict_exit_warn": "盘中破防线·盯收盘清仓",
        }
        short_title = short_map.get(code, res.get("title", "")[:14])
        sym = plan.get("symbol") or sid.split(".")[-1]
        left_txt = f"策略 {sym}：{short_title}"

        # 右侧提示：减仓/保命信号时直接显示目标仓位，平时显示关键上下线
        if code in PLAN_EXEC_CODES:
            right_txt = f"仓位 {res['pos_before']:.0f}%→{res['pos_after']:.0f}%"
        elif code == "strict_exit_warn":
            right_txt = f"防线 {res.get('eff_stop', plan['stop_line']):.3f}"
        elif code in ("intraday_fallback_warn", "stop_intraday_warn"):
            q_obj = (self.stocks or {}).get(sid) if hasattr(self, "stocks") else None
            px_now = q_obj.price if q_obj is not None and q_obj.price else (self._plan_price_cache.get(sid) or (0, None))[1]
            right_txt = (f"现{px_now:.3f} 线{plan['stop_line']:.2f}" if code == "stop_intraday_warn" else f"回落线 {lv0['fallback_line']:.2f}") if px_now else f"线 {lv0['fallback_line']:.2f}"
        elif res.get("eff_stop"):
            eff_s = res["eff_stop"]
            tp_n = res.get("next_tp_price") or 0
            right_txt = f"损{eff_s:.3f} 盈{tp_n:.3f}" if tp_n else f"移动防线 {eff_s:.3f}"
        else:
            right_txt = f"线 {lv0['zone_low']:.2f} / {plan['stop_line']:.2f}"

        self.mini_plan_left_var.set(left_txt)
        self.mini_plan_right_var.set(right_txt)
        tone_col = {"info": "#7CC4FF", "ok": "#3DD68C", "warn": "#FFB020", "danger": "#FF4D5E"}.get(res.get("tone", "info"), "#7CC4FF")
        self.mini_plan_left_lbl.configure(fg=tone_col)
        if bar.winfo_manager() != "pack":
            bar.pack(fill="x", padx=7, pady=(0, 2), before=self.mini_opacity_bar)

        bar_h = 26
        new_base = base_h + bar_h
        self.mini_base_height = new_base
        # 保持底边不动，把新多出的高度往上延展
        old_h = int(win.geometry().split("+")[0].split("x")[1])
        if abs(old_h - new_base) >= 4:
            new_y = win.winfo_y() - (new_base - old_h)
            min_y = max(8, win.winfo_screenheight() - new_base - 48)
            if new_y < 0:
                new_y = max(0, min_y)
            win.geometry(f"360x{new_base}+{win.winfo_x()}+{new_y}")

    def _on_mini_plan_bar_click(self, _event=None) -> None:
        """单击策略条：在已绑策略的自选股之间循环切换查看。"""
        cands = self._mini_plan_bar_candidates()
        if len(cands) <= 1:
            return
        cur = self._pick_mini_plan_secid()
        idx = (cands.index(cur) + 1) % len(cands) if cur in cands else 0
        self._mini_plan_focus_sid = cands[idx]
        # 同时选中小窗对应行，保持一致
        if self.mini_tree is not None and self.mini_tree.winfo_exists() and self.mini_tree.exists(cands[idx]):
            self.mini_tree.selection_set(cands[idx])
            self.mini_tree.focus(cands[idx])
        self._sync_mini_plan_bar()

    def _on_mini_plan_bar_dblclick(self, _event=None) -> None:
        """双击策略条：还原主窗并直达该股「操作策略」页。"""
        sid = self._pick_mini_plan_secid()
        if not sid:
            return
        self.exit_mini_mode()
        self.after(60, lambda s=sid: self._open_plan_for_row(s))


    def _update_mini_quotes(self) -> None:
        tree = self.mini_tree
        if not tree or not tree.winfo_exists():
            return
        try:
            current = tree.selection()[0]
        except (IndexError, tk.TclError):
            current = ""
        previous = current or self.mini_selected
        tree.delete(*tree.get_children())
        for secid in self.watchlist:
            quote = self.stocks.get(secid)
            if quote is None:
                continue
            change = quote.change_percent
            tag = "up" if change is not None and change > 0 else "down" if change is not None and change < 0 else "flat"
            tree.insert("", "end", iid=secid, values=(quote.name, format_percent(change)), tags=(tag,))
        children = tree.get_children()
        if children:
            target = previous if previous in children else children[0]
            if tree.selection() != (target,):
                tree.selection_set(target)
                tree.focus(target)
            self.mini_selected = target
        else:
            self.mini_selected = ""
        self._refresh_mini_index()
        self._sync_mini_plan_bar()

    def _refresh_mini_index(self) -> None:
        if not self.mini_window or not self.mini_window.winfo_exists():
            return
        if self.mini_index_inflight:
            return
        if time.monotonic() - self.mini_index_fetched_at < 5.0:
            return
        self.mini_index_inflight = True
        thread = threading.Thread(target=self._mini_index_worker, daemon=True)
        thread.start()

    def _mini_index_worker(self) -> None:
        quote = None
        try:
            quotes, _errors = fetch_stocks(
                ["1.000001"],
                self.config_data["request_timeout_seconds"],
                include_technicals=False,
            )
            quote = quotes.get("1.000001")
        except Exception:
            quote = None
        if self.closed:
            return
        try:
            self.after(0, lambda: self._finish_mini_index(quote))
        except tk.TclError:
            pass

    def _finish_mini_index(self, quote: StockQuote | None) -> None:
        self.mini_index_inflight = False
        self.mini_index_fetched_at = time.monotonic()
        if quote is not None:
            self.mini_index_quote = quote
        if self.closed:
            return
        self._render_mini_index()

    def _render_mini_index(self) -> None:
        label = self.mini_index_label
        if not label or not label.winfo_exists():
            return
        quote = self.mini_index_quote
        if quote is None:
            label.configure(text="—", fg="#94a3b8")
            return
        change = quote.change_percent
        color = "#f87171" if change is not None and change > 0 else "#4ade80" if change is not None and change < 0 else "#cbd5e1"
        if self.mini_hidden:
            label.configure(text=format_percent(change), fg=color)
        else:
            label.configure(text=f"{format_price(quote.price)} {format_percent(change)}", fg=color)

    def _on_mini_select(self, _event: tk.Event | None = None) -> None:
        tree = self.mini_tree
        if not tree or not tree.winfo_exists():
            return
        selection = tree.selection()
        if not selection:
            return
        self.mini_selected = selection[0]

    def _update_quote_interval(self, _event: tk.Event | None = None) -> None:
        self.quote_refresh_seconds = int(self.quote_interval_var.get())
        if self.next_stock_refresh_at is not None:
            self.next_stock_refresh_at = min(
                self.next_stock_refresh_at,
                time.monotonic() + self.quote_refresh_seconds,
            )
        self.stock_status_var.set(f"行情刷新间隔已设为 {self.quote_refresh_seconds} 秒；数据源实际更新可能存在延迟。")

    def add_stock(self) -> None:
        if self.stock_adding:
            return
        user_input = self.stock_symbol_var.get().strip()
        if not user_input:
            self.stock_status_var.set("请输入股票代码，例如 600519、00700 或 AAPL。")
            self.stock_entry.focus_set()
            return
        if len(self.watchlist) >= 50:
            self.stock_status_var.set("自选列表最多添加 50 只股票。")
            return
        self.stock_adding = True
        self.add_stock_button.configure(state="disabled", text="添加中…")
        self.stock_status_var.set(f"正在查询 {user_input}…")
        thread = threading.Thread(target=self._stock_add_worker, args=(user_input,), daemon=True)
        thread.start()

    def _stock_add_worker(self, user_input: str) -> None:
        try:
            quote = fetch_stock(user_input, self.config_data["request_timeout_seconds"])
            error = ""
        except Exception as exc:
            quote = None
            error = str(exc) or exc.__class__.__name__
        if self.closed:
            return
        try:
            self.after(0, lambda: self._finish_add_stock(quote, error))
        except tk.TclError:
            pass

    def _finish_add_stock(self, quote: StockQuote | None, error: str) -> None:
        if self.closed:
            return
        self.stock_adding = False
        self.add_stock_button.configure(state="normal", text="添加")
        if quote is None:
            self.stock_status_var.set(f"添加失败：{error}")
            return
        if quote.secid not in self.watchlist:
            self.watchlist.append(quote.secid)
        self.stocks[quote.secid] = quote
        save_error = self._save_watchlist()
        self.stock_symbol_var.set("")
        self._update_stock_placeholder()
        self.next_stock_refresh_at = time.monotonic() + self.quote_refresh_seconds
        self.stock_technical_updated_at = time.monotonic()
        self._render_stocks(quote.secid)
        if save_error:
            self.stock_status_var.set(f"{quote.name} 已添加，但自选列表保存失败：{save_error}")
        elif quote.technical_error:
            self.stock_status_var.set(f"{quote.name} 已添加；价格已更新，技术指标暂不可用。")
        else:
            self.stock_status_var.set(f"{quote.name} 已添加，共 {len(self.watchlist)} 只自选股票。")

    def delete_selected_stock(self) -> None:
        selection = self.stock_tree.selection()
        if not selection:
            return
        secid = selection[0]
        if secid not in self.stocks:
            return
        name = self.stocks[secid].name
        self.stocks.pop(secid, None)
        self.watchlist = [item for item in self.watchlist if item != secid]
        save_error = self._save_watchlist()
        self._render_stocks()
        self.stock_status_var.set(save_error or f"{name} 已从自选列表删除。")
        if not self.watchlist:
            self.next_stock_refresh_at = None

    def start_stock_refresh(self, include_technicals: bool | None = None) -> None:
        if self.stock_refreshing or self.closed or not self.watchlist:
            return
        if include_technicals is None:
            include_technicals = not self.stocks or time.monotonic() - self.stock_technical_updated_at >= 600
        self.stock_refreshing = True
        self.stock_refresh_started_at = time.monotonic()
        self.refresh_stock_button.configure(state="disabled")
        self.stock_status_var.set("正在更新股票行情…")
        thread = threading.Thread(
            target=self._stock_refresh_worker,
            args=(list(self.watchlist), include_technicals, dict(self.stocks)),
            daemon=True,
        )
        thread.start()

    def _stock_refresh_worker(
        self,
        secids: list[str],
        include_technicals: bool,
        previous: dict[str, StockQuote],
    ) -> None:
        try:
            results, errors = fetch_stocks(
                secids,
                self.config_data["request_timeout_seconds"],
                include_technicals=include_technicals,
                previous=previous,
            )
        except Exception as exc:
            results = {}
            errors = {secid: str(exc) for secid in secids}
        if self.closed:
            return
        try:
            self.after(0, lambda: self._finish_stock_refresh(results, errors, include_technicals))
        except tk.TclError:
            pass

    def _finish_stock_refresh(
        self,
        results: dict[str, StockQuote],
        errors: dict[str, str],
        include_technicals: bool,
    ) -> None:
        if self.closed:
            return
        self.stock_refreshing = False
        self.refresh_stock_button.configure(state="normal")
        for secid, quote in results.items():
            if secid in self.watchlist:
                self.stocks[secid] = quote
        if include_technicals and results:
            self.stock_technical_updated_at = time.monotonic()
        self.next_stock_refresh_at = time.monotonic() + max(2, self.quote_refresh_seconds)
        self._render_stocks()
        updated = datetime.now().strftime("%H:%M:%S")
        if errors:
            self.stock_status_var.set(f"行情更新于 {updated}；{len(errors)} 只股票的部分数据暂未更新。")
        else:
            self.stock_status_var.set(f"行情更新于 {updated}，共 {len(results)} 只；数据可能有延迟，仅供参考。")

    @staticmethod
    def _fmt_signed_price(value: float | None) -> str:
        if value is None:
            return "—"
        return f"{value:+.3f}".rstrip("0").rstrip(".")

    @staticmethod
    def _fmt_2(value: float | None) -> str:
        return f"{value:.2f}" if value is not None else "—"

    def _render_stocks(self, select_secid: str | None = None) -> None:
        self._init_diag_lazy()
        previous_selection = select_secid or (self.stock_tree.selection()[0] if self.stock_tree.selection() else "")
        ordered_secids = list(self.watchlist)
        sort_col = self.stock_sort_column
        if sort_col == "trade_advice":
            ranked_pairs, unranked = [], []
            for secid in ordered_secids:
                ent = self._diag_cache.get(secid)
                if ent and ent[1] and not ent[1].get("insufficient"):
                    adv = build_trade_advice(ent[1])
                    ranked_pairs.append((TRADE_ADVICE_SORT_RANK.get(adv["action_code"], 9), -(ent[1].get("score") or 0), secid))
                else:
                    unranked.append(secid)
            ranked_pairs.sort(reverse=self.stock_sort_desc)
            ordered_secids = [s for _, _, s in ranked_pairs] + unranked
        elif sort_col == "diag_score":
            scored_pairs = []
            unscored = []
            for secid in ordered_secids:
                ent = self._diag_cache.get(secid)
                sc = ent[1].get("score") if ent and not ent[1].get("insufficient") else None
                if sc is None:
                    unscored.append(secid)
                else:
                    scored_pairs.append((secid, sc))
            scored_pairs.sort(key=lambda pair: pair[1], reverse=self.stock_sort_desc)
            ordered_secids = [s for s, _ in scored_pairs] + unscored
        elif sort_col:
            non_null = [secid for secid in ordered_secids if self.stocks.get(secid) is not None and getattr(self.stocks[secid], sort_col, None) is not None]
            null_items = [secid for secid in ordered_secids if secid not in non_null]
            non_null.sort(key=lambda secid: getattr(self.stocks[secid], sort_col), reverse=self.stock_sort_desc)
            ordered_secids = non_null + null_items

        wanted = [secid for secid in ordered_secids if secid in self.stocks]
        for idx, secid in enumerate(wanted):
            quote = self.stocks[secid]
            change = quote.change_percent
            tag = "up" if change is not None and change > 0 else "down" if change is not None and change < 0 else "flat"
            values = (
                quote.symbol, quote.name, format_price(quote.price), format_percent(change),
                self._fmt_signed_price(quote.change), format_percent(quote.turnover_rate, False),
                format_large_number(quote.amount), self._fmt_2(quote.volume_ratio),
                self._diag_score_text(quote.secid), self._trade_advice_text(quote.secid),
                format_price(quote.open), format_price(quote.high), format_price(quote.low), format_price(quote.previous_close),
                self._fmt_2(quote.pe), self._fmt_2(quote.pb), format_price(quote.ma5), format_price(quote.ma10),
                format_price(quote.ma20), format_price(quote.ma60), self._fmt_2(quote.rsi14), self._fmt_2(quote.macd_hist),
            )
            if self.stock_tree.exists(secid):
                self.stock_tree.item(secid, values=values, tags=(tag,))
                if self.stock_tree.index(secid) != idx:
                    self.stock_tree.move(secid, "", idx)
            else:
                self.stock_tree.insert("", idx, iid=secid, values=values, tags=(tag,))
        for secid in list(self.stock_tree.get_children()):
            if secid not in wanted:
                self.stock_tree.delete(secid)
        children = tuple(wanted)
        target = previous_selection if previous_selection in children else children[0] if children else ""
        if target:
            if target not in self.stock_tree.selection():
                self.stock_tree.selection_set(target)
            self.stock_tree.focus(target)
            self.stock_tree.see(target)
        if self._is_watchlist_visible() and self._active_index_secid is None:
            if target:
                self._on_stock_select()
            else:
                self.delete_stock_button.configure(state="disabled")
                self._show_message("暂无自选股票", "在上方输入股票代码并点击“添加”，可同时添加多只股票。")
        self._update_mini_quotes()
        self._schedule_watch_diag_batch()


    def _is_watchlist_visible(self) -> bool:
        return (
            self.notebook.index("current") == self.notebook.index(self.stock_tab)
            and self.stock_subnotebook.index("current") == 0
        )

    def _on_stock_select(self, _event: tk.Event | None = None) -> None:
        if not self._is_watchlist_visible():
            return
        selection = self.stock_tree.selection()
        if not selection or selection[0] not in self.stocks:
            self.delete_stock_button.configure(state="disabled")
            return
        self.delete_stock_button.configure(state="normal")
        self._active_index_secid = None
        if hasattr(self, "index_bar"):
            self.index_bar.set_active(None)
        self._show_stock(self.stocks[selection[0]])

    def _show_stock(self, quote: StockQuote) -> None:
        self.current_item = None
        self.current_premarket = None
        self.current_stock = quote
        self.detail_section_label.configure(text="行情与技术指标")
        self.open_button.configure(text="查看行情")
        self.detail_title.configure(text=f"{quote.name}（{quote.symbol}）")
        updated = quote.updated.astimezone().strftime("%Y-%m-%d %H:%M:%S") if quote.updated else "时间未知"
        self.detail_meta.configure(text=f"股票　|　{quote.market}　|　行情时间：{updated}")
        self._render_quote_panel(quote)
        self._ensure_kline_data()

    def open_selected_stock(self, _event: tk.Event | None = None) -> None:
        self._on_stock_select()
        self.open_current()

    def start_search(self) -> None:
        if self.refreshing:
            self.status_var.set("正在更新新闻，请稍候再搜索。")
            return
        keyword = self.search_var.get().strip()
        if not keyword:
            self.status_var.set("请输入要搜索的新闻关键词，例如：黄仁勋。")
            self.search_entry.focus_set()
            return

        self.active_search_query = keyword
        self.search_requested = True
        self.notebook.select(self.news_tab)
        self.news_notebook.select(self.category_tabs[self.search_category])
        self._show_message("正在搜索", f"正在查找与“{keyword}”有关的最新新闻…")
        self.start_refresh(f"正在搜索“{keyword}”的最新新闻…")

    def start_refresh(self, status_message: str | None = None) -> None:
        if self.refreshing or self.closed:
            return
        self.refreshing = True
        on_news = self._is_news_tab_active()
        if on_news:
            self.refresh_button.configure(state="disabled", text="抓取中…")
        self.search_button.configure(state="disabled")
        self.status_var.set(status_message or ("正在后台更新新闻资讯…" if not on_news else "正在抓取最新新闻，请稍候…"))
        if hasattr(self, "status_dot"):
            self.status_dot.configure(fg="#F59E0B")
        self.countdown_var.set("")
        thread = threading.Thread(target=self._refresh_worker, daemon=True)
        thread.start()

    def _refresh_worker(self) -> None:
        feeds = list(self.feeds)
        categories = list(self.feed_categories)
        if self.active_search_query:
            keyword = self.active_search_query.replace('"', " ")
            feeds.append({"category": self.search_category, "query": f'"{keyword}"', "limit": 100})
            categories.append(self.search_category)
        try:
            results, errors = fetch_all(
                feeds,
                self.config_data["request_timeout_seconds"],
                self.config_data["max_items_per_category"],
            )
        except Exception as exc:
            results = {}
            errors = {category: str(exc) for category in categories}
        if self.closed:
            return
        try:
            self.after(0, lambda: self._finish_refresh(results, errors))
        except tk.TclError:
            pass

    def _finish_refresh(self, results: dict[str, list[NewsItem]], errors: dict[str, str]) -> None:
        if self.closed:
            return
        self.refreshing = False
        self.refresh_button.configure(state="normal")
        if hasattr(self, "status_dot"):
            self.status_dot.configure(fg="#14C88A" if results else "#F59E0B")
        self.search_button.configure(state="normal")
        was_search = self.search_requested
        self.search_requested = False
        self.next_refresh_at = time.monotonic() + self.config_data["refresh_minutes"] * 60
        self.summary_errors.clear()

        for category, items in results.items():
            self.news[category] = items
            self._render_category(category)

        total = sum(len(items) for items in results.values())
        now = datetime.now().strftime("%H:%M:%S")
        on_news = self._is_news_tab_active()
        if results:
            self.last_update_var.set(f"资讯更新 {now}")
        if errors:
            failed = "、".join(errors)
            self.status_var.set(f"资讯源抓取失败：{failed}；成功分类已更新（行情不受影响）。")
            if not results and on_news:
                first_error = next(iter(errors.values()))
                self._show_message("本次资讯抓取失败", f"{failed}\n\n{first_error}\n\n请检查网络，或稍后点击刷新。行情功能可正常使用。")
        else:
            self.status_var.set(f"资讯更新完成，共 {total} 条；实时行情持续刷新中。")
        if was_search and self.search_category in results:
            self.notebook.select(self.news_tab)
            self.news_notebook.select(self.category_tabs[self.search_category])
            count = len(self.news[self.search_category])
            self.status_var.set(f"“{self.active_search_query}”搜索完成，找到 {count} 条相关新闻。")
        elif was_search and self.search_category in errors:
            self.notebook.select(self.news_tab)
            self.news_notebook.select(self.category_tabs[self.search_category])
            self.status_var.set(f"“{self.active_search_query}”搜索失败，请检查网络后重试。")
        self._update_countdown()
        self._refresh_nav_styles()

    def _render_category(self, category: str, preserve_selection: bool = False) -> None:
        tree = self.trees[category]
        previous_selection = tree.selection()[0] if tree.selection() else ""
        keyword = self.news_filter_var.get().strip().lower()
        tree.delete(*tree.get_children())
        items = self.news[category]
        visible_count = 0
        for index, item in enumerate(items):
            if keyword and keyword not in f"{item.title} {item.source}".lower():
                continue
            published = item.published.astimezone().strftime("%m-%d %H:%M") if item.published else "时间未知"
            tags = () if visible_count % 2 == 0 else ("alternate",)
            tree.insert("", "end", iid=str(index), values=(published, item.source, item.title), tags=tags)
            visible_count += 1

        label = f"{category} {visible_count}/{len(items)}" if keyword else f"{category}  {len(items)}"
        self.news_notebook.tab(self.category_tabs[category], text=label)
        if hasattr(self, "feed_count_labels") and category in self.feed_count_labels:
            self.feed_count_labels[category].configure(text=f"{visible_count}/{len(items)} 条" if keyword else f"{len(items)} 条")
        self._update_nav_badges()

        is_current_tab = (
            self.notebook.index("current") == self.notebook.index(self.news_tab)
            and self.news_notebook.index("current") == self.news_notebook.index(self.category_tabs[category])
        )
        children = tree.get_children()
        if not children:
            if not is_current_tab:
                return
            if items and keyword:
                self._show_message("筛选无匹配结果", f"当前分类中没有标题或来源包含“{self.news_filter_var.get().strip()}”的新闻。\n\n点击筛选框旁的 × 可清除筛选。")
            elif category == self.search_category:
                self._show_message("没有找到相关新闻", "请尝试更换关键词，或减少关键词中的限定条件。")
            else:
                self._show_message("暂无新闻", "该新闻源本次没有返回可显示的内容，可点击右上角“立即刷新”重试。")
            return

        if preserve_selection and previous_selection in children:
            tree.selection_set(previous_selection)
            tree.focus(previous_selection)
            return
        if is_current_tab:
            target = children[0]
            tree.selection_set(target)
            tree.focus(target)
            tree.see(target)
            self._show_item(self.news[category][int(target)])


    def _on_select(self, category: str) -> None:
        if self.notebook.index("current") != self.notebook.index(self.news_tab):
            return
        if self.news_notebook.index("current") != self.news_notebook.index(self.category_tabs[category]):
            return
        tree = self.trees[category]
        selection = tree.selection()
        if not selection:
            return
        index = int(selection[0])
        if index < len(self.news[category]):
            self._show_item(self.news[category][index])

    def _on_tab_changed(self, _event: tk.Event | None = None) -> None:
        self._refresh_nav_styles()
        self._set_detail_panel_visible(self.detail_visible)
        if self.notebook.index("current") == self.notebook.index(self.stock_tab):
            self._on_stock_subtab_changed()
        else:
            self._on_news_subtab_changed()


    def _on_news_subtab_changed(self, _event: tk.Event | None = None) -> None:
        self._refresh_nav_styles()
        if self.notebook.index("current") != self.notebook.index(self.news_tab):
            return
        current_index = self.news_notebook.index("current")
        category = next(
            name for name, tab in self.category_tabs.items()
            if self.news_notebook.index(tab) == current_index
        )
        tree = self.trees[category]
        selection = tree.selection()
        if selection:
            self._on_select(category)
        elif self.news[category]:
            tree.selection_set("0")
            tree.focus("0")
            self._show_item(self.news[category][0])
        else:
            self._show_message("暂无新闻", "等待抓取，或点击“立即刷新”重试。")

    def _show_item(self, item: NewsItem) -> None:
        self.current_stock = None
        self.current_premarket = None
        self.current_item = item
        self.detail_section_label.configure(text="内容梗概（自动提取正文）")
        self.open_button.configure(text="打开原文")
        self.detail_title.configure(text=item.title)
        published = (
            item.published.astimezone().strftime("%Y-%m-%d %H:%M:%S")
            if item.published
            else "发布时间未知"
        )
        self.detail_meta.configure(text=f"{item.category}　|　{item.source}　|　{published}")
        self.open_button.configure(state="normal")
        self.copy_button.configure(state="normal")
        self._show_item_summary(item)

    def _show_item_summary(self, item: NewsItem) -> None:
        cached = self.summary_cache.get(item.link)
        if cached:
            self._set_summary(cached)
            return
        error = self.summary_errors.get(item.link)
        if error:
            self._set_summary(error)
            return
        self._set_summary("正在读取新闻正文并提取内容梗概…")
        if item.link in self.pending_summaries:
            return

        self.pending_summaries.add(item.link)
        thread = threading.Thread(target=self._summary_worker, args=(item,), daemon=True)
        thread.start()

    def _summary_worker(self, item: NewsItem) -> None:
        try:
            summary = fetch_article_summary(
                item.link,
                item.title,
                self.config_data["request_timeout_seconds"],
            )
            error = ""
        except Exception as exc:
            summary = ""
            error = str(exc) or exc.__class__.__name__
        if self.closed:
            return
        try:
            self.after(0, lambda: self._finish_summary(item.link, summary, error))
        except tk.TclError:
            pass

    def _finish_summary(self, link: str, summary: str, error: str) -> None:
        if self.closed:
            return
        self.pending_summaries.discard(link)
        if summary:
            self.summary_cache[link] = summary
            if len(self.summary_cache) > 500:
                oldest_link = next(iter(self.summary_cache))
                self.summary_cache.pop(oldest_link, None)
            text = summary
        else:
            text = f"暂时无法自动提取这篇新闻的正文。\n\n原因：{error}\n\n可点击下方“打开原文”阅读完整内容。"
            self.summary_errors[link] = text
        if self.current_item and self.current_item.link == link:
            self._set_summary(text)

    def _show_message(self, title: str, message: str) -> None:
        self.current_item = None
        self.current_stock = None
        self.current_premarket = None
        self.current_screening = None
        self.current_sector_pick = None
        self.detail_section_label.configure(text="详情预览")
        self.detail_title.configure(text=title)
        self.detail_meta.configure(text="")
        self._set_summary(message)
        self.open_button.configure(state="disabled", text="打开原文")
        self.copy_button.configure(state="disabled")


    def _set_summary(self, text: str) -> None:
        self._detail_mode = "text"
        if hasattr(self, "text_view") and self.text_view.winfo_exists():
            self.text_view.tkraise()
        if hasattr(self, "index_bar"):
            self._active_index_secid = None
            self.index_bar.set_active(None)
        self.summary.configure(state="normal")
        self.summary.delete("1.0", "end")
        self.summary.insert("1.0", text)
        section_prefixes = ("当时主要评分依据：", "评分依据：")
        for line_number, line in enumerate(text.split("\n"), 1):
            start = f"{line_number}.0"
            end = f"{line_number}.end"
            if line.strip() in section_prefixes or line.strip() == "技术指标未更新：":
                self.summary.tag_add("section", start, end)
            for match in re.finditer(r"([+-]\d+(?:\.\d+)?%)", line):
                tag = "up" if not match.group(1).startswith("-") else "down"
                self.summary.tag_add(tag, f"{start}+{match.start()}c", f"{start}+{match.end()}c")
        self.summary.configure(state="disabled")


    def open_selected(self, category: str) -> None:
        self._on_select(category)
        self.open_current()

    def open_current(self) -> None:
        if self.current_item:
            webbrowser.open(self.current_item.link, new=2)
        elif self.current_stock:
            webbrowser.open(self.current_stock.page_url, new=2)
        elif self.current_premarket and self.current_premarket.page_url:
            webbrowser.open(self.current_premarket.page_url, new=2)

    def copy_current_link(self) -> None:
        if self.current_item:
            link = self.current_item.link
        elif self.current_stock:
            link = self.current_stock.page_url
        elif self.current_premarket:
            link = self.current_premarket.page_url
        else:
            link = ""
        if link:
            self.clipboard_clear()
            self.clipboard_append(link)
            self.status_var.set("原文链接已复制到剪贴板。")
            self._toast("链接已复制到剪贴板")


    def _toggle_auto(self) -> None:
        self._sync_auto_button()
        if self.auto_var.get() and not self.refreshing:
            if self.next_refresh_at is None or time.monotonic() >= self.next_refresh_at:
                self.start_refresh()
        self._update_countdown()


    def _update_countdown(self) -> None:
        self._sync_auto_button()
        if self.refreshing:
            return
        if not self.auto_var.get():
            self.countdown_var.set("自动刷新已暂停")
        elif self.next_refresh_at is not None:
            remaining = max(0, int(self.next_refresh_at - time.monotonic() + 0.999))
            minutes, seconds = divmod(remaining, 60)
            self.countdown_var.set(f"下次刷新 {minutes:02d}:{seconds:02d}")


    def _tick(self) -> None:
        if self.closed:
            return
        now = datetime.now()
        self.clock_var.set(now.strftime("%H:%M:%S"))
        self._update_market_phase()
        if not self.refreshing and self.auto_var.get() and self.next_refresh_at is not None:
            if time.monotonic() >= self.next_refresh_at:
                self.start_refresh()
        if not self.stock_refreshing and self.watchlist and self.next_stock_refresh_at is not None:
            if time.monotonic() >= self.next_stock_refresh_at:
                self.start_stock_refresh()
        for hook in (self._alert_auto_tick, self._multi_auto_tick, self._board_auto_tick, self._book_auto_tick, self._screener_auto_tick, self._stock_plan_tick):
            try:
                hook()
            except Exception:
                pass
        last_idx = getattr(self, "_last_index_fetch_at", 0.0)
        if time.monotonic() - last_idx >= 5.0:
            self._fetch_index_quotes()
        self._update_countdown()
        self.after(1000, self._tick)


    def on_close(self) -> None:
        self.closed = True
        self._stop_mobile_web_server()
        self.destroy()



    def _select_default_view(self) -> None:
        if self.closed:
            return
        # 默认展示「预警中心」，配合大盘指数栏收起，上班低调不显眼
        self.notebook.select(self.stock_tab)
        self.stock_subnotebook.select(4)
        self._on_tab_changed()
        self._refresh_nav_styles()
        self.after(40, self._position_initial_sash)
        self.after(120, self._align_chromeless_notebooks)


    def _go_news_home(self) -> None:
        cat = self._last_news_category
        if cat not in self.category_tabs:
            cat = self.feed_categories[0] if self.feed_categories else self.search_category
        self._select_news_subtab(cat)


    def _build_quote_view(self, root: tk.Frame) -> None:
        # 底部固定区域先 pack，保证小窗口下按钮与技术条不被挤出
        bottom = tk.Frame(root, bg=UI_CARD, padx=14)
        bottom.pack(side="bottom", fill="x")

        actions = tk.Frame(bottom, bg=UI_CARD)
        actions.pack(fill="x", pady=(6, 12))
        self.q_open_btn = self._button(actions, "行情网页", self.open_current, kind="primary", small=True, icon="link")
        self.q_open_btn.pack(side="left")
        self.q_copy_btn = self._button(actions, "复制链接", self.copy_current_link, kind="secondary", small=True)
        self.q_copy_btn.pack(side="left", padx=(6, 0))
        self.q_diag_btn = self._button(actions, "技术诊断", self._open_diag_window, kind="secondary", small=True)
        self.q_diag_btn.pack(side="left", padx=(6, 0))
        self.q_del_btn = self._button(actions, "删除自选", self.delete_selected_stock, kind="danger", small=True)
        self.q_del_btn.pack(side="right")
        self.q_add_btn = self._button(actions, "加自选", self._add_quote_to_watchlist, kind="secondary", small=True)
        self.q_add_btn.pack(side="right", padx=(0, 6))

        tech_box = tk.Frame(bottom, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        tech_box.pack(fill="x", pady=(2, 0))
        self.q_tech_var = tk.StringVar(value="MA5 --   MA10 --   MA20 --\nRSI14 --   MACD --")
        tk.Label(tech_box, textvariable=self.q_tech_var, font=(MONO_FAMILY, 8), fg="#D5E0F0", bg=UI_SUBTLE, justify="left", anchor="w", padx=8, pady=6).pack(fill="x")

        # 顶部标的标题与大字报价
        head = tk.Frame(root, bg=UI_CARD, padx=14)
        head.pack(side="top", fill="x", pady=(10, 6))
        row1 = tk.Frame(head, bg=UI_CARD)
        row1.pack(fill="x")
        self.q_name_lbl = tk.Label(row1, text="自选行情", font=(FONT_FAMILY, 14, "bold"), fg=UI_TEXT, bg=UI_CARD)
        self.q_name_lbl.pack(side="left")
        self.q_symbol_lbl = tk.Label(row1, text="", font=(MONO_FAMILY, 10), fg=UI_MUTED, bg=UI_CARD)
        self.q_symbol_lbl.pack(side="left", padx=(8, 0))
        self.q_market_lbl = tk.Label(row1, text="A股", font=(FONT_FAMILY, 8, "bold"), fg="#7CC4FF", bg=UI_PRIMARY_SOFT, padx=6, pady=2)
        self.q_market_lbl.pack(side="left", padx=(8, 0))
        self._button(row1, "收起", lambda: self._set_detail_panel_visible(False), kind="ghost", small=True).pack(side="right")

        row2 = tk.Frame(head, bg=UI_CARD)
        row2.pack(fill="x", pady=(4, 0))
        self.q_price_lbl = tk.Label(row2, text="--", font=(MONO_FAMILY, 25, "bold"), fg=UI_TEXT, bg=UI_CARD)
        self.q_price_lbl.pack(side="left")
        chg_col = tk.Frame(row2, bg=UI_CARD)
        chg_col.pack(side="left", padx=(12, 0), pady=(3, 0))
        self.q_change_lbl = tk.Label(chg_col, text="", font=(MONO_FAMILY, 11, "bold"), fg=UI_MUTED, bg=UI_CARD, anchor="w")
        self.q_change_lbl.pack(anchor="w")
        self.q_updated_lbl = tk.Label(chg_col, text="", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_CARD, anchor="w")
        self.q_updated_lbl.pack(anchor="w", pady=(3, 0))

        # 指标概览 / 五档盘口 切换
        q_subtabs = tk.Frame(root, bg=UI_CARD, padx=14)
        q_subtabs.pack(side="top", fill="x", pady=(0, 5))
        self.q_subtab_labels = {}
        for key, text in (("grid", "指标概览"), ("book", "五档盘口"), ("diag", "技术诊断"), ("plan", "操作策略")):
            lbl = tk.Label(q_subtabs, text=f"  {text}  ", font=(FONT_FAMILY, 8, "bold"), bg=UI_PRIMARY if key == "grid" else UI_SUBTLE, fg="#FFFFFF" if key == "grid" else UI_MUTED, padx=4, pady=3, cursor="hand2")
            lbl.pack(side="left", padx=(0 if key == "grid" else 5, 0))
            lbl.bind("<Button-1>", lambda _e, k=key: self._set_quote_grid_tab(k))
            self.q_subtab_labels[key] = lbl

        # 盘口指标 4x3 网格
        grid_wrap = tk.Frame(root, bg=UI_CARD, padx=14)
        grid_wrap.pack(side="top", fill="x", pady=(0, 8))
        self.q_grid_wrap = grid_wrap
        self.q_grid_values: dict[str, tk.Label] = {}
        grid_items = (
            ("open", "今开"), ("previous_close", "昨收"), ("high", "最高"), ("low", "最低"),
            ("volume", "成交量"), ("amount", "成交额"), ("turnover_rate", "换手率"), ("amplitude", "振幅"),
            ("volume_ratio", "量比"), ("pe", "市盈率"), ("pb", "市净率"), ("total_market_cap", "总市值"),
        )
        for r in range(3):
            grid_wrap.rowconfigure(r, weight=1, uniform="qg")
            for c in range(4):
                key, label_text = grid_items[r * 4 + c]
                grid_wrap.columnconfigure(c, weight=1, uniform="qgc")
                cell = tk.Frame(grid_wrap, bg=UI_SUBTLE, bd=0)
                cell.grid(row=r, column=c, sticky="nsew", padx=(0 if c == 0 else 3, 0), pady=(0, 4))
                tk.Label(cell, text=label_text, font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_SUBTLE, anchor="w").pack(fill="x", padx=8, pady=(4, 0))
                val_lbl = tk.Label(cell, text="--", font=(MONO_FAMILY, 10, "bold"), fg=UI_TEXT, bg=UI_SUBTLE, anchor="w")
                val_lbl.pack(fill="x", padx=8, pady=(1, 4))
                self.q_grid_values[key] = val_lbl

        # 五档盘口面板（默认隐藏，点击“五档盘口”标签展开）
        q_book_meta_var = tk.StringVar(value="涨停 --   跌停 --   均价 --")
        self.q_book_meta_var = q_book_meta_var
        book_wrap = tk.Frame(root, bg=UI_CARD, padx=14)
        self.q_book_wrap = book_wrap
        book_head = tk.Frame(book_wrap, bg=UI_CARD)
        book_head.pack(fill="x", pady=(0, 3))
        self.q_book_weibi_lbl = tk.Label(book_head, text="委比 --", font=(FONT_FAMILY, 8, "bold"), fg=UI_MUTED, bg=UI_CARD, anchor="w")
        self.q_book_weibi_lbl.pack(side="left")
        tk.Label(book_head, text="5秒自动刷新 · 单位:手", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_CARD, anchor="e").pack(side="right")
        self.q_book_canvas = tk.Canvas(book_wrap, height=184, bg="#0E1622", highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        self.q_book_canvas.pack(fill="x")
        self.q_book_canvas.bind("<Configure>", lambda _e: self._render_book_canvas())
        tk.Label(book_wrap, textvariable=self.q_book_meta_var, font=(MONO_FAMILY, 8), fg="#C7D3E3", bg=UI_CARD, anchor="w").pack(fill="x", pady=(4, 0))

        # 技术诊断摘要面板（默认隐藏，点击“技术诊断”标签展开）
        q_diag_wrap = tk.Frame(root, bg=UI_CARD, padx=14)
        self.q_diag_wrap = q_diag_wrap
        q_diag_card = tk.Frame(q_diag_wrap, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        q_diag_card.pack(fill="x")
        q_diag_inner = tk.Frame(q_diag_card, bg=UI_SUBTLE)
        q_diag_inner.pack(fill="x", padx=10, pady=(8, 8))
        q_diag_top = tk.Frame(q_diag_inner, bg=UI_SUBTLE)
        q_diag_top.pack(fill="x")
        self.q_diag_score_lbl = tk.Label(q_diag_top, text="--", font=(MONO_FAMILY, 20, "bold"), fg=UI_TEXT, bg=UI_SUBTLE)
        self.q_diag_score_lbl.pack(side="left")
        self.q_diag_rating_lbl = tk.Label(q_diag_top, text="技术诊断", font=(FONT_FAMILY, 10, "bold"), fg=UI_MUTED, bg=UI_SUBTLE)
        self.q_diag_rating_lbl.pack(side="left", padx=(10, 0), pady=(4, 0))
        self._button(q_diag_top, "详细分析报告", lambda: self._open_diag_window(), kind="primary", small=True, height=26).pack(side="right")

        self.q_diag_action_var = tk.StringVar(value="操作建议：--")
        self.q_diag_action_lbl = tk.Label(q_diag_inner, textvariable=self.q_diag_action_var, font=(FONT_FAMILY, 12, "bold"), fg="#7CC4FF", bg="#131C2B", anchor="w", padx=10, pady=6)
        self.q_diag_action_lbl.pack(fill="x", pady=(6, 4))
        self.q_diag_pos_var = tk.StringVar(value="正在计算止损、止盈与买入参考点位…")
        tk.Label(q_diag_inner, textvariable=self.q_diag_pos_var, font=(FONT_FAMILY, 8), fg="#D5E0F0", bg=UI_SUBTLE, anchor="w", justify="left", wraplength=398).pack(fill="x", pady=(0, 5))

        self._q_adv_cells = {}
        adv_grid = tk.Frame(q_diag_inner, bg=UI_SUBTLE)
        adv_grid.pack(fill="x", pady=(0, 4))
        cell_specs = (
            ("buy", 0, 0, "买入参考区（回踩低吸）", "#FF7585"),
            ("stop", 0, 1, "止损点（收盘破即离场）", "#14C88A"),
            ("tp", 1, 0, "止盈点 T1 / T2", "#F5B544"),
            ("trail", 1, 1, "移动防守参考", "#7CC4FF"),
        )
        for key, r, c, cap, accent in cell_specs:
            cell = tk.Frame(adv_grid, bg="#101925", highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
            cell.grid(row=r, column=c, sticky="nsew", padx=(0 if c == 0 else 3, 3 if c == 0 else 0), pady=(0, 4))
            adv_grid.columnconfigure(c, weight=1, uniform="adv_cell")
            tk.Label(cell, text=cap, font=(FONT_FAMILY, 8), fg=UI_MUTED, bg="#101925", anchor="w").pack(fill="x", padx=7, pady=(4, 0))
            v_lbl = tk.Label(cell, text="--", font=(MONO_FAMILY, 11, "bold"), fg=accent, bg="#101925", anchor="w")
            v_lbl.pack(fill="x", padx=7, pady=(1, 0))
            s_lbl = tk.Label(cell, text="--", font=(FONT_FAMILY, 8), fg="#9DB4D6", bg="#101925", anchor="w")
            s_lbl.pack(fill="x", padx=7, pady=(0, 4))
            self._q_adv_cells[key] = (v_lbl, s_lbl)

        self.q_diag_bullets = tk.Frame(q_diag_inner, bg=UI_SUBTLE)
        self.q_diag_bullets.pack(fill="x", pady=(4, 4))
        self.q_diag_levels_var = tk.StringVar(value="综合评分 · 买卖信号 · 风险警示 · 支撑压力")
        tk.Label(q_diag_inner, textvariable=self.q_diag_levels_var, font=(MONO_FAMILY, 8), fg="#B7C5D8", bg=UI_SUBTLE, anchor="w").pack(fill="x")
        self.q_diag_ma_var = tk.StringVar(value="")
        self.q_diag_ma_lbl = tk.Label(q_diag_inner, textvariable=self.q_diag_ma_var, font=(FONT_FAMILY, 8, "bold"), fg="#7CC4FF", bg=UI_SUBTLE, anchor="w")
        self.q_diag_ma_lbl.pack(fill="x", pady=(3, 0))

        q_adv_btns = tk.Frame(q_diag_inner, bg=UI_SUBTLE)
        q_adv_btns.pack(fill="x", pady=(8, 2))
        self.q_adv_apply_btn = self._button(q_adv_btns, "按此点位自动盯止损止盈", self._apply_tech_levels_to_plan, kind="primary", small=True, height=28)
        self.q_adv_apply_btn.pack(side="left")
        self._button(q_adv_btns, "纪律说明", lambda: self._open_selected_strict_exit(), kind="secondary", small=True, height=28).pack(side="left", padx=(8, 0))
        tk.Label(q_adv_btns, text="纯后台静默盯盘", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_SUBTLE).pack(side="right")

        self._build_plan_widgets()

        # 图表卡片
        chart_box = tk.Frame(root, bg=UI_CARD, padx=14)
        chart_box.pack(side="top", fill="both", expand=True)
        self.q_chart_box = chart_box
        chart_tabs = tk.Frame(chart_box, bg=UI_CARD)
        chart_tabs.pack(fill="x", pady=(0, 6))
        for mode, text in (("minute", "分时"), ("daily", "日K"), ("weekly", "周K"), ("monthly", "月K")):
            lbl = tk.Label(chart_tabs, text=f"  {text}  ", font=(FONT_FAMILY, 9, "bold"), bg=UI_SUBTLE, fg=UI_MUTED, padx=4, pady=4, cursor="hand2")
            lbl.pack(side="left", padx=(0 if mode == "minute" else 5, 0))
            lbl.bind("<Button-1>", lambda _e, m=mode: self._switch_chart_mode(m))
            self._chart_tab_labels[mode] = lbl
        self.ma_menu_lbl = tk.Label(chart_tabs, text="  均线:5/21/34/55 ▾  ", font=(FONT_FAMILY, 8, "bold"), bg=UI_SUBTLE, fg="#7CC4FF", padx=4, pady=3, cursor="hand2")
        self.ma_menu_lbl.pack(side="right", padx=(0, 8))
        self.ma_menu_lbl.bind("<Button-1>", self._open_ma_settings)
        self.q_plan_line_lbl = tk.Label(chart_tabs, text="策略线:开", font=(FONT_FAMILY, 8, "bold"), bg="#1B2A42", fg="#7CC4FF", padx=5, pady=3, cursor="hand2")
        self.q_plan_line_lbl.bind("<Button-1>", self._toggle_plan_overlay_on_chart)
        self.q_chart_hint_lbl = tk.Label(chart_tabs, text="", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_CARD, anchor="e")
        self.q_chart_hint_lbl.pack(side="right")

        chart_holder = tk.Frame(chart_box, bg="#0A1018", highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        chart_holder.pack(fill="both", expand=True)
        self.kline_chart = KlineChart(chart_holder, height=240)
        self.kline_chart.pack(fill="both", expand=True)


# ---------------- 个股操作策略（决策树） ----------------

    def _ensure_stock_plans_loaded(self) -> None:
        if hasattr(self, "_stock_plans"):
            return
        self.stock_plans_path = STOCK_PLANS_PATH
        self._stock_plans: dict[str, dict] = load_stock_plans(self.stock_plans_path)
        self._plan_bars_cache: dict[str, tuple] = {}
        self._plan_price_cache: dict[str, tuple] = {}
        self._plan_monitor_running = False
        self._plan_monitor_last_at = 0.0
        self._plan_last_draw_key = None
        self._plan_tree_cv = None

    def _get_plan_eval_for(self, secid: str, plan: dict | None = None) -> tuple[dict, dict]:
        self._ensure_stock_plans_loaded()
        if plan is None:
            plan = self._stock_plans.get(secid)
        cached = self._plan_bars_cache.get(secid)
        bars = cached[1] if cached else []
        if not bars:
            kc = getattr(self, "_kline_cache", {}).get(secid)
            if kc:
                bars = (kc[1] or {}).get("daily") or []
        price = None
        today_high = None
        q = (self.stocks or {}).get(secid) if hasattr(self, "stocks") else None
        if q is not None:
            price = q.price
            today_high = q.high
        pc = self._plan_price_cache.get(secid)
        if pc and time.monotonic() - pc[0] < 45:
            price = pc[1]
            if q is not None and q.high:
                today_high = max(q.high, pc[1])
            else:
                today_high = pc[1]
        if price is None and self.current_stock is not None and self.current_stock.secid == secid:
            price = self.current_stock.price
            today_high = self.current_stock.high or today_high
        return plan, evaluate_stock_plan(plan, bars, price, datetime.now(), today_high=today_high)

    def _build_plan_widgets(self) -> None:
        """构建右侧「操作策略」标签页与策略状态横条（只建一次控件，后续只更新文字/画布）。"""
        self._ensure_stock_plans_loaded()

        # 紧凑状态横条：有策略的股票在指标概览页也能一眼看到策略结论
        strip = tk.Frame(self.quote_view, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, bd=0, cursor="hand2")
        self.q_plan_strip = strip
        self.q_plan_strip_lbl = tk.Label(strip, text="", font=(FONT_FAMILY, 8, "bold"), fg="#7CC4FF", bg=UI_SUBTLE, anchor="w", padx=8, pady=5)
        self.q_plan_strip_lbl.pack(side="left", fill="x", expand=True)
        strip_hint = tk.Label(strip, text="详情 ▸", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_SUBTLE, padx=6)
        strip_hint.pack(side="right")
        for w in (strip, self.q_plan_strip_lbl, strip_hint):
            w.bind("<Button-1>", lambda _e: self._set_quote_grid_tab("plan"))

        wrap = tk.Frame(self.quote_view, bg=UI_CARD, padx=14)
        self.q_plan_wrap = wrap

        card = tk.Frame(wrap, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        card.pack(fill="x")
        self.q_plan_card = card

        top_row = tk.Frame(card, bg=UI_SUBTLE, padx=10, pady=6)
        top_row.pack(fill="x")
        self.q_plan_stock_lbl = tk.Label(top_row, text="操作策略", font=(FONT_FAMILY, 9, "bold"), fg=UI_TEXT, bg=UI_SUBTLE, anchor="w")
        self.q_plan_stock_lbl.pack(side="left")
        self._button(top_row, "编辑策略", self._open_selected_stock_plan_editor, kind="primary", small=True, height=26).pack(side="right")
        self.q_plan_strict_btn = self._button(top_row, "止损止盈", self._open_selected_strict_exit, kind="secondary", small=True, height=26)
        self.q_plan_strict_btn.pack(side="right", padx=(0, 6))

        self.q_plan_title_var = tk.StringVar(value="")
        self.q_plan_title_lbl = tk.Label(card, textvariable=self.q_plan_title_var, font=(FONT_FAMILY, 12, "bold"), fg="#7CC4FF", bg=UI_SUBTLE, anchor="w", padx=10, justify="left", wraplength=320)
        self.q_plan_title_lbl.pack(fill="x", pady=(0, 2))

        self.q_plan_detail_var = tk.StringVar(value="")
        tk.Label(card, textvariable=self.q_plan_detail_var, font=(FONT_FAMILY, 8), fg="#D5E0F0", bg=UI_SUBTLE, anchor="w", justify="left", padx=10, wraplength=330).pack(fill="x")

        self.q_plan_meta_var = tk.StringVar(value="")
        tk.Label(card, textvariable=self.q_plan_meta_var, font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_SUBTLE, anchor="w", padx=10).pack(fill="x", pady=(2, 6))

        # 执行操作行（确认减仓/保命线已执行 或 进入下一档）
        act_row = tk.Frame(card, bg=UI_SUBTLE, padx=10)
        act_row.pack(fill="x", pady=(0, 8))
        self.q_plan_exec_btn = self._button(act_row, "确认已执行减仓", self._mark_plan_executed, kind="danger", small=True, height=25)
        self.q_plan_exec_btn.pack(side="left")
        self.q_plan_next_btn = self._button(act_row, "进入下一档跟踪", self._advance_plan_level_manual, kind="secondary", small=True, height=25)
        self.q_plan_next_btn.pack(side="left", padx=(6, 0))
        self.q_plan_timeline_btn = self._button(act_row, "时间轴", self._open_selected_plan_timeline, kind="ghost", small=True, height=25)
        self.q_plan_timeline_btn.pack(side="right")

        # 决策树图
        self.q_plan_tree_cv = tk.Canvas(wrap, bg="#0F1621", height=334, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        self.q_plan_tree_cv.pack(fill="x", pady=(8, 0))
        self.q_plan_tree_cv.bind("<Configure>", lambda _e: self._redraw_plan_tree(force=True))

    def _sync_plan_overlay_to_chart(self) -> None:
        if not hasattr(self, "kline_chart") or not hasattr(self, "q_plan_line_lbl"):
            return
        self._ensure_stock_plans_loaded()
        quote = self.current_stock
        secid = quote.secid if quote is not None else None
        plan = self._stock_plans.get(secid) if secid else None
        has_active_plan = bool(
            plan and plan.get("enabled", True)
            and getattr(self, "_detail_mode", "quote") == "quote"
            and (quote is not None and quote.secid == secid)
        )
        show_flag = bool(getattr(self, "_plan_overlay_enabled", True))
        if has_active_plan:
            ov = build_plan_chart_overlay(plan)
            self.kline_chart.set_strategy_overlay(ov, show=show_flag)
            self.q_plan_line_lbl.configure(
                text="策略线:开" if show_flag else "策略线:关",
                bg="#1B2A42" if show_flag else UI_SUBTLE,
                fg="#7CC4FF" if show_flag else UI_MUTED,
            )
            if not self.q_plan_line_lbl.winfo_manager():
                self.q_plan_line_lbl.pack(side="right", before=self.ma_menu_lbl, padx=(0, 4))
        else:
            self.kline_chart.set_strategy_overlay(None, show=False)
            if self.q_plan_line_lbl.winfo_manager():
                self.q_plan_line_lbl.pack_forget()

    def _toggle_plan_overlay_on_chart(self, _event=None) -> None:
        self._plan_overlay_enabled = not bool(getattr(self, "_plan_overlay_enabled", True))
        self._sync_plan_overlay_to_chart()
        self._toast("K线图策略关键价位线已开启" if self._plan_overlay_enabled else "K线图策略关键价位线已隐藏")

    def _update_plan_strip(self, quote: StockQuote) -> None:
        if not hasattr(self, "q_plan_strip"):
            return
        self._ensure_stock_plans_loaded()
        plan = self._stock_plans.get(quote.secid)
        on_plan_tab = getattr(self, "_book_tab", "grid") == "plan"
        if plan and not on_plan_tab and getattr(self, "_detail_mode", "quote") == "quote":
            if not self.q_plan_strip.winfo_manager():
                self.q_plan_strip.pack(fill="x", before=self.q_chart_box, padx=14, pady=(0, 6))
            _p, res = self._get_plan_eval_for(quote.secid, plan)
            tone_col = {"info": "#7CC4FF", "ok": "#3DD68C", "warn": "#FFB020", "danger": "#FF4D5E"}.get(res["tone"], "#7CC4FF")
            short_detail = res["title"]
            self.q_plan_strip_lbl.configure(text=f"策略：{short_detail}  ·  {res['stage_text']}", fg=tone_col)
        elif self.q_plan_strip.winfo_manager():
            self.q_plan_strip.pack_forget()

    def _render_plan_panel(self) -> None:
        if not hasattr(self, "q_plan_wrap"):
            return
        self._ensure_stock_plans_loaded()
        quote = self.current_stock
        if quote is None or getattr(self, "_detail_mode", "quote") != "quote":
            self.q_plan_stock_lbl.configure(text="操作策略（请先在自选中选择股票）")
            self.q_plan_title_var.set("暂无标的")
            self.q_plan_detail_var.set("在左侧自选股列表点选一只股票后，即可为它绑定专属操作策略。")
            self.q_plan_meta_var.set("")
            self.q_plan_exec_btn.pack_forget()
            self.q_plan_next_btn.pack_forget()
            self._redraw_plan_tree(force=True, plan=None, res=None)
            return

        secid = quote.secid
        plan = self._stock_plans.get(secid)
        self.q_plan_stock_lbl.configure(text=f"操作策略 · {quote.name}（{quote.symbol}）")
        if plan is None:
            self.q_plan_title_var.set("尚未绑定操作策略")
            self.q_plan_title_lbl.configure(fg=UI_MUTED)
            self.q_plan_detail_var.set("点右上角「编辑策略」为该股建立决策树计划（可一键载入 159327 同款模板），绑定后自动按实时价与收盘价提示：躺平 / 减仓 / 继续持有 / 保命线。")
            self.q_plan_meta_var.set("后台静默监控：只在出现新动作信号时右下角轻提示，绝不弹窗打扰。")
            self.q_plan_exec_btn.pack_forget()
            self.q_plan_next_btn.pack_forget()
            self._redraw_plan_tree(force=True, plan=None, res=None)
            # 无策略时也异步准备K线，方便建策略后立刻出结果
            self._ensure_plan_bars_for([secid])
            return

        _p, res = self._get_plan_eval_for(secid, plan)
        tone_col = {"info": "#7CC4FF", "ok": "#3DD68C", "warn": "#FFB020", "danger": "#FF4D5E"}.get(res["tone"], "#7CC4FF")
        self.q_plan_title_var.set(res["title"])
        self.q_plan_title_lbl.configure(fg=tone_col)
        self.q_plan_detail_var.set(res["action_detail"])
        pos_now = res["pos_before"]
        if res.get("eff_stop"):
            self.q_plan_meta_var.set(f"{res['asof_label']}  ·  当前跟踪仓位 {pos_now:.0f}%  ·  动态防线 {res['eff_stop']:.3f}（严格模式）")
        else:
            self.q_plan_meta_var.set(f"{res['asof_label']}  ·  当前跟踪仓位 {pos_now:.0f}%  ·  保命线 {plan['stop_line']:.3f}")

        if res["code"] in PLAN_EXEC_CODES and not res.get("handled"):
            if res["code"] == "re_entry_signal":
                btn_txt = f"确认建仓 → 恢复 {res['pos_after']:.0f}%"
            elif res["code"] == "strict_stop":
                btn_txt = f"已执行清仓止损 → 调为 {res['pos_after']:.0f}%"
            elif res["code"] == "take_profit_tier":
                btn_txt = f"已执行止盈 → 调为 {res['pos_after']:.0f}%"
            else:
                btn_txt = f"已执行{ '砍仓' if res['code'] == 'stop_loss' else '减仓' } → 调为 {res['pos_after']:.0f}%"
            self.q_plan_exec_btn.configure(text=btn_txt)
            if not self.q_plan_exec_btn.winfo_manager():
                self.q_plan_exec_btn.pack(side="left")
        else:
            self.q_plan_exec_btn.pack_forget()

        if res.get("next_level_idx") is not None and res["code"] != "hold_confirm":
            NL = plan["levels"][res["next_level_idx"]]
            self.q_plan_next_btn.configure(text=f"切到下一档 {NL['zone_low']:.3f}")
            if not self.q_plan_next_btn.winfo_manager():
                self.q_plan_next_btn.pack(side="left", padx=(6, 0))
        else:
            self.q_plan_next_btn.pack_forget()

        self._redraw_plan_tree(force=False, plan=plan, res=res)
        self._ensure_plan_bars_for([secid])

    def _redraw_plan_tree(self, force: bool = False, plan=None, res=None) -> None:
        cv = getattr(self, "q_plan_tree_cv", None)
        if cv is None or not cv.winfo_exists():
            return
        quote = self.current_stock
        plan_eff = plan if plan is not None else (self._stock_plans.get(quote.secid) if quote and hasattr(self, "_stock_plans") else None)
        if plan_eff and isinstance(plan_eff.get("strict_exit"), dict) and plan_eff["strict_exit"].get("enabled"):
            if res is None and quote is not None and quote.secid == plan_eff.get("secid"):
                _pp, res = self._get_plan_eval_for(plan_eff["secid"], plan_eff)
            self._draw_strict_exit_tree(cv, plan_eff, res)
            return
        price = quote.price if quote is not None else None
        w = max(cv.winfo_width(), 320)
        key = (w, quote.secid if quote else None, price, id(plan), res.get("highlight_node") if res else None,
               res.get("consec_days") if res else None, res.get("code") if res else None,
               tuple((l["zone_low"], l["zone_high"], l["fallback_line"], l["confirm_price"], l["confirm_days"]) for l in plan["levels"]) if plan else None,
               plan.get("position_pct") if plan else None, plan.get("stop_line") if plan else None, plan.get("ref_low") if plan else None, plan.get("ref_high") if plan else None)
        if not force and key == self._plan_last_draw_key:
            return
        self._plan_last_draw_key = key

        cv.delete("all")
        bg = "#0F1621"
        cv.configure(bg=bg)
        if plan is None:
            cv.create_text(w / 2, 165, text="策略决策树预览\n保存策略后，这里会按你的参数画出决策树并高亮当前所在分支", font=(FONT_FAMILY, 9), fill=UI_MUTED, justify="center")
            return

        levels = plan["levels"]
        idx = int(res.get("level_idx", 0)) if res else 0
        idx = max(0, min(len(levels) - 1, idx))
        L = levels[idx]
        NL = levels[idx + 1] if idx + 1 < len(levels) else None
        zl, zh = L["zone_low"], L["zone_high"]
        fb, cp = L["fallback_line"], L["confirm_price"]
        cd = L["confirm_days"]
        pos = plan["position_pct"]
        red_ratio = plan.get("reduce_fraction", 1 / 3)
        pos_after = round(pos * (1 - red_ratio))
        stop_l = plan["stop_line"]
        ref_l, ref_h = plan.get("ref_low", 0), plan.get("ref_high", 0)
        hl = res.get("highlight_node", "") if res else ""

        tone_border = {"info": "#5B9BFF", "ok": "#3DD68C", "warn": "#FFB020", "danger": "#FF4D5E"}
        active_col = tone_border.get(res.get("tone", "info"), "#5B9BFF") if res else "#5B9BFF"
        spine = "#34455F"

        def box(x1, y1, x2, y2, title, sub, nid, base_outline="#2A3950", title_fg="#E8EEF7"):
            active = (nid == hl)
            outline = active_col if active else base_outline
            width = 2 if active else 1
            fill = "#1A2940" if active else "#172130"
            _plan_round_box(cv, x1, y1, x2, y2, r=7, fill=fill, outline=outline, width=width)
            if sub:
                cv.create_text(x1 + 10, y1 + 13, text=title, font=(FONT_FAMILY, 9, "bold"), fill=title_fg, anchor="w")
                cv.create_text(x1 + 10, y2 - 11, text=sub, font=(FONT_FAMILY, 8), fill="#94A5BD", anchor="w")
            else:
                cv.create_text(x1 + 10, (y1 + y2) / 2, text=title, font=(FONT_FAMILY, 9, "bold"), fill=title_fg, anchor="w")
            if active:
                cv.create_text(x2 - 10, y1 + 12, text="▶ 当前", font=(FONT_FAMILY, 7, "bold"), fill=active_col, anchor="ne")

        # 顶部现价根节点
        cur_txt = f"{price:.3f}" if price is not None else "—"
        _plan_round_box(cv, 10, 8, w - 10, 40, r=7, fill="#1B2A42", outline="#3B82F6", width=1)
        cv.create_text(20, 24, text=f"现价 {cur_txt}", font=(MONO_FAMILY, 10, "bold"), fill="#FFFFFF", anchor="w")
        cv.create_text(w - 20, 24, text=f"参考区 {ref_l:.3f}–{ref_h:.3f}   当前跟踪第{idx + 1}档", font=(FONT_FAMILY, 8), fill="#9DB4D6", anchor="e")

        # 左侧主树干与横向分支线
        box(34, 50, w - 10, 88, f"不反抽（未站上 {zl:.3f}）→ 躺平不动", "未到位不操作、不补仓，继续观察", "flat")
        box(34, 98, w - 10, 132, f"反抽到 {zl:.3f}–{zh:.3f} 区间", None, "zone_cur", title_fg="#7CC4FF")

        # 第2层子分支（从 zone_cur 向下）
        box(54, 142, w - 10, 182, f"收盘站不住 / 次日掉回 {fb:.3f} → 减 {red_ratio*100:.0f}%", f"仓位变化 {pos:.0f}% → {pos_after:.0f}%", "reduce_cur", base_outline="#4A3525", title_fg="#FFB020")
        box(54, 190, w - 10, 230, f"连续 {cd} 天收盘 ≥ {cp:.3f} → 继续持有", f"已满足 {res.get('consec_days', 0) if res else 0}/{cd} 天，站稳留", "hold_cur", base_outline="#25423A", title_fg="#3DD68C")

        if NL is not None:
            next_txt = f"再冲 {NL['zone_low']:.3f}–{NL['zone_high']:.3f}：站稳留、站不住减"
            next_sub = f"下一档回落线 {NL['fallback_line']:.3f} · 同样逻辑滚动"
        else:
            next_txt = "已到最后一档：后续站稳留、破线减"
            next_sub = f"继续盯回落线 {fb:.3f}"
        box(74, 238, w - 10, 274, next_txt, next_sub, "next_zone", title_fg="#C7D3E3")

        box(34, 286, w - 10, 328, f"破 {stop_l:.3f} 收盘不回 → 底仓砍 {plan.get('stop_cut_ratio', 1/3)*100:.0f}%", "保命线优先 · 不走「观察」流程，收盘确认直接执行", "stop", base_outline="#5A2632", title_fg="#FF6B7A")

        # 连接线（主树干 x=20 从根节点底边向下，子树干 x=40，次干 x=62）
        cv.create_line(20, 40, 20, 307, fill=spine, width=2)
        for yc in (69, 115, 307):
            cv.create_line(20, yc, 34, yc, fill=spine, width=2)
        cv.create_line(40, 132, 40, 210, fill=spine, width=1)
        cv.create_line(40, 162, 54, 162, fill=spine, width=1)
        cv.create_line(40, 210, 54, 210, fill=spine, width=1)
        cv.create_line(62, 230, 62, 256, fill=spine, width=1)
        cv.create_line(62, 256, 74, 256, fill=spine, width=1)

    def _draw_strict_exit_tree(self, cv, plan: dict, res: dict | None) -> None:
        """严格止损止盈模式：价格阶梯图（止盈线/成本线/现价/动态防线/硬止损）+ 当前状态卡。"""
        try:
            se = sanitize_strict_exit(plan.get("strict_exit") or {}, plan)
            cv.delete("all")
            bg = "#0F1621"
            cv.configure(bg=bg)
            w = max(cv.winfo_width(), 320)
            sid = plan.get("secid", "")
            quote = self.current_stock if (self.current_stock and self.current_stock.secid == sid) else None
            price = quote.price if quote is not None else None
            pc = self._plan_price_cache.get(sid)
            if pc and time.monotonic() - pc[0] < 60:
                price = pc[1]
            entry = float(se.get("entry_price") or 0)
            if price is None or price <= 0:
                price = entry or 1.0
            pos = float(plan.get("position_pct", se.get("initial_position_pct", 60)) or 0)
            eff_stop = float((res or {}).get("eff_stop") or compute_strict_effective_stop(se, float(se.get("peak_close") or entry))[0] or 0)

            # 顶部现价条
            _plan_round_box(cv, 10, 8, w - 10, 38, r=7, fill="#1B2A42", outline="#3B82F6", width=1)
            cv.create_text(20, 23, text=f"现价 {price:.3f}", font=(MONO_FAMILY, 11, "bold"), fill="#FFFFFF", anchor="w")
            cv.create_text(w - 18, 23, text=f"跟踪仓位 {pos:.0f}%  ·  成本基准 {entry:.3f}", font=(FONT_FAMILY, 8, "bold"), fill="#9DB4D6", anchor="e")

            # 收集阶梯线（过滤太偏离现价的项，避免压扁主区间）
            items = []
            hs = float(se.get("hard_stop") or 0)
            tps = list(se.get("tp_levels") or [])
            cand_vals = [entry, hs, eff_stop, price] + [float(x["price"]) for x in tps if not x.get("done")]
            cmin, cmax = min(cand_vals), max(cand_vals)
            lo_lim, hi_lim = price * 0.88, price * 1.16
            for i, lv in enumerate(tps):
                pr = float(lv["price"])
                if lo_lim <= pr <= hi_lim:
                    done = bool(lv.get("done"))
                    items.append((pr, f"T{i+1}止盈 {pr:.3f} {'(已减)' if done else '减'+format(lv['cut'], '.0f')+'点'}", "#3E6E5C" if done else "#3DD68C", (4, 2)))
            if entry > 0 and lo_lim <= entry <= hi_lim:
                items.append((entry, f"成本基准 {entry:.3f}", "#7CC4FF", (3, 2)))
            if hs > 0:
                items.append((hs, f"硬止损 {hs:.3f}", "#FF4D5E", (5, 2)))
            if eff_stop > 0 and abs(eff_stop - hs) > max(0.0006, price * 0.0008):
                items.append((eff_stop, f"动态防线 {eff_stop:.3f}", "#F5B544", (2, 2)))
            items.append((price, f"现价 {price:.3f}", "#FFFFFF", None))

            vals = [it[0] for it in items]
            pmin, pmax = min(vals + [entry or price]) * 0.985, max(vals + [entry or price]) * 1.015
            span = max(pmax - pmin, 1e-6)
            y_top, y_bot = 62.0, 222.0

            def y_of(pval):
                return y_top + (pmax - pval) / span * (y_bot - y_top)

            # 按 y 排序并错开文字标签，避免重叠
            items.sort(key=lambda it: y_of(it[0]))
            label_ys = []
            for it in items:
                ly = y_of(it[0])
                label_y = ly - 4
                if label_ys and label_y < label_ys[-1] + 16:
                    label_y = label_ys[-1] + 16
                label_ys.append(label_y)
            # 若整体下移超出底部则向上回收
            overflow = label_ys[-1] - (y_bot - 4) if label_ys else 0
            if overflow > 0:
                label_ys = [max(y_top - 12, ly - overflow) for ly in label_ys]

            for (pval, label, col, dash), label_y in zip(items, label_ys):
                ly = y_of(pval)
                cv.create_line(14, ly, w - 14, ly, fill=col if dash is None else "#3A4A63", width=2 if dash is None else 1, dash=dash)
                cv.create_oval(10, ly - 2.5, 15, ly + 2.5, fill=col, outline="")
                cv.create_text(22, label_y, text=label, font=(FONT_FAMILY, 8, "bold"), fill=col, anchor="w")

            # 底部状态卡
            tone_col = {"info": "#7CC4FF", "ok": "#3DD68C", "warn": "#FFB020", "danger": "#FF4D5E"}.get((res or {}).get("tone", "info"), "#7CC4FF")
            _plan_round_box(cv, 10, 236, w - 10, 326, r=7, fill="#172130", outline=tone_col, width=1)
            title_txt = (res or {}).get("title") or f"持仓守护 · 止损 {hs:.3f} / 止盈 {tps[0]['price']:.3f}" if tps else ((res or {}).get("title") or "严格止损止盈运行中")
            cv.create_text(20, 246, text=title_txt, width=w - 40, anchor="nw", font=(FONT_FAMILY, 9, "bold"), fill=tone_col)
            detail = str((res or {}).get("action_detail") or f"收盘跌破防线 {eff_stop:.3f} 全部清仓；触及止盈目标分批落袋。").replace("\n", " ")
            cv.create_text(20, 273, text=detail, width=w - 38, anchor="nw", font=(FONT_FAMILY, 8), fill="#C7D3E3")
            rule_txt = "铁律：收盘破动态防线清剩余 · 止盈到价减一档 · 点「确认已执行」同步仓位"
            cv.create_text(20, 316, text=rule_txt, font=(FONT_FAMILY, 7, "bold"), fill="#8FA3C2", anchor="w")
        except Exception:
            pass

    def _open_selected_strict_exit(self, secid: str | None = None) -> None:
        """非模态止损止盈纪律说明窗口：只展示点位与开关，不搞复杂参数表单，不弹系统对话框。"""
        target = secid or (self.current_stock.secid if self.current_stock else "") or getattr(self, "_diag_view_secid", "")
        if not target:
            self._toast("请先选择一只股票")
            return
        self._ensure_stock_plans_loaded()
        win = getattr(self, "_strict_exit_win", None)
        alive = False
        if win is not None:
            try:
                alive = bool(win.winfo_exists())
            except tk.TclError:
                alive = False
        if alive:
            self._strict_exit_win_secid = target
            self._refresh_strict_exit_win()
            try:
                win.deiconify()
                win.lift()
            except tk.TclError:
                pass
            return

        win = tk.Toplevel(self)
        self._strict_exit_win = win
        self._strict_exit_win_secid = target
        win.title("止损止盈自动纪律")
        win.geometry("600x560")
        win.minsize(540, 500)
        win.configure(bg=UI_BG)
        try:
            win.transient(self)
        except tk.TclError:
            pass

        def on_close():
            self._strict_exit_win = None
            try:
                win.destroy()
            except tk.TclError:
                pass

        win.protocol("WM_DELETE_WINDOW", on_close)
        self._strict_win_title_var = tk.StringVar(value="")
        tk.Label(win, textvariable=self._strict_win_title_var, font=(FONT_FAMILY, 13, "bold"), fg=UI_TEXT, bg=UI_BG, anchor="w", padx=18).pack(fill="x", pady=(14, 4))
        self._strict_win_status_var = tk.StringVar(value="")
        self._strict_win_status_lbl = tk.Label(win, textvariable=self._strict_win_status_var, font=(FONT_FAMILY, 9), fg="#7CC4FF", bg=UI_BG, anchor="w", justify="left", wraplength=560, padx=18)
        self._strict_win_status_lbl.pack(fill="x")

        card = tk.Frame(win, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        card.pack(fill="both", expand=True, padx=16, pady=10)
        self._strict_win_body_var = tk.StringVar(value="")
        tk.Label(card, textvariable=self._strict_win_body_var, font=(MONO_FAMILY, 10), fg="#E8EEF7", bg=UI_SUBTLE, anchor="nw", justify="left", wraplength=540, padx=14, pady=12).pack(fill="both", expand=True)

        cost_row = tk.Frame(win, bg=UI_BG)
        cost_row.pack(fill="x", padx=18, pady=(0, 6))
        tk.Label(cost_row, text="成本基准修正：", font=(FONT_FAMILY, 9, "bold"), fg=UI_TEXT, bg=UI_BG).pack(side="left")
        self._strict_cost_var = tk.StringVar(value="")
        tk.Entry(cost_row, textvariable=self._strict_cost_var, width=12, bg="#101925", fg=UI_TEXT, insertbackground=UI_TEXT, relief="flat", font=(MONO_FAMILY, 10)).pack(side="left", ipady=4, padx=(0, 8))
        self._button(cost_row, "更新成本价", self._update_strict_cost_basis, kind="secondary", small=True).pack(side="left")
        tk.Label(cost_row, text="默认取启用时现价，可改成你的真实持仓成本", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_BG).pack(side="left", padx=(10, 0))

        btn_row = tk.Frame(win, bg=UI_BG)
        btn_row.pack(fill="x", padx=16, pady=(4, 14))
        self._button(btn_row, "重新应用最新技术点位", lambda: self._strict_reapply_advice(), kind="primary", small=True).pack(side="left")
        self._strict_toggle_btn = self._button(btn_row, "停用严格止损止盈", self._strict_toggle_enabled, kind="secondary", small=True)
        self._strict_toggle_btn.pack(side="left", padx=(8, 0))
        self._button(btn_row, "关闭", on_close, kind="ghost", small=True).pack(side="right")
        self._refresh_strict_exit_win()

    def _refresh_strict_exit_win(self) -> None:
        win = getattr(self, "_strict_exit_win", None)
        if win is None:
            return
        try:
            if not win.winfo_exists():
                return
        except tk.TclError:
            return
        sid = getattr(self, "_strict_exit_win_secid", "")
        self._ensure_stock_plans_loaded()
        plan = self._stock_plans.get(sid)
        q = (self.stocks or {}).get(sid)
        name = (q.name if q else None) or (plan.get("name") if plan else None) or sid.split(".")[-1]
        sym = (q.symbol if q else None) or sid.split(".")[-1]
        se = (plan or {}).get("strict_exit")
        enabled = isinstance(se, dict) and bool(se.get("enabled"))
        self._strict_win_title_var.set(f"{name}（{sym}）· 严格止损止盈纪律")
        if plan and isinstance(se, dict):
            se_s = sanitize_strict_exit(se, plan)
            self._strict_cost_sid = sid
            self._strict_cost_var.set(f"{se_s['entry_price']:.4f}".rstrip("0").rstrip("."))
            _p, res = self._get_plan_eval_for(sid, plan)
            tp_lines = []
            for i, lv in enumerate(se_s["tp_levels"]):
                st = "已执行落袋" if lv.get("done") else f"触及减 {lv['cut']:.1f} 个百分点"
                tp_lines.append(f"  止盈 T{i+1}：{lv['price']:.4f}   →  {st}")
            state_txt = "【运行中】后台静默盯盘，触发条件时记录提醒，绝不弹窗。" if enabled else "【已暂停】当前该股运行原操作策略树（点下方按钮可重新开启严格止损止盈）。"
            body = (
                f"{state_txt}\n\n"
                f"成本基准价：{se_s['entry_price']:.4f}     初始跟踪仓位：{se_s['initial_position_pct']:.0f}%     当前跟踪仓位：{plan.get('position_pct', 0):.0f}%\n"
                f"硬止损清仓线：{se_s['hard_stop']:.4f}（收盘跌破即清仓剩余全部仓位）\n"
                f"当前动态防线：{(res or {}).get('eff_stop', se_s['hard_stop']):.4f}（含浮盈保本线、移动止盈回撤线自动上移）\n\n"
                "分批止盈计划：\n" + ("\n".join(tp_lines) if tp_lines else "  未设固定止盈档，由移动止盈线守护") + "\n\n"
                f"空仓后再入场参考：收盘重新站上 {se_s['re_entry_price']:.4f} 可提示恢复仓位\n"
                f"保本启动线：浮盈 ≥ {se_s['breakeven_pct']:.1f}% 后跌回成本即保本离场\n"
                f"移动止盈规则：浮盈 ≥ {se_s['trail_start_pct']:.1f}% 后启动，收盘自最高点回撤 {se_s['trail_dd_pct']:.1f}% 清仓\n\n"
                f"当前信号：{(res or {}).get('title', '--')}"
            )
            self._strict_win_body_var.set(body)
            self._strict_win_status_var.set("提示：止损止盈以日K收盘价确认为准；执行买卖后点策略面板「已执行」同步跟踪仓位。技术指标仅供参考，不构成投资建议。")
            self._strict_win_status_lbl.configure(fg="#8FA3C2")
            try:
                self._strict_toggle_btn.configure(text="停用严格止损止盈（恢复原策略树）" if enabled else "启用严格止损止盈")
            except tk.TclError:
                pass
        else:
            self._strict_win_body_var.set(
                "该股当前还未开启严格止损止盈盯盘。\n\n"
                "点击下方「重新应用最新技术点位」，系统会根据该股最新日K线的趋势、量能、支撑位、压力位和波动率（ATR），\n"
                "自动算出止损点与两档止盈目标并开启后台盯盘，无需你手动计算参数。\n\n"
                "如果你只是想用原来的操作策略树（如 159327 区间反抽策略），直接关闭本窗口即可。"
            )
            self._strict_win_status_var.set("严格模式与原策略树互斥显示，停用严格模式后原策略树参数与信号完整保留。")
            self._strict_win_status_lbl.configure(fg="#8FA3C2")
            try:
                self._strict_toggle_btn.configure(text="启用严格止损止盈")
            except tk.TclError:
                pass

    def _strict_reapply_advice(self) -> None:
        sid = getattr(self, "_strict_exit_win_secid", "")
        self._apply_tech_levels_to_plan(sid, switch_tab=False, silent_panel=True)
        self._refresh_strict_exit_win()

    def _update_strict_cost_basis(self) -> None:
        sid = getattr(self, "_strict_exit_win_secid", "")
        self._ensure_stock_plans_loaded()
        plan = self._stock_plans.get(sid)
        if not plan or not isinstance(plan.get("strict_exit"), dict):
            self._strict_win_status_var.set("该股尚未启用严格止损止盈，请先点「重新应用最新技术点位」。")
            self._strict_win_status_lbl.configure(fg="#FFB020")
            return
        try:
            new_cost = float(self._strict_cost_var.get().strip())
        except ValueError:
            new_cost = 0.0
        if new_cost <= 0:
            self._strict_win_status_var.set("成本价填写无效，请输入大于 0 的数字。")
            self._strict_win_status_lbl.configure(fg="#FFB020")
            return
        se = sanitize_strict_exit(plan["strict_exit"], plan)
        if se["hard_stop"] >= new_cost:
            self._strict_win_status_var.set(f"硬止损 {se['hard_stop']:.4f} 高于新成本 {new_cost:.4f}，请先「重新应用最新技术点位」或修正成本价。")
            self._strict_win_status_lbl.configure(fg="#FFB020")
            return
        se["entry_price"] = round(new_cost, 4)
        plan["strict_exit"] = se
        save_stock_plans(self.stock_plans_path, self._stock_plans)
        self._strict_win_status_var.set(f"已将成本基准更新为 {new_cost:.4f}，保本线与移动止盈线已按新成本重算。")
        self._strict_win_status_lbl.configure(fg="#3DD68C")
        self._refresh_strict_exit_win_after_cost()

    def _refresh_strict_exit_win_after_cost(self) -> None:
        cost_txt = self._strict_cost_var.get()
        self._refresh_strict_exit_win()
        self._strict_cost_var.set(cost_txt)
        if self.current_stock is not None and self.current_stock.secid == getattr(self, "_strict_exit_win_secid", ""):
            self._render_plan_panel()
            self._sync_plan_overlay_to_chart()

    def _strict_toggle_enabled(self) -> None:
        sid = getattr(self, "_strict_exit_win_secid", "")
        self._ensure_stock_plans_loaded()
        plan = self._stock_plans.get(sid)
        if plan is None:
            self._strict_reapply_advice()
            return
        se = plan.get("strict_exit")
        if isinstance(se, dict) and se.get("enabled"):
            se["enabled"] = False
            plan["strict_exit"] = se
            save_stock_plans(self.stock_plans_path, self._stock_plans)
            self._toast(f"{plan.get('symbol', '')} 已停用严格止损止盈，恢复原策略树逻辑")
        else:
            if isinstance(se, dict):
                se["enabled"] = True
            else:
                q = (self.stocks or {}).get(sid)
                se = make_default_strict_exit(plan, q.price if q else None)
            plan["strict_exit"] = se
            plan["enabled"] = True
            save_stock_plans(self.stock_plans_path, self._stock_plans)
            self._toast(f"{plan.get('symbol', '')} 已开启严格止损止盈盯盘")
        self._refresh_strict_exit_win()
        if self.current_stock is not None and self.current_stock.secid == sid:
            self._render_plan_panel()
            self._update_plan_strip(self.current_stock)
            self._sync_plan_overlay_to_chart()

    def _apply_tech_levels_to_plan(self, secid: str | None = None, switch_tab: bool = True, silent_panel: bool = False, _attempt: int = 0) -> bool:
        """一键把最新技术诊断点位写入该股的严格止损止盈并保存（静默后台执行，不弹窗）。"""
        sid = secid if isinstance(secid, str) and secid else (self.current_stock.secid if self.current_stock else "")
        if not sid:
            self._toast("请先选择一只股票再启用技术点位止损止盈")
            return False
        self._ensure_stock_plans_loaded()
        cached = self._diag_cache.get(sid)
        diag = cached[1] if cached else None
        q = (self.stocks or {}).get(sid)
        live_p = q.price if q is not None else None
        if not diag or diag.get("insufficient"):
            if _attempt >= 5:
                self._toast(f"{sid.split('.')[-1]} K线数据暂未就绪，请稍后再点一次")
                return False
            if _attempt == 0:
                self._toast(f"正在计算 {sid.split('.')[-1]} 技术点位，稍后自动开启盯盘…")
            try:
                self._ensure_diagnosis(sid, force=True)
                jobs = getattr(self, "_strict_apply_jobs", None)
                if jobs is None:
                    jobs = self._strict_apply_jobs = {}
                old = jobs.get(sid)
                if old is not None:
                    try:
                        self.after_cancel(old)
                    except Exception:
                        pass
                jobs[sid] = self.after(1600, lambda: self._apply_tech_levels_to_plan(sid, switch_tab, silent_panel, _attempt + 1))
            except Exception:
                pass
            return False

        if not isinstance(live_p, (int, float)) or live_p <= 0:
            live_p = (diag.get("levels") or {}).get("price")
        advice = build_trade_advice(diag, live_p)
        if not advice.get("available"):
            self._toast("该股技术点位计算失败，请稍后重试")
            return False

        plan = self._stock_plans.get(sid)
        if plan is None:
            name = (q.name if q and q.name else sid.split(".")[-1])
            plan = make_default_stock_plan(sid, name, live_p)
            self._stock_plans[sid] = plan
        plan["enabled"] = True
        se = build_strict_from_advice(plan, advice, live_p)
        plan["strict_exit"] = se
        plan["position_pct"] = se["initial_position_pct"]
        plan["handled_sig_key"] = ""
        plan["last_notified_sig_key"] = ""
        plan["active_level"] = 0
        plan.pop("closed_at", None)
        plan.pop("closed_reason", None)
        save_stock_plans(self.stock_plans_path, self._stock_plans)
        try:
            self._record_plan_timeline(
                plan, "strict_apply", "stage",
                f"启用技术点位止损止盈：止损 {se['hard_stop']:.3f} / 止盈 {se['tp_levels'][0]['price'] if se['tp_levels'] else 0:.3f}",
                f"依据技术诊断（{advice['action_label']}）自动设置硬止损 {se['hard_stop']:.4f}、止盈目标 " +
                " / ".join(f"{x['price']:.4f}" for x in se["tp_levels"]) + f"，初始跟踪仓位 {se['initial_position_pct']:.0f}%。原策略树参数保留，停用严格模式即可恢复。",
                live_p, f"strict_apply:{int(time.time() * 1000)}",
            )
            save_stock_plans(self.stock_plans_path, self._stock_plans)
        except Exception:
            pass

        if not silent_panel:
            self._toast(f"{plan.get('symbol', '')} 已开启自动止损止盈：止损 {se['hard_stop']:.3f}，止盈 {se['tp_levels'][0]['price'] if se['tp_levels'] else 0:.3f}（K线图已画线）")
        if self.current_stock is not None and self.current_stock.secid == sid:
            try:
                self._render_plan_panel()
                self._update_plan_strip(self.current_stock)
                self._sync_plan_overlay_to_chart()
                if switch_tab:
                    self._set_quote_grid_tab("plan")
            except tk.TclError:
                pass
        self._update_plan_overview_badge()
        return True


    def _ensure_plan_bars_for(self, secids: list[str]) -> None:
        self._ensure_stock_plans_loaded()
        need = []
        now = time.monotonic()
        for sid in secids:
            ent = self._plan_bars_cache.get(sid)
            if (not ent or now - ent[0] > 55) and sid not in getattr(self, "_plan_k_inflight", set()):
                need.append(sid)
        if not need:
            return
        if not hasattr(self, "_plan_k_inflight"):
            self._plan_k_inflight = set()
        self._plan_k_inflight.update(need)
        import stock_client

        def worker():
            out = {}
            for sid in need:
                try:
                    d = stock_client.fetch_kline_data(sid, 60, 6, include_periods=False)
                    out[sid] = d.get("daily") or []
                except Exception:
                    pass
            def done():
                for sid in need:
                    self._plan_k_inflight.discard(sid)
                if self.closed:
                    return
                for sid, bars in out.items():
                    if bars:
                        self._plan_bars_cache[sid] = (time.monotonic(), bars)
                self._update_plan_strip(self.current_stock) if self.current_stock is not None else None
                if getattr(self, "_book_tab", "") == "plan":
                    self._render_plan_panel()
            try:
                self.after(0, done)
            except (tk.TclError, RuntimeError):
                pass
        threading.Thread(target=worker, daemon=True).start()

    def _stock_plan_tick(self) -> None:
        if self.closed:
            return
        self._ensure_stock_plans_loaded()
        enabled_sids = [sid for sid, p in self._stock_plans.items() if p.get("enabled", True)]
        if not enabled_sids:
            return
        now = time.monotonic()
        if now - self._plan_monitor_last_at < 25 or self._plan_monitor_running:
            return
        self._plan_monitor_last_at = now
        self._plan_monitor_running = True
        import stock_client

        def worker():
            out = {}
            try:
                qs = stock_client._fetch_tencent_quotes(enabled_sids, 6) or {}
            except Exception:
                qs = {}
            for sid in enabled_sids:
                try:
                    d = stock_client.fetch_kline_data(sid, 60, 6, include_periods=False)
                    bars = d.get("daily") or []
                except Exception:
                    bars = []
                q = qs.get(sid)
                out[sid] = (q.price if q is not None and q.price is not None else None, q.high if q is not None else None, bars)
            def done():
                self._plan_monitor_running = False
                if self.closed:
                    return
                self._apply_plan_monitor_results(out)
            try:
                self.after(0, done)
            except (tk.TclError, RuntimeError):
                pass
        threading.Thread(target=worker, daemon=True).start()

    def _apply_plan_monitor_results(self, results: dict) -> None:
        self._ensure_stock_plans_loaded()
        changed = False
        to_notify = []
        today_str = datetime.now().strftime("%Y-%m-%d")
        for sid, (price, thi, bars) in results.items():
            plan = self._stock_plans.get(sid)
            if plan is None:
                continue
            if bars:
                self._plan_bars_cache[sid] = (time.monotonic(), bars)
            if price is not None:
                self._plan_price_cache[sid] = (time.monotonic(), price)
            res = evaluate_stock_plan(plan, bars, price, datetime.now(), today_high=thi)
            se_p = plan.get("strict_exit")
            if isinstance(se_p, dict) and se_p.get("enabled") and res.get("peak_close"):
                pk = float(res["peak_close"])
                if pk > float(se_p.get("peak_close") or 0) + 1e-9:
                    se_p["peak_close"] = round(pk, 4)
                    changed = True
                if not se_p.get("position_since") and plan.get("position_pct", 0) > 0:
                    se_p["position_since"] = today_str
                    changed = True
            # 站稳确认且按收盘价确认后，自动推进到下一档跟踪
            if res["code"] == "hold_confirm" and not res["is_intraday_preview"] and res.get("next_level_idx") is not None:
                if plan.get("active_level") != res["next_level_idx"]:
                    nxt_lv = int(res["next_level_idx"])
                    plan["active_level"] = nxt_lv
                    changed = True
                    if self._record_plan_timeline(
                        plan, "level_up", "stage",
                        f"档位自动推进：进入第{nxt_lv + 1}档跟踪",
                        "站稳确认信号触发，系统自动把跟踪档位推进到下一档反抽区间",
                        price, f"auto_lv:{nxt_lv}:{today_str}",
                    ):
                        changed = True
                    res = evaluate_stock_plan(plan, bars, price, datetime.now(), today_high=thi)
            code = res["code"]
            detail = str(res.get("action_detail") or "")
            if code in PLAN_NOTIFY_CODES:
                nkey = res["sig_key"]
                if plan.get("last_notified_sig_key") != nkey and plan.get("handled_sig_key") != nkey:
                    plan["last_notified_sig_key"] = nkey
                    changed = True
                    to_notify.append((plan.get("symbol") or sid, res["title"], code))
                if self._record_plan_timeline(
                    plan, code, "signal", res["title"],
                    (detail + "｜" if detail else "") + f"阶段：{res.get('stage_text', '')}",
                    price, f"sig:{res['sig_key']}",
                ):
                    changed = True
            elif code in PLAN_WARN_CODES:
                if self._record_plan_timeline(
                    plan, code, "warn", res["title"],
                    (detail + "｜" if detail else "") + "盘中预警，仅提示不弹窗，需收盘确认",
                    price, f"warn:{code}:{today_str}",
                ):
                    changed = True
            elif code == "rebound_watch":
                if self._record_plan_timeline(
                    plan, code, "stage", res["title"],
                    (detail + "｜" if detail else "") + f"进入反抽跟踪，连续站稳 {res.get('consec_days', 0)} 天",
                    price, f"stage:watch:{res.get('consec_days', 0)}:{today_str}",
                ):
                    changed = True
            elif code in ("flat", "strict_hold", "plan_closed"):
                hist = plan.get("history") or []
                last_code = str(hist[-1].get("code") or "") if hist else ""
                if hist and last_code not in ("flat", "strict_hold", "plan_closed", "executed", "level_up"):
                    if self._record_plan_timeline(
                        plan, code, "stage", res["title"],
                        detail or "状态切换观察",
                        price, f"stage:{code}:{today_str}:{last_code}",
                    ):
                        changed = True
        if changed:
            save_stock_plans(self.stock_plans_path, self._stock_plans)
        if to_notify:
            first = to_notify[0]
            msg = f"{first[0]} 策略提示：{first[1]}" + (f"（等 {len(to_notify)} 条新信号）" if len(to_notify) > 1 else "")
            self._toast(msg)
            if any(c in PLAN_ALARM_CODES for _s, _t, c in to_notify):
                if getattr(self, "alert_sound_var", None) and self.alert_sound_var.get():
                    try:
                        self.bell()
                    except Exception:
                        pass
        self._sync_mini_plan_bar()
        self._refresh_plan_timeline_window()
        self._update_plan_overview_badge()
        if self._is_plan_overview_visible():
            self._render_plan_overview()
        if self.current_stock is not None:
            self._update_plan_strip(self.current_stock)
            self._sync_plan_overlay_to_chart()
            if getattr(self, "_book_tab", "") == "plan" and self.current_stock.secid in self._stock_plans:
                self._render_plan_panel()

    def _execute_plan_signal(self, secid: str, source_label: str) -> bool:
        """统一的信号执行入口：按 res['pos_after'] 同步跟踪仓位，并处理止盈档完成/重新建仓重置。"""
        self._ensure_stock_plans_loaded()
        plan = self._stock_plans.get(secid)
        if not plan:
            return False
        _p, res = self._get_plan_eval_for(secid, plan)
        if res["code"] not in PLAN_EXEC_CODES or res.get("handled"):
            self._toast(f"{plan.get('symbol', '')} 当前没有待执行的策略信号")
            return False
        new_pos = float(res["pos_after"])
        old_pos = float(res.get("pos_before") if res.get("pos_before") is not None else new_pos)
        cur_price = self._get_plan_current_price(secid)[0]
        today_str = datetime.now().strftime("%Y-%m-%d")
        se = plan.get("strict_exit")
        if isinstance(se, dict) and se.get("enabled"):
            se_s = sanitize_strict_exit(se, plan)
            if res["code"] == "take_profit_tier":
                tp_i = res.get("tp_index")
                if tp_i is None:
                    # 按触发价匹配未完成的止盈档
                    for idx, lv in enumerate(se_s["tp_levels"]):
                        if not lv.get("done") and abs(lv["price"] - float(res.get("next_tp_price") or 0)) < 1e-3:
                            tp_i = idx
                            break
                if tp_i is not None and 0 <= int(tp_i) < len(se_s["tp_levels"]):
                    se_s["tp_levels"][int(tp_i)]["done"] = True
            elif res["code"] == "re_entry_signal":
                for lv in se_s["tp_levels"]:
                    lv["done"] = False
                se_s["position_since"] = today_str
                se_s["peak_close"] = round(cur_price or float(res["pos_after"]), 4)
            if new_pos <= 0:
                se_s["peak_close"] = float(se_s.get("peak_close") or 0)
            plan["strict_exit"] = se_s

        plan["position_pct"] = new_pos
        plan["handled_sig_key"] = res["sig_key"]
        plan["last_notified_sig_key"] = res["sig_key"]
        plan["active_level"] = 0
        if new_pos <= 0:
            plan["closed_at"] = today_str
            plan["closed_reason"] = res.get("title", "")

        tag_word = "重新建仓" if res["code"] == "re_entry_signal" else ("止盈" if res["code"] == "take_profit_tier" else ("止损清仓" if res["code"] == "strict_stop" and new_pos <= 0 else "减仓"))
        self._record_plan_timeline(
            plan, "executed", "exec",
            f"手动确认已执行（{tag_word}）：仓位 {old_pos:.0f}%→{new_pos:.0f}%" + ("，进入空仓观望" if new_pos <= 0 else ""),
            f"在{source_label}确认执行「{res.get('title', '')}」，跟踪仓位由 {old_pos:.0f}% 调整为 {new_pos:.0f}%",
            cur_price, f"exec:{res.get('sig_key', '')}:{int(time.time() * 1000)}",
        )
        save_stock_plans(self.stock_plans_path, self._stock_plans)
        self._toast(f"{plan.get('symbol', '')} 已记录执行：跟踪仓位 {old_pos:.0f}% → {new_pos:.0f}%")
        self._sync_mini_plan_bar()
        self._update_plan_overview_badge()
        self._render_plan_overview()
        self._refresh_plan_timeline_window()
        if self.current_stock is not None and self.current_stock.secid == secid:
            self._render_plan_panel()
            self._update_plan_strip(self.current_stock)
            self._sync_plan_overlay_to_chart()
        return True

    def _mark_plan_executed(self) -> None:
        quote = self.current_stock
        if quote is None:
            return
        self._execute_plan_signal(quote.secid, "操作策略面板")

    def _advance_plan_level_manual(self) -> None:
        quote = self.current_stock
        if quote is None:
            return
        self._ensure_stock_plans_loaded()
        plan = self._stock_plans.get(quote.secid)
        if not plan:
            return
        nxt = int(plan.get("active_level", 0)) + 1
        if nxt < len(plan["levels"]):
            plan["active_level"] = nxt
            save_stock_plans(self.stock_plans_path, self._stock_plans)
            NL = plan["levels"][nxt]
            self._toast(f"已切换到第{nxt + 1}档跟踪（{NL['zone_low']:.3f}–{NL['zone_high']:.3f}）")
            self._record_plan_timeline(
                plan, "level_manual", "stage",
                f"手动切换档位：进入第{nxt + 1}档跟踪（{NL['zone_low']:.3f}–{NL['zone_high']:.3f}）",
                "用户手动点击「推进档位」调整跟踪区间",
                quote.price, f"manual_lv:{nxt}:{int(time.time() * 1000)}",
            )
            save_stock_plans(self.stock_plans_path, self._stock_plans)
            self._render_plan_panel()
            self._sync_plan_overlay_to_chart()
            self._refresh_plan_timeline_window()

    def _record_plan_timeline(self, plan: dict, code: str, cat: str, title: str, detail: str, price, dedup_key: str) -> bool:
        """向策略历史写入一条时间轴事件；相邻同 dedup 去重，收盘信号另做近20条去重。"""
        hist = plan.setdefault("history", [])
        if cat != "exec" and dedup_key and hist:
            if str(hist[-1].get("dedup") or "") == dedup_key:
                return False
        if cat == "signal" and dedup_key:
            for old in hist[-20:]:
                if str(old.get("dedup") or "") == dedup_key:
                    return False
        now = datetime.now()
        try:
            price_val = round(float(price), 4) if price is not None else None
        except (TypeError, ValueError):
            price_val = None
        hist.append({
            "time": now.strftime("%m-%d %H:%M:%S"),
            "date": now.strftime("%Y-%m-%d"),
            "hms": now.strftime("%H:%M:%S"),
            "code": code,
            "cat": cat,
            "title": str(title or ""),
            "detail": str(detail or ""),
            "price": price_val,
            "dedup": str(dedup_key or ""),
        })
        plan["history"] = hist[-120:]
        return True

    def _open_selected_plan_timeline(self) -> None:
        quote = self.current_stock
        self._ensure_stock_plans_loaded()
        secid = quote.secid if quote else None
        if not secid or secid not in self._stock_plans:
            self._toast("当前股票尚未保存操作策略，请先在操作策略页保存策略")
            return
        self._open_plan_timeline_window(secid)

    def _open_plan_timeline_window(self, secid: str) -> None:
        self._ensure_stock_plans_loaded()
        plan = self._stock_plans.get(secid)
        if not plan:
            self._toast("该股票尚未保存操作策略")
            return
        old = getattr(self, "_plan_timeline_win", None)
        if old is not None:
            try:
                if old.winfo_exists():
                    old.destroy()
            except tk.TclError:
                pass
            self._plan_timeline_win = None

        win = tk.Toplevel(self)
        win.withdraw()
        win.title(f"今日信号时间轴 · {plan.get('symbol', '')}（{plan.get('code', '')}）")
        win.configure(bg=UI_BG)
        win.geometry("660x640")
        win.minsize(540, 420)
        win.transient(self)
        self._plan_timeline_win = win
        self._plan_timeline_secid = secid
        self._plan_timeline_filter = "all"
        self._plan_timeline_scope = "today"

        sym_text = plan.get("symbol") or secid
        tk.Label(win, text=f"{sym_text} · 策略信号时间轴", font=(FONT_FAMILY, 13, "bold"),
                 fg=UI_TEXT, bg=UI_BG, anchor="w").pack(fill="x", padx=18, pady=(14, 4))

        self._plan_timeline_status_var = tk.StringVar(value="")
        self._plan_timeline_status_lbl = tk.Label(
            win, textvariable=self._plan_timeline_status_var, font=(FONT_FAMILY, 9, "bold"),
            fg=UI_MUTED, bg=UI_BG, anchor="w", justify="left", wraplength=620,
        )
        self._plan_timeline_status_lbl.pack(fill="x", padx=18, pady=(0, 8))

        chip_row = tk.Frame(win, bg=UI_BG)
        chip_row.pack(fill="x", padx=18, pady=(0, 8))
        chips_def = [
            ("all", "今日全部"),
            ("warn", "盘中预警"),
            ("signal", "收盘信号"),
            ("exec", "已执行"),
            ("stage", "阶段变化"),
            ("history", "全部日期"),
            ("review", "执行复盘"),
        ]
        win._filter_chips = {}
        for key, label in chips_def:
            lb = tk.Label(chip_row, text=label, font=(FONT_FAMILY, 9), padx=7, pady=4, cursor="hand2")
            lb.pack(side="left", padx=(0, 6))
            lb.bind("<Button-1>", lambda _e, k=key: self._plan_timeline_set_filter(k))
            win._filter_chips[key] = lb

        self._plan_timeline_summary_var = tk.StringVar(value="")
        tk.Label(win, textvariable=self._plan_timeline_summary_var, font=(FONT_FAMILY, 9),
                 fg=UI_MUTED, bg=UI_BG, anchor="w").pack(fill="x", padx=18, pady=(0, 8))

        body = tk.Frame(win, bg=UI_BG, highlightthickness=1, highlightbackground=UI_BORDER)
        body.pack(fill="both", expand=True, padx=18, pady=(0, 10))
        cv = tk.Canvas(body, bg="#0F1621", highlightthickness=0, bd=0)
        sb = ttk.Scrollbar(body, orient="vertical", command=cv.yview)
        cv.configure(yscrollcommand=sb.set)
        cv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self._plan_timeline_canvas = cv
        win._cv = cv

        win._last_w = [0]

        def _on_cfg(e):
            if e.width and abs(e.width - win._last_w[0]) > 4:
                win._last_w[0] = e.width
                self._render_plan_timeline_canvas(reset_top=True)

        cv.bind("<Configure>", _on_cfg)
        cv.bind("<MouseWheel>", lambda e: cv.yview_scroll(int(-e.delta / 120), "units"))
        cv.bind("<Button-4>", lambda e: cv.yview_scroll(-3, "units"))
        cv.bind("<Button-5>", lambda e: cv.yview_scroll(3, "units"))

        def _close():
            if getattr(self, "_plan_timeline_win", None) is win:
                self._plan_timeline_win = None
            try:
                win.destroy()
            except tk.TclError:
                pass

        win._close = _close
        win.protocol("WM_DELETE_WINDOW", _close)

        bottom = tk.Frame(win, bg=UI_BG)
        bottom.pack(fill="x", padx=18, pady=(0, 14))
        tk.Label(bottom, text="后台静默记录 · 本窗口不会自动弹出或抢焦点", font=(FONT_FAMILY, 8),
                 fg=UI_MUTED, bg=UI_BG).pack(side="left")
        self._button(bottom, "关闭", _close, kind="secondary", small=True, height=28).pack(side="right")
        def _refresh_click():
            self._ensure_plan_bars_for([self._plan_timeline_secid])
            self._render_plan_timeline_canvas(reset_top=False)
            self._toast("已刷新策略状态与时间轴")
        self._button(bottom, "刷新", _refresh_click, kind="ghost", small=True, height=28).pack(side="right", padx=(0, 8))

        self._render_plan_timeline_canvas(reset_top=True)
        win.deiconify()

    def _plan_timeline_set_filter(self, key: str) -> None:
        if key == "history":
            self._plan_timeline_filter = "all"
            self._plan_timeline_scope = "all"
        elif key == "review":
            self._plan_timeline_filter = "all"
            self._plan_timeline_scope = "review"
        else:
            self._plan_timeline_filter = key
            self._plan_timeline_scope = "today"
        self._render_plan_timeline_canvas(reset_top=True)

    def _refresh_plan_timeline_window(self) -> None:
        win = getattr(self, "_plan_timeline_win", None)
        if win is None:
            return
        try:
            if not win.winfo_exists():
                self._plan_timeline_win = None
                return
        except tk.TclError:
            self._plan_timeline_win = None
            return
        self._render_plan_timeline_canvas(reset_top=False)

    def _render_plan_timeline_canvas(self, reset_top: bool = False) -> None:
        win = getattr(self, "_plan_timeline_win", None)
        cv = getattr(self, "_plan_timeline_canvas", None)
        if win is None or cv is None:
            return
        try:
            if not win.winfo_exists():
                return
        except tk.TclError:
            return
        self._ensure_stock_plans_loaded()
        secid = getattr(self, "_plan_timeline_secid", None)
        plan = self._stock_plans.get(secid)
        if not plan:
            return

        # 当前实时状态行（即使刚重启也能看到此刻所处阶段）
        try:
            _p, res = self._get_plan_eval_for(secid, plan)
            tone_fg = {"ok": "#3DD68C", "warn": "#FFB020", "danger": "#F87171", "info": "#7CC4FF"}.get(res.get("tone"), UI_MUTED)
            pos_txt = f"{plan.get('position_pct', 0):.0f}%"
            self._plan_timeline_status_var.set(
                f"当前实时状态：{res.get('title', '')}　｜　阶段：{res.get('stage_text', '')}　｜　跟踪仓位：{pos_txt}"
            )
            self._plan_timeline_status_lbl.configure(fg=tone_fg)
        except Exception:
            pass

        today_str = datetime.now().strftime("%Y-%m-%d")
        hist = plan.get("history") or []
        cur_price_now = None
        try:
            cur_price_now = self._get_plan_current_price(secid)[0]
        except Exception:
            pass

        if self._plan_timeline_scope == "review":
            rv = plan_discipline_review(hist, datetime.now(), cur_price=cur_price_now)
            self._plan_timeline_review_cache = rv
            self._plan_timeline_summary_var.set(
                f"复盘范围：信号 {rv['sig_total']} · 已配对执行 {rv['paired_count']} · 待执行 {rv['pending_count']}"
                f"　（基于最近 {len(hist)} 条记录，负滑点=执行价低于信号价）"
            )
            for k, chip in win._filter_chips.items():
                active = (k == "review")
                chip.configure(bg=UI_PRIMARY if active else UI_SUBTLE, fg="#FFFFFF" if active else UI_MUTED)
            w = max(int(cv.winfo_width() or 0), 620)
            cv.delete("all")
            self._render_plan_discipline_canvas(cv, rv, w)
            if reset_top:
                cv.yview_moveto(0.0)
            return

        if self._plan_timeline_scope == "today":
            items = filter_plan_timeline(hist, date_str=today_str, cat_filter=self._plan_timeline_filter)
            s = summarize_plan_timeline(hist, today_str)
            self._plan_timeline_summary_var.set(
                f"今日统计：预警 {s['warn']} · 收盘信号 {s['signal']} · 已执行 {s['exec']} · 阶段变化 {s['stage']}　（共 {s['total']} 条）"
            )
        else:
            items = filter_plan_timeline(hist, date_str=None, cat_filter="all")
            self._plan_timeline_summary_var.set(f"全部日期累计记录：{len(items)} 条（按时间正序排列）")

        for k, chip in win._filter_chips.items():
            if k == "history":
                active = self._plan_timeline_scope == "all"
            elif k == "review":
                active = False
            else:
                active = self._plan_timeline_scope == "today" and self._plan_timeline_filter == k
            chip.configure(bg=UI_PRIMARY if active else UI_SUBTLE, fg="#FFFFFF" if active else UI_MUTED)

        w = max(int(cv.winfo_width() or 0), 620)
        cv.delete("all")
        if not items:
            msg = "今日暂无该分类记录。后台监控运行后会自动记录盘中预警、收盘信号与手动执行。" if self._plan_timeline_scope == "today" else "暂无记录。"
            cv.create_text(w // 2, 120, text=msg, fill=UI_MUTED, font=(FONT_FAMILY, 10), width=w - 60)
            cv.configure(scrollregion=(0, 0, w, 320))
            return

        spine_x = 102
        card_x1 = 116
        card_x2 = w - 14
        cv.create_line(spine_x, 18, spine_x, len(items) * 110 + 40, fill="#273549", width=2)

        y = 18
        last_date = None
        for it in items:
            cat = it.get("cat", "stage")
            cat_label, color = _PLAN_CAT_META.get(cat, ("记录", "#94A3B8"))
            d_str = it.get("date", "")
            if self._plan_timeline_scope == "all" and d_str != last_date:
                cv.create_text(spine_x, y + 6, text=d_str, fill="#7CC4FF", font=(FONT_FAMILY, 9, "bold"), anchor="center")
                y += 30
                last_date = d_str

            inner_w = card_x2 - card_x1 - 32
            title_lines = _wrap_plan_canvas_text(it.get("title", ""), inner_w - 60)
            detail_lines = _wrap_plan_canvas_text(it.get("detail", ""), inner_w) if it.get("detail") else []
            head_h = 26
            body_h = len(title_lines) * 18 + (len(detail_lines) * 17 + 6 if detail_lines else 0)
            card_h = head_h + body_h + 12

            cy = y + card_h // 2
            cv.create_text(84, cy, text=it.get("hms", "")[:8], fill="#CBD5E1", font=("Consolas", 9, "bold"), anchor="e")
            cv.create_oval(spine_x - 5, cy - 5, spine_x + 5, cy + 5, fill=color, outline="#0F1621", width=2)

            _plan_round_box(cv, card_x1, y, card_x2, y + card_h, r=8, fill="#152030", outline="#243248", width=1)
            cv.create_rectangle(card_x1, y + 10, card_x1 + 3, y + card_h - 10, fill=color, outline="")
            cv.create_text(card_x1 + 14, y + 15, text=f"[{cat_label}]", fill=color, font=(FONT_FAMILY, 8, "bold"), anchor="w")
            price = it.get("price")
            if price is not None:
                try:
                    cv.create_text(card_x2 - 12, y + 15, text=f"价 {float(price):.3f}", fill="#E2E8F0",
                                   font=("Consolas", 9, "bold"), anchor="e")
                except (TypeError, ValueError):
                    pass

            ty = y + head_h + 2
            for ln in title_lines:
                cv.create_text(card_x1 + 14, ty, text=ln, fill="#F1F5F9", font=(FONT_FAMILY, 10, "bold"), anchor="w")
                ty += 18
            if detail_lines:
                ty += 4
                for ln in detail_lines:
                    cv.create_text(card_x1 + 14, ty, text=ln, fill="#94A3B8", font=(FONT_FAMILY, 9), anchor="w")
                    ty += 17
            y += card_h + 12

        cv.create_line(spine_x, 18, spine_x, max(y - 12, 30), fill="#273549", width=2)
        cv.configure(scrollregion=(0, 0, w, y + 10))
        cv.yview_moveto(0.0 if reset_top else 0.0)

    def _render_plan_discipline_canvas(self, cv, rv: dict, w: int) -> None:
        margin = 12
        gap = 8
        cw = (w - margin * 2 - gap * 3) / 4.0
        ch = 92
        top = 12

        avg_slip = rv.get("avg_slip_pct")
        if avg_slip is not None:
            slip_big = f"{avg_slip:+.2f}%"
            slip_fg = _plan_slip_label(avg_slip)[1]
            slip_sub = f"最差 {rv['worst_slip_pct']:+.2f}%" if rv.get("worst_slip_pct") is not None else ""
        else:
            slip_big, slip_fg, slip_sub = "—", "#94A3B8", "暂无配对价格"

        cards = [
            ("信号执行率", f"{rv['exec_rate']:.0f}%" if rv["sig_total"] else "—", "#7CC4FF",
             [f"已执行 {rv['paired_count']} / 信号 {rv['sig_total']}"]),
            ("平均响应耗时（当日）", rv.get("avg_lag_text") or "—", "#E2E8F0",
             [f"5分钟内 {rv['timely_rate']:.0f}%"] + ([f"最快 {rv['min_lag_text']}"] if rv.get("min_lag_text") else [])),
            ("平均滑点（卖价偏离）", slip_big, slip_fg, [slip_sub] if slip_sub else ["卖出均价对比"]),
            ("当前待执行信号", str(rv["pending_count"]), "#FFB020" if rv["pending_count"] else "#3DD68C",
             ([f"跨日执行 {rv['cross_day_count']} 笔另计"] if rv["cross_day_count"] else [f"窗口外执行 {rv['unmatched_exec']} 笔"])),
        ]

        for i, (title, big, color, subs) in enumerate(cards):
            x1 = margin + i * (cw + gap)
            x2 = x1 + cw
            _plan_round_box(cv, x1, top, x2, top + ch, r=8, fill="#152030", outline="#243248", width=1)
            cv.create_text(x1 + 10, top + 14, text=title, fill="#94A3B8", font=(FONT_FAMILY, 8), anchor="w")
            cv.create_text(x1 + 10, top + 40, text=big, fill=color, font=(FONT_FAMILY, 14, "bold"), anchor="w")
            sy = top + 62
            for s in subs[:2]:
                for ln in _wrap_plan_canvas_text(s, cw - 18)[:1]:
                    cv.create_text(x1 + 10, sy, text=ln, fill="#94A3B8", font=(FONT_FAMILY, 8), anchor="w")
                sy += 14

        y = top + ch + 14
        cv.create_text(margin, y, text="逐笔执行明细（最近信号在前）", fill="#E2E8F0", font=(FONT_FAMILY, 10, "bold"), anchor="w")
        y += 20
        cv.create_text(margin, y,
                       text="判定口径：当日≤5分钟记「及时」，5–30分钟「偏慢」，>30分钟「滞后」；跨日确认按自然时间单列，不计入平均耗时。",
                       fill="#7B8BA1", font=(FONT_FAMILY, 8), anchor="w", width=w - margin * 2)
        y += 22

        items = rv.get("items") or []
        if not items:
            cv.create_text(w // 2, y + 90,
                           text="暂无减仓/保命类信号记录。\n当策略触发「掉回减仓 / 收盘站不住 / 保命线」并点击「已执行」后，这里会自动统计响应耗时与滑点。",
                           fill=UI_MUTED, font=(FONT_FAMILY, 10), justify="center", width=w - 60)
            cv.configure(scrollregion=(0, 0, w, y + 240))
            return

        card_x1 = margin
        card_x2 = w - margin
        inner_w = card_x2 - card_x1 - 30
        for it in items:
            is_paired = it["kind"] == "paired"
            accent = it.get("grade_color") or "#7CC4FF"
            title_lines = _wrap_plan_canvas_text(it.get("title", ""), inner_w)
            head_h = 28
            time_h = 20
            price_h = 22
            card_h = head_h + len(title_lines) * 19 + time_h + price_h + 12

            _plan_round_box(cv, card_x1, y, card_x2, y + card_h, r=8, fill="#152030", outline="#243248", width=1)
            cv.create_rectangle(card_x1, y + 10, card_x1 + 3, y + card_h - 10, fill=accent, outline="")

            tag = "已执行配对" if is_paired else "待执行提醒"
            cv.create_text(card_x1 + 14, y + 15, text=f"[{tag}]", fill=accent, font=(FONT_FAMILY, 8, "bold"), anchor="w")

            badge_right = card_x2 - 12
            sl_txt = it.get("slip_label") or ""
            if sl_txt:
                tw = sum(12 if ord(c) > 127 else 6.5 for c in sl_txt) + 16
                cv.create_text(badge_right, y + 15, text=sl_txt, fill=it.get("slip_color") or accent,
                               font=(FONT_FAMILY, 8, "bold"), anchor="e")
                badge_right -= (tw + 8)
            grade_txt = it.get("grade") or ""
            cv.create_text(badge_right, y + 15, text=grade_txt, fill=accent,
                           font=(FONT_FAMILY, 8, "bold"), anchor="e")

            ty = y + head_h
            for ln in title_lines:
                cv.create_text(card_x1 + 14, ty, text=ln, fill="#F1F5F9", font=(FONT_FAMILY, 10, "bold"), anchor="w")
                ty += 19

            if is_paired:
                tline = f"信号 {it.get('sig_date', '')[5:]} {it.get('sig_hms', '')}  →  执行 {it.get('exec_date', '')[5:]} {it.get('exec_hms', '')}　（耗时 {it.get('lag_text', '')}）"
            else:
                tline = f"信号 {it.get('sig_date', '')[5:]} {it.get('sig_hms', '')}  →  尚未点击「已执行」（{it.get('lag_text', '待执行')}）"
            cv.create_text(card_x1 + 14, ty + 3, text=tline, fill="#CBD5E1", font=(FONT_FAMILY, 9), anchor="w")
            ty += time_h + 4

            sp = it.get("sig_price")
            sp_txt = f"{sp:.3f}" if sp is not None else "—"
            if is_paired:
                ep = it.get("exec_price")
                ep_txt = f"{ep:.3f}" if ep is not None else "—"
                slip_part = ""
                if it.get("slip_pct") is not None:
                    slip_part = f"　滑点 {it['slip_pct']:+.2f}%（{it['slip_abs']:+.3f}）"
                pline = f"信号价 {sp_txt}  →  执行价 {ep_txt}{slip_part}"
            else:
                cp = it.get("cur_price")
                if cp is not None:
                    diff_part = f"　当前浮偏离 {it['slip_pct']:+.2f}%" if it.get("slip_pct") is not None else ""
                    pline = f"信号价 {sp_txt}　当前参考价 {cp:.3f}{diff_part}"
                else:
                    pline = f"信号价 {sp_txt}　当前参考价加载中"
            cv.create_text(card_x1 + 14, ty, text=pline, fill="#94A3B8", font=(FONT_FAMILY, 9), anchor="w")

            y += card_h + 10

        cv.configure(scrollregion=(0, 0, w, y + 8))

    # ---------------- 策略总览页（投资看板第 6 个子标签） ----------------

    def _get_plan_current_price(self, secid: str) -> tuple[float | None, float | None]:
        """取策略标的的最新价与涨跌幅：优先45秒内监控缓存，其次自选行情/当前标的，最后K线昨收推算。"""
        self._ensure_stock_plans_loaded()
        price = None
        pct = None
        q = (self.stocks or {}).get(secid) if hasattr(self, "stocks") else None
        if q is not None:
            if q.price is not None:
                price = float(q.price)
            if q.change_percent is not None:
                pct = float(q.change_percent)
        pc = getattr(self, "_plan_price_cache", {}).get(secid)
        if pc and time.monotonic() - pc[0] < 45 and pc[1] is not None:
            price = float(pc[1])
        if price is None and self.current_stock is not None and self.current_stock.secid == secid and self.current_stock.price is not None:
            price = float(self.current_stock.price)
            if pct is None and self.current_stock.change_percent is not None:
                pct = float(self.current_stock.change_percent)

        bars = None
        ent = getattr(self, "_plan_bars_cache", {}).get(secid)
        if ent:
            bars = ent[1]
        if not bars:
            kc = getattr(self, "_kline_cache", {}).get(secid)
            if kc:
                bars = (kc[1] or {}).get("daily") or []
        if price is not None and pct is None and bars:
            today_str = datetime.now().strftime("%Y-%m-%d")
            hm = datetime.now().strftime("%H:%M")
            sorted_bars = sorted([b for b in bars if len(b) >= 3], key=lambda b: str(b[0])[:10])
            confirmed = sorted_bars[:-1] if (sorted_bars and str(sorted_bars[-1][0])[:10] == today_str and (not secid.startswith(("0.", "1.")) or hm < "15:00")) else sorted_bars
            if confirmed:
                try:
                    prev_c = float(confirmed[-1][2])
                    if prev_c > 0:
                        pct = (price / prev_c - 1.0) * 100.0
                except (TypeError, ValueError, ZeroDivisionError):
                    pass
        return price, pct

    def _build_plan_overview_tab(self, parent: tk.Frame) -> None:
        self._ensure_stock_plans_loaded()
        self._plan_overview_filter = "all"
        self._plan_overview_sort = ("default", False)
        self._plan_overview_selected_secid = ""

        # 顶部 KPI 卡片行
        kpi_wrap = tk.Frame(parent, bg=UI_BG)
        kpi_wrap.pack(fill="x", padx=12, pady=(10, 8))
        self.po_kpi_vars = {}
        kpi_defs = [
            ("total", "策略总数", "#7CC4FF"),
            ("todo", "待执行动作", "#FFB020"),
            ("today_sig", "今日收盘信号", "#E8EEF7"),
            ("today_exec", "今日已执行", "#3DD68C"),
        ]
        for i, (key, title, color) in enumerate(kpi_defs):
            card = tk.Frame(kpi_wrap, bg=UI_CARD, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
            card.pack(side="left", fill="both", expand=True, padx=(0 if i == 0 else 4, 0 if i == len(kpi_defs) - 1 else 4))
            tk.Label(card, text=title, font=(FONT_FAMILY, 8, "bold"), fg=UI_MUTED, bg=UI_CARD, anchor="w").pack(fill="x", padx=12, pady=(8, 0))
            v = tk.StringVar(value="0")
            tk.Label(card, textvariable=v, font=(FONT_FAMILY, 16, "bold"), fg=color, bg=UI_CARD, anchor="w").pack(fill="x", padx=12)
            sv = tk.StringVar(value="")
            self.po_kpi_vars[key] = (v, sv)
            tk.Label(card, textvariable=sv, font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_CARD, anchor="w").pack(fill="x", padx=12, pady=(0, 8))

        # 工具栏 + 筛选 chips
        bar_card = tk.Frame(parent, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        bar_card.pack(fill="x", padx=12, pady=(0, 8))
        row1 = tk.Frame(bar_card, bg=UI_SUBTLE, padx=10, pady=7)
        row1.pack(fill="x")
        self._button(row1, "右侧看策略详情", self._plan_overview_open_detail, kind="primary", small=True, height=28).pack(side="left")
        self._button(row1, "信号时间轴", lambda: self._plan_overview_open_timeline(False), kind="secondary", small=True, height=28).pack(side="left", padx=(6, 0))
        self._button(row1, "执行复盘", lambda: self._plan_overview_open_timeline(True), kind="secondary", small=True, height=28).pack(side="left", padx=(6, 0))
        self._button(row1, "标记已执行", self._plan_overview_mark_executed, kind="danger", small=True, height=28).pack(side="left", padx=(6, 0))
        self._button(row1, "编辑策略", self._plan_overview_edit_plan, kind="ghost", small=True, height=28).pack(side="left", padx=(6, 0))
        self._button(row1, "切换右栏", self._plan_overview_toggle_detail_panel, kind="ghost", small=True, height=28).pack(side="right")
        self._button(row1, "刷新行情", self._plan_overview_refresh_now, kind="ghost", small=True, height=28).pack(side="right", padx=(0, 6))

        row2 = tk.Frame(bar_card, bg=UI_SUBTLE, padx=10)
        row2.pack(fill="x", pady=(0, 7))
        self.po_chips = {}
        for key, label in (("all", "全部策略"), ("todo", "仅看待执行"), ("enabled", "仅运行中"), ("paused", "已暂停")):
            lb = tk.Label(row2, text=label, font=(FONT_FAMILY, 8, "bold"), padx=10, pady=3, cursor="hand2")
            lb.pack(side="left", padx=(0, 6))
            lb.bind("<Button-1>", lambda _e, k=key: self._plan_overview_set_filter(k))
            self.po_chips[key] = lb
        self.po_meta_var = tk.StringVar(value="")
        tk.Label(row2, textvariable=self.po_meta_var, font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_SUBTLE).pack(side="right")

        # 表格
        tbl_card = tk.Frame(parent, bg=UI_CARD, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        tbl_card.pack(fill="both", expand=True, padx=12, pady=(0, 6))
        cols = ("name", "status", "price", "pct", "signal", "level", "pos", "today", "pending", "asof")
        tree = ttk.Treeview(tbl_card, columns=cols, show="headings", height=14)
        col_defs = [
            ("name", "名称 / 代码", 200, "w"),
            ("status", "状态", 64, "center"),
            ("price", "现价", 80, "e"),
            ("pct", "涨跌幅", 86, "e"),
            ("signal", "当前策略信号", 250, "w"),
            ("level", "所处档位", 150, "w"),
            ("pos", "跟踪仓位", 80, "center"),
            ("today", "今日信号", 100, "center"),
            ("pending", "待处理", 132, "center"),
            ("asof", "信号基准", 150, "w"),
        ]
        self.po_col_base_labels = {}
        for cid, label, width, anchor in col_defs:
            tree.heading(cid, text=label, command=lambda c=cid: self._plan_overview_sort_by(c))
            tree.column(cid, width=width, anchor=anchor, stretch=(cid in ("name", "signal")))
            self.po_col_base_labels[cid] = label

        vsb = ttk.Scrollbar(tbl_card, orient="vertical", command=tree.yview)
        hsb = ttk.Scrollbar(tbl_card, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        tbl_card.grid_rowconfigure(0, weight=1)
        tbl_card.grid_columnconfigure(0, weight=1)

        tree.tag_configure("paused", foreground="#64748B")
        tree.tag_configure("warn_row", foreground="#FFB020", background="#221D14")
        tree.tag_configure("danger_row", foreground="#FF6B78", background="#25171C")
        tree.tag_configure("ok_row", foreground="#3DD68C")

        tree.bind("<ButtonRelease-1>", self._plan_overview_on_select)
        tree.bind("<Double-1>", self._plan_overview_on_double_click)
        tree.bind("<Button-3>", self._plan_overview_on_right_click)

        menu = tk.Menu(self, tearoff=0, bg=UI_SUBTLE, fg=UI_TEXT, activebackground=UI_PRIMARY, activeforeground="#FFFFFF")
        menu.add_command(label="右侧看策略详情", command=self._plan_overview_open_detail)
        menu.add_command(label="打开信号时间轴", command=lambda: self._plan_overview_open_timeline(False))
        menu.add_command(label="打开执行复盘", command=lambda: self._plan_overview_open_timeline(True))
        menu.add_command(label="编辑该股策略", command=self._plan_overview_edit_plan)
        self.po_context_menu = menu

        self.plan_overview_tree = tree
        self.po_tree = tree  # 简写别名

        # 底部选中行策略详情预览
        foot = tk.Frame(parent, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        foot.pack(fill="x", padx=12, pady=(0, 10))
        self.po_detail_var = tk.StringVar(value="提示：单击行查看策略执行依据，双击行在右侧打开决策树；「时间轴」与「执行复盘」为独立小窗，可挂旁边对照。")
        tk.Label(foot, textvariable=self.po_detail_var, font=(FONT_FAMILY, 9), fg="#D5E0F0", bg=UI_SUBTLE,
                 anchor="w", justify="left", wraplength=980, padx=12, pady=8).pack(fill="x")

        self._plan_overview_update_chips()
        self._render_plan_overview()
        self.after(4000, self._plan_overview_ui_tick)

    def _is_plan_overview_visible(self) -> bool:
        try:
            idx = getattr(self, "_plan_overview_tab_index", 5)
            return (
                self.notebook.index("current") == self.notebook.index(self.stock_tab)
                and self.stock_subnotebook.index("current") == idx
            )
        except (tk.TclError, IndexError):
            return False

    def _plan_overview_ui_tick(self) -> None:
        if getattr(self, "closed", False):
            return
        try:
            self._update_plan_overview_badge()
            if self._is_plan_overview_visible():
                self._render_plan_overview()
        except tk.TclError:
            pass
        self.after(4000, self._plan_overview_ui_tick)

    def _collect_plan_overview_rows(self) -> list[dict]:
        self._ensure_stock_plans_loaded()
        today_str = datetime.now().strftime("%Y-%m-%d")
        rows = []
        for sid, plan in list(self._stock_plans.items()):
            if not plan:
                continue
            try:
                _p, res = self._get_plan_eval_for(sid, plan)
                price, pct = self._get_plan_current_price(sid)
                rows.append(build_plan_overview_row(sid, plan, res, price, pct, today_str))
            except Exception:
                continue
        # 默认排序：待执行动作优先，其次暂停垫底，再按代码
        rows.sort(key=lambda r: (-r["sort_pending"], r["code_sort"] if "code_sort" in r else r["symbol"]))
        sk, rev = self._plan_overview_sort
        key_map = {
            "name": lambda r: r["label"],
            "price": lambda r: (r["price"] is not None, r["price"] or 0.0),
            "pct": lambda r: (r["pct"] is not None, r["pct"] or 0.0),
            "pos": lambda r: r["pos"],
            "today": lambda r: r["today_sig"] * 100 + r["today_warn"],
            "pending": lambda r: r["sort_pending"],
            "level": lambda r: r["level_txt"],
        }
        if sk in key_map:
            rows.sort(key=key_map[sk], reverse=bool(rev))
        return rows

    def _update_plan_overview_badge(self) -> None:
        item = getattr(self, "plan_overview_nav_item", None)
        if item is None or not hasattr(item, "winfo_exists"):
            return
        try:
            if not item.winfo_exists():
                return
            self._ensure_stock_plans_loaded()
            n = 0
            for sid, plan in (self._stock_plans or {}).items():
                if not plan or not plan.get("enabled", True):
                    continue
                _p, res = self._get_plan_eval_for(sid, plan)
                if res.get("code") in ("reduce_fallback", "reduce_close_fail", "stop_loss") and not res.get("handled"):
                    n += 1
            item.set_badge(str(n) if n else "")
        except Exception:
            pass

    def _plan_overview_set_filter(self, key: str) -> None:
        self._plan_overview_filter = key
        self._plan_overview_update_chips()
        self._render_plan_overview()

    def _plan_overview_update_chips(self) -> None:
        chips = getattr(self, "po_chips", {})
        cur = getattr(self, "_plan_overview_filter", "all")
        for k, lb in chips.items():
            active = k == cur
            lb.configure(bg=UI_PRIMARY if active else UI_CARD, fg="#FFFFFF" if active else UI_MUTED)

    def _plan_overview_sort_by(self, col: str) -> None:
        if col not in ("name", "price", "pct", "pos", "today", "pending", "level"):
            return
        sk, rev = self._plan_overview_sort
        if sk == col:
            rev = not rev
        else:
            sk, rev = col, True
        self._plan_overview_sort = (sk, rev)
        for cid, lbl in self.po_col_base_labels.items():
            suffix = ""
            if cid == sk:
                suffix = "  ▼" if rev else "  ▲"
            self.plan_overview_tree.heading(cid, text=lbl + suffix)
        self._render_plan_overview()

    def _render_plan_overview(self) -> None:
        tree = getattr(self, "plan_overview_tree", None)
        if tree is None:
            return
        try:
            if not tree.winfo_exists():
                return
        except tk.TclError:
            return
        self._ensure_stock_plans_loaded()
        all_rows = self._collect_plan_overview_rows()
        kpis = summarize_plan_overview(all_rows, datetime.now().strftime("%Y-%m-%d"))

        v_total, s_total = self.po_kpi_vars["total"]
        v_total.set(str(kpis["total"]))
        s_total.set(f"运行中 {kpis['running']} · 暂停 {kpis['paused']}")
        v_todo, s_todo = self.po_kpi_vars["todo"]
        v_todo.set(str(kpis["todo"]))
        s_todo.set("减仓/保命信号待确认执行" if kpis["todo"] else "当前没有待执行减仓信号")
        v_sig, s_sig = self.po_kpi_vars["today_sig"]
        v_sig.set(str(kpis["today_sig"]))
        s_sig.set(f"今日盘中预警 {kpis['today_warn']} 次（静默记录）")
        v_ex, s_ex = self.po_kpi_vars["today_exec"]
        v_ex.set(str(kpis["today_exec"]))
        s_ex.set("点击「已执行」后自动累计")

        flt = self._plan_overview_filter
        shown = []
        for r in all_rows:
            if flt == "todo" and not r["needs_exec"]:
                continue
            if flt == "enabled" and not r["enabled"]:
                continue
            if flt == "paused" and r["enabled"]:
                continue
            shown.append(r)
        self.po_meta_var.set(f"显示 {len(shown)} / 共 {len(all_rows)} 个策略　·　后台每 25 秒监控自动刷新")

        prev_sel = self.plan_overview_tree.selection()
        prev_secid = prev_sel[0] if prev_sel and prev_sel[0] in self._stock_plans else getattr(self, "_plan_overview_selected_secid", "")
        tree.delete(*tree.get_children())
        for r in shown:
            tree.insert("", "end", iid=r["secid"], values=(
                r["label"], r["status_txt"], r["price_txt"], r["pct_txt"], r["signal_txt"],
                r["level_txt"], r["pos_txt"], r["today_txt"], r["pending_txt"], r["asof_txt"],
            ), tags=(r["row_tag"],))
        if prev_secid and tree.exists(prev_secid):
            tree.selection_set(prev_secid)
            tree.focus(prev_secid)

    def _plan_overview_selected_secid_get(self) -> str | None:
        tree = getattr(self, "plan_overview_tree", None)
        sel = tree.selection() if tree is not None else ()
        if sel:
            self._plan_overview_selected_secid = sel[0]
            return sel[0]
        sid = getattr(self, "_plan_overview_selected_secid", "")
        if sid and sid in (self._stock_plans or {}):
            return sid
        rows = self._collect_plan_overview_rows()
        if rows:
            return rows[0]["secid"]
        self._toast("当前尚未绑定任何操作策略，可在自选行情选中股票后点「操作策略」创建")
        return None

    def _plan_overview_on_select(self, _event=None) -> None:
        tree = getattr(self, "plan_overview_tree", None)
        sel = tree.selection() if tree is not None else ()
        if not sel:
            return
        sid = sel[0]
        self._plan_overview_selected_secid = sid
        self._ensure_stock_plans_loaded()
        plan = self._stock_plans.get(sid)
        if plan:
            _p, res = self._get_plan_eval_for(sid, plan)
            self.po_detail_var.set(f"{plan.get('name', '')}（{plan.get('symbol', '')}）｜ {res.get('stage_text', '')}｜ 跟踪仓位 {plan.get('position_pct', 0):.0f}%\n{res.get('action_detail', '')}")

    def _plan_overview_on_double_click(self, _event=None) -> None:
        self._plan_overview_open_detail()

    def _plan_overview_on_right_click(self, event) -> None:
        tree = self.plan_overview_tree
        row = tree.identify_row(event.y)
        if row:
            tree.selection_set(row)
            tree.focus(row)
            self._plan_overview_on_select()
        try:
            menu = self.po_context_menu
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                self.po_context_menu.grab_release()
            except Exception:
                pass

    def _plan_overview_open_detail(self) -> None:
        sid = self._plan_overview_selected_secid_get()
        if sid:
            self._open_plan_for_row(sid)

    def _plan_overview_open_timeline(self, review: bool = False) -> None:
        sid = self._plan_overview_selected_secid_get()
        if not sid:
            return
        self._open_plan_timeline_window(sid)
        if review:
            self._plan_timeline_set_filter("review")

    def _plan_overview_edit_plan(self) -> None:
        sid = self._plan_overview_selected_secid_get()
        if sid:
            self._open_stock_plan_editor(sid)

    def _plan_overview_toggle_detail_panel(self) -> None:
        self._set_detail_panel_visible(not bool(getattr(self, "detail_visible", True)))

    MOBILE_WEB_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="theme-color" content="#0E1520">
<title>专业行情终端 · 手机版</title>
<style>
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent;}
html,body{margin:0;padding:0;background:#0B111B;color:#E8EEF7;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",Helvetica,sans-serif;font-size:14px;}
body{padding-bottom:calc(64px + env(safe-area-inset-bottom));}
#viewDetail{padding-bottom:30px;}
.muted{color:#8A9BB2;}
.smtxt{font-size:12px;}
.topbar{position:sticky;top:0;z-index:20;background:#0E1520;border-bottom:1px solid #1B2636;padding:10px 12px 8px;}
.brand{font-size:17px;font-weight:700;letter-spacing:1px;display:inline-block;}
.m-tag{font-size:11px;color:#7CC4FF;background:#172B44;border-radius:4px;padding:2px 6px;margin-left:6px;vertical-align:middle;font-weight:400;}
.conn{float:right;font-size:11px;color:#8A9BB2;padding-top:4px;}
.dot{display:inline-block;width:7px;height:7px;border-radius:50%;background:#14C88A;margin-right:4px;vertical-align:middle;}
.dot.off{background:#F6465D;}
.searchrow{clear:both;display:flex;margin-top:9px;}
.searchrow input{flex:1;background:#161F2E;border:1px solid #263449;color:#E8EEF7;border-radius:7px;padding:8px 10px;font-size:14px;outline:none;}
.searchrow button{margin-left:8px;white-space:nowrap;}
.tabpane{padding:8px 10px 10px;}
.stats{display:flex;flex-wrap:wrap;margin:0 -3px 8px;}
.st{flex:1 1 22%;margin:0 3px 6px;background:#141D2B;border:1px solid #1F2C3E;border-radius:9px;padding:8px 4px;text-align:center;}
.st .num{font-size:22px;font-weight:700;line-height:1.2;}
.st .lb{font-size:11px;color:#9FB0C6;margin-top:2px;}
.chips{display:flex;overflow-x:auto;white-space:nowrap;padding:2px 0 6px;-webkit-overflow-scrolling:touch;}
.chips::-webkit-scrollbar{display:none;}
.chip{flex-shrink:0;background:#1A2536;color:#A9B8CC;border-radius:16px;padding:5px 12px;margin-right:6px;font-size:12px;border:1px solid #243247;}
.chip.on{background:#1D4E89;color:#FFFFFF;border-color:#2E6BB3;font-weight:600;}
.refreshrow{display:flex;align-items:center;justify-content:space-between;margin:2px 0 8px;}
.list{padding-bottom:6px;}
.card{background:#141D2B;border:1px solid #1F2C3E;border-radius:11px;padding:12px;margin-bottom:10px;}
.stop_card{border-color:rgba(20,200,138,0.45);}
.chead{display:flex;justify-content:space-between;align-items:flex-start;}
.nm{font-size:17px;font-weight:700;color:#F2F6FC;}
.cd{font-size:12px;color:#8A9BB2;margin-left:7px;}
.badge{display:inline-block;font-size:10px;color:#F5B544;background:rgba(245,181,68,0.12);border-radius:4px;padding:2px 5px;margin-top:5px;}
.pcol{text-align:right;}
.pr{font-size:20px;font-weight:700;font-family:Menlo,Consolas,monospace;}
.pc{font-size:12px;font-weight:600;margin-top:1px;}
.arow{display:flex;align-items:center;margin:9px 0;flex-wrap:wrap;}
.pill{font-size:11px;padding:3px 8px;border-radius:5px;font-weight:600;margin-right:8px;}
.act{font-size:16px;font-weight:700;margin-right:8px;}
.sc{font-size:12px;color:#9FB0C6;margin-left:auto;}
.grid3{display:flex;background:#0F1723;border-radius:8px;padding:8px 0;margin-bottom:8px;}
.cell{flex:1;text-align:center;padding:0 3px;border-right:1px solid #1D2838;}
.cell:last-child{border-right:none;}
.cell .t{font-size:10px;color:#8A9BB2;margin-bottom:4px;}
.cell .v{font-size:13px;font-weight:700;font-family:Menlo,Consolas,monospace;}
.rs{font-size:12px;color:#B7C5D8;line-height:1.5;}
.more{margin-top:8px;background:#0F1723;border-radius:8px;padding:8px;font-size:12px;line-height:1.5;}
.opp{color:#FF8A96;margin-top:4px;}
.rsk{color:#5ADEB0;margin-top:4px;}
.cfoot{display:flex;margin-top:10px;}
.btn{background:#1E2B3E;color:#DCE6F5;border:1px solid #2C3D57;border-radius:7px;padding:8px 12px;font-size:13px;font-weight:600;cursor:pointer;flex:1;margin-right:6px;text-align:center;}
.btn:last-child{margin-right:0;}
.btn.primary{background:#1F5AA6;border-color:#2E74CC;color:#FFFFFF;}
.btn.warn{background:#3A2A14;border-color:#7A5B22;color:#F5B544;}
.btn.ghost{background:transparent;border-color:#2A394F;color:#B7C5D8;}
.btn.sm{flex:none;padding:6px 11px;font-size:12px;}
.btn.off{opacity:0.5;}
.empty{text-align:center;color:#8A9BB2;padding:28px 10px;font-size:13px;}
.bottomnav{position:fixed;left:0;right:0;bottom:0;z-index:30;display:flex;background:#101824;border-top:1px solid #223047;padding-bottom:env(safe-area-inset-bottom);}
.nitem{flex:1;text-align:center;padding:7px 0 6px;color:#8A9BB2;font-size:11px;}
.nitem .nico{font-size:20px;line-height:1.2;margin-bottom:2px;}
.nitem.on{color:#5EA3F5;font-weight:600;}
.panel{background:#141D2B;border:1px solid #1F2C3E;border-radius:11px;padding:12px;margin-bottom:10px;}
.ptitle{font-size:13px;font-weight:700;color:#DCE6F5;margin-bottom:8px;}
.wrapchips{display:flex;flex-wrap:wrap;margin:0 -3px;}
.wchip{background:#1A2536;color:#A9B8CC;border:1px solid #243247;border-radius:7px;padding:6px 10px;margin:0 5px 6px 3px;font-size:12px;}
.wchip.on{background:#1D4E89;color:#FFFFFF;border-color:#2E6BB3;font-weight:600;}
.desc{font-size:12px;color:#8A9BB2;line-height:1.5;background:#0F1723;border-radius:6px;padding:7px 9px;margin:2px 0 10px;}
.optrow{display:flex;align-items:center;justify-content:space-between;margin-top:4px;}
.chk{font-size:13px;color:#C7D3E3;display:flex;align-items:center;}
.chk input{width:16px;height:16px;margin-right:6px;}
.sline{display:flex;justify-content:space-between;font-size:12px;color:#B7C5D8;margin-bottom:7px;}
.barbg{height:5px;background:#0B111B;border-radius:3px;overflow:hidden;}
.barfill{height:100%;background:#2E74CC;width:0%;transition:width .3s;}
.metric{display:inline-block;font-size:11px;color:#7CC4FF;background:#152A44;border-radius:4px;padding:2px 6px;margin-top:6px;}
.stitle{font-size:14px;font-weight:700;margin:16px 0 8px;color:#E8EEF7;padding-left:8px;border-left:3px solid #2E74CC;}
.dtopbar{position:sticky;top:0;z-index:25;background:#0E1520;border-bottom:1px solid #1B2636;display:flex;align-items:center;padding:10px;gap:8px;}
.backbtn{background:#1A2536;color:#7CC4FF;border:1px solid #2A3D5A;border-radius:7px;padding:7px 11px;font-size:14px;font-weight:600;white-space:nowrap;}
.dtitle{flex:1;text-align:center;line-height:1.25;}
.dtitle div:first-child{font-size:16px;font-weight:700;}
.dtitle div:last-child{font-size:11px;margin-top:2px;}
.dbody{padding:10px;}
.hero{background:linear-gradient(145deg,#172236,#121A28);border:1px solid #26354C;border-radius:12px;padding:13px;}
.hero-top{display:flex;justify-content:space-between;align-items:center;}
.bigp{font-size:30px;font-weight:700;font-family:Menlo,Consolas,monospace;line-height:1.1;}
.badge-score{width:60px;height:60px;border-radius:50%;border:3px solid #2E74CC;display:flex;flex-direction:column;align-items:center;justify-content:center;}
.badge-score .sv{font-size:23px;font-weight:800;line-height:1;}
.badge-score .sl{font-size:9px;color:#8A9BB2;margin-top:2px;}
.actbanner{margin-top:11px;border-radius:8px;padding:10px;background:rgba(0,0,0,0.22);}
.ab-title{font-size:17px;font-weight:800;margin-bottom:4px;}
.ab-pos{font-size:13px;line-height:1.55;color:#F0F4FA;margin-top:5px;}
.ab-one{font-size:12px;color:#A9B8CC;line-height:1.5;margin-top:6px;}
.kvgrid{display:flex;flex-wrap:wrap;background:#0F1723;border-radius:9px;padding:4px 0;}
.kv{flex:1 1 30%;min-width:30%;padding:8px 4px;text-align:center;}
.kv .k{font-size:11px;color:#8A9BB2;margin-bottom:4px;}
.kv .val{font-size:15px;font-weight:700;font-family:Menlo,Consolas,monospace;}
.kv .sub{font-size:10px;margin-top:2px;}
.srline{display:flex;justify-content:space-between;font-size:12px;color:#B7C5D8;background:#0F1723;border-radius:7px;padding:8px 10px;margin-top:8px;line-height:1.5;}
.legend{display:flex;flex-wrap:wrap;font-size:11px;color:#B7C5D8;margin-bottom:4px;gap:10px;}
.lg{display:inline-flex;align-items:center;}
.lg i{display:inline-block;width:10px;height:3px;margin-right:4px;border-radius:2px;}
canvas{width:100%;display:block;background:#0F1723;border-radius:8px;}
.mrow{display:flex;align-items:center;padding:8px 2px;border-bottom:1px solid #1A2536;font-size:12px;}
.mrow:last-child{border-bottom:none;}
.mrow.head{color:#8A9BB2;font-size:11px;padding-top:0;}
.mrow span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
.dim{display:flex;flex-direction:column;background:#0F1723;border-radius:8px;padding:9px;margin-bottom:7px;}
.dim-top{display:flex;justify-content:space-between;align-items:center;margin-bottom:5px;}
.dim-name{font-size:13px;font-weight:700;}
.dim-grade{font-size:12px;font-weight:700;}
.dim-det{font-size:12px;color:#A9B8CC;line-height:1.5;}
.sig{border-bottom:1px solid #1A2536;padding:9px 0;}
.sig:last-child{border-bottom:none;}
.sig-t{display:flex;justify-content:space-between;align-items:center;font-size:13px;font-weight:700;margin-bottom:4px;}
.str-tag{font-size:10px;padding:1px 6px;border-radius:4px;background:#1E2B3E;color:#B7C5D8;font-weight:400;}
.sig-p{font-size:12px;color:#FF8A96;line-height:1.45;margin-bottom:3px;}
.sig-pr{font-size:12px;color:#5ADEB0;line-height:1.45;margin-bottom:3px;}
.sig-d{font-size:11px;color:#8A9BB2;line-height:1.5;}
.plantxt{font-size:13px;color:#D5DFEE;line-height:1.65;margin-bottom:8px;}
.plabel{font-size:12px;font-weight:700;color:#7CC4FF;margin-bottom:3px;}
.infogrid{display:flex;flex-wrap:wrap;}
.ig{flex:1 1 31%;min-width:31%;background:#0F1723;border-radius:6px;padding:7px;margin:0 2px 5px;text-align:center;}
.ig .ik{font-size:10px;color:#8A9BB2;}
.ig .iv{font-size:13px;font-weight:600;color:#DCE6F5;margin-top:3px;font-family:Menlo,Consolas,monospace;}
.loading{text-align:center;color:#8A9BB2;padding:40px 10px;font-size:14px;line-height:1.7;}
.toast{position:fixed;left:50%;bottom:84px;transform:translateX(-50%);background:rgba(24,36,56,0.96);color:#FFFFFF;border:1px solid #35507A;border-radius:20px;padding:9px 16px;font-size:13px;max-width:88%;text-align:center;z-index:99;display:none;box-shadow:0 4px 16px rgba(0,0,0,0.4);line-height:1.4;}

.seg{display:flex;background:#0B111B;border:1px solid #223047;border-radius:9px;padding:3px;margin-bottom:10px;}
.seg div{flex:1;text-align:center;padding:9px 0;border-radius:7px;font-size:14px;color:#8A9BB2;font-weight:600;}
.seg div.on{background:#1D4E89;color:#FFFFFF;}
.bcard{background:#141D2B;border:1px solid #1F2C3E;border-radius:10px;padding:10px;margin-bottom:8px;}
.bcard.sel{border-color:#2E74CC;background:#15243A;}
.btop{display:flex;align-items:center;justify-content:space-between;}
.bleft{display:flex;align-items:center;}
.bchk{width:20px;height:20px;border-radius:50%;border:2px solid #3A4C68;margin-right:8px;text-align:center;line-height:16px;font-size:12px;color:#FFFFFF;font-weight:700;}
.bcard.sel .bchk{background:#2478E5;border-color:#2478E5;}
.brk{font-size:11px;font-weight:700;color:#8A9BB2;width:24px;}
.bname{font-size:15px;font-weight:700;color:#F2F6FC;}
.bscore{font-size:11px;font-weight:700;color:#F5B544;background:rgba(245,181,68,0.13);padding:3px 7px;border-radius:5px;}
.bmetrics{display:flex;flex-wrap:wrap;margin-top:8px;font-size:11px;color:#A9B8CC;}
.bm{margin-right:10px;margin-top:2px;}
.bm b{font-weight:600;font-family:Menlo,Consolas,monospace;}
.selbar{display:flex;align-items:center;justify-content:space-between;margin:6px 0 10px;font-size:12px;color:#B7C5D8;}
.selbar a{color:#7CC4FF;text-decoration:none;}
.subchips{display:flex;flex-wrap:wrap;margin:0 -3px 4px;}
.chips-scroll{display:flex;overflow-x:auto;margin:0 -2px 4px;padding-bottom:2px;-webkit-overflow-scrolling:touch;}
.chips-scroll .wchip{flex:0 0 auto;white-space:nowrap;}
.etf-sec{margin-top:8px;padding-top:7px;border-top:1px dashed #26354D;}
.etf-sec-hd{display:flex;align-items:center;justify-content:space-between;font-size:11px;color:#7CC4FF;margin-bottom:6px;}
.etf-chip-row{display:flex;flex-wrap:wrap;gap:6px;}
.etf-chip-wrap{display:inline-flex;align-items:center;background:#16263D;border:1px solid #2B446B;border-radius:7px;overflow:hidden;}
.etf-chip{padding:4px 7px;font-size:11px;color:#E8EEF7;line-height:1.3;}
.etf-chip small{font-size:10px;margin-left:4px;font-weight:600;}
.add-mini{min-width:24px;text-align:center;padding:4px 5px;font-size:13px;font-weight:700;color:#7CC4FF;background:#1E3556;border-left:1px solid #2B446B;}
.add-mini.added{color:#14C88A;background:#132B28;}
.b-mini-btn{padding:3px 8px;font-size:11px;border-radius:6px;background:#1D3557;color:#7CC4FF;border:1px solid #2E5385;}
.top-res-panel{border-color:#2B5288;background:#121D2E;}
</style>
</head>
<body>
<div id="viewMain">
  <div class="topbar">
    <div class="brand">专业行情终端<span class="m-tag">手机版</span></div>
    <div class="conn"><span id="dot" class="dot"></span><span id="statusTxt">连接中…</span></div>
    <div class="searchrow">
      <input id="codeInput" type="text" placeholder="输入代码查深度技术面（如 159327 / 600519）">
      <button class="btn primary sm" onclick="lookupCode()">分析</button>
    </div>
  </div>
  <div id="tab-checkup" class="tabpane">
    <div class="stats" id="stats"></div>
    <div class="chips" id="chips"></div>
    <div class="refreshrow">
      <button class="btn ghost sm" onclick="manualRefresh()">刷新体检</button>
      <span class="muted smtxt" id="summaryMeta"></span>
    </div>
    <div id="list" class="list"></div>
  </div>
  <div id="tab-screen" class="tabpane" style="display:none">
    <div class="seg">
      <div id="segEtf" class="on" onclick="switchScreenMode('etf')">ETF板块选股</div>
      <div id="segStock" onclick="switchScreenMode('stock')">个股选股</div>
    </div>

    <div id="etfScreenWrap">
      <div class="panel top-res-panel" id="etfTopPanel">
        <div class="ptitle">板块 ETF 优选结果 <span id="etfAutoHint" style="font-weight:400;font-size:11px;color:#7CC4FF;"></span></div>
        <div class="wrapchips" id="etfStratChips"></div>
        <div class="desc" id="etfStratDesc"></div>
        <div class="cfoot" style="margin-top:6px;">
          <button class="btn primary" id="etfRunBtn" onclick="startEtfScreen(false)">精选选中板块ETF</button>
          <button class="btn ghost" id="etfAllHotBtn" onclick="startEtfScreen(true)">全市场热门ETF</button>
        </div>
      </div>

      <div class="panel" id="etfStatusBox" style="display:none">
        <div class="sline"><span id="etfStatusTxt"></span><span id="etfCountTxt"></span></div>
        <div class="barbg"><div class="barfill" id="etfBar"></div></div>
      </div>
      <div id="etfList" class="list" style="margin-bottom:10px;"></div>

      <div class="panel">
        <div class="ptitle">强势板块榜 · 对应ETF直达 <span style="font-weight:400;font-size:11px;color:#8A9BB2;">（点卡片勾选）</span></div>
        <div class="chips-scroll" id="boardTypeChips"></div>
        <div class="chips-scroll" id="boardSortChips"></div>
        <div class="selbar">
          <span id="selBoardCount">已选 0 个板块</span>
          <span><a href="javascript:void(0)" onclick="resetTop3Boards()">选前3强</a> · <a href="javascript:void(0)" onclick="loadStrongBoards(true)">刷新</a></span>
        </div>
        <div id="boardList"></div>
      </div>
    </div>

    <div id="stockScreenWrap" style="display:none">
      <div class="panel">
        <div class="ptitle">选股策略</div>
        <div class="wrapchips" id="stratChips"></div>
        <div class="desc" id="stratDesc"></div>
        <div class="ptitle">股票池</div>
        <div class="wrapchips" id="poolChips"></div>
        <div class="optrow">
          <label class="chk"><input type="checkbox" id="exStChk" checked> 排除 ST / 退市</label>
          <button class="btn primary sm" id="stockRunBtn" onclick="startScreen()" style="padding:9px 20px;font-size:14px;">开始选股</button>
        </div>
      </div>
      <div class="panel" id="screenStatusBox" style="display:none">
        <div class="sline"><span id="screenStatusTxt"></span><span id="screenCountTxt"></span></div>
        <div class="barbg"><div class="barfill" id="screenBar"></div></div>
      </div>
      <div id="screenList" class="list"></div>
    </div>
  <div class="bottomnav">
    <div class="nitem on" id="nav-checkup" onclick="switchTab('checkup')"><div class="nico">▦</div><div>自选体检</div></div>
    <div class="nitem" id="nav-screen" onclick="switchTab('screen')"><div class="nico">◎</div><div>智能选股</div></div>
  </div>
</div>

<div id="viewDetail" style="display:none">
  <div class="dtopbar">
    <button class="backbtn" onclick="closeDetail()">‹ 返回</button>
    <div class="dtitle"><div id="dName">--</div><div id="dSub">加载中…</div></div>
    <button class="btn ghost sm" onclick="refreshCurrentDetail(true)">刷新</button>
  </div>
  <div id="detailBody" class="dbody"><div class="loading">正在拉取实时行情与日K数据…<br>计算趋势 / MACD / KDJ / RSI / 量价 / 均线位置</div></div>
</div>
<div id="toast" class="toast"></div>
<script>
var STRATEGIES=[
  {k:'macd_gold',l:'MACD金叉',d:'DIF 由下向上穿越 DEA（今日刚形成金叉），适合捕捉趋势启动初期信号。'},
  {k:'ma_bull',l:'均线多头',d:'MA5 > MA10 > MA20 且收盘价站上 MA20、当日上涨，标准右侧多头形态。'},
  {k:'vol_break',l:'放量突破',d:'收盘价突破前 20 个交易日最高价，且当日成交量大于此前 5 日均量的 1.8 倍。'},
  {k:'rsi_rebound',l:'超卖反弹',d:'RSI14 从 35 以下超卖区向上拐头且当日收红，博弈短线超跌修复。'},
  {k:'inflow_strong',l:'主力抢筹',d:'当日主力净流入 ≥ 5000 万元且占成交额 ≥ 4%（无需拉K线，秒级出结果）。'},
  {k:'strong_trend',l:'强势趋势',d:'20 日涨幅 ≥ 12%，5 日涨幅非负，股价位于 MA20 上方且 MA20 高于 5 日前。'},
  {k:'five_ma_bull',l:'五线多头',d:'现价 > MA5 > MA21 > MA34 > MA55 > MA610，股价站上全部五条均线（长周期计算，全池约10~40秒）。'},
  {k:'ma610_break',l:'突破MA610',d:'现价站上长期牛熊线 MA610 且近 5 日内刚突破，当日上涨且量能放大 ≥1.2 倍。'}
];
var POOLS=[
  {k:'active300',l:'成交额前 250 活跃股'},
  {k:'inflow200',l:'主力净流入前 200 股'},
  {k:'watchlist',l:'我的自选股'}
];
var MA_COLORS={5:'#E8EEF7',21:'#F5B544',34:'#B37FEB',55:'#4CD2D0',610:'#4E9CFF'};
var MA_NAMES={5:'MA5(白)',21:'MA21(黄)',34:'MA34(紫)',55:'MA55(青)',610:'MA610(蓝)'};
var DATA={rows:[],summary:{}};
var filter='all', expanded={}, curTab='checkup';
var curStrategy='macd_gold', curPool='active300';
var curScreenMode='etf';
var curBType='hy', curBSort='score';
var boardsList=[], boardsLoading=false, selBoards={}, boardsAutoPicked=false;
var curEtfStrategy='etf_score_top';
var ETF_STRATS=[
  {k:'etf_score_top',l:'综合评分优先',d:'把选中板块下的场内ETF按技术综合评分排序，直接给出买入参考区、严格止损和止盈位。'},
  {k:'etf_ma_bull',l:'均线多头',d:'MA5 > MA10 > MA20 且现价站上 MA20，右侧趋势多头形态。'},
  {k:'etf_macd_gold',l:'MACD金叉',d:'DIF 今日上穿 DEA 形成金叉，捕捉趋势启动初期信号。'},
  {k:'etf_vol_break',l:'放量突破',d:'突破前20日高点且成交量放大至5日均量1.8倍以上。'},
  {k:'etf_strong_trend',l:'强势趋势',d:'20日涨幅≥12%、MA20向上且现价在MA20上方。'},
  {k:'etf_five_ma',l:'五线多头',d:'现价 > MA5 > MA21 > MA34 > MA55 > MA610，站上全部五条均线（计算较慢）。'},
  {k:'etf_ma610_break',l:'突破MA610',d:'现价放量突破长期牛熊线 MA610 且近5日内刚站上。'}
];
var screenState={running:false,done:0,total:0,rows:[],error:''};
var screenTimer=null, screenFetchedOnce=false;
var autoEtfRan=false;
var etfScreenState={running:false,done:0,total:0,rows:[],error:''}, stockScreenState={running:false,done:0,total:0,rows:[],error:''};
var detailSecid='', detailData=null, detailReqSeq=0;
var toastTimer=null;

function esc(s){return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');}
function fp(v){if(v===null||v===undefined||isNaN(v))return '--';return Math.abs(v)<10?Number(v).toFixed(3):Number(v).toFixed(2);}
function pctTxt(v){if(v===null||v===undefined||isNaN(v))return '--';return (v>=0?'+':'')+Number(v).toFixed(2)+'%';}
function pctColor(v){if(v===null||v===undefined)return '#8A9BB2';return v>0?'#F6465D':(v<0?'#14C88A':'#B7C5D8');}
function bucketColor(b){return b==='buy'?'#F6465D':(b==='hold'?'#7CC4FF':(b==='cut'?'#F5B544':'#14C88A'));}
function bucketBg(b){return b==='buy'?'rgba(246,70,93,0.15)':(b==='hold'?'rgba(124,196,255,0.13)':(b==='cut'?'rgba(245,181,68,0.14)':'rgba(20,200,138,0.14)'));}
function toneColor(t){var m={strong:'#FF5C73',bullish:'#F6465D',mild:'#F39C6B',neutral:'#7CC4FF',warn:'#F5B544',bad:'#14C88A'};return m[t]||'#E8EEF7';}
function postJson(body){
  return fetch('/api/action',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}).then(function(r){return r.json();});
}
function showToast(msg){
  var t=document.getElementById('toast');
  t.textContent=msg;t.style.display='block';
  if(toastTimer)clearTimeout(toastTimer);
  toastTimer=setTimeout(function(){t.style.display='none';},3200);
}
function switchTab(t){
  curTab=t;
  document.getElementById('tab-checkup').style.display=t==='checkup'?'block':'none';
  document.getElementById('tab-screen').style.display=t==='screen'?'block':'none';
  document.getElementById('nav-checkup').className='nitem'+(t==='checkup'?' on':'');
  document.getElementById('nav-screen').className='nitem'+(t==='screen'?' on':'');
  if(t==='screen'){
    renderScreenControls();renderEtfControls();pollScreenStatus();
    screenState=(curScreenMode==='etf')?etfScreenState:stockScreenState;
    renderScreenResults();
    if(curScreenMode==='etf'&&!boardsList.length&&!boardsLoading)loadStrongBoards(false);
    else maybeAutoEtfScreen();
  }
}
function setFilter(f){filter=f;render();}

function render(){
  var s=DATA.summary||{}, rows=DATA.rows||[];
  var stDefs=[
    {k:'buy',lb:'该买',c:'#F6465D',n:s.buy||0},
    {k:'hold',lb:'该拿',c:'#7CC4FF',n:s.hold||0},
    {k:'cut',lb:'该减',c:'#F5B544',n:s.cut||0},
    {k:'stop',lb:'该止损',c:'#14C88A',n:s.stop||0}
  ];
  var sh='';
  for(var i=0;i<stDefs.length;i++){
    var d=stDefs[i], on=filter===d.k;
    sh+='<div class="st" style="'+(on?('border-color:'+d.c+';'):'')+'" onclick="setFilter(filter===\''+d.k+'\'?\'all\':\''+d.k+'\')"><div class="num" style="color:'+d.c+'">'+d.n+'</div><div class="lb">'+d.lb+'</div></div>';
  }
  document.getElementById('stats').innerHTML=sh;
  var chips=[['all','全部'],['buy','该买'],['hold','该拿'],['cut','该减'],['stop','该止损'],['watching','盯盘中']];
  var ch='';
  for(var j=0;j<chips.length;j++){
    ch+='<div class="chip'+(filter===chips[j][0]?' on':'')+'" onclick="setFilter(\''+chips[j][0]+'\')">'+chips[j][1]+'</div>';
  }
  document.getElementById('chips').innerHTML=ch;
  document.getElementById('summaryMeta').textContent='共 '+(s.total||0)+' 只 · 盯盘中 '+(s.strict_on||0)+' 只 · 点卡片看详细技术面';
  var list=[];
  for(var m=0;m<rows.length;m++){
    var r=rows[m];
    if(filter==='watching'&&!r.strict_on)continue;
    if(filter!=='all'&&filter!=='watching'&&r.bucket!==filter)continue;
    list.push(r);
  }
  if(!list.length){document.getElementById('list').innerHTML='<div class="empty">该分组暂无股票</div>';return;}
  var h='';
  for(var k=0;k<list.length;k++){
    var r=list[k], bc=bucketColor(r.bucket), bg=bucketBg(r.bucket), pc=pctColor(r.pct);
    h+='<div class="card'+(r.bucket==='stop'?' stop_card':'')+'" onclick="cardTap(\''+r.secid+'\',event)">';
    h+='<div class="chead"><div><div><span class="nm">'+esc(r.name)+'</span><span class="cd">'+esc(r.symbol)+'</span></div>';
    h+=(r.strict_on?'<span class="badge">● 自动盯盘中</span>':'')+'</div>';
    h+='<div class="pcol"><div class="pr" style="color:'+pc+'">'+esc(r.price_text)+'</div><div class="pc" style="color:'+pc+'">'+esc(r.pct_text)+'</div></div></div>';
    h+='<div class="arow"><span class="pill" style="color:'+bc+';background:'+bg+'">'+esc(r.bucket_label)+'</span><span class="act" style="color:'+bc+'">'+esc(r.action_label)+'</span><span class="sc">评分 '+(r.score==null?'--':r.score)+'</span></div>';
    h+='<div class="grid3"><div class="cell"><div class="t">买入参考区</div><div class="v" style="color:#FF7585">'+esc(r.buy_zone_text)+'</div></div>';
    h+='<div class="cell"><div class="t">止损点</div><div class="v" style="color:#14C88A">'+esc(r.stop_text)+'</div></div>';
    h+='<div class="cell"><div class="t">止盈 T1 / T2</div><div class="v" style="color:#F5B544">'+esc(r.tp_text)+'</div></div></div>';
    h+='<div class="rs">'+esc(r.reason)+'</div>';
    if(expanded[r.secid]){
      var op=(r.opportunities||[]).map(function(x){return '<div class="opp">机会：'+esc(x)+'</div>';}).join('');
      var rk=(r.risks||[]).map(function(x){return '<div class="rsk">风险：'+esc(x)+'</div>';}).join('');
      h+='<div class="more"><div style="color:#E8EEF7;font-weight:600;margin-bottom:4px;">'+esc(r.position_advice)+'</div>'+op+rk+'</div>';
    }
    h+='<div class="cfoot">';
    h+='<button class="btn primary" onclick="openDetail(\''+r.secid+'\');return false;">详细技术面 ›</button>';
    h+=r.strict_on?'<button class="btn warn" onclick="act(\'disable_strict\',\''+r.secid+'\');return false;">停用盯盘</button>':'<button class="btn" onclick="act(\'apply_strict\',\''+r.secid+'\');return false;">开启盯盘</button>';
    h+='</div></div>';
  }
  document.getElementById('list').innerHTML=h;
}
function cardTap(sid,ev){
  if(ev&&ev.target&&ev.target.tagName==='BUTTON')return;
  openDetail(sid);
}
function manualRefresh(){
  showToast('已通知电脑后台刷新全部自选，几秒后自动更新…');
  postJson({action:'refresh_batch'}).then(function(d){showToast(d.message||'已触发刷新');setTimeout(load,3000);}).catch(function(){showToast('网络请求失败');});
}
function act(a,sid,cb){
  showToast('指令已发送到电脑端…');
  postJson({action:a,secid:sid}).then(function(d){
    showToast(d.message||'已处理');
    load();
    if(cb)cb(d);
  }).catch(function(){showToast('请求失败，请检查手机与电脑连接');});
}

/* ---------- 深度技术分析页 ---------- */
function openDetail(sid,force){
  detailSecid=sid;detailData=null;
  document.getElementById('viewMain').style.display='none';
  document.getElementById('viewDetail').style.display='block';
  document.getElementById('dName').textContent=sid.split('.')[1]||sid;
  document.getElementById('dSub').textContent='正在获取数据…';
  document.getElementById('detailBody').innerHTML='<div class="loading">正在拉取实时行情与日K数据…<br>计算趋势 / MACD / KDJ / RSI / 量价 / 均线位置</div>';
  window.scrollTo(0,0);
  refreshCurrentDetail(!!force);
}
function refreshCurrentDetail(force){
  if(!detailSecid)return;
  var seq=++detailReqSeq, sid=detailSecid;
  fetch('/api/detail?secid='+encodeURIComponent(sid)+(force?'&force=1':'')+'&_='+Date.now(),{cache:'no-store'})
    .then(function(r){return r.json();})
    .then(function(d){
      if(seq!==detailReqSeq)return;
      if(!d.ok){document.getElementById('detailBody').innerHTML='<div class="empty">'+esc(d.message||'获取失败')+'</div>';return;}
      detailData=d;
      document.getElementById('dName').textContent=(d.name||'')+' ('+(d.symbol||sid.split('.')[1])+')';
      document.getElementById('dSub').textContent='现价 '+esc(d.price_text)+'  '+esc(d.pct_text)+' · K线截至 '+esc(d.last_date||'--');
      renderDetail(d);
    })
    .catch(function(){if(seq===detailReqSeq)document.getElementById('detailBody').innerHTML='<div class="empty">网络连接失败，请稍后点「刷新」重试</div>';});
}
function closeDetail(){
  detailSecid='';detailReqSeq++;
  document.getElementById('viewDetail').style.display='none';
  document.getElementById('viewMain').style.display='block';
  load();
}
function lookupCode(){
  var code=document.getElementById('codeInput').value.replace(/^\s+|\s+$/g,'');
  if(!code){showToast('请输入股票或基金代码，例如 159327');return;}
  showToast('正在查询 '+code+' …');
  fetch('/api/lookup?code='+encodeURIComponent(code),{cache:'no-store'}).then(function(r){return r.json();}).then(function(d){
    if(d.ok&&d.secid){openDetail(d.secid,true);}
    else showToast(d.message||'未找到该代码对应的标的');
  }).catch(function(){showToast('查询失败，请检查网络');});
}
function renderDetail(d){
  var adv=d.advice||{}, diag=d.diag||{}, lv=d.levels||{}, pl=d.plan||{};
  var pc=pctColor(d.pct), sc=diag.score, tcol=toneColor(diag.tone);
  var h='';
  // 顶部概览
  h+='<div class="hero"><div class="hero-top"><div><div class="bigp" style="color:'+pc+'">'+esc(d.price_text)+'</div><div style="font-size:14px;font-weight:700;color:'+pc+';margin-top:4px;">'+esc(d.pct_text)+'</div></div>';
  h+='<div style="text-align:center;"><div class="badge-score" style="border-color:'+tcol+'"><div class="sv" style="color:'+tcol+'">'+(sc==null?'--':sc)+'</div><div class="sl">综合评分</div></div><div style="font-size:12px;font-weight:700;color:'+tcol+';margin-top:4px;">'+esc(diag.rating||'')+'</div></div></div>';
  h+='<div class="actbanner" style="border-left:3px solid '+(adv.action_color||'#7CC4FF')+'"><div class="ab-title" style="color:'+(adv.action_color||'#7CC4FF')+'">操作提示：'+esc(adv.action_label||'--')+'</div>';
  h+='<div class="ab-pos">'+esc(adv.position_advice||'')+'</div><div class="ab-one">'+esc(adv.one_liner||diag.summary||'')+'</div></div>';
  // 快捷按钮
  h+='<div class="cfoot" style="margin-top:11px;">';
  if(d.in_watchlist){
    h+='<button class="btn ghost off" onclick="return false;">✓ 已在自选股</button>';
  }else{
    h+='<button class="btn primary" onclick="detailAddWatch()">+ 加入自选</button>';
  }
  if(d.strict_on){
    h+='<button class="btn warn" onclick="detailStrict(false)">停用自动盯盘</button>';
  }else{
    h+='<button class="btn" onclick="detailStrict(true)">开启自动盯盘</button>';
  }
  h+='</div></div>';

  // 关键买卖点位
  h+='<div class="stitle">核心买卖与风控点位</div><div class="card" style="margin-bottom:0;">';
  h+='<div class="kvgrid">';
  h+='<div class="kv"><div class="k">买入参考区</div><div class="val" style="color:#FF7585">'+fp(adv.buy_low)+'~'+fp(adv.buy_high)+'</div><div class="sub muted">回踩低吸带</div></div>';
  h+='<div class="kv"><div class="k">突破买点</div><div class="val" style="color:#7CC4FF">'+fp(adv.buyout_price)+'</div><div class="sub muted">放量突破跟随</div></div>';
  h+='<div class="kv"><div class="k">移动防守</div><div class="val" style="color:#F5B544">'+fp(adv.trail_stop)+'</div><div class="sub muted">跌破减仓保护</div></div>';
  h+='<div class="kv"><div class="k">严格止损点</div><div class="val" style="color:#14C88A">'+fp(adv.stop_loss)+'</div><div class="sub" style="color:#14C88A">'+pctTxt(adv.stop_pct)+' 空间</div></div>';
  h+='<div class="kv"><div class="k">止盈点 T1</div><div class="val" style="color:#F5B544">'+fp(adv.tp1)+'</div><div class="sub" style="color:#F5B544">+'+Number(adv.tp1_pct||0).toFixed(1)+'%</div></div>';
  h+='<div class="kv"><div class="k">止盈点 T2</div><div class="val" style="color:#F5B544">'+fp(adv.tp2)+'</div><div class="sub" style="color:#F5B544">+'+Number(adv.tp2_pct||0).toFixed(1)+'%</div></div>';
  h+='</div><div class="srline"><span>下方支撑：<b style="color:#E8EEF7">'+fp(lv.support1)+' / '+fp(lv.support2)+'</b></span><span>上方压力：<b style="color:#E8EEF7">'+fp(lv.resistance1)+' / '+fp(lv.resistance2)+'</b></span></div></div>';

  // K线图
  if(d.kline&&d.kline.bars&&d.kline.bars.length){
    h+='<div class="stitle">日K走势与均线（近 '+d.kline.bars.length+' 个交易日）</div><div class="card" style="margin-bottom:0;">';
    h+='<div class="legend"><span class="lg"><i style="background:#E8EEF7"></i>MA5</span><span class="lg"><i style="background:#F5B544"></i>MA10</span><span class="lg"><i style="background:#B37FEB"></i>MA20</span><span class="lg"><i style="background:#14C88A"></i>止损线</span><span class="lg"><i style="background:#F5B544"></i>止盈T1</span></div>';
    h+='<canvas id="kcanvas" height="250"></canvas>';
    h+='<div class="muted smtxt" style="margin-top:6px;text-align:center;">红K=上涨 / 绿K=下跌 · 下方柱为成交量</div></div>';
  }

  // 均线系统
  var mp=d.ma_position||{}, mrows=mp.rows||[];
  if(mrows.length){
    h+='<div class="stitle">均线系统（5 / 21 / 34 / 55 / 610 日）</div><div class="card" style="margin-bottom:0;">';
    h+='<div style="font-size:13px;font-weight:700;color:'+toneColor(mp.align_tone)+';margin-bottom:5px;">'+esc(mp.align_label)+'　<span style="color:#B7C5D8;font-weight:400;">'+(mp.above_count||0)+'/'+ (mp.total_valid||0) +' 条均线上方</span></div>';
    h+='<div class="muted smtxt" style="margin-bottom:8px;line-height:1.5;">'+esc(mp.summary_text||'')+'<br>最近支撑：'+esc(mp.support_text||'--')+' ｜ 最近压力：'+esc(mp.resistance_text||'--')+'</div>';
    h+='<div class="mrow head"><span style="width:23%;">均线(颜色)</span><span style="width:18%;text-align:right;">数值</span><span style="width:15%;text-align:right;">位置</span><span style="width:19%;text-align:right;">乖离</span><span style="flex:1;text-align:right;">方向/角色</span></div>';
    for(var i=0;i<mrows.length;i++){
      var mr=mrows[i], col=MA_COLORS[mr.period]||'#E8EEF7';
      h+='<div class="mrow"><span style="width:23%;color:'+col+';font-weight:700;">'+(MA_NAMES[mr.period]||('MA'+mr.period))+'</span>';
      h+='<span style="width:18%;text-align:right;font-family:Menlo,Consolas,monospace;">'+esc(mr.ma_text)+'</span>';
      h+='<span style="width:15%;text-align:right;color:'+(mr.above?'#F6465D':'#14C88A')+';">'+esc(mr.pos_text)+'</span>';
      h+='<span style="width:19%;text-align:right;font-family:Menlo,Consolas,monospace;">'+esc(mr.dev_text)+'</span>';
      h+='<span style="flex:1;text-align:right;font-size:11px;color:#B7C5D8;">'+esc(mr.slope_text)+' '+esc(mr.role)+'</span></div>';
    }
    h+='</div>';
  }

  // 六维体检
  var dims=diag.dimensions||[];
  if(dims.length){
    h+='<div class="stitle">六维技术体检</div><div class="card" style="margin-bottom:0;">';
    for(var j=0;j<dims.length;j++){
      var dm=dims[j];
      h+='<div class="dim"><div class="dim-top"><span class="dim-name">'+esc(dm.name)+'</span><span class="dim-grade" style="color:'+toneColor(dm.tone)+'">'+esc(dm.grade)+'</span></div><div class="dim-det">'+esc(dm.detail)+'</div></div>';
    }
    h+='</div>';
  }

  // 买入机会信号
  var bs=diag.buy_signals||[], rs=diag.risk_signals||[], is=diag.info_signals||[];
  h+='<div class="stitle">买入 / 偏多信号（'+bs.length+'）</div><div class="card" style="margin-bottom:0;">';
  if(bs.length){
    for(var b=0;b<bs.length;b++)h+=renderSig(bs[b],'buy');
  }else{
    h+='<div class="muted smtxt">当前未触发明确买入共振信号，宁可等待也不追高。</div>';
  }
  h+='</div>';

  h+='<div class="stitle">风险 / 卖出警示（'+rs.length+'）</div><div class="card" style="margin-bottom:0;">';
  if(rs.length){
    for(var r=0;r<rs.length;r++)h+=renderSig(rs[r],'risk');
  }
  if(is.length){
    for(var n=0;n<is.length;n++)h+=renderSig(is[n],'info');
  }
  h+='</div>';

  // 操作策略
  if(pl.buy||pl.hold){
    h+='<div class="stitle">分场景操作策略</div><div class="card" style="margin-bottom:0;">';
    h+='<div class="plabel">▸ 买入策略</div><div class="plantxt">'+esc(pl.buy||'')+'</div>';
    h+='<div class="plabel">▸ 持仓与止损策略</div><div class="plantxt" style="margin-bottom:0;">'+esc(pl.hold||'')+'</div></div>';
  }

  // 详细指标数值
  h+='<div class="stitle">详细指标数值</div><div class="card" style="margin-bottom:0;"><div class="infogrid">';
  var igs=[
    ['5日涨跌',pctTxt(lv.chg5)],['20日涨跌',pctTxt(lv.chg20)],['20日乖离率',(lv.bias20==null?'--':Number(lv.bias20).toFixed(2)+'%')],
    ['量比',lv.vol_ratio==null?'--':Number(lv.vol_ratio).toFixed(2)],['当日振幅',Number(lv.amp||0).toFixed(2)+'%'],['换手率',d.turnover_text],
    ['MACD柱',lv.hist==null?'--':Number(lv.hist).toFixed(3)],['KDJ K/D/J',(lv.kdj_k==null?'--':Number(lv.kdj_k).toFixed(0)+'/'+Number(lv.kdj_d).toFixed(0)+'/'+Number(lv.kdj_j).toFixed(0))],['RSI6 / RSI14',(lv.rsi6==null?'--':Number(lv.rsi6).toFixed(0)+' / '+Number(lv.rsi14).toFixed(0))],
    ['布林上轨',fp(lv.boll_up)],['布林中轨',fp(lv.boll_mid)],['布林下轨',fp(lv.boll_low)],
    ['20日年化波动',Number(lv.volatility_20d||0).toFixed(1)+'%'],['20日最大回撤',Number(lv.mdd20||0).toFixed(1)+'%'],['ATR14波动值',fp(lv.atr14)],
    ['市盈率PE',d.pe==null?'--':Number(d.pe).toFixed(1)],['市净率PB',d.pb==null?'--':Number(d.pb).toFixed(2)],['K线样本',(d.bar_count||0)+'根']
  ];
  for(var g=0;g<igs.length;g++)h+='<div class="ig"><div class="ik">'+igs[g][0]+'</div><div class="iv">'+esc(igs[g][1])+'</div></div>';
  h+='</div><div class="muted smtxt" style="margin-top:8px;line-height:1.5;">说明：以上由技术指标规则模型自动计算，仅供学习参考，不构成投资建议，请结合大盘与仓位控制风险。</div></div>';

  document.getElementById('detailBody').innerHTML=h;
  drawKChart(d);
}
function renderSig(s,kind){
  var col=kind==='buy'?'#FF7585':(kind==='risk'?'#5ADEB0':'#7CC4FF');
  var cls=kind==='risk'?'sig-pr':'sig-p';
  return '<div class="sig"><div class="sig-t"><span style="color:'+col+'">'+esc(s.title)+'</span><span class="str-tag">强度 '+esc(s.strength)+'</span></div><div class="'+cls+'">白话解读：'+esc(s.plain||'')+'</div><div class="sig-d">'+esc(s.detail||'')+'</div></div>';
}
function detailAddWatch(){
  if(!detailData||!detailData.secid)return;
  var sid=detailData.secid;
  postJson({action:'add_watch',secids:[sid]}).then(function(res){
    showToast(res.message||'已处理');
    if(res.ok){detailData.in_watchlist=true;renderDetail(detailData);}
    load();
  }).catch(function(){showToast('加入自选失败');});
}
function detailStrict(on){
  if(!detailData)return;
  var sid=detailData.secid;
  act(on?'apply_strict':'disable_strict',sid,function(res){
    if(res.ok){detailData.strict_on=on;renderDetail(detailData);}
  });
}

/* K线 Canvas 绘制（兼容高分屏） */
function drawKChart(d){
  var cv=document.getElementById('kcanvas');
  if(!cv||!d.kline)return;
  var bars=d.kline.bars||[], ma5=d.kline.ma5||[], ma10=d.kline.ma10||[], ma20=d.kline.ma20||[];
  if(!bars.length)return;
  var cssW=cv.clientWidth||340, cssH=250;
  var dpr=window.devicePixelRatio||1;
  cv.width=Math.round(cssW*dpr);cv.height=Math.round(cssH*dpr);
  cv.style.height=cssH+'px';
  var ctx=cv.getContext('2d');
  ctx.scale(dpr,dpr);
  var padL=6,padR=48,padT=8,volH=38,gap=10,padB=4;
  var plotW=cssW-padL-padR, priceH=cssH-padT-volH-gap-padB;
  var n=bars.length, minP=Infinity, maxP=-Infinity, maxV=0;
  for(var i=0;i<n;i++){
    if(bars[i].l<minP)minP=bars[i].l;
    if(bars[i].h>maxP)maxP=bars[i].h;
    if(bars[i].v>maxV)maxV=bars[i].v;
  }
  var pad=(maxP-minP)*0.05||minP*0.01;minP-=pad;maxP+=pad;
  function yP(p){return padT+(maxP-p)/(maxP-minP||1)*priceH;}
  // 网格与右侧刻度
  ctx.strokeStyle='#1D2A3D';ctx.lineWidth=1;ctx.fillStyle='#7E90A8';ctx.font='10px Menlo, monospace';
  var ticks=[maxP,(maxP+minP)/2,minP];
  for(var t=0;t<3;t++){
    var yy=Math.round(yP(ticks[t]))+0.5;
    ctx.beginPath();ctx.moveTo(padL,yy);ctx.lineTo(padL+plotW,yy);ctx.stroke();
    ctx.fillText(fp(ticks[t]),padL+plotW+4,yy+3);
  }
  var bw=plotW/n;
  // 成交量
  for(var v=0;v<n;v++){
    var b=bars[v], vh=maxV>0?(b.v/maxV)*volH:0;
    ctx.fillStyle=b.c>=b.o?'rgba(246,70,93,0.55)':'rgba(20,200,138,0.55)';
    ctx.fillRect(padL+v*bw+Math.max(0,(bw-Math.max(1,bw*0.65))/2),padT+priceH+gap+(volH-vh),Math.max(1,bw*0.65),vh);
  }
  // K线
  for(var k=0;k<n;k++){
    var br=bars[k], up=br.c>=br.o, col=up?'#F6465D':'#14C88A';
    var xc=padL+(k+0.5)*bw, bodyW=Math.max(1,bw*0.65);
    ctx.strokeStyle=col;ctx.fillStyle=col;ctx.lineWidth=1;
    ctx.beginPath();ctx.moveTo(xc,yP(br.h));ctx.lineTo(xc,yP(br.l));ctx.stroke();
    var y1=yP(Math.max(br.o,br.c)), y2=yP(Math.min(br.o,br.c)), bh=Math.max(1,y2-y1);
    ctx.fillRect(xc-bodyW/2,y1,bodyW,bh);
  }
  // MA线
  function drawMA(arr,color){
    ctx.strokeStyle=color;ctx.lineWidth=1.2;ctx.beginPath();
    var started=false;
    for(var m=0;m<arr.length&&m<n;m++){
      if(arr[m]===null||arr[m]===undefined)continue;
      var x=padL+(m+0.5)*bw, y=yP(arr[m]);
      if(!started){ctx.moveTo(x,y);started=true;}else ctx.lineTo(x,y);
    }
    ctx.stroke();
  }
  drawMA(ma5,'#E8EEF7');drawMA(ma10,'#F5B544');drawMA(ma20,'#B37FEB');
  // 参考虚线：止损 / 止盈T1（只画落在图内区间里的）
  function dashedLine(p,color,label){
    if(!p||p<minP||p>maxP)return;
    var yy=yP(p);
    ctx.save();ctx.setLineDash([4,3]);ctx.strokeStyle=color;ctx.lineWidth=1;
    ctx.beginPath();ctx.moveTo(padL,yy);ctx.lineTo(padL+plotW,yy);ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle=color;ctx.font='bold 9px sans-serif';
    ctx.fillText(label+' '+fp(p),padL+2,yy-2);
    ctx.restore();
  }
  dashedLine(d.advice&&d.advice.stop_loss,'#14C88A','止损');
  dashedLine(d.advice&&d.advice.tp1,'#F5B544','止盈');
  // 首尾日期
  ctx.fillStyle='#7E90A8';ctx.font='10px sans-serif';
  ctx.fillText(bars[0].d,padL,cssH-0);
  ctx.fillText(bars[n-1].d,padL+plotW-32,cssH-0);
}

/* ---------- 智能选股 ---------- */
function renderScreenControls(){
  var sh='';
  for(var i=0;i<STRATEGIES.length;i++){
    sh+='<div class="wchip'+(curStrategy===STRATEGIES[i].k?' on':'')+'" onclick="pickStrategy(\''+STRATEGIES[i].k+'\')">'+STRATEGIES[i].l+'</div>';
  }
  document.getElementById('stratChips').innerHTML=sh;
  var desc='';
  for(var j=0;j<STRATEGIES.length;j++)if(STRATEGIES[j].k===curStrategy)desc=STRATEGIES[j].d;
  document.getElementById('stratDesc').textContent=desc;
  var ph='';
  for(var p=0;p<POOLS.length;p++){
    ph+='<div class="wchip'+(curPool===POOLS[p].k?' on':'')+'" onclick="pickPool(\''+POOLS[p].k+'\')">'+POOLS[p].l+'</div>';
  }
  document.getElementById('poolChips').innerHTML=ph;
}
function pickStrategy(k){curStrategy=k;renderScreenControls();}
function pickPool(k){curPool=k;renderScreenControls();}
function startScreen(){
  var exSt=document.getElementById('exStChk').checked;
  showToast('已开始后台选股，扫描进度会自动更新');
  postJson({action:'start_screen',strategy:curStrategy,pool:curPool,ex_st:exSt}).then(function(d){
    if(d.message)showToast(d.message);
    pollScreenStatus();
  }).catch(function(){showToast('启动选股失败，请检查连接');});
}
function pollScreenStatus(){
  fetch('/api/screen_status?_='+Date.now(),{cache:'no-store'}).then(function(r){return r.json();}).then(function(d){
    var prevEtfRun=etfScreenState.running, prevStockRun=stockScreenState.running;
    if(d.etf)etfScreenState=d.etf;else if(d.mode==='etf')etfScreenState=d;
    if(d.stock)stockScreenState=d.stock;else if(d.mode==='stock')stockScreenState=d;
    screenState=(curScreenMode==='etf')?etfScreenState:stockScreenState;
    screenFetchedOnce=true;
    renderScreenResults();
    if(screenTimer){clearTimeout(screenTimer);screenTimer=null;}
    if(etfScreenState.running||stockScreenState.running){
      screenTimer=setTimeout(pollScreenStatus,1500);
    }
    var viewDetailOpen=document.getElementById('viewDetail').style.display!=='none';
    if(prevEtfRun&&!etfScreenState.running&&curTab==='screen'&&curScreenMode==='etf'&&!viewDetailOpen){
      if(!etfScreenState.error)document.getElementById('etfAutoHint').textContent='· 精选完成，点结果看技术面';
      setTimeout(function(){scrollToEtfTop();},80);
    }
    if(prevStockRun&&!stockScreenState.running&&curTab==='screen'&&curScreenMode==='stock'&&!viewDetailOpen){
      if(!stockScreenState.error)showToast('个股选股完成，共 '+(stockScreenState.rows||[]).length+' 只入选');
    }
    maybeAutoEtfScreen();
  }).catch(function(){
    if(screenTimer){clearTimeout(screenTimer);screenTimer=null;}
  });
}
function scrollToEtfTop(){
  var el=document.getElementById('etfTopPanel');
  if(el){var y=el.getBoundingClientRect().top+(window.pageYOffset||window.scrollY||0)-8;window.scrollTo(0,Math.max(0,y));}
}
function stopEv(ev){if(ev){ev.stopPropagation();if(ev.stopImmediatePropagation)ev.stopImmediatePropagation();if(ev.preventDefault)ev.preventDefault();}}
function s_hasRows(){return !!(screenState&&screenState.rows&&screenState.rows.length);}
function maybeAutoEtfScreen(){
  if(autoEtfRan||curTab!=='screen'||curScreenMode!=='etf')return;
  if(!screenFetchedOnce){pollScreenStatus();return;}
  if(etfScreenState.running){autoEtfRan=true;return;}
  if(!boardsList.length){if(!boardsLoading)loadStrongBoards(false);return;}
  if(etfScreenState.rows&&etfScreenState.rows.length){autoEtfRan=true;renderScreenResults();return;}
  autoEtfRan=true;
  var cnt=0;for(var k in selBoards){if(selBoards.hasOwnProperty(k))cnt++;}
  if(!cnt){for(var i=0;i<boardsList.length&&i<3;i++)selBoards[boardsList[i].code]=boardsList[i];}
  startEtfScreen(false,true);
}
function renderEtfControls(){
  var etfOn=curScreenMode==='etf';
  document.getElementById('segEtf').className=etfOn?'on':'';
  document.getElementById('segStock').className=etfOn?'':'on';
  document.getElementById('etfScreenWrap').style.display=etfOn?'block':'none';
  document.getElementById('stockScreenWrap').style.display=etfOn?'none':'block';

  var bt=[['hy','一级行业'],['hy2','二级行业'],['gn','概念板块']];
  var h='';
  for(var i=0;i<bt.length;i++)h+='<div class="wchip'+(curBType===bt[i][0]?' on':'')+'" onclick="pickBType(\''+bt[i][0]+'\')">'+bt[i][1]+'</div>';
  document.getElementById('boardTypeChips').innerHTML=h;

  var bs=[['score','综合强度'],['pct','今日涨幅'],['d5','近5日涨幅'],['inflow','主力净流入'],['in5','5日主力净流入']];
  var h2='';
  for(var j=0;j<bs.length;j++)h2+='<div class="wchip'+(curBSort===bs[j][0]?' on':'')+'" onclick="pickBSort(\''+bs[j][0]+'\')">'+bs[j][1]+'</div>';
  document.getElementById('boardSortChips').innerHTML=h2;

  var sh='';
  for(var k=0;k<ETF_STRATS.length;k++)sh+='<div class="wchip'+(curEtfStrategy===ETF_STRATS[k].k?' on':'')+'" onclick="pickEtfStrategy(\''+ETF_STRATS[k].k+'\')">'+ETF_STRATS[k].l+'</div>';
  document.getElementById('etfStratChips').innerHTML=sh;
  var d='';
  for(var m=0;m<ETF_STRATS.length;m++)if(ETF_STRATS[m].k===curEtfStrategy)d=ETF_STRATS[m].d;
  document.getElementById('etfStratDesc').textContent=d;
  renderBoardList();
}
function switchScreenMode(m){curScreenMode=m;screenState=(m==='etf')?etfScreenState:stockScreenState;renderEtfControls();renderScreenResults();if(m==='etf'&&!boardsList.length&&!boardsLoading)loadStrongBoards(false);else if(m==='etf')maybeAutoEtfScreen();pollScreenStatus();}
function pickBType(t){curBType=t;selBoards={};boardsAutoPicked=false;autoEtfRan=false;renderEtfControls();loadStrongBoards(false);}
function pickBSort(s){curBSort=s;renderEtfControls();loadStrongBoards(true);}
function pickEtfStrategy(k){curEtfStrategy=k;renderEtfControls();}
function yiTxt(v){if(v===null||v===undefined)return '--';return (v>=0?'+':'')+(v/1e8).toFixed(2)+'亿';}

function loadStrongBoards(force){
  if(boardsLoading)return;
  boardsLoading=true;
  document.getElementById('boardList').innerHTML='<div class="empty">正在获取最新板块排行…</div>';
  fetch('/api/strong_boards?btype='+curBType+'&sort='+curBSort+(force?'&force=1':'')+'&_='+Date.now(),{cache:'no-store'})
    .then(function(r){return r.json();}).then(function(d){
      boardsLoading=false;
      if(!d.ok){document.getElementById('boardList').innerHTML='<div class="empty">'+esc(d.message||'板块数据获取失败')+'</div>';return;}
      boardsList=d.boards||[];
      if(!boardsAutoPicked){
        selBoards={};
        for(var i=0;i<boardsList.length&&i<3;i++)selBoards[boardsList[i].code]=boardsList[i];
        boardsAutoPicked=true;
      }else{
        // Refresh selected board snapshots with fresh metrics; drop ones no longer in top list? Keep user's choice.
        var map={};
        for(var j=0;j<boardsList.length;j++)map[boardsList[j].code]=boardsList[j];
        for(var k in selBoards){if(selBoards.hasOwnProperty(k)&&map[k])selBoards[k]=map[k];}
      }
      try{renderBoardList();}catch(e1){}
      try{renderScreenResults();}catch(e2){}
      try{maybeAutoEtfScreen();}catch(e3){}
    })
    .catch(function(){boardsLoading=false;document.getElementById('boardList').innerHTML='<div class="empty">板块加载较慢或网络波动，点「刷新」重试（上方也可直接手动点精选）</div>';renderScreenResults();});
}
function shortEtfName(nm){nm=String(nm||'');return nm.length>9?nm.slice(0,9)+'…':nm;}
function renderBoardList(){
  var cnt=0;
  for(var key in selBoards){if(selBoards.hasOwnProperty(key))cnt++;}
  document.getElementById('selBoardCount').textContent='已选 '+cnt+' 个板块';
  if(!boardsList.length){document.getElementById('boardList').innerHTML='<div class="empty">暂无板块数据</div>';return;}
  var h='';
  var showN=Math.min(boardsList.length,30);
  for(var i=0;i<showN;i++){
    var b=boardsList[i], on=!!selBoards[b.code];
    h+='<div class="bcard'+(on?' sel':'')+'" onclick="toggleBoard(\''+b.code+'\')">';
    h+='<div class="btop"><div class="bleft"><div class="bchk">'+(on?'✓':'')+'</div><span class="brk">#'+(i+1)+'</span><span class="bname">'+esc(b.name)+'</span></div>';
    h+='<span class="bscore">强度 '+esc(b.strength_score)+'</span></div>';
    h+='<div class="bmetrics">';
    h+='<span class="bm">今日 <b style="color:'+pctColor(b.change_pct)+'">'+pctTxt(b.change_pct)+'</b></span>';
    h+='<span class="bm">5日 <b style="color:'+pctColor(b.change_d5)+'">'+pctTxt(b.change_d5)+'</b></span>';
    h+='<span class="bm">20日 <b style="color:'+pctColor(b.change_d20)+'">'+pctTxt(b.change_d20)+'</b></span>';
    h+='<span class="bm">主力 <b style="color:'+(b.main_inflow>=0?'#F6465D':'#14C88A')+'">'+yiTxt(b.main_inflow)+'</b></span>';
    h+='</div>';
    var es=b.etfs||[];
    h+='<div class="etf-sec"><div class="etf-sec-hd"><span>对应ETF（点名称看技术面）</span><span class="b-mini-btn" onclick="screenSingleBoard(\''+b.code+'\',event)">精选此板块ETF</span></div>';
    if(es.length){
      h+='<div class="etf-chip-row">';
      for(var k=0;k<es.length;k++){
        var e=es[k];
        h+='<div class="etf-chip-wrap"><span class="etf-chip" onclick="etfChipOpen(\''+e.secid+'\',event)">'+esc(shortEtfName(e.name))+'<small style="color:'+pctColor(e.pct)+'">'+esc(e.pct_text)+'</small></span>';
        h+='<span class="add-mini'+(e.in_watchlist?' added':'')+'" onclick="etfQuickAdd(\''+e.secid+'\',\''+b.code+'\',event)">'+(e.in_watchlist?'✓':'+')+'</span></div>';
      }
      h+='</div>';
    }else{
      h+='<div class="muted smtxt">点「精选此板块ETF」立即匹配计算</div>';
    }
    h+='</div></div>';
  }
  document.getElementById('boardList').innerHTML=h;
}
function toggleBoard(code){
  if(selBoards[code]){delete selBoards[code];}
  else{
    for(var i=0;i<boardsList.length;i++)if(boardsList[i].code===code)selBoards[code]=boardsList[i];
  }
  renderBoardList();
}
function resetTop3Boards(){
  selBoards={};
  for(var i=0;i<boardsList.length&&i<3;i++)selBoards[boardsList[i].code]=boardsList[i];
  renderBoardList();
}
function etfChipOpen(sid,ev){stopEv(ev);openDetail(sid);}
function screenSingleBoard(code,ev){
  stopEv(ev);
  var b=null;
  for(var i=0;i<boardsList.length;i++)if(boardsList[i].code===code)b=boardsList[i];
  if(!b)return;
  document.getElementById('etfAutoHint').textContent='· 正在单板块精选：'+b.name;
  showToast('正在精选「'+b.name+'」对应的场内ETF…');
  postJson({action:'start_etf_screen',boards:[{code:b.code,name:b.name}],strategy:curEtfStrategy,all_hot:false}).then(function(d){
    if(d.message&&!(d.ok&&d.running))showToast(d.message);
    pollScreenStatus();
    setTimeout(scrollToEtfTop,80);
  }).catch(function(){showToast('启动ETF筛选失败，请检查连接');});
}
function etfQuickAdd(sid,bcode,ev){
  stopEv(ev);
  postJson({action:'add_watch',secids:[sid]}).then(function(res){
    showToast(res.message||(res.ok?'已加入自选':'添加失败'));
    if(res.ok){
      for(var i=0;i<boardsList.length;i++)if(boardsList[i].code===bcode){
        var es=boardsList[i].etfs||[];
        for(var j=0;j<es.length;j++)if(es[j].secid===sid)es[j].in_watchlist=true;
      }
      var allr=[etfScreenState.rows||[], stockScreenState.rows||[]];
      for(var t=0;t<2;t++)for(var k=0;k<allr[t].length;k++)if(allr[t][k].secid===sid)allr[t][k].in_watchlist=true;
      renderBoardList();renderScreenResults();load();
    }
  }).catch(function(){showToast('网络失败，请重试');});
}
function startEtfScreen(allHot,isAuto){
  var arr=[];
  for(var k in selBoards){if(selBoards.hasOwnProperty(k))arr.push({code:selBoards[k].code,name:selBoards[k].name});}
  if(!allHot&&!arr.length){if(!isAuto)showToast('请先勾选至少1个强势板块');return;}
  var hint=allHot?'· 全市场热门ETF':('· 精选自：'+arr.slice(0,3).map(function(x){return x.name;}).join('、')+(arr.length>3?' 等'+arr.length+'个板块':''));
  document.getElementById('etfAutoHint').textContent=hint;
  if(!isAuto){
    showToast(allHot?'正在后台筛选全市场热门ETF…':('正在精选 '+arr.length+' 个板块的对应ETF…'));
  }
  postJson({action:'start_etf_screen',boards:allHot?[]:arr.slice(0,8),strategy:curEtfStrategy,all_hot:!!allHot}).then(function(d){
    if(d.message&&!(d.ok&&d.running))showToast(d.message);
    pollScreenStatus();
  }).catch(function(){showToast('启动ETF筛选失败，请检查连接');});
}

function renderScreenResults(){
  var isEtfTab=curScreenMode==='etf';
  var s=isEtfTab?etfScreenState:stockScreenState;
  screenState=s;
  var pct=s.total>0?Math.round((s.done||0)*100/s.total):0;
  var stxt=s.error?esc(s.error):(s.running?(esc(s.subtitle||'正在扫描')+'：'+(s.done||0)+' / '+(s.total||'?')):(s.subtitle?('已完成 · '+esc(s.subtitle)):'上次筛选已完成'));
  var timeHtml=s.time?('更新 '+s.time):'';
  var statusBoxId=isEtfTab?'etfStatusBox':'screenStatusBox';
  document.getElementById(statusBoxId).style.display=(s.running||s.time||s.error)?'block':'none';
  document.getElementById(isEtfTab?'etfBar':'screenBar').style.width=(s.running?Math.max(5,pct):(s.error?0:100))+'%';
  document.getElementById(isEtfTab?'etfStatusTxt':'screenStatusTxt').innerHTML=stxt;
  document.getElementById(isEtfTab?'etfCountTxt':'screenCountTxt').textContent=timeHtml;
  if(isEtfTab)document.getElementById('etfRunBtn').textContent=s.running?'扫描中…':'精选选中板块ETF';
  else document.getElementById('stockRunBtn').textContent=s.running?'扫描中…':'开始选股';

  var listId=isEtfTab?'etfList':'screenList';
  var rows=s.rows||[];
  if(!rows.length){
    var msg='';
    if(s.running){
      msg=isEtfTab?'正在自动精选强势板块对应的场内ETF，请稍候…（完成后自动显示到这里）':'正在后台选股扫描中，请稍候…';
    }else if(isEtfTab){
      if(boardsLoading||!boardsList.length)msg='正在加载强势板块并准备自动精选，首次约需几秒…';
      else msg='当前条件暂未筛出ETF，可换个策略或点下方按钮重新精选<br><br><button class="btn primary" onclick="startEtfScreen(false)">立即精选选中板块ETF</button>';
    }else{
      msg=s.error?'选股未完成，可换个策略或点「开始选股」重试':'上方选好策略和股票池，点「开始选股」即可（ETF在后台扫描也不影响个股选股）';
    }
    document.getElementById(listId).innerHTML='<div class="empty">'+msg+'</div>';
    return;
  }
  var h='<div class="muted smtxt" style="margin:0 2px 8px;">共 '+rows.length+' 只入选（点「详细技术面」看K线与指标，看好再「+ 加自选」）</div>';
  for(var i=0;i<rows.length;i++){
    var r=rows[i], pc=pctColor(r.change_pct);
    h+='<div class="card">';
    if(r.board_tags)h+='<div class="muted smtxt" style="margin-bottom:4px;color:#7CC4FF;">来自板块：'+esc(r.board_tags)+'</div>';
    h+='<div class="chead"><div><span class="nm">'+esc(r.name)+'</span><span class="cd">'+esc(r.symbol)+'</span></div>';
    h+='<div class="pcol"><div class="pr" style="color:'+pc+'">'+esc(r.price_text)+'</div><div class="pc" style="color:'+pc+'">'+esc(r.pct_text)+'</div></div></div>';
    if(r.tech_score!==null&&r.tech_score!==undefined){
      h+='<div class="arow" style="margin:7px 0;"><span class="pill" style="color:'+esc(r.action_color||'#7CC4FF')+';background:rgba(255,255,255,0.05);">'+esc(r.action_label||'')+'</span><span class="sc" style="margin-left:auto;">技术评分 <b style="color:#F5B544;font-size:15px;">'+esc(r.tech_score)+'</b></span></div>';
      h+='<div class="grid3"><div class="cell"><div class="t">买入参考区</div><div class="v" style="color:#FF7585">'+esc(r.buy_text||'--')+'</div></div>';
      h+='<div class="cell"><div class="t">止损点</div><div class="v" style="color:#14C88A">'+esc(r.stop_text||'--')+'</div></div>';
      h+='<div class="cell"><div class="t">止盈 T1 / T2</div><div class="v" style="color:#F5B544">'+esc(r.tp_text||'--')+'</div></div></div>';
    }
    if(r.metric)h+='<span class="metric">'+esc(r.metric)+'</span>';
    if(r.inflow_text&&r.inflow_text!=='—')h+='<span class="muted smtxt" style="margin-left:8px;">主力净流入 '+esc(r.inflow_text)+'</span>';
    h+='<div class="rs" style="margin-top:8px;">'+esc(r.reason)+'</div>';
    h+='<div class="cfoot">';
    h+='<button class="btn" onclick="openDetail(\''+r.secid+'\')">详细技术面</button>';
    if(r.in_watchlist){
      h+='<button class="btn ghost off" onclick="return false;">✓ 已在自选</button>';
    }else{
      h+='<button class="btn primary" onclick="screenAddWatch(\''+r.secid+'\',this)">+ 加自选</button>';
    }
    h+='</div></div>';
  }
  document.getElementById(listId).innerHTML=h;
}
function isEtfModeRows(r){return !!r.board_tags;}
function screenAddWatch(sid,btn){
  if(btn){btn.disabled=true;btn.textContent='添加中…';}
  postJson({action:'add_watch',secids:[sid]}).then(function(res){
    showToast(res.message||'已处理');
    if(res.ok){
      var allr=[etfScreenState.rows||[], stockScreenState.rows||[]];
      for(var t=0;t<2;t++)for(var i=0;i<allr[t].length;i++)if(allr[t][i].secid===sid)allr[t][i].in_watchlist=true;
      for(var j=0;j<boardsList.length;j++){
        var es=boardsList[j].etfs||[];
        for(var k=0;k<es.length;k++)if(es[k].secid===sid)es[k].in_watchlist=true;
      }
      renderScreenResults();renderBoardList();
    }else if(btn){btn.disabled=false;btn.textContent='+ 加自选';}
    load();
  }).catch(function(){
    showToast('网络失败，请重试');
    if(btn){btn.disabled=false;btn.textContent='+ 加自选';}
  });
}

/* ---------- 自选数据轮询 ---------- */
function load(){
  fetch('/api/data?_='+Date.now(),{cache:'no-store'}).then(function(r){return r.json();}).then(function(d){
    DATA=d;
    document.getElementById('dot').className='dot';
    document.getElementById('statusTxt').textContent='已连接电脑 · '+d.time;
    if(document.getElementById('viewDetail').style.display==='none')render();
  }).catch(function(){
    document.getElementById('dot').className='dot off';
    document.getElementById('statusTxt').textContent='连接断开，自动重连中';
  });
}
document.addEventListener('visibilitychange',function(){
  if(!document.hidden){
    load();
    if(curTab==='screen')pollScreenStatus();
    if(detailSecid&&document.getElementById('viewDetail').style.display!=='none')refreshCurrentDetail(false);
  }
});
renderScreenControls();
renderEtfControls();
load();
setInterval(function(){if(!document.hidden)load();},5000);
</script>
</body>
</html>

"""

    def _get_local_ipv4_list(self) -> list[str]:
        import socket
        ips = []
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
            s.close()
            if ip and not ip.startswith("127."):
                ips.append(ip)
        except Exception:
            pass
        try:
            for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
                if ip and not ip.startswith("127.") and ":" not in ip and ip not in ips:
                    ips.append(ip)
        except Exception:
            pass
        return ips or ["127.0.0.1"]

    def _mobile_web_urls(self) -> list[str]:
        port = getattr(self, "_mobile_web_port", None) or 8765
        return [f"http://{ip}:{port}" for ip in self._get_local_ipv4_list()]

    def _start_mobile_web_server(self) -> None:
        if getattr(self, "_mobile_httpd", None) is not None or getattr(self, "closed", False):
            return
        import socket
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        app_ref = self

        class _MobileHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _send(self, code: int, ctype: str, body: bytes):
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self.wfile.write(body)
                except (OSError, BrokenPipeError, ConnectionResetError):
                    pass

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                if path in ("/", "/index.html"):
                    self._send(200, "text/html; charset=utf-8", app_ref.MOBILE_WEB_HTML.encode("utf-8"))
                elif path == "/api/data":
                    data = getattr(app_ref, "_mobile_web_json_bytes", None)
                    if data is None:
                        data = json.dumps({"ok": True, "time": datetime.now().strftime("%H:%M:%S"), "rows": [], "summary": {}}, ensure_ascii=False).encode("utf-8")
                    self._send(200, "application/json; charset=utf-8", data)
                elif path == "/api/detail":
                    from urllib.parse import urlparse, parse_qs
                    qs = parse_qs(urlparse(self.path).query or "")
                    secid = (qs.get("secid") or [""])[0].strip()
                    force = (qs.get("force") or [""])[0] in ("1", "true", "yes")
                    try:
                        payload = app_ref._mobile_fetch_detail_payload(secid, force=force)
                    except Exception as exc:
                        payload = {"ok": False, "message": f"计算技术面失败：{exc}"}
                    self._send(200, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"))
                elif path == "/api/lookup":
                    from urllib.parse import urlparse, parse_qs
                    qs = parse_qs(urlparse(self.path).query or "")
                    code = (qs.get("code") or [""])[0].strip()
                    try:
                        payload = app_ref._mobile_lookup_code(code)
                    except Exception as exc:
                        payload = {"ok": False, "message": f"查询失败：{exc}"}
                    self._send(200, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"))
                elif path == "/api/screen_status":
                    payload = app_ref._mobile_screen_status_payload()
                    self._send(200, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"))
                elif path == "/api/strong_boards":
                    from urllib.parse import urlparse, parse_qs
                    qs = parse_qs(urlparse(self.path).query or "")
                    btype = (qs.get("btype") or ["hy"])[0]
                    bsort = (qs.get("sort") or ["score"])[0]
                    bforce = (qs.get("force") or [""])[0] in ("1", "true", "yes")
                    try:
                        payload = app_ref._mobile_strong_boards_payload(btype, bsort, bforce)
                    except Exception as exc:
                        payload = {"ok": False, "message": f"板块数据获取失败：{exc}"}
                    self._send(200, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"))
                elif path == "/api/strategy_alerts":
                    payload = app_ref._mobile_strategy_alerts_payload()
                    self._send(200, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"))
                elif path == "/favicon.ico":
                    self._send(204, "image/x-icon", b"")
                else:
                    self._send(404, "application/json; charset=utf-8", b'{"ok":false,"message":"not found"}')

            def do_POST(self):
                path = self.path.split("?", 1)[0]
                if path != "/api/action":
                    self._send(404, "application/json; charset=utf-8", b'{"ok":false}')
                    return
                try:
                    length = min(int(self.headers.get("Content-Length") or 0), 8192)
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    payload = json.loads(raw.decode("utf-8", errors="ignore") or "{}")
                except Exception:
                    payload = {}
                res = app_ref._handle_mobile_action(payload)
                self._send(200, "application/json; charset=utf-8", json.dumps(res, ensure_ascii=False).encode("utf-8"))

        class _Server(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        httpd = None
        port_used = None
        base_port = 8765
        try:
            cfg_port = int(self.config_data.get("mobile_web_port", 8765))
            if 1024 <= cfg_port <= 65535:
                base_port = cfg_port
        except Exception:
            pass
        for p in range(base_port, base_port + 12):
            try:
                httpd = _Server(("0.0.0.0", p), _MobileHandler)
                port_used = p
                break
            except OSError:
                continue
        if httpd is None:
            self._mobile_httpd = None
            return
        self._mobile_httpd = httpd
        self._mobile_web_port = port_used
        if not hasattr(self, "_mobile_detail_cache"):
            self._mobile_detail_cache = {}
            self._mobile_detail_lock = threading.Lock()
        if not hasattr(self, "_mscreen_lock"):
            self._mscreen_lock = threading.Lock()
            self._mscreen_slots = {}
        if not hasattr(self, "_m_boards_cache"):
            self._m_boards_cache = {}
        try:
            self._mobile_web_refresh_cache()
        except Exception:
            pass
        threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True).start()
        if not hasattr(self, "_mobile_cache_ticking"):
            self._mobile_cache_ticking = True
            self.after(3000, self._mobile_web_cache_tick)

    def _stop_mobile_web_server(self) -> None:
        httpd = getattr(self, "_mobile_httpd", None)
        if httpd is not None:
            self._mobile_httpd = None
            try:
                threading.Thread(target=httpd.shutdown, daemon=True).start()
            except Exception:
                pass

    def _mobile_web_cache_tick(self) -> None:
        if getattr(self, "closed", False) or getattr(self, "_mobile_httpd", None) is None:
            return
        try:
            self._mobile_web_refresh_cache()
        except Exception:
            pass
        self.after(3000, self._mobile_web_cache_tick)

    def _mobile_web_refresh_cache(self) -> None:
        rows = self._collect_daily_checkup_rows()
        summary = summarize_checkup(rows)
        out_rows = []
        for r in rows:
            out_rows.append({
                "secid": r["secid"], "name": r["name"], "symbol": r["symbol"],
                "bucket": r["bucket"], "bucket_label": r["bucket_label"],
                "action_label": r["action_label"], "score": r["score"],
                "price_text": r["price_text"], "pct_text": r["pct_text"], "pct": r["pct"],
                "buy_zone_text": r["buy_zone_text"], "stop_text": r["stop_text"], "tp_text": r["tp_text"],
                "vol_ratio_text": r["vol_ratio_text"], "strict_on": r["strict_on"], "strict_text": r["strict_text"],
                "reason": r["reason"], "one_liner": r["one_liner"], "position_advice": r["position_advice"],
                "opportunities": r["opportunities"], "risks": r["risks"],
            })
        payload = {
            "ok": True, "time": datetime.now().strftime("%H:%M:%S"),
            "date": datetime.now().strftime("%Y-%m-%d"),
            "summary": summary, "rows": out_rows,
        }
        self._mobile_web_json_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return payload

    def _handle_mobile_action(self, payload: dict) -> dict:
        action = str((payload or {}).get("action") or "")
        secid = str((payload or {}).get("secid") or "")
        done = threading.Event()
        box: dict = {}

        def run_on_main():
            try:
                if action == "apply_strict" and secid:
                    ok = bool(self._apply_tech_levels_to_plan(secid, switch_tab=False, silent_panel=True))
                    box["ok"] = ok
                    box["message"] = "已按最新技术点位开启自动止损止盈" if ok else "该股K线正在后台计算，将自动完成设置"
                elif action == "disable_strict" and secid:
                    ok, msg = self._set_strict_enabled_for(secid, False)
                    box["ok"], box["message"] = ok, msg
                elif action == "refresh_batch":
                    self._daily_checkup_refresh_all()
                    box["ok"], box["message"] = True, "已开始后台体检全部自选股，稍后自动更新"
                elif action == "add_watch":
                    raw_ids = payload.get("secids")
                    ids = [str(x).strip() for x in raw_ids] if isinstance(raw_ids, list) else ([secid] if secid else [])
                    box.update(self._mobile_add_secids(ids))
                elif action == "start_screen":
                    box.update(self._mobile_start_screen(payload))
                elif action == "start_etf_screen":
                    box.update(self._mobile_start_etf_screen(payload))
                else:
                    box["ok"], box["message"] = False, "参数不完整或操作不支持"
            except Exception as exc:
                box["ok"], box["message"] = False, f"执行失败：{exc}"
            finally:
                done.set()

        if getattr(self, "closed", False):
            return {"ok": False, "message": "电脑端正在退出"}
        try:
            self.after(0, run_on_main)
        except Exception:
            return {"ok": False, "message": "电脑端暂时繁忙，请稍后重试"}
        done.wait(6.0)
        try:
            self._mobile_web_refresh_cache()
        except Exception:
            pass
        if not done.is_set():
            return {"ok": True, "message": "电脑端正在后台处理，稍后自动刷新"}
        return box

    def _mobile_lookup_code(self, code_text: str) -> dict:
        import stock_client
        code_text = str(code_text or "").strip()
        if not code_text:
            return {"ok": False, "message": "请输入股票或基金代码"}
        try:
            cands = stock_client.candidate_secids(code_text)
        except Exception as exc:
            return {"ok": False, "message": str(exc)}
        try:
            quotes = stock_client.fetch_quotes(cands, 6)
        except Exception:
            quotes = {}
        if not quotes:
            try:
                quotes = stock_client._fetch_tencent_quotes(cands, 6)
            except Exception:
                quotes = {}
        for sid in cands:
            q = quotes.get(sid)
            if q is not None and getattr(q, "price", None):
                return {"ok": True, "secid": sid, "name": getattr(q, "name", "") or sid}
        q_local = (self.stocks or {}).get(cands[0]) if cands else None
        if q_local is not None and getattr(q_local, "price", None):
            return {"ok": True, "secid": cands[0], "name": getattr(q_local, "name", "") or cands[0]}
        return {"ok": False, "message": f"未查询到「{code_text}」的有效行情，请核对代码"}

    def _mobile_fetch_detail_payload(self, secid: str, force: bool = False) -> dict:
        import stock_client
        secid = str(secid or "").strip()
        if not secid:
            return {"ok": False, "message": "缺少股票代码 secid"}
        if "." not in secid:
            try:
                cands = stock_client.candidate_secids(secid)
                secid = cands[0] if cands else secid
            except Exception as exc:
                return {"ok": False, "message": str(exc)}

        if not hasattr(self, "_mobile_detail_lock"):
            self._mobile_detail_cache = {}
            self._mobile_detail_lock = threading.Lock()
        with self._mobile_detail_lock:
            ent = self._mobile_detail_cache.get(secid)
            if not force and ent and time.monotonic() - ent[0] < 25:
                return ent[1]

        q = None
        try:
            q = stock_client._fetch_tencent_quotes([secid], 6).get(secid)
        except Exception:
            q = None
        if q is None or getattr(q, "price", None) is None:
            q = (self.stocks or {}).get(secid) or q
        data = stock_client.fetch_kline_data(secid, 680, 10, include_periods=False)
        daily = data.get("daily") or []

        clean = []
        for r in daily:
            try:
                d, o, c, h, l, v = str(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])
                if c > 0 and h > 0 and l > 0:
                    clean.append((d, o, c, h, l, v))
            except (TypeError, ValueError, IndexError):
                continue

        diag = compute_technical_diagnosis(daily, q)
        lv = diag.get("levels") or {}
        price = (q.price if (q is not None and getattr(q, "price", None)) else None) or lv.get("price") or (clean[-1][2] if clean else 0)
        adv = build_trade_advice(diag, price)
        ma_pos = diag.get("ma_position") or compute_ma_position(daily, price)

        tail_n = 90
        closes = [r[2] for r in clean]
        ma5_all = _mobile_sma_series(closes, 5)
        ma10_all = _mobile_sma_series(closes, 10)
        ma20_all = _mobile_sma_series(closes, 20)
        tail = clean[-tail_n:]
        bars_tail = [{"d": r[0][5:] if len(r[0]) >= 10 else r[0], "o": r[1], "c": r[2], "h": r[3], "l": r[4], "v": r[5]} for r in tail]
        kline = {
            "bars": bars_tail,
            "ma5": ma5_all[-tail_n:] if tail else [],
            "ma10": ma10_all[-tail_n:] if tail else [],
            "ma20": ma20_all[-tail_n:] if tail else [],
        }

        def _with_plain(items):
            out = []
            for it in items or []:
                row = dict(it)
                row["plain"] = _plain_signal_text(it)
                out.append(row)
            return out

        if not diag.get("insufficient"):
            diag = dict(diag)
            diag["buy_signals"] = _with_plain(diag.get("buy_signals"))
            diag["risk_signals"] = _with_plain(diag.get("risk_signals"))
            diag["info_signals"] = _with_plain(diag.get("info_signals"))

        pct = None
        if q is not None and getattr(q, "change_percent", None) is not None:
            pct = q.change_percent
        elif len(closes) >= 2 and closes[-2]:
            pct = (price / closes[-2] - 1.0) * 100.0

        plans = load_stock_plans(getattr(self, "stock_plans_path", STOCK_PLANS_PATH))
        plan = plans.get(secid) or {}
        strict_on = bool(isinstance(plan.get("strict_exit"), dict) and plan["strict_exit"].get("enabled"))
        name = (q.name if (q is not None and getattr(q, "name", "")) else None) or (self._diag_meta.get(secid, {}) or {}).get("name") or secid.split(".", 1)[-1]
        symbol = (q.symbol if (q is not None and getattr(q, "symbol", "")) else None) or secid.split(".", 1)[-1]
        turnover = getattr(q, "turnover_rate", None) if q is not None else None

        payload = {
            "ok": True,
            "secid": secid,
            "name": name,
            "symbol": symbol,
            "price": price,
            "price_text": _diag_fp(price),
            "pct": pct,
            "pct_text": format_percent(pct),
            "turnover_text": f"{turnover:.2f}%" if turnover is not None else "--",
            "pe": getattr(q, "pe", None) if q is not None else None,
            "pb": getattr(q, "pb", None) if q is not None else None,
            "bar_count": diag.get("bar_count", 0),
            "last_date": diag.get("last_date", "--"),
            "in_watchlist": secid in list(self.watchlist or []),
            "strict_on": strict_on,
            "diag": diag,
            "advice": adv,
            "levels": lv,
            "ma_position": ma_pos,
            "plan": diag.get("plan") or {},
            "kline": kline,
            "computed_at": datetime.now().strftime("%H:%M:%S"),
        }
        with self._mobile_detail_lock:
            self._mobile_detail_cache[secid] = (time.monotonic(), payload)
            if len(self._mobile_detail_cache) > 40:
                oldest = next(iter(self._mobile_detail_cache))
                self._mobile_detail_cache.pop(oldest, None)
        return payload

    def _mobile_strategy_alerts_payload(self) -> dict:
        try:
            return {
                "ok": True, "time": datetime.now().strftime("%H:%M:%S"),
                "build_marker": "cs_track_idx_v4",
                "running": bool(getattr(self, "_strat_alert_running", False)),
                "cs_data": getattr(self, "_cs_last_data", None),
                "prefs": self._strategy_alert_prefs(),
                "data": getattr(self, "_strat_alert_last_data", None),
            }
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    def _mscreen_slot(self, mode: str) -> dict:
        """按模式隔离的筛选状态槽（stock / etf 各自独立，互不抢占）。"""
        if mode not in ("stock", "etf"):
            mode = "stock"
        if not hasattr(self, "_mscreen_lock"):
            self._mscreen_lock = threading.Lock()
        with self._mscreen_lock:
            if not hasattr(self, "_mscreen_slots") or not isinstance(self._mscreen_slots, dict):
                self._mscreen_slots = {}
            if mode not in self._mscreen_slots:
                self._mscreen_slots[mode] = {
                    "running": False, "done": 0, "total": 0, "rows": [], "error": "",
                    "time": "", "strategy": "etf_score_top" if mode == "etf" else "macd_gold",
                    "pool": "etf" if mode == "etf" else "active300",
                    "mode": mode, "subtitle": "",
                }
            return self._mscreen_slots[mode]

    def _format_mscreen_slot(self, slot: dict) -> dict:
        with self._mscreen_lock:
            st = dict(slot)
            raw_rows = list(st.get("rows") or [])
            st.pop("rows", None)
        wl = set(self.watchlist or [])
        out_rows = []
        for row in raw_rows:
            it = row.get("item") or {}
            sid = it.get("secid", "")
            price = it.get("price")
            pct = it.get("change_pct")
            out_rows.append({
                "secid": sid,
                "symbol": it.get("symbol") or sid.split(".")[-1],
                "name": it.get("name") or sid,
                "price_text": format_price(price),
                "change_pct": pct,
                "pct_text": format_percent(pct),
                "metric": row.get("metric", ""),
                "reason": row.get("reason", ""),
                "inflow_text": _fmt_inflow(it.get("main_inflow")),
                "in_watchlist": sid in wl,
                "tech_score": it.get("tech_score"),
                "action_label": it.get("action_label", ""),
                "action_color": it.get("action_color", ""),
                "board_tags": it.get("board_tags", ""),
                "buy_text": it.get("buy_text", ""),
                "stop_text": it.get("stop_text", ""),
                "tp_text": it.get("tp_text", ""),
            })
        st["rows"] = out_rows
        st["ok"] = True
        return st

    def _mobile_screen_status_payload(self) -> dict:
        stock_p = self._format_mscreen_slot(self._mscreen_slot("stock"))
        etf_p = self._format_mscreen_slot(self._mscreen_slot("etf"))
        if stock_p["running"] and not etf_p["running"]:
            top = dict(stock_p)
        elif etf_p["rows"] or etf_p["running"] or not stock_p["rows"]:
            top = dict(etf_p)
        else:
            top = dict(stock_p)
        top["stock"] = stock_p
        top["etf"] = etf_p
        top["ok"] = True
        return top

    def _mobile_start_screen(self, payload: dict) -> dict:
        strategy = str((payload or {}).get("strategy") or "macd_gold")
        pool = str((payload or {}).get("pool") or "active300")
        ex_st = bool((payload or {}).get("ex_st", True))
        valid_s = {k for k, _l, _d in SCREEN_STRATEGIES}
        valid_p = {k for k, _l in SCREEN_POOLS}
        if strategy not in valid_s:
            return {"ok": False, "message": "不支持的选股策略"}
        if pool not in valid_p:
            pool = "active300"
        slot = self._mscreen_slot("stock")
        with self._mscreen_lock:
            if slot.get("running"):
                return {"ok": True, "running": True, "message": "个股选股正在扫描中，结果会自动刷新"}
            wl_snap = list(self.watchlist or [])
            stocks_snap = dict(self.stocks or {})
            slot.update({
                "running": True, "done": 0, "total": 0, "rows": [], "error": "",
                "time": datetime.now().strftime("%H:%M:%S"), "strategy": strategy, "pool": pool,
                "mode": "stock", "subtitle": "个股扫描",
            })

        def progress_cb(done, total):
            with self._mscreen_lock:
                slot["done"] = int(done)
                slot["total"] = int(total)

        def worker():
            rows, total, err = [], 0, ""
            try:
                rows, total, err = run_mobile_screen_task(
                    strategy, pool, ex_st, wl_snap, stocks_snap,
                    progress_cb=progress_cb, should_stop=lambda: bool(getattr(self, "closed", False)),
                )
            except Exception as exc:
                err = f"选股异常：{exc}"
            with self._mscreen_lock:
                slot["running"] = False
                slot["done"] = int(total)
                slot["total"] = int(total)
                slot["rows"] = rows or []
                slot["error"] = err or ""
                slot["time"] = datetime.now().strftime("%H:%M:%S")

        threading.Thread(target=worker, daemon=True).start()
        return {"ok": True, "running": True, "message": "已开始后台个股选股，结果会自动更新"}

    def _mobile_strong_boards_payload(self, btype: str, bsort: str, force: bool = False) -> dict:
        import stock_client
        if btype not in ("hy", "hy2", "gn"):
            btype = "hy"
        if bsort not in ("score", "pct", "d5", "inflow", "in5"):
            bsort = "score"
        if not hasattr(self, "_m_boards_cache"):
            self._m_boards_cache = {}
        key = (btype, bsort)
        ent = self._m_boards_cache.get(key)
        if ent and not force and time.monotonic() - ent[0] < 30:
            import copy as _copy
            cached_res = _copy.deepcopy(ent[1])
            wl_hit = set(getattr(self, "watchlist", []) or [])
            for _b in cached_res.get("boards", []):
                for _e in _b.get("etfs") or []:
                    _e["in_watchlist"] = _e.get("secid") in wl_hit
            return cached_res

        boards = stock_client.fetch_boards(btype, timeout=8, force=force)
        if btype == "gn":
            boards = [b for b in boards if not any(w in str(b.get("name", "")) for w in NON_THEME_BOARD_WORDS)]
        boards = [b for b in boards if (b.get("total_count") or 0) > 0 and b.get("change_pct") is not None]
        scored = compute_strength_boards(boards)
        sort_key = {
            "score": lambda b: b["strength_score"],
            "pct": lambda b: b.get("change_pct") or -999,
            "d5": lambda b: b.get("change_d5") if b.get("change_d5") is not None else -999,
            "inflow": lambda b: b.get("main_inflow") or -9e18,
            "in5": lambda b: b.get("main_inflow_d5") if b.get("main_inflow_d5") is not None else -9e18,
        }[bsort]
        scored.sort(key=sort_key, reverse=True)
        wl_set = set(getattr(self, "watchlist", []) or [])
        try:
            previews = fetch_board_etf_previews(scored, wl_set, top_n=30, per_board=4)
        except Exception:
            previews = {}
        top_boards = []
        for b in scored[:40]:
            row = dict(b)
            row["etfs"] = previews.get(b.get("code"), [])
            top_boards.append(row)
        payload = {
            "ok": True, "btype": btype, "sort": bsort,
            "time": datetime.now().strftime("%H:%M:%S"),
            "boards": top_boards,
        }
        self._m_boards_cache[key] = (time.monotonic(), payload)
        import copy as _copy
        result = _copy.deepcopy(payload)
        wl_now = set(getattr(self, "watchlist", []) or [])
        for _b in result.get("boards", []):
            for _e in _b.get("etfs") or []:
                _e["in_watchlist"] = _e.get("secid") in wl_now
        return result

    def _mobile_start_etf_screen(self, payload: dict) -> dict:
        strategy = str((payload or {}).get("strategy") or "etf_score_top")
        if strategy not in ETF_SCREEN_STRATEGY_KEYS:
            strategy = "etf_score_top"
        all_hot = bool((payload or {}).get("all_hot", False))
        raw_boards = (payload or {}).get("boards")
        boards = []
        if isinstance(raw_boards, list):
            for b in raw_boards[:8]:
                if isinstance(b, dict) and b.get("name"):
                    boards.append({"code": str(b.get("code") or ""), "name": str(b.get("name"))[:24]})
        if not all_hot and not boards:
            return {"ok": False, "message": "请先勾选至少 1 个强势板块（或点「全市场热门ETF」）"}

        slot = self._mscreen_slot("etf")
        with self._mscreen_lock:
            if slot.get("running"):
                return {"ok": True, "running": True, "message": "ETF筛选正在扫描中，结果会自动刷新"}
            label = "全市场热门ETF" if (all_hot or not boards) else " + ".join(b["name"] for b in boards[:3]) + (f"等{len(boards)}个板块" if len(boards) > 3 else "")
            slot.update({
                "running": True, "done": 0, "total": 0, "rows": [], "error": "",
                "time": datetime.now().strftime("%H:%M:%S"), "strategy": strategy, "pool": "etf",
                "mode": "etf", "subtitle": label + " ETF匹配中",
            })

        def progress_cb(done, total):
            with self._mscreen_lock:
                slot["done"] = int(done)
                slot["total"] = int(total)

        def worker():
            rows, total, err = [], 0, ""
            try:
                rows, total, err = run_mobile_etf_screen_task(
                    boards, strategy, all_hot,
                    progress_cb=progress_cb, should_stop=lambda: bool(getattr(self, "closed", False)),
                )
            except Exception as exc:
                err = f"ETF筛选异常：{exc}"
            with self._mscreen_lock:
                slot["running"] = False
                slot["done"] = int(total)
                slot["total"] = int(total)
                slot["rows"] = rows or []
                slot["error"] = err or ""
                slot["subtitle"] = f"{label} · 完成"
                slot["time"] = datetime.now().strftime("%H:%M:%S")

        threading.Thread(target=worker, daemon=True).start()
        return {"ok": True, "running": True, "message": "已开始后台筛选ETF，结果会自动更新"}

    def _mobile_add_secids(self, secids: list) -> dict:
        clean = list(dict.fromkeys(s for s in secids if isinstance(s, str) and "." in s))
        if not clean:
            return {"ok": False, "message": "没有可添加的有效股票代码"}
        added, skipped_exist, skipped_full = [], [], []
        for sid in clean:
            if sid in self.watchlist:
                skipped_exist.append(sid)
            elif len(self.watchlist) >= 50:
                skipped_full.append(sid)
            else:
                self.watchlist.append(sid)
                added.append(sid)
        if added:
            self._save_watchlist()
            try:
                self.start_stock_refresh(True)
            except Exception:
                pass
            try:
                self._mobile_web_refresh_cache()
            except Exception:
                pass
        parts = []
        if added:
            parts.append(f"已加入自选 {len(added)} 只")
        if skipped_exist:
            parts.append(f"{len(skipped_exist)} 只已在自选中")
        if skipped_full:
            parts.append(f"{len(skipped_full)} 只因超 50 只上限未加")
        msg = "，".join(parts) or "未添加任何股票"
        return {"ok": bool(added) or bool(skipped_exist), "added": added, "message": msg}

    def _set_strict_enabled_for(self, secid: str, enabled: bool) -> tuple[bool, str]:
        self._ensure_stock_plans_loaded()
        plan = self._stock_plans.get(secid)
        if not plan:
            return False, "该股尚未绑定策略，请先点「开启自动盯盘」"
        se = plan.get("strict_exit")
        if enabled:
            if isinstance(se, dict):
                se["enabled"] = True
            else:
                q = (self.stocks or {}).get(secid)
                se = make_default_strict_exit(plan, q.price if q else None)
            plan["strict_exit"] = se
            plan["enabled"] = True
            msg = f"{plan.get('symbol', secid)} 已开启自动止损止盈盯盘"
        else:
            if not isinstance(se, dict):
                return True, "该股当前未开启严格止损止盈"
            se["enabled"] = False
            msg = f"{plan.get('symbol', secid)} 已停用严格止损止盈，恢复原策略逻辑"
        save_stock_plans(self.stock_plans_path, self._stock_plans)
        if self.current_stock is not None and self.current_stock.secid == secid:
            try:
                self._render_plan_panel()
                self._update_plan_strip(self.current_stock)
                self._sync_plan_overlay_to_chart()
            except tk.TclError:
                pass
        try:
            self._sync_mini_plan_bar()
            self._update_plan_overview_badge()
        except Exception:
            pass
        if getattr(self, "_strict_exit_win", None) is not None and getattr(self, "_strict_exit_win_secid", "") == secid:
            self._refresh_strict_exit_win()
        try:
            self._mobile_web_refresh_cache()
        except Exception:
            pass
        return True, msg

    def _show_mobile_web_urls(self) -> None:
        if getattr(self, "_mobile_httpd", None) is None:
            self._start_mobile_web_server()
        urls = self._mobile_web_urls()
        primary = urls[0]
        try:
            self.clipboard_clear()
            self.clipboard_append(primary)
        except Exception:
            pass
        txt = "手机与电脑同一Wi-Fi下浏览器打开：" + "  或  ".join(urls) + "  （已复制第一个地址）"
        if hasattr(self, "dc_close_var"):
            self.dc_close_var.set(txt)
        self._toast(f"手机看盘地址已复制：{primary}")


    def _build_daily_checkup_tab(self, parent: tk.Frame) -> None:
        self._checkup_filter = "all"
        self._checkup_sort = ("default", False)
        self._checkup_selected_secid = ""
        self._checkup_last_close_batch_date = ""
        self._checkup_last_batch_req = 0.0
        self._checkup_last_summary = {}
        self._dc_arm_apply_all = False

        # 顶部 5 张分组卡片（点击卡片也可筛选）
        kpi_wrap = tk.Frame(parent, bg=UI_BG)
        kpi_wrap.pack(fill="x", padx=12, pady=(10, 8))
        self.dc_kpi_vars = {}
        kpi_defs = [
            ("total", "全部自选", "#E8EEF7", "all"),
            ("buy", "该买 · 买入机会", "#FF7585", "buy"),
            ("hold", "该拿 · 持有观望", "#7CC4FF", "hold"),
            ("cut", "该减 · 止盈/减仓", "#F5B544", "cut"),
            ("stop", "该止损 · 卖出", "#14C88A", "stop"),
        ]
        for i, (key, title, color, flt_key) in enumerate(kpi_defs):
            card = tk.Frame(kpi_wrap, bg=UI_CARD, highlightthickness=1, highlightbackground=UI_BORDER, bd=0, cursor="hand2")
            card.pack(side="left", fill="both", expand=True, padx=(0 if i == 0 else 4, 0 if i == len(kpi_defs) - 1 else 4))
            tk.Label(card, text=title, font=(FONT_FAMILY, 8, "bold"), fg=UI_MUTED, bg=UI_CARD, anchor="w").pack(fill="x", padx=12, pady=(8, 0))
            v = tk.StringVar(value="0")
            tk.Label(card, textvariable=v, font=(FONT_FAMILY, 17, "bold"), fg=color, bg=UI_CARD, anchor="w").pack(fill="x", padx=12)
            sv = tk.StringVar(value="")
            tk.Label(card, textvariable=sv, font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_CARD, anchor="w").pack(fill="x", padx=12, pady=(0, 8))
            self.dc_kpi_vars[key] = (v, sv)
            for child in [card] + card.winfo_children():
                child.bind("<Button-1>", lambda _e, k=flt_key: self._daily_checkup_set_filter(k))

        # 工具栏与筛选
        bar_card = tk.Frame(parent, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        bar_card.pack(fill="x", padx=12, pady=(0, 8))
        row1 = tk.Frame(bar_card, bg=UI_SUBTLE, padx=10, pady=7)
        row1.pack(fill="x")
        self._button(row1, "立即体检全部", self._daily_checkup_refresh_all, kind="primary", small=True, height=28).pack(side="left")
        self._button(row1, "定位K线与点位", self._daily_checkup_goto_stock, kind="secondary", small=True, height=28).pack(side="left", padx=(6, 0))
        self._button(row1, "深度分析报告", self._daily_checkup_open_diag, kind="secondary", small=True, height=28).pack(side="left", padx=(6, 0))
        self._button(row1, "开启所选自动盯盘", self._daily_checkup_apply_selected, kind="secondary", small=True, height=28).pack(side="left", padx=(6, 0))
        self.dc_apply_all_btn = self._button(row1, "开启全部自动盯盘", self._daily_checkup_apply_all, kind="ghost", small=True, height=28)
        self.dc_apply_all_btn.pack(side="left", padx=(6, 0))
        self._button(row1, "导出CSV清单", self._daily_checkup_export_csv, kind="ghost", small=True, height=28).pack(side="left", padx=(6, 0))
        self._button(row1, "手机看盘", self._show_mobile_web_urls, kind="secondary", small=True, height=28).pack(side="left", padx=(6, 0))
        self._button(row1, "切换右栏", self._plan_overview_toggle_detail_panel, kind="ghost", small=True, height=28).pack(side="right")

        row2 = tk.Frame(bar_card, bg=UI_SUBTLE, padx=10)
        row2.pack(fill="x", pady=(0, 5))
        self.dc_chips = {}
        for key, label in (("all", "全部"), ("buy", "该买"), ("hold", "该拿"), ("cut", "该减"), ("stop", "该止损"), ("auto", "已开自动盯盘")):
            lb = tk.Label(row2, text=label, font=(FONT_FAMILY, 8, "bold"), padx=10, pady=3, cursor="hand2")
            lb.pack(side="left", padx=(0, 6))
            lb.bind("<Button-1>", lambda _e, k=key: self._daily_checkup_set_filter(k))
            self.dc_chips[key] = lb
        self.dc_meta_var = tk.StringVar(value="")
        tk.Label(row2, textvariable=self.dc_meta_var, font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_SUBTLE).pack(side="right")

        row3 = tk.Frame(bar_card, bg=UI_SUBTLE, padx=10)
        row3.pack(fill="x", pady=(0, 7))
        self.dc_close_var = tk.StringVar(value="每日 15:05 收盘后自动静默体检一次全部自选 · 只在面板里更新，绝不弹窗打扰")
        tk.Label(row3, textvariable=self.dc_close_var, font=(FONT_FAMILY, 8), fg="#8FA3C2", bg=UI_SUBTLE, anchor="w").pack(fill="x")

        # 结果表格
        tbl_card = tk.Frame(parent, bg=UI_CARD, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        tbl_card.pack(fill="both", expand=True, padx=12, pady=(0, 6))
        cols = ("name", "group", "action", "score", "price", "pct", "buy_zone", "stop_loss", "tp", "vol_ratio", "strict", "reason")
        tree = ttk.Treeview(tbl_card, columns=cols, show="headings", height=14, style="Quote.Treeview")
        col_defs = [
            ("name", "名称", 160, "w"),
            ("group", "体检分组", 128, "center"),
            ("action", "操作提示", 90, "center"),
            ("score", "评分", 56, "center"),
            ("price", "现价", 78, "e"),
            ("pct", "涨跌幅", 80, "e"),
            ("buy_zone", "买入参考区", 128, "center"),
            ("stop_loss", "止损点(空间)", 128, "center"),
            ("tp", "止盈 T1 / T2", 138, "center"),
            ("vol_ratio", "量比", 60, "center"),
            ("strict", "自动盯盘", 86, "center"),
            ("reason", "核心理由（大白话）", 430, "w"),
        ]
        for cid, label, width, anchor in col_defs:
            tree.heading(cid, text=label, command=lambda c=cid: self._daily_checkup_sort_by(c))
            tree.column(cid, width=width, anchor=anchor, stretch=(cid == "reason"))
        vsb = ttk.Scrollbar(tbl_card, orient="vertical", command=tree.yview)
        hsb = ttk.Scrollbar(tbl_card, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        tbl_card.grid_rowconfigure(0, weight=1)
        tbl_card.grid_columnconfigure(0, weight=1)

        tree.tag_configure("buy", foreground="#FF7585")
        tree.tag_configure("hold", foreground="#7CC4FF")
        tree.tag_configure("cut", foreground="#F5B544")
        tree.tag_configure("stop", foreground="#14C88A", background="#11231F")
        tree.tag_configure("pending", foreground="#8E9EB5")

        tree.bind("<<TreeviewSelect>>", self._daily_checkup_on_select)
        tree.bind("<Double-1>", lambda _e: self._daily_checkup_goto_stock())
        tree.bind("<Button-3>", self._daily_checkup_on_right_click)
        self.dc_tree = tree

        menu = tk.Menu(self, tearoff=0, bg=UI_SUBTLE, fg=UI_TEXT, activebackground=UI_PRIMARY, activeforeground="#FFFFFF")
        menu.add_command(label="定位K线与买卖点位", command=self._daily_checkup_goto_stock)
        menu.add_command(label="深度技术面报告", command=self._daily_checkup_open_diag)
        menu.add_command(label="止损止盈纪律说明", command=lambda: self._open_selected_strict_exit(self._daily_checkup_selected_secid_get()))
        menu.add_command(label="开启该股自动止损止盈", command=self._daily_checkup_apply_selected)
        self.dc_context_menu = menu

        foot = tk.Frame(parent, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        foot.pack(fill="x", padx=12, pady=(0, 10))
        self.dc_detail_var = tk.StringVar(value="提示：单击任意股票查看完整买卖依据与点位；双击直接跳到「自选行情」看它的K线与右侧点位卡；右键可开启自动止损止盈。")
        tk.Label(foot, textvariable=self.dc_detail_var, font=(FONT_FAMILY, 9), fg="#D5E0F0", bg=UI_SUBTLE, anchor="w", justify="left", wraplength=1220, padx=12, pady=8).pack(fill="x")

        self._daily_checkup_update_chips()
        self._render_daily_checkup()
        self.after(4000, self._daily_checkup_ui_tick)

    def _is_daily_checkup_visible(self) -> bool:
        try:
            idx = getattr(self, "_daily_checkup_tab_index", 6)
            return (
                self.notebook.index("current") == self.notebook.index(self.stock_tab)
                and self.stock_subnotebook.index("current") == idx
            )
        except (tk.TclError, IndexError):
            return False

    def _daily_checkup_ui_tick(self) -> None:
        if getattr(self, "closed", False):
            return
        try:
            now = datetime.now()
            today_str = now.strftime("%Y-%m-%d")
            # 收盘后（15:05 起）每天自动静默体检一次全部自选，无论当前停在哪个页签都备好结果
            if now.strftime("%H:%M") >= "15:05" and self._checkup_last_close_batch_date != today_str and self.watchlist:
                self._checkup_last_close_batch_date = today_str
                self._checkup_last_batch_req = time.monotonic()
                self._start_watch_diag_batch(max_age=0)
                self.dc_close_var.set(f"今日收盘体检已于 {now.strftime('%H:%M:%S')} 自动启动（后台静默进行，不弹窗）")
            self._checkup_last_summary = summarize_checkup(self._collect_daily_checkup_rows())
            nav = getattr(self, "daily_checkup_nav_item", None)
            if nav is not None:
                s_n = int(self._checkup_last_summary.get("stop", 0))
                nav.set_badge(str(s_n) if s_n else "")
            if self._is_daily_checkup_visible():
                self._render_daily_checkup()
        except Exception:
            pass
        self.after(4000, self._daily_checkup_ui_tick)

    def _collect_daily_checkup_rows(self) -> list[dict]:
        self._init_diag_lazy()
        self._ensure_stock_plans_loaded()
        rows = []
        for sid in list(self.watchlist or []):
            q = (self.stocks or {}).get(sid)
            ent = self._diag_cache.get(sid)
            diag = ent[1] if ent else None
            plan = self._stock_plans.get(sid)
            rows.append(build_checkup_row(sid, q, diag, plan))
        return rows

    def _daily_checkup_set_filter(self, key: str) -> None:
        self._checkup_filter = key
        self._daily_checkup_update_chips()
        self._render_daily_checkup()

    def _daily_checkup_update_chips(self) -> None:
        cur = getattr(self, "_checkup_filter", "all")
        for key, lb in getattr(self, "dc_chips", {}).items():
            if key == cur:
                lb.configure(bg=UI_PRIMARY, fg="#FFFFFF")
            else:
                lb.configure(bg="#1E2B3C", fg="#B7C5D8")

    def _daily_checkup_sort_by(self, col: str) -> None:
        prev_col, prev_desc = getattr(self, "_checkup_sort", ("default", False))
        desc = (not prev_desc) if prev_col == col else col in ("score", "price", "pct", "vol_ratio")
        self._checkup_sort = (col, desc)
        self._render_daily_checkup()

    def _daily_checkup_filtered_sorted(self, rows: list[dict]) -> list[dict]:
        flt = getattr(self, "_checkup_filter", "all")
        out = []
        for r in rows:
            if flt in ("buy", "hold", "cut", "stop") and r["bucket"] != flt:
                continue
            if flt == "auto" and not r["strict_on"]:
                continue
            out.append(r)
        col, desc = getattr(self, "_checkup_sort", ("default", False))
        if col == "default":
            def k_default(r):
                sc = r.get("score") or 0
                inner = sc if r["bucket"] == "stop" else -sc
                return (r["rank"], inner, r.get("price") or 0)
            out.sort(key=k_default)
        elif col == "name":
            out.sort(key=lambda r: r.get("symbol") or "", reverse=desc)
        elif col in ("group", "action"):
            key = "rank" if col == "group" else "action_label"
            out.sort(key=lambda r: (r["rank"] if col == "action" else r[key], -(r.get("score") or 0)), reverse=desc)
        elif col in ("score", "price", "pct", "vol_ratio", "stop_loss"):
            non_null = [r for r in out if r.get(col) is not None]
            nulls = [r for r in out if r.get(col) is None]
            non_null.sort(key=lambda r: r.get(col), reverse=desc)
            out = non_null + nulls
        return out

    def _render_daily_checkup(self) -> None:
        tree = getattr(self, "dc_tree", None)
        if tree is None:
            return
        try:
            if not tree.winfo_exists():
                return
        except tk.TclError:
            return
        rows = self._collect_daily_checkup_rows()
        kpis = summarize_checkup(rows)
        self._checkup_last_summary = kpis

        v, sv = self.dc_kpi_vars["total"]
        v.set(str(kpis["total"]))
        sv.set(f"已出结果 {kpis['computed']} · 自动盯盘 {kpis['strict_on']}")
        v, sv = self.dc_kpi_vars["buy"]
        v.set(str(kpis["buy"]))
        sv.set("趋势量能共振 · 可关注买点")
        v, sv = self.dc_kpi_vars["hold"]
        v.set(str(kpis["hold"]))
        sv.set("方向尚可或不明 · 不追高")
        v, sv = self.dc_kpi_vars["cut"]
        v.set(str(kpis["cut"]))
        sv.set("超买止盈或走弱减磅")
        v, sv = self.dc_kpi_vars["stop"]
        v.set(str(kpis["stop"]))
        sv.set("触及止损 · 优先处理" if kpis["stop"] else "当前没有触及止损的票")

        shown = self._daily_checkup_filtered_sorted(rows)
        self.dc_meta_var.set(f"显示 {len(shown)} / 共 {kpis['total']} 只  ·  更新时间 {datetime.now().strftime('%H:%M:%S')}（4秒自动刷新）")

        prev_sel = tree.selection()
        prev_sid = prev_sel[0] if prev_sel else getattr(self, "_checkup_selected_secid", "")
        tree.delete(*tree.get_children())
        for r in shown:
            tree.insert("", "end", iid=r["secid"], values=(
                r["name"], r["group_label"], r["action_label"], r["score_text"], r["price_text"], r["pct_text"],
                r["buy_zone_text"], r["stop_text"], r["tp_text"], r["vol_ratio_text"], r["strict_text"], r["reason"],
            ), tags=(r["row_tag"],))
        if prev_sid and tree.exists(prev_sid):
            tree.selection_set(prev_sid)
            tree.focus(prev_sid)
        self._daily_checkup_update_detail(prev_sid if prev_sid and tree.exists(prev_sid) else (tree.get_children()[0] if tree.get_children() else ""))
        nav = getattr(self, "daily_checkup_nav_item", None)
        if nav is not None:
            try:
                nav.set_badge(str(kpis["stop"]) if kpis["stop"] else "")
            except tk.TclError:
                pass

        # 页签打开时若还有未计算项且距离上次请求超过 25 秒，自动后台补算
        if kpis["pending"] and time.monotonic() - getattr(self, "_checkup_last_batch_req", 0.0) > 25:
            self._checkup_last_batch_req = time.monotonic()
            self._schedule_watch_diag_batch(max_age=60, delay_ms=50)

    def _daily_checkup_selected_row_map(self) -> dict:
        return {r["secid"]: r for r in self._collect_daily_checkup_rows()}

    def _daily_checkup_selected_secid_get(self) -> str | None:
        tree = getattr(self, "dc_tree", None)
        sel = tree.selection() if tree is not None else ()
        if sel:
            self._checkup_selected_secid = sel[0]
            return sel[0]
        sid = getattr(self, "_checkup_selected_secid", "")
        if sid and sid in self.watchlist:
            return sid
        self._toast("请先在体检清单里点选一只股票")
        return None

    def _daily_checkup_on_select(self, _event=None) -> None:
        tree = getattr(self, "dc_tree", None)
        sel = tree.selection() if tree is not None else ()
        if sel:
            self._checkup_selected_secid = sel[0]
            self._daily_checkup_update_detail(sel[0])

    def _daily_checkup_update_detail(self, sid: str) -> None:
        if not sid:
            return
        r = self._daily_checkup_selected_row_map().get(sid)
        if not r:
            return
        self._checkup_selected_secid = sid
        opp = "；".join(r["opportunities"][:2]) if r["opportunities"] else "--"
        rk = "；".join(r["risks"][:2]) if r["risks"] else "--"
        self.dc_detail_var.set(
            f"{r['label']} ｜ {r['one_liner']}\n"
            f"怎么做：{r['position_advice']}   ｜  机会：{opp}   ｜  风险：{rk}   ｜  自动盯盘：{r['strict_text']}"
        )

    def _daily_checkup_on_right_click(self, event) -> None:
        tree = self.dc_tree
        row = tree.identify_row(event.y)
        if row:
            tree.selection_set(row)
            tree.focus(row)
            self._daily_checkup_on_select()
        try:
            self.dc_context_menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                self.dc_context_menu.grab_release()
            except Exception:
                pass

    def _daily_checkup_refresh_all(self) -> None:
        if not self.watchlist:
            self._toast("自选列表为空，请先添加自选股")
            return
        if getattr(self, "_diag_batch_running", False):
            self._toast("自选股体检正在后台进行中，表格会自动更新")
            return
        self._checkup_last_batch_req = time.monotonic()
        # 若自选实时报价尚未拉全，同步在后台补一次行情快照
        if len(getattr(self, "stocks", {}) or {}) < len(self.watchlist):
            try:
                self.start_stock_refresh(True)
            except Exception:
                pass
        self._start_watch_diag_batch(max_age=0)
        self.dc_close_var.set(f"正在后台静默体检 {len(self.watchlist)} 只自选股（约几秒完成，结果自动填入表格，不弹窗）")
        self._toast("已开始后台体检全部自选股")

    def _daily_checkup_goto_stock(self, sid: str | None = None) -> None:
        target = sid if isinstance(sid, str) and sid else self._daily_checkup_selected_secid_get()
        if not target:
            return
        self._checkup_selected_secid = target
        self.notebook.select(self.stock_tab)
        self.stock_subnotebook.select(0)
        self._on_tab_changed()
        if self.stock_tree.exists(target):
            self.stock_tree.selection_set(target)
            self.stock_tree.focus(target)
            self.stock_tree.see(target)
            self._on_stock_select()
            self._set_quote_grid_tab("diag")
        else:
            self._toast("该股实时报价尚未就位，已切到自选页，行情到达后自动显示K线")

    def _daily_checkup_open_diag(self, sid: str | None = None) -> None:
        target = sid if isinstance(sid, str) and sid else self._daily_checkup_selected_secid_get()
        if target:
            self._open_diag_window(target)

    def _daily_checkup_apply_selected(self) -> None:
        sid = self._daily_checkup_selected_secid_get()
        if not sid:
            return
        ok = self._apply_tech_levels_to_plan(sid, switch_tab=False, silent_panel=True)
        self._render_daily_checkup()
        if ok:
            self._daily_checkup_update_detail(sid)

    def _daily_checkup_apply_all(self) -> None:
        if not self.watchlist:
            self._toast("自选列表为空")
            return
        if not self._dc_arm_apply_all:
            self._dc_arm_apply_all = True
            try:
                self.dc_apply_all_btn.configure(text="再点一次确认全部开启")
            except tk.TclError:
                pass
            self.dc_close_var.set(f"确认后将给 {len(self.watchlist)} 只自选股按各自最新技术点位开启自动止损止盈（原策略树保留，可随时停用）")
            self.after(4000, self._reset_apply_all_button)
            return
        self._reset_apply_all_button()
        ok_cnt = 0
        for sid in list(self.watchlist):
            if self._apply_tech_levels_to_plan(sid, switch_tab=False, silent_panel=True):
                ok_cnt += 1
        self._render_daily_checkup()
        self._toast(f"已为 {ok_cnt} 只自选股开启自动止损止盈（未出K线的稍后自动补设）")

    def _reset_apply_all_button(self) -> None:
        self._dc_arm_apply_all = False
        btn = getattr(self, "dc_apply_all_btn", None)
        if btn is not None:
            try:
                btn.configure(text="开启全部自动盯盘")
            except tk.TclError:
                pass

    def _daily_checkup_export_csv(self) -> None:
        rows = self._daily_checkup_filtered_sorted(self._collect_daily_checkup_rows())
        if not rows:
            self._toast("当前没有可导出的体检结果")
            return
        import csv
        folder = Path(self.stock_plans_path).parent if hasattr(self, "stock_plans_path") else Path(STOCK_PLANS_PATH).parent
        fp = folder / f"自选体检清单_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"
        try:
            with fp.open("w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f)
                w.writerow(["名称", "代码", "体检分组", "操作提示", "技术评分", "现价", "涨跌幅", "买入参考区", "止损点", "止盈T1_T2", "量比", "自动盯盘", "一句话总结", "操作建议"])
                for r in rows:
                    w.writerow([r["name"], r["symbol"], r["bucket_label"], r["action_label"], r["score_text"], r["price_text"], r["pct_text"], r["buy_zone_text"], r["stop_text"], r["tp_text"], r["vol_ratio_text"], r["strict_text"], r["one_liner"], r["position_advice"]])
            self._toast(f"体检清单已导出：{fp.name}（与策略文件同目录）")
        except OSError:
            self._toast("导出失败：文件可能被占用或目录无写入权限")


    def _plan_overview_refresh_now(self) -> None:
        self._ensure_stock_plans_loaded()
        if not self._stock_plans:
            self._toast("尚未绑定任何策略")
            return
        self._plan_monitor_last_at = 0.0
        self._stock_plan_tick()
        self._render_plan_overview()
        self._toast("正在后台拉取所有策略标的最新行情与日K…")

    def _plan_overview_mark_executed(self) -> None:
        sid = self._plan_overview_selected_secid_get()
        if not sid:
            return
        self._ensure_stock_plans_loaded()
        plan = self._stock_plans.get(sid)
        if not plan:
            return
        self._execute_plan_signal(sid, "策略总览页")

    def _show_plan_history(self) -> None:
        quote = self.current_stock
        self._ensure_stock_plans_loaded()
        plan = self._stock_plans.get(quote.secid) if quote else None
        if not plan:
            self._toast("当前股票尚未保存操作策略")
            return
        win = tk.Toplevel(self)
        win.title(f"策略触发记录 · {plan.get('symbol', '')}")
        win.configure(bg=UI_BG)
        win.geometry("520x420")
        win.transient(self)
        tk.Label(win, text="策略信号与执行记录（最多保留 80 条）", font=(FONT_FAMILY, 12, "bold"), fg=UI_TEXT, bg=UI_BG, anchor="w").pack(fill="x", padx=18, pady=(14, 8))
        tframe = tk.Frame(win, bg=UI_CARD, highlightthickness=1, highlightbackground=UI_BORDER)
        tframe.pack(fill="both", expand=True, padx=18, pady=(0, 10))
        txt = tk.Text(tframe, bg="#0F1621", fg="#E8EEF7", font=(FONT_FAMILY, 9), relief="flat", bd=0, padx=12, pady=10, wrap="word", state="normal")
        txt.pack(fill="both", expand=True)
        hist = list(plan.get("history") or [])
        if not hist:
            txt.insert("1.0", "暂无触发记录。后台监控发现新的减仓、保命线或站稳确认信号时会自动记录在这里。")
        else:
            for item in reversed(hist):
                txt.insert("end", f"[{item.get('time', '')}]  {item.get('title', '')}\n\n")
        txt.configure(state="disabled")
        self._button(win, "关闭", win.destroy, kind="secondary", small=True, height=28).pack(anchor="e", padx=18, pady=(0, 14))

    def _open_plan_for_row(self, secid: str | None = None) -> None:
        import stock_client
        if not secid and hasattr(self, "stock_tree") and self.stock_tree.selection():
            secid = self.stock_tree.selection()[0]
        if secid and secid in self.stocks:
            if self.stock_tree.exists(secid):
                self.stock_tree.selection_set(secid)
                self.stock_tree.focus(secid)
            self._show_stock(self.stocks[secid])
        elif secid:
            # 行情尚未加载完成时也能立即打开策略页，并后台补全真实报价
            if self.stock_tree.exists(secid):
                self.stock_tree.selection_set(secid)
                self.stock_tree.focus(secid)
            self._ensure_stock_plans_loaded()
            sym = secid.split(".")[-1]
            plan = self._stock_plans.get(secid)
            nm = (plan or {}).get("name") or sym
            q0 = stock_client.quote_from_board_stock({"secid": secid, "symbol": sym, "name": nm})
            self._show_stock(q0)

            def _fill_quote():
                try:
                    fresh = (stock_client._fetch_tencent_quotes([secid], 5) or {}).get(secid)
                except Exception:
                    fresh = None

                def _apply():
                    if self.closed or fresh is None:
                        return
                    self.stocks[secid] = fresh
                    if self.current_stock is not None and self.current_stock.secid == secid:
                        self._render_quote_panel(fresh)
                try:
                    self.after(0, _apply)
                except (tk.TclError, RuntimeError):
                    pass
            threading.Thread(target=_fill_quote, daemon=True).start()
        elif self.current_stock is not None and self.current_stock.secid in self.watchlist:
            self._render_quote_panel(self.current_stock)
        else:
            self._toast("请先点选一只自选股票，再设置操作策略")
            return
        if not self.detail_visible:
            self._set_detail_panel_visible(True)
        self._set_quote_grid_tab("plan")

    def _open_selected_stock_plan(self) -> None:
        sel = self.stock_tree.selection() if hasattr(self, "stock_tree") else ()
        self._open_plan_for_row(sel[0] if sel else None)

    def _open_selected_stock_plan_editor(self) -> None:
        quote = self.current_stock
        secid = quote.secid if quote is not None else None
        if secid is None and hasattr(self, "stock_tree") and self.stock_tree.selection():
            secid = self.stock_tree.selection()[0]
        self._open_stock_plan_editor(secid)

    def _open_stock_plan_editor(self, secid: str | None = None) -> None:
        # 仅用户主动点击时弹出，后台监控绝不自动打开
        self._ensure_stock_plans_loaded()
        if secid is None:
            quote = self.current_stock
            secid = quote.secid if quote is not None else None
        if not secid:
            self._toast("请先选择一只股票")
            return

        existing = self._stock_plans.get(secid)
        q = (self.stocks or {}).get(secid) or (self.current_stock if self.current_stock is not None and self.current_stock.secid == secid else None)
        cur_price = q.price if q is not None else None
        name = (existing or {}).get("name") or (q.name if q is not None else secid.split(".")[-1])
        symbol = secid.split(".")[-1]

        win = tk.Toplevel(self)
        win.title(f"操作策略设置 · {name}（{symbol}）")
        win.configure(bg=UI_BG)
        win.geometry("700x680")
        win.minsize(640, 560)
        win.transient(self)
        try:
            win.grab_set()
        except tk.TclError:
            pass
        self._plan_editor_win = win

        # 滚动容器
        outer = tk.Frame(win, bg=UI_BG)
        outer.pack(fill="both", expand=True)
        cv = tk.Canvas(outer, bg=UI_BG, highlightthickness=0)
        sb = ttk.Scrollbar(outer, orient="vertical", command=cv.yview)
        body = tk.Frame(cv, bg=UI_BG)
        body.bind("<Configure>", lambda _e: cv.configure(scrollregion=cv.bbox("all")))
        cw = cv.create_window((0, 0), window=body, anchor="nw")
        cv.bind("<Configure>", lambda e: cv.itemconfigure(cw, width=e.width))
        cv.configure(yscrollcommand=sb.set)
        cv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        cv.bind_all("<MouseWheel>", lambda e: cv.yview_scroll(int(-e.delta / 120), "units") if win.winfo_exists() else None)

        tk.Label(body, text=f"{name}（{symbol}）专属操作策略树", font=(FONT_FAMILY, 13, "bold"), fg=UI_TEXT, bg=UI_BG, anchor="w").pack(fill="x", padx=20, pady=(14, 2))
        tk.Label(body, text="规则说明：保命线、站不住、掉回、连续N天均以「日K收盘价」确认；盘中实时价用于提前预警提示。减仓比例支持填 1/3、0.33 或 33%。", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_BG, anchor="w", wraplength=630, justify="left").pack(fill="x", padx=20, pady=(0, 8))

        entries: dict[str, tk.Entry] = {}

        def add_entry(parent, key, label, val, width=9):
            f = tk.Frame(parent, bg=UI_SUBTLE)
            tk.Label(f, text=label, font=(FONT_FAMILY, 8), fg="#C7D3E3", bg=UI_SUBTLE).pack(side="left", padx=(0, 4))
            e = tk.Entry(f, width=width, font=(MONO_FAMILY, 9), fg=UI_TEXT, bg="#0F1621", insertbackground=UI_TEXT, relief="flat", bd=0, highlightthickness=1, highlightbackground=UI_BORDER)
            e.insert(0, str(val))
            e.pack(side="left", ipady=4)
            entries[key] = e
            return f

        base_card = tk.Frame(body, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, padx=12, pady=10)
        base_card.pack(fill="x", padx=20, pady=4)
        r0 = tk.Frame(base_card, bg=UI_SUBTLE)
        r0.pack(fill="x", pady=3)
        add_entry(r0, "position_pct", "当前跟踪仓位%", "", 7).pack(side="left", padx=(0, 12))
        add_entry(r0, "ref_low", "现价参考低", "", 7).pack(side="left", padx=(0, 10))
        add_entry(r0, "ref_high", "高", "", 7).pack(side="left", padx=(0, 12))
        r1 = tk.Frame(base_card, bg=UI_SUBTLE)
        r1.pack(fill="x", pady=(6, 0))
        add_entry(r1, "stop_line", "保命线(收盘破)", "", 8).pack(side="left", padx=(0, 12))
        add_entry(r1, "stop_cut_ratio", "保命线砍仓比例", "", 7).pack(side="left", padx=(0, 12))
        add_entry(r1, "reduce_fraction", "每档减仓比例", "", 7).pack(side="left", padx=(0, 0))

        lv_head = tk.Frame(body, bg=UI_BG)
        lv_head.pack(fill="x", padx=20, pady=(8, 2))
        tk.Label(lv_head, text="反抽档位（站稳一关冲下一关；至少 1 档）", font=(FONT_FAMILY, 10, "bold"), fg="#7CC4FF", bg=UI_BG).pack(side="left")
        lv_container = tk.Frame(body, bg=UI_BG)
        lv_container.pack(fill="x", padx=20)

        level_entry_rows: list[dict[str, tk.Entry]] = []

        def rebuild_level_rows(lvls_data):
            nonlocal level_entry_rows
            for child in lv_container.winfo_children():
                child.destroy()
            level_entry_rows = []
            for i, lv in enumerate(lvls_data):
                card_f = tk.Frame(lv_container, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, padx=10, pady=6)
                card_f.pack(fill="x", pady=3)
                tk.Label(card_f, text=f"第{i + 1}档反抽", font=(FONT_FAMILY, 9, "bold"), fg="#7CC4FF", bg=UI_SUBTLE).grid(row=0, column=0, sticky="w", pady=(0, 5))
                row_e: dict[str, tk.Entry] = {}
                specs = [("zone_low", "区间下沿", lv["zone_low"]), ("zone_high", "上沿", lv["zone_high"]), ("fallback_line", "回落减仓线", lv["fallback_line"]), ("confirm_price", "站稳价", lv["confirm_price"]), ("confirm_days", "连续天数", lv["confirm_days"])]
                for j, (k, lbl, val) in enumerate(specs):
                    fr = tk.Frame(card_f, bg=UI_SUBTLE)
                    fr.grid(row=(j // 3), column=(j % 3) + 1, sticky="w", padx=4, pady=2)
                    tk.Label(fr, text=lbl, font=(FONT_FAMILY, 8), fg="#C7D3E3", bg=UI_SUBTLE).pack(side="left", padx=(0, 3))
                    e = tk.Entry(fr, width=8, font=(MONO_FAMILY, 9), fg=UI_TEXT, bg="#0F1621", insertbackground=UI_TEXT, relief="flat", bd=0, highlightthickness=1, highlightbackground=UI_BORDER)
                    e.insert(0, str(val))
                    e.pack(side="left", ipady=3)
                    row_e[k] = e
                level_entry_rows.append(row_e)

        def current_levels_snapshot():
            snap = []
            for re_map in level_entry_rows:
                snap.append({
                    "zone_low": re_map["zone_low"].get().strip() or "0",
                    "zone_high": re_map["zone_high"].get().strip() or "0",
                    "fallback_line": re_map["fallback_line"].get().strip() or "0",
                    "confirm_price": re_map["confirm_price"].get().strip() or "0",
                    "confirm_days": re_map["confirm_days"].get().strip() or "2",
                })
            return snap

        def add_level_row():
            snap = current_levels_snapshot()
            prev = snap[-1] if snap else {"zone_low": "0.85", "zone_high": "0.86", "fallback_line": "0.84"}
            zl = _plan_num(prev["zone_low"], 1.0) * 1.04
            zh = _plan_num(prev["zone_high"], zl * 1.01) * 1.04
            snap.append({"zone_low": f"{zl:.3f}", "zone_high": f"{zh:.3f}", "fallback_line": prev["zone_low"], "confirm_price": f"{zl:.3f}", "confirm_days": "2"})
            rebuild_level_rows(snap)

        self._button(lv_head, "+ 添加一档", add_level_row, kind="secondary", small=True, height=25).pack(side="right")
        self._button(lv_head, "删除末档", lambda: rebuild_level_rows(current_levels_snapshot()[:-1] or current_levels_snapshot()[:1]), kind="ghost", small=True, height=25).pack(side="right", padx=(0, 6))

        note_card = tk.Frame(body, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, padx=10, pady=8)
        note_card.pack(fill="x", padx=20, pady=(8, 6))
        tk.Label(note_card, text="策略备注 / 原文备忘", font=(FONT_FAMILY, 8, "bold"), fg=UI_MUTED, bg=UI_SUBTLE, anchor="w").pack(fill="x")
        note_txt = tk.Text(note_card, height=3, bg="#0F1621", fg="#E8EEF7", font=(FONT_FAMILY, 9), relief="flat", bd=0, padx=6, pady=4, wrap="word")
        note_txt.pack(fill="x", pady=(4, 0))

        def fill_fields(p: dict):
            entries["position_pct"].delete(0, "end")
            entries["position_pct"].insert(0, str(p.get("position_pct", 60)))
            entries["ref_low"].delete(0, "end")
            entries["ref_low"].insert(0, str(p.get("ref_low", 0)))
            entries["ref_high"].delete(0, "end")
            entries["ref_high"].insert(0, str(p.get("ref_high", 0)))
            entries["stop_line"].delete(0, "end")
            entries["stop_line"].insert(0, str(p.get("stop_line", 0)))
            entries["stop_cut_ratio"].delete(0, "end")
            entries["stop_cut_ratio"].insert(0, f"{p.get('stop_cut_ratio', 1/3):.4f}".rstrip("0").rstrip(".") if abs(p.get("stop_cut_ratio", 1/3) - 1/3) > 0.001 else "1/3")
            entries["reduce_fraction"].delete(0, "end")
            entries["reduce_fraction"].insert(0, "1/3" if abs(p.get("reduce_fraction", 1/3) - 1/3) < 0.001 else str(p.get("reduce_fraction")))
            rebuild_level_rows(p.get("levels") or [])
            note_txt.delete("1.0", "end")
            note_txt.insert("1.0", p.get("note", ""))

        init_plan = existing or make_default_stock_plan(secid, name, cur_price)
        fill_fields(init_plan)

        status_var = tk.StringVar(value="")
        status_lbl = tk.Label(body, textvariable=status_var, font=(FONT_FAMILY, 8, "bold"), fg="#FF6B7A", bg=UI_BG, anchor="w")
        status_lbl.pack(fill="x", padx=20, pady=(2, 0))

        def close_editor():
            self._plan_editor_win = None
            try:
                cv.unbind_all("<MouseWheel>")
            except tk.TclError:
                pass
            try:
                win.grab_release()
            except tk.TclError:
                pass
            win.destroy()

        def save_plan():
            try:
                pos_pct = float(entries["position_pct"].get().strip())
                if not (0 <= pos_pct <= 100):
                    raise ValueError("当前跟踪仓位需在 0~100 之间")
                ref_l = float(entries["ref_low"].get().strip())
                ref_h = float(entries["ref_high"].get().strip())
                stop_l = float(entries["stop_line"].get().strip())
                if stop_l <= 0:
                    raise ValueError("保命线必须大于 0")
                stop_r = _parse_plan_ratio(entries["stop_cut_ratio"].get(), 1 / 3)
                red_r = _parse_plan_ratio(entries["reduce_fraction"].get(), 1 / 3)
                snap = current_levels_snapshot()
                if not snap:
                    raise ValueError("至少需要 1 个反抽档位")
                clean_lvls = []
                for i, lv in enumerate(snap):
                    zl = float(lv["zone_low"])
                    zh = float(lv["zone_high"])
                    fbl = float(lv["fallback_line"])
                    cpv = float(lv["confirm_price"])
                    cdv = int(float(lv["confirm_days"]))
                    if zl <= 0 or zh < zl:
                        raise ValueError(f"第{i + 1}档区间不正确：需 0 < 下沿 ≤ 上沿")
                    if not (1 <= cdv <= 20):
                        raise ValueError(f"第{i + 1}档确认天数需在 1~20 之间")
                    clean_lvls.append({"zone_low": zl, "zone_high": zh, "fallback_line": fbl, "confirm_price": cpv, "confirm_days": cdv})
            except ValueError as exc:
                status_var.set(f"填写有误：{exc}")
                return

            prev = self._stock_plans.get(secid) or {}
            saved = dict(prev)
            saved.update({
                "secid": secid, "symbol": symbol, "name": name, "enabled": True,
                "position_pct": pos_pct, "ref_low": ref_l, "ref_high": ref_h,
                "stop_line": stop_l, "stop_cut_ratio": stop_r, "reduce_fraction": red_r,
                "levels": clean_lvls,
                "active_level": min(int(prev.get("active_level", 0)), len(clean_lvls) - 1),
                "note": note_txt.get("1.0", "end").strip(),
                "handled_sig_key": prev.get("handled_sig_key", ""),
                "last_notified_sig_key": prev.get("last_notified_sig_key", ""),
                "history": prev.get("history", []),
            })
            self._stock_plans[secid] = saved
            if save_stock_plans(self.stock_plans_path, self._stock_plans):
                self._toast(f"{name} 操作策略已保存")
                if self.current_stock is not None and self.current_stock.secid == secid:
                    self._render_plan_panel()
                    self._update_plan_strip(self.current_stock)
                    self._sync_plan_overlay_to_chart()
                    self._set_quote_grid_tab("plan")
                close_editor()
            else:
                status_var.set("写入 stock_plans.json 失败，请检查磁盘权限")

        btn_bar = tk.Frame(win, bg=UI_BG)
        btn_bar.pack(fill="x", side="bottom", padx=20, pady=12)
        self._button(btn_bar, "保存策略", save_plan, kind="primary", small=True, height=30).pack(side="right")
        self._button(btn_bar, "取消", close_editor, kind="secondary", small=True, height=30).pack(side="right", padx=(0, 8))

        def load_159327_tpl():
            fill_fields(make_stock_plan_159327(secid, name))
            status_var.set("已载入 159327 原版参数，可继续修改后点「保存策略」")
            status_lbl.configure(fg="#7CC4FF")

        self._button(btn_bar, "载入159327原版模板", load_159327_tpl, kind="secondary", small=True, height=30).pack(side="left")

        # 两段式删除，不弹模态框
        del_state = {"armed": False}

        def click_delete():
            if secid not in self._stock_plans:
                status_var.set("该股尚未保存过策略，直接关闭即可")
                status_lbl.configure(fg="#7CC4FF")
                return
            if not del_state["armed"]:
                del_state["armed"] = True
                del_btn.configure(text="再次点击确认删除")
                status_lbl.configure(fg="#FFB020")
                status_var.set("再点一次红色按钮将删除该股策略（不影响自选股与行情预警）")
                win.after(3500, lambda: (del_btn.configure(text="删除该股策略"), del_state.update(armed=False)) if del_btn.winfo_exists() else None)
                return
            self._stock_plans.pop(secid, None)
            save_stock_plans(self.stock_plans_path, self._stock_plans)
            self._toast(f"{name} 的操作策略已删除")
            if self.current_stock is not None and self.current_stock.secid == secid:
                self._render_plan_panel()
                self._update_plan_strip(self.current_stock)
            self._sync_plan_overlay_to_chart()
            close_editor()

        del_btn = self._button(btn_bar, "删除该股策略", click_delete, kind="danger", small=True, height=30)
        del_btn.pack(side="left", padx=(8, 0))

        win.protocol("WM_DELETE_WINDOW", close_editor)


    def _is_news_tab_active(self) -> bool:
        try:
            return self.notebook.index("current") != self.notebook.index(self.stock_tab)
        except (tk.TclError, IndexError):
            return False


    def _show_index_quote(self, quote: StockQuote) -> None:
        self.current_item = None
        self.current_premarket = None
        self.current_stock = quote
        self._active_index_secid = quote.secid
        self.index_bar.set_active(quote.secid)
        self._render_quote_panel(quote, market_label="指数")
        self._ensure_kline_data()


    def _ui_prefs_path(self) -> Path:
        return Path(CONFIG_PATH).with_name("ui_prefs.json")

    def _load_ui_prefs(self) -> dict:
        try:
            p = self._ui_prefs_path()
            if p.exists():
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
        return {}

    def _save_ui_prefs(self, prefs: dict) -> None:
        try:
            self._ui_prefs_path().write_text(json.dumps(prefs, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _toggle_index_bar_collapsed(self, _event=None):
        if not hasattr(self, "index_bar"):
            return "break"
        new_val = not self.index_bar.is_collapsed()
        self.index_bar.set_collapsed(new_val)
        prefs = self._load_ui_prefs()
        prefs["index_bar_collapsed"] = new_val
        self._save_ui_prefs(prefs)
        return "break"

    def _on_index_bar_select(self, secid: str) -> None:
        quote = self.index_quotes.get(secid)
        if quote is not None:
            self._show_index_quote(quote)
            return
        import stock_client
        def worker():
            try:
                quotes = stock_client.fetch_quotes([secid], 8)
            except Exception:
                quotes = {}
            if self.closed:
                return
            try:
                self.after(0, lambda: self._on_index_quote_fetched(secid, quotes.get(secid)))
            except tk.TclError:
                pass
        threading.Thread(target=worker, daemon=True).start()

    def _on_index_quote_fetched(self, secid: str, quote) -> None:
        if self.closed:
            return
        if quote is not None:
            self.index_quotes[secid] = quote
            self.index_bar.set_quotes({secid: quote})
            self._show_index_quote(quote)
        else:
            self._show_message("指数行情暂不可用", "未能获取该指数的实时行情，请稍后重试。")

    def _add_quote_to_watchlist(self) -> None:
        quote = self.current_stock
        if quote is None:
            return
        if quote.secid not in self.watchlist:
            self.watchlist.append(quote.secid)
            self.stocks[quote.secid] = quote
            self._save_watchlist()
            self._render_stocks(quote.secid)
            self.start_stock_refresh(True)
            self._toast(f"{quote.name} 已加入自选")
        else:
            self._toast("该标的已在自选列表中")


    def _render_quote_panel(self, quote: StockQuote, market_label: str | None = None) -> None:
        self._detail_mode = "quote"
        self.quote_view.tkraise()
        self.q_name_lbl.configure(text=quote.name)
        self.q_symbol_lbl.configure(text=quote.symbol)
        self.q_market_lbl.configure(text=market_label or quote.market or "A股")

        pc = quote.previous_close
        ref = pc if pc is not None else quote.open
        price = quote.price
        if price is not None and ref is not None:
            col = UI_UP if price > ref else UI_DOWN if price < ref else UI_TEXT
        else:
            col = UI_UP if (quote.change_percent or 0) > 0 else UI_DOWN if (quote.change_percent or 0) < 0 else UI_TEXT
        self.q_price_lbl.configure(text=format_price(price), fg=col)
        chg_pct = quote.change_percent
        pct_col = UI_UP if (chg_pct or 0) > 0 else UI_DOWN if (chg_pct or 0) < 0 else UI_MUTED
        self.q_change_lbl.configure(text=f"{self._fmt_signed_price(quote.change)}   {format_percent(chg_pct)}", fg=pct_col)
        updated = quote.updated.astimezone().strftime("%H:%M:%S") if quote.updated else datetime.now().strftime("%H:%M:%S")
        self.q_updated_lbl.configure(text=f"行情时间 {updated}  ·  红涨绿跌")

        def vs_pc(v: float | None) -> str:
            if v is None or ref is None:
                return UI_TEXT
            return UI_UP if v > ref else UI_DOWN if v < ref else UI_TEXT

        values = {
            "open": (format_price(quote.open), vs_pc(quote.open)),
            "previous_close": (format_price(quote.previous_close), UI_TEXT),
            "high": (format_price(quote.high), vs_pc(quote.high)),
            "low": (format_price(quote.low), vs_pc(quote.low)),
            "volume": (format_large_number(quote.volume), UI_TEXT),
            "amount": (format_large_number(quote.amount), UI_TEXT),
            "turnover_rate": (format_percent(quote.turnover_rate, False), UI_TEXT),
            "amplitude": (format_percent(quote.amplitude, False), UI_TEXT),
            "volume_ratio": (self._fmt_2(quote.volume_ratio), UI_TEXT),
            "pe": (self._fmt_2(quote.pe) if quote.pe else "—", UI_TEXT),
            "pb": (self._fmt_2(quote.pb) if quote.pb else "—", UI_TEXT),
            "total_market_cap": (format_large_number(quote.total_market_cap), UI_TEXT),
        }
        for key, lbl in self.q_grid_values.items():
            text, color = values.get(key, ("--", UI_TEXT))
            lbl.configure(text=text, fg=color)

        self._update_tech_strip(quote)

        if quote.secid in self.watchlist:
            self.q_add_btn.pack_forget()
            if self.q_del_btn.winfo_manager() != "pack":
                self.q_del_btn.pack(side="right")
        else:
            self.q_del_btn.pack_forget()
            if self.q_add_btn.winfo_manager() != "pack":
                self.q_add_btn.pack(side="right")
        self.q_open_btn.configure(state="normal")
        self.q_copy_btn.configure(state="normal")
        self._sync_chart_tabs()
        if getattr(self, "_book_tab", "grid") == "book":
            self._render_book_canvas()
        self._update_plan_strip(quote)
        self._sync_plan_overlay_to_chart()
        if getattr(self, "_book_tab", "grid") == "plan":
            self._render_plan_panel()
        self._schedule_diag_refresh(quote.secid)

    def _sync_chart_tabs(self) -> None:
        for mode, lbl in self._chart_tab_labels.items():
            if mode == self._chart_mode:
                lbl.configure(bg=UI_PRIMARY, fg="#FFFFFF")
            else:
                lbl.configure(bg=UI_SUBTLE, fg=UI_MUTED)


    def _update_tech_strip(self, quote: StockQuote, daily: list | None = None) -> None:
        ma5, ma10, ma20, ma60 = quote.ma5, quote.ma10, quote.ma20, quote.ma60
        rsi14, dif, dea, hist = quote.rsi14, quote.macd_dif, quote.macd_signal, quote.macd_hist
        if daily is None:
            cached = self._kline_cache.get(quote.secid)
            daily = cached[1].get("daily") if cached else None
        if daily and len(daily) >= 26:
            from stock_client import calculate_technicals
            t = calculate_technicals([r[2] for r in daily])
            ma5, ma10, ma20, ma60 = t["ma5"], t["ma10"], t["ma20"], t["ma60"]
            rsi14, dif, dea, hist = t["rsi14"], t["macd_dif"], t["macd_signal"], t["macd_hist"]
        def fmt_ind(v):
            if v is None:
                return "--"
            return f"{v:.3f}" if abs(v) < 10 else f"{v:.2f}"
        self.q_tech_var.set(
            f"MA5 {fmt_ind(ma5)}  MA10 {fmt_ind(ma10)}  MA20 {fmt_ind(ma20)}  MA60 {fmt_ind(ma60)}\n"
            f"RSI {self._fmt_2(rsi14)}  DIF {fmt_ind(dif)}  DEA {fmt_ind(dea)}  MACD {fmt_ind(hist)}"
        )


    def _switch_chart_mode(self, mode: str) -> None:
        self._chart_mode = mode
        self._sync_chart_tabs()
        self.kline_chart.set_mode(mode)
        if self.current_stock is not None:
            self._apply_kline_to_chart(self.current_stock, from_cache=True)
            self._ensure_kline_data()


    def _ensure_kline_data(self, force: bool = False) -> None:
        quote = self.current_stock
        if quote is None or self.closed:
            return
        secid = quote.secid
        now = time.monotonic()
        cached = self._kline_cache.get(secid)
        if not force and cached and now - cached[0] < 60:
            self._apply_kline_to_chart(quote, data=cached[1])
            return
        if secid in self._kline_inflight:
            return
        self._kline_inflight.add(secid)
        self.kline_chart.message = f"正在加载 {quote.name} K线数据…"
        if not (cached and cached[1].get("daily")):
            self.kline_chart.daily = []
            self.kline_chart.minute = []
            self.kline_chart._draw()
        self.q_chart_hint_lbl.configure(text="数据加载中…")

        import stock_client
        def worker():
            try:
                data = stock_client.fetch_kline_data(secid, 800, 8, include_periods=True)
                err = ""
            except Exception as exc:
                data, err = {}, str(exc) or exc.__class__.__name__
            if self.closed:
                return
            try:
                self.after(0, lambda: self._on_kline_loaded(secid, data, err))
            except tk.TclError:
                pass
        threading.Thread(target=worker, daemon=True).start()

    def _on_kline_loaded(self, secid: str, data: dict, error: str) -> None:
        self._kline_inflight.discard(secid)
        if self.closed:
            return
        if data and data.get("daily"):
            self._kline_cache[secid] = (time.monotonic(), data)
            self._ensure_stock_plans_loaded()
            self._plan_bars_cache[secid] = (time.monotonic(), data.get("daily"))
            if data.get("book"):
                self._book_cache[secid] = data["book"]
            if len(self._kline_cache) > 80:
                oldest = min(self._kline_cache, key=lambda k: self._kline_cache[k][0])
                self._kline_cache.pop(oldest, None)
        if self.current_stock is not None and self.current_stock.secid == secid and getattr(self, "_detail_mode", "") == "quote":
            if data and data.get("daily"):
                self._apply_kline_to_chart(self.current_stock, data=data)
                self._update_tech_strip(self.current_stock, data.get("daily"))
                if self._book_tab == "book":
                    self._render_book_canvas()
            else:
                self.kline_chart.set_data(daily=[], minute=[], message=f"K线数据暂不可用\n{error}")
                self.q_chart_hint_lbl.configure(text="K线数据暂不可用")

    def _apply_kline_to_chart(self, quote: StockQuote, data: dict | None = None, from_cache: bool = False) -> None:
        self._sync_plan_overlay_to_chart()
        if data is None:
            cached = self._kline_cache.get(quote.secid)
            data = cached[1] if cached else {}
        if data.get("book"):
            self._book_cache[quote.secid] = data["book"]
        daily = data.get("daily") or []
        minute = data.get("minute") or []
        mode = self._chart_mode
        bars_for_chart = daily
        if mode == "weekly":
            bars_for_chart = data.get("weekly") or []
            self.kline_chart.period_label = "周K"
        elif mode == "monthly":
            bars_for_chart = data.get("monthly") or []
            self.kline_chart.period_label = "月K"
        else:
            self.kline_chart.period_label = "日K"

        if mode == "minute" and len(minute) >= 20:
            self.kline_chart.set_mode("minute")
            self.q_chart_hint_lbl.configure(text="白线价格 / 黄线均价")
            self.kline_chart.set_data(daily=daily, minute=minute, prev_close=quote.previous_close, message="")
        elif mode == "minute" and daily:
            self.kline_chart.set_mode("daily")
            self.kline_chart.period_label = "日K"
            self.q_chart_hint_lbl.configure(text="暂无分时点，已显示日K")
            self.kline_chart.set_data(daily=daily, minute=minute, prev_close=quote.previous_close, message="")
        elif mode in ("daily", "weekly", "monthly") and bars_for_chart:
            self.kline_chart.set_mode(mode)
            label_map = {"daily": "日K前复权", "weekly": "周K前复权", "monthly": "月K前复权"}
            self.q_chart_hint_lbl.configure(text=label_map[mode] + " · 滚轮")
            self.kline_chart.set_data(daily=bars_for_chart, minute=minute, prev_close=quote.previous_close, message="")
        else:
            # 对应周期暂无缓存或正在加载
            self.kline_chart.set_mode(mode)
            if not from_cache:
                self.kline_chart.set_data(daily=[], minute=minute, prev_close=quote.previous_close, message="正在加载 K 线数据…")
            self.q_chart_hint_lbl.configure(text="数据加载中…" if not bars_for_chart else "")
            if bars_for_chart:
                self.kline_chart.set_data(daily=bars_for_chart, minute=minute, prev_close=quote.previous_close, message="")


    def _fetch_index_quotes(self) -> None:
        self._last_index_fetch_at = time.monotonic()
        if self.closed or self._index_inflight:
            return
        self._index_inflight = True
        import stock_client
        secids = [secid for secid, _ in IndexTickerBar.INDICES]

        def worker():
            try:
                quotes = stock_client.fetch_quotes(secids, 8)
            except Exception:
                quotes = {}
            if self.closed:
                return
            try:
                self.after(0, lambda: self._finish_index_quotes(quotes))
            except tk.TclError:
                pass
        threading.Thread(target=worker, daemon=True).start()

    def _finish_index_quotes(self, quotes: dict) -> None:
        self._index_inflight = False
        if self.closed or not quotes:
            return
        self.index_quotes.update(quotes)
        self.index_bar.set_quotes(self.index_quotes)
        if self._active_index_secid and self._active_index_secid in quotes and self._active_index_secid in self.index_quotes:
            cur = self.index_quotes[self._active_index_secid]
            if self.current_stock and self.current_stock.secid == self._active_index_secid and getattr(self, "_detail_mode", "") == "quote":
                self._render_quote_panel(cur, market_label="指数")
                self.current_stock = cur


    def _update_market_phase(self) -> None:
        now = datetime.now()
        wd = now.weekday()
        mins = now.hour * 60 + now.minute
        if wd >= 5:
            phase = "A股周末休市"
        elif 555 <= mins < 570:
            phase = "集合竞价 09:15-09:30"
        elif 570 <= mins < 690:
            phase = "● A股交易中"
        elif 690 <= mins < 780:
            phase = "午间休市 11:30-13:00"
        elif 780 <= mins < 900:
            phase = "● A股交易中"
        else:
            phase = "A股已收盘"
        self.market_phase_var.set(phase)


    def _init_pro_state(self) -> None:
        """初始化专业扩展模块状态（在 _build_ui 之前调用）。"""
        self.alerts_path = ALERTS_PATH
        self._book_cache: dict[str, dict] = {}
        self._book_tab = "grid"  # grid | book
        self._book_refreshing = False
        self._last_book_fetch_at = 0.0
        self._pro_style_ready = False

        # 板块资金
        self.board_chip_labels: dict[str, tk.Label] = {}
        self.boards_data: list[dict] = []
        self.board_sort_col = "change_pct"
        self.board_sort_desc = True
        self.board_constituents: list[dict] = []
        self.cons_sort_col = "amount_yuan"
        self.cons_sort_desc = True
        self.board_fund_list: list[dict] = []
        self.fund_sort_col = "main_inflow"
        self.fund_sort_desc = True
        self._board_loading = False
        self._board_req_token = 0
        self._board_cons_req_token = 0
        self._board_selected_code = ""
        self._current_board_name = ""
        self._board_auto_last = 0.0
        self._fund_loading = False
        self._market_snap: dict | None = None
        self._board_mode = "hy"  # hy | hy2 | gn | fund

        # 智能选股
        self.screener_strategy_key = "macd_gold"
        self.screener_pool_key = "active300"
        self.screener_strategy_chips: dict[str, tk.Label] = {}
        self.screener_pool_chips: dict[str, tk.Label] = {}
        self.screener_running = False
        self.screener_rows: list[dict] = []
        self._screener_auto_ran = False

        # 多股同列
        self.multi_grid_size = 4
        self.multi_page = 0
        self.multi_mode = "minute"
        self.multi_cards: list[dict] = []
        self.multi_layout_labels: dict[int, tk.Label] = {}
        self.multi_mode_labels: dict[str, tk.Label] = {}
        self.multi_data_cache: dict[str, tuple[float, dict]] = {}
        self._multi_inflight = False
        self._multi_last_fetch = 0.0
        self._multi_hid_detail = False
        self._multi_saved_detail = True

        # 预警中心
        self.alert_rules: list[dict] = []
        self._alert_history: list[str] = []
        self._alert_inflight = False
        self._alert_last_check = 0.0
        self.alert_sound_var = tk.BooleanVar(value=True)
        self.alert_status_var = tk.StringVar(value="预警监控已就绪：每 5 秒自动检测一次，自选股直接读取实时行情，触发时弹窗并声音提醒。")
        self.alert_code_var = tk.StringVar()
        self.alert_val_var = tk.StringVar()
        self.alert_cond_var = tk.StringVar(value=ALERT_CONDITIONS[0][1])
        self.alert_combo_var = tk.StringVar()
        self._alert_combo_map: dict[str, str] = {}
        self._load_alerts()


    def _pro_tree(self, parent, col_defs, headings, widths, selectmode="browse"):
        """创建统一深色专业表格。col_defs/headings/widths 为等长列表或元组，col_defs 顺序即显示顺序。"""
        if not self._pro_style_ready:
            style = ttk.Style(self)
            style.configure(
                "Pro.Treeview",
                font=(FONT_FAMILY, 9),
                rowheight=28,
                background="#101722",
                fieldbackground="#101722",
                foreground=UI_TEXT,
                bordercolor="#101722",
                lightcolor="#101722",
                darkcolor="#101722",
                borderwidth=0,
                relief="flat",
            )
            style.map("Pro.Treeview", background=[("selected", "#1B3B63")], foreground=[("selected", "#FFFFFF")])
            style.configure(
                "Pro.Treeview.Heading",
                font=(FONT_FAMILY, 9, "bold"),
                foreground="#B7C5D8",
                padding=(4, 7),
                background=UI_SUBTLE,
                relief="flat",
                bordercolor=UI_BORDER,
                lightcolor=UI_BORDER,
                darkcolor=UI_BORDER,
            )
            style.map("Pro.Treeview.Heading", background=[("active", "#223046")], foreground=[("active", "#7CC4FF")])
            self._pro_style_ready = True

        box = tk.Frame(parent, bg="#101722", highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        box.pack(fill="both", expand=True)
        tree = ttk.Treeview(box, columns=tuple(col_defs), show="headings", selectmode=selectmode, style="Pro.Treeview")
        has_named_flex = any(c in ("lead", "reason") for c in col_defs)
        for col, head, w in zip(col_defs, headings, widths):
            anchor = "w" if col in ("name", "board_name", "lead", "reason", "metric", "cond") else "e"
            if col in ("symbol", "code"):
                anchor = "center"
            stretch = (col in ("lead", "reason")) if has_named_flex else (col == "name")
            tree.heading(col, text=head, anchor=anchor)
            tree.column(col, width=w, minwidth=48, stretch=stretch, anchor=anchor)
        vsb = ttk.Scrollbar(box, orient="vertical", command=tree.yview)
        hsb = ttk.Scrollbar(box, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vsb.set, xscrollcommand=self._make_xscroll_handler(hsb))
        tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        box.rowconfigure(0, weight=1)
        box.columnconfigure(0, weight=1)
        tree.tag_configure("up", foreground=UI_UP)
        tree.tag_configure("down", foreground=UI_DOWN)
        tree.tag_configure("flat", foreground=UI_TEXT)
        tree._pro_box = box
        return tree


    def _load_alerts(self) -> None:
        try:
            if self.alerts_path.exists():
                data = json.loads(self.alerts_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    rules = data.get("rules") or []
                    self._alert_history = [str(x) for x in (data.get("history") or [])][-50:]
                elif isinstance(data, list):
                    rules = data
                else:
                    rules = []
                clean = []
                for r in rules:
                    if isinstance(r, dict) and r.get("secid") and r.get("cond") in ALERT_COND_MAP and isinstance(r.get("value"), (int, float)):
                        r.setdefault("id", f"a_{abs(hash(str(r))) % 10**10}")
                        r.setdefault("enabled", True)
                        r.setdefault("triggered", False)
                        r.setdefault("triggered_at", "")
                        r.setdefault("name", str(r["secid"]))
                        r.setdefault("value", float(r["value"]))
                        clean.append(r)
                self.alert_rules = clean
        except (OSError, ValueError):
            self.alert_rules = []


    def _save_alerts(self) -> None:
        try:
            payload = {"rules": self.alert_rules, "history": self._alert_history[-50:]}
            tmp = self.alerts_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.alerts_path)
        except OSError as exc:
            self.alert_status_var.set(f"预警规则保存失败：{exc}")


    def _show_external_stock(self, stock_dict: dict) -> None:
        """在右侧行情面板秒开板块/选股中的个股（先显示快照，再后台补全实时字段与K线）。"""
        import stock_client
        quote = stock_client.quote_from_board_stock(stock_dict)
        self.current_item = None
        self.current_premarket = None
        self.current_stock = quote
        self._active_index_secid = None
        if hasattr(self, "index_bar"):
            self.index_bar.set_active(None)
        if not self.detail_visible:
            self._set_detail_panel_visible(True)
        self._render_quote_panel(quote)
        self.stocks.setdefault(quote.secid, quote)
        self._ensure_kline_data()

        secid = quote.secid
        def worker():
            try:
                fresh = stock_client._fetch_tencent_quotes([secid], 5).get(secid)
            except Exception:
                fresh = None
            if self.closed:
                return
            try:
                self.after(0, lambda: self._on_external_quote_enriched(secid, fresh))
            except tk.TclError:
                pass
        threading.Thread(target=worker, daemon=True).start()


    def _on_external_quote_enriched(self, secid: str, fresh) -> None:
        if self.closed or fresh is None:
            return
        self.stocks[secid] = fresh
        if secid in self.watchlist:
            # 已在自选中的个股同步刷新自选表行
            self._render_stocks(secid)
        if (
            self.current_stock is not None
            and self.current_stock.secid == secid
            and getattr(self, "_detail_mode", "") == "quote"
            and self.quote_view.winfo_ismapped()
        ):
            self.current_stock = fresh
            self._render_quote_panel(fresh)
            self._ensure_kline_data()


    def _add_external_secids(self, secids: list[str], label: str = "") -> None:
        import stock_client
        clean = list(dict.fromkeys(s for s in secids if isinstance(s, str) and "." in s))
        if not clean:
            self._toast("请先选择要添加的股票")
            return
        added = []
        skipped_full = 0
        for secid in clean:
            if secid in self.watchlist:
                continue
            if len(self.watchlist) >= 50:
                skipped_full += 1
                continue
            self.watchlist.append(secid)
            added.append(secid)
        if not added:
            msg = "自选股已达 50 只上限，未能继续添加" if skipped_full else "所选股票已全部在自选股中"
            self._toast(msg)
            return
        err = self._save_watchlist()
        self.start_stock_refresh(True)
        self._toast(f"已添加 {len(added)} 只到自选股" + (f"（{label}）" if label else "") + (f"，{skipped_full} 只因超上限未加" if skipped_full else ""))
        if err:
            self.stock_status_var.set(f"自选股保存失败：{err}")

        def worker():
            try:
                quotes = stock_client.fetch_quotes(added, 8)
            except Exception:
                try:
                    quotes = stock_client._fetch_tencent_quotes(added, 6)
                except Exception:
                    quotes = {}
            if self.closed:
                return
            try:
                self.after(0, lambda: self._on_added_external_quotes(added, quotes))
            except tk.TclError:
                pass
        threading.Thread(target=worker, daemon=True).start()


    def _on_added_external_quotes(self, secids: list[str], quotes: dict) -> None:
        for secid, q in quotes.items():
            if secid in self.watchlist:
                self.stocks[secid] = q
        if self._is_watchlist_visible():
            target = secids[0] if secids and secids[0] in self.stocks else None
            self._render_stocks(target)
        else:
            self._update_mini_quotes()
        self.after(800, lambda: self.start_stock_refresh(True))


    def _prefill_alert_for_secid(self, secid: str) -> None:
        self._select_stock_subtab(4)
        symbol = secid.split(".", 1)[1] if "." in secid else secid
        self.alert_code_var.set(symbol)
        quote = self.stocks.get(secid)
        if quote is not None and quote.price is not None:
            cond_key = ALERT_COND_LABEL_TO_KEY.get(self.alert_cond_var.get(), "price_above")
            val = quote.change_percent if cond_key.startswith("pct") else quote.price
            if cond_key == "price_below" and quote.price:
                val = round(quote.price * 0.98, 3)
            elif cond_key == "price_above" and quote.price:
                val = round(quote.price * 1.03, 3)
            if val is not None:
                self.alert_val_var.set(f"{val:.3f}".rstrip("0").rstrip("."))
        self._toast(f"已填入 {symbol}，设置条件后点击“添加预警”")


    def _set_quote_grid_tab(self, tab: str) -> None:
        self._init_diag_lazy()
        self._book_tab = tab
        for key, lbl in self.q_subtab_labels.items():
            if key == tab:
                lbl.configure(bg=UI_PRIMARY, fg="#FFFFFF")
            else:
                lbl.configure(bg=UI_SUBTLE, fg=UI_MUTED)
        for key, wrap in (("grid", self.q_grid_wrap), ("book", self.q_book_wrap), ("diag", self.q_diag_wrap), ("plan", self.q_plan_wrap)):
            if key == tab:
                if not wrap.winfo_manager():
                    wrap.pack(fill="x", pady=(0, 8), before=self.q_chart_box)
            elif wrap.winfo_manager():
                wrap.pack_forget()
        self._update_plan_strip(self.current_stock) if self.current_stock is not None else None
        if tab == "book":
            self._render_book_canvas()
            if self.current_stock is not None:
                self._refresh_book_now(force=True)
        elif tab == "diag":
            self._render_diag_summary()
            self._ensure_diagnosis()
        elif tab == "plan":
            self._render_plan_panel()


    def _render_book_canvas(self) -> None:
        if not hasattr(self, "q_book_canvas") or not self.q_book_canvas.winfo_exists():
            return
        cv = self.q_book_canvas
        cv.delete("all")
        w = max(cv.winfo_width(), 240)
        h = max(cv.winfo_height(), 175)
        quote = self.current_stock
        book = self._book_cache.get(quote.secid) if quote is not None else None

        if not book or not book.get("bid"):
            cv.create_text(w / 2, h / 2, text="正在获取五档盘口数据…", font=(FONT_FAMILY, 9), fill=UI_MUTED)
            self.q_book_meta_var.set("涨停 --   跌停 --   均价 --")
            self.q_book_weibi_lbl.configure(text="委比 --", fg=UI_MUTED)
            if quote is not None:
                self._refresh_book_now()
            return

        ref = quote.previous_close if quote and quote.previous_close else None
        max_vol = max([v for _, v in book["bid"]] + [v for _, v in book["ask"]] + [1.0])
        bar_right = w - 78
        bar_max_w = max(12.0, min(96.0, bar_right - 112))

        rows = []
        for i in range(4, -1, -1):
            rows.append((f"卖{i+1}", book["ask"][i], True))
        for i in range(5):
            rows.append((f"买{i+1}", book["bid"][i], False))

        y = 12
        for label, (price, vol), is_ask in rows:
            # 背景量柱
            bw = (vol / max_vol) * bar_max_w if max_vol > 0 else 0
            if bw > 0.5:
                cv.create_rectangle(bar_right - bw, y - 8, bar_right, y + 8, fill="#2A1620" if is_ask else "#153329", outline="")
            cv.create_text(10, y, text=label, font=(FONT_FAMILY, 8), fill=UI_MUTED, anchor="w")
            if price and price > 0:
                pcol = _pct_col((price - ref) if ref else 0)
                ptext = _fmt_wan_price(price)
            else:
                pcol = UI_MUTED
                ptext = "—"
            cv.create_text(52, y, text=ptext, font=(MONO_FAMILY, 9, "bold"), fill=pcol, anchor="w")
            cv.create_text(bar_right + 6, y, text=f"{vol:,.0f}" if vol else "—", font=(MONO_FAMILY, 9), fill="#D5E0F0", anchor="w")
            y += 17

        # 底部委比条
        weibi = book.get("weibi")
        weicha = book.get("weicha")
        if weibi is not None:
            wb_col = UI_UP if weibi >= 0 else UI_DOWN
            self.q_book_weibi_lbl.configure(
                text=f"委比 {weibi:+.2f}%   委差 {weicha:+.0f} 手", fg=wb_col
            )
            track_y = h - 8
            cv.create_rectangle(10, track_y - 3, w - 10, track_y + 3, fill=UI_SUBTLE, outline="")
            mid = w / 2
            half = (w - 20) / 2
            fill_w = abs(weibi) / 100.0 * half
            if weibi >= 0:
                cv.create_rectangle(mid, track_y - 3, mid + fill_w, track_y + 3, fill=UI_UP, outline="")
            else:
                cv.create_rectangle(mid - fill_w, track_y - 3, mid, track_y + 3, fill=UI_DOWN, outline="")
        else:
            self.q_book_weibi_lbl.configure(text="委比 --", fg=UI_MUTED)

        lu, ld, avg = book.get("limit_up"), book.get("limit_down"), book.get("avg_price")
        self.q_book_meta_var.set(
            f"涨停 {format_price(lu)}   跌停 {format_price(ld)}   均价 {format_price(avg)}"
        )


    def _refresh_book_now(self, force: bool = False) -> None:
        import stock_client
        quote = self.current_stock
        if quote is None or self.closed:
            return
        secid = quote.secid
        now = time.monotonic()
        if self._book_refreshing and not force:
            return
        if not force and now - self._last_book_fetch_at < 3:
            return
        if self._book_refreshing:
            return
        self._book_refreshing = True
        self._last_book_fetch_at = now

        def worker():
            try:
                books = stock_client.fetch_quote_books([secid], 5)
            except Exception:
                books = {}
            if self.closed:
                return
            try:
                self.after(0, lambda: self._on_book_fetched(secid, books.get(secid)))
            except tk.TclError:
                pass
        threading.Thread(target=worker, daemon=True).start()


    def _on_book_fetched(self, secid: str, book: dict | None) -> None:
        self._book_refreshing = False
        if self.closed or not book:
            return
        self._book_cache[secid] = book
        if self.current_stock is not None and self.current_stock.secid == secid and self._book_tab == "book":
            self._render_book_canvas()


    def _book_auto_tick(self) -> None:
        now = time.monotonic()
        if now - self._last_book_fetch_at < 5:
            return
        if self.current_stock is None or self.closed:
            return
        if getattr(self, "_detail_mode", "") == "quote" and self.quote_view.winfo_ismapped():
            self._refresh_book_now()


    def _build_board_flow_tab(self, parent: tk.Frame) -> None:
        # 顶部：市场情绪仪表盘
        dash = tk.Frame(parent, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        dash.pack(fill="x", padx=10, pady=(8, 5))
        kpi_row = tk.Frame(dash, bg=UI_SUBTLE, padx=10, pady=8)
        kpi_row.pack(fill="x")
        self._board_kpi_labels = {}
        kpis = (
            ("amount", "两市成交额"),
            ("updown", "上涨 / 下跌"),
            ("limit", "涨停 / 跌停"),
            ("inflow", "主力净流入合计"),
            ("time", "快照时间"),
        )
        for idx, (key, caption) in enumerate(kpis):
            cell = tk.Frame(kpi_row, bg=UI_SUBTLE)
            cell.grid(row=0, column=idx, sticky="w", padx=(0 if idx == 0 else 18, 6))
            tk.Label(cell, text=caption, font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_SUBTLE, anchor="w").pack(anchor="w")
            lbl = tk.Label(cell, text="--", font=(MONO_FAMILY if key != "time" else FONT_FAMILY, 12, "bold"), fg=UI_TEXT, bg=UI_SUBTLE, anchor="w")
            lbl.pack(anchor="w", pady=(3, 0))
            self._board_kpi_labels[key] = lbl

        breadth_row = tk.Frame(dash, bg=UI_SUBTLE, padx=10)
        breadth_row.pack(fill="x", pady=(0, 7))
        cv = tk.Canvas(breadth_row, height=10, bg=UI_SUBTLE, highlightthickness=0, bd=0)
        cv.pack(side="left", fill="x", expand=True, padx=(0, 10))
        self._board_breadth_canvas = cv
        cv.bind("<Configure>", lambda _e: self._draw_breadth_bar())
        self.board_status_var = tk.StringVar(value="正在连接板块与市场数据…")
        tk.Label(breadth_row, textvariable=self.board_status_var, font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_SUBTLE, anchor="e").pack(side="right")

        # 模式切换与操作行
        bar = tk.Frame(parent, bg=UI_BG, padx=10)
        bar.pack(fill="x", pady=(2, 4))
        for mode, text in (("hy", "一级行业"), ("hy2", "二级行业"), ("gn", "概念板块"), ("fund", "主力资金榜")):
            lbl = tk.Label(bar, text=f"  {text}  ", font=(FONT_FAMILY, 9, "bold"), bg=UI_SUBTLE, fg=UI_MUTED, padx=5, pady=4, cursor="hand2")
            lbl.pack(side="left", padx=(0, 5))
            lbl.bind("<Button-1>", lambda _e, m=mode: self._set_board_mode(m))
            self.board_chip_labels[mode] = lbl

        self.board_run_btn = self._button(bar, "刷新板块", lambda: self.start_board_flow_refresh(force=True), kind="secondary", small=True, height=27)
        self.board_run_btn.pack(side="right")
        self._button(bar, "领涨股详情", self._open_board_lead_stock, kind="ghost", small=True, height=27).pack(side="right", padx=(0, 4))

        hint = tk.Label(parent, text="点击板块行加载下方成分股  ·  单击股票在右侧看K线/五档  ·  双击股票或右键加入自选  ·  点击表头排序", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_BG, anchor="w")
        hint.pack(fill="x", padx=12, pady=(0, 4))

        # 板块列表卡片
        self.board_card = tk.Frame(parent, bg=UI_BG)
        self.board_card.pack(fill="both", expand=True, padx=10, pady=(0, 4))
        board_cols = ["name", "price", "change_pct", "change_d5", "turnover_rate", "amount", "main_inflow", "zgb", "lead"]
        board_heads = ["板块名称", "最新", "涨跌幅", "5日涨幅", "换手率", "成交额", "主力净流入", "涨/总数", "领涨股（涨幅）"]
        board_ws = [86, 70, 74, 72, 68, 84, 94, 70, 126]
        self.board_tree = self._pro_tree(self.board_card, board_cols, board_heads, board_ws)
        self.board_tree._pro_box.pack_configure(pady=(0, 0))
        bmap = {"name": "name", "price": "price", "change_pct": "change_pct", "change_d5": "change_d5", "turnover_rate": "turnover_rate", "amount": "amount", "main_inflow": "main_inflow", "zgb": "up_count", "lead": "lead"}
        for col, key in bmap.items():
            self.board_tree.heading(col, command=lambda c=key: self._sort_board_by(c))
        self.board_tree.bind("<<TreeviewSelect>>", self._on_board_select)

        # 主力资金榜卡片（与板块列表同位置切换）
        self.fund_card = tk.Frame(parent, bg=UI_BG)
        fund_cols = ["name", "symbol", "price", "change_pct", "main_inflow", "turnover_rate", "amount", "pe", "market_cap"]
        fund_heads = ["名称", "代码", "最新价", "涨跌幅", "主力净流入", "换手率", "成交额", "市盈率", "总市值"]
        fund_ws = [104, 68, 74, 78, 104, 74, 90, 72, 92]
        self.fund_tree = self._pro_tree(self.fund_card, fund_cols, fund_heads, fund_ws)
        fmap = {"name": "name", "symbol": "symbol", "price": "price", "change_pct": "change_pct", "main_inflow": "main_inflow", "turnover_rate": "turnover_rate", "amount": "amount_yuan", "pe": "pe", "market_cap": "market_cap"}
        for col, key in fmap.items():
            self.fund_tree.heading(col, command=lambda c=key: self._sort_fund_by(c))
        self.fund_tree.bind("<<TreeviewSelect>>", self._on_fund_select)
        self.fund_tree.bind("<Double-1>", lambda _e: self._add_selected_tree_stocks(self.fund_tree, self._fund_by_iid))
        self.fund_tree.bind("<Button-3>", lambda e: self._show_table_stock_menu(e, self.fund_tree, self._fund_by_iid))

        # 成分股卡片
        self.cons_card = tk.Frame(parent, bg=UI_BG)
        self.cons_card.pack(fill="both", expand=True, padx=10, pady=(0, 8))
        cons_head = tk.Frame(self.cons_card, bg=UI_BG)
        cons_head.pack(fill="x", pady=(2, 4))
        self.board_cons_title_var = tk.StringVar(value="板块成分股（先选择上方板块）")
        tk.Label(cons_head, textvariable=self.board_cons_title_var, font=(FONT_FAMILY, 9, "bold"), fg="#7CC4FF", bg=UI_BG, anchor="w").pack(side="left")
        self._button(cons_head, "添加选中", self._add_selected_cons_stock, kind="primary", small=True, height=25).pack(side="right")
        cons_cols = ["name", "symbol", "price", "change_pct", "turnover_rate", "volume_ratio", "amount", "main_inflow", "pe"]
        cons_heads = ["名称", "代码", "最新价", "涨跌幅", "换手率", "量比", "成交额", "主力净流入", "市盈率"]
        cons_ws = [112, 70, 78, 82, 76, 60, 96, 104, 76]
        self.cons_tree = self._pro_tree(self.cons_card, cons_cols, cons_heads, cons_ws)
        cmap = {"name": "name", "symbol": "symbol", "price": "price", "change_pct": "change_pct", "turnover_rate": "turnover_rate", "volume_ratio": "volume_ratio", "amount": "amount_yuan", "main_inflow": "main_inflow", "pe": "pe"}
        for col, key in cmap.items():
            self.cons_tree.heading(col, command=lambda c=key: self._sort_cons_by(c))
        self.cons_tree.bind("<<TreeviewSelect>>", self._on_cons_select)
        self.cons_tree.bind("<Double-1>", lambda _e: self._add_selected_tree_stocks(self.cons_tree, self._cons_by_iid))
        self.cons_tree.bind("<Button-3>", lambda e: self._show_table_stock_menu(e, self.cons_tree, self._cons_by_iid))

        # 映射 iid -> stock dict（避免行索引在排序后错位）
        self._cons_iid_map: dict[str, dict] = {}
        self._fund_iid_map: dict[str, dict] = {}
        # 以 iid 为键的字典引用包装
        class _MapProxy:
            def __init__(self, getter):
                self._getter = getter
            def get(self, iid):
                return self._getter().get(iid, {})
        self._cons_by_iid = _MapProxy(lambda: self._cons_iid_map)
        self._fund_by_iid = _MapProxy(lambda: self._fund_iid_map)
        self._set_board_mode("hy")


    def _set_board_mode(self, mode: str) -> None:
        self._board_mode = mode
        for key, lbl in self.board_chip_labels.items():
            if key == mode:
                lbl.configure(bg=UI_PRIMARY, fg="#FFFFFF")
            else:
                lbl.configure(bg=UI_SUBTLE, fg=UI_MUTED)
        is_fund = mode == "fund"
        # 成分股区在资金榜模式下隐藏，资金榜占据上方区域
        if is_fund:
            self.board_card.pack_forget()
            self.cons_card.pack_forget()
            if not self.fund_card.winfo_manager():
                self.fund_card.pack(fill="both", expand=True, padx=10, pady=(2, 8))
            self.board_cons_title_var.set("全市场主力资金榜（点击表头切换净流入/净流出排序）")
        else:
            if self.fund_card.winfo_manager():
                self.fund_card.pack_forget()
            if not self.cons_card.winfo_manager():
                self.cons_card.pack(fill="both", expand=True, padx=10, pady=(0, 8))
            if not self.board_card.winfo_manager():
                self.board_card.pack(fill="both", expand=True, padx=10, pady=(0, 4), before=self.cons_card)
        if mode == "fund":
            if self._market_snap is not None:
                self._rebuild_fund_list()
            if not self.board_fund_list:
                self.start_board_flow_refresh(force=False)
        else:
            if not self.boards_data or getattr(self, "_boards_loaded_type", None) != mode:
                self.boards_data = []
                self._render_board_table()
                self.start_board_flow_refresh(force=False)
            else:
                self._render_board_table()


    def _sort_board_by(self, key: str) -> None:
        if self.board_sort_col == key:
            self.board_sort_desc = not self.board_sort_desc
        else:
            self.board_sort_col = key
            self.board_sort_desc = key != "name"
        self._render_board_table()


    def _render_board_table(self) -> None:
        tree = self.board_tree
        prev = self._board_selected_code
        for iid in tree.get_children():
            tree.delete(iid)
        key_map = {
            "change_pct": "change_pct", "name": "name", "change_d5": "change_d5",
            "turnover_rate": "turnover_rate", "amount": "amount_yuan", "main_inflow": "main_inflow", "up_count": "up_count",
        }
        k = key_map.get(self.board_sort_col, self.board_sort_col)
        if self.board_sort_col == "price":
            k = "price"
        rows = _sort_dicts(self.boards_data, k, self.board_sort_desc)
        for b in rows:
            lead_txt = f"{b['lead_name']} {format_percent(b['lead_change_pct'])}" if b.get("lead_name") and b.get("lead_name") != "—" else "—"
            tag = _tag_for_pct(b.get("change_pct"))
            iid = b["code"]
            tree.insert("", "end", iid=iid, values=(
                b["name"], format_price(b["price"]), format_percent(b["change_pct"]),
                format_percent(b.get("change_d5")), format_percent(b.get("turnover_rate"), False),
                format_large_number(b.get("amount_yuan")), _fmt_inflow(b.get("main_inflow")),
                f"{b.get('up_count', 0)}/{b.get('total_count', 0)}", lead_txt,
            ), tags=(tag,))
        if prev and tree.exists(prev):
            tree.selection_set(prev)
            tree.focus(prev)


    def _on_board_select(self, _event=None) -> None:
        sel = self.board_tree.selection()
        if not sel:
            return
        bcode = sel[0]
        name = ""
        lead_secid = ""
        for b in self.boards_data:
            if b["code"] == bcode:
                name = b["name"]
                lead_secid = b.get("lead_secid") or ""
                break
        if bcode == self._board_selected_code and self.board_constituents and self._current_board_name == name:
            return
        self._board_selected_code = bcode
        self._current_board_name = name or bcode
        self.board_cons_title_var.set(f"成分股：{self._current_board_name}（加载中…）")
        self._load_board_constituents(bcode, self._current_board_name)


    def _load_board_constituents(self, board_code: str, board_name: str, force: bool = False) -> None:
        import stock_client
        self._board_cons_req_token += 1
        token = self._board_cons_req_token

        def worker():
            try:
                rows = stock_client.fetch_board_stocks(board_code, "Turnover", 200, 8, force=force)
                err = ""
            except Exception as exc:
                rows, err = [], str(exc)
            if self.closed:
                return
            try:
                self.after(0, lambda: self._finish_board_constituents(token, board_code, rows, err))
            except tk.TclError:
                pass
        threading.Thread(target=worker, daemon=True).start()


    def _finish_board_constituents(self, token: int, board_code: str, rows: list, err: str) -> None:
        if token != self._board_cons_req_token or board_code != self._board_selected_code:
            return
        self.board_constituents = rows
        self._cons_sort_and_render()


    def _cons_sort_and_render(self) -> None:
        rows = _sort_dicts(self.board_constituents, self.cons_sort_col, self.cons_sort_desc)
        tree = self.cons_tree
        prev = tree.selection()[0] if tree.selection() else ""
        for iid in tree.get_children():
            tree.delete(iid)
        self._cons_iid_map.clear()
        for idx, s in enumerate(rows):
            iid = f"c{idx}"
            self._cons_iid_map[iid] = s
            tree.insert("", "end", iid=iid, values=(
                s["name"], s["symbol"], format_price(s["price"]), format_percent(s["change_pct"]),
                format_percent(s.get("turnover_rate"), False), f"{s['volume_ratio']:.2f}" if s.get("volume_ratio") is not None else "—",
                format_large_number(s.get("amount_yuan")), _fmt_inflow(s.get("main_inflow")),
                f"{s['pe']:.1f}" if s.get("pe") else "—",
            ), tags=(_tag_for_pct(s.get("change_pct")),))
        if prev and tree.exists(prev):
            tree.selection_set(prev)
        self.board_cons_title_var.set(f"成分股：{self._current_board_name}（共 {len(rows)} 只，按成交额/所选列展示）")


    def _sort_cons_by(self, key: str) -> None:
        if self.cons_sort_col == key:
            self.cons_sort_desc = not self.cons_sort_desc
        else:
            self.cons_sort_col = key
            self.cons_sort_desc = True
        self._cons_sort_and_render()


    def _rebuild_fund_list(self) -> None:
        stocks = self._market_snap.get("stocks", []) if self._market_snap else []
        self.board_fund_list = _sort_dicts(stocks, self.fund_sort_col, self.fund_sort_desc)[:300]
        self._fund_sort_and_render()


    def _fund_sort_and_render(self) -> None:
        tree = self.fund_tree
        prev = tree.selection()[0] if tree.selection() else ""
        for iid in tree.get_children():
            tree.delete(iid)
        self._fund_iid_map.clear()
        for idx, s in enumerate(self.board_fund_list):
            iid = f"f{idx}"
            self._fund_iid_map[iid] = s
            tree.insert("", "end", iid=iid, values=(
                s["name"], s["symbol"], format_price(s["price"]), format_percent(s["change_pct"]),
                _fmt_inflow(s.get("main_inflow")), format_percent(s.get("turnover_rate"), False),
                format_large_number(s.get("amount_yuan")), f"{s['pe']:.1f}" if s.get("pe") else "—",
                format_large_number(s.get("market_cap")),
            ), tags=(_tag_for_pct(s.get("change_pct")),))
        if prev and tree.exists(prev):
            tree.selection_set(prev)


    def _sort_fund_by(self, key: str) -> None:
        if self.fund_sort_col == key:
            self.fund_sort_desc = not self.fund_sort_desc
        else:
            self.fund_sort_col = key
            self.fund_sort_desc = True
        if self._market_snap:
            self._rebuild_fund_list()


    def _on_cons_select(self, _event=None) -> None:
        sel = self.cons_tree.selection()
        if sel and sel[0] in self._cons_iid_map:
            self._show_external_stock(self._cons_iid_map[sel[0]])


    def _on_fund_select(self, _event=None) -> None:
        sel = self.fund_tree.selection()
        if sel and sel[0] in self._fund_iid_map:
            self._show_external_stock(self._fund_iid_map[sel[0]])


    def _add_selected_cons_stock(self) -> None:
        self._add_selected_tree_stocks(self.cons_tree, self._cons_by_iid)


    def _add_selected_tree_stocks(self, tree, mapping) -> None:
        secids = []
        for iid in tree.selection():
            d = mapping.get(iid)
            if d and d.get("secid"):
                secids.append(d["secid"])
        self._add_external_secids(secids)


    def _show_table_stock_menu(self, event, tree, mapping) -> None:
        row = tree.identify_row(event.y)
        if row:
            tree.selection_set(row)
            tree.focus(row)
        secid = ""
        if row and row in mapping:
            secid = mapping.get(row, {}).get("secid", "")
        menu = tk.Menu(self, tearoff=0, bg=UI_CARD, fg=UI_TEXT, activebackground=UI_PRIMARY_SOFT, activeforeground=UI_PRIMARY_DARK, font=(FONT_FAMILY, 9))
        menu.add_command(label="加入自选股", command=lambda: self._add_selected_tree_stocks(tree, mapping), state="normal" if tree.selection() else "disabled")
        menu.add_command(label="技术面深度诊断", command=lambda s=secid: self._open_diag_for_secid(s), state="normal" if secid else "disabled")
        menu.add_command(label="设置均线预警", command=lambda s=secid: self._prefill_ma_alert_for_secid(s), state="normal" if secid else "disabled")
        menu.add_command(label="设置价格预警", command=lambda: self._prefill_alert_for_secid(secid) if secid else None, state="normal" if secid else "disabled")
        menu.add_command(label="查看行情网页", command=self.open_current, state="normal" if self.current_stock else "disabled")
        menu.tk_popup(event.x_root, event.y_root)


    def _open_board_lead_stock(self) -> None:
        for b in self.boards_data:
            if b["code"] == self._board_selected_code and b.get("lead_secid"):
                self._show_external_stock_by_secid(b["lead_secid"], b.get("lead_name") or "")
                return
        self._toast("请先在上方选择一个板块")


    def _show_external_stock_by_secid(self, secid: str, fallback_name: str = "") -> None:
        if secid in self.stocks:
            self._show_external_stock({"secid": secid, "symbol": secid.split(".", 1)[1], "name": self.stocks[secid].name, "price": self.stocks[secid].price, "change": self.stocks[secid].change, "change_pct": self.stocks[secid].change_percent, "previous_close": self.stocks[secid].previous_close})
            return
        self._show_external_stock({"secid": secid, "symbol": secid.split(".", 1)[1], "name": fallback_name or secid, "price": None, "change": None, "change_pct": None, "previous_close": None})


    def _draw_breadth_bar(self) -> None:
        cv = self._board_breadth_canvas
        if not cv.winfo_exists():
            return
        cv.delete("all")
        w = max(cv.winfo_width(), 40)
        snap = self._market_snap
        if not snap or not snap.get("count"):
            cv.create_rectangle(0, 0, w, 10, fill=UI_BORDER, outline="")
            return
        total = snap["up"] + snap["down"] + snap["flat"] or 1
        up_w = w * snap["up"] / total
        down_w = w * snap["down"] / total
        cv.create_rectangle(0, 0, up_w, 10, fill=UI_UP, outline="")
        cv.create_rectangle(up_w, 0, up_w + (w - up_w - down_w), 10, fill="#3A4A60", outline="")
        cv.create_rectangle(w - down_w, 0, w, 10, fill=UI_DOWN, outline="")


    def _render_market_breadth(self) -> None:
        snap = self._market_snap
        if not snap:
            return
        self._board_kpi_labels["amount"].configure(text=format_large_number(snap["amount_yuan"]), fg=UI_TEXT)
        self._board_kpi_labels["updown"].configure(text=f"{snap['up']} / {snap['down']}", fg=UI_UP if snap["up"] >= snap["down"] else UI_DOWN)
        self._board_kpi_labels["limit"].configure(text=f"{snap['limit_up']} / {snap['limit_down']}", fg=UI_UP)
        self._board_kpi_labels["inflow"].configure(text=_fmt_inflow(snap["main_inflow_yuan"]), fg=UI_UP if snap["main_inflow_yuan"] >= 0 else UI_DOWN)
        self._board_kpi_labels["time"].configure(text=snap.get("updated", "—"), fg="#B7C5D8")
        self._draw_breadth_bar()


    def start_board_flow_refresh(self, force: bool = False) -> None:
        import stock_client
        mode = self._board_mode
        self._board_req_token += 1
        token = self._board_req_token
        self._board_auto_last = time.monotonic()
        self._board_loading = True
        self._fund_loading = (mode == "fund")
        self.board_run_btn.configure(state="disabled")
        self.board_status_var.set("正在更新板块与全市场资金数据…")

        def worker():
            boards = []
            snapshot = None
            err = ""
            try:
                if mode != "fund":
                    boards = stock_client.fetch_boards(mode, 8, force=force)
                snapshot = stock_client.fetch_market_snapshot(10, force=force)
            except Exception as exc:
                err = str(exc) or exc.__class__.__name__
            if self.closed:
                return
            try:
                self.after(0, lambda: self._finish_board_flow(token, mode, boards, snapshot, err))
            except tk.TclError:
                pass
        threading.Thread(target=worker, daemon=True).start()


    def _finish_board_flow(self, token: int, mode: str, boards: list, snapshot: dict | None, err: str) -> None:
        if token != self._board_req_token:
            return
        self._board_loading = False
        self._fund_loading = False
        if self.board_run_btn.winfo_exists():
            self.board_run_btn.configure(state="normal")
        if mode != self._board_mode:
            return
        if snapshot is not None:
            self._market_snap = snapshot
            self._render_market_breadth()
        updated = datetime.now().strftime("%H:%M:%S")
        if err and not boards and snapshot is None:
            self.board_status_var.set(f"数据更新失败：{err}（点击“刷新板块”重试）")
            return
        if mode == "fund":
            self._rebuild_fund_list()
            self.board_status_var.set(f"主力净流入榜已更新（共 {snapshot.get('count', 0) if snapshot else 0} 只 A 股参与排序，显示前 300） · {updated}")
        else:
            self.boards_data = boards
            self._boards_loaded_type = mode
            self._render_board_table()
            # 若之前已选板块仍存在，保持成分股同步；否则自动选中涨幅第一名
            if self._board_selected_code and self.board_tree.exists(self._board_selected_code):
                self.board_constituents = []
                self._on_board_select()
            elif boards:
                first_code = self.board_tree.get_children()[0] if self.board_tree.get_children() else ""
                if first_code:
                    self.board_tree.selection_set(first_code)
                    self.board_tree.focus(first_code)
                    self._on_board_select()
            self.board_status_var.set(f"共 {len(boards)} 个板块 · 更新于 {updated}（每 15 秒自动更新）")
            if snapshot is None and not err:
                pass


    def _board_auto_tick(self) -> None:
        if self.closed or self._board_mode is None:
            return
        try:
            visible = (
                self.notebook.index("current") == self.notebook.index(self.stock_tab)
                and self.stock_subnotebook.index("current") == 1
            )
        except (tk.TclError, IndexError):
            visible = False
        if not visible or not self.auto_var.get():
            return
        if time.monotonic() - self._board_auto_last < 15:
            return
        if self._board_loading or self._fund_loading:
            return
        self._board_auto_last = time.monotonic()
        self.start_board_flow_refresh(force=False)


    def _build_stock_screener_content(self, parent: tk.Frame) -> None:
        card = tk.Frame(parent, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        card.pack(fill="x", padx=10, pady=(8, 5))

        r1 = tk.Frame(card, bg=UI_SUBTLE, padx=10)
        r1.pack(fill="x", pady=(8, 3))
        tk.Label(r1, text="选股策略", font=(FONT_FAMILY, 9, "bold"), fg=UI_TEXT, bg=UI_SUBTLE).pack(side="left", padx=(0, 8))
        for key, label, _desc in SCREEN_STRATEGIES:
            chip = tk.Label(r1, text=label, font=(FONT_FAMILY, 9, "bold"), bg=UI_CARD, fg=UI_MUTED, padx=10, pady=5, cursor="hand2")
            chip.pack(side="left", padx=(0, 5))
            chip.bind("<Button-1>", lambda _e, k=key: self._select_screener_strategy(k))
            self.screener_strategy_chips[key] = chip

        r2 = tk.Frame(card, bg=UI_SUBTLE, padx=10)
        r2.pack(fill="x", pady=(4, 5))
        tk.Label(r2, text="股票池", font=(FONT_FAMILY, 9, "bold"), fg=UI_TEXT, bg=UI_SUBTLE).pack(side="left", padx=(0, 6))
        pool_names = [label for _k, label in SCREEN_POOLS]
        pool_box = ttk.Combobox(r2, values=pool_names, state="readonly", width=20, font=(FONT_FAMILY, 9))
        pool_box.set(SCREEN_POOLS[0][1])
        pool_box.pack(side="left")
        self.screener_pool_box = pool_box
        self._pool_label_to_key = {label: k for k, label in SCREEN_POOLS}
        pool_box.bind("<<ComboboxSelected>>", self._on_screener_pool_selected)

        self.screener_ex_st_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            r2, text="排除ST/退市", variable=self.screener_ex_st_var,
            font=(FONT_FAMILY, 9), fg="#C7D3E3", bg=UI_SUBTLE, selectcolor=UI_CARD,
            activebackground=UI_SUBTLE, activeforeground=UI_TEXT, bd=0, highlightthickness=0,
        ).pack(side="left", padx=(12, 0))

        self.screener_auto_var = tk.BooleanVar(value=False)
        self.screener_auto_interval_var = tk.StringVar(value="15分钟")
        self.screener_auto_strategy_var = tk.StringVar(value="突破MA610")
        self._screener_auto_strategies: list[str] = ["突破MA610"]
        self._patrol_last_strategies: list[str] = []
        self.screener_auto_scope_var = tk.StringVar(value="活跃股前250")
        self._screener_auto_running = False
        self._screener_auto_next_at = 0.0
        self._screener_auto_known_secids = None
        self._patrol_last_rows = []
        self._patrol_unseen_secids = set()
        self._patrol_last_time_str = ""
        self.screener_auto_status_var = tk.StringVar(value="巡检：未开启")
        self.screener_nav_item = self.nav_stock_items[2] if len(self.nav_stock_items) > 2 else None
        self._patrol_custom_codes = self._load_patrol_custom_codes()

        self.screener_run_btn = self._button(r2, "开始选股", self.start_pro_screen, kind="primary", small=True, icon="funnel", height=28)
        self.screener_run_btn.pack(side="right")

        rp = tk.Frame(card, bg=UI_SUBTLE, padx=10)
        rp.pack(fill="x", pady=(1, 2))
        tk.Checkbutton(
            rp, text="自动巡检", variable=self.screener_auto_var, command=self._on_screener_auto_toggle,
            font=(FONT_FAMILY, 9, "bold"), fg="#7CC4FF", bg=UI_SUBTLE, selectcolor=UI_CARD,
            activebackground=UI_SUBTLE, activeforeground="#7CC4FF", bd=0, highlightthickness=0,
        ).pack(side="left")
        tk.Label(rp, text="间隔", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_SUBTLE).pack(side="left", padx=(10, 4))
        self.screener_auto_interval_box = ttk.Combobox(
            rp, textvariable=self.screener_auto_interval_var, values=("5分钟", "15分钟", "30分钟"),
            state="readonly", width=6, font=(FONT_FAMILY, 9),
        )
        self.screener_auto_interval_box.pack(side="left", padx=(0, 8))
        self.screener_auto_interval_box.bind("<<ComboboxSelected>>", lambda _e: self._reset_screener_auto_timer())
        tk.Label(rp, text="策略", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_SUBTLE).pack(side="left", padx=(2, 4))
        self.screener_auto_strategy_box = None  # 原单选下拉框已升级为多策略勾选按钮
        self.screener_auto_strategy_btn = self._button(
            rp, self._patrol_strategy_btn_text(), self._open_patrol_strategy_picker,
            kind="secondary", small=True, height=26,
        )
        self.screener_auto_strategy_btn.pack(side="left", padx=(0, 8))
        tk.Label(rp, text="范围", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_SUBTLE).pack(side="left", padx=(2, 4))
        self.screener_auto_scope_box = ttk.Combobox(
            rp, textvariable=self.screener_auto_scope_var,
            values=("活跃股前250", "我的自选股", "自定义名单"),
            state="readonly", width=12, font=(FONT_FAMILY, 9),
        )
        self.screener_auto_scope_box.pack(side="left", padx=(0, 6))
        self.screener_auto_scope_box.bind("<<ComboboxSelected>>", self._on_screener_auto_scope_changed)
        self._button(rp, "编辑名单", self._open_patrol_pool_editor, kind="secondary", small=True, height=26).pack(side="left", padx=(2, 0))
        self.screener_custom_cnt_var = tk.StringVar(value=f"自定义已存 {len(self._patrol_custom_codes)} 只")
        tk.Label(rp, textvariable=self.screener_custom_cnt_var, font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_SUBTLE).pack(side="left", padx=(6, 0))

        r3 = tk.Frame(card, bg=UI_SUBTLE, padx=10)
        r3.pack(fill="x", pady=(0, 8))
        style = ttk.Style(self)
        style.configure("Screen.Horizontal.TProgressbar", troughcolor=UI_CARD, background=UI_PRIMARY, bordercolor=UI_CARD, lightcolor=UI_PRIMARY, darkcolor=UI_PRIMARY, thickness=8)
        pb = ttk.Progressbar(r3, style="Screen.Horizontal.TProgressbar", orient="horizontal", mode="determinate", length=150, maximum=100)
        pb.pack(side="left", pady=(0, 2))
        self.screener_progress = pb
        self.screener_status_var = tk.StringVar(value="选择策略后点击“开始选股”（首次进入本页自动运行一次）")
        tk.Label(r3, textvariable=self.screener_status_var, font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_SUBTLE, anchor="w").pack(side="left", padx=(10, 0))
        tk.Label(r3, textvariable=self.screener_auto_status_var, font=(FONT_FAMILY, 8, "bold"), fg="#7CC4FF", bg=UI_SUBTLE, anchor="e").pack(side="right", padx=(10, 2))

        self.screener_desc_var = tk.StringVar()
        desc_lbl = tk.Label(card, textvariable=self.screener_desc_var, font=(FONT_FAMILY, 8), fg="#7CC4FF", bg=UI_SUBTLE, anchor="w", justify="left", padx=10, pady=0)
        desc_lbl.pack(fill="x", pady=(0, 7))

        res_head = tk.Frame(parent, bg=UI_BG, padx=12)
        res_head.pack(fill="x", pady=(2, 5))
        self.screener_count_var = tk.StringVar(value="选股结果（单击看右侧K线，双击加入自选）")
        tk.Label(res_head, textvariable=self.screener_count_var, font=(FONT_FAMILY, 9, "bold"), fg=UI_TEXT, bg=UI_BG, anchor="w").pack(side="left")
        self._button(res_head, "清空结果", self._clear_screener_results, kind="ghost", small=True, height=26).pack(side="right")
        self._button(res_head, "添加选中自选", self._add_selected_screener_stocks, kind="primary", small=True, height=26).pack(side="right", padx=(0, 6))
        self._button(res_head, "查看新票", self._display_patrol_in_table, kind="secondary", small=True, height=26).pack(side="right", padx=(0, 6))
        self._button(res_head, "立即巡检", lambda: self._run_screener_patrol(manual=True), kind="secondary", small=True, height=26).pack(side="right", padx=(0, 6))

        cols = ["symbol", "name", "price", "change_pct", "metric", "main_inflow", "reason"]
        heads = ["代码", "名称", "最新价", "涨跌幅", "关键数值", "主力净流入", "入选理由"]
        ws_ = [68, 96, 74, 78, 136, 98, 192]
        self.screener_tree = self._pro_tree(parent, cols, heads, ws_, selectmode="extended")
        self.screener_tree.bind("<<TreeviewSelect>>", self._on_screener_select)
        self.screener_tree.bind("<Double-1>", self._on_screener_double)
        self.screener_tree.bind("<Button-3>", self._show_screener_menu)
        self._screener_iid_map: dict[str, dict] = {}
        self._select_screener_strategy(self.screener_strategy_key)


    def _build_pro_screener_tab(self, parent: tk.Frame) -> None:
        self.pro_screener_mode = "etf"
        self._desktop_etf_strategy = "etf_score_top"
        self._desktop_etf_btype = "hy"
        self._desktop_etf_bsort = "score"
        self._etf_boards: list[dict] = []
        self._etf_checked_map: dict[str, dict] = {}
        self._etf_boards_initialized = False
        self._etf_board_loading = False
        self._etf_board_auto_ran = False
        self._etf_screen_running = False
        self._etf_screen_rows: list[dict] = []
        self._etf_screen_iid_map: dict[str, dict] = {}
        self._etf_child_map: dict[str, dict] = {}
        self._etf_board_iid_map: dict[str, dict] = {}

        mode_bar = tk.Frame(parent, bg=UI_BG, padx=10)
        mode_bar.pack(fill="x", pady=(8, 0))
        self.screener_mode_chips = {}
        for mkey, mlabel in (("etf", "ETF板块优选"), ("stock", "个股选股")):
            lbl = tk.Label(mode_bar, text=f"  {mlabel}  ", font=(FONT_FAMILY, 10, "bold"), bg=UI_CARD, fg=UI_MUTED, padx=12, pady=5, cursor="hand2")
            lbl.pack(side="left", padx=(0, 6))
            lbl.bind("<Button-1>", lambda _e, m=mkey: self._set_pro_screener_mode(m))
            self.screener_mode_chips[mkey] = lbl
        tk.Label(
            mode_bar, text="ETF模式与手机版同步：强势板块直接挂对应ETF，精选结果附买入参考区/止损/止盈",
            font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_BG, anchor="e",
        ).pack(side="right")

        stock_body = tk.Frame(parent, bg=UI_BG)
        self._pro_screener_stock_body = stock_body
        self._build_stock_screener_content(stock_body)

        etf_body = tk.Frame(parent, bg=UI_BG)
        self._pro_screener_etf_body = etf_body
        etf_body.pack(fill="both", expand=True)
        stock_body.pack_forget()

        # 顶部策略与控制卡片
        top_card = tk.Frame(etf_body, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        top_card.pack(fill="x", padx=10, pady=(8, 4))

        sr = tk.Frame(top_card, bg=UI_SUBTLE, padx=10)
        sr.pack(fill="x", pady=(7, 2))
        tk.Label(sr, text="ETF策略", font=(FONT_FAMILY, 9, "bold"), fg=UI_TEXT, bg=UI_SUBTLE).pack(side="left", padx=(0, 6))
        self._desktop_etf_chips = {}
        for key, label, _d in ETF_SCREEN_STRATEGIES:
            chip = tk.Label(sr, text=label, font=(FONT_FAMILY, 8, "bold"), bg=UI_CARD, fg=UI_MUTED, padx=8, pady=4, cursor="hand2")
            chip.pack(side="left", padx=(0, 4))
            chip.bind("<Button-1>", lambda _e, k=key: self._select_desktop_etf_strategy(k))
            self._desktop_etf_chips[key] = chip

        br = tk.Frame(top_card, bg=UI_SUBTLE, padx=10)
        br.pack(fill="x", pady=(2, 3))
        tk.Label(br, text="板块范围", font=(FONT_FAMILY, 9, "bold"), fg=UI_TEXT, bg=UI_SUBTLE).pack(side="left", padx=(0, 6))
        self._desktop_etf_bt_chips = {}
        for bkey, blabel in (("hy", "一级行业"), ("hy2", "二级行业"), ("gn", "概念板块")):
            lbl = tk.Label(br, text=f"  {blabel}  ", font=(FONT_FAMILY, 8, "bold"), bg=UI_CARD, fg=UI_MUTED, padx=7, pady=4, cursor="hand2")
            lbl.pack(side="left", padx=(0, 4))
            lbl.bind("<Button-1>", lambda _e, k=bkey: self._select_desktop_etf_btype(k))
            self._desktop_etf_bt_chips[bkey] = lbl

        tk.Label(br, text="排序", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_SUBTLE).pack(side="left", padx=(10, 4))
        self._etf_bsort_map = {"综合强度": "score", "今日涨幅": "pct", "5日涨幅": "d5", "主力净流入": "inflow", "5日主力净流入": "in5"}
        self._etf_bsort_box = ttk.Combobox(br, values=list(self._etf_bsort_map.keys()), state="readonly", width=11, font=(FONT_FAMILY, 9))
        self._etf_bsort_box.set("综合强度")
        self._etf_bsort_box.pack(side="left")
        self._etf_bsort_box.bind("<<ComboboxSelected>>", self._on_desktop_etf_sort_changed)

        self.etf_screen_run_btn = self._button(br, "精选选中板块ETF", lambda: self.start_desktop_etf_screen(False), kind="primary", small=True, height=28)
        self.etf_screen_run_btn.pack(side="right")
        self._button(br, "全市场热门ETF", lambda: self.start_desktop_etf_screen(True), kind="secondary", small=True, height=28).pack(side="right", padx=(0, 6))
        self._button(br, "刷新强势板块", lambda: self._ensure_etf_boards_loaded(force=True), kind="ghost", small=True, height=28).pack(side="right", padx=(0, 6))

        pr = tk.Frame(top_card, bg=UI_SUBTLE, padx=10)
        pr.pack(fill="x", pady=(1, 2))
        self.etf_screen_progress = ttk.Progressbar(pr, orient="horizontal", mode="determinate", length=150, maximum=100)
        self.etf_screen_progress.pack(side="left", pady=(0, 2))
        self.etf_screen_status_var = tk.StringVar(value="正在准备强势板块与对应ETF…")
        tk.Label(pr, textvariable=self.etf_screen_status_var, font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_SUBTLE, anchor="w").pack(side="left", padx=(10, 0))

        self.etf_strategy_desc_var = tk.StringVar()
        tk.Label(top_card, textvariable=self.etf_strategy_desc_var, font=(FONT_FAMILY, 8), fg="#7CC4FF", bg=UI_SUBTLE, anchor="w", padx=10).pack(fill="x", pady=(0, 6))
        self._select_desktop_etf_strategy("etf_score_top")

        # 下方左右分栏：左强势板块+对应ETF，右精选结果
        body_grid = tk.Frame(etf_body, bg=UI_BG)
        body_grid.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        body_grid.rowconfigure(0, weight=1)
        body_grid.columnconfigure(0, weight=0, minsize=370)
        body_grid.columnconfigure(1, weight=1)

        left_col = tk.Frame(body_grid, bg=UI_BG, width=380)
        left_col.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        left_col.rowconfigure(1, weight=3)
        left_col.rowconfigure(4, weight=2)
        left_col.columnconfigure(0, weight=1)

        lbar = tk.Frame(left_col, bg=UI_BG)
        lbar.grid(row=0, column=0, sticky="ew", pady=(0, 3))
        self.etf_board_count_var = tk.StringVar(value="强势板块榜（勾选后精选）")
        tk.Label(lbar, textvariable=self.etf_board_count_var, font=(FONT_FAMILY, 9, "bold"), fg=UI_TEXT, bg=UI_BG).pack(side="left")
        self._button(lbar, "选前3强", self._reset_desktop_top3_boards, kind="ghost", small=True, height=24).pack(side="right")
        self._button(lbar, "勾选/取消当前", self._toggle_selected_etf_boards, kind="secondary", small=True, height=24).pack(side="right", padx=(0, 4))

        bcols = ["chk", "name", "strength_score", "change_pct", "inflow", "etf_names"]
        bheads = ["选", "板块", "强度", "今日", "主力净流入", "对应主要ETF"]
        bws = [26, 70, 42, 60, 74, 170]
        bt_holder = tk.Frame(left_col, bg=UI_BG)
        bt_holder.grid(row=1, column=0, sticky="nsew")
        self.etf_board_tree = self._pro_tree(bt_holder, bcols, bheads, bws, selectmode="extended")
        self.etf_board_tree.bind("<<TreeviewSelect>>", self._on_etf_board_select)
        self.etf_board_tree.bind("<ButtonRelease-1>", self._on_etf_board_click)
        self.etf_board_tree.bind("<Double-1>", self._on_etf_board_double)
        self.etf_board_tree.bind("<Button-3>", self._show_etf_board_menu)

        tk.Label(left_col, text="当前板块对应ETF（单击看K线 · 双击加自选）", font=(FONT_FAMILY, 8, "bold"), fg="#7CC4FF", bg=UI_BG, anchor="w").grid(row=2, column=0, sticky="w", pady=(5, 2))
        self.etf_child_title_var = tk.StringVar(value="")
        tk.Label(left_col, textvariable=self.etf_child_title_var, font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_BG, anchor="e").grid(row=2, column=0, sticky="e", padx=(0, 2))
        ccols = ["name", "price", "change_pct"]
        cheads = ["对应ETF名称", "最新价", "涨跌幅"]
        cws = [160, 76, 82]
        ct_holder = tk.Frame(left_col, bg=UI_BG)
        ct_holder.grid(row=4, column=0, sticky="nsew")
        self.etf_child_tree = self._pro_tree(ct_holder, ccols, cheads, cws, selectmode="browse")
        self.etf_child_tree.bind("<<TreeviewSelect>>", self._on_etf_child_select)
        self.etf_child_tree.bind("<Double-1>", self._on_etf_child_double)

        right_col = tk.Frame(body_grid, bg=UI_BG)
        right_col.grid(row=0, column=1, sticky="nsew")
        right_col.rowconfigure(1, weight=1)
        right_col.columnconfigure(0, weight=1)

        rbar = tk.Frame(right_col, bg=UI_BG)
        rbar.grid(row=0, column=0, sticky="ew", pady=(0, 3))
        self.etf_screen_count_var = tk.StringVar(value="板块ETF精选结果（单击看右侧K线 · 双击加自选）")
        tk.Label(rbar, textvariable=self.etf_screen_count_var, font=(FONT_FAMILY, 9, "bold"), fg=UI_TEXT, bg=UI_BG).pack(side="left")
        self._button(rbar, "技术面深度诊断", self._diag_selected_etf_result, kind="secondary", small=True, height=25).pack(side="right")
        self._button(rbar, "加入自选", self._add_selected_etf_results, kind="primary", small=True, height=25).pack(side="right", padx=(0, 6))

        ecols = ["symbol", "name", "price", "change_pct", "tech_score", "action_label", "buy_text", "stop_text", "tp_text"]
        eheads = ["代码", "ETF名称", "最新价", "涨跌幅", "评分", "操作提示", "买入参考区", "止损点", "止盈T1/T2"]
        ews = [56, 108, 60, 70, 48, 82, 100, 68, 106]
        rt_holder = tk.Frame(right_col, bg=UI_BG)
        rt_holder.grid(row=1, column=0, sticky="nsew")
        self.etf_screen_tree = self._pro_tree(rt_holder, ecols, eheads, ews, selectmode="extended")
        self.etf_screen_tree.bind("<<TreeviewSelect>>", self._on_etf_screen_select)
        self.etf_screen_tree.bind("<Double-1>", self._on_etf_screen_double)
        self.etf_screen_tree.bind("<Button-3>", self._show_etf_screen_menu)

        self.etf_reason_var = tk.StringVar(value="提示：双击左侧任意板块可单独精选该板块ETF；右键结果可看技术面深度诊断或设置预警。")
        tk.Label(right_col, textvariable=self.etf_reason_var, font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_BG, anchor="w", justify="left", wraplength=640).grid(row=2, column=0, sticky="ew", pady=(4, 0))

        self._set_pro_screener_mode("etf")

    # ---------- 桌面 ETF 板块优选交互与后台任务（网络在子线程，界面更新在主线程） ----------
    def _set_pro_screener_mode(self, mode: str) -> None:
        self.pro_screener_mode = mode if mode in ("etf", "stock") else "etf"
        for k, chip in self.screener_mode_chips.items():
            on = k == self.pro_screener_mode
            chip.configure(bg=UI_PRIMARY if on else UI_CARD, fg="#FFFFFF" if on else UI_MUTED)
        if self.pro_screener_mode == "etf":
            self._pro_screener_stock_body.pack_forget()
            self._pro_screener_etf_body.pack(fill="both", expand=True)
            self._ensure_etf_boards_loaded(force=False)
        else:
            self._pro_screener_etf_body.pack_forget()
            self._pro_screener_stock_body.pack(fill="both", expand=True)

    def _select_desktop_etf_strategy(self, key: str) -> None:
        self._desktop_etf_strategy = key
        for k, chip in getattr(self, "_desktop_etf_chips", {}).items():
            chip.configure(bg=UI_PRIMARY if k == key else UI_CARD, fg="#FFFFFF" if k == key else UI_MUTED)
        desc = next((d for k, _l, d in ETF_SCREEN_STRATEGIES if k == key), "")
        self.etf_strategy_desc_var.set("策略说明：" + desc)

    def _select_desktop_etf_btype(self, btype: str) -> None:
        if self._desktop_etf_btype == btype:
            return
        self._desktop_etf_btype = btype
        for k, chip in self._desktop_etf_bt_chips.items():
            on = k == btype
            chip.configure(bg=UI_PRIMARY if on else UI_CARD, fg="#FFFFFF" if on else UI_MUTED)
        self._etf_checked_map = {}
        self._etf_boards = []
        self._etf_boards_initialized = False
        self._etf_board_auto_ran = False
        self._ensure_etf_boards_loaded(force=True)

    def _on_desktop_etf_sort_changed(self, _event=None) -> None:
        self._desktop_etf_bsort = self._etf_bsort_map.get(self._etf_bsort_box.get(), "score")
        self._ensure_etf_boards_loaded(force=True)

    def _ensure_etf_boards_loaded(self, force: bool = False) -> None:
        if self.closed or getattr(self, "_etf_board_loading", False):
            return
        if self._etf_boards and not force:
            self._refresh_etf_board_tree()
            if not self._etf_board_auto_ran:
                self._etf_board_auto_ran = True
                self.start_desktop_etf_screen(False)
            return
        self._etf_board_loading = True
        self.etf_screen_status_var.set("正在获取强势板块及各板块对应的主要场内ETF…")
        btype, bsort = self._desktop_etf_btype, self._desktop_etf_bsort
        wl_snapshot = set(self.watchlist or [])

        def worker():
            try:
                import stock_client
                boards = stock_client.fetch_boards(btype, timeout=8, force=force) or []
                if btype == "gn":
                    boards = [b for b in boards if not any(w in str(b.get("name", "")) for w in NON_THEME_BOARD_WORDS)]
                boards = [b for b in boards if (b.get("total_count") or 0) > 0 and b.get("change_pct") is not None]
                scored = compute_strength_boards(boards)
                sort_map = {
                    "score": lambda b: b.get("strength_score") or 0,
                    "pct": lambda b: b.get("change_pct") if b.get("change_pct") is not None else -999,
                    "d5": lambda b: b.get("change_d5") if b.get("change_d5") is not None else -999,
                    "inflow": lambda b: b.get("main_inflow") if b.get("main_inflow") is not None else -9e18,
                    "in5": lambda b: b.get("main_inflow_d5") if b.get("main_inflow_d5") is not None else -9e18,
                }
                scored.sort(key=sort_map.get(bsort, sort_map["score"]), reverse=True)
                previews = fetch_board_etf_previews(scored, wl_snapshot, top_n=30, per_board=4)
                top = []
                for b in scored[:40]:
                    row = dict(b)
                    row["etfs"] = previews.get(b.get("code"), [])
                    top.append(row)
                err = "" if top else "未获取到板块行情，请点击「刷新强势板块」重试"
            except Exception as exc:
                top, err = [], f"强势板块加载失败：{exc}"
            if self.closed:
                return
            try:
                self.after(0, lambda: self._finish_etf_boards(top, err))
            except tk.TclError:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def _finish_etf_boards(self, boards: list, error: str) -> None:
        self._etf_board_loading = False
        self._etf_boards = boards or []
        if not self._etf_boards_initialized and self._etf_boards:
            for b in self._etf_boards[:3]:
                self._etf_checked_map[b["code"]] = b
            self._etf_boards_initialized = True
        else:
            for code in list(self._etf_checked_map.keys()):
                for b in self._etf_boards:
                    if b["code"] == code:
                        self._etf_checked_map[code] = b
        self._refresh_etf_board_tree()
        if error and not self._etf_boards:
            self.etf_screen_status_var.set(error)
            return
        now_txt = datetime.now().strftime("%H:%M:%S")
        self.etf_screen_status_var.set(f"强势板块已更新 {now_txt} · 已勾选 {len(self._etf_checked_map)} 个板块（双击板块单独精选）")
        if not self._etf_board_auto_ran and self._etf_boards and self.pro_screener_mode == "etf":
            self._etf_board_auto_ran = True
            self.start_desktop_etf_screen(False)

    def _refresh_etf_board_tree(self) -> None:
        tree = getattr(self, "etf_board_tree", None)
        if tree is None or not tree.winfo_exists():
            return
        prev_sel = tree.selection()
        for iid in tree.get_children():
            tree.delete(iid)
        self._etf_board_iid_map = {}
        for i, b in enumerate(self._etf_boards):
            code = str(b.get("code") or f"b{i}")
            checked = code in self._etf_checked_map
            etfs = b.get("etfs") or []
            etf_txt = " / ".join(f"{e['name']}{e.get('pct_text') or ''}" for e in etfs[:3]) if etfs else "—"
            iid = f"b_{code}"
            self._etf_board_iid_map[iid] = b
            tree.insert("", "end", iid=iid, values=(
                "✔" if checked else "",
                b.get("name", ""),
                b.get("strength_score", 0),
                format_percent(b.get("change_pct")),
                _fmt_inflow(b.get("main_inflow")),
                etf_txt,
            ), tags=(_tag_for_pct(b.get("change_pct")),))
        # 默认选中第一行仅用于展示下方对应ETF，不清除已勾选板块
        target = prev_sel[0] if prev_sel and prev_sel[0] in self._etf_board_iid_map else (tree.get_children()[0] if tree.get_children() else None)
        if target:
            tree.selection_set(target)
            tree.focus(target)
        self._render_selected_board_child()
        cnt = len(self._etf_checked_map)
        self.etf_board_count_var.set(f"强势板块榜（已勾选 {cnt} 个）")

    def _render_selected_board_child(self) -> None:
        sel = self.etf_board_tree.selection()
        board = self._etf_board_iid_map.get(sel[0]) if sel else None
        for iid in self.etf_child_tree.get_children():
            self.etf_child_tree.delete(iid)
        self._etf_child_map = {}
        if not board:
            self.etf_child_title_var.set("")
            return
        self.etf_child_title_var.set(str(board.get("name", "")))
        for idx, e in enumerate(board.get("etfs") or []):
            iid = f"c_{e['secid']}_{idx}"
            self._etf_child_map[iid] = e
            nm = e["name"] + (" ✓" if e["secid"] in self.watchlist else "")
            self.etf_child_tree.insert("", "end", iid=iid, values=(nm, e.get("price_text", "--"), e.get("pct_text", "--")), tags=(_tag_for_pct(e.get("pct")),))

    def _on_etf_board_select(self, _event=None) -> None:
        self._render_selected_board_child()

    def _on_etf_board_click(self, event) -> None:
        if event.widget.identify_column(event.x) == "#1":
            iid = event.widget.identify_row(event.y)
            b = self._etf_board_iid_map.get(iid)
            if b:
                code = b["code"]
                if code in self._etf_checked_map:
                    del self._etf_checked_map[code]
                else:
                    self._etf_checked_map[code] = b
                vals = list(event.widget.item(iid, "values"))
                vals[0] = "✔" if code in self._etf_checked_map else ""
                event.widget.item(iid, values=vals)
                self.etf_board_count_var.set(f"强势板块榜（已勾选 {len(self._etf_checked_map)} 个）")

    def _toggle_selected_etf_boards(self) -> None:
        for iid in self.etf_board_tree.selection():
            b = self._etf_board_iid_map.get(iid)
            if not b:
                continue
            code = b["code"]
            if code in self._etf_checked_map:
                del self._etf_checked_map[code]
            else:
                self._etf_checked_map[code] = b
        self._refresh_etf_board_tree()

    def _reset_desktop_top3_boards(self) -> None:
        self._etf_checked_map = {b["code"]: b for b in self._etf_boards[:3]}
        self._refresh_etf_board_tree()

    def _on_etf_board_double(self, event) -> None:
        iid = self.etf_board_tree.identify_row(event.y)
        b = self._etf_board_iid_map.get(iid)
        if b:
            self.start_desktop_etf_screen(False, only_board=b)

    def _show_etf_board_menu(self, event) -> None:
        iid = self.etf_board_tree.identify_row(event.y)
        if iid:
            self.etf_board_tree.selection_set(iid)
        b = self._etf_board_iid_map.get(iid)
        menu = tk.Menu(self, tearoff=0, bg=UI_CARD, fg=UI_TEXT, activebackground=UI_PRIMARY_SOFT, activeforeground=UI_PRIMARY_DARK, font=(FONT_FAMILY, 9))
        if b:
            menu.add_command(label=f"精选「{b['name']}」对应ETF", command=lambda bb=b: self.start_desktop_etf_screen(False, only_board=bb))
            menu.add_command(label="勾选 / 取消勾选", command=lambda: (self.etf_board_tree.selection_add(iid), self._toggle_selected_etf_boards()))
            menu.add_command(label="精选全部已勾选板块", command=lambda: self.start_desktop_etf_screen(False))
        menu.tk_popup(event.x_root, event.y_root)

    def _on_etf_child_select(self, _event=None) -> None:
        sel = self.etf_child_tree.selection()
        if not sel:
            return
        e = self._etf_child_map.get(sel[0])
        if e:
            self._show_external_stock(e)

    def _on_etf_child_double(self, _event=None) -> None:
        sel = self.etf_child_tree.selection()
        e = self._etf_child_map.get(sel[0]) if sel else None
        if e:
            self._add_external_secids([e["secid"]], label=e["name"])
            self._render_selected_board_child()
            self._refresh_etf_screen_rows_keep()

    def start_desktop_etf_screen(self, all_hot: bool = False, only_board: dict | None = None) -> None:
        if self._etf_screen_running or self.closed:
            self._toast("当前已有ETF筛选任务正在运行，请稍候")
            return
        if only_board is not None:
            boards_sel = [only_board]
        else:
            boards_sel = [b for b in self._etf_checked_map.values()]
        strategy = self._desktop_etf_strategy
        s_label = next((l for k, l, _d in ETF_SCREEN_STRATEGIES if k == strategy), strategy)
        if not all_hot and not boards_sel:
            self._toast("请先勾选左侧至少1个板块（或双击板块行直接精选）")
            return
        label = "全市场热门ETF" if (all_hot or not boards_sel) else (" + ".join(b["name"] for b in boards_sel[:3]) + (" 等" if len(boards_sel) > 3 else ""))
        self._etf_screen_running = True
        self.etf_screen_run_btn.configure(state="disabled", text="扫描中…")
        self.etf_screen_progress.configure(value=0)
        self.etf_screen_status_var.set(f"正在匹配「{label}」的场内ETF并计算技术面…")

        def progress_cb(done, total):
            if self.closed:
                return
            try:
                pct = int(done * 100 / max(1, total))
                self.after(0, lambda p=pct, d=done, t=total: self._on_desktop_etf_progress(p, d, t))
            except tk.TclError:
                pass

        def worker():
            matched, total, err = [], 0, ""
            try:
                matched, total, err = run_mobile_etf_screen_task(
                    boards_sel, strategy, bool(all_hot or not boards_sel), progress_cb=progress_cb, should_stop=lambda: self.closed
                )
            except Exception as exc:
                err = f"ETF筛选失败：{exc}"
            if self.closed:
                return
            try:
                self.after(0, lambda: self._finish_desktop_etf_screen(matched, total, err, label))
            except tk.TclError:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def _on_desktop_etf_progress(self, pct: int, done: int, total: int) -> None:
        if not self.etf_screen_progress.winfo_exists():
            return
        self.etf_screen_progress.configure(value=max(4 if total else 0, pct))
        if total:
            self.etf_screen_status_var.set(f"正在计算ETF技术面与买卖点：{done} / {total}")

    def _finish_desktop_etf_screen(self, matched: list, total_scanned: int, error: str, label: str) -> None:
        self._etf_screen_running = False
        if not self.etf_screen_tree.winfo_exists():
            return
        self.etf_screen_run_btn.configure(state="normal", text="精选选中板块ETF")
        self.etf_screen_progress.configure(value=0 if error else 100)
        self._etf_screen_rows = matched or []
        self._fill_etf_screen_tree()
        now_txt = datetime.now().strftime("%H:%M:%S")
        if error:
            self.etf_screen_status_var.set(f"{error}（{now_txt}）")
            self.etf_screen_count_var.set(f"{label} · 未产生结果")
        else:
            self.etf_screen_status_var.set(f"精选完成：扫描 {total_scanned} 只候选ETF，入选 {len(self._etf_screen_rows)} 只 · {now_txt}")
            self.etf_screen_count_var.set(f"{label} · 共 {len(self._etf_screen_rows)} 只入选（单击看右侧K线 · 双击加自选）")
            if self.etf_screen_tree.get_children():
                try:
                    etf_tab_active = (
                        self.notebook.index("current") == self.notebook.index(self.stock_tab)
                        and self.stock_subnotebook.index("current") == 2
                        and getattr(self, "pro_screener_mode", "stock") == "etf"
                    )
                except (tk.TclError, IndexError):
                    etf_tab_active = False
                if etf_tab_active:
                    first = self.etf_screen_tree.get_children()[0]
                    self.etf_screen_tree.selection_set(first)
                    self.etf_screen_tree.focus(first)
                    self._on_etf_screen_select()

    def _fill_etf_screen_tree(self) -> None:
        for iid in self.etf_screen_tree.get_children():
            self.etf_screen_tree.delete(iid)
        self._etf_screen_iid_map = {}
        wl = set(self.watchlist or [])
        for idx, row in enumerate(self._etf_screen_rows):
            it = row["item"]
            iid = f"es{idx}"
            self._etf_screen_iid_map[iid] = row
            nm = it["name"] + (" ✓" if it["secid"] in wl else "")
            self.etf_screen_tree.insert("", "end", iid=iid, values=(
                it["symbol"], nm, format_price(it.get("price")), format_percent(it.get("change_pct")),
                it.get("tech_score") if it.get("tech_score") is not None else "--",
                it.get("action_label") or "--", it.get("buy_text") or "--", it.get("stop_text") or "--", it.get("tp_text") or "--",
            ), tags=(_tag_for_pct(it.get("change_pct")),))

    def _refresh_etf_screen_rows_keep(self) -> None:
        if getattr(self, "_etf_screen_iid_map", None) or self._etf_screen_rows:
            self._fill_etf_screen_tree()
        # 同步板块预览里的 in_watchlist 显示
        for b in self._etf_boards:
            for e in b.get("etfs") or []:
                e["in_watchlist"] = e["secid"] in self.watchlist

    def _on_etf_screen_select(self, _event=None) -> None:
        sel = self.etf_screen_tree.selection()
        if not sel:
            return
        row = self._etf_screen_iid_map.get(sel[0])
        if not row:
            return
        it = row["item"]
        tags = it.get("board_tags") or ""
        self.etf_reason_var.set(f"【{it['name']}】来自板块：{tags or '--'}  |  入选理由：{row.get('reason') or '--'}")
        self._show_external_stock(it)

    def _on_etf_screen_double(self, event) -> None:
        iid = self.etf_screen_tree.identify_row(event.y)
        row = self._etf_screen_iid_map.get(iid)
        if row:
            secid = row["item"]["secid"]
            self._add_external_secids([secid], label=row["item"]["name"])
            self._fill_etf_screen_tree()

    def _add_selected_etf_results(self) -> None:
        secids = [self._etf_screen_iid_map[iid]["item"]["secid"] for iid in self.etf_screen_tree.selection() if iid in self._etf_screen_iid_map]
        if not secids:
            # 若未选中结果但下方对应ETF有选中项，优先加那个
            csel = self.etf_child_tree.selection()
            e = self._etf_child_map.get(csel[0]) if csel else None
            if e:
                secids = [e["secid"]]
        self._add_external_secids(secids, label="板块ETF")
        self._fill_etf_screen_tree()
        self._render_selected_board_child()

    def _diag_selected_etf_result(self) -> None:
        sel = self.etf_screen_tree.selection()
        row = self._etf_screen_iid_map.get(sel[0]) if sel else None
        if row:
            self._open_diag_for_secid(row["item"]["secid"])
            return
        csel = self.etf_child_tree.selection()
        e = self._etf_child_map.get(csel[0]) if csel else None
        if e:
            self._open_diag_for_secid(e["secid"])
        else:
            self._toast("请先单击选中一只ETF")

    def _show_etf_screen_menu(self, event) -> None:
        iid = self.etf_screen_tree.identify_row(event.y)
        if iid:
            self.etf_screen_tree.selection_set(iid)
        row = self._etf_screen_iid_map.get(iid) or {}
        secid = row.get("item", {}).get("secid", "")
        menu = tk.Menu(self, tearoff=0, bg=UI_CARD, fg=UI_TEXT, activebackground=UI_PRIMARY_SOFT, activeforeground=UI_PRIMARY_DARK, font=(FONT_FAMILY, 9))
        menu.add_command(label="加入自选股（双击）", command=self._add_selected_etf_results)
        menu.add_command(label="技术面深度诊断", command=lambda: self._open_diag_for_secid(secid), state="normal" if secid else "disabled")
        menu.add_command(label="设置价格预警", command=lambda: self._prefill_alert_for_secid(secid) if secid else None, state="normal" if secid else "disabled")
        menu.add_command(label="设置均线预警", command=lambda: self._prefill_ma_alert_for_secid(secid) if secid else None, state="normal" if secid else "disabled")
        menu.tk_popup(event.x_root, event.y_root)


    _PATROL_STRATEGY_MAP = {
        "突破MA610": "ma610_break", "五线多头": "five_ma_bull", "放量突破": "vol_break",
        "跌破MA21": "break_ma21", "均线死叉(5,21)": "ma_dead_cross",
    }

    def _screener_auto_interval_sec(self) -> int:
        txt = self.screener_auto_interval_var.get() if hasattr(self, "screener_auto_interval_var") else "15分钟"
        try:
            return max(1, int(str(txt).replace("分钟", "").strip())) * 60
        except ValueError:
            return 900

    def _reset_screener_auto_timer(self) -> None:
        self._screener_auto_next_at = time.monotonic() + self._screener_auto_interval_sec()
        if getattr(self, "screener_auto_var", None) and self.screener_auto_var.get() and not self._screener_auto_running:
            mins = self.screener_auto_interval_sec() // 60
            self.screener_auto_status_var.set(f"巡检：已开启 · 每{mins}分钟（下次 {time.strftime('%H:%M', time.localtime(time.time() + self._screener_auto_interval_sec()))}）")

    def _on_screener_auto_toggle(self) -> None:
        if self.screener_auto_var.get():
            self._screener_auto_next_at = time.monotonic()  # 开启后立即后台巡检一轮建立基线
            self._screener_auto_tick()
        else:
            self._screener_auto_next_at = 0.0
            self.screener_auto_status_var.set("巡检：已暂停（手动「立即巡检」仍可用）")

    def _patrol_selected_strategy_labels(self) -> list[str]:
        chosen = [l for l in self._PATROL_STRATEGY_MAP if l in getattr(self, "_screener_auto_strategies", [])]
        return chosen or ["突破MA610"]

    def _patrol_strategy_btn_text(self) -> str:
        labels = self._patrol_selected_strategy_labels()
        if len(labels) == 1:
            return f"{labels[0]} ▾"
        return f"{len(labels)}项策略 ▾"

    def _patrol_strategy_summary(self) -> str:
        labels = self._patrol_selected_strategy_labels()
        return labels[0] if len(labels) == 1 else f"{labels[0]}等{len(labels)}项"

    def _open_patrol_strategy_picker(self) -> None:
        # 仅在用户主动点击策略按钮时弹出，后台巡检绝不自动打开
        if getattr(self, "_patrol_picker_win", None) is not None:
            try:
                if self._patrol_picker_win.winfo_exists():
                    return
            except tk.TclError:
                pass
        win = tk.Toplevel(self)
        self._patrol_picker_win = win
        win.title("选择巡检策略（可多选）")
        win.configure(bg=UI_BG)
        win.geometry("450x430")
        win.resizable(False, False)
        win.transient(self)
        try:
            win.grab_set()
        except tk.TclError:
            pass

        tk.Label(win, text="巡检策略（可多选，至少保留 1 项）", font=(FONT_FAMILY, 13, "bold"), fg=UI_TEXT, bg=UI_BG, anchor="w").pack(fill="x", padx=20, pady=(16, 4))
        tk.Label(win, text="一轮扫描同时计算所有勾选策略；结果里用 [策略名] 区分买点与风险。", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_BG, anchor="w").pack(fill="x", padx=20, pady=(0, 10))

        box = tk.Frame(win, bg=UI_CARD, highlightthickness=1, highlightbackground=UI_BORDER, padx=14, pady=8)
        box.pack(fill="x", padx=20)

        meta = {
            "突破MA610": ("长期趋势线突破 · 买点", "#7CC4FF"),
            "五线多头": ("5/13/21/34/55 多头排列 · 买点", "#7CC4FF"),
            "放量突破": ("量能放大突破 · 买点", "#7CC4FF"),
            "跌破MA21": ("跌破 21 日线 · 破位风险", "#FF7585"),
            "均线死叉(5,21)": ("5 日线下穿 21 日线 · 风险", "#FF7585"),
        }
        current = set(self._patrol_selected_strategy_labels())
        vars_map: dict[str, tk.BooleanVar] = {}
        for label in self._PATROL_STRATEGY_MAP:
            v = tk.BooleanVar(value=label in current)
            vars_map[label] = v
            row_f = tk.Frame(box, bg=UI_CARD)
            row_f.pack(fill="x", pady=4)
            tk.Checkbutton(
                row_f, text=label, variable=v, font=(FONT_FAMILY, 10, "bold"),
                fg="#E8EEF7", bg=UI_CARD, selectcolor="#0F1621",
                activebackground=UI_CARD, activeforeground="#7CC4FF",
                bd=0, highlightthickness=0, width=15, anchor="w",
            ).pack(side="left")
            desc, color = meta.get(label, ("", UI_MUTED))
            tk.Label(row_f, text=desc, font=(FONT_FAMILY, 8), fg=color, bg=UI_CARD, anchor="w").pack(side="left", padx=(4, 0))

        win._check_vars = vars_map  # 便于自动化测试定位
        status_var = tk.StringVar(value=f"已选 {len(current)} 项")
        tk.Label(win, textvariable=status_var, font=(FONT_FAMILY, 9), fg="#7CC4FF", bg=UI_BG, anchor="w").pack(fill="x", padx=20, pady=(10, 2))
        win._status_var = status_var

        def apply_selection():
            picked = [l for l in self._PATROL_STRATEGY_MAP if vars_map[l].get()]
            if not picked:
                status_var.set("请至少勾选一个策略")
                return
            self._screener_auto_strategies = picked
            self.screener_auto_strategy_var.set(self._patrol_strategy_summary())
            self.screener_auto_strategy_btn.configure(text=self._patrol_strategy_btn_text())
            self._on_screener_auto_strategy_changed()
            close_win()

        def close_win():
            self._patrol_picker_win = None
            try:
                win.grab_release()
            except tk.TclError:
                pass
            win.destroy()

        btn_row = tk.Frame(win, bg=UI_BG)
        btn_row.pack(fill="x", padx=20, pady=(8, 16))
        ok_btn = self._button(btn_row, "确定", apply_selection, kind="primary", small=True, height=30)
        ok_btn.pack(side="right")
        cancel_btn = self._button(btn_row, "取消", close_win, kind="secondary", small=True, height=30)
        cancel_btn.pack(side="right", padx=(0, 8))
        win._ok_button = ok_btn
        win._cancel_button = cancel_btn
        win.protocol("WM_DELETE_WINDOW", close_win)

    def _on_screener_auto_strategy_changed(self, _event=None) -> None:
        # 切换巡检策略后重建基线，避免把新策略存量票全部误报成新增
        self._screener_auto_known_secids = None
        self._patrol_unseen_secids = set()
        if self.screener_nav_item is not None:
            self.screener_nav_item.set_badge("")
        self._reset_screener_auto_timer()
        if self.screener_auto_var.get():
            self._screener_auto_next_at = time.monotonic()

    def _load_patrol_custom_codes(self) -> list[str]:
        try:
            if PATROL_POOL_PATH.exists():
                data = json.loads(PATROL_POOL_PATH.read_text(encoding="utf-8"))
                codes = data.get("codes") if isinstance(data, dict) else data
                if isinstance(codes, list):
                    out = []
                    for c in codes:
                        s = str(c).strip()
                        if s and s not in out:
                            out.append(s)
                    return out[:200]
        except (OSError, ValueError):
            pass
        return []

    def _save_patrol_custom_codes(self, codes: list[str]) -> bool:
        try:
            tmp = PATROL_POOL_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps({"codes": codes}, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(PATROL_POOL_PATH)
            return True
        except OSError as exc:
            self.screener_status_var.set(f"自定义名单保存失败：{exc}")
            return False

    def _on_screener_auto_scope_changed(self, _event=None) -> None:
        self._on_screener_auto_strategy_changed()  # 切换范围同样重建基线并清空旧角标
        scope = self.screener_auto_scope_var.get()
        if scope == "自定义名单" and not self._patrol_custom_codes:
            self.screener_auto_status_var.set("范围：自定义名单为空，点「编辑名单」添加代码")
        elif scope == "我的自选股":
            self.screener_auto_status_var.set(f"范围：我的自选股（{len(self.watchlist)} 只），下轮巡检生效")

    def _open_patrol_pool_editor(self) -> None:
        # 仅用户主动点击「编辑名单」时弹出，后台巡检绝不自动打开
        win = tk.Toplevel(self)
        win.title("编辑自定义巡检名单")
        win.configure(bg=UI_BG)
        win.geometry("560x430")
        win.minsize(480, 360)
        win.transient(self)
        try:
            win.grab_set()
        except tk.TclError:
            pass

        tk.Label(win, text="自定义巡检股票名单", font=(FONT_FAMILY, 13, "bold"), fg=UI_TEXT, bg=UI_BG, anchor="w").pack(fill="x", padx=18, pady=(14, 4))
        tk.Label(
            win,
            text="支持 A股/ETF 6位代码、港股5位、美股代码；用逗号、空格或换行分隔。保存后自动切换范围为「自定义名单」。",
            font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_BG, anchor="w", wraplength=520, justify="left",
        ).pack(fill="x", padx=18, pady=(0, 8))

        tframe = tk.Frame(win, bg=UI_CARD, highlightthickness=1, highlightbackground=UI_BORDER)
        tframe.pack(fill="both", expand=True, padx=18)
        txt = tk.Text(tframe, bg="#0F1621", fg="#E8EEF7", font=(MONO_FAMILY, 11), relief="flat", bd=0, padx=10, pady=10, wrap="word", insertbackground="#E8EEF7")
        txt.pack(fill="both", expand=True)
        txt.insert("1.0", "  ".join(self._patrol_custom_codes))

        status_var = tk.StringVar(value=f"当前已保存 {len(self._patrol_custom_codes)} 个代码")
        tk.Label(win, textvariable=status_var, font=(FONT_FAMILY, 8), fg="#7CC4FF", bg=UI_BG, anchor="w").pack(fill="x", padx=18, pady=(8, 2))

        btn_row = tk.Frame(win, bg=UI_BG)
        btn_row.pack(fill="x", padx=18, pady=(4, 14))

        def fill_from_watchlist():
            syms = [sid.split(".", 1)[1] for sid in self.watchlist]
            txt.delete("1.0", "end")
            txt.insert("1.0", "  ".join(syms))
            status_var.set(f"已填入当前自选股 {len(syms)} 只，确认后点「保存并使用」")

        def save_and_use():
            import re as _re
            from stock_client import candidate_secids
            raw = txt.get("1.0", "end").strip()
            tokens = [t for t in _re.split(r"[\s,，;；]+", raw) if t]
            clean = []
            bad = []
            for t in tokens:
                if t in clean:
                    continue
                try:
                    candidate_secids(t)
                    clean.append(t)
                except Exception:
                    bad.append(t)
            if bad:
                status_var.set("以下代码格式无法识别：" + "、".join(bad[:8]) + (" …" if len(bad) > 8 else ""))
                return
            if not clean:
                status_var.set("名单不能为空：请至少输入 1 个代码（或点「填入当前自选股」）")
                return
            if not self._save_patrol_custom_codes(clean):
                status_var.set("写入 patrol_pool.json 失败，请检查磁盘权限")
                return
            self._patrol_custom_codes = clean
            self.screener_custom_cnt_var.set(f"自定义已存 {len(clean)} 只")
            self.screener_auto_scope_var.set("自定义名单")
            self._on_screener_auto_scope_changed()
            self._toast(f"自定义巡检名单已保存：{len(clean)} 只")
            try:
                win.grab_release()
                win.destroy()
            except tk.TclError:
                pass

        self._button(btn_row, "保存并使用", save_and_use, kind="primary", small=True, height=30).pack(side="right")
        self._button(btn_row, "取消", win.destroy, kind="secondary", small=True, height=30).pack(side="right", padx=(0, 8))
        self._button(btn_row, "填入当前自选股", fill_from_watchlist, kind="secondary", small=True, height=30).pack(side="left")

        def _on_win_close():
            try:
                win.grab_release()
            except tk.TclError:
                pass
            win.destroy()

        win.protocol("WM_DELETE_WINDOW", _on_win_close)


    def _screener_auto_tick(self) -> None:
        if self.closed or not hasattr(self, "screener_auto_var"):
            return
        if not self.screener_auto_var.get():
            return
        now = time.monotonic()
        if self._screener_auto_running or self.screener_running:
            return
        if now >= self._screener_auto_next_at:
            interval = self._screener_auto_interval_sec()
            self._screener_auto_next_at = now + interval
            self._run_screener_patrol(manual=False)

    def _run_screener_patrol(self, manual: bool = False) -> None:
        if self.closed or self._screener_auto_running or self.screener_running:
            if manual:
                self.screener_status_var.set("已有扫描任务进行中，请稍后再巡检")
            return
        import stock_client

        self._screener_auto_running = True
        strat_labels = self._patrol_selected_strategy_labels()
        strat_pairs = [(l, self._PATROL_STRATEGY_MAP[l]) for l in strat_labels]
        multi_mode = len(strat_pairs) > 1
        strategy_label = strat_labels[0] if not multi_mode else f"{len(strat_labels)}策略联巡"
        strategy_key = strat_pairs[0][1]
        scope_label = self.screener_auto_scope_var.get() if hasattr(self, "screener_auto_scope_var") else "活跃股前250"
        scope_short = {"活跃股前250": "活跃股", "我的自选股": "自选股", "自定义名单": "自定义"}.get(scope_label, "活跃股")
        custom_codes = list(self._patrol_custom_codes) if scope_label == "自定义名单" else []
        watchlist_sids = list(self.watchlist) if scope_label == "我的自选股" else []
        ex_st = bool(self.screener_ex_st_var.get())
        self.screener_auto_status_var.set(f"巡检[{scope_short}]：正在扫描「{strategy_label}」…")
        if manual:
            self.screener_status_var.set(f"正在巡检「{strategy_label}」（范围：{scope_label}，不覆盖手动选股条件）…")

        def worker():
            error = ""
            matched = []
            total = 0
            try:
                items = []
                if scope_label == "我的自选股":
                    qs = stock_client._fetch_tencent_quotes(watchlist_sids, 6) if watchlist_sids else {}
                    for sid in watchlist_sids:
                        q = qs.get(sid)
                        if q is not None and q.price is not None:
                            items.append(_quote_to_screener_item(q))
                    if not items:
                        error = "自选股为空或行情暂不可用"
                elif scope_label == "自定义名单":
                    from stock_client import candidate_secids
                    token_cands = []
                    all_cands = []
                    for tok in custom_codes:
                        try:
                            cs = candidate_secids(tok)
                        except Exception:
                            continue
                        if cs:
                            token_cands.append(cs)
                            for c in cs:
                                if c not in all_cands:
                                    all_cands.append(c)
                    qs = stock_client._fetch_tencent_quotes(all_cands[:240], 6) if all_cands else {}
                    seen_sids = set()
                    for cs in token_cands:
                        sid = next((c for c in cs if c in qs and qs[c].price is not None), None)
                        if sid and sid not in seen_sids:
                            seen_sids.add(sid)
                            items.append(_quote_to_screener_item(qs[sid]))
                    if not items:
                        error = "自定义名单为空或未匹配到有效行情，请点「编辑名单」检查"
                else:
                    items = stock_client.fetch_board_stocks("aStock", "Turnover", 300, 8, force=False) or []
                if ex_st and not error:
                    items = [it for it in items if "ST" not in str(it.get("name", "")).upper() and "退" not in str(it.get("name", ""))]
                items = items[:250]
                total = len(items)
                if total == 0 and not error:
                    error = "股票池获取为空，下轮自动重试"
                else:
                    from concurrent.futures import ThreadPoolExecutor
                    # 一次拉 K 多策略复用：只要任一策略需长均线就拉 680 根，否则只拉 80 根
                    k_limit = 680 if any(k in ("five_ma_bull", "ma610_break") for _l, k in strat_pairs) else 80
                    k_timeout = 10 if k_limit > 100 else 6

                    def scan_one(it):
                        try:
                            d = stock_client.fetch_kline_data(it["secid"], k_limit, k_timeout, include_periods=False)
                            bars = d.get("daily") or []
                        except Exception:
                            return []  # 拉 K 失败：该股各策略均不命中，不重复请求
                        stock_rows = []
                        for lbl, key in strat_pairs:
                            try:
                                ok, metric, reason = evaluate_screen_strategy(key, bars, it)
                            except Exception:
                                ok, metric, reason = False, "", ""
                            if ok:
                                stock_rows.append({
                                    "item": it, "metric": metric, "reason": reason,
                                    "strategy_label": lbl, "strategy_key": key,
                                })
                        return stock_rows

                    with ThreadPoolExecutor(max_workers=8) as pool:
                        for stock_rows in pool.map(scan_one, items):
                            if stock_rows:
                                matched.extend(stock_rows)
                    # 多策略按涨幅混排（同股命中多策略时相邻展示），上限放宽避免截断多策略信号
                    matched.sort(key=lambda r: (r["item"].get("change_pct") or 0, r.get("strategy_label") or ""), reverse=True)
                    matched = matched[:max(80, 50 * len(strat_pairs))]
            except Exception as exc:
                error = str(exc)

            payload = (strategy_key, strategy_label, matched, total, error, manual, scope_short, strat_labels)

            def deliver():
                if self.closed:
                    return
                self._on_screener_patrol_done(*payload)

            try:
                self.after(0, deliver)
            except (tk.TclError, RuntimeError):
                pass

        threading.Thread(target=worker, daemon=True).start()

    def _on_screener_patrol_done(self, strategy_key: str, strategy_label: str, matched: list, total: int, error: str, manual: bool, scope_short: str = "活跃股", strat_labels: list | None = None) -> None:
        self._screener_auto_running = False
        if self.closed:
            return
        now_str = datetime.now().strftime("%H:%M:%S")
        self._patrol_last_time_str = now_str
        if error:
            self.screener_auto_status_var.set(f"{now_str} 巡检[{scope_short}]：{error[:28]}")
            if manual:
                self.screener_status_var.set(error)
            return

        curr_ids = {m["item"]["secid"] for m in matched}
        prev_ids = self._screener_auto_known_secids
        is_baseline = prev_ids is None
        new_ids = set() if is_baseline else (curr_ids - prev_ids)
        self._screener_auto_known_secids = curr_ids
        # 未查看的新票累计在角标中，但只保留本轮仍在命中列表内的标的
        self._patrol_unseen_secids = (set(self._patrol_unseen_secids) & curr_ids) | new_ids
        self._patrol_last_rows = matched
        used_labels = list(strat_labels) if strat_labels else ([strategy_label] if strategy_label else [])
        self._patrol_last_strategies = used_labels
        is_multi = len(used_labels) > 1
        hit_stocks = len(curr_ids)  # 同股命中多个策略只算 1 只

        unseen_n = len(self._patrol_unseen_secids)
        if self.screener_nav_item is not None:
            self.screener_nav_item.set_badge(f"+{unseen_n}" if unseen_n else "")

        auto_on = bool(self.screener_auto_var.get())
        tail = f" · 下轮{self.screener_auto_interval_var.get()}后" if auto_on else ""
        sig_tag = f"（{len(used_labels)}策略·{len(matched)}条信号）" if is_multi else ""
        if is_baseline:
            self.screener_auto_status_var.set(f"{now_str} 巡检[{scope_short}] 基线 {hit_stocks}/{total} 只（首轮不计新增）{sig_tag}{tail}")
        else:
            self.screener_auto_status_var.set(f"{now_str} 巡检[{scope_short}]：命中 {hit_stocks}/{total} 只{sig_tag} · 新增 {len(new_ids)}（未读 {unseen_n}）{tail}")
        # 后台自动巡检绝不弹 toast / 弹窗 / 覆盖手动结果；手动点「立即巡检」则直接展示结果
        if manual:
            self._display_patrol_in_table()

    def _display_unseen_patrol_if_any(self) -> bool:
        if getattr(self, "_patrol_unseen_secids", None):
            self._display_patrol_in_table()
            return True
        if self.screener_nav_item is not None and self.screener_nav_item._badge:
            self.screener_nav_item.set_badge("")
        return False

    def _display_patrol_in_table(self) -> None:
        if not hasattr(self, "screener_tree"):
            return
        rows_all = list(getattr(self, "_patrol_last_rows") or [])
        if not rows_all:
            self.screener_count_var.set("当前暂无巡检结果，点「立即巡检」马上扫描一轮")
            return
        unseen_ids = set(getattr(self, "_patrol_unseen_secids", set()))
        rows_sorted = sorted(
            rows_all,
            key=lambda r: (0 if r["item"]["secid"] in unseen_ids else 1, -(r["item"].get("change_pct") or 0)),
        )
        used_labels = list(getattr(self, "_patrol_last_strategies", None) or [])
        is_multi = len(used_labels) > 1
        strategy_label = f"{len(used_labels)}策略联巡" if is_multi else (used_labels[0] if used_labels else self.screener_auto_strategy_var.get())
        self.screener_rows = rows_sorted
        self._screener_iid_map.clear()
        for iid in self.screener_tree.get_children():
            self.screener_tree.delete(iid)
        for idx, row in enumerate(rows_sorted):
            it = row["item"]
            iid = f"s{idx}"
            self._screener_iid_map[iid] = row
            is_new = it["secid"] in unseen_ids
            strat_tag = f"[{row['strategy_label']}] " if is_multi and row.get("strategy_label") else ""
            reason = ("★新增 " if is_new else "") + strat_tag + row["reason"]
            self.screener_tree.insert("", "end", iid=iid, values=(
                it["symbol"], it["name"], format_price(it.get("price")), format_percent(it.get("change_pct")),
                row["metric"], _fmt_inflow(it.get("main_inflow")), reason,
            ), tags=(_tag_for_pct(it.get("change_pct")),))
        self._patrol_unseen_secids = set()
        if self.screener_nav_item is not None:
            self.screener_nav_item.set_badge("")
        self.screener_count_var.set(f"自动巡检·{strategy_label} · 共 {len(rows_sorted)} 只（标★为新增，单击看K线，双击加自选）")
        self.screener_status_var.set(f"巡检结果快照 {self._patrol_last_time_str} · 点「开始选股」可恢复上方所选策略的手动筛选")
        if rows_sorted:
            first = self.screener_tree.get_children()[0]
            self.screener_tree.selection_set(first)
            self.screener_tree.focus(first)


    def _select_screener_strategy(self, key: str) -> None:
        self.screener_strategy_key = key
        for k, chip in self.screener_strategy_chips.items():
            chip.configure(bg=UI_PRIMARY if k == key else UI_CARD, fg="#FFFFFF" if k == key else UI_MUTED)
        desc = next((d for k, _l, d in SCREEN_STRATEGIES if k == key), "")
        self.screener_desc_var.set("策略说明：" + desc)


    def _on_screener_pool_selected(self, _event=None) -> None:
        label = self.screener_pool_box.get()
        self.screener_pool_key = self._pool_label_to_key.get(label, "active300")


    def _clear_screener_results(self) -> None:
        if self.screener_running:
            return
        self.screener_rows = []
        self._screener_iid_map.clear()
        for iid in self.screener_tree.get_children():
            self.screener_tree.delete(iid)
        self.screener_count_var.set("选股结果已清空（点击“开始选股”重新扫描）")
        self.screener_progress.configure(value=0)


    def start_pro_screen(self) -> None:
        if self.screener_running or self.closed:
            return
        self.screener_running = True
        strategy_key = self.screener_strategy_key
        pool_key = self.screener_pool_key
        ex_st = bool(self.screener_ex_st_var.get())
        self.screener_run_btn.configure(state="disabled", text="扫描中…")
        self.screener_progress.configure(value=0)
        self.screener_status_var.set("正在获取股票池…")

        def worker():
            import stock_client
            try:
                if pool_key == "watchlist":
                    items = []
                    flow_map = {}
                    if strategy_key == "inflow_strong":
                        snap = stock_client.fetch_market_snapshot(10, False)
                        flow_map = {s["secid"]: s for s in snap.get("stocks", [])}
                    for sid in self.watchlist:
                        q = self.stocks.get(sid)
                        base = flow_map.get(sid) or {}
                        items.append({
                            "secid": sid,
                            "symbol": sid.split(".", 1)[1],
                            "name": q.name if q else base.get("name", sid),
                            "price": q.price if q else base.get("price"),
                            "change": q.change if q else base.get("change"),
                            "previous_close": q.previous_close if q else base.get("previous_close"),
                            "change_pct": (q.change_percent if q else base.get("change_pct")) or 0.0,
                            "turnover_rate": q.turnover_rate if q else base.get("turnover_rate"),
                            "volume_ratio": q.volume_ratio if q else base.get("volume_ratio"),
                            "amplitude": q.amplitude if q else base.get("amplitude"),
                            "amount_yuan": (q.amount if q else base.get("amount_yuan")) or 0.0,
                            "main_inflow": base.get("main_inflow"),
                            "pe": q.pe if q else base.get("pe"),
                            "pb": q.pb if q else base.get("pb"),
                            "market_cap": q.total_market_cap if q else base.get("market_cap"),
                        })
                elif pool_key == "inflow200":
                    snap = stock_client.fetch_market_snapshot(10, False)
                    stocks = sorted(snap.get("stocks", []), key=lambda s: s.get("main_inflow") or 0, reverse=True)
                    items = stocks[:200]
                else:
                    items = stock_client.fetch_board_stocks("aStock", "Turnover", 300, 8, force=True)
            except Exception as exc:
                if self.closed:
                    return
                self.after(0, lambda e=str(exc): self._finish_pro_screen([], f"股票池获取失败：{e}", 0))
                return

            if ex_st:
                items = [it for it in items if "ST" not in str(it.get("name", "")).upper() and "退" not in str(it.get("name", ""))]
            items = items[:250]
            total = len(items)
            if total == 0:
                self.after(0, lambda: self._finish_pro_screen([], "自选股为空或股票池无可用标的，请先添加自选股。", 0))
                return

            from concurrent.futures import ThreadPoolExecutor, as_completed
            matched = []
            if strategy_key == "inflow_strong":
                for it in items:
                    ok, metric, reason = evaluate_screen_strategy(strategy_key, None, it)
                    if ok:
                        matched.append({"item": it, "metric": metric, "reason": reason})
                matched.sort(key=lambda r: r["item"].get("main_inflow") or 0, reverse=True)
            else:
                done_count = 0
                counter_lock = threading.Lock()
                def scan_one(it):
                    bars = None
                    try:
                        k_limit = 680 if strategy_key in ("five_ma_bull", "ma610_break") else 80
                        k_timeout = 10 if strategy_key in ("five_ma_bull", "ma610_break") else 6
                        data = stock_client.fetch_kline_data(it["secid"], k_limit, k_timeout, include_periods=False)
                        bars = data.get("daily") or []
                    except Exception:
                        bars = None
                    ok, metric, reason = False, "", ""
                    try:
                        ok, metric, reason = evaluate_screen_strategy(strategy_key, bars, it)
                    except Exception:
                        pass
                    nonlocal done_count
                    with counter_lock:
                        done_count += 1
                        dc = done_count
                    if dc % 8 == 0 or dc == total:
                        if not self.closed:
                            try:
                                self.after(0, lambda d=dc, t=total: self._on_screener_progress(d, t))
                            except tk.TclError:
                                pass
                    return (it, metric, reason) if ok else None

                with ThreadPoolExecutor(max_workers=8) as pool:
                    futures = [pool.submit(scan_one, it) for it in items]
                    for fut in as_completed(futures):
                        try:
                            res = fut.result()
                            if res is not None:
                                it, metric, reason = res
                                matched.append({"item": it, "metric": metric, "reason": reason})
                        except Exception:
                            pass
                matched.sort(key=lambda r: (r["item"].get("change_pct") or 0), reverse=True)

            matched = matched[:80]
            if self.closed:
                return
            try:
                self.after(0, lambda: self._finish_pro_screen(matched, "", total))
            except tk.TclError:
                pass

        threading.Thread(target=worker, daemon=True).start()


    def _on_screener_progress(self, done: int, total: int) -> None:
        if not self.screener_running:
            return
        self.screener_progress.configure(value=int(done * 100 / max(total, 1)))
        self.screener_status_var.set(f"正在扫描日K与指标：{done} / {total} …")


    def _finish_pro_screen(self, rows: list, error: str, total_scanned: int) -> None:
        self.screener_running = False
        if not self.screener_run_btn.winfo_exists():
            return
        self.screener_run_btn.configure(state="normal", text="开始选股")
        self.screener_progress.configure(value=100 if not error else 0)
        for iid in self.screener_tree.get_children():
            self.screener_tree.delete(iid)
        self.screener_rows = rows
        self._screener_iid_map.clear()
        for idx, row in enumerate(rows):
            it = row["item"]
            iid = f"s{idx}"
            self._screener_iid_map[iid] = row
            self.screener_tree.insert("", "end", iid=iid, values=(
                it["symbol"], it["name"], format_price(it.get("price")), format_percent(it.get("change_pct")),
                row["metric"],
                _fmt_inflow(it.get("main_inflow")),
                row["reason"],
            ), tags=(_tag_for_pct(it.get("change_pct")),))
        label = next((l for k, l, _ in SCREEN_STRATEGIES if k == self.screener_strategy_key), self.screener_strategy_key)
        if error:
            self.screener_status_var.set(error)
            self.screener_count_var.set(f"{label} · 未产生结果")
            self._show_message("智能选股", error)
        else:
            updated = datetime.now().strftime("%H:%M:%S")
            self.screener_status_var.set(f"扫描完成：{total_scanned} 只候选中筛出 {len(rows)} 只 · {updated}")
            self.screener_count_var.set(f"{label} · 共 {len(rows)} 只入选（单击看右侧K线，双击加入自选）")
            if rows:
                first = self.screener_tree.get_children()[0]
                self.screener_tree.selection_set(first)
                self.screener_tree.focus(first)
                self._on_screener_select()


    def _on_screener_select(self, _event=None) -> None:
        sel = self.screener_tree.selection()
        if sel and sel[0] in self._screener_iid_map:
            self._show_external_stock(self._screener_iid_map[sel[0]]["item"])


    def _on_screener_double(self, event) -> None:
        row = self.screener_tree.identify_row(event.y)
        if row and row in self._screener_iid_map:
            secid = self._screener_iid_map[row]["item"]["secid"]
            self._add_external_secids([secid])


    def _add_selected_screener_stocks(self) -> None:
        secids = [self._screener_iid_map[iid]["item"]["secid"] for iid in self.screener_tree.selection() if iid in self._screener_iid_map]
        self._add_external_secids(secids)


    def _show_screener_menu(self, event) -> None:
        row = self.screener_tree.identify_row(event.y)
        if row:
            self.screener_tree.selection_set(row)
        secid = self._screener_iid_map.get(row, {}).get("item", {}).get("secid", "") if row else ""
        menu = tk.Menu(self, tearoff=0, bg=UI_CARD, fg=UI_TEXT, activebackground=UI_PRIMARY_SOFT, activeforeground=UI_PRIMARY_DARK, font=(FONT_FAMILY, 9))
        menu.add_command(label="加入自选股（双击）", command=self._add_selected_screener_stocks)
        menu.add_command(label="技术面深度诊断", command=lambda s=secid: self._open_diag_for_secid(s), state="normal" if secid else "disabled")
        menu.add_command(label="设置均线预警", command=lambda s=secid: self._prefill_ma_alert_for_secid(s), state="normal" if secid else "disabled")
        menu.add_command(label="设置价格预警", command=lambda: self._prefill_alert_for_secid(secid) if secid else None, state="normal" if secid else "disabled")
        menu.tk_popup(event.x_root, event.y_root)


    def _build_multi_chart_tab(self, parent: tk.Frame) -> None:
        bar = tk.Frame(parent, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, bd=0, padx=10, pady=8)
        bar.pack(fill="x", padx=10, pady=(8, 5))

        for size, text in ((4, "4格 (2×2)"), (6, "6格 (3×2)")):
            lbl = tk.Label(bar, text=f"  {text}  ", font=(FONT_FAMILY, 9, "bold"), bg=UI_CARD, fg=UI_MUTED, padx=4, pady=4, cursor="hand2")
            lbl.pack(side="left", padx=(0, 5))
            lbl.bind("<Button-1>", lambda _e, s=size: self._set_multi_grid(s))
            self.multi_layout_labels[size] = lbl

        tk.Frame(bar, bg=UI_BORDER, width=1, height=20).pack(side="left", padx=6)
        for mode, text in (("minute", "分时"), ("daily", "日K")):
            lbl = tk.Label(bar, text=f"  {text}  ", font=(FONT_FAMILY, 9, "bold"), bg=UI_CARD, fg=UI_MUTED, padx=4, pady=4, cursor="hand2")
            lbl.pack(side="left", padx=(0, 5))
            lbl.bind("<Button-1>", lambda _e, m=mode: self._set_multi_mode(m))
            self.multi_mode_labels[mode] = lbl

        self._button(bar, "刷新本组", lambda: self.start_multi_refresh(force=True), kind="secondary", small=True, height=28).pack(side="right")
        self._button(bar, "下一组", self._multi_next_page, kind="secondary", small=True, height=28).pack(side="right", padx=(0, 5))
        self._button(bar, "上一组", self._multi_prev_page, kind="secondary", small=True, height=28).pack(side="right", padx=(0, 5))

        info_bar = tk.Frame(parent, bg=UI_BG, padx=12)
        info_bar.pack(fill="x", pady=(0, 4))
        self.multi_page_var = tk.StringVar(value="")
        tk.Label(info_bar, textvariable=self.multi_page_var, font=(FONT_FAMILY, 9, "bold"), fg="#7CC4FF", bg=UI_BG, anchor="w").pack(side="left")
        tk.Label(info_bar, text="每 10 秒自动更新曲线，标题价格实时跟随自选行情 · 点击卡片标题进入该股完整行情页", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_BG).pack(side="right")

        self.multi_host = tk.Frame(parent, bg=UI_BG)
        self.multi_host.pack(fill="both", expand=True, padx=6, pady=(0, 6))

        for _i in range(6):
            card_f = tk.Frame(self.multi_host, bg=UI_CARD, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
            head = tk.Frame(card_f, bg=UI_CARD, cursor="hand2")
            head.pack(fill="x", padx=10, pady=(7, 2))
            title_lbl = tk.Label(head, text="—", font=(FONT_FAMILY, 9, "bold"), fg=UI_TEXT, bg=UI_CARD, anchor="w", cursor="hand2")
            title_lbl.pack(side="left")
            pct_lbl = tk.Label(head, text="", font=(MONO_FAMILY, 9, "bold"), fg=UI_MUTED, bg=UI_CARD, cursor="hand2")
            pct_lbl.pack(side="right")
            price_lbl = tk.Label(head, text="--", font=(MONO_FAMILY, 12, "bold"), fg=UI_TEXT, bg=UI_CARD, cursor="hand2")
            price_lbl.pack(side="right", padx=(0, 8))
            chart = KlineChart(card_f, height=160)
            chart.pack(fill="both", expand=True, padx=4, pady=(0, 4))
            card = {"frame": card_f, "title_lbl": title_lbl, "price_lbl": price_lbl, "pct_lbl": pct_lbl, "chart": chart, "secid": None, "_last_hdr": None}
            card_f.bind("<Double-1>", lambda _e, c=card: self._multi_open_card(c))
            for w_ in (head, title_lbl, price_lbl, pct_lbl):
                w_.bind("<Button-1>", lambda _e, c=card: self._multi_open_card(c))
            self.multi_cards.append(card)

        self.refresh_multi_cards_layout()


    def _set_multi_grid(self, size: int) -> None:
        self.multi_grid_size = size
        self.multi_page = 0
        for k, lbl in self.multi_layout_labels.items():
            lbl.configure(bg=UI_PRIMARY if k == size else UI_CARD, fg="#FFFFFF" if k == size else UI_MUTED)
        self.refresh_multi_cards_layout()
        self.start_multi_refresh(force=False)


    def _set_multi_mode(self, mode: str) -> None:
        self.multi_mode = mode
        for k, lbl in self.multi_mode_labels.items():
            lbl.configure(bg=UI_PRIMARY if k == mode else UI_CARD, fg="#FFFFFF" if k == mode else UI_MUTED)
        for card in self.multi_cards:
            secid = card.get("secid")
            cached = self.multi_data_cache.get(secid) if secid else None
            if cached:
                self._apply_multi_card(card, cached[1])


    def _multi_prev_page(self) -> None:
        self.multi_page = max(0, self.multi_page - 1)
        self.refresh_multi_cards_layout()
        self.start_multi_refresh(force=False)


    def _multi_next_page(self) -> None:
        size = self.multi_grid_size
        total_pages = max(1, (len(self.watchlist) + size - 1) // size)
        self.multi_page = min(total_pages - 1, self.multi_page + 1)
        self.refresh_multi_cards_layout()
        self.start_multi_refresh(force=False)


    def _multi_page_chunk(self):
        size = self.multi_grid_size
        total_pages = max(1, (len(self.watchlist) + size - 1) // size)
        self.multi_page = max(0, min(self.multi_page, total_pages - 1))
        start = self.multi_page * size
        return list(self.watchlist[start:start + size]), total_pages


    def refresh_multi_cards_layout(self) -> None:
        size = self.multi_grid_size
        cols = 2 if size == 4 else 3
        for r in range(3):
            self.multi_host.rowconfigure(r, weight=1 if r < 2 else 0, uniform="mrow")
        for c in range(3):
            self.multi_host.columnconfigure(c, weight=1 if c < cols else 0, uniform="mcol")

        chunk, total_pages = self._multi_page_chunk()
        self.multi_page_var.set(f"第 {self.multi_page + 1} / {total_pages} 组 · 自选股共 {len(self.watchlist)} 只")

        for idx, card in enumerate(self.multi_cards):
            if idx < size:
                card["frame"].grid(row=idx // cols, column=idx % cols, sticky="nsew", padx=4, pady=4)
                secid = chunk[idx] if idx < len(chunk) else None
                card["secid"] = secid
                if secid is None:
                    card["title_lbl"].configure(text="空位（自选股数量不足）", fg=UI_MUTED)
                    card["price_lbl"].configure(text="", fg=UI_MUTED)
                    card["pct_lbl"].configure(text="")
                    card["chart"].set_data(daily=[], minute=[], prev_close=None, message="在“自选行情”添加更多股票后，可在此并排盯盘")
                else:
                    cached = self.multi_data_cache.get(secid)
                    q = self.stocks.get(secid)
                    if cached:
                        self._apply_multi_card(card, cached[1])
                    else:
                        card["title_lbl"].configure(text=f"{q.name if q else secid}  {secid.split('.', 1)[1]}", fg=UI_TEXT)
                        card["price_lbl"].configure(text=format_price(q.price) if q else "--", fg=UI_TEXT)
                        card["pct_lbl"].configure(text=format_percent(q.change_percent) if q else "", fg=_pct_col(q.change_percent if q else None))
                        card["chart"].set_data(daily=[], minute=[], prev_close=q.previous_close if q else None, message=f"正在加载 {q.name if q else secid} 分时数据…")
            else:
                card["frame"].grid_remove()
                card["secid"] = None
        self._sync_multi_header_quotes()


    def _apply_multi_card(self, card: dict, data: dict) -> None:
        secid = card.get("secid")
        if not secid:
            return
        daily = data.get("daily") or []
        minute = data.get("minute") or []
        q = self.stocks.get(secid)
        pc = (q.previous_close if q and q.previous_close else None) or (daily[-2][2] if len(daily) >= 2 else None)
        use_mode = self.multi_mode if (self.multi_mode == "daily" or len(minute) >= 20) else "daily"
        card["chart"].period_label = "日K"
        card["chart"].set_data(daily=daily, minute=minute, prev_close=pc, message="暂无该标的图表数据")
        card["chart"].set_mode(use_mode)
        self._sync_multi_card_header(card)


    def _sync_multi_card_header(self, card: dict) -> None:
        secid = card.get("secid")
        if not secid:
            return
        q = self.stocks.get(secid)
        cached = self.multi_data_cache.get(secid)
        data = cached[1] if cached else {}
        daily = data.get("daily") or []
        minute = data.get("minute") or []
        name = q.name if q else secid.split(".", 1)[1]
        price = q.price if q and q.price is not None else (minute[-1][1] if minute else (daily[-1][2] if daily else None))
        pc = q.previous_close if q and q.previous_close else (daily[-2][2] if len(daily) >= 2 else None)
        pct = q.change_percent if q and q.change_percent is not None else (((price - pc) / pc * 100) if (price is not None and pc) else None)
        title = f"{name}  {secid.split('.', 1)[1]}"
        sig = (title, price, pct)
        if card.get("_last_hdr") == sig:
            return
        card["_last_hdr"] = sig
        col = _pct_col(pct)
        card["title_lbl"].configure(text=title, fg=UI_TEXT)
        card["price_lbl"].configure(text=format_price(price), fg=col if price is not None else UI_MUTED)
        card["pct_lbl"].configure(text=format_percent(pct), fg=col)


    def _sync_multi_header_quotes(self) -> None:
        for card in self.multi_cards:
            if card.get("secid") and card["frame"].winfo_manager() == "grid":
                self._sync_multi_card_header(card)


    def _multi_open_card(self, card: dict) -> None:
        secid = card.get("secid")
        if not secid:
            return
        self._select_stock_subtab(0)
        if self.stock_tree.exists(secid):
            self.stock_tree.selection_set(secid)
            self.stock_tree.focus(secid)
            self.stock_tree.see(secid)
            self._on_stock_select()


    def start_multi_refresh(self, force: bool = False) -> None:
        if self._multi_inflight or self.closed:
            return
        import stock_client
        chunk, _tp = self._multi_page_chunk()
        if not chunk:
            return
        # 先应用已有缓存让界面立即有图
        for card in self.multi_cards:
            sid = card.get("secid")
            if sid and sid in self.multi_data_cache:
                self._apply_multi_card(card, self.multi_data_cache[sid][1])

        self._multi_inflight = True
        self._multi_last_fetch = time.monotonic()
        token_targets = list(chunk)

        def worker():
            from concurrent.futures import ThreadPoolExecutor
            results = {}
            def fetch_one(sid):
                for _ in range(2):
                    try:
                        return sid, stock_client.fetch_kline_data(sid, 90, 8, include_periods=False)
                    except Exception:
                        continue
                return sid, None
            with ThreadPoolExecutor(max_workers=6) as pool:
                for sid, data in pool.map(fetch_one, token_targets):
                    if data is not None:
                        results[sid] = data
            if self.closed:
                return
            try:
                self.after(0, lambda: self._finish_multi_refresh(results))
            except tk.TclError:
                pass
        threading.Thread(target=worker, daemon=True).start()


    def _finish_multi_refresh(self, results: dict) -> None:
        self._multi_inflight = False
        if self.closed:
            return
        now = time.monotonic()
        for sid, data in results.items():
            self.multi_data_cache[sid] = (now, data)
            if len(self.multi_data_cache) > 120:
                oldest = min(self.multi_data_cache, key=lambda k: self.multi_data_cache[k][0])
                self.multi_data_cache.pop(oldest, None)
        for card in self.multi_cards:
            sid = card.get("secid")
            if sid in results:
                self._apply_multi_card(card, results[sid])


    def _multi_auto_tick(self) -> None:
        self._sync_multi_header_quotes()
        if self.closed or not self.auto_var.get():
            return
        try:
            visible = (
                self.notebook.index("current") == self.notebook.index(self.stock_tab)
                and self.stock_subnotebook.index("current") == 3
            )
        except (tk.TclError, IndexError):
            visible = False
        if not visible or self._multi_inflight:
            return
        if time.monotonic() - self._multi_last_fetch >= 10:
            self.start_multi_refresh(force=False)


    def _build_alerts_tab(self, parent: tk.Frame) -> None:
        self._init_strategy_alert_ui_state()
        prefs = self._load_ui_prefs() if hasattr(self, "_load_ui_prefs") else {}
        self._strat_sec1_open = bool(prefs.get("alerts_sec1_open", True))
        self._strat_sec2_open = bool(prefs.get("alerts_sec2_open", True))
        self._alerts_root_frame = parent

        self._cs_sec_open = bool(prefs.get("cs_sec_open", True))
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=3 if self._strat_sec1_open else 0, minsize=36)
        parent.rowconfigure(1, weight=3 if self._cs_sec_open else 0, minsize=36)
        parent.rowconfigure(2, weight=2 if self._strat_sec2_open else 0, minsize=36)

        # ================= 区块一：策略加减仓预警（占比较大，可独立折叠） =================
        sec1 = tk.Frame(parent, bg=UI_BG)
        sec1.grid(row=0, column=0, sticky="nsew", padx=0, pady=0)
        self._strat_sec1_outer = sec1

        head1 = tk.Frame(sec1, bg="#162236", highlightthickness=1, highlightbackground="#2A3D5C", padx=10)
        head1.pack(fill="x", padx=10, pady=(8, 2))
        self._strat_sec1_fold_lbl = tk.Label(head1, text="", font=(FONT_FAMILY, 9, "bold"), fg="#7CC4FF", bg="#162236", cursor="hand2")
        self._strat_sec1_fold_lbl.pack(side="left", pady=5)
        self._strat_sec1_fold_lbl.bind("<Button-1>", lambda _e: self._toggle_alerts_sec1_fold())

        self._button(head1, "立即检测", lambda: self._strategy_alert_tick(force=True), kind="secondary", small=True, height=25).pack(side="right", padx=(4, 0), pady=3)
        self._strat_edit_btn = self._button(head1, "修改参数 ▾", self._toggle_strategy_edit_panel, kind="secondary", small=True, height=25)
        self._strat_edit_btn.pack(side="right", padx=(0, 4), pady=3)
        tk.Checkbutton(
            head1, text="静音不响铃", variable=self._strat_muted_var, command=self._on_strategy_muted_changed,
            font=(FONT_FAMILY, 8), fg="#C7D3E3", bg="#162236", selectcolor=UI_CARD,
            activebackground="#162236", activeforeground=UI_TEXT, bd=0, highlightthickness=0,
        ).pack(side="right", padx=(6, 6))

        sec1_body = tk.Frame(sec1, bg=UI_SUBTLE, highlightthickness=1, highlightbackground="#2A3D5C")
        self._strat_sec1_body = sec1_body

        sr2 = tk.Frame(sec1_body, bg=UI_SUBTLE, padx=10)
        sr2.pack(fill="x", pady=(6, 3))
        self._strat_add_btn = tk.Button(sr2, text="", command=lambda: self._toggle_strategy_alert("add"), relief="flat", bd=0, cursor="hand2", font=(FONT_FAMILY, 9, "bold"), padx=12, pady=4)
        self._strat_add_btn.pack(side="left", padx=(0, 8))
        self._strat_cut_btn = tk.Button(sr2, text="", command=lambda: self._toggle_strategy_alert("cut"), relief="flat", bd=0, cursor="hand2", font=(FONT_FAMILY, 9, "bold"), padx=12, pady=4)
        self._strat_cut_btn.pack(side="left")
        self._strat_status_var = tk.StringVar(value="策略预警准备就绪（默认开启 · 参数可改）")
        tk.Label(sr2, textvariable=self._strat_status_var, font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_SUBTLE).pack(side="right")

        # 参数编辑面板（默认收起）
        self._strat_edit_frame = tk.Frame(sec1_body, bg="#0F1724", padx=10, pady=6, highlightthickness=1, highlightbackground=UI_BORDER)
        e1 = tk.Frame(self._strat_edit_frame, bg="#0F1724")
        e1.pack(fill="x", pady=(1, 4))
        tk.Label(e1, text="S1 科创50 MA", font=(FONT_FAMILY, 8), fg="#C7D3E3", bg="#0F1724").pack(side="left")
        self._entry_with_return(e1, self._strat_s1_period_var, 5, MONO_FAMILY).pack(side="left", padx=(2, 4))
        ttk.Combobox(e1, textvariable=self._strat_s1_days_var, values=tuple(str(i) for i in range(1, 11)), state="readonly", width=3, font=(FONT_FAMILY, 8)).pack(side="left")
        tk.Label(e1, text="日收线上", font=(FONT_FAMILY, 8), fg="#C7D3E3", bg="#0F1724").pack(side="left", padx=(2, 14))
        tk.Label(e1, text="S2 板块", font=(FONT_FAMILY, 8), fg="#C7D3E3", bg="#0F1724").pack(side="left")
        self._entry_with_return(e1, self._strat_s2_board_var, 11, FONT_FAMILY).pack(side="left", padx=(2, 4))
        ttk.Combobox(e1, textvariable=self._strat_s2_days_var, values=tuple(str(i) for i in range(1, 11)), state="readonly", width=3, font=(FONT_FAMILY, 8)).pack(side="left")
        tk.Label(e1, text="日净流入", font=(FONT_FAMILY, 8), fg="#C7D3E3", bg="#0F1724").pack(side="left", padx=(2, 0))

        e2 = tk.Frame(self._strat_edit_frame, bg="#0F1724")
        e2.pack(fill="x", pady=(1, 3))
        tk.Label(e2, text="S3 成交额≥", font=(FONT_FAMILY, 8), fg="#C7D3E3", bg="#0F1724").pack(side="left")
        self._entry_with_return(e2, self._strat_turnover_var, 6, MONO_FAMILY).pack(side="left", padx=(2, 3))
        tk.Label(e2, text="万亿  连续", font=(FONT_FAMILY, 8), fg="#C7D3E3", bg="#0F1724").pack(side="left")
        ttk.Combobox(e2, textvariable=self._strat_s3_days_var, values=tuple(str(i) for i in range(1, 11)), state="readonly", width=3, font=(FONT_FAMILY, 8)).pack(side="left", padx=(2, 3))
        tk.Label(e2, text="日  上涨口径", font=(FONT_FAMILY, 8), fg="#C7D3E3", bg="#0F1724").pack(side="left")
        self._strat_s3_up_box = ttk.Combobox(e2, textvariable=self._strat_s3_up_var, values=[l for _k, l in STRATEGY_S3_UP_OPTIONS], state="readonly", width=14, font=(FONT_FAMILY, 8))
        self._strat_s3_up_box.pack(side="left", padx=(2, 6))
        tk.Label(e2, text="放量口径", font=(FONT_FAMILY, 8), fg="#C7D3E3", bg="#0F1724").pack(side="left")
        self._strat_s3_vol_box = ttk.Combobox(e2, textvariable=self._strat_s3_vol_var, values=[l for _k, l in STRATEGY_S3_VOL_OPTIONS], state="readonly", width=20, font=(FONT_FAMILY, 8))
        self._strat_s3_vol_box.pack(side="left", padx=(2, 8))
        self._button(e2, "恢复默认", self._reset_strategy_params_default, kind="ghost", small=True, height=24).pack(side="right")
        self._button(e2, "保存并重算", self._save_strategy_params, kind="primary", small=True, height=24).pack(side="right", padx=(0, 5))

        self._strat_s1_var = tk.StringVar(value="S1 科创50均线：计算中…")
        self._strat_s2_var = tk.StringVar(value="S2 板块资金流：计算中…")
        self._strat_s3_var = tk.StringVar(value="S3 全A成交额：计算中…")
        self._strat_s1_lbl = tk.Label(sec1_body, textvariable=self._strat_s1_var, font=(FONT_FAMILY, 9, "bold"), fg="#C7D3E3", bg=UI_SUBTLE, anchor="w", padx=10)
        self._strat_s2_lbl = tk.Label(sec1_body, textvariable=self._strat_s2_var, font=(FONT_FAMILY, 9, "bold"), fg="#C7D3E3", bg=UI_SUBTLE, anchor="w", padx=10)
        self._strat_s3_lbl = tk.Label(sec1_body, textvariable=self._strat_s3_var, font=(FONT_FAMILY, 9, "bold"), fg="#C7D3E3", bg=UI_SUBTLE, anchor="w", padx=10)

        self._strat_add_advice_var = tk.StringVar(value="加仓建议：正在拉取条件数据…")
        self._strat_add_lbl = tk.Label(sec1_body, textvariable=self._strat_add_advice_var, font=(FONT_FAMILY, 11, "bold"), fg="#7CC4FF", bg=UI_SUBTLE, anchor="w", padx=10)
        self._strat_cut_advice_var = tk.StringVar(value="减仓提示：正在拉取条件数据…")
        self._strat_cut_lbl = tk.Label(sec1_body, textvariable=self._strat_cut_advice_var, font=(FONT_FAMILY, 10, "bold"), fg="#C7D3E3", bg=UI_SUBTLE, anchor="w", padx=10)

        # 规则与参数对照区（随区块一拉伸，充分利用加大后的占比）
        info_wrap = tk.Frame(sec1_body, bg="#0D131D", padx=8, pady=4, highlightthickness=1, highlightbackground=UI_BORDER)
        self._strat_info_wrap = info_wrap
        self._strat_info_text = tk.Text(
            info_wrap, wrap="word", font=(FONT_FAMILY, 8), fg="#AFC0D6", bg="#0D131D",
            relief="flat", bd=0, highlightthickness=0, cursor="arrow", height=6, padx=6, pady=4,
        )
        sb_info = ttk.Scrollbar(info_wrap, orient="vertical", command=self._strat_info_text.yview)
        self._strat_info_text.configure(yscrollcommand=sb_info.set)
        self._strat_info_text.pack(side="left", fill="both", expand=True)
        sb_info.pack(side="right", fill="y")
        self._strat_info_text.bind("<Key>", lambda _e: "break")

        # 依次 pack 区块一主体内容
        self._strat_s1_lbl.pack(fill="x", pady=(2, 2))
        self._strat_s2_lbl.pack(fill="x", pady=(0, 2))
        self._strat_s3_lbl.pack(fill="x", pady=(0, 3))
        self._strat_add_lbl.pack(fill="x", pady=(3, 3))
        self._strat_cut_lbl.pack(fill="x", pady=(0, 5))
        info_wrap.pack(fill="both", expand=True, padx=10, pady=(0, 8))

        self._render_strategy_alert_controls()
        self._refresh_strat_sec1_visibility()
        self._refresh_strategy_info_box()
        self.after(2000, lambda: self._strategy_alert_tick(force=False))
        self.after(3800, lambda: self._cs_tick(force=False))

        # ================= 区块二：添加预警与监控规则（占比较小，可独立折叠） =================
        # ================= 区块三：大盘情绪与板块拥挤度（插在中间，row=1） =================
        self._build_cs_section(parent)

        sec2 = tk.Frame(parent, bg=UI_BG)
        sec2.grid(row=2, column=0, sticky="nsew", padx=0, pady=0)
        self._strat_sec2_outer = sec2

        head2 = tk.Frame(sec2, bg="#162236", highlightthickness=1, highlightbackground=UI_BORDER, padx=10)
        head2.pack(fill="x", padx=10, pady=(4, 2))
        self._strat_sec2_fold_lbl = tk.Label(head2, text="", font=(FONT_FAMILY, 9, "bold"), fg="#B7C5D8", bg="#162236", cursor="hand2")
        self._strat_sec2_fold_lbl.pack(side="left", pady=5)
        self._strat_sec2_fold_lbl.bind("<Button-1>", lambda _e: self._toggle_alerts_sec2_fold())

        sec2_body = tk.Frame(sec2, bg=UI_BG)
        self._strat_sec2_body = sec2_body

        form = tk.Frame(sec2_body, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        form.pack(fill="x", padx=10, pady=(2, 3))
        r1 = tk.Frame(form, bg=UI_SUBTLE, padx=10)
        r1.pack(fill="x", pady=(6, 3))
        tk.Label(r1, text="代码", font=(FONT_FAMILY, 9, "bold"), fg=UI_TEXT, bg=UI_SUBTLE).pack(side="left")
        code_entry = tk.Entry(r1, textvariable=self.alert_code_var, width=9, font=(MONO_FAMILY, 10), fg=UI_TEXT, bg=UI_CARD, insertbackground=UI_PRIMARY, relief="flat", highlightthickness=1, highlightbackground=UI_BORDER, highlightcolor=UI_PRIMARY)
        code_entry.pack(side="left", padx=(6, 8), ipady=3)
        code_entry.bind("<Return>", lambda _e: self.add_alert_rule())

        self.alert_combo_box = ttk.Combobox(r1, textvariable=self.alert_combo_var, values=[], state="readonly", width=16, font=(FONT_FAMILY, 9), postcommand=self._update_alert_form_watchlist_choices)
        self.alert_combo_box.pack(side="left", padx=(0, 8))
        self.alert_combo_box.bind("<<ComboboxSelected>>", self._alert_on_combo_select)

        cond_box = ttk.Combobox(r1, textvariable=self.alert_cond_var, values=[l for _k, l in ALERT_CONDITIONS], state="readonly", width=16, font=(FONT_FAMILY, 9))
        cond_box.pack(side="left")
        cond_box.bind("<<ComboboxSelected>>", self._on_alert_cond_changed)

        val_entry = tk.Entry(r1, textvariable=self.alert_val_var, width=10, font=(MONO_FAMILY, 10), fg=UI_TEXT, bg=UI_CARD, insertbackground=UI_PRIMARY, relief="flat", highlightthickness=1, highlightbackground=UI_BORDER, highlightcolor=UI_PRIMARY)
        val_entry.pack(side="left", padx=(6, 4), ipady=3)
        val_entry.bind("<Return>", lambda _e: self.add_alert_rule())
        self._button(r1, "填现价", lambda: self._fill_alert_current_price(keep_existing=False, force_fill=True), kind="ghost", small=True, height=26).pack(side="left")
        self._button(r1, "添加预警", self.add_alert_rule, kind="primary", small=True, icon="star", height=27).pack(side="right")

        r2 = tk.Frame(form, bg=UI_SUBTLE, padx=10)
        r2.pack(fill="x", pady=(0, 5))
        tk.Checkbutton(
            r2, text="触发声音提醒", variable=self.alert_sound_var,
            font=(FONT_FAMILY, 8), fg="#C7D3E3", bg=UI_SUBTLE, selectcolor=UI_CARD,
            activebackground=UI_SUBTLE, activeforeground=UI_TEXT, bd=0, highlightthickness=0,
        ).pack(side="left")
        tk.Label(r2, text="单次提醒制：触发后自动暂停，可点“启用/暂停”重新布防", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_SUBTLE).pack(side="left", padx=(12, 0))
        tk.Label(r2, text="均线条件：数值栏填周期(如21) 或 短,长(如5,21)", font=(FONT_FAMILY, 8), fg="#7CC4FF", bg=UI_SUBTLE).pack(side="right")

        tk.Label(sec2_body, textvariable=self.alert_status_var, font=(FONT_FAMILY, 8), fg="#7CC4FF", bg=UI_BG, anchor="w", justify="left").pack(fill="x", padx=12, pady=(0, 3))

        rules_card = tk.Frame(sec2_body, bg=UI_BG)
        rules_card.pack(fill="both", expand=True, padx=10, pady=(0, 3))
        bar = tk.Frame(rules_card, bg=UI_BG)
        bar.pack(fill="x", pady=(1, 4))
        tk.Label(bar, text="监控规则（双击暂停/启用）", font=(FONT_FAMILY, 9, "bold"), fg=UI_TEXT, bg=UI_BG).pack(side="left")
        self._button(bar, "清空已触发", self._clear_triggered_alerts, kind="ghost", small=True, height=25).pack(side="right")
        self._button(bar, "删除选中", self._delete_selected_alerts, kind="danger", small=True, height=25).pack(side="right", padx=(0, 5))
        self._button(bar, "启用/暂停", self._toggle_selected_alerts, kind="secondary", small=True, height=25).pack(side="right", padx=(0, 5))
        self._button(bar, "立即检测", self._manual_check_all_alerts, kind="secondary", small=True, height=25).pack(side="right", padx=(0, 5))

        cols = ["status", "name", "cond", "price", "change_pct", "time"]
        heads = ["状态", "名称", "预警条件", "当前价", "当前涨跌", "触发时间"]
        ws_ = [88, 130, 175, 90, 90, 105]
        self.alert_tree = self._pro_tree(rules_card, cols, heads, ws_)
        self.alert_tree.tag_configure("st_active", foreground="#D5E0F0")
        self.alert_tree.tag_configure("st_triggered", foreground="#FF6B7E", background="#251722")
        self.alert_tree.tag_configure("st_paused", foreground="#6C7A90")
        self.alert_tree.bind("<Double-1>", lambda _e: self._toggle_selected_alerts())
        self.alert_tree.bind("<Delete>", lambda _e: self._delete_selected_alerts())

        log_card = tk.Frame(sec2_body, bg=UI_BG, padx=10)
        log_card.pack(fill="x", pady=(0, 6))
        tk.Label(log_card, text="触发记录（最近 50 条）", font=(FONT_FAMILY, 8, "bold"), fg=UI_MUTED, bg=UI_BG, anchor="w").pack(fill="x")
        lt = tk.Text(log_card, height=3, wrap="none", font=(FONT_FAMILY, 8), fg="#C7D3E3", bg="#0D131D", relief="flat", highlightthickness=1, highlightbackground=UI_BORDER, state="disabled", padx=8, pady=3)
        lt.pack(fill="x", pady=(2, 0))
        self.alert_log_text = lt
        self._render_alert_log()
        self._render_alerts_table()
        self._refresh_strat_sec2_visibility()

    def _refresh_strat_sec1_visibility(self) -> None:
        root = getattr(self, "_alerts_root_frame", None)
        if root is not None and root.winfo_exists():
            root.rowconfigure(0, weight=3 if self._strat_sec1_open else 0, minsize=36)
        if self._strat_sec1_open:
            self._strat_sec1_body.pack(fill="both", expand=True, padx=10, pady=(0, 2))
            self._strat_sec1_fold_lbl.configure(text="▼ 策略加减仓预警（S1/S2/S3 组合 · 点击标题折叠）")
        else:
            self._strat_sec1_body.pack_forget()
            self._strat_sec1_fold_lbl.configure(text="▶ 策略加减仓预警（已折叠 · 点击标题展开）")

    def _refresh_strat_sec2_visibility(self) -> None:
        root = getattr(self, "_alerts_root_frame", None)
        if root is not None and root.winfo_exists():
            root.rowconfigure(2, weight=2 if self._strat_sec2_open else 0, minsize=36)
        if self._strat_sec2_open:
            self._strat_sec2_body.pack(fill="both", expand=True)
            self._strat_sec2_fold_lbl.configure(text="▼ 添加预警与监控规则（占比小 · 点击标题折叠）")
        else:
            self._strat_sec2_body.pack_forget()
            self._strat_sec2_fold_lbl.configure(text="▶ 添加预警与监控规则（已折叠 · 点击标题展开）")

    def _toggle_alerts_sec1_fold(self) -> None:
        self._strat_sec1_open = not self._strat_sec1_open
        prefs = self._load_ui_prefs() if hasattr(self, "_load_ui_prefs") else {}
        prefs["alerts_sec1_open"] = self._strat_sec1_open
        self._save_ui_prefs(prefs) if hasattr(self, "_save_ui_prefs") else None
        self._refresh_strat_sec1_visibility()

    def _toggle_alerts_sec2_fold(self) -> None:
        self._strat_sec2_open = not self._strat_sec2_open
        prefs = self._load_ui_prefs() if hasattr(self, "_load_ui_prefs") else {}
        prefs["alerts_sec2_open"] = self._strat_sec2_open
        self._save_ui_prefs(prefs) if hasattr(self, "_save_ui_prefs") else None
        self._refresh_strat_sec2_visibility()

    def _refresh_strategy_info_box(self) -> None:
        box = getattr(self, "_strat_info_text", None)
        if box is None or not box.winfo_exists():
            return
        sp = self._strategy_alert_prefs()
        up_l = STRATEGY_S3_UP_MAP.get(sp["s3_up_mode"], sp["s3_up_mode"])
        vol_l = STRATEGY_S3_VOL_MAP.get(sp["s3_vol_mode"], sp["s3_vol_mode"])
        lines = [
            "【当前生效规则参数】",
            f"  S1：科创50 连续 {sp['s1_days']} 天收盘在 MA{sp['s1_period']} 上方。",
            f"  S2：{sp['s2_board']} 板块主力连续 {sp['s2_days']} 天净流入。",
            f"  S3：全A成交额 ≥ {sp['turnover_wan']:g} 万亿 · {up_l} · {vol_l} · 连续 {sp['s3_days']} 天。",
            f"  减仓参考（C1/C2）：科创50连续2日收在MA{sp['s1_period']}下方 或 {sp['s2_board']}主力连续2日净流出。",
            "",
            "【加仓组合判定规则】",
            "  S1 + S2 + S3 → 512100、159327 两个都可加仓",
            "  S1 + S2（量能未回）→ 159327 可加仓     S1 + S3（资金未转正）→ 512100 可加仓",
            "  S2 + S3（科创50未收回长线）→ 偏 512100，159327 不加或只加零头",
        ]
        d = getattr(self, "_strat_alert_last_data", None)
        if isinstance(d, dict) and d.get("ok"):
            lines.extend(["", f"【最新判定】{d.get('add_text', '--')}"])
        try:
            box.configure(state="normal")
            box.delete("1.0", "end")
            box.insert("1.0", "\n".join(lines))
            box.configure(state="disabled")
        except tk.TclError:
            pass

    def _update_alert_form_watchlist_choices(self) -> None:
        if not hasattr(self, "alert_combo_box") or not self.alert_combo_box.winfo_exists():
            return
        values = []
        mapping = {}
        for sid in self.watchlist:
            q = self.stocks.get(sid)
            label = f"{q.name} ({q.symbol})" if q else sid
            values.append(label)
            mapping[label] = sid
        self._alert_combo_map = mapping
        self.alert_combo_box.configure(values=values)


    def _alert_on_combo_select(self, _event=None) -> None:
        sid = self._alert_combo_map.get(self.alert_combo_var.get())
        if sid:
            self.alert_code_var.set(sid.split(".", 1)[1])
            self._fill_alert_current_price(keep_existing=False)


    def _lookup_alert_quote_sync(self, code_text: str):
        code_text = code_text.strip()
        combo_sid = self._alert_combo_map.get(self.alert_combo_var.get()) if self.alert_combo_var.get() else None
        if combo_sid:
            return combo_sid, self.stocks.get(combo_sid)
        if not code_text:
            return "", None
        if code_text in self.stocks:
            return code_text, self.stocks[code_text]
        for sid, q in self.stocks.items():
            if q.symbol == code_text and (sid in self.watchlist):
                return sid, q
        from stock_client import candidate_secids
        cands = candidate_secids(code_text)
        for c in cands:
            if c in self.stocks:
                return c, self.stocks[c]
        return (cands[0] if cands else ""), None


    def _fill_alert_current_price(self, keep_existing: bool = False, force_fill: bool = False) -> None:
        cond_key = ALERT_COND_LABEL_TO_KEY.get(self.alert_cond_var.get(), "price_above")
        if cond_key.startswith("ma_price_"):
            self.alert_val_var.set("21")
            return
        if cond_key in ("ma_gold_cross", "ma_dead_cross"):
            self.alert_val_var.set("5,21")
            return
        if keep_existing and self.alert_val_var.get().strip():
            return
        secid, q = self._lookup_alert_quote_sync(self.alert_code_var.get())
        if q is not None and (q.price is not None):
            val = q.change_percent if cond_key.startswith("pct") else q.price
            if val is not None:
                self.alert_val_var.set(f"{val:.3f}".rstrip("0").rstrip("."))
            return
        if not secid:
            if force_fill:
                self._toast("请先输入股票代码或从自选下拉选择")
            return
        import stock_client

        def worker():
            try:
                qs = stock_client._fetch_tencent_quotes([secid], 5)
            except Exception:
                qs = {}
            if self.closed:
                return
            try:
                self.after(0, lambda: self._on_alert_ref_price(secid, qs.get(secid)))
            except tk.TclError:
                pass

        threading.Thread(target=worker, daemon=True).start()


    def _on_alert_ref_price(self, secid: str, q) -> None:
        cond_key = ALERT_COND_LABEL_TO_KEY.get(self.alert_cond_var.get(), "price_above")
        if cond_key.startswith("ma_"):
            return
        if q is None or q.price is None:
            self.alert_status_var.set(f"未能获取 {secid} 的参考现价，请手动输入目标数值。")
            return
        self.stocks.setdefault(secid, q)
        val = q.change_percent if cond_key.startswith("pct") else q.price
        if val is not None:
            self.alert_val_var.set(f"{val:.3f}".rstrip("0").rstrip("."))


    def add_alert_rule(self) -> None:
        code_text = self.alert_code_var.get().strip()
        cond_key = ALERT_COND_LABEL_TO_KEY.get(self.alert_cond_var.get(), "price_above")
        raw_val = self.alert_val_var.get().strip()
        value2 = None

        if cond_key in ("ma_gold_cross", "ma_dead_cross"):
            pair = _parse_ma_pair_text(raw_val)
            if pair is None:
                self._toast("均线金叉/死叉请填「短周期,长周期」，如 5,21（2~610 且两周期不同）")
                self.alert_status_var.set("数值格式无效：均线金叉/死叉请填两个周期，用逗号分隔，如 5,21。")
                return
            value, value2 = pair
        elif cond_key.startswith("ma_price_"):
            period = _parse_ma_single_period_text(raw_val)
            if period is None:
                self._toast("均线周期请输入 2~610 的整数天数，如 21")
                self.alert_status_var.set("均线周期无效：请输入 2~610 之间的整数（如 5、10、20、21、34、55、60、120、250、610）。")
                return
            value = period
        else:
            try:
                value = float(raw_val)
                if value <= 0:
                    raise ValueError
            except ValueError:
                self._toast("请输入大于 0 的有效预警数值")
                self.alert_status_var.set("数值无效：请输入大于 0 的目标价格或涨跌幅百分比。")
                return

        secid, q = self._lookup_alert_quote_sync(code_text)
        if secid and q is not None:
            self._append_alert_rule(secid, q.name, cond_key, value, value2)
            return

        from stock_client import candidate_secids
        cands = candidate_secids(code_text) if code_text else []
        if not cands:
            self._toast("请输入有效的股票/ETF代码（如 600519）")
            return
        self.alert_status_var.set(f"正在验证代码 {code_text} …")

        import stock_client

        def worker():
            try:
                qs = stock_client._fetch_tencent_quotes(cands[:2], 5)
            except Exception:
                qs = {}
            if self.closed:
                return
            try:
                self.after(0, lambda: self._on_alert_code_verified(cands, qs, cond_key, value, value2))
            except tk.TclError:
                pass

        threading.Thread(target=worker, daemon=True).start()


    def _on_alert_code_verified(self, cands: list, qs: dict, cond_key: str, value: float, value2=None) -> None:
        found = next((c for c in cands if c in qs and qs[c].price is not None), None)
        if found is None:
            self.alert_status_var.set("未查询到该代码的有效行情，请检查代码是否正确（A股6位数字，如 600519）。")
            self._toast("代码验证失败，未添加预警")
            return
        self.stocks[found] = qs[found]
        self._append_alert_rule(found, qs[found].name, cond_key, value, value2)


    def _append_alert_rule(self, secid: str, name: str, cond_key: str, value: float, value2=None) -> None:
        for r in self.alert_rules:
            same_v2 = (r.get("value2") or 0) == (value2 or 0)
            if r["secid"] == secid and r["cond"] == cond_key and abs(r["value"] - value) < 1e-6 and same_v2 and r["enabled"] and not r["triggered"]:
                self._toast("相同条件的预警已在监控中")
                return
        rule = {
            "id": f"a_{int(time.time() * 1000)}_{len(self.alert_rules)}",
            "secid": secid, "name": name, "cond": cond_key, "value": round(float(value), 4),
            "enabled": True, "triggered": False, "triggered_at": "",
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        if value2 is not None:
            rule["value2"] = round(float(value2), 4)
        q = self.stocks.get(secid)
        if q is not None:
            rule["_last_price"] = q.price
            rule["_last_pct"] = q.change_percent
        self.alert_rules.insert(0, rule)
        self._save_alerts()
        self._render_alerts_table()
        self._update_alert_badge()
        cond_text = self._fmt_alert_cond(cond_key, value, value2)
        is_ma = cond_key.startswith("ma_")
        self.alert_status_var.set(
            f"已添加监控：{name}（{secid}） {cond_text}，每 5 秒自动检查。" + ("均线按已收盘K线叠加最新实时价计算。" if is_ma else "")
        )
        self._toast(f"已添加预警：{name} {cond_text}")
        self._check_alerts_now()


    def _fmt_alert_cond(self, cond_key: str, value: float, value2=None) -> str:
        if cond_key == "ma_price_cross_up":
            return f"股价上穿 MA{int(round(value))}"
        if cond_key == "ma_price_cross_down":
            return f"股价下穿 MA{int(round(value))}"
        if cond_key == "ma_price_above":
            return f"股价高于 MA{int(round(value))}"
        if cond_key == "ma_price_below":
            return f"股价低于 MA{int(round(value))}"
        if cond_key == "ma_gold_cross":
            l_txt = int(round(value2)) if value2 else 21
            return f"均线金叉 MA{int(round(value))}/MA{l_txt}"
        if cond_key == "ma_dead_cross":
            l_txt = int(round(value2)) if value2 else 21
            return f"均线死叉 MA{int(round(value))}/MA{l_txt}"
        num = f"{value:.3f}".rstrip("0").rstrip(".")
        suffix = "%" if cond_key.startswith("pct") else ""
        op_map = {"price_above": "价格 ≥", "price_below": "价格 ≤", "pct_above": "涨幅 ≥", "pct_below": "跌幅 ≤"}
        return f"{op_map.get(cond_key, cond_key)} {num}{suffix}"


    def _render_alerts_table(self) -> None:
        if not hasattr(self, "alert_tree") or not self.alert_tree.winfo_exists():
            return
        tree = self.alert_tree
        prev = set(tree.selection())
        for iid in tree.get_children():
            tree.delete(iid)
        for r in self.alert_rules:
            if r["triggered"]:
                st_text, tag = "已触发", "st_triggered"
            elif r["enabled"]:
                st_text, tag = "监控中", "st_active"
            else:
                st_text, tag = "已暂停", "st_paused"
            price = r.get("_last_price")
            pct = r.get("_last_pct")
            tree.insert("", "end", iid=r["id"], values=(
                st_text, r["name"], self._fmt_alert_cond(r["cond"], r["value"], r.get("value2")),
                format_price(price), format_percent(pct), r.get("triggered_at") or "—",
            ), tags=(tag,))
        valid = [iid for iid in prev if tree.exists(iid)]
        if valid:
            tree.selection_set(valid)


    def _selected_alert_ids(self) -> list[str]:
        return list(self.alert_tree.selection()) if hasattr(self, "alert_tree") else []


    def _toggle_selected_alerts(self) -> None:
        ids = set(self._selected_alert_ids())
        if not ids:
            self._toast("请先选中一条预警规则")
            return
        for r in self.alert_rules:
            if r["id"] in ids:
                if r["enabled"] and not r["triggered"]:
                    r["enabled"] = False
                else:
                    r["enabled"] = True
                    r["triggered"] = False
                    r["triggered_at"] = ""
        self._save_alerts()
        self._render_alerts_table()
        self._update_alert_badge()
        self._check_alerts_now()


    def _delete_selected_alerts(self) -> None:
        ids = set(self._selected_alert_ids())
        if not ids:
            self._toast("请先选中要删除的预警规则")
            return
        self.alert_rules = [r for r in self.alert_rules if r["id"] not in ids]
        self._save_alerts()
        self._render_alerts_table()
        self._update_alert_badge()


    def _clear_triggered_alerts(self) -> None:
        before = len(self.alert_rules)
        self.alert_rules = [r for r in self.alert_rules if not r["triggered"]]
        removed = before - len(self.alert_rules)
        self._save_alerts()
        self._render_alerts_table()
        self._update_alert_badge()
        self._toast(f"已清除 {removed} 条已触发规则" if removed else "当前没有已触发的规则")


    def _render_alert_log(self) -> None:
        lt = getattr(self, "alert_log_text", None)
        if lt is None or not lt.winfo_exists():
            return
        lt.configure(state="normal")
        lt.delete("1.0", "end")
        text = "\n".join(self._alert_history[-20:][::-1]) if self._alert_history else "暂无触发记录。添加预警后，一旦价格/涨跌幅达到设定条件将在此记录并声音提醒。"
        lt.insert("1.0", text)
        lt.configure(state="disabled")


    # ---------- 策略加减仓预警控制与执行（后台拉数，主线程只刷新标签与记录） ----------
    def _init_strategy_alert_ui_state(self) -> None:
        sp = self._strategy_alert_prefs()
        self._strat_turnover_var = tk.StringVar(value=f"{float(sp['turnover_wan']):g}")
        self._strat_s1_period_var = tk.StringVar(value=str(sp["s1_period"]))
        self._strat_s1_days_var = tk.StringVar(value=str(sp["s1_days"]))
        self._strat_s2_board_var = tk.StringVar(value=str(sp["s2_board"]))
        self._strat_s2_days_var = tk.StringVar(value=str(sp["s2_days"]))
        self._strat_s3_days_var = tk.StringVar(value=str(sp["s3_days"]))
        self._strat_s3_up_var = tk.StringVar(value=STRATEGY_S3_UP_MAP[sp["s3_up_mode"]])
        self._strat_s3_vol_var = tk.StringVar(value=STRATEGY_S3_VOL_MAP[sp["s3_vol_mode"]])
        self._strat_muted_var = tk.BooleanVar(value=bool(sp.get("muted", True)))
        self._strat_alert_running = False
        self._strat_alert_last_mono = 0.0
        self._strat_alert_last_data = None
        self._strat_alert_result_box = None
        self._strat_edit_open = False
        self._strat_alert_fast_retry = False
        self.after(800, self._strategy_alert_collect_loop)

    def _strategy_alert_prefs(self) -> dict:
        prefs = self._load_ui_prefs() if hasattr(self, "_load_ui_prefs") else {}
        saved = prefs.get("strategy_alerts") if isinstance(prefs.get("strategy_alerts"), dict) else {}
        return clean_strategy_params(saved)

    def _save_strategy_alert_prefs(self, sp: dict) -> None:
        prefs = self._load_ui_prefs() if hasattr(self, "_load_ui_prefs") else {}
        prefs["strategy_alerts"] = dict(sp)
        self._save_ui_prefs(prefs) if hasattr(self, "_save_ui_prefs") else None

    def _render_strategy_alert_controls(self) -> None:
        sp = self._strategy_alert_prefs()
        if getattr(self, "_strat_add_btn", None) is not None:
            on = bool(sp.get("add_on", True))
            self._strat_add_btn.configure(
                text="加仓预警：已开启（点我关闭）" if on else "加仓预警：已关闭（点我开启）",
                bg="#1D4E89" if on else "#222D3E", fg="#FFFFFF" if on else "#8E9EB5",
                activebackground="#2664AC" if on else "#2C3A50", activeforeground="#FFFFFF",
            )
        if getattr(self, "_strat_cut_btn", None) is not None:
            on = bool(sp.get("cut_on", True))
            self._strat_cut_btn.configure(
                text="减仓预警：已开启（点我关闭）" if on else "减仓预警：已关闭（点我开启）",
                bg="#7A2E3D" if on else "#222D3E", fg="#FFFFFF" if on else "#8E9EB5",
                activebackground="#93394B" if on else "#2C3A50", activeforeground="#FFFFFF",
            )

    def _toggle_strategy_alert(self, kind: str) -> None:
        sp = self._strategy_alert_prefs()
        key = "add_on" if kind == "add" else "cut_on"
        sp[key] = not bool(sp.get(key, True))
        self._save_strategy_alert_prefs(sp)
        self._render_strategy_alert_controls()
        if sp[key]:
            self._toast(("加仓预警" if kind == "add" else "减仓预警") + "已开启")
            self._strategy_alert_tick(force=True)
        else:
            self._toast(("加仓预警" if kind == "add" else "减仓预警") + "已关闭")
            if hasattr(self, "_strat_status_var"):
                self._strat_status_var.set(f"{datetime.now().strftime('%H:%M:%S')} · " + (f"加仓预警已关闭" if kind == "add" else "减仓预警已关闭"))

    def _on_strategy_muted_changed(self) -> None:
        sp = self._strategy_alert_prefs()
        sp["muted"] = bool(self._strat_muted_var.get())
        self._save_strategy_alert_prefs(sp)

    def _on_strategy_turnover_changed(self, _event=None):
        return self._save_strategy_params()

    def _entry_with_return(self, parent, var, width: int, font_family: str):
        e = tk.Entry(parent, textvariable=var, width=width, font=(font_family, 9), fg=UI_TEXT, bg=UI_CARD, insertbackground=UI_PRIMARY, relief="flat", highlightthickness=1, highlightbackground=UI_BORDER)
        e.bind("<Return>", self._save_strategy_params)
        return e

    def _toggle_strategy_edit_panel(self) -> None:
        if not hasattr(self, "_strat_edit_frame"):
            return
        if not self._strat_sec1_open:
            self._strat_sec1_open = True
            self._refresh_strat_sec1_visibility()
        self._strat_edit_open = not self._strat_edit_open
        if self._strat_edit_open:
            for wdg in (self._strat_s1_lbl, self._strat_s2_lbl, self._strat_s3_lbl, self._strat_add_lbl, self._strat_cut_lbl, self._strat_info_wrap):
                wdg.pack_forget()
            self._strat_edit_frame.pack(fill="x", padx=10, pady=(2, 5))
            self._strat_s1_lbl.pack(fill="x", pady=(2, 2))
            self._strat_s2_lbl.pack(fill="x", pady=(0, 2))
            self._strat_s3_lbl.pack(fill="x", pady=(0, 3))
            self._strat_add_lbl.pack(fill="x", pady=(3, 3))
            self._strat_cut_lbl.pack(fill="x", pady=(0, 5))
            self._strat_info_wrap.pack(fill="both", expand=True, padx=10, pady=(0, 8))
            self._strat_edit_btn.configure(text="收起参数 ▴")
        else:
            self._strat_edit_frame.pack_forget()
            self._strat_edit_btn.configure(text="修改参数 ▾")

    def _save_strategy_params(self, _event=None):
        try:
            raw = self._strategy_alert_prefs()
            tw = float(str(self._strat_turnover_var.get()).strip())
            p1 = int(round(float(str(self._strat_s1_period_var.get()).strip())))
            d1 = int(round(float(str(self._strat_s1_days_var.get()).strip())))
            d2 = int(round(float(str(self._strat_s2_days_var.get()).strip())))
            d3 = int(round(float(str(self._strat_s3_days_var.get()).strip())))
            if not 0.1 <= tw <= 30.0 or not 20 <= p1 <= 1500 or not (1 <= d1 <= 10 and 1 <= d2 <= 10 and 1 <= d3 <= 10):
                raise ValueError
        except (ValueError, tk.TclError):
            self._toast("参数超出范围：成交额0.1~30万亿，均线20~1500，天数1~10")
            return "break"
        up_key = _STRATEGY_S3_UP_REV.get(self._strat_s3_up_var.get(), "sh_up")
        vol_key = _STRATEGY_S3_VOL_REV.get(self._strat_s3_vol_var.get(), "vs_prev")
        raw.update({
            "turnover_wan": tw, "s1_period": p1, "s1_days": d1,
            "s2_board": self._strat_s2_board_var.get().strip() or "半导体设备", "s2_days": d2,
            "s3_days": d3, "s3_up_mode": up_key, "s3_vol_mode": vol_key,
        })
        sp = clean_strategy_params(raw)
        self._save_strategy_alert_prefs(sp)
        # 同步输入框为标准值
        self._strat_turnover_var.set(f"{float(sp['turnover_wan']):g}")
        self._strat_s1_period_var.set(str(sp["s1_period"]))
        self._strat_s1_days_var.set(str(sp["s1_days"]))
        self._strat_s2_days_var.set(str(sp["s2_days"]))
        self._strat_s3_days_var.set(str(sp["s3_days"]))
        self._strat_s2_board_var.set(sp["s2_board"])
        if hasattr(self, "_strat_status_var"):
            self._strat_status_var.set("参数已保存，正在按新参数计算…")
        self._toast("策略参数已保存，立即按新参数重算")
        self._strategy_alert_tick(force=True)
        return "break"

    def _reset_strategy_params_default(self) -> None:
        d = STRATEGY_ALERT_DEFAULTS
        self._strat_turnover_var.set(f"{d['turnover_wan']:g}")
        self._strat_s1_period_var.set(str(d["s1_period"]))
        self._strat_s1_days_var.set(str(d["s1_days"]))
        self._strat_s2_board_var.set(d["s2_board"])
        self._strat_s2_days_var.set(str(d["s2_days"]))
        self._strat_s3_days_var.set(str(d["s3_days"]))
        self._strat_s3_up_var.set(STRATEGY_S3_UP_MAP[d["s3_up_mode"]])
        self._strat_s3_vol_var.set(STRATEGY_S3_VOL_MAP[d["s3_vol_mode"]])
        return self._save_strategy_params()

    def _strategy_alert_collect_loop(self) -> None:
        if getattr(self, "closed", False):
            return
        self._collect_strategy_alert_result()
        self._collect_cs_result()
        try:
            self.after(800, self._strategy_alert_collect_loop)
        except (tk.TclError, RuntimeError):
            pass

    def _collect_strategy_alert_result(self) -> None:
        box = getattr(self, "_strat_alert_result_box", None)
        if box is not None:
            self._strat_alert_result_box = None
            res, sp = box
            self._finish_strategy_alert_check(res, sp)

    def _strategy_alert_tick(self, force: bool = False) -> None:
        if getattr(self, "closed", False):
            return
        self._collect_strategy_alert_result()
        if getattr(self, "_strat_alert_running", False):
            return
        sp = self._strategy_alert_prefs()
        if not sp.get("add_on") and not sp.get("cut_on") and not force:
            if hasattr(self, "_strat_status_var"):
                self._strat_status_var.set(f"{datetime.now().strftime('%H:%M:%S')} · 策略预警已手动关闭")
            return
        now = time.monotonic()
        interval = 15 if getattr(self, "_strat_alert_fast_retry", False) else 55
        if not force and now - getattr(self, "_strat_alert_last_mono", 0.0) < interval:
            return
        self._strat_alert_last_mono = now
        self._strat_alert_running = True
        if hasattr(self, "_strat_status_var"):
            self._strat_status_var.set("正在按当前参数计算 S1均线 / S2资金流 / S3成交额…")

        def worker():
            try:
                res = evaluate_strategy_signals(params=sp, timeout=8.0)
            except Exception as exc:
                res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            try:
                self._strat_alert_result_box = (res, sp)
            finally:
                self._strat_alert_running = False

        threading.Thread(target=worker, daemon=True).start()

    def _finish_strategy_alert_check(self, res: dict, sp: dict) -> None:
        self._strat_alert_running = False
        if getattr(self, "closed", False):
            return
        if not isinstance(res, dict) or not res.get("ok"):
            if hasattr(self, "_strat_status_var"):
                msg = (res or {}).get("error", "未知错误") if isinstance(res, dict) else "未知错误"
                self._strat_status_var.set(f"{datetime.now().strftime('%H:%M:%S')} · 数据拉取失败：{str(msg)[:40]}")
            return

        self._strat_alert_last_data = res
        for var, key, lbl in (
            (getattr(self, "_strat_s1_var", None), "s1", getattr(self, "_strat_s1_lbl", None)),
            (getattr(self, "_strat_s2_var", None), "s2", getattr(self, "_strat_s2_lbl", None)),
            (getattr(self, "_strat_s3_var", None), "s3", getattr(self, "_strat_s3_lbl", None)),
        ):
            info = res.get(key) or {}
            if var is not None:
                var.set(info.get("text", "--"))
            if lbl is not None:
                fg = "#FF7585" if info.get("ok") is True else ("#C7D3E3" if info.get("known") else "#F5B544")
                lbl.configure(fg=fg)

        cur_sp = self._strategy_alert_prefs()
        add_text = res.get("add_text", "")
        if cur_sp.get("add_on"):
            self._strat_add_advice_var.set("【加仓预警】 " + add_text)
        else:
            self._strat_add_advice_var.set("【加仓预警已关闭】 " + add_text)
        self._strat_add_lbl.configure(fg="#FF7585" if (res.get("add_key") and cur_sp.get("add_on")) else "#7CC4FF")

        cut_text = res.get("cut_text", "")
        if cur_sp.get("cut_on"):
            self._strat_cut_advice_var.set("【减仓提示】 " + cut_text)
        else:
            self._strat_cut_advice_var.set("【减仓预警已关闭】 " + cut_text)
        self._strat_cut_lbl.configure(fg="#14C88A" if (res.get("cut_key") and cur_sp.get("cut_on")) else "#C7D3E3")

        now_str = datetime.now().strftime("%H:%M:%S")
        unk = int(res.get("unknown_cnt") or 0)
        self._strat_alert_fast_retry = bool(unk > 0)
        if unk:
            self._strat_status_var.set(f"已更新 {now_str} · 有 {unk} 项数据源暂未响应（黄色项），15秒后自动补刷")
        else:
            self._strat_status_var.set(f"已更新 {now_str} · 全部数据源正常 · 每约60秒自动检测")
        try:
            self._refresh_strategy_info_box()
        except Exception:
            pass
        self._render_strategy_alert_controls()

        today_str = datetime.now().strftime("%Y-%m-%d")
        sp_save = self._strategy_alert_prefs()
        changed_prefs = False
        history_added = False
        fired_msgs = []
        play_sound = False

        if sp_save.get("add_on") and res.get("add_key"):
            sig = f"{today_str}:add:{res['add_key']}"
            if sig != sp_save.get("last_add_sig"):
                sp_save["last_add_sig"] = sig
                changed_prefs = True
                msg = f"[{datetime.now().strftime('%m-%d %H:%M:%S')}] 【加仓预警】{res['add_text']}"
                self._alert_history.append(msg)
                history_added = True
                fired_msgs.append("加仓预警：" + res["add_text"])
                if not sp_save.get("muted", True) and self.alert_sound_var.get():
                    play_sound = True

        if sp_save.get("cut_on") and res.get("cut_key"):
            sig = f"{today_str}:cut:{res['cut_key']}"
            if sig != sp_save.get("last_cut_sig"):
                sp_save["last_cut_sig"] = sig
                changed_prefs = True
                msg = f"[{datetime.now().strftime('%m-%d %H:%M:%S')}] 【减仓预警】{res['cut_text']}"
                self._alert_history.append(msg)
                history_added = True
                fired_msgs.append("减仓预警：" + res["cut_text"])
                if not sp_save.get("muted", True) and self.alert_sound_var.get():
                    play_sound = True

        if changed_prefs:
            self._save_strategy_alert_prefs(sp_save)
        if history_added:
            self._alert_history = self._alert_history[-50:]
            try:
                self._save_alerts()
            except Exception:
                pass
            if hasattr(self, "_render_alert_log"):
                self._render_alert_log()
            if hasattr(self, "alert_status_var"):
                self.alert_status_var.set("最新触发：" + fired_msgs[0])
        if fired_msgs:
            self._toast("；".join(fired_msgs)[:140])
        if play_sound:
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            except Exception:
                pass

    # ---------- 大盘情绪温度与自选板块拥挤度（UI与后台调度） ----------
    def _cs_prefs(self) -> dict:
        prefs = self._load_ui_prefs() if hasattr(self, "_load_ui_prefs") else {}
        raw = prefs.get("cs_sentiment") if isinstance(prefs.get("cs_sentiment"), dict) else {}
        return clean_cs_prefs(raw)

    def _save_cs_prefs(self, sp: dict) -> None:
        prefs = self._load_ui_prefs() if hasattr(self, "_load_ui_prefs") else {}
        prefs["cs_sentiment"] = clean_cs_prefs(sp)
        self._save_ui_prefs(prefs) if hasattr(self, "_save_ui_prefs") else None

    def _build_cs_section(self, parent: tk.Frame) -> None:
        sp = self._cs_prefs()
        self._cs_running = False
        self._cs_last_mono = 0.0
        self._cs_result_box = None
        self._cs_last_data = None
        self._cs_low_var = tk.StringVar(value=f"{sp['low_threshold']:g}")
        self._cs_th_var = tk.StringVar(value=f"{sp['crowd_threshold']:g}")
        self._cs_muted_var = tk.BooleanVar(value=bool(sp["muted"]))
        self._cs_add_board_var = tk.StringVar()

        sec = tk.Frame(parent, bg=UI_BG)
        sec.grid(row=1, column=0, sticky="nsew", padx=0, pady=0)
        self._cs_sec_outer = sec

        # 标题栏：只放折叠标题 + 刷新按钮，保持干净
        head = tk.Frame(sec, bg="#142A2B", highlightthickness=1, highlightbackground="#24504E", padx=10)
        head.pack(fill="x", padx=10, pady=(4, 2))
        self._cs_fold_lbl = tk.Label(head, text="", font=(FONT_FAMILY, 9, "bold"), fg="#4CD2D0", bg="#142A2B", cursor="hand2")
        self._cs_fold_lbl.pack(side="left", pady=5)
        self._cs_fold_lbl.bind("<Button-1>", lambda _e: self._toggle_cs_section())
        self._button(head, "刷新情绪/拥挤度", lambda: self._cs_tick(force=True), kind="secondary", small=True, height=25).pack(side="right", padx=(4, 0), pady=3)

        body = tk.Frame(sec, bg="#122024", highlightthickness=1, highlightbackground="#24504E")
        self._cs_sec_body = body

        # 第一行：预警开关 + 静音 + 状态文字
        ctrl = tk.Frame(body, bg="#122024", padx=10)
        ctrl.pack(fill="x", pady=(6, 3))
        self._cs_senti_btn = tk.Button(ctrl, text="", command=lambda: self._toggle_cs_switch("senti_on"), relief="flat", bd=0, cursor="hand2", font=(FONT_FAMILY, 8, "bold"), padx=10, pady=3)
        self._cs_senti_btn.pack(side="left", padx=(0, 6))
        self._cs_crowd_btn = tk.Button(ctrl, text="", command=lambda: self._toggle_cs_switch("crowd_on"), relief="flat", bd=0, cursor="hand2", font=(FONT_FAMILY, 8, "bold"), padx=10, pady=3)
        self._cs_crowd_btn.pack(side="left", padx=(0, 8))
        tk.Checkbutton(
            ctrl, text="静音(只记触发记录不响铃)", variable=self._cs_muted_var, command=self._on_cs_muted_changed,
            font=(FONT_FAMILY, 8), fg="#C7D3E3", bg="#122024", selectcolor=UI_CARD,
            activebackground="#122024", activeforeground=UI_TEXT, bd=0, highlightthickness=0,
        ).pack(side="left")
        self._cs_status_var = tk.StringVar(value="准备中（冰点≤20易反弹 · 拥挤≥85防变盘）")
        tk.Label(ctrl, textvariable=self._cs_status_var, font=(FONT_FAMILY, 8), fg="#7CC4FF", bg="#122024").pack(side="right")

        # 第二行：阈值设置栏（标签在前、输入框在后，清晰从左往右读）
        param_bar = tk.Frame(body, bg="#16262B", padx=10, pady=4)
        param_bar.pack(fill="x", padx=10, pady=(0, 4))
        tk.Label(param_bar, text="预警阈值设置：", font=(FONT_FAMILY, 9, "bold"), fg="#4CD2D0", bg="#16262B").pack(side="left", padx=(0, 8))
        tk.Label(param_bar, text="大盘情绪温度低于或等于", font=(FONT_FAMILY, 8), fg="#C7D3E3", bg="#16262B").pack(side="left")
        e_low = tk.Entry(param_bar, textvariable=self._cs_low_var, width=5, font=(MONO_FAMILY, 10, "bold"), fg="#7CC4FF", bg=UI_CARD, relief="flat", highlightthickness=1, highlightbackground="#4DA3FF", justify="center")
        e_low.pack(side="left", padx=(4, 2), ipady=1)
        e_low.bind("<Return>", self._save_cs_params)
        self._cs_low_entry = e_low
        tk.Label(param_bar, text="分时触发【冰点反弹】预警", font=(FONT_FAMILY, 8), fg="#C7D3E3", bg="#16262B").pack(side="left", padx=(0, 18))

        tk.Label(param_bar, text="板块拥挤度高于或等于", font=(FONT_FAMILY, 8), fg="#C7D3E3", bg="#16262B").pack(side="left")
        e_th = tk.Entry(param_bar, textvariable=self._cs_th_var, width=5, font=(MONO_FAMILY, 10, "bold"), fg="#FF7585", bg=UI_CARD, relief="flat", highlightthickness=1, highlightbackground="#4DA3FF", justify="center")
        e_th.pack(side="left", padx=(4, 2), ipady=1)
        e_th.bind("<Return>", self._save_cs_params)
        self._cs_th_entry = e_th
        tk.Label(param_bar, text="时触发【过度拥挤变盘】预警", font=(FONT_FAMILY, 8), fg="#C7D3E3", bg="#16262B").pack(side="left", padx=(0, 10))
        self._cs_save_param_btn = self._button(param_bar, "保存阈值", self._save_cs_params, kind="primary", small=True, height=24)
        self._cs_save_param_btn.pack(side="left")
        tk.Label(param_bar, text="（改完按回车也可以保存）", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg="#16262B").pack(side="left", padx=(6, 0))

        mid = tk.Frame(body, bg="#122024", padx=10)
        mid.pack(fill="both", expand=True)
        mid.columnconfigure(0, weight=0, minsize=340)
        mid.columnconfigure(1, weight=1)
        mid.rowconfigure(0, weight=1)

        # 左侧：情绪温度大卡 + 刻度尺 + 判断依据
        lbox = tk.Frame(mid, bg="#0D171A", highlightthickness=1, highlightbackground=UI_BORDER, padx=12, pady=8)
        lbox.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        self._cs_score_var = tk.StringVar(value="情绪温度 -- 分")
        self._cs_score_lbl = tk.Label(lbox, textvariable=self._cs_score_var, font=(FONT_FAMILY, 18, "bold"), fg="#7CC4FF", bg="#0D171A", anchor="w")
        self._cs_score_lbl.pack(fill="x")
        self._cs_band_var = tk.StringVar(value="正在计算涨跌家数、涨跌停与超卖指标…")
        self._cs_band_lbl = tk.Label(lbox, textvariable=self._cs_band_var, font=(FONT_FAMILY, 9, "bold"), fg="#C7D3E3", bg="#0D171A", anchor="w", justify="left", wraplength=315)
        self._cs_band_lbl.pack(fill="x", pady=(3, 4))

        # 0~100 刻度条（Canvas 绘制，分区着色 + 当前位置指针）
        self._cs_gauge = tk.Canvas(lbox, height=34, bg="#0D171A", highlightthickness=0, bd=0)
        self._cs_gauge.pack(fill="x", pady=(0, 4))
        self._cs_gauge.bind("<Configure>", lambda _e: self._draw_cs_gauge())
        self._cs_score_value = None

        self._cs_breadth_var = tk.StringVar(value="涨跌家数：--")
        self._cs_idx_var = tk.StringVar(value="指数动能 / RSI14：--")
        tk.Label(lbox, textvariable=self._cs_breadth_var, font=(FONT_FAMILY, 8), fg="#D5E0F0", bg="#0D171A", anchor="w").pack(fill="x", pady=(1, 1))
        tk.Label(lbox, textvariable=self._cs_idx_var, font=(FONT_FAMILY, 8), fg="#D5E0F0", bg="#0D171A", anchor="w").pack(fill="x", pady=(0, 5))

        # 判断依据说明框
        basis_box = tk.Frame(lbox, bg="#13232C", highlightthickness=1, highlightbackground="#24435C", padx=8, pady=5)
        basis_box.pack(fill="x", side="bottom")
        tk.Label(basis_box, text="【冰点判断依据】", font=(FONT_FAMILY, 8, "bold"), fg="#7CC4FF", bg="#13232C", anchor="w").pack(fill="x")
        tk.Label(
            basis_box,
            text="由4项加权合成0~100分：①涨跌家数占比35%（跌得越广越冰）②涨跌停家数差20%（跌停越多越冰）③四大指数平均涨跌幅25% ④上证RSI14强弱指标20%（数值越低越超卖）。\n分数越低越恐慌：≤你设的冰点线(默认20)为「冰点」，≤12为「极度冰点」，都是超卖后容易触发超跌反弹的区域；≥80则为过热亢奋防退潮。",
            font=(FONT_FAMILY, 8), fg="#B8C7DC", bg="#13232C", anchor="w", justify="left", wraplength=310,
        ).pack(fill="x", pady=(2, 0))

        # 右侧：自选相关板块拥挤度表 + 判断依据 + 手动增删
        rbox = tk.Frame(mid, bg="#122024")
        rbox.grid(row=0, column=1, sticky="nsew")
        rbox.rowconfigure(0, weight=1)
        rbox.columnconfigure(0, weight=1)

        ccols = ["sec_name", "sec_price", "sec_chg", "board_name", "change_pct", "crowd", "level", "amount_yi", "volume_ratio", "change_d20", "turnover_rate"]
        cheads = ["自选名称", "现价", "自选涨幅", "跟踪指数/板块", "指数/板块涨幅", "拥挤度", "拥挤状态", "成交额(亿)", "量比", "20日涨幅", "换手率(板块)"]
        cws = [132, 62, 70, 108, 80, 52, 108, 74, 56, 72, 84]
        holder = tk.Frame(rbox, bg="#122024")
        holder.grid(row=0, column=0, sticky="nsew")
        self.cs_tree = self._pro_tree(holder, ccols, cheads, cws, selectmode="browse")
        self.cs_tree.tag_configure("crowd_hot", foreground="#FF7585")
        self.cs_tree.tag_configure("crowd_warm", foreground="#F5B544")
        self.cs_tree.tag_configure("crowd_calm", foreground="#D5E0F0")

        # 拥挤度判断依据说明条
        cbasis = tk.Frame(rbox, bg="#1E1B24", highlightthickness=1, highlightbackground="#4A3045", padx=8, pady=4)
        cbasis.grid(row=2, column=0, sticky="ew", pady=(4, 0))
        tk.Label(cbasis, text="【数据口径】", font=(FONT_FAMILY, 8, "bold"), fg="#7CC4FF", bg="#1E1B24", anchor="w").pack(side="left", padx=(0, 4))
        tk.Label(
            cbasis,
            text="行序与自选完全一致。ETF的「跟踪指数/涨幅、成交额、20日涨幅」直接取自中证指数官网它真实跟踪的指数（盘中若官网未更新今日收盘则涨幅取ETF实时涨幅近似），不再用同名杂概念板块。拥挤度：ETF按指数成交额分位30%+20日量能放大25%+5日量比20%+20日涨幅25%；个股按所属板块换手/量比等原口径。",
            font=(FONT_FAMILY, 8), fg="#D8C8D0", bg="#1E1B24", anchor="w", justify="left", wraplength=780,
        ).pack(side="left", fill="x", expand=True)

        bar = tk.Frame(rbox, bg="#122024")
        bar.grid(row=3, column=0, sticky="ew", pady=(4, 2))
        tk.Label(bar, text="板块绑定:", font=(FONT_FAMILY, 8), fg="#C7D3E3", bg="#122024").pack(side="left")
        e_add = tk.Entry(bar, textvariable=self._cs_add_board_var, width=11, font=(FONT_FAMILY, 8), fg=UI_TEXT, bg=UI_CARD, relief="flat", highlightthickness=1, highlightbackground=UI_BORDER)
        e_add.pack(side="left", padx=(3, 3), ipady=1)
        e_add.bind("<Return>", self._bind_cs_board_to_selected)
        self._button(bar, "绑定选中行(板块/指数代码)", self._bind_cs_board_to_selected, kind="secondary", small=True, height=24).pack(side="left")
        self._button(bar, "解绑该行板块", self._remove_cs_board, kind="ghost", small=True, height=24).pack(side="left", padx=(4, 0))
        self._button(bar, "加为额外板块监控", self._add_cs_board, kind="ghost", small=True, height=24).pack(side="left", padx=(4, 0))
        self._button(bar, "恢复自动匹配", self._reset_cs_boards, kind="ghost", small=True, height=24).pack(side="right")

        self._cs_unmapped_var = tk.StringVar(value="")
        tk.Label(body, textvariable=self._cs_unmapped_var, font=(FONT_FAMILY, 8), fg=UI_MUTED, bg="#122024", anchor="w", padx=10).pack(fill="x", pady=(0, 4))

        self._render_cs_switches()
        self._refresh_cs_visibility()

    def _draw_cs_gauge(self) -> None:
        c = getattr(self, "_cs_gauge", None)
        if c is None or not c.winfo_exists():
            return
        c.delete("all")
        w = max(200, int(c.winfo_width() or 300))
        h = 34
        pad = 4
        usable = w - 2 * pad
        sp = self._cs_prefs()
        b1 = max(5.0, min(35.0, float(sp["low_threshold"])))
        # 分区边界：冰点(0~b1) / 偏冷(b1~40) / 中性(40~65) / 偏热(65~80) / 过热(80~100)
        zones = [
            (0.0, b1, "#164E63", "冰点", "#67E8F9"),
            (b1, 40.0, "#1E3A5F", "偏冷", "#7CC4FF"),
            (40.0, 65.0, "#263242", "中性", "#9FB0C7"),
            (65.0, 80.0, "#4D341B", "偏热", "#F5B544"),
            (80.0, 100.0, "#5B232E", "过热", "#FF7585"),
        ]
        bar_top, bar_h = 12, 11
        for lo, hi, bg_col, label, fg_col in zones:
            if hi <= lo:
                continue
            x0 = pad + usable * (lo / 100.0)
            x1 = pad + usable * (hi / 100.0)
            c.create_rectangle(x0, bar_top, x1, bar_top + bar_h, fill=bg_col, outline="#0D171A", width=1)
            if x1 - x0 >= 24:
                c.create_text((x0 + x1) / 2, bar_top + bar_h / 2, text=label, fill=fg_col, font=(FONT_FAMILY, 7, "bold"))
        # 0 与 100 刻度字
        c.create_text(pad, 4, text="0", fill="#6F8098", font=(MONO_FAMILY, 7), anchor="w")
        c.create_text(w - pad, 4, text="100", fill="#6F8098", font=(MONO_FAMILY, 7), anchor="e")
        if self._cs_score_value is not None:
            sc = max(0.0, min(100.0, float(self._cs_score_value)))
            x = pad + usable * (sc / 100.0)
            c.create_line(x, bar_top - 3, x, bar_top + bar_h + 3, fill="#FFFFFF", width=2)
            c.create_polygon(x - 5, 0, x + 5, 0, x, 8, fill="#FFFFFF", outline="")

    def _refresh_cs_visibility(self) -> None:
        root = getattr(self, "_alerts_root_frame", None)
        if root is not None and root.winfo_exists():
            root.rowconfigure(1, weight=3 if self._cs_sec_open else 0, minsize=36)
        if self._cs_sec_open:
            self._cs_sec_body.pack(fill="both", expand=True, padx=10, pady=(0, 2))
            self._cs_fold_lbl.configure(text="▼ 大盘情绪温度与自选板块拥挤度预警（点击标题折叠）")
        else:
            self._cs_sec_body.pack_forget()
            self._cs_fold_lbl.configure(text="▶ 大盘情绪温度与自选板块拥挤度预警（已折叠 · 点击展开）")

    def _toggle_cs_section(self) -> None:
        self._cs_sec_open = not self._cs_sec_open
        prefs = self._load_ui_prefs() if hasattr(self, "_load_ui_prefs") else {}
        prefs["cs_sec_open"] = self._cs_sec_open
        self._save_ui_prefs(prefs) if hasattr(self, "_save_ui_prefs") else None
        self._refresh_cs_visibility()

    def _render_cs_switches(self) -> None:
        sp = self._cs_prefs()
        if getattr(self, "_cs_senti_btn", None) is not None:
            on = sp["senti_on"]
            self._cs_senti_btn.configure(
                text="冰点预警：开" if on else "冰点预警：关",
                bg="#1D4E89" if on else "#2A3546", fg="#FFFFFF" if on else "#8E9EB5",
                activebackground="#2664AC", activeforeground="#FFFFFF",
            )
        if getattr(self, "_cs_crowd_btn", None) is not None:
            on = sp["crowd_on"]
            self._cs_crowd_btn.configure(
                text="拥挤变盘预警：开" if on else "拥挤变盘预警：关",
                bg="#7A2E3D" if on else "#2A3546", fg="#FFFFFF" if on else "#8E9EB5",
                activebackground="#93394B", activeforeground="#FFFFFF",
            )

    def _toggle_cs_switch(self, key: str) -> None:
        sp = self._cs_prefs()
        sp[key] = not bool(sp.get(key, True))
        self._save_cs_prefs(sp)
        self._render_cs_switches()
        label = "冰点预警" if key == "senti_on" else "拥挤变盘预警"
        self._toast(f"{label}已{'开启' if sp[key] else '关闭'}")
        if sp[key]:
            self._cs_tick(force=True)

    def _on_cs_muted_changed(self) -> None:
        sp = self._cs_prefs()
        sp["muted"] = bool(self._cs_muted_var.get())
        self._save_cs_prefs(sp)

    def _save_cs_params(self, _event=None):
        try:
            lt = float(str(self._cs_low_var.get()).strip())
            ct = float(str(self._cs_th_var.get()).strip())
            if not 1.0 <= lt <= 50.0 or not 50.0 <= ct <= 99.0:
                raise ValueError
        except (ValueError, tk.TclError):
            self._toast("阈值范围：冰点 1~50，拥挤度 50~99")
            sp = self._cs_prefs()
            self._cs_low_var.set(f"{sp['low_threshold']:g}")
            self._cs_th_var.set(f"{sp['crowd_threshold']:g}")
            return "break"
        sp = self._cs_prefs()
        sp["low_threshold"] = round(lt, 1)
        sp["crowd_threshold"] = round(ct, 1)
        self._save_cs_prefs(sp)
        self._cs_low_var.set(f"{sp['low_threshold']:g}")
        self._cs_th_var.set(f"{sp['crowd_threshold']:g}")
        self._toast(f"已保存：情绪冰点≤{lt:g}，板块拥挤≥{ct:g}")
        self._cs_tick(force=True)
        return "break"

    def _add_cs_board(self, _event=None):
        name = self._cs_add_board_var.get().strip()
        if not name:
            self._toast("请在框内输入板块名称，例如 半导体、白酒、创新药")
            return "break"
        sp = self._cs_prefs()
        if name not in sp["custom_boards"]:
            sp["custom_boards"].append(name)
        self._save_cs_prefs(sp)
        self._cs_add_board_var.set("")
        self._toast(f"已添加额外监控板块「{name}」（显示在自选行下方）")
        self._cs_tick(force=True)
        return "break"

    def _bind_cs_board_to_selected(self, _event=None):
        sel = self.cs_tree.selection()
        if not sel:
            self._toast("请先点击选中表格里的一行自选，再输入板块名绑定")
            return "break"
        name = self._cs_add_board_var.get().strip()
        if not name:
            self._toast("请先在右侧输入框输入板块名称，例如 中证1000 或 半导体")
            return "break"
        meta = getattr(self, "_cs_iid_meta", {}).get(sel[0], {})
        secid = meta.get("secid") or ""
        if not secid:
            self._toast("选中的是额外监控板块，只有自选行才支持绑定到具体标的")
            return "break"
        sp = self._cs_prefs()
        sp["item_board_overrides"][secid] = name
        self._save_cs_prefs(sp)
        self._cs_add_board_var.set("")
        self._toast(f"已将该行自选的所属板块指定为「{name}」，正在重算…")
        self._cs_tick(force=True)
        return "break"

    def _remove_cs_board(self) -> None:
        """解绑当前选中行（自选行解绑所属板块但仍保留该行显示；额外板块则移除）。"""
        sel = self.cs_tree.selection()
        if not sel:
            self._toast("请先选中要解绑或移除的一行")
            return
        meta = getattr(self, "_cs_iid_meta", {}).get(sel[0], {})
        secid = meta.get("secid") or ""
        sp = self._cs_prefs()
        if secid and not meta.get("is_extra"):
            sp["item_board_overrides"][secid] = ""
            self._save_cs_prefs(sp)
            self._toast("已解绑该行的所属板块（该行自选仍保留在表中显示）")
        else:
            label = meta.get("custom_label") or ""
            sp["custom_boards"] = [x for x in sp["custom_boards"] if x != label]
            self._save_cs_prefs(sp)
            self._toast("已移除该额外监控板块")
        self._cs_tick(force=True)

    def _reset_cs_boards(self) -> None:
        sp = self._cs_prefs()
        sp["custom_boards"] = []
        sp["excluded_boards"] = []
        sp["item_board_overrides"] = {}
        self._save_cs_prefs(sp)
        self._toast("已恢复全部自选按名称自动匹配所属板块")
        self._cs_tick(force=True)

    def _cs_tick(self, force: bool = False) -> None:
        if getattr(self, "closed", False) or getattr(self, "_cs_running", False):
            return
        sp = self._cs_prefs()
        now = time.monotonic()
        if not force and now - getattr(self, "_cs_last_mono", 0.0) < 45.0:
            return
        # 若两预警都关闭且已有展示数据，手动刷新以外不重复拉取
        if not force and not sp["senti_on"] and not sp["crowd_on"] and self._cs_last_data is not None:
            return
        self._cs_last_mono = now
        self._cs_running = True
        wl_snap = list(getattr(self, "watchlist", []) or [])
        if hasattr(self, "_cs_status_var") and force:
            self._cs_status_var.set("正在拉取全市场涨跌家数、板块换手与量比数据…")

        def worker():
            try:
                res = fetch_sentiment_and_crowding(wl_snap, sp)
            except Exception as exc:
                res = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:60]}"}
            try:
                self._cs_result_box = res
            finally:
                self._cs_running = False

        threading.Thread(target=worker, daemon=True).start()

    def _collect_cs_result(self) -> None:
        box = getattr(self, "_cs_result_box", None)
        if box is not None:
            self._cs_result_box = None
            self._finish_cs_check(box)

    def _finish_cs_check(self, res: dict) -> None:
        if getattr(self, "closed", False) or not hasattr(self, "cs_tree"):
            return
        if not isinstance(res, dict) or not res.get("ok"):
            if hasattr(self, "_cs_status_var"):
                err = (res or {}).get("error", "数据暂缺") if isinstance(res, dict) else "数据暂缺"
                self._cs_status_var.set(f"拉取失败（60秒自动重试）：{err}")
            return
        self._cs_last_data = res
        s = res["senti"]
        self._cs_score_var.set(f"情绪温度 {s['score']:.1f} · {s['band']}")
        self._cs_score_lbl.configure(fg=s["color"])
        self._cs_band_var.set(s["desc"])
        self._cs_band_lbl.configure(fg=s["color"])
        self._cs_breadth_var.set(f"上涨 {s['up']} / 下跌 {s['down']} 家 · 涨停 {s['limit_up']} / 跌停 {s['limit_down']}")
        self._cs_idx_var.set(f"四大指数均幅 {s['avg_pct']:+.2f}% · 上证RSI14 {s.get('rsi14', 50):.1f}")
        self._cs_score_value = float(s["score"])
        self._draw_cs_gauge()

        tree = self.cs_tree
        for iid in tree.get_children():
            tree.delete(iid)
        iid_meta = {}

        def _fmt_px(p):
            if p is None:
                return "--"
            return f"{p:.3f}" if float(p) < 10 else f"{p:.2f}"

        def _pct_or_dash(v):
            return format_percent(v) if v is not None else "--"

        for idx, r in enumerate(res.get("crowd_rows") or []):
            iid = f"cs{idx}"
            iid_meta[iid] = {
                "secid": r.get("secid", ""), "is_extra": bool(r.get("is_extra")),
                "custom_label": r.get("custom_label", ""),
            }
            crowd_val = r.get("crowd")
            if "过度拥挤" in str(r.get("level") or ""):
                tag = "crowd_hot"
            elif r.get("level") == "偏拥挤":
                tag = "crowd_warm"
            else:
                tag = "crowd_calm"
            tree.insert("", "end", iid=iid, values=(
                r.get("sec_name", "--"),
                format_price(r.get("sec_price")) if r.get("sec_price") is not None else "--",
                _pct_or_dash(r.get("sec_chg")),
                r.get("board_name", "--"),
                _pct_or_dash(r.get("change_pct")),
                f"{crowd_val:.1f}" if crowd_val is not None else "--",
                r.get("level", "--"),
                f"{r['amount_yi']:.1f}" if r.get("amount_yi") is not None else "--",
                f"{r['volume_ratio']:.2f}" if r.get("volume_ratio") is not None else "--",
                f"{r['change_d20']:+.1f}%" if r.get("change_d20") is not None else "--",
                f"{r['turnover_rate']:.2f}%" if r.get("turnover_rate") is not None else "--",
            ), tags=(tag,))
        self._cs_iid_meta = iid_meta

        hot_n = len(res.get("hot_rows") or [])
        self._cs_status_var.set(f"更新 {res['time']} · 自选 {sum(1 for r in res.get('crowd_rows', []) if not r.get('is_extra'))} 行 · {hot_n} 个板块过度拥挤")
        unm = res.get("unmapped") or []
        self._cs_unmapped_var.set(("未匹配到所属板块的自选（可点选该行后输入板块名绑定）：" + "、".join(unm[:5])) if unm else "")

        sp = self._cs_prefs()
        today = datetime.now().strftime("%Y-%m-%d")
        fired_msgs = []
        play_sound = False
        history_added = False
        changed = False

        lv = int(s.get("level") or 0)
        if sp["senti_on"] and lv > 0:
            if sp.get("last_senti_date") != today:
                sp["last_senti_date"] = today
                sp["last_senti_level"] = 0
                changed = True
            if lv > int(sp.get("last_senti_level", 0)):
                sp["last_senti_level"] = lv
                changed = True
                tag = "极度冰点" if lv == 2 else "情绪冰点"
                msg = f"[{datetime.now().strftime('%m-%d %H:%M:%S')}] 【{tag}反弹预警】大盘情绪温度 {s['score']:.1f}（{s['band']}，阈值≤{sp['low_threshold']:g}）：{s['desc']}。上涨{s['up']}家/下跌{s['down']}家，涨停{s['limit_up']}/跌停{s['limit_down']}。"
                self._alert_history.append(msg)
                history_added = True
                fired_msgs.append(f"【{tag}】情绪值 {s['score']:.1f}，{s['desc']}")
                if not sp.get("muted", True) and self.alert_sound_var.get():
                    play_sound = True

        if sp["crowd_on"]:
            if sp.get("crowd_sig_date") != today:
                sp["crowd_sig_date"] = today
                sp["crowd_codes"] = []
                changed = True
            known_codes = set(sp.get("crowd_codes") or [])
            new_hot = []
            seen_new = set()
            for r in (res.get("hot_rows") or []):
                if r["code"] not in known_codes and r["code"] not in seen_new:
                    seen_new.add(r["code"])
                    new_hot.append(r)
            if new_hot:
                sp["crowd_codes"] = list(known_codes | {r["code"] for r in new_hot})
                changed = True
                names_str = "、".join(f"{r['board_name']}({r['crowd']:.1f}{'，资金流出' if (r['main_inflow'] or 0) < 0 else ''})" for r in new_hot[:5])
                more = f" 等{len(new_hot)}个" if len(new_hot) > 5 else ""
                msg = f"[{datetime.now().strftime('%m-%d %H:%M:%S')}] 【板块拥挤变盘预警】{names_str}{more} 达到过度拥挤阈值(≥{sp['crowd_threshold']:g})，筹码拥挤易变盘，注意高位分歧/减仓节奏。"
                self._alert_history.append(msg)
                history_added = True
                fired_msgs.append(f"【板块拥挤预警】{names_str}{more} 过度拥挤，注意变盘")
                if not sp.get("muted", True) and self.alert_sound_var.get():
                    play_sound = True

        if changed:
            self._save_cs_prefs(sp)
        if history_added:
            self._alert_history = self._alert_history[-50:]
            try:
                self._save_alerts()
            except Exception:
                pass
            if hasattr(self, "_render_alert_log"):
                self._render_alert_log()
            if hasattr(self, "alert_status_var"):
                self.alert_status_var.set("最新触发：" + fired_msgs[0])
        if fired_msgs:
            self._toast("；".join(fired_msgs)[:140])
        if play_sound:
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            except Exception:
                pass

    def _alert_auto_tick(self) -> None:
        try:
            self._strategy_alert_tick(force=False)
            self._cs_tick(force=False)
        except Exception:
            pass
        now = time.monotonic()
        if now - self._alert_last_check < 5:
            return
        self._alert_last_check = now
        self._check_alerts_now()


    def _manual_check_all_alerts(self) -> None:
        try:
            self._strategy_alert_tick(force=True)
        except Exception:
            pass
        self._check_alerts_now()

    def _check_alerts_now(self) -> None:
        if self._alert_inflight or self.closed:
            return
        active = [r for r in self.alert_rules if r.get("enabled") and not r.get("triggered")]
        if not active:
            return
        import stock_client

        self._alert_inflight = True
        all_secids = list(dict.fromkeys(r["secid"] for r in self.alert_rules))
        if not hasattr(self, "_ma_alert_closes_cache"):
            self._ma_alert_closes_cache = {}
        cache_snapshot = dict(self._ma_alert_closes_cache)

        # 汇总每个标的均线规则所需的最大周期（历史K线需求根数）
        ma_need: dict[str, int] = {}
        for r in active:
            cond = str(r.get("cond", ""))
            if not cond.startswith("ma_"):
                continue
            p = int(round(r.get("value") or 21))
            v2 = int(round(r["value2"])) if r.get("value2") else 0
            need = max(p, v2)
            sid = r["secid"]
            if need > ma_need.get(sid, 0):
                ma_need[sid] = need

        def worker():
            quotes = {}
            if all_secids:
                try:
                    quotes = stock_client._fetch_tencent_quotes(all_secids[:80], 5)
                except Exception:
                    try:
                        quotes = stock_client.fetch_quotes(all_secids[:80], 6)
                    except Exception:
                        quotes = {}

            kdata = {}
            if ma_need:
                today_str = datetime.now().strftime("%Y-%m-%d")
                now_mono = time.monotonic()
                to_fetch = []
                for sid, need in ma_need.items():
                    ent = cache_snapshot.get(sid)
                    if ent and now_mono - ent[0] < 25 and len(ent[1]) >= need:
                        kdata[sid] = (ent[1], ent[0])
                    else:
                        to_fetch.append((sid, need))

                def fetch_hist(item):
                    sid, need = item
                    limit = min(660, max(60, need + 20))
                    try:
                        d = stock_client.fetch_kline_data(sid, limit, 6, include_periods=False)
                        daily = d.get("daily") or []
                        hist = [float(row[2]) for row in daily if str(row[0]) < today_str and len(row) > 2 and row[2]]
                        if hist:
                            return sid, hist, time.monotonic()
                    except Exception:
                        pass
                    ent = cache_snapshot.get(sid)
                    return sid, (ent[1] if ent else []), (ent[0] if ent else 0.0)

                if to_fetch:
                    from concurrent.futures import ThreadPoolExecutor
                    with ThreadPoolExecutor(max_workers=3) as ex:
                        for sid, hist, ts in ex.map(fetch_hist, to_fetch):
                            if hist:
                                kdata[sid] = (hist, ts)

            if self.closed:
                return
            try:
                self.after(0, lambda: self._finish_alert_check(quotes, kdata))
            except (tk.TclError, RuntimeError):
                pass

        threading.Thread(target=worker, daemon=True).start()


    def _finish_alert_check(self, quotes: dict, kdata: dict | None = None) -> None:
        self._alert_inflight = False
        if self.closed:
            return
        for sid, q in quotes.items():
            if q is not None and q.price is not None:
                self.stocks[sid] = q

        if kdata:
            if not hasattr(self, "_ma_alert_closes_cache"):
                self._ma_alert_closes_cache = {}
            for sid, pair in kdata.items():
                self._ma_alert_closes_cache[sid] = (pair[1], pair[0])
            while len(self._ma_alert_closes_cache) > 80:
                self._ma_alert_closes_cache.pop(next(iter(self._ma_alert_closes_cache)), None)

        changed_state = False
        triggered_msgs = []
        for r in self.alert_rules:
            q = quotes.get(r["secid"]) or self.stocks.get(r["secid"])
            if q is None or q.price is None:
                continue
            price = q.price
            pct = q.change_percent
            r["_last_price"] = price
            r["_last_pct"] = pct
            if not r.get("enabled") or r.get("triggered"):
                continue
            cond = r["cond"]
            val = r["value"]
            extra_info = ""
            if cond.startswith("ma_"):
                ent = self._ma_alert_closes_cache.get(r["secid"])
                hist = ent[1] if ent else []
                hit, extra_info = evaluate_ma_alert(cond, val, r.get("value2"), hist, price)
                if extra_info:
                    r["_ma_last"] = extra_info
            else:
                hit = (
                    (cond == "price_above" and price >= val)
                    or (cond == "price_below" and price <= val)
                    or (cond == "pct_above" and pct is not None and pct >= val)
                    or (cond == "pct_below" and pct is not None and pct <= val)
                )
            if hit:
                r["triggered"] = True
                r["enabled"] = False
                r["triggered_at"] = datetime.now().strftime("%H:%M:%S")
                cond_text = self._fmt_alert_cond(cond, val, r.get("value2"))
                ma_part = f"（{extra_info}）" if extra_info else ""
                msg = f"[{datetime.now().strftime('%m-%d %H:%M:%S')}] {r['name']} {cond_text} 触发！现价 {format_price(price)}（{format_percent(pct)}）{ma_part}"
                self._alert_history.append(msg)
                self._alert_history = self._alert_history[-50:]
                triggered_msgs.append(f"{r['name']} {cond_text}{ma_part}（现价 {format_price(price)}）")
                changed_state = True

        if triggered_msgs:
            self._save_alerts()
            self.alert_status_var.set("最新触发：" + triggered_msgs[0] + (f"（共 {len(triggered_msgs)} 条触发）" if len(triggered_msgs) > 1 else ""))
            self._render_alert_log()
            if self.alert_sound_var.get():
                try:
                    import winsound
                    winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                except Exception:
                    try:
                        self.bell()
                    except tk.TclError:
                        pass
            self._toast("预警触发：" + (triggered_msgs[0] if len(triggered_msgs) == 1 else f"{len(triggered_msgs)} 条预警同时触发"))
        self._render_alerts_table()
        self._update_alert_badge()


    def _update_alert_badge(self) -> None:
        if hasattr(self, "alert_nav_item") and self.alert_nav_item.winfo_exists():
            cnt = sum(1 for r in self.alert_rules if r.get("enabled") and not r.get("triggered"))
            trig = sum(1 for r in self.alert_rules if r.get("triggered"))
            self.alert_nav_item.set_badge(str(cnt) if cnt else (f"!{trig}" if trig else ""))



    def _init_diag_lazy(self):
        if getattr(self, "_diag_lazy_ready", False):
            return
        self._diag_lazy_ready = True
        self._diag_cache = {}
        self._diag_meta = {}
        self._diag_inflight = set()
        self._diag_job = None
        self._diag_view_secid = ""
        self.diag_window = None
        self._diag_win_secid = ""
        self._diag_win_follow = True
        self._diag_win_widgets = {}


    def _render_diag_summary(self) -> None:
        self._init_diag_lazy()
        if not hasattr(self, "q_diag_bullets"):
            return
        secid = getattr(self, "_diag_view_secid", "") or (self.current_stock.secid if self.current_stock else "")
        for child in self.q_diag_bullets.winfo_children():
            child.destroy()

        cached = self._diag_cache.get(secid)
        diag = cached[1] if cached else None
        q = (self.stocks or {}).get(secid) if secid else None
        live_p = q.price if q is not None else None
        if diag and not diag.get("insufficient"):
            score = diag["score"]
            tone_col = _diag_tone_color(diag.get("tone", "neutral"))
            self.q_diag_score_lbl.configure(text=str(score), fg=tone_col)
            self.q_diag_rating_lbl.configure(text=diag["rating"], fg=tone_col)
            lv = diag["levels"]
            adv = build_trade_advice(diag, live_p)
            self.q_diag_action_var.set(f"操作提示：{adv['action_label']}  （{diag['rating']}）")
            self.q_diag_action_lbl.configure(fg=adv["action_color"])
            self.q_diag_pos_var.set(adv["position_advice"])
            cells = getattr(self, "_q_adv_cells", {})
            if cells:
                cells["buy"][0].configure(text=f"{_diag_fp(adv['buy_low'])} ~ {_diag_fp(adv['buy_high'])}")
                cells["buy"][1].configure(text=f"或放量突破 {_diag_fp(adv['buyout_price'])} 跟进")
                cells["stop"][0].configure(text=f"{_diag_fp(adv['stop_loss'])} ({adv['stop_pct']:.1f}%)")
                cells["stop"][1].configure(text="收盘跌破此线严格离场")
                cells["tp"][0].configure(text=f"{_diag_fp(adv['tp1'])} / {_diag_fp(adv['tp2'])}")
                cells["tp"][1].configure(text=f"预期空间 +{adv['tp1_pct']:.1f}% / +{adv['tp2_pct']:.1f}%")
                cells["trail"][0].configure(text=_diag_fp(adv["trail_stop"]))
                cells["trail"][1].configure(text="浮盈后防守线上移护利润")
            self.q_diag_levels_var.set(f"支撑 {lv['support1_text']} / {lv['support2_text']}   ·   压力 {lv['resistance1_text']} / {lv['resistance2_text']}")
            mp = diag.get("ma_position") or {}
            if mp.get("total_valid"):
                self.q_diag_ma_var.set(f"{mp.get('align_label', '')} · 站上 {mp.get('above_count', 0)}/{mp.get('total_valid', 0)} 条均线")
                self.q_diag_ma_lbl.configure(fg=_diag_tone_color(mp.get("align_tone", "neutral")))
            bullets = [("机会", "#FF7585", "#2B1921", t) for t in adv["opportunities"][:2]] + [
                ("风险", "#F5B544", "#2E2514", t) for t in adv["risks"][:2]
            ]
            for btxt, bfg, bbg, txt in bullets[:4]:
                row = tk.Frame(self.q_diag_bullets, bg=UI_SUBTLE)
                row.pack(fill="x", pady=(2, 0))
                tk.Label(row, text=btxt, font=(FONT_FAMILY, 8, "bold"), fg=bfg, bg=bbg, padx=5, pady=1).pack(side="left", anchor="n", pady=(1, 0))
                tk.Label(row, text=txt, font=(FONT_FAMILY, 8), fg="#D5E0F0", bg=UI_SUBTLE, anchor="w", justify="left", wraplength=356).pack(side="left", padx=(7, 0), fill="x")
        else:
            loading = "正在计算技术指标与点位…" if secid else "请选择一只股票查看技术诊断"
            self.q_diag_score_lbl.configure(text="--", fg=UI_TEXT)
            self.q_diag_rating_lbl.configure(text=loading if secid else "技术诊断", fg=UI_MUTED)
            self.q_diag_action_var.set("操作提示：计算中…" if secid else "操作提示：--")
            self.q_diag_action_lbl.configure(fg=UI_MUTED)
            self.q_diag_pos_var.set("正在拉取日K线，自动计算买入区、止损点、止盈点与风险提示…" if secid else "点选左侧自选股后自动显示。")
            cells = getattr(self, "_q_adv_cells", {})
            for pair in cells.values():
                pair[0].configure(text="--")
                pair[1].configure(text="--")
            self.q_diag_levels_var.set("买入参考 · 止损点 · 止盈目标 · 移动防守")
            self.q_diag_ma_var.set("")
            row = tk.Frame(self.q_diag_bullets, bg=UI_SUBTLE)
            row.pack(fill="x", pady=(4, 2))
            tk.Label(row, text=loading if secid else "在上方自选中点选个股后，此处自动给出大白话买卖建议。", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_SUBTLE, anchor="w").pack(anchor="w")


    def _schedule_diag_refresh(self, secid: str) -> None:
        self._init_diag_lazy()
        self._diag_view_secid = secid
        if getattr(self, "_book_tab", "grid") == "diag":
            self._render_diag_summary()

        # 报告窗口多窗联动：开启跟随时，主窗口查看标的切换则报告同步切换
        win = getattr(self, "diag_window", None)
        if win is not None and self._diag_win_follow:
            try:
                alive = bool(win.winfo_exists())
            except tk.TclError:
                alive = False
            if alive and self._diag_win_secid != secid:
                self._diag_win_secid = secid
                self._refresh_diag_window_content()
                self._ensure_diagnosis(secid)

        cached = self._diag_cache.get(secid)
        if cached and time.monotonic() - cached[0] < 45:
            if getattr(self, "_book_tab", "grid") == "diag":
                self._render_diag_summary()
            return
        if self._diag_job is not None:
            try:
                self.after_cancel(self._diag_job)
            except (tk.TclError, ValueError):
                pass
            self._diag_job = None
        try:
            self._diag_job = self.after(350, lambda s=secid: self._diag_debounced_fetch(s))
        except tk.TclError:
            self._diag_job = None


    def _diag_debounced_fetch(self, secid: str) -> None:
        self._diag_job = None
        want_side = getattr(self, "_book_tab", "grid") == "diag" and secid == self._diag_view_secid
        want_win = False
        if self.diag_window is not None:
            try:
                want_win = bool(self.diag_window.winfo_exists()) and self._diag_win_secid == secid
            except tk.TclError:
                want_win = False
        if want_side or want_win:
            self._ensure_diagnosis(secid)


    def _ensure_diagnosis(self, secid: str | None = None, force: bool = False) -> None:
        self._init_diag_lazy()
        import stock_client

        target = secid or (self.current_stock.secid if self.current_stock else "")
        if not target:
            return
        if not force:
            cached = self._diag_cache.get(target)
            if cached and time.monotonic() - cached[0] < 45 and (cached[1] is None or cached[1].get("insufficient") or cached[1].get("bar_count", 0) >= 610):
                if getattr(self, "_book_tab", "grid") == "diag" and target == self._diag_view_secid:
                    self._render_diag_summary()
                self._refresh_diag_window_content()
                return
        if target in self._diag_inflight:
            return
        self._diag_inflight.add(target)
        quote = self.stocks.get(target)

        def worker():
            q = quote
            try:
                if q is None or q.price is None:
                    try:
                        fetched = stock_client._fetch_tencent_quotes([target], 6)
                        q = fetched.get(target) or q
                    except Exception:
                        pass
                data = stock_client.fetch_kline_data(target, 680, 8, include_periods=True)
                daily = data.get("daily") or []
                diag = compute_technical_diagnosis(daily, q)
                meta = {}
                if q is not None:
                    meta = {
                        "name": q.name or target.split(".", 1)[-1],
                        "symbol": q.symbol or target.split(".", 1)[-1],
                        "market": q.market or "A股",
                        "price": q.price if q.price is not None else diag.get("levels", {}).get("price"),
                        "change_percent": q.change_percent,
                        "pe": q.pe, "pb": q.pb, "turnover_rate": q.turnover_rate,
                    }
                else:
                    meta = {"name": target.split(".", 1)[-1], "symbol": target.split(".", 1)[-1], "market": "A股", "price": diag.get("levels", {}).get("price"), "change_percent": None}
                payload = (target, diag, meta, "")
            except Exception as exc:
                payload = (target, None, {}, str(exc))

            def deliver():
                if self.closed:
                    return
                self._on_diag_ready(*payload)

            try:
                self.after(0, deliver)
            except (tk.TclError, RuntimeError):
                pass

        threading.Thread(target=worker, daemon=True).start()


    def _on_diag_ready(self, secid: str, diag, meta: dict, error: str) -> None:
        self._init_diag_lazy()
        self._diag_inflight.discard(secid)
        if diag is not None:
            self._diag_cache[secid] = (time.monotonic(), diag)
            if meta:
                self._diag_meta[secid] = meta
            while len(self._diag_cache) > 60:
                oldest_key = next(iter(self._diag_cache))
                self._diag_cache.pop(oldest_key, None)
        else:
            self._diag_cache[secid] = (time.monotonic(), {
                "insufficient": True, "score": None, "rating": "数据加载失败", "tone": "warn",
                "summary": f"K线或行情数据获取失败：{error or '网络异常'}，可稍后点击「刷新数据」重试。",
                "signals": [], "buy_signals": [], "risk_signals": [], "info_signals": [], "dimensions": [], "levels": {},
                "plan": {"buy": "数据不可用", "hold": "数据不可用"}, "bar_count": 0, "last_date": "--",
            })
        try:
            if getattr(self, "_book_tab", "grid") == "diag" and secid == self._diag_view_secid:
                self._render_diag_summary()
            if self.diag_window is not None and self.diag_window.winfo_exists() and secid == self._diag_win_secid:
                self._refresh_diag_window_content()
            self._update_watch_score_cell(secid)
        except tk.TclError:
            pass


    def _open_diag_for_secid(self, secid: str) -> None:
        if secid:
            self._open_diag_window(secid)


    def _open_diag_window(self, secid: str | None = None) -> None:
        self._init_diag_lazy()
        target = secid or (self.current_stock.secid if self.current_stock else "")
        if not target:
            self._toast("请先选择一只股票再查看技术面深度诊断")
            return

        win = self.diag_window
        reuse = False
        if win is not None:
            try:
                reuse = bool(win.winfo_exists())
            except tk.TclError:
                reuse = False

        if not reuse:
            win = tk.Toplevel(self)
            self.diag_window = win
            win.configure(bg=UI_BG)
            win.geometry("1140x880")
            win.minsize(980, 700)
            win.transient(self)

            def _on_close():
                self.diag_window = None
                self._diag_win_widgets = {}
                try:
                    win.destroy()
                except tk.TclError:
                    pass

            win.protocol("WM_DELETE_WINDOW", _on_close)

            # 顶部概览卡
            head = tk.Frame(win, bg=UI_CARD, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
            head.pack(fill="x", padx=14, pady=(12, 8))
            left = tk.Frame(head, bg=UI_CARD)
            left.pack(side="left", fill="y", padx=16, pady=12)
            name_row = tk.Frame(left, bg=UI_CARD)
            name_row.pack(anchor="w")
            name_lbl = tk.Label(name_row, text=target.split(".", 1)[-1], font=(FONT_FAMILY, 16, "bold"), fg=UI_TEXT, bg=UI_CARD)
            name_lbl.pack(side="left")
            sym_lbl = tk.Label(name_row, text=target, font=(MONO_FAMILY, 10), fg=UI_MUTED, bg=UI_CARD)
            sym_lbl.pack(side="left", padx=(10, 0))
            sub_lbl = tk.Label(left, text="", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_CARD, anchor="w")
            sub_lbl.pack(anchor="w", pady=(3, 0))
            price_row = tk.Frame(left, bg=UI_CARD)
            price_row.pack(anchor="w", pady=(6, 0))
            price_lbl = tk.Label(price_row, text="--", font=(MONO_FAMILY, 22, "bold"), fg=UI_TEXT, bg=UI_CARD)
            price_lbl.pack(side="left")
            pct_lbl = tk.Label(price_row, text="", font=(MONO_FAMILY, 11, "bold"), fg=UI_MUTED, bg=UI_CARD)
            pct_lbl.pack(side="left", padx=(12, 0), pady=(6, 0))

            score_box = tk.Frame(head, bg=UI_CARD)
            score_box.pack(side="left", padx=(36, 10), pady=10)
            score_top = tk.Frame(score_box, bg=UI_CARD)
            score_top.pack(anchor="w")
            score_lbl = tk.Label(score_top, text="--", font=(MONO_FAMILY, 32, "bold"), fg=UI_TEXT, bg=UI_CARD)
            score_lbl.pack(side="left")
            rating_lbl = tk.Label(score_top, text="计算中", font=(FONT_FAMILY, 13, "bold"), fg=UI_MUTED, bg=UI_CARD)
            rating_lbl.pack(side="left", padx=(14, 0), pady=(10, 0))
            bar_canvas = tk.Canvas(score_box, width=250, height=12, bg="#1B2534", highlightthickness=0, bd=0)
            bar_canvas.pack(anchor="w", pady=(8, 4))
            for x0, x1, col in ((0, 85, "#14C88A"), (85, 112, "#F5B544"), (112, 170, "#2478E5"), (170, 200, "#F6465D"), (200, 250, "#FF5C73")):
                bar_canvas.create_rectangle(x0, 0, x1, 12, fill=col, outline="", width=0)
            marker = bar_canvas.create_line(0, 0, 0, 12, fill="#FFFFFF", width=3)
            score_hint = tk.Label(score_box, text="综合评分 0~100 · 趋势 / MACD / KDJ·RSI / 量价 / 风险", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_CARD, anchor="w")
            score_hint.pack(anchor="w")

            btn_col = tk.Frame(head, bg=UI_CARD)
            btn_col.pack(side="right", padx=16, pady=12)
            btn_row1 = tk.Frame(btn_col, bg=UI_CARD)
            btn_row1.pack(anchor="e")
            refresh_btn = self._button(btn_row1, "刷新数据", lambda: self._ensure_diagnosis(self._diag_win_secid, force=True), kind="secondary", small=True)
            refresh_btn.pack(side="left")
            add_btn = self._button(btn_row1, "加自选", self._diag_add_current_to_watchlist, kind="primary", small=True)
            add_btn.pack(side="left", padx=(8, 0))
            follow_btn = self._button(btn_col, "跟随主窗口: 开", self._diag_toggle_follow, kind="secondary", small=True)
            follow_btn.pack(anchor="e", pady=(10, 0))

            # 结论横幅
            banner = tk.Frame(win, bg=UI_SUBTLE, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
            banner.pack(fill="x", padx=14, pady=(0, 8))
            summary_lbl = tk.Label(banner, text="正在加载 K 线并计算技术指标…", font=(FONT_FAMILY, 10, "bold"), fg="#D5E0F0", bg=UI_SUBTLE, anchor="w", justify="left", wraplength=1000, padx=14, pady=10)
            summary_lbl.pack(fill="x")

            # 大白话买卖建议与止损止盈点位卡（打开报告第一眼可见）
            adv_card = tk.Frame(win, bg="#101925", highlightthickness=1, highlightbackground="#2B3D57", bd=0)
            adv_card.pack(fill="x", padx=14, pady=(0, 8))
            adv_left = tk.Frame(adv_card, bg="#101925")
            adv_left.pack(side="left", fill="x", expand=True, padx=14, pady=10)
            adv_title_lbl = tk.Label(adv_left, text="操作提示：正在计算…", font=(FONT_FAMILY, 12, "bold"), fg="#7CC4FF", bg="#101925", anchor="w")
            adv_title_lbl.pack(fill="x")
            adv_points_lbl = tk.Label(adv_left, text="", font=(MONO_FAMILY, 10, "bold"), fg="#E8EEF7", bg="#101925", anchor="w", justify="left", wraplength=880)
            adv_points_lbl.pack(fill="x", pady=(5, 0))
            adv_plain_lbl = tk.Label(adv_left, text="", font=(FONT_FAMILY, 9), fg="#B7C5D8", bg="#101925", anchor="w", justify="left", wraplength=880)
            adv_plain_lbl.pack(fill="x", pady=(4, 0))
            adv_btn_col = tk.Frame(adv_card, bg="#101925")
            adv_btn_col.pack(side="right", padx=14, pady=10)
            adv_apply_btn = self._button(adv_btn_col, "按此点位自动盯盘", lambda: self._apply_tech_levels_to_plan(self._diag_win_secid, switch_tab=False), kind="primary", small=True)
            adv_apply_btn.pack(anchor="e")
            self._button(adv_btn_col, "点位纪律说明", lambda: self._open_selected_strict_exit(self._diag_win_secid), kind="secondary", small=True).pack(anchor="e", pady=(8, 0))

            # 均线位置分布卡片（MA5 / 21 / 34 / 55 / 610）
            ma_card = tk.Frame(win, bg=UI_CARD, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
            ma_card.pack(fill="x", padx=14, pady=(0, 8))
            ma_top = tk.Frame(ma_card, bg=UI_CARD)
            ma_top.pack(fill="x", padx=12, pady=(8, 4))
            tk.Label(ma_top, text="均线位置分布（5 / 21 / 34 / 55 / 610）", font=(FONT_FAMILY, 10, "bold"), fg="#7CC4FF", bg=UI_CARD).pack(side="left")
            ma_align_lbl = tk.Label(ma_top, text="均线计算中…", font=(FONT_FAMILY, 10, "bold"), fg=UI_MUTED, bg=UI_CARD)
            ma_align_lbl.pack(side="left", padx=(18, 10))
            ma_summary_lbl = tk.Label(ma_top, text="正在计算股价相对各周期均线的位置与多空排列…", font=(FONT_FAMILY, 8), fg="#B7C5D8", bg=UI_CARD)
            ma_summary_lbl.pack(side="left")

            ma_grid = tk.Frame(ma_card, bg=UI_CARD)
            ma_grid.pack(fill="x", padx=12)
            col_weights = (2, 2, 2, 2, 2, 3)
            headers = ("均线（同色K线图）", "均线数值", "偏离现价", "股价位置", "均线方向(5日)", "支撑 / 压力角色")
            for ci, (wt, htxt) in enumerate(zip(col_weights, headers)):
                ma_grid.columnconfigure(ci, weight=wt, uniform="ma_pos_col" if ci < 5 else "ma_pos_last")
                tk.Label(ma_grid, text=htxt, font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_CARD, anchor="w").grid(row=0, column=ci, sticky="w", padx=(0, 8), pady=(0, 3))

            ma_cells = []
            for ri in range(1, 6):
                row_cells = []
                for ci in range(6):
                    mono = ci in (1, 2)
                    lbl = tk.Label(
                        ma_grid, text="--",
                        font=(MONO_FAMILY, 10, "bold") if mono else (FONT_FAMILY, 9, "bold"),
                        fg=UI_MUTED, bg=UI_CARD, anchor="w", padx=(6 if ci == 3 else 0),
                    )
                    lbl.grid(row=ri, column=ci, sticky="w", padx=(0, 8), pady=2)
                    row_cells.append(lbl)
                ma_cells.append(row_cells)

            ma_strip = tk.Canvas(ma_card, height=58, bg="#0F1621", highlightthickness=1, highlightbackground="#1E2A3A", bd=0)
            ma_strip.pack(fill="x", padx=12, pady=(6, 10))
            ma_strip.bind("<Configure>", lambda e: self._render_ma_position_card((self._diag_cache.get(self._diag_win_secid) or (0, None))[1]))

            # 双栏报告正文
            body = tk.Frame(win, bg=UI_BG)
            body.pack(fill="both", expand=True, padx=14)
            body.columnconfigure(0, weight=1, uniform="dg")
            body.columnconfigure(1, weight=1, uniform="dg")
            body.rowconfigure(0, weight=1)

            texts = {}
            for col, key, title in ((0, "left", "买卖信号提示 与 六维技术体检"), (1, "right", "关键支撑压力位 与 操作策略参考")):
                card = tk.Frame(body, bg=UI_CARD, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
                card.grid(row=0, column=col, sticky="nsew", padx=(0 if col == 0 else 6, 6 if col == 0 else 0))
                bar = tk.Frame(card, bg=UI_CARD)
                bar.pack(fill="x", padx=14, pady=(10, 6))
                tk.Label(bar, text=title, font=(FONT_FAMILY, 11, "bold"), fg="#7CC4FF", bg=UI_CARD, anchor="w").pack(side="left")
                tframe = tk.Frame(card, bg="#0F1621")
                tframe.pack(fill="both", expand=True, padx=10, pady=(0, 10))
                txt = tk.Text(tframe, bg="#0F1621", fg="#D5E0F0", font=(FONT_FAMILY, 9), relief="flat", bd=0, padx=12, pady=8, spacing1=2, spacing3=4, wrap="word", cursor="arrow", highlightthickness=0)
                sb = ttk.Scrollbar(tframe, orient="vertical", command=txt.yview)
                txt.configure(yscrollcommand=sb.set)
                txt.pack(side="left", fill="both", expand=True)
                sb.pack(side="right", fill="y")
                txt.tag_configure("h", font=(FONT_FAMILY, 11, "bold"), foreground="#7CC4FF", spacing1=10, spacing3=6)
                txt.tag_configure("sub", font=(FONT_FAMILY, 10, "bold"), foreground="#E8EEF7", spacing1=6, spacing3=3)
                txt.tag_configure("buy_title", font=(FONT_FAMILY, 9, "bold"), foreground="#FF7585", spacing1=5)
                txt.tag_configure("risk_title", font=(FONT_FAMILY, 9, "bold"), foreground="#F5B544", spacing1=5)
                txt.tag_configure("info_title", font=(FONT_FAMILY, 9, "bold"), foreground="#7CC4FF", spacing1=5)
                txt.tag_configure("body", font=(FONT_FAMILY, 9), foreground="#D5E0F0")
                txt.tag_configure("muted", font=(FONT_FAMILY, 8), foreground=UI_MUTED)
                txt.tag_configure("num", font=(MONO_FAMILY, 9), foreground="#E8EEF7")
                txt.configure(state="disabled")
                texts[key] = txt

            foot = tk.Label(win, text="以上结果基于历史行情与规则化技术指标计算，存在滞后性，仅供技术研究参考，不构成任何投资建议。报告窗口打开期间点选主窗口个股可联动切换。", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_BG, anchor="w", padx=14)
            foot.pack(fill="x", pady=(8, 10))

            self._diag_win_widgets = {
                "name": name_lbl, "sym": sym_lbl, "sub": sub_lbl, "price": price_lbl, "pct": pct_lbl,
                "score": score_lbl, "rating": rating_lbl, "bar": bar_canvas, "marker": marker,
                "summary": summary_lbl, "left": texts["left"], "right": texts["right"],
                "ma_align": ma_align_lbl, "ma_summary": ma_summary_lbl, "ma_cells": ma_cells, "ma_strip": ma_strip,
                "add_btn": add_btn, "follow_btn": follow_btn,
                "adv_title": adv_title_lbl, "adv_points": adv_points_lbl, "adv_plain": adv_plain_lbl,
            }

        explicit_lock = secid is not None and (self.current_stock is None or secid != self.current_stock.secid)
        self._diag_win_secid = target
        self._diag_win_follow = not explicit_lock
        try:
            self._diag_win_widgets["follow_btn"].configure(text="跟随主窗口: 关（已锁定）" if explicit_lock else "跟随主窗口: 开")
        except tk.TclError:
            pass
        win.title(f"技术面深度诊断 - {target.split('.', 1)[-1]} ({target})")
        self._refresh_diag_window_content()
        self._ensure_diagnosis(target, force=not bool(self._diag_cache.get(target)))
        try:
            win.deiconify()
            win.lift()
        except tk.TclError:
            pass


    def _diag_toggle_follow(self) -> None:
        self._init_diag_lazy()
        self._diag_win_follow = not getattr(self, "_diag_win_follow", True)
        btn = self._diag_win_widgets.get("follow_btn") if self._diag_win_widgets else None
        if btn is not None:
            btn.configure(text=f"跟随主窗口: {'开' if self._diag_win_follow else '关（已锁定）'}")


    def _diag_add_current_to_watchlist(self) -> None:
        self._init_diag_lazy()
        secid = self._diag_win_secid
        if not secid:
            return
        if secid in self.watchlist:
            self._toast("该股票已在自选股中")
            self._refresh_diag_window_content()
            return
        self._add_external_secids([secid], label="技术诊断报告")
        self._refresh_diag_window_content()


    def _diag_insert_segments(self, txt, segments) -> None:
        txt.configure(state="normal")
        txt.delete("1.0", "end")
        for seg in segments:
            if isinstance(seg, str):
                txt.insert("end", seg, ("body",))
            else:
                text, tag = seg
                txt.insert("end", text, (tag,) if tag else ())
        txt.configure(state="disabled")


    def _render_ma_position_card(self, diag) -> None:
        w = self._diag_win_widgets
        if not w or "ma_cells" not in w:
            return
        mp = (diag or {}).get("ma_position") or {}
        rows = mp.get("rows") or []
        acol = _diag_tone_color(mp.get("align_tone", "neutral"))
        w["ma_align"].configure(text=mp.get("align_label", "均线加载中…"), fg=acol if mp else UI_MUTED)
        w["ma_summary"].configure(text=mp.get("summary_text") or "正在计算股价相对各周期均线的位置与多空排列…", fg="#B7C5D8")
        for idx in range(5):
            cells = w["ma_cells"][idx]
            r = rows[idx] if idx < len(rows) else None
            if not r:
                for c in cells:
                    c.configure(text="--", fg=UI_MUTED, bg=UI_CARD)
                continue
            p = r["period"]
            col_ma = MA_COLORS.get(p, "#D5E0F0")
            cells[0].configure(text=f"▪ MA{p}", fg=col_ma, bg=UI_CARD)
            if r.get("ma") is None:
                cells[1].configure(text="样本不足", fg=UI_MUTED, bg=UI_CARD)
                for ci in (2, 3, 4, 5):
                    cells[ci].configure(text="--", fg=UI_MUTED, bg=UI_CARD)
                continue
            dev_col = "#F6465D" if (r.get("dev_pct") or 0) >= 0 else "#14C88A"
            slope_col = "#F6465D" if r.get("slope_dir") == 1 else ("#14C88A" if r.get("slope_dir") == -1 else "#F5B544")
            if r.get("above") is True:
                pos_bg, pos_fg = "#2A1A22", "#FF6B81"
            elif r.get("above") is False:
                pos_bg, pos_fg = "#0F2A24", "#14C88A"
            else:
                pos_bg, pos_fg = UI_CARD, UI_MUTED
            role_fg = "#F0B90B" if (r.get("is_nearest_support") or r.get("is_nearest_resistance")) else "#B7C5D8"
            cells[1].configure(text=r.get("ma_text", "--"), fg="#E8EEF7", bg=UI_CARD)
            cells[2].configure(text=r.get("dev_text", "--"), fg=dev_col, bg=UI_CARD)
            cells[3].configure(text=r.get("pos_text", "--"), fg=pos_fg, bg=pos_bg)
            cells[4].configure(text=r.get("slope_text", "--"), fg=slope_col, bg=UI_CARD)
            cells[5].configure(text=r.get("role", "--"), fg=role_fg, bg=UI_CARD)
        try:
            draw_ma_position_strip(w["ma_strip"], mp)
        except tk.TclError:
            pass


    def _refresh_diag_window_content(self) -> None:
        self._init_diag_lazy()
        win = self.diag_window
        if win is None or not self._diag_win_widgets:
            return
        try:
            if not win.winfo_exists():
                return
        except tk.TclError:
            return
        w = self._diag_win_widgets
        secid = self._diag_win_secid
        if not secid:
            return
        q = self.stocks.get(secid)
        meta = self._diag_meta.get(secid) or {}
        name = (q.name if q else None) or meta.get("name") or secid.split(".", 1)[-1]
        symbol = (q.symbol if q else None) or meta.get("symbol") or secid.split(".", 1)[-1]
        market = (q.market if q else None) or meta.get("market") or "A股"
        price = (q.price if q else None) if (q and q.price is not None) else meta.get("price")
        chg_pct = (q.change_percent if q else None) if q is not None else meta.get("change_percent")

        cached = self._diag_cache.get(secid)
        diag = cached[1] if cached else None
        lv = (diag or {}).get("levels") or {}
        self._render_ma_position_card(diag)
        if price is None and lv:
            price = lv.get("price")

        w["name"].configure(text=name)
        w["sym"].configure(text=symbol)
        sub_parts = [market]
        if meta.get("pe") is not None:
            sub_parts.append(f"PE {meta['pe']:.1f}")
        if meta.get("turnover_rate") is not None:
            sub_parts.append(f"换手 {meta['turnover_rate']:.2f}%")
        if diag and diag.get("last_date"):
            sub_parts.append(f"K线截至 {diag.get('last_date')}")
        w["sub"].configure(text="   |   ".join(sub_parts))
        w["price"].configure(text=format_price(price))
        pcol = UI_UP if (chg_pct or 0) > 0 else UI_DOWN if (chg_pct or 0) < 0 else UI_TEXT
        w["price"].configure(fg=pcol)
        w["pct"].configure(text=format_percent(chg_pct), fg=pcol)
        w["add_btn"].configure(text="已在自选" if secid in self.watchlist else "加自选", state="disabled" if secid in self.watchlist else "normal")
        try:
            win.title(f"技术面深度诊断 - {name} ({symbol})")
        except tk.TclError:
            return

        if diag is None:
            w["score"].configure(text="--", fg=UI_MUTED)
            w["rating"].configure(text="正在计算…", fg=UI_MUTED)
            w["summary"].configure(text=f"正在拉取 {name} 的日K线（约680个交易日，覆盖 MA610 长周期）并计算 MACD / KDJ / RSI / BOLL / 波动率与回撤指标，请稍候…", fg=UI_MUTED)
            loading_seg = [("正在加载数据…\n", "h"), ("首次计算某只股票需要联网获取日K线，通常在 1 秒内完成；命中缓存时即时显示。\n若长时间未显示，请点击右上角「刷新数据」重试。", "muted")]
            self._diag_insert_segments(w["left"], loading_seg)
            self._diag_insert_segments(w["right"], loading_seg)
            w["adv_title"].configure(text="操作提示：正在计算买卖点位…", fg=UI_MUTED)
            w["adv_points"].configure(text="")
            w["adv_plain"].configure(text="")
            return

        if diag.get("insufficient"):
            tone_col = _diag_tone_color(diag.get("tone", "warn"))
            w["score"].configure(text="--", fg=tone_col)
            w["rating"].configure(text=diag["rating"], fg=tone_col)
            w["summary"].configure(text=diag.get("summary", ""), fg="#D5E0F0")
            self._diag_insert_segments(w["left"], [("提示\n", "h"), (diag.get("summary", ""), "body"), ("\n\n", ""), (diag.get("plan", {}).get("buy", ""), "muted")])
            self._diag_insert_segments(w["right"], [("稍后重试\n", "h"), ("可点击右上角「刷新数据」重新获取行情。若为刚上市新股，K线样本自然偏少。", "body")])
            w["adv_title"].configure(text="数据不足，暂不给出买卖点位建议", fg="#F5B544")
            w["adv_points"].configure(text="")
            w["adv_plain"].configure(text=diag.get("summary", ""))
            return

        score = diag["score"]
        tone_col = _diag_tone_color(diag.get("tone", "neutral"))
        w["score"].configure(text=str(score), fg=tone_col)
        w["rating"].configure(text=diag["rating"], fg=tone_col)
        bar = w["bar"]
        mx = max(4, min(246, int(score / 100.0 * 250)))
        bar.coords(w["marker"], mx, 0, mx, 12)
        w["summary"].configure(text=diag["summary"], fg="#E8EEF7")
        if "adv_title" in w:
            adv = build_trade_advice(diag, price)
            w["adv_title"].configure(text=f"操作提示：{adv['action_label']}  ｜  {adv['position_advice']}", fg=adv["action_color"])
            w["adv_points"].configure(
                text=(
                    f"买入参考区 {_diag_fp(adv['buy_low'])}~{_diag_fp(adv['buy_high'])}（突破 {_diag_fp(adv['buyout_price'])} 可跟进）    "
                    f"止损点 {_diag_fp(adv['stop_loss'])}（{adv['stop_pct']:.1f}%）\n"
                    f"止盈点 T1 {_diag_fp(adv['tp1'])}（+{adv['tp1_pct']:.1f}%） / T2 {_diag_fp(adv['tp2'])}（+{adv['tp2_pct']:.1f}%）    "
                    f"移动防守参考 {_diag_fp(adv['trail_stop'])}"
                ),
                fg="#E8EEF7",
            )
            w["adv_plain"].configure(
                text="机会：" + "；".join(adv["opportunities"][:2]) + "\n风险：" + "；".join(adv["risks"][:2]),
            )

        left_seg = [
            ("一、买入 / 偏多信号\n", "h"),
        ]
        buys = diag.get("buy_signals") or []
        if buys:
            for s in buys:
                left_seg.append(("● " + s["title"] + "\n", "buy_title"))
                left_seg.append(("   " + s["detail"] + "\n", "body"))
        else:
            left_seg.append(("当前未触发明确买入信号，不宜强行交易。\n", "muted"))

        left_seg.append(("\n二、风险 / 卖出警示\n", "h"))
        for s in diag.get("risk_signals") or []:
            left_seg.append(("▲ " + s["title"] + "\n", "risk_title"))
            left_seg.append(("   " + s["detail"] + "\n", "body"))

        infos = diag.get("info_signals") or []
        if infos:
            left_seg.append(("\n三、其他提示\n", "h"))
            for s in infos:
                left_seg.append(("ℹ " + s["title"] + "\n", "info_title"))
                left_seg.append(("   " + s["detail"] + "\n", "body"))

        left_seg.append(("\n四、六维技术体检明细\n", "h"))
        for dim in diag.get("dimensions") or []:
            col_hex = _diag_tone_color(dim.get("tone", "neutral"))
            tag = f"dim_{dim['name']}"
            w["left"].tag_configure(tag, font=(FONT_FAMILY, 9, "bold"), foreground=col_hex)
            left_seg.append((f"【{dim['name']} · {dim['grade']}】\n", tag))
            left_seg.append(("   " + dim["detail"] + "\n", "body"))
        self._diag_insert_segments(w["left"], left_seg)

        def p(v):
            return _diag_fp(v)

        mp = (diag or {}).get("ma_position") or {}
        right_seg = [
            ("一、关键价位参考\n", "h"),
            ("第一压力 R1：", "body"), (f"{p(lv.get('resistance1'))}", "sub"),
            ("      第二压力 R2：", "body"), (f"{p(lv.get('resistance2'))}\n", "num"),
            ("第一支撑 S1：", "body"), (f"{p(lv.get('support1'))}", "sub"),
            ("      第二支撑 S2：", "body"), (f"{p(lv.get('support2'))}\n", "num"),
            ("风控止损参考位：", "body"), (f"{p(lv.get('stop_ref'))}", "risk_title"),
            ("   （跌破建议严格控风险）\n", "muted"),
            (f"区间参考：20日高低 {p(lv.get('low_20'))} ~ {p(lv.get('high_20'))}   |   60日高低 {p(lv.get('low_60'))} ~ {p(lv.get('high_60'))}\n", "muted"),

            ("\n二、核心指标数值\n", "h"),
            (f"MA5 {p(lv.get('ma5'))}   MA10 {p(lv.get('ma10'))}   MA20 {p(lv.get('ma20'))}   MA60 {p(lv.get('ma60'))}\n", "num"),
            (f"五线分布：{mp.get('align_label', '')}，{mp.get('summary_text', '--')}\n", "body"),
            (f"MACD：DIF {lv.get('dif', 0):.3f} / DEA {lv.get('dea', 0):.3f} / 柱 {lv.get('hist', 0):+.3f}\n", "num"),
            (f"KDJ：K {lv.get('kdj_k', 0):.1f} / D {lv.get('kdj_d', 0):.1f} / J {lv.get('kdj_j', 0):.1f}\n", "num"),
            (f"RSI：RSI6 {lv.get('rsi6', 0):.1f} / RSI14 {lv.get('rsi14', 0):.1f}      BIAS20 {lv.get('bias20', 0):+.2f}%\n", "num"),
            (f"BOLL：上 {p(lv.get('boll_up'))} / 中 {p(lv.get('boll_mid'))} / 下 {p(lv.get('boll_low'))}\n", "num"),
            (f"量能与波动：量比 {lv.get('vol_ratio', 0):.2f} / ATR14 {p(lv.get('atr14'))}（{lv.get('atr_pct', 0):.2f}%）\n", "num"),
            (f"阶段涨跌与回撤：5日 {lv.get('chg5', 0):+.2f}% / 20日 {lv.get('chg20', 0):+.2f}% / 20日最大回撤 {lv.get('mdd20', 0):.1f}%\n", "num"),

            ("\n三、空仓 / 观望者参考策略\n", "h"),
            (diag.get("plan", {}).get("buy", "") + "\n", "body"),

            ("\n四、已持仓者参考策略\n", "h"),
            (diag.get("plan", {}).get("hold", "") + "\n", "body"),

            ("\n五、指标使用须知\n", "h"),
            (f"· 分析基于 {diag.get('bar_count', 0)} 根日K线（截至 {diag.get('last_date', '--')}）与实时行情快照，盘中指标随价格波动会动态变化。\n"
             "· 评分越高代表当前趋势、动量与量价共振越强，但不代表未来必然上涨；超买高乖离往往也出现在高分阶段。\n"
             "· 支撑/压力位为均线、布林与阶段高低点的规则化推导，有效跌破/突破后原参考意义失效，请结合成交量确认。", "muted"),
        ]
        self._diag_insert_segments(w["right"], right_seg)



    def _diag_score_text(self, secid: str) -> str:
        ent = self._diag_cache.get(secid)
        if ent and not ent[1].get("insufficient") and ent[1].get("score") is not None:
            return f"{ent[1]['score']} {ent[1]['rating']}"
        return "计算中…"


    def _trade_advice_text(self, secid: str) -> str:
        ent = getattr(self, "_diag_cache", {}).get(secid)
        if ent and ent[1] and not ent[1].get("insufficient"):
            q = (self.stocks or {}).get(secid)
            adv = build_trade_advice(ent[1], q.price if q is not None else None)
            return adv["short_label"]
        return "计算中…"

    def _update_watch_score_cell(self, secid: str) -> None:
        if not secid or not hasattr(self, "stock_tree") or not self.stock_tree.exists(secid):
            return
        cols = tuple(self.stock_tree.cget("columns"))
        vals = list(self.stock_tree.item(secid, "values"))
        if len(vals) != len(cols):
            return
        changed = False
        for col_name, fn in (("diag_score", self._diag_score_text), ("trade_advice", self._trade_advice_text)):
            if col_name in cols:
                idx = cols.index(col_name)
                new_text = fn(secid)
                if vals[idx] != new_text:
                    vals[idx] = new_text
                    changed = True
        if changed:
            self.stock_tree.item(secid, values=tuple(vals))


    def _schedule_watch_diag_batch(self, max_age: float = 60.0, delay_ms: int = 450) -> None:
        self._init_diag_lazy()
        if not self.watchlist or self.closed:
            return
        old_job = getattr(self, "_diag_batch_job", None)
        if old_job is not None:
            try:
                self.after_cancel(old_job)
            except (tk.TclError, ValueError):
                pass
        try:
            self._diag_batch_job = self.after(int(delay_ms), lambda: self._start_watch_diag_batch(max_age))
        except tk.TclError:
            self._diag_batch_job = None


    def _start_watch_diag_batch(self, max_age: float = 60.0) -> None:
        self._init_diag_lazy()
        self._diag_batch_job = None
        if self.closed or not self.watchlist:
            return
        if getattr(self, "_diag_batch_running", False):
            return
        now = time.monotonic()
        targets = []
        for s in self.watchlist:
            ent = self._diag_cache.get(s)
            if ent is not None and now - ent[0] < max_age and not ent[1].get("insufficient"):
                continue
            if s in self._diag_inflight:
                continue
            targets.append(s)
        if not targets:
            return

        self._diag_batch_running = True
        self._diag_batch_last_start = now
        self._diag_batch_inflight = set(targets)
        quotes_snapshot = {s: self.stocks.get(s) for s in targets}

        def fetch_one(secid: str):
            import stock_client
            try:
                q = quotes_snapshot.get(secid)
                if q is None or q.price is None:
                    try:
                        q = stock_client._fetch_tencent_quotes([secid], 6).get(secid) or q
                    except Exception:
                        pass
                data = stock_client.fetch_kline_data(secid, 680, 8, include_periods=False)
                diag = compute_technical_diagnosis(data.get("daily") or [], q)
                meta = {}
                if q is not None:
                    meta = {"name": q.name, "symbol": q.symbol, "market": q.market, "price": q.price, "change_percent": q.change_percent, "pe": q.pe, "turnover_rate": q.turnover_rate}
                return (secid, diag, meta)
            except Exception:
                return (secid, None, {})

        def coordinator():
            from concurrent.futures import ThreadPoolExecutor, as_completed
            try:
                with ThreadPoolExecutor(max_workers=3) as ex:
                    futs = [ex.submit(fetch_one, s) for s in targets]
                    for fut in as_completed(futs):
                        if self.closed:
                            break
                        try:
                            res = fut.result()
                        except Exception:
                            continue
                        try:
                            self.after(0, lambda r=res: self._on_watch_diag_item(*r))
                        except (tk.TclError, RuntimeError):
                            break
            except Exception:
                pass
            try:
                self.after(0, self._on_watch_diag_batch_done)
            except (tk.TclError, RuntimeError):
                pass

        threading.Thread(target=coordinator, daemon=True).start()


    def _on_watch_diag_item(self, secid: str, diag, meta: dict) -> None:
        self._init_diag_lazy()
        inflight = getattr(self, "_diag_batch_inflight", None)
        if inflight is not None:
            inflight.discard(secid)
        if diag is not None and not diag.get("insufficient"):
            _prev = self._diag_cache.get(secid)
            if not _prev or not _prev[1] or _prev[1].get("insufficient") or diag.get("bar_count", 0) >= _prev[1].get("bar_count", 0):
                self._diag_cache[secid] = (time.monotonic(), diag)
            if meta:
                self._diag_meta[secid] = meta
            while len(self._diag_cache) > 80:
                self._diag_cache.pop(next(iter(self._diag_cache)), None)
            self._update_watch_score_cell(secid)


    def _on_watch_diag_batch_done(self) -> None:
        self._diag_batch_running = False
        self._diag_batch_inflight = set()
        try:
            if self.closed:
                return
            # 若用户正在按技术评分排序，批量算分完成后统一重排一次（保留选中项）
            if getattr(self, "stock_sort_column", "") == "diag_score" and self._is_watchlist_visible():
                self._render_stocks()
            if self._is_daily_checkup_visible():
                self._render_daily_checkup()
        except tk.TclError:
            pass



    def _apply_ma_selection(self, periods) -> None:
        clean_list = []
        for item in (periods or ()):
            try:
                ip = int(item)
            except (TypeError, ValueError):
                continue
            if ip > 0 and ip not in clean_list:
                clean_list.append(ip)
        clean = tuple(sorted(clean_list))
        self._ma_periods_selected = clean
        if hasattr(self, "kline_chart") and self.kline_chart is not None:
            self.kline_chart.ma_periods = clean
            self.kline_chart._draw()
        self._update_ma_menu_label()
        vars_map = getattr(self, "_ma_check_vars", None)
        if vars_map:
            for p, var in vars_map.items():
                target = p in clean
                if var.get() != target:
                    var.set(target)
        lbl = getattr(self, "_ma_sel_count_lbl", None)
        if lbl is not None:
            try:
                lbl.configure(text=f"当前已选 {len(clean)} 条均线")
            except tk.TclError:
                pass


    def _update_ma_menu_label(self) -> None:
        lbl = getattr(self, "ma_menu_lbl", None)
        if lbl is None:
            return
        periods = getattr(self, "_ma_periods_selected", DEFAULT_MA_PERIODS)
        if not periods:
            txt = "  均线:关闭 ▾  "
        else:
            joined = "/".join(str(p) for p in periods)
            txt = f"  均线:{joined} ▾  " if len(joined) <= 15 else f"  均线:{len(periods)}条 ▾  "
        try:
            lbl.configure(text=txt)
        except tk.TclError:
            pass


    def _apply_ma_preset(self, periods) -> None:
        self._apply_ma_selection(periods)


    def _on_ma_checks_changed(self) -> None:
        vars_map = getattr(self, "_ma_check_vars", None)
        if not vars_map:
            return
        self._apply_ma_selection([p for p, v in vars_map.items() if v.get()])


    def _open_ma_settings(self, _event=None) -> None:
        current = list(getattr(self, "_ma_periods_selected", DEFAULT_MA_PERIODS))
        self._ma_periods_selected = tuple(current)
        self._ma_check_vars = {p: tk.BooleanVar(value=p in current) for p in MA_AVAILABLE_PERIODS}

        old = getattr(self, "_ma_settings_win", None)
        if old is not None:
            try:
                if old.winfo_exists():
                    old.deiconify()
                    old.lift()
                    return
            except tk.TclError:
                pass

        win = tk.Toplevel(self)
        self._ma_settings_win = win
        win.title("均线系统设置")
        win.configure(bg=UI_BG)
        win.resizable(False, False)
        win.transient(self)
        x = max(0, self.winfo_rootx() + self.winfo_width() - 490)
        y = max(0, self.winfo_rooty() + 180)
        win.geometry(f"450x540+{x}+{y}")

        def _close():
            self._ma_settings_win = None
            try:
                win.destroy()
            except tk.TclError:
                pass

        win.protocol("WM_DELETE_WINDOW", _close)

        tk.Label(win, text="均线系统设置", font=(FONT_FAMILY, 13, "bold"), fg=UI_TEXT, bg=UI_BG, anchor="w").pack(fill="x", padx=16, pady=(12, 2))
        tk.Label(win, text="快捷方案一键切换，或自由勾选周期；标签颜色即图中均线颜色", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_BG, anchor="w").pack(fill="x", padx=16, pady=(0, 8))

        presets_box = tk.Frame(win, bg=UI_CARD, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        presets_box.pack(fill="x", padx=14, pady=(0, 8))
        tk.Label(presets_box, text="快捷均线方案", font=(FONT_FAMILY, 9, "bold"), fg="#7CC4FF", bg=UI_CARD, anchor="w").pack(fill="x", padx=12, pady=(8, 4))
        pg = tk.Frame(presets_box, bg=UI_CARD)
        pg.pack(fill="x", padx=10, pady=(0, 10))
        for c in range(2):
            pg.columnconfigure(c, weight=1, uniform="mp")

        preset_defs = [
            ("经典均线 (5/10/20/60)", (5, 10, 20, 60)),
            ("新均线 (5/21/34/55)", (5, 21, 34, 55)),
            ("指定四线 (21/34/55/610)", (21, 34, 55, 610)),
            ("长牛周期 (60/120/250/610)", (60, 120, 250, 610)),
        ]
        for i, (title, ps) in enumerate(preset_defs):
            b = self._button(pg, title, lambda ps=ps: self._apply_ma_preset(ps), kind="secondary", small=True, height=30)
            b.grid(row=i // 2, column=i % 2, sticky="nsew", padx=4, pady=4)

        custom_box = tk.Frame(win, bg=UI_CARD, highlightthickness=1, highlightbackground=UI_BORDER, bd=0)
        custom_box.pack(fill="x", padx=14, pady=(0, 8))
        tk.Label(custom_box, text="自定义勾选（立即生效）", font=(FONT_FAMILY, 9, "bold"), fg="#7CC4FF", bg=UI_CARD, anchor="w").pack(fill="x", padx=12, pady=(8, 6))
        cg = tk.Frame(custom_box, bg=UI_CARD)
        cg.pack(fill="x", padx=10, pady=(0, 10))
        for c in range(3):
            cg.columnconfigure(c, weight=1, uniform="mc")
        for i, p in enumerate(MA_AVAILABLE_PERIODS):
            col = MA_COLORS.get(p, UI_TEXT)
            cb = tk.Checkbutton(
                cg, text=f"MA{p} · {p}日线", variable=self._ma_check_vars[p],
                indicatoron=False, command=self._on_ma_checks_changed,
                font=(FONT_FAMILY, 9, "bold"), fg=col, activeforeground=col, bg=UI_CARD, activebackground=UI_CARD,
                selectcolor="#162B44", relief="flat", bd=0, highlightthickness=1, highlightbackground=UI_BORDER,
                cursor="hand2", height=2,
            )
            cb.grid(row=i // 3, column=i % 3, sticky="nsew", padx=4, pady=4)

        bottom = tk.Frame(win, bg=UI_BG)
        bottom.pack(fill="x", padx=14, pady=(2, 12))
        self._ma_sel_count_lbl = tk.Label(bottom, text=f"当前已选 {len(current)} 条均线", font=(FONT_FAMILY, 8), fg=UI_MUTED, bg=UI_BG, anchor="w")
        self._ma_sel_count_lbl.pack(side="left")
        self._button(bottom, "关闭", _close, kind="primary", small=True).pack(side="right")
        self._button(bottom, "清空", lambda: self._apply_ma_preset(()), kind="secondary", small=True).pack(side="right", padx=(0, 6))
        self._button(bottom, "全选", lambda: self._apply_ma_preset(MA_AVAILABLE_PERIODS), kind="secondary", small=True).pack(side="right", padx=(0, 6))



    def _on_alert_cond_changed(self, _event=None) -> None:
        cond_key = ALERT_COND_LABEL_TO_KEY.get(self.alert_cond_var.get(), "price_above")
        if cond_key.startswith("ma_price_"):
            self.alert_val_var.set("21")
            self.alert_status_var.set("均线条件用法：数值栏填均线周期天数（2~610 整数，如 5 / 10 / 20 / 21 / 34 / 55 / 120 / 250 / 610）。盘中按最新价实时判定。")
            return
        if cond_key in ("ma_gold_cross", "ma_dead_cross"):
            self.alert_val_var.set("5,21")
            self.alert_status_var.set("均线金叉/死叉用法：数值栏填「短周期,长周期」（如 5,21 或 5,34，短周期须小于长周期，2~610）。盘中金叉/死叉实时提醒。")
            return
        self._fill_alert_current_price(keep_existing=True)


    def _prefill_ma_alert_for_secid(self, secid: str, cond_key: str = "ma_price_cross_up") -> None:
        if not secid:
            return
        self._select_stock_subtab(4)
        if hasattr(self, "alert_combo_var"):
            self.alert_combo_var.set("")
        symbol = secid.split(".", 1)[1] if "." in secid else secid
        self.alert_code_var.set(symbol)
        label = ALERT_COND_MAP.get(cond_key, ALERT_CONDITIONS[4][1])
        self.alert_cond_var.set(label)
        self.alert_val_var.set("5,21" if cond_key in ("ma_gold_cross", "ma_dead_cross") else "21")
        self.alert_status_var.set(
            f"已填入 {symbol} 均线预警（默认 {label}，数值={self.alert_val_var.get()}）。可在「预警条件」下拉切换上穿/下穿/高于/低于/金叉/死叉，确认后点「添加预警」。"
        )
        self._toast(f"已填入 {symbol} 的均线预警条件")



def enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass


def main() -> None:
    enable_dpi_awareness()
    try:
        config = load_config()
        app = NewsApp(config)
        app.mainloop()
    except Exception as exc:
        try:
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror("全球要闻无法启动", str(exc))
            root.destroy()
        except tk.TclError:
            pass


if __name__ == "__main__":
    main()
