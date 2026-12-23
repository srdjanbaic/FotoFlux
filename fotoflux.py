#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import tkinter as tk
from tkinter import ttk, colorchooser, filedialog, messagebox
from PIL import (
    Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageOps,
    ImageStat, ImageTk
)

import os
import shutil
import subprocess
import sys
import threading
import time
from types import ModuleType


APP_NAME = "FotoFlux"
VERSION = "1.1.0"

OPEN_EXTENSIONS = (
    "jpg", "jpeg", "png", "webp", "bmp", "tif", "tiff", "gif"
)
SAVE_EXTENSIONS = ("jpg", "jpeg", "png", "webp", "tif", "tiff", "bmp")

# Undo keeps at most this many steps and roughly this much image data.
MAX_UNDO_STEPS = 20
MAX_UNDO_BYTES = 1024 * 1024 * 1024

MAX_ZOOM = 8.0
MAX_PIXELS = 200_000_000

CROP_RATIOS = {
    "Free": None, "Original": "original", "1:1": 1.0,
    "4:3": 4 / 3, "3:2": 3 / 2, "16:9": 16 / 9,
    "3:4": 3 / 4, "2:3": 2 / 3, "9:16": 9 / 16
}

# (brightness, contrast, saturation, sharpness, blur, temperature)
NEUTRAL_ADJUSTMENTS = (1.0, 1.0, 1.0, 1.0, 0.0, 0.0)

# EXIF tags that describe how the source file stored its pixels. They are
# wrong for a newly written file, so they are not copied to it.
EXIF_STORAGE_TAGS = (
    254, 255, 256, 257, 258, 259, 262, 266, 273, 277, 278, 279, 284, 317,
    320, 322, 323, 324, 325, 330, 338, 339, 347, 513, 514, 529, 530, 531,
    532, 700, 34377, 34675, 37724
)


def to_8bit(image):
    """Scale a 16/32-bit or floating point grayscale image to 8 bits."""
    if image.mode.startswith("I;16"):
        low, high = 0, 65535
        image = image.convert("I")
    else:
        low, high = image.getextrema()
        if image.mode == "I" and low >= 0:
            low = 0
            high = 255 if high <= 255 else max(high, 65535)

    if high <= low:
        return image.convert("L")

    factor = 255.0 / (high - low)
    offset = -low * factor
    return image.convert("F").point(
        lambda x: x * factor + offset
    ).convert("L")


def split_alpha(image):
    """Return the RGB part and the transparency channel (or None)."""
    if image.mode == "RGBA":
        return image.convert("RGB"), image.getchannel("A")
    return image.convert("RGB"), None


def join_alpha(image, alpha):
    if alpha is None:
        return image
    image = image.convert("RGB")
    image.putalpha(alpha)
    return image


def skip_unused_matting():
    """Let rembg load without PyMatting and Numba.

    FotoFlux only asks rembg for the mask and never uses its alpha matting,
    but importing it takes up to a minute the first time and adds about
    180 MB to the package.
    """
    for name in (
        "pymatting", "pymatting.alpha", "pymatting.alpha.estimate_alpha_cf",
        "pymatting.foreground", "pymatting.foreground.estimate_foreground_ml",
        "pymatting.util", "pymatting.util.util"
    ):
        if name not in sys.modules:
            module = ModuleType(name)
            module.__getattr__ = lambda attribute: None
            sys.modules[name] = module


def contrast_level(image):
    """Average brightness, the fixed point of the Contrast adjustment."""
    return ImageStat.Stat(image.convert("L")).mean[0]


def blur_masked(image, mask, radius):
    """Blur only the area that is white in mask.

    The colors outside of it do not bleed in, so a blurred background gets no
    glow around the subject. Needs numpy and SciPy, which rembg installs.
    """
    import numpy as np
    from scipy.ndimage import gaussian_filter

    # A strong blur has no fine detail and can be calculated on a small copy.
    factor = max(1.0, radius / 4.0)
    size = (
        max(1, round(image.width / factor)),
        max(1, round(image.height / factor))
    )
    # Leave out the soft edge of the mask: its colors are mixed.
    solid = mask.point(lambda x: max(0, x - 128) * 2)
    weight = np.asarray(
        solid.resize(size, Image.Resampling.BOX), dtype=np.float32
    ) / 255.0
    small = np.asarray(
        image.resize(size, Image.Resampling.BOX), dtype=np.float32
    )
    sigma = radius / factor
    total = gaussian_filter(weight, sigma)
    result = small.copy()
    usable = total > 1e-3

    for channel in range(3):
        blurred = gaussian_filter(small[..., channel] * weight, sigma)
        result[..., channel][usable] = blurred[usable] / total[usable]

    return Image.fromarray(
        result.clip(0, 255).astype(np.uint8)
    ).resize(image.size, Image.Resampling.BICUBIC)


def cut_out(image, mask):
    """Return the RGB image with clean subject colors along the mask edge."""
    radius = max(3.0, min(image.size) / 200.0)
    edge = mask.point(lambda x: 0 if x > 245 else 255)
    return Image.composite(blur_masked(image, mask, radius), image, edge)


class FotoFlux:

    def __init__(self, root):
        self.root = root
        self.root.title(f"{APP_NAME} {VERSION} - Linux Photo Editor")
        self.root.geometry("1250x800")
        self.root.minsize(950, 650)

        self.original = None
        self.current = None
        self.right_effect_base = None
        self.preview_image = None
        self.exif = None
        self.icc_profile = None
        self.undo_stack = []
        self.redo_stack = []
        self.saved_state = None
        self.image_path = None
        self._updating_sliders = False
        self._preview_after_id = None
        self.selective_blur_strength = tk.DoubleVar(value=12.0)
        self._selective_busy = False
        self._rembg_session = None
        self._image_revision = 0
        self._busy = False
        self._scaled_cache = None
        self._contrast_cache = None
        self._mask_cache = None
        self._last_filter = None
        self._strength_after_id = None
        self.filter_strength = tk.DoubleVar(value=100.0)

        # View: zoom None fits the image into the window.
        self.zoom = None
        self.view_center = (0.5, 0.5)
        self.view = (1.0, 0.0, 0.0)
        self._comparing = False
        self._drag = None

        # Crop rectangle in image pixels, or None when not cropping.
        self.crop_box = None
        self.crop_image = None
        self.crop_ratio = tk.StringVar(value="Free")
        self._sliders = []

        self.brightness = tk.DoubleVar(value=1.0)
        self.contrast = tk.DoubleVar(value=1.0)
        self.saturation = tk.DoubleVar(value=1.0)
        self.sharpness = tk.DoubleVar(value=1.0)
        self.blur = tk.DoubleVar(value=0.0)
        self.temperature = tk.DoubleVar(value=0.0)

        self.filters = [
            ("Original", "Original"),
            ("Black & White", "bw"),
            ("Classic Mono", "classic_mono"),
            ("Noir", "noir"),
            ("Silver", "silver"),
            ("Sepia", "sepia"),
            ("Vintage", "vintage"),
            ("Retro 70s", "retro70"),
            ("Retro 80s", "retro80"),
            ("Polaroid", "polaroid"),
            ("Old Photo", "old_photo"),
            ("Faded Film", "faded"),
            ("Warm Film", "warm_film"),
            ("Cool Film", "cool_film"),
            ("Cinematic", "cinematic"),
            ("Teal & Orange", "teal_orange"),
            ("Drama", "drama"),
            ("Moody", "moody"),
            ("Dark Mood", "dark"),
            ("Night", "night"),
            ("Golden Hour", "golden"),
            ("Sunset", "sunset"),
            ("Summer", "summer"),
            ("Winter", "winter"),
            ("Autumn", "autumn"),
            ("Spring", "spring"),
            ("Pastel", "pastel"),
            ("Soft Colors", "soft"),
            ("Vivid", "vivid"),
            ("Color Boost", "color_boost"),
            ("Color Pop", "color_pop"),
            ("Oversaturated", "oversaturated"),
            ("Dreamy", "dreamy"),
            ("Soft Focus", "soft_focus"),
            ("Glow", "glow"),
            ("Romantic", "romantic"),
            ("Bright", "bright"),
            ("High Contrast", "high_contrast"),
            ("Matte", "matte"),
            ("Fade", "fade"),
            ("Dramatic B&W", "dramatic_bw"),
            ("Vintage Warm", "vintage_warm"),
            ("Vintage Cool", "vintage_cool"),
            ("Kodak Style", "kodak"),
            ("Fuji Style", "fuji"),
            ("Lomo", "lomo"),
            ("HDR Style", "hdr"),
            ("Sharpen", "sharpen"),
            ("Gaussian Blur", "gaussian"),
            ("Pixelate", "pixelate"),
            ("Posterize", "posterize"),
        ]

        # Before 8.6.14, Tk's own file dialog takes the text color from the
        # desktop theme but always has a white list, so names vanish with a
        # dark theme. The released package is built with such a version.
        self.root.option_add("*TkFDialog*Canvas.foreground", "black", 80)
        self.root.option_add("*__tk_filedialog*Canvas.foreground", "black", 80)

        self.build_interface()
        self.update_display()
        self.root.protocol("WM_DELETE_WINDOW", self.close)

    # --------------------------------------------------
    # INTERFACE
    # --------------------------------------------------

    def build_interface(self):

        self.root.configure(bg="#171923")

        style = ttk.Style()
        style.theme_use("clam")

        # Consistent modern dark theme with a violet accent.
        style.configure(
            "TButton",
            padding=(10, 7),
            background="#343a50",
            foreground="#eef0ff",
            borderwidth=0,
            focusthickness=0,
            font=("Sans", 9)
        )
        style.map(
            "TButton",
            background=[("active", "#454d68"), ("pressed", "#2c3144")],
            foreground=[("disabled", "#737b94")]
        )
        style.configure(
            "Primary.TButton",
            padding=(11, 8),
            background="#6558d3",
            foreground="#ffffff",
            borderwidth=0,
            font=("Sans", 9, "bold")
        )
        style.map(
            "Primary.TButton",
            background=[("active", "#796cf0"), ("pressed", "#5145b5")]
        )
        style.configure(
            "TEntry",
            padding=7,
            fieldbackground="#1b2030",
            foreground="#eef0ff",
            insertcolor="#ffffff",
            bordercolor="#3b4052",
            lightcolor="#3b4052",
            darkcolor="#3b4052"
        )
        style.configure(
            "TScrollbar",
            background="#343a50",
            troughcolor="#1d2030",
            bordercolor="#1d2030",
            arrowcolor="#c7cbea"
        )

        style.configure(
            "TLabel",
            background="#242838",
            foreground="#eef0ff"
        )

        style.configure(
            "TFrame",
            background="#242838"
        )

        style.configure(
            "TNotebook",
            background="#242838"
        )

        style.configure(
            "TNotebook.Tab",
            padding=(10, 6)
        )

        # TOP BAR

        topbar = tk.Frame(
            self.root,
            bg="#1d2030",
            height=62
        )

        topbar.pack(
            side=tk.TOP,
            fill=tk.X
        )

        topbar.pack_propagate(False)

        title = tk.Label(
            topbar,
            text="FotoFlux",
            font=("Sans", 20, "bold"),
            fg="#ffffff",
            bg="#1d2030"
        )

        title.pack(
            side=tk.LEFT,
            padx=20
        )

        version = tk.Label(
            topbar,
            text=f"PHOTO EDITOR  •  VERSION {VERSION}",
            font=("Sans", 9),
            fg="#a7adc4",
            bg="#1d2030"
        )

        version.pack(
            side=tk.LEFT,
            padx=8
        )

        ttk.Button(
            topbar,
            text="＋  Open Image",
            command=self.open_image,
            style="Primary.TButton"
        ).pack(
            side=tk.RIGHT,
            padx=10,
            pady=8
        )

        ttk.Button(
            topbar,
            text="Save As",
            command=self.save_image
        ).pack(
            side=tk.RIGHT,
            padx=5,
            pady=8
        )

        # MAIN AREA

        main = tk.Frame(
            self.root,
            bg="#171923"
        )

        main.pack(
            fill=tk.BOTH,
            expand=True
        )

        # LEFT PANEL

        left = tk.Frame(
            main,
            bg="#242838",
            width=245
        )

        left.pack(
            side=tk.LEFT,
            fill=tk.Y
        )

        left.pack_propagate(False)

        left_canvas = tk.Canvas(
            left,
            bg="#242838",
            highlightthickness=0,
            borderwidth=0
        )

        left_scrollbar = ttk.Scrollbar(
            left,
            orient=tk.VERTICAL,
            command=left_canvas.yview
        )

        left_canvas.configure(
            yscrollcommand=left_scrollbar.set
        )

        left_scrollbar.pack(
            side=tk.RIGHT,
            fill=tk.Y
        )

        left_canvas.pack(
            side=tk.LEFT,
            fill=tk.BOTH,
            expand=True
        )

        controls = tk.Frame(
            left_canvas,
            bg="#242838"
        )

        controls_window = left_canvas.create_window(
            (0, 0),
            window=controls,
            anchor=tk.NW
        )

        def update_left_scrollregion(event=None):
            left_canvas.configure(
                scrollregion=left_canvas.bbox("all")
            )

        def resize_left_controls(event):
            left_canvas.itemconfigure(
                controls_window,
                width=event.width
            )

        controls.bind(
            "<Configure>",
            update_left_scrollregion
        )

        left_canvas.bind(
            "<Configure>",
            resize_left_controls
        )

        self.left_canvas = left_canvas

        tk.Label(
            controls,
            text="IMAGE ADJUSTMENTS",
            font=("Sans", 10, "bold"),
            bg="#242838",
            fg="#ffffff"
        ).pack(
            anchor=tk.W,
            padx=15,
            pady=(18, 14)
        )

        self.create_slider(
            controls,
            "Brightness",
            self.brightness,
            0.0,
            2.0
        )

        self.create_slider(
            controls,
            "Contrast",
            self.contrast,
            0.0,
            2.0
        )

        self.create_slider(
            controls,
            "Saturation",
            self.saturation,
            0.0,
            2.0
        )

        self.create_slider(
            controls,
            "Sharpness",
            self.sharpness,
            0.0,
            3.0
        )

        self.create_slider(
            controls,
            "Blur",
            self.blur,
            0.0,
            10.0
        )

        self.create_slider(
            controls,
            "Temperature",
            self.temperature,
            -100.0,
            100.0
        )

        ttk.Button(
            controls,
            text="Apply Adjustments",
            command=self.apply_adjustments,
            style="Primary.TButton"
        ).pack(
            fill=tk.X,
            padx=12,
            pady=(12, 5)
        )

        ttk.Button(
            controls,
            text="Reset Adjustments",
            command=self.reset_adjustments
        ).pack(
            fill=tk.X,
            padx=12,
            pady=5
        )

        def button_row(items, top=3):
            row = tk.Frame(controls, bg="#242838")
            row.pack(fill=tk.X, padx=12, pady=(top, 3))
            for column, (text, command) in enumerate(items):
                row.columnconfigure(column, weight=1, uniform="row")
                ttk.Button(
                    row, text=text, command=command, style="Small.TButton"
                ).grid(
                    row=0, column=column, sticky="ew",
                    padx=(0 if column == 0 else 3, 0)
                )

        style.configure(
            "Small.TButton", padding=(2, 7), width=1, font=("Sans", 8)
        )

        button_row((
            ("Crop", self.start_crop),
            ("Resize", self.resize_dialog)
        ), top=14)
        button_row((
            ("Rotate Left", lambda: self.rotate(90)),
            ("Rotate Right", lambda: self.rotate(-90))
        ))
        button_row((
            ("Flip Horizontal", self.flip_horizontal),
            ("Flip Vertical", self.flip_vertical)
        ))
        button_row((
            ("Undo", self.undo),
            ("Redo", self.redo)
        ), top=14)
        button_row((("Reset Image", self.reset_image),))

        # CENTER IMAGE VIEW

        center = tk.Frame(
            main,
            bg="#151925"
        )

        center.pack(
            side=tk.LEFT,
            fill=tk.BOTH,
            expand=True
        )

        # The bar below the image: zoom, or the crop options while cropping.
        view_bar = tk.Frame(center, bg="#1d2030", height=44)
        view_bar.pack(side=tk.BOTTOM, fill=tk.X)
        view_bar.pack_propagate(False)

        style.configure(
            "TCombobox", fieldbackground="#1b2030", background="#343a50",
            foreground="#eef0ff", arrowcolor="#c7cbea", padding=4
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", "#1b2030")],
            foreground=[("readonly", "#eef0ff")],
            selectbackground=[("readonly", "#1b2030")],
            selectforeground=[("readonly", "#eef0ff")]
        )
        for option, value in (
            ("background", "#1b2030"), ("foreground", "#eef0ff"),
            ("selectBackground", "#6558d3"), ("selectForeground", "#ffffff")
        ):
            self.root.option_add(f"*TCombobox*Listbox.{option}", value, 80)

        def bar_button(parent, text, command, width=None, **options):
            button = ttk.Button(
                parent, text=text, command=command, width=width, **options
            )
            button.pack(side=tk.LEFT, padx=3, pady=6)
            return button

        self.zoom_bar = tk.Frame(view_bar, bg="#1d2030")
        self.zoom_bar.pack()
        style.configure("Bar.TButton", padding=(6, 5))
        bar_button(self.zoom_bar, "−", lambda: self.zoom_by(1 / 1.25), 3,
                   style="Bar.TButton")
        self.zoom_label = tk.Label(
            self.zoom_bar, text="", width=6, bg="#1d2030", fg="#eef0ff",
            font=("Sans", 9)
        )
        self.zoom_label.pack(side=tk.LEFT)
        bar_button(self.zoom_bar, "+", lambda: self.zoom_by(1.25), 3,
                   style="Bar.TButton")
        bar_button(self.zoom_bar, "Fit", self.zoom_fit, 5, style="Bar.TButton")
        bar_button(self.zoom_bar, "100%", lambda: self.zoom_to(1.0), 6,
                   style="Bar.TButton")
        compare = bar_button(self.zoom_bar, "Hold to compare", None,
                             style="Bar.TButton")
        compare.bind("<ButtonPress-1>", lambda e: self.compare(True))
        compare.bind("<ButtonRelease-1>", lambda e: self.compare(False))

        self.crop_bar = tk.Frame(view_bar, bg="#1d2030")
        ratio = ttk.Combobox(
            self.crop_bar, textvariable=self.crop_ratio, state="readonly",
            values=list(CROP_RATIOS), width=9
        )
        ratio.pack(side=tk.LEFT, padx=3)
        ratio.bind("<<ComboboxSelected>>", self.on_crop_ratio)
        self.crop_label = tk.Label(
            self.crop_bar, text="", width=15, bg="#1d2030", fg="#eef0ff",
            font=("Sans", 9)
        )
        self.crop_label.pack(side=tk.LEFT)
        bar_button(self.crop_bar, "Cancel", self.end_crop, style="Bar.TButton")
        bar_button(self.crop_bar, "Apply Crop", self.apply_crop,
                   style="Primary.TButton").configure(padding=(8, 5))

        self.canvas = tk.Canvas(
            center,
            bg="#151925",
            highlightthickness=0
        )

        self.canvas.pack(
            fill=tk.BOTH,
            expand=True,
            padx=16,
            pady=16
        )

        self.canvas.bind(
            "<Configure>",
            self.on_canvas_resize
        )

        self.canvas.bind("<ButtonPress-1>", self.on_canvas_press)
        self.canvas.bind("<B1-Motion>", self.on_canvas_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_canvas_release)
        self.canvas.bind("<Double-Button-1>", self.on_canvas_double)
        self.canvas.bind("<Motion>", self.on_canvas_motion)

        # RIGHT FILTER PANEL

        right = tk.Frame(
            main,
            bg="#242838",
            width=260
        )

        right.pack(
            side=tk.RIGHT,
            fill=tk.Y
        )

        right.pack_propagate(False)

        tk.Label(
            right,
            text="FILTERS",
            font=("Sans", 10, "bold"),
            bg="#242838",
            fg="#ffffff"
        ).pack(
            anchor=tk.W,
            padx=15,
            pady=(18, 14)
        )

        self.filter_search = tk.StringVar()

        search = ttk.Entry(
            right,
            textvariable=self.filter_search
        )

        search.pack(
            fill=tk.X,
            padx=10,
            pady=(0, 8)
        )

        search.insert(
            0,
            ""
        )

        self.filter_search.trace_add(
            "write",
            lambda *args: self.populate_filters()
        )

        # Keep the Original filter fixed above the scrollable filter list.
        original_button = ttk.Button(
            right,
            text="↺  Original",
            command=lambda: self.apply_filter("Original", "Original"),
            style="Original.TButton"
        )

        original_button.pack(
            fill=tk.X,
            padx=10,
            pady=(0, 8)
        )

        self.create_strength_slider(right)

        # AI-powered controls
        tk.Label(
            right, text="AI BACKGROUND TOOLS", font=("Sans", 9, "bold"),
            bg="#242838", fg="#ffffff"
        ).pack(anchor=tk.W, padx=12, pady=(3, 5))

        strength_frame = tk.Frame(right, bg="#242838")
        strength_frame.pack(fill=tk.X, padx=10, pady=(0, 4))
        tk.Label(
            strength_frame, text="Blur strength", bg="#242838", fg="#c7cbea",
            font=("Sans", 8)
        ).pack(anchor=tk.W)
        tk.Scale(
            strength_frame, variable=self.selective_blur_strength,
            from_=2, to=30, resolution=1, orient=tk.HORIZONTAL,
            bg="#242838", fg="#eef0ff", highlightthickness=0,
            troughcolor="#3b4052", activebackground="#9a8cff",
            sliderlength=16, width=10, bd=0, font=("Sans", 8)
        ).pack(fill=tk.X)

        blur_row = tk.Frame(right, bg="#242838")
        blur_row.pack(fill=tk.X, padx=10, pady=2)
        blur_row.columnconfigure((0, 1), weight=1, uniform="blur")

        self.background_blur_button = ttk.Button(
            blur_row, text="Blur Background", style="Small.TButton",
            command=lambda: self.apply_ai("background")
        )
        self.background_blur_button.grid(row=0, column=0, sticky="ew")

        self.foreground_blur_button = ttk.Button(
            blur_row, text="Blur Subject", style="Small.TButton",
            command=lambda: self.apply_ai("foreground")
        )
        self.foreground_blur_button.grid(
            row=0, column=1, sticky="ew", padx=(3, 0)
        )

        style.configure(
            "TMenubutton", padding=(10, 7), background="#6558d3",
            foreground="#ffffff", arrowcolor="#ffffff", borderwidth=0,
            font=("Sans", 9, "bold")
        )
        style.map(
            "TMenubutton",
            background=[("disabled", "#343a50"), ("active", "#796cf0")],
            foreground=[("disabled", "#737b94")]
        )
        self.background_menu_button = ttk.Menubutton(
            right, text="Change Background"
        )
        self.background_menu_button.pack(fill=tk.X, padx=10, pady=(2, 8))
        menu = tk.Menu(
            self.background_menu_button, tearoff=False,
            bg="#242838", fg="#eef0ff", activebackground="#6558d3",
            activeforeground="#ffffff", bd=0, font=("Sans", 10)
        )
        menu.add_command(
            label="Remove (transparent)",
            command=lambda: self.apply_ai("remove")
        )
        menu.add_command(
            label="Black & White", command=lambda: self.apply_ai("mono")
        )
        menu.add_command(label="Solid Color...", command=self.background_color)
        menu.add_command(label="Picture...", command=self.background_picture)
        self.background_menu_button.configure(menu=menu)

        style.configure(
            "Original.TButton",
            padding=(10, 9),
            background="#6558d3",
            foreground="#ffffff",
            font=("Sans", 10, "bold")
        )

        style.map(
            "Original.TButton",
            background=[("active", "#796cf0"), ("pressed", "#5145b5")],
            foreground=[("disabled", "#a7adc4")]
        )

        tk.Frame(
            right,
            bg="#3b4052",
            height=1
        ).pack(
            fill=tk.X,
            padx=10,
            pady=(0, 8)
        )

        filter_frame = tk.Frame(
            right,
            bg="#242838"
        )

        filter_frame.pack(
            fill=tk.BOTH,
            expand=True
        )

        self.filter_canvas = tk.Canvas(
            filter_frame,
            bg="#242838",
            highlightthickness=0
        )

        scrollbar = ttk.Scrollbar(
            filter_frame,
            orient=tk.VERTICAL,
            command=self.filter_canvas.yview
        )

        self.filter_canvas.configure(
            yscrollcommand=scrollbar.set
        )

        scrollbar.pack(
            side=tk.RIGHT,
            fill=tk.Y
        )

        self.filter_canvas.pack(
            side=tk.LEFT,
            fill=tk.BOTH,
            expand=True
        )

        self.filter_list_frame = tk.Frame(
            self.filter_canvas,
            bg="#242838"
        )

        self.filter_window = self.filter_canvas.create_window(
            (0, 0),
            window=self.filter_list_frame,
            anchor=tk.NW
        )

        self.filter_list_frame.bind(
            "<Configure>",
            lambda event: self.filter_canvas.configure(
                scrollregion=self.filter_canvas.bbox("all")
            )
        )

        self.filter_canvas.bind(
            "<Configure>",
            lambda event: self.filter_canvas.itemconfigure(
                self.filter_window,
                width=event.width
            )
        )

        self.populate_filters()

        # Scroll whichever side panel is under the pointer.
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.root.bind_all(sequence, self.scroll_panel)

        # KEYBOARD SHORTCUTS

        for key, command in (
            ("o", self.open_image),
            ("s", self.save_image),
            ("z", self.undo),
            ("y", self.redo)
        ):
            for symbol in (key, key.upper()):
                self.root.bind(
                    f"<Control-{symbol}>",
                    lambda event, run=command: self.run_shortcut(run)
                )

        for sequence, command in (
            ("<Control-Shift-Z>", self.redo),
            ("<Control-Shift-z>", self.redo),
            ("<Control-plus>", lambda: self.zoom_by(1.25)),
            ("<Control-equal>", lambda: self.zoom_by(1.25)),
            ("<Control-KP_Add>", lambda: self.zoom_by(1.25)),
            ("<Control-minus>", lambda: self.zoom_by(1 / 1.25)),
            ("<Control-KP_Subtract>", lambda: self.zoom_by(1 / 1.25)),
            ("<Control-0>", self.zoom_fit),
            ("<Control-1>", lambda: self.zoom_to(1.0)),
            ("<Return>", self.apply_crop),
            ("<KP_Enter>", self.apply_crop),
            ("<Escape>", self.end_crop)
        ):
            self.root.bind(
                sequence, lambda event, run=command: self.run_shortcut(run)
            )

        # BOTTOM BAR

        bottom = tk.Frame(
            self.root,
            bg="#1d2030",
            height=35
        )

        bottom.pack(
            side=tk.BOTTOM,
            fill=tk.X
        )

        bottom.pack_propagate(False)

        self.status = tk.Label(
            bottom,
            text="Ready - Open an image to begin",
            fg="#b8bfd6",
            bg="#1d2030",
            anchor=tk.W,
            font=("Sans", 9)
        )

        self.status.pack(
            fill=tk.BOTH,
            padx=14
        )

    def run_shortcut(self, command):

        command()
        return "break"

    def scroll_panel(self, event):

        try:
            widget = self.root.winfo_containing(event.x_root, event.y_root)
        except KeyError:
            # The pointer is over a native Tk dialog.
            return

        while widget is not None:
            if widget is self.canvas:
                up = event.num == 4 or event.delta > 0
                self.zoom_by(
                    1.25 if up else 1 / 1.25,
                    event.x_root - self.canvas.winfo_rootx(),
                    event.y_root - self.canvas.winfo_rooty()
                )
                return
            if widget in (self.left_canvas, self.filter_canvas):
                break
            widget = widget.master

        if widget is None or widget.yview() == (0.0, 1.0):
            return

        if event.num == 4 or event.delta > 0:
            widget.yview_scroll(-3, "units")
        else:
            widget.yview_scroll(3, "units")

    # --------------------------------------------------
    # BACKGROUND TASKS
    # --------------------------------------------------

    def run_task(self, message, work, finish):
        """Run work() in a thread, then finish(result, error) in the GUI.

        work() must not touch any Tk object. Editing is blocked meanwhile.
        """
        self.cancel_pending_preview()
        self.set_busy(True)
        self.status.config(text=message)
        outcome = {}

        def worker():
            try:
                outcome["result"] = work()
            except Exception as error:
                outcome["error"] = str(error) or type(error).__name__

        # Not a daemon thread: closing the window must not cut off a save.
        thread = threading.Thread(target=worker)
        thread.start()

        def poll():
            if thread.is_alive():
                self.root.after(20, poll)
                return
            self.set_busy(False)
            finish(outcome.get("result"), outcome.get("error"))

        self.root.after(5, poll)

    def set_busy(self, busy):

        self._busy = busy
        self.root.configure(cursor="watch" if busy else "")
        for slider in self._sliders:
            slider.configure(state=tk.DISABLED if busy else tk.NORMAL)

    # --------------------------------------------------
    # SLIDERS
    # --------------------------------------------------

    def create_slider(
        self,
        parent,
        name,
        variable,
        minimum,
        maximum
    ):

        frame = tk.Frame(
            parent,
            bg="#242838"
        )

        frame.pack(
            fill=tk.X,
            padx=12,
            pady=7
        )

        label = tk.Label(
            frame,
            text=name,
            bg="#242838",
            fg="#eef0ff",
            anchor=tk.W
        )

        label.pack(
            fill=tk.X
        )

        slider = tk.Scale(
            frame,
            variable=variable,
            from_=minimum,
            to=maximum,
            resolution=0.05 if name != "Temperature" else 1,
            orient=tk.HORIZONTAL,
            bg="#242838",
            fg="#eef0ff",
            highlightthickness=0,
            troughcolor="#3b4052",
            activebackground="#9a8cff",
            sliderlength=18,
            width=12,
            bd=0,
            font=("Sans", 8),
            command=self.on_adjustment_change
        )

        slider.pack(
            fill=tk.X
        )

        self._sliders.append(slider)

    def create_strength_slider(self, parent):

        frame = tk.Frame(parent, bg="#242838")
        frame.pack(fill=tk.X, padx=10, pady=(0, 6))
        tk.Label(
            frame, text="Filter strength (%)", bg="#242838", fg="#c7cbea",
            font=("Sans", 8)
        ).pack(anchor=tk.W)
        slider = tk.Scale(
            frame, variable=self.filter_strength,
            from_=0, to=100, resolution=5, orient=tk.HORIZONTAL,
            bg="#242838", fg="#eef0ff", highlightthickness=0,
            troughcolor="#3b4052", activebackground="#9a8cff",
            sliderlength=16, width=10, bd=0, font=("Sans", 8),
            command=self.on_strength_change
        )
        slider.pack(fill=tk.X)
        self._sliders.append(slider)

    # --------------------------------------------------
    # FILTER LIST
    # --------------------------------------------------

    def populate_filters(self):

        for widget in self.filter_list_frame.winfo_children():
            widget.destroy()

        search_text = self.filter_search.get().lower()

        for name, key in self.filters:

            # Original has its own fixed button above the scrollable list.
            if key == "Original":
                continue

            if search_text and search_text not in name.lower():
                continue

            button = ttk.Button(
                self.filter_list_frame,
                text=name,
                command=lambda k=key, n=name: self.apply_filter(k, n)
            )

            button.pack(
                fill=tk.X,
                padx=8,
                pady=2
            )

        self.filter_canvas.yview_moveto(0)

    # --------------------------------------------------
    # FILE DIALOGS
    # --------------------------------------------------

    def ask_path(self, title, extensions, save_as=None):
        """Ask for a file, with the desktop's dialog when it is available.

        save_as is the suggested path when saving. Returns "" if cancelled.
        """
        # Tk and Zenity both treat patterns as case-sensitive.
        patterns = [
            f"*.{variant}"
            for extension in extensions
            for variant in (extension, extension.upper())
        ]

        path = self.ask_path_zenity(title, patterns, save_as)

        if path is None:
            folder = self.dialog_folder()
            options = {
                "title": title,
                "parent": self.root,
                "initialdir": folder,
                "filetypes": [
                    ("Image files", " ".join(patterns)),
                    ("All files", "*")
                ]
            }
            if save_as:
                options["initialfile"] = os.path.basename(save_as)
                path = filedialog.asksaveasfilename(**options)
            else:
                path = filedialog.askopenfilename(**options)

        return path or ""

    def dialog_folder(self):

        if self.image_path:
            folder = os.path.dirname(os.path.abspath(self.image_path))
            if os.path.isdir(folder):
                return folder
        return os.path.expanduser("~")

    def ask_path_zenity(self, title, patterns, save_as):
        """Use the GTK file dialog. Returns None if it cannot be used."""
        program = shutil.which("zenity")
        if program is None:
            return None

        command = [
            program, "--file-selection", f"--title={title}",
            "--file-filter=Image files | " + " ".join(patterns),
            "--file-filter=All files | *"
        ]
        if save_as:
            # Zenity 4 always confirms overwriting, Zenity 3 needs the option.
            command += [
                "--save", "--confirm-overwrite", f"--filename={save_as}"
            ]
        else:
            # A plain folder makes Zenity 4.0 show its parent instead. A file
            # in it works everywhere, even if that file does not exist.
            command.append("--filename=" + (
                os.path.abspath(self.image_path) if self.image_path
                else os.path.join(self.dialog_folder(), "image")
            ))

        # The packaged program must not pass its bundled libraries on.
        environment = dict(os.environ)
        if getattr(sys, "frozen", False):
            original = environment.pop("LD_LIBRARY_PATH_ORIG", None)
            environment.pop("LD_LIBRARY_PATH", None)
            if original:
                environment["LD_LIBRARY_PATH"] = original

        try:
            process = subprocess.Popen(
                command, env=environment,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
            )
        except OSError:
            return None

        # Keep the window painted, but not usable, while the dialog is open.
        self.set_busy(True)
        # The dialog is a separate program, so it could end up hidden behind
        # this window. Step back when this window is activated meanwhile.
        bindings = [
            (event, self.root.bind(event, lambda e: self.root.lower(), "+"))
            for event in ("<FocusIn>", "<Button-1>")
        ]
        try:
            while process.poll() is None:
                self.root.update()
                time.sleep(0.02)
            for event, binding in bindings:
                self.root.unbind(event, binding)
            self.set_busy(False)
            self.root.lift()
        except tk.TclError:
            # The main window was closed.
            process.terminate()
            return ""

        output = os.fsdecode(process.stdout.read())
        process.stdout.close()

        if process.returncode == 0:
            return output.removesuffix("\n")
        if process.returncode == 1:
            return ""
        return None

    # --------------------------------------------------
    # OPEN IMAGE
    # --------------------------------------------------

    def open_image(self):

        if self._busy or not self.confirm_discard():
            return

        path = self.ask_path("Open Image", OPEN_EXTENSIONS)

        if path:
            self.open_path(path)

    def is_modified(self):

        if self.current is None:
            return False
        image, settings = self.saved_state
        return (
            self.current is not image or self.get_adjustments() != settings
        )

    def confirm_discard(self):

        return not self.is_modified() or messagebox.askyesno(
            "FotoFlux",
            "The image has unsaved changes. Discard them?",
            icon="warning", default="no"
        )

    def close(self):

        if self.confirm_discard():
            self.root.destroy()

    def open_path(self, path):

        try:

            with Image.open(path) as source:
                image, exif, icc_profile = self.load_image(source)

            # Images are never modified in place, so they can be shared.
            self.cancel_pending_preview()
            self.original = image
            self.current = image
            self.exif = exif
            self.icc_profile = icc_profile
            self.preview_image = None
            self.right_effect_base = None
            self.image_path = path
            self._image_revision += 1

            self.undo_stack.clear()
            self.redo_stack.clear()
            self._last_filter = None
            self._mask_cache = None
            self.zoom = None

            self.reset_slider_values()
            self.saved_state = (image, NEUTRAL_ADJUSTMENTS)

            self.status.config(
                text=f"Opened: {os.path.basename(path)}"
            )

            self.update_display()

        except Exception as error:

            messagebox.showerror(
                "Open Error",
                str(error)
            )

    def load_image(self, source):
        """Return the upright 8-bit image, its EXIF data and color profile."""
        image = ImageOps.exif_transpose(source)
        exif = image.getexif()
        icc_profile = image.info.get("icc_profile")

        # A CMYK or grayscale profile does not describe the RGB image.
        if image.mode not in ("RGB", "RGBA", "P"):
            icc_profile = None

        if image.mode.startswith("I") or image.mode == "F":
            image = to_8bit(image)

        if image.mode not in ("RGB", "RGBA"):
            transparent = (
                image.mode in ("LA", "PA", "La", "RGBa")
                or "transparency" in image.info
            )
            image = image.convert("RGBA" if transparent else "RGB")
        elif image.mode == "RGB" and "transparency" in image.info:
            image = image.convert("RGBA")

        image.load()
        return image, exif, icc_profile

    # --------------------------------------------------
    # DISPLAY
    # --------------------------------------------------

    def fit_zoom(self, image=None):

        image = image or self.current
        return min(
            1.0,
            max(1, self.canvas.winfo_width() - 40) / image.width,
            max(1, self.canvas.winfo_height() - 40) / image.height
        )

    def visible_region(self, image, zoom):
        """Return (box in image pixels, size on screen, position on screen)."""
        box, size, position = [], [], []

        for length, window, center in (
            (image.width, self.canvas.winfo_width(), self.view_center[0]),
            (image.height, self.canvas.winfo_height(), self.view_center[1])
        ):
            full = length * zoom
            if full <= window:
                offset = (window - full) / 2
            else:
                offset = min(0, max(
                    window - full, window / 2 - center * full
                ))
            # Whole screen pixels keep the 100% view perfectly sharp.
            offset = round(offset)
            start = max(0.0, -offset / zoom)
            end = min(float(length), (window - offset) / zoom)
            box.append((start, end))
            size.append(max(1, round((end - start) * zoom)))
            position.append(offset)

        return (
            (box[0][0], box[1][0], box[0][1], box[1][1]),
            tuple(size), tuple(position)
        )

    def scaled_current(self):
        """The visible part of the current image at screen size (cached)."""
        zoom = self.zoom or self.fit_zoom()
        box, size, position = self.visible_region(self.current, zoom)
        self.view = (zoom, *position)
        cache = self._scaled_cache

        if cache is None or cache[0] is not self.current or cache[1] != (
            box, size
        ):
            cache = self._scaled_cache = (
                self.current, (box, size),
                self.scale_region(self.current, box, size, zoom)
            )

        return cache[2]

    def scale_region(self, image, box, size, zoom):

        return image.resize(
            size,
            Image.Resampling.NEAREST if zoom >= 3
            else Image.Resampling.LANCZOS,
            box=box, reducing_gap=2.0
        )

    def on_canvas_resize(self, event=None):

        if self._busy:
            self.update_display()
        else:
            self.refresh_view()

    def refresh_view(self):
        """Show the current image, with any uncommitted slider values."""
        if self.current is None:
            return

        if self.crop_box is not None and self.current is not self.crop_image:
            self.end_crop(refresh=False)

        if self.get_adjustments() == NEUTRAL_ADJUSTMENTS:
            self.preview_image = None
            self.update_display()
        else:
            self.update_live_preview()

    def update_display(self):

        if self.current is None:
            return

        canvas_width = self.canvas.winfo_width()
        canvas_height = self.canvas.winfo_height()

        if canvas_width < 10 or canvas_height < 10:
            return

        if self._comparing:
            # Same place and size when possible, otherwise the whole image.
            same_size = self.original.size == self.current.size
            zoom = (self.zoom if same_size else None) or self.fit_zoom(
                self.original
            )
            box, size, position = self.visible_region(self.original, zoom)
            shown = self.scale_region(self.original, box, size, zoom)
        else:
            shown = self.scaled_current()
            zoom, *position = self.view
            if (
                self.preview_image is not None
                and self.preview_image.size == shown.size
            ):
                shown = self.preview_image

        if shown.mode == "RGBA":
            shown = self.on_checkerboard(shown)

        self.tk_image = ImageTk.PhotoImage(shown)
        self.canvas.delete("all")
        self.canvas.create_image(
            max(0, round(position[0])),
            max(0, round(position[1])),
            image=self.tk_image,
            anchor=tk.NW
        )
        self.zoom_label.config(text=f"{zoom * 100:.0f}%")
        self.draw_crop()

    def on_checkerboard(self, image):
        """Make transparency visible."""
        tile = Image.new("RGB", (256, 256), "#d8d8d8")
        draw = ImageDraw.Draw(tile)
        for y in range(0, 256, 16):
            for x in range(y % 32, 256, 32):
                draw.rectangle((x, y, x + 15, y + 15), fill="#f4f4f4")

        board = Image.new("RGB", image.size)
        for y in range(0, image.height, 256):
            for x in range(0, image.width, 256):
                board.paste(tile, (x, y))
        board.paste(image, mask=image.getchannel("A"))
        return board

    # --------------------------------------------------
    # ZOOM, MOVING THE VIEW AND COMPARING
    # --------------------------------------------------

    def zoom_by(self, factor, x=None, y=None):

        if self.current is not None:
            self.zoom_to(
                (self.zoom or self.fit_zoom()) * factor, x, y
            )

    def zoom_to(self, zoom, x=None, y=None):
        """Zoom and keep the image point at canvas position x, y in place."""
        if self.current is None or self._busy or self.crop_box is not None:
            return

        width = self.canvas.winfo_width()
        height = self.canvas.winfo_height()
        x = width / 2 if x is None else x
        y = height / 2 if y is None else y
        old, left, top = self.view
        zoom = min(MAX_ZOOM, zoom)

        if zoom <= self.fit_zoom() * 1.001:
            self.zoom_fit()
            return

        # Image point below the pointer, then the new middle of the view.
        point_x = min(self.current.width, max(0, (x - left) / old))
        point_y = min(self.current.height, max(0, (y - top) / old))
        self.zoom = zoom
        self.set_view_center(
            point_x + (width / 2 - x) / zoom,
            point_y + (height / 2 - y) / zoom
        )
        self.refresh_view()

    def set_view_center(self, x, y):
        """Set the middle of the view, given in image pixels."""
        center = []
        for value, length, window in (
            (x, self.current.width, self.canvas.winfo_width()),
            (y, self.current.height, self.canvas.winfo_height())
        ):
            half = min(length, window / self.zoom) / 2
            center.append(min(length - half, max(half, value)) / length)
        self.view_center = tuple(center)

    def zoom_fit(self):

        if self.current is None or self._busy:
            return

        self.zoom = None
        self.view_center = (0.5, 0.5)
        self.refresh_view()

    def compare(self, active):

        if self.current is not None and self.crop_box is None:
            self._comparing = active
            self.update_display()

    def on_canvas_press(self, event):

        self._drag = None

        if self.current is None or self._busy:
            return

        if self.crop_box is not None:
            part = self.crop_part(event.x, event.y)
            if part:
                self._drag = (part, event.x, event.y, self.crop_box)
        elif self.zoom:
            self._drag = (
                "view", event.x, event.y,
                (
                    self.view_center[0] * self.current.width,
                    self.view_center[1] * self.current.height
                )
            )
            self.canvas.config(cursor="fleur")

    def on_canvas_drag(self, event):

        if self._drag is None or self._busy:
            return

        part, x, y, start = self._drag
        zoom = self.view[0]
        dx = (event.x - x) / zoom
        dy = (event.y - y) / zoom

        if part != "view":
            if self.crop_box is not None:
                self.drag_crop(part, dx, dy, start)
        elif self.zoom:
            self.set_view_center(start[0] - dx, start[1] - dy)
            self.refresh_view()

    def on_canvas_release(self, event):

        self._drag = None
        self.on_canvas_motion(event)

    def on_canvas_double(self, event):

        if self.crop_box is None:
            if self.zoom:
                self.zoom_fit()
            else:
                self.zoom_to(1.0, event.x, event.y)
            self._drag = None

    def on_canvas_motion(self, event):

        cursor = ""
        if self._busy:
            cursor = "watch"
        elif self.crop_box is not None:
            cursor = {
                "move": "fleur", "nw": "top_left_corner",
                "ne": "top_right_corner", "sw": "bottom_left_corner",
                "se": "bottom_right_corner", "n": "top_side",
                "s": "bottom_side", "w": "left_side", "e": "right_side"
            }.get(self.crop_part(event.x, event.y), "")
        elif self.zoom:
            cursor = "hand2"
        self.canvas.config(cursor=cursor)

    # --------------------------------------------------
    # CROP
    # --------------------------------------------------

    def start_crop(self):

        if self.current is None or self._busy or self.crop_box is not None:
            return

        self.zoom = None
        self.view_center = (0.5, 0.5)
        self.crop_image = self.current
        width, height = self.current.size
        self.crop_box = (0, 0, width, height)
        self.zoom_bar.pack_forget()
        self.crop_bar.pack()
        self.on_crop_ratio()
        self.refresh_view()
        self.status.config(
            text="Drag the corners or the frame, Enter applies, Esc cancels"
        )

    def end_crop(self, refresh=True):

        if self.crop_box is None:
            return

        self.crop_box = None
        self.crop_image = None
        self._drag = None
        self.canvas.config(cursor="")
        self.crop_bar.pack_forget()
        self.zoom_bar.pack()
        if refresh:
            self.refresh_view()
            self.status.config(text="Crop cancelled")

    def current_ratio(self):

        ratio = CROP_RATIOS[self.crop_ratio.get()]
        if ratio == "original":
            ratio = self.current.width / self.current.height
        return ratio

    def on_crop_ratio(self, event=None):
        """Use the largest centered frame with the selected proportions."""
        if self.crop_box is None:
            return

        width, height = self.current.size
        ratio = self.current_ratio()
        if ratio:
            w = min(width, height * ratio)
            h = w / ratio
            left, top = (width - w) / 2, (height - h) / 2
            self.crop_box = (left, top, left + w, top + h)
            self.draw_crop()

    def crop_part(self, x, y):
        """Which part of the crop frame is at this canvas position."""
        zoom, left, top = self.view
        x1, y1, x2, y2 = self.crop_box
        x1, x2 = x1 * zoom + left, x2 * zoom + left
        y1, y2 = y1 * zoom + top, y2 * zoom + top
        near = 12

        if not (x1 - near <= x <= x2 + near and y1 - near <= y <= y2 + near):
            return ""

        vertical = "n" if abs(y - y1) <= near else (
            "s" if abs(y - y2) <= near else "")
        horizontal = "w" if abs(x - x1) <= near else (
            "e" if abs(x - x2) <= near else "")
        part = vertical + horizontal

        # With fixed proportions only the corners change the size.
        if len(part) == 1 and self.current_ratio():
            part = ""
        return part or "move"

    def drag_crop(self, part, dx, dy, start):

        width, height = self.current.size
        x1, y1, x2, y2 = start
        smallest = min(16, width, height)

        if part == "move":
            dx = min(width - x2, max(-x1, dx))
            dy = min(height - y2, max(-y1, dy))
            self.crop_box = (x1 + dx, y1 + dy, x2 + dx, y2 + dy)
            self.draw_crop()
            return

        if "w" in part:
            x1 = min(x2 - smallest, max(0, x1 + dx))
        if "e" in part:
            x2 = max(x1 + smallest, min(width, x2 + dx))
        if "n" in part:
            y1 = min(y2 - smallest, max(0, y1 + dy))
        if "s" in part:
            y2 = max(y1 + smallest, min(height, y2 + dy))

        ratio = self.current_ratio()
        if ratio:
            # The opposite corner stays; the frame must remain in the image.
            room_x = x2 if "w" in part else width - x1
            room_y = y2 if "n" in part else height - y1
            w = min(
                max(x2 - x1, (y2 - y1) * ratio), room_x, room_y * ratio
            )
            h = w / ratio
            if "w" in part:
                x1 = x2 - w
            else:
                x2 = x1 + w
            if "n" in part:
                y1 = y2 - h
            else:
                y2 = y1 + h

        self.crop_box = (x1, y1, x2, y2)
        self.draw_crop()

    def crop_pixels(self):

        width, height = self.current.size
        x1, y1, x2, y2 = (round(value) for value in self.crop_box)
        x1, y1 = min(x1, width - 1), min(y1, height - 1)
        return (
            max(0, x1), max(0, y1),
            min(width, max(x1 + 1, x2)), min(height, max(y1 + 1, y2))
        )

    def draw_crop(self):

        self.canvas.delete("crop")
        if self.crop_box is None:
            return

        zoom, left, top = self.view
        x1, y1, x2, y2 = self.crop_box
        x1, x2 = x1 * zoom + left, x2 * zoom + left
        y1, y2 = y1 * zoom + top, y2 * zoom + top
        right = left + self.current.width * zoom
        bottom = top + self.current.height * zoom

        for box in (
            (left, top, right, y1), (left, y2, right, bottom),
            (left, y1, x1, y2), (x2, y1, right, y2)
        ):
            if box[2] - box[0] >= 1 and box[3] - box[1] >= 1:
                self.canvas.create_rectangle(
                    box, fill="#000000", outline="", stipple="gray50",
                    tags="crop"
                )
        for part in (1, 2):
            x = x1 + (x2 - x1) * part / 3
            y = y1 + (y2 - y1) * part / 3
            self.canvas.create_line(x, y1, x, y2, fill="#c7cbea", tags="crop")
            self.canvas.create_line(x1, y, x2, y, fill="#c7cbea", tags="crop")
        self.canvas.create_rectangle(
            x1, y1, x2, y2, outline="#ffffff", width=2, tags="crop"
        )
        for x in (x1, x2):
            for y in (y1, y2):
                self.canvas.create_rectangle(
                    x - 5, y - 5, x + 5, y + 5, fill="#6558d3",
                    outline="#ffffff", tags="crop"
                )

        box = self.crop_pixels()
        self.crop_label.config(
            text=f"{box[2] - box[0]} × {box[3] - box[1]} px"
        )

    def apply_crop(self):

        if self.crop_box is None or self._busy:
            return

        box = self.crop_pixels()
        self.end_crop(refresh=False)

        if box == (0, 0, *self.current.size):
            self.refresh_view()
            self.status.config(text="Nothing to crop")
            return

        self.cancel_pending_preview()
        self.save_undo()
        self.current = self.current.crop(box)
        if self.right_effect_base is not None:
            self.right_effect_base = self.right_effect_base.crop(box)
        self.refresh_view()
        self.status.config(
            text=f"Cropped to {self.current.width} × {self.current.height} px"
        )

    # --------------------------------------------------
    # RESIZE
    # --------------------------------------------------

    def resize_dialog(self):

        if self.current is None or self._busy:
            return

        self.end_crop()
        original_width, original_height = self.current.size
        window = tk.Toplevel(self.root, bg="#242838", padx=18, pady=16)
        window.title("Resize Image")
        window.resizable(False, False)
        window.transient(self.root)

        width = tk.StringVar(value=str(original_width))
        height = tk.StringVar(value=str(original_height))
        keep = tk.BooleanVar(value=True)
        updating = []

        def linked(source, target, factor):
            def update(*args):
                if updating or not keep.get():
                    return
                try:
                    value = max(1, round(int(source.get()) * factor))
                except ValueError:
                    return
                updating.append(True)
                target.set(str(value))
                updating.pop()
            return update

        ratio = original_height / original_width
        width.trace_add("write", linked(width, height, ratio))
        height.trace_add("write", linked(height, width, 1 / ratio))

        for row, (text, variable) in enumerate(
            (("Width (px)", width), ("Height (px)", height))
        ):
            ttk.Label(window, text=text).grid(
                row=row, column=0, sticky="w", pady=4, padx=(0, 12)
            )
            entry = ttk.Entry(window, textvariable=variable, width=10)
            entry.grid(row=row, column=1, sticky="ew", pady=4)
            if row == 0:
                entry.focus_set()
                entry.selection_range(0, tk.END)

        tk.Checkbutton(
            window, text="Keep proportions", variable=keep,
            command=linked(width, height, ratio),
            bg="#242838", fg="#eef0ff", selectcolor="#1b2030",
            activebackground="#242838", activeforeground="#ffffff",
            highlightthickness=0, font=("Sans", 9)
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 6))

        presets = tk.Frame(window, bg="#242838")
        presets.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(0, 12))

        def set_percent(percent):
            updating.append(True)
            width.set(str(max(1, round(original_width * percent / 100))))
            height.set(str(max(1, round(original_height * percent / 100))))
            updating.pop()

        for percent in (25, 50, 75, 100):
            ttk.Button(
                presets, text=f"{percent}%", width=5, style="Bar.TButton",
                command=lambda value=percent: set_percent(value)
            ).pack(side=tk.LEFT, padx=(0, 4))

        def confirm(event=None):
            try:
                size = (int(width.get()), int(height.get()))
            except ValueError:
                size = (0, 0)
            if min(size) < 1 or size[0] * size[1] > MAX_PIXELS or max(
                size
            ) > 65500:
                messagebox.showerror(
                    "Resize Image",
                    "Enter whole numbers for a size of up to 200 megapixels.",
                    parent=window
                )
                return
            window.destroy()
            self.resize_image(size)

        buttons = tk.Frame(window, bg="#242838")
        buttons.grid(row=4, column=0, columnspan=2, sticky="e")
        ttk.Button(buttons, text="Cancel", command=window.destroy).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(
            buttons, text="Resize", style="Primary.TButton", command=confirm
        ).pack(side=tk.LEFT)

        window.bind("<Return>", confirm)
        window.bind("<KP_Enter>", confirm)
        window.bind("<Escape>", lambda event: window.destroy())
        window.update_idletasks()
        window.geometry("+{}+{}".format(
            self.root.winfo_rootx()
            + (self.root.winfo_width() - window.winfo_reqwidth()) // 2,
            self.root.winfo_rooty()
            + (self.root.winfo_height() - window.winfo_reqheight()) // 3
        ))
        window.wait_visibility()
        window.grab_set()

    def resize_image(self, size):

        if self.current is None or self._busy or size == self.current.size:
            return

        current = self.current
        effect_base = self.right_effect_base
        self._image_revision += 1

        def work():
            return tuple(
                image.resize(size, Image.Resampling.LANCZOS)
                if image is not None else None
                for image in (current, effect_base)
            )

        def finish(result, error):
            if error:
                self.refresh_view()
                self.status.config(text="Image could not be resized")
                messagebox.showerror("Resize Error", error)
                return

            self.save_undo()
            self.current, self.right_effect_base = result
            self.zoom = None
            self.refresh_view()
            self.status.config(text=f"Resized to {size[0]} × {size[1]} px")

        self.run_task("Resizing... Please wait", work, finish)

    # --------------------------------------------------
    # UNDO
    # --------------------------------------------------

    def snapshot(self):

        # References are enough: images are never modified in place.
        return {
            "current": self.current,
            "right_effect_base": self.right_effect_base,
            "sliders": self.get_adjustments()
        }

    def save_undo(self):

        if self.current is not None:
            self._image_revision += 1
            self.redo_stack.clear()
            self.undo_stack.append(self.snapshot())

            while len(self.undo_stack) > 1 and (
                len(self.undo_stack) > MAX_UNDO_STEPS
                or self.undo_memory() > MAX_UNDO_BYTES
            ):
                self.undo_stack.pop(0)

    def undo_memory(self):
        """Approximate size of the images held only for undo, in bytes."""
        in_use = {
            id(self.original), id(self.current), id(self.right_effect_base)
        }
        images = {}
        for state in self.undo_stack:
            for image in (state["current"], state["right_effect_base"]):
                if image is not None and id(image) not in in_use:
                    images[id(image)] = image

        # Pillow stores both RGB and RGBA with four bytes per pixel.
        return sum(
            image.width * image.height * 4 for image in images.values()
        )

    def undo(self):

        self.step_history(self.undo_stack, self.redo_stack, "Undo completed")

    def redo(self):

        self.step_history(self.redo_stack, self.undo_stack, "Redo completed")

    def step_history(self, source, target, message):

        if self._busy or not source:
            return

        self.cancel_pending_preview()
        target.append(self.snapshot())
        state = source.pop()
        self._image_revision += 1

        if state["current"].size != self.current.size:
            self.zoom = None

        self.current = state["current"]
        self.right_effect_base = state["right_effect_base"]
        self.set_adjustments(state["sliders"])

        self.refresh_view()
        self.status.config(text=message)

    # --------------------------------------------------
    # ADJUSTMENTS
    # --------------------------------------------------

    def get_adjustments(self):

        return (
            self.brightness.get(),
            self.contrast.get(),
            self.saturation.get(),
            self.sharpness.get(),
            self.blur.get(),
            self.temperature.get()
        )

    def set_adjustments(self, values):

        # Prevent slider callbacks while changing the values.
        self._updating_sliders = True
        try:
            for variable, value in zip(
                (
                    self.brightness, self.contrast, self.saturation,
                    self.sharpness, self.blur, self.temperature
                ),
                values
            ):
                variable.set(value)
        finally:
            self._updating_sliders = False

    def reset_slider_values(self):

        self.set_adjustments(NEUTRAL_ADJUSTMENTS)

    def on_adjustment_change(self, value=None):

        """Schedule a lightweight, debounced live preview."""
        if self._updating_sliders or self._busy or self.current is None:
            return

        # Do not process every tiny mouse movement. Keep only the newest one.
        if self._preview_after_id is not None:
            try:
                self.root.after_cancel(self._preview_after_id)
            except tk.TclError:
                pass

        self._preview_after_id = self.root.after(45, self.update_live_preview)

    def update_live_preview(self):

        self._preview_after_id = None

        if self.current is None or self._updating_sliders:
            return

        try:
            # Only the visible size is processed while dragging; self.current
            # keeps the full resolution for Apply Adjustments and Save As.
            preview = self.scaled_current()
            settings = self.get_adjustments()
            self.preview_image = self.adjust_image(
                preview, settings, self.view[0],
                self.preview_contrast_level(settings[0])
            )
            self.update_display()
            self.status.config(text="Live preview - press Apply Adjustments to commit")
        except Exception as error:
            self.preview_image = None
            self.update_display()
            self.status.config(text=f"Preview error: {error}")

    def preview_contrast_level(self, brightness):
        """Contrast depends on the whole photo, not on its visible part."""
        cache = self._contrast_cache
        if cache is None or cache[0] is not self.current:
            small = self.current.resize(
                (min(256, self.current.width), min(256, self.current.height)),
                Image.Resampling.BOX, reducing_gap=2.0
            ).convert("RGB")
            cache = self._contrast_cache = (self.current, small)
        return contrast_level(
            ImageEnhance.Brightness(cache[1]).enhance(brightness)
        )

    def cancel_pending_preview(self):

        if self._preview_after_id is not None:
            try:
                self.root.after_cancel(self._preview_after_id)
            except tk.TclError:
                pass
            self._preview_after_id = None

    def adjust_image(self, image, settings, scale=1.0, level=None):
        """Apply slider settings. Does not touch Tk, so threads may call it.

        scale is the size of image relative to the full-resolution photo; it
        keeps the blur in a reduced preview as strong as in the final result.
        level is the average brightness of the photo if image is a part of it.
        """
        brightness, contrast, saturation, sharpness, blur, temp = settings

        if tuple(settings) == NEUTRAL_ADJUSTMENTS:
            return image

        result, alpha = split_alpha(image)

        if brightness != 1.0:
            result = ImageEnhance.Brightness(result).enhance(brightness)

        if contrast != 1.0:
            if level is None:
                level = contrast_level(result)
            gray = Image.new("RGB", result.size, (int(level + 0.5),) * 3)
            result = Image.blend(gray, result, contrast)

        for enhancer, value in (
            (ImageEnhance.Color, saturation),
            (ImageEnhance.Sharpness, sharpness)
        ):
            if value != 1.0:
                result = enhancer(result).enhance(value)

        if blur > 0:
            result = result.filter(
                ImageFilter.GaussianBlur(radius=blur * scale)
            )

        if temp != 0:
            result = self.apply_temperature(result, temp)

        return join_alpha(result, alpha)

    def apply_temperature(self, image, value):

        image = image.convert("RGB")

        r, g, b = image.split()

        value = value / 100.0

        r = r.point(
            lambda x: max(
                0,
                min(
                    255,
                    int(x + value * 45)
                )
            )
        )

        b = b.point(
            lambda x: max(
                0,
                min(
                    255,
                    int(x - value * 45)
                )
            )
        )

        return Image.merge(
            "RGB",
            (r, g, b)
        )

    def apply_adjustments(self):

        if self.current is None or self._busy:
            return

        settings = self.get_adjustments()

        if settings == NEUTRAL_ADJUSTMENTS:
            self.status.config(text="No adjustments to apply")
            return

        current = self.current
        effect_base = self.right_effect_base
        self._image_revision += 1

        def work():
            return (
                self.adjust_image(current, settings),
                self.adjust_image(effect_base, settings)
                if effect_base is not None else None
            )

        def finish(result, error):
            if error:
                self.refresh_view()
                self.status.config(text="Adjustments could not be applied")
                messagebox.showerror("Adjustment Error", error)
                return

            self.save_undo()
            self.current, self.right_effect_base = result
            self.reset_slider_values()
            self.refresh_view()
            self.status.config(text="Adjustments applied")

        self.run_task("Applying adjustments... Please wait", work, finish)

    def reset_adjustments(self):

        if self.current is None or self._busy:
            return

        self.cancel_pending_preview()
        self.preview_image = None

        self.reset_slider_values()

        self.update_display()

    # --------------------------------------------------
    # FILTER ENGINE
    # --------------------------------------------------

    def apply_filter(self, key, name):

        if self._busy:
            return

        if self.current is None:
            messagebox.showinfo(
                "FotoFlux",
                "Please open an image first."
            )
            return

        self.cancel_pending_preview()

        if key == "Original":

            if self.right_effect_base is None:
                return

            self.save_undo()
            self.current = self.right_effect_base
            self.right_effect_base = None
            self.refresh_view()
            self.status.config(text="Right-panel effects removed")
            return

        source = self.current
        strength = self.filter_strength.get() / 100
        self._image_revision += 1

        def work():
            image, alpha = split_alpha(source)
            image = join_alpha(image, alpha)
            filtered = join_alpha(
                self.filter_engine(image.convert("RGB"), key).convert("RGB"),
                alpha
            )
            return image, filtered, self.blend_filter(
                image, filtered, strength
            )

        def finish(result, error):
            if error:
                self.refresh_view()
                self.status.config(text="Filter could not be applied")
                messagebox.showerror("Filter Error", error)
                return

            self.save_undo()

            if self.right_effect_base is None:
                self.right_effect_base = self.current

            before, filtered, self.current = result
            self._last_filter = [before, filtered, self.current]
            self.refresh_view()
            self.status.config(text=f"Filter applied: {name}")

        self.run_task(f"Applying filter: {name}...", work, finish)

    def blend_filter(self, before, filtered, strength):

        if strength >= 1:
            return filtered
        return Image.blend(before, filtered, strength)

    def on_strength_change(self, value=None):
        """Change the strength of the filter that was just applied."""
        if self._strength_after_id is not None:
            self.root.after_cancel(self._strength_after_id)
        self._strength_after_id = self.root.after(60, self.update_strength)

    def update_strength(self):

        self._strength_after_id = None

        if (
            self._busy or self._last_filter is None
            or self._last_filter[2] is not self.current
        ):
            return

        before, filtered, _ = self._last_filter
        self._image_revision += 1
        self.redo_stack.clear()
        self.current = self._last_filter[2] = self.blend_filter(
            before, filtered, self.filter_strength.get() / 100
        )
        self.refresh_view()
        self.status.config(
            text=f"Filter strength: {self.filter_strength.get():.0f}%"
        )

    def filter_engine(self, image, key):

        # BASIC EFFECTS

        if key in ("bw", "classic_mono"):
            image = ImageOps.grayscale(image).convert("RGB")

            if key == "classic_mono":
                image = ImageEnhance.Contrast(image).enhance(1.15)

            return image

        if key == "noir":
            image = ImageOps.grayscale(image)
            image = ImageEnhance.Contrast(image).enhance(2.0)
            image = ImageEnhance.Brightness(image).enhance(0.9)
            return image.convert("RGB")

        if key == "silver":
            image = ImageOps.grayscale(image)
            image = ImageEnhance.Contrast(image).enhance(1.3)
            return image.convert("RGB")

        if key == "dramatic_bw":
            image = ImageOps.grayscale(image)
            image = ImageEnhance.Contrast(image).enhance(1.8)
            image = ImageEnhance.Sharpness(image).enhance(1.5)
            return image.convert("RGB")

        if key == "sepia":
            image = ImageOps.grayscale(image)
            image = ImageOps.colorize(
                image,
                "#21130b",
                "#e5c18b"
            )
            return image.convert("RGB")

        if key == "old_photo":
            image = ImageOps.grayscale(image)
            image = ImageOps.colorize(
                image,
                "#36251a",
                "#d2b58c"
            )
            image = ImageEnhance.Contrast(image).enhance(0.8)
            return image.convert("RGB")

        if key == "faded":
            image = ImageEnhance.Contrast(image).enhance(0.7)
            image = ImageEnhance.Color(image).enhance(0.8)
            image = ImageEnhance.Brightness(image).enhance(1.1)
            return image

        if key == "matte":
            image = ImageEnhance.Contrast(image).enhance(0.75)
            image = ImageEnhance.Color(image).enhance(0.9)
            return image

        if key == "fade":
            image = ImageEnhance.Contrast(image).enhance(0.8)
            image = ImageEnhance.Brightness(image).enhance(1.05)
            return image

        # COLOR AND TONE

        if key == "vivid":
            image = ImageEnhance.Color(image).enhance(1.6)
            image = ImageEnhance.Contrast(image).enhance(1.15)
            return image

        if key == "color_boost":
            image = ImageEnhance.Color(image).enhance(1.35)
            image = ImageEnhance.Contrast(image).enhance(1.1)
            return image

        if key == "color_pop":
            image = ImageEnhance.Color(image).enhance(1.8)
            image = ImageEnhance.Contrast(image).enhance(1.2)
            return image

        if key == "oversaturated":
            image = ImageEnhance.Color(image).enhance(2.0)
            return image

        if key == "pastel":
            image = ImageEnhance.Color(image).enhance(0.65)
            image = ImageEnhance.Brightness(image).enhance(1.15)
            image = ImageEnhance.Contrast(image).enhance(0.85)
            return image

        if key == "soft":
            image = ImageEnhance.Color(image).enhance(0.8)
            image = ImageEnhance.Contrast(image).enhance(0.85)
            image = ImageEnhance.Brightness(image).enhance(1.08)
            return image

        if key == "bright":
            image = ImageEnhance.Brightness(image).enhance(1.25)
            return image

        if key == "high_contrast":
            image = ImageEnhance.Contrast(image).enhance(1.7)
            return image

        # VINTAGE AND FILM

        if key == "vintage_warm":

            image = ImageEnhance.Color(image).enhance(0.85)
            image = ImageEnhance.Contrast(image).enhance(0.9)

            return self.apply_temperature(image, 50)

        if key == "vintage_cool":

            image = ImageEnhance.Color(image).enhance(0.7)
            image = ImageEnhance.Contrast(image).enhance(0.8)

            return self.apply_temperature(image, -25)

        if key in ("vintage", "retro70", "polaroid"):

            image = ImageEnhance.Color(image).enhance(0.75)
            image = ImageEnhance.Contrast(image).enhance(0.85)
            image = self.apply_temperature(image, 25)

            if key == "polaroid":
                image = ImageEnhance.Brightness(image).enhance(1.1)

            if key == "retro70":
                image = ImageEnhance.Color(image).enhance(1.1)

            return image

        if key in ("cool_film", "winter"):

            image = self.apply_temperature(image, -30)
            image = ImageEnhance.Contrast(image).enhance(0.9)

            if key == "winter":
                image = ImageEnhance.Brightness(image).enhance(1.1)

            return image

        if key in ("warm_film", "golden", "sunset", "summer", "autumn", "romantic"):

            amount = 25

            if key == "golden":
                amount = 40

            if key == "sunset":
                amount = 55

            if key == "summer":
                amount = 30

            if key == "autumn":
                amount = 45

            if key == "romantic":
                amount = 25

            image = self.apply_temperature(image, amount)

            image = ImageEnhance.Color(image).enhance(1.15)

            if key in ("golden", "sunset"):
                image = ImageEnhance.Brightness(image).enhance(1.1)

            if key == "romantic":
                image = ImageEnhance.Contrast(image).enhance(0.85)

            return image

        if key == "retro80":

            image = ImageEnhance.Color(image).enhance(1.35)
            image = self.apply_temperature(image, 15)
            image = ImageEnhance.Contrast(image).enhance(1.1)

            return image

        if key == "kodak":

            image = ImageEnhance.Color(image).enhance(1.15)
            image = ImageEnhance.Contrast(image).enhance(1.05)
            image = self.apply_temperature(image, 18)

            return image

        if key == "fuji":

            image = ImageEnhance.Color(image).enhance(1.1)
            image = ImageEnhance.Contrast(image).enhance(0.95)
            image = self.apply_temperature(image, -8)

            return image

        if key == "lomo":

            image = ImageEnhance.Color(image).enhance(1.5)
            image = ImageEnhance.Contrast(image).enhance(1.5)

            return image

        # CINEMATIC

        if key in ("cinematic", "teal_orange", "drama", "moody", "dark", "night"):

            image = ImageEnhance.Contrast(image).enhance(1.25)

            if key == "cinematic":
                image = self.apply_temperature(image, -15)

            if key == "teal_orange":
                image = self.apply_temperature(image, -20)
                image = ImageEnhance.Color(image).enhance(1.35)

            if key == "drama":
                image = ImageEnhance.Contrast(image).enhance(1.5)
                image = ImageEnhance.Sharpness(image).enhance(1.4)

            if key == "moody":
                image = ImageEnhance.Brightness(image).enhance(0.85)
                image = ImageEnhance.Color(image).enhance(0.8)

            if key == "dark":
                image = ImageEnhance.Brightness(image).enhance(0.65)
                image = ImageEnhance.Contrast(image).enhance(1.3)

            if key == "night":
                image = ImageEnhance.Brightness(image).enhance(0.75)
                image = self.apply_temperature(image, -35)

            return image

        # DREAMY AND SOFT

        if key == "soft_focus":

            # Stronger diffusion than Dreamy, without brightening the photo.
            return Image.blend(
                image,
                image.filter(ImageFilter.GaussianBlur(radius=6)),
                0.5
            )

        if key in ("dreamy", "glow"):

            blurred = image.filter(
                ImageFilter.GaussianBlur(
                    radius=3
                )
            )

            image = Image.blend(
                image,
                blurred,
                0.35
            )

            image = ImageEnhance.Brightness(image).enhance(1.1)

            if key == "glow":
                image = Image.blend(
                    image,
                    image.filter(
                        ImageFilter.GaussianBlur(8)
                    ),
                    0.4
                )

            return image

        if key == "sharpen":

            return image.filter(
                ImageFilter.UnsharpMask(
                    radius=2,
                    percent=180,
                    threshold=3
                )
            )

        if key == "gaussian":

            return image.filter(
                ImageFilter.GaussianBlur(
                    radius=4
                )
            )

        if key == "pixelate":

            width, height = image.size

            small = image.resize(
                (
                    max(1, width // 20),
                    max(1, height // 20)
                ),
                Image.Resampling.NEAREST
            )

            return small.resize(
                (
                    width,
                    height
                ),
                Image.Resampling.NEAREST
            )

        if key == "posterize":

            # Four evenly spaced levels per channel. ImageOps.posterize with
            # 4 bits keeps 16 levels, which is hardly visible on a photo.
            levels = 4
            table = [
                round(round(x / 255 * (levels - 1)) * 255 / (levels - 1))
                for x in range(256)
            ]

            return image.point(table * 3)

        if key == "hdr":

            image = ImageEnhance.Contrast(image).enhance(1.5)
            image = ImageEnhance.Sharpness(image).enhance(2.0)
            image = ImageEnhance.Color(image).enhance(1.2)

            return image

        return image

    # --------------------------------------------------
    # AI BACKGROUND TOOLS
    # --------------------------------------------------

    def background_color(self):

        if self.current is None:
            self.apply_ai("color")
            return

        color = colorchooser.askcolor(
            "#ffffff", title="Background Color", parent=self.root
        )[1]
        if color:
            self.apply_ai("color", color)

    def background_picture(self):

        if self.current is None:
            self.apply_ai("picture")
            return
        if self._busy or self._selective_busy:
            return

        path = self.ask_path("Background Picture", OPEN_EXTENSIONS)
        if not path:
            return
        try:
            with Image.open(path) as source:
                picture = self.load_image(source)[0]
        except Exception as error:
            messagebox.showerror("Open Error", str(error))
            return
        self.apply_ai("picture", picture)

    def subject_mask(self, source):
        """Find the main subject: white in the returned mask."""
        skip_unused_matting()
        from rembg import new_session, remove

        if self._rembg_session is None:
            self._rembg_session = new_session("u2net")

        # Segment a reduced copy for better performance, then enlarge mask.
        analysis_image = source.copy()
        analysis_image.thumbnail((1400, 1400), Image.Resampling.LANCZOS)
        mask = remove(
            analysis_image, session=self._rembg_session,
            only_mask=True, post_process_mask=True
        )
        if not isinstance(mask, Image.Image):
            mask = Image.fromarray(mask)
        mask = mask.convert("L").resize(source.size, Image.Resampling.LANCZOS)
        # Feather the boundary to avoid a hard cutout edge.
        feather = max(1.5, min(5.0, min(source.size) / 350.0))
        return mask.filter(ImageFilter.GaussianBlur(radius=feather))

    def render_ai(self, source, alpha, mask, action, option, strength):
        """Create the result of an AI tool. Runs in a thread."""
        if action in ("background", "foreground"):
            # Same visible strength for small and large photos.
            radius = strength * max(1.0, max(source.size) / 1600.0)
            area = ImageOps.invert(mask) if action == "background" else mask
            result = Image.composite(
                blur_masked(source, area, radius), source, area
            )
            return join_alpha(result, alpha)

        if action == "mono":
            gray = ImageOps.grayscale(source).convert("RGB")
            return join_alpha(Image.composite(source, gray, mask), alpha)

        subject = cut_out(source, mask)
        if alpha is not None:
            mask = ImageChops.multiply(mask, alpha)

        if action == "remove":
            return join_alpha(subject, mask)

        if action == "color":
            backdrop = Image.new("RGB", source.size, option)
        else:
            picture = option
            if picture.mode == "RGBA":
                backdrop = Image.new("RGB", picture.size, "white")
                backdrop.paste(picture, mask=picture.getchannel("A"))
                picture = backdrop
            backdrop = ImageOps.fit(
                picture, source.size, Image.Resampling.LANCZOS
            )
        return Image.composite(subject, backdrop, mask)

    def set_ai_buttons(self, state):

        for button in (
            self.foreground_blur_button, self.background_blur_button,
            self.background_menu_button
        ):
            button.configure(state=state)

    def apply_ai(self, action, option=None):
        """Detect the subject with rembg and change it or its background."""
        if self._selective_busy or self._busy:
            return

        if self.current is None:
            messagebox.showinfo("FotoFlux", "Please open an image first.")
            return

        self.end_crop()
        current = self.current
        source, alpha = split_alpha(current)
        revision = self._image_revision
        strength = float(self.selective_blur_strength.get())
        # The subject does not move when an AI tool was applied before.
        cached = None
        if self._mask_cache and any(
            image is current for image in self._mask_cache[0]
        ):
            cached = self._mask_cache[1]
        self._selective_busy = True
        self.set_ai_buttons("disabled")
        self.status.config(text="AI is detecting the main subject... Please wait")
        outcome = {}

        def worker():
            try:
                mask = cached or self.subject_mask(source)
                result = self.render_ai(
                    source, alpha, mask, action, option, strength
                )
                outcome["result"] = (result, mask)
            except Exception as error:
                outcome["error"] = str(error) or type(error).__name__

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()

        # Tk is only used from the main thread.
        def poll():
            if thread.is_alive():
                self.root.after(50, poll)
                return
            self._finish_ai(
                outcome.get("result"), action, revision, outcome.get("error")
            )

        self.root.after(50, poll)

    def _finish_ai(self, result, action, revision, error):
        self._selective_busy = False
        self.set_ai_buttons("normal")

        if revision != self._image_revision:
            self.status.config(text="AI tool cancelled because the image changed")
            return

        if error:
            if "No module named 'rembg'" in error or "rembg" in error.lower() and "module" in error.lower():
                messagebox.showerror(
                    "AI Tools - Missing component",
                    "The AI segmentation package is not installed.\n\n"
                    "Install it in a Python virtual environment with:\n\n"
                    "python3 -m venv .venv\n"
                    "source .venv/bin/activate\n"
                    "python -m pip install --upgrade pip\n"
                    "python -m pip install Pillow \"rembg[cpu]\"\n\n"
                    "Then start FotoFlux using the Python interpreter from .venv."
                )
            else:
                messagebox.showerror("AI Tool Error", error)
            self.status.config(text="The AI tool could not be completed")
            return

        self.save_undo()

        if self.right_effect_base is None:
            self.right_effect_base = self.current

        image, mask = result
        self._mask_cache = ((self.current, image), mask)
        self.current = image
        self.refresh_view()
        self.status.config(text={
            "background": "Background blurred",
            "foreground": "Subject blurred",
            "remove": "Background removed - save as PNG or WebP to keep it",
            "mono": "Background changed to black and white",
            "color": "Background color applied",
            "picture": "Background picture applied"
        }[action])

    # --------------------------------------------------
    # ROTATION AND FLIP
    # --------------------------------------------------

    def rotate(self, angle):

        if self.current is None or self._busy:
            return

        self.cancel_pending_preview()
        self.save_undo()

        self.zoom = None
        self.current = self.current.rotate(angle, expand=True)

        if self.right_effect_base is not None:
            self.right_effect_base = self.right_effect_base.rotate(
                angle, expand=True
            )

        self.refresh_view()

    def flip_horizontal(self):

        if self.current is None or self._busy:
            return

        self.cancel_pending_preview()
        self.save_undo()

        self.current = ImageOps.mirror(self.current)

        if self.right_effect_base is not None:
            self.right_effect_base = ImageOps.mirror(
                self.right_effect_base
            )

        self.refresh_view()

    def flip_vertical(self):

        if self.current is None or self._busy:
            return

        self.cancel_pending_preview()
        self.save_undo()

        self.current = ImageOps.flip(self.current)

        if self.right_effect_base is not None:
            self.right_effect_base = ImageOps.flip(
                self.right_effect_base
            )

        self.refresh_view()

    # --------------------------------------------------
    # RESET
    # --------------------------------------------------

    def reset_image(self):

        if self.original is None or self._busy:
            return

        self.cancel_pending_preview()
        self.save_undo()

        self.zoom = None
        self.current = self.original
        self.right_effect_base = None

        self.preview_image = None

        self.reset_slider_values()

        self.refresh_view()

        self.status.config(
            text="Original image restored"
        )

    # --------------------------------------------------
    # SAVE
    # --------------------------------------------------

    def save_image(self):

        if self._busy:
            return

        if self.current is None:
            messagebox.showinfo(
                "FotoFlux",
                "Please open an image first."
            )
            return

        name, extension = os.path.splitext(os.path.basename(self.image_path))
        if extension[1:].lower() not in SAVE_EXTENSIONS or (
            # JPEG and BMP would lose the transparent background.
            self.current.mode == "RGBA"
            and extension.lower() in (".jpg", ".jpeg", ".bmp")
        ):
            extension = ".png"

        path = self.ask_path(
            "Save Image (.jpg, .png, .webp, .tiff or .bmp)",
            SAVE_EXTENSIONS,
            os.path.join(self.dialog_folder(), f"{name}_edited{extension}")
        )

        if not path:
            return

        # The name decides the format; without a known one, use the default.
        if os.path.splitext(path)[1][1:].lower() not in SAVE_EXTENSIONS:
            path += extension
            if os.path.exists(path) and not messagebox.askyesno(
                "FotoFlux",
                f"{os.path.basename(path)} already exists. Replace it?"
            ):
                return

        # Uncommitted slider values are visible, so they are saved as well.
        current = self.current
        settings = self.get_adjustments()

        def work():
            self.write_image(self.adjust_image(current, settings), path)

        def finish(result, error):
            self.refresh_view()

            if error:
                self.status.config(text="Image could not be saved")
                messagebox.showerror("Save Error", error)
                return

            self.saved_state = (current, settings)
            self.status.config(text=f"Saved: {os.path.basename(path)}")
            messagebox.showinfo("FotoFlux", "Image successfully saved.")

        self.run_task("Saving image... Please wait", work, finish)

    def write_image(self, image, path):

        extension = os.path.splitext(path)[1].lower()
        options = {}

        if extension in (".jpg", ".jpeg", ".bmp") and image.mode == "RGBA":
            # These formats have no transparency: use a white background.
            background = Image.new("RGB", image.size, "white")
            background.paste(image, mask=image.getchannel("A"))
            image = background

        if extension in (".jpg", ".jpeg", ".webp"):
            options["quality"] = 95

        if extension != ".bmp":
            if self.icc_profile:
                options["icc_profile"] = self.icc_profile

            exif = self.build_exif(image.size)
            if exif:
                options["exif"] = exif

        image.save(path, **options)

    def build_exif(self, size):
        """EXIF of the opened photo, corrected for the edited image."""
        if not self.exif:
            return None

        try:
            exif = Image.Exif()
            exif.load(self.exif.tobytes())

            for tag in EXIF_STORAGE_TAGS:
                if tag in exif:
                    del exif[tag]

            details = exif.get_ifd(0x8769)
            if 0xA002 in details:
                details[0xA002], details[0xA003] = size

            # The embedded thumbnail would still show the unedited photo.
            exif.get_ifd(1).clear()

            data = exif.tobytes()
        except Exception:
            # Damaged metadata must never prevent saving the photo.
            return None

        # JPEG cannot hold a larger EXIF block.
        return data if len(data) <= 65533 else None


# ------------------------------------------------------
# APPLICATION START
# ------------------------------------------------------

if __name__ == "__main__":

    # Tk turns this into "Fotoflux", the StartupWMClass in fotoflux.desktop.
    root = tk.Tk(className="FotoFlux")

    app = FotoFlux(root)

    # A photo opened from the file manager is passed as an argument.
    if len(sys.argv) > 1:
        root.update()
        app.open_path(sys.argv[1])

    root.mainloop()