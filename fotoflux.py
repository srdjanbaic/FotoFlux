#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from PIL import Image, ImageTk, ImageEnhance, ImageFilter, ImageOps

import os
import shutil
import subprocess
import sys
import threading
import time


APP_NAME = "FotoFlux"
VERSION = "1.0.2"

OPEN_EXTENSIONS = (
    "jpg", "jpeg", "png", "webp", "bmp", "tif", "tiff", "gif"
)
SAVE_EXTENSIONS = ("jpg", "jpeg", "png", "webp", "tif", "tiff", "bmp")

# Undo keeps at most this many steps and roughly this much image data.
MAX_UNDO_STEPS = 20
MAX_UNDO_BYTES = 1024 * 1024 * 1024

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
        self.image_path = None
        self._updating_sliders = False
        self._preview_after_id = None
        self.selective_blur_strength = tk.DoubleVar(value=12.0)
        self._selective_busy = False
        self._rembg_session = None
        self._image_revision = 0
        self._busy = False
        self._scaled_cache = None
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

        ttk.Button(
            controls,
            text="Rotate Left",
            command=lambda: self.rotate(90)
        ).pack(
            fill=tk.X,
            padx=12,
            pady=(15, 5)
        )

        ttk.Button(
            controls,
            text="Rotate Right",
            command=lambda: self.rotate(-90)
        ).pack(
            fill=tk.X,
            padx=12,
            pady=5
        )

        ttk.Button(
            controls,
            text="Flip Horizontal",
            command=self.flip_horizontal
        ).pack(
            fill=tk.X,
            padx=12,
            pady=5
        )

        ttk.Button(
            controls,
            text="Flip Vertical",
            command=self.flip_vertical
        ).pack(
            fill=tk.X,
            padx=12,
            pady=5
        )

        ttk.Button(
            controls,
            text="Undo",
            command=self.undo
        ).pack(
            fill=tk.X,
            padx=12,
            pady=(15, 5)
        )

        ttk.Button(
            controls,
            text="Reset Image",
            command=self.reset_image
        ).pack(
            fill=tk.X,
            padx=12,
            pady=5
        )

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

        # AI-powered selective blur controls
        tk.Label(
            right, text="SELECTIVE BLUR", font=("Sans", 9, "bold"),
            bg="#242838", fg="#ffffff"
        ).pack(anchor=tk.W, padx=12, pady=(3, 5))

        strength_frame = tk.Frame(right, bg="#242838")
        strength_frame.pack(fill=tk.X, padx=10, pady=(0, 4))
        tk.Label(
            strength_frame, text="Strength", bg="#242838", fg="#c7cbea",
            font=("Sans", 8)
        ).pack(anchor=tk.W)
        tk.Scale(
            strength_frame, variable=self.selective_blur_strength,
            from_=2, to=30, resolution=1, orient=tk.HORIZONTAL,
            bg="#242838", fg="#eef0ff", highlightthickness=0,
            troughcolor="#3b4052", activebackground="#9a8cff",
            sliderlength=16, width=10, bd=0, font=("Sans", 8)
        ).pack(fill=tk.X)

        self.foreground_blur_button = ttk.Button(
            right, text="Foreground Blur",
            command=lambda: self.apply_selective_blur("foreground")
        )
        self.foreground_blur_button.pack(fill=tk.X, padx=10, pady=2)

        self.background_blur_button = ttk.Button(
            right, text="Background Blur", style="Primary.TButton",
            command=lambda: self.apply_selective_blur("background")
        )
        self.background_blur_button.pack(fill=tk.X, padx=10, pady=(2, 8))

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
            ("z", self.undo)
        ):
            for symbol in (key, key.upper()):
                self.root.bind(
                    f"<Control-{symbol}>",
                    lambda event, run=command: self.run_shortcut(run)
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

        if self._busy:
            return

        path = self.ask_path("Open Image", OPEN_EXTENSIONS)

        if not path:
            return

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

            self.reset_slider_values()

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

    def display_size(self):

        return (
            max(1, self.canvas.winfo_width() - 40),
            max(1, self.canvas.winfo_height() - 40)
        )

    def scaled_current(self):
        """The current image reduced to the visible area (cached)."""
        size = self.display_size()
        cache = self._scaled_cache

        if cache is None or cache[0] is not self.current or cache[1] != size:
            scaled = self.current.copy()
            scaled.thumbnail(
                size, Image.Resampling.LANCZOS, reducing_gap=2.0
            )
            cache = self._scaled_cache = (self.current, size, scaled)

        return cache[2]

    def on_canvas_resize(self, event=None):

        if self.preview_image is not None and not self._busy:
            self.on_adjustment_change()
        self.update_display()

    def refresh_view(self):
        """Show the current image, with any uncommitted slider values."""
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

        if self.preview_image is not None:
            display_image = self.preview_image.copy()
            display_image.thumbnail(
                self.display_size(), Image.Resampling.LANCZOS
            )
        else:
            display_image = self.scaled_current()

        self.tk_image = ImageTk.PhotoImage(
            display_image
        )

        self.canvas.delete("all")

        self.canvas.create_image(
            canvas_width // 2,
            canvas_height // 2,
            image=self.tk_image,
            anchor=tk.CENTER
        )

    # --------------------------------------------------
    # UNDO
    # --------------------------------------------------

    def save_undo(self):

        if self.current is not None:
            self._image_revision += 1

            # References are enough: images are never modified in place.
            self.undo_stack.append({
                "current": self.current,
                "right_effect_base": self.right_effect_base,
                "sliders": self.get_adjustments()
            })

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

        if self._busy or not self.undo_stack:
            return

        self.cancel_pending_preview()
        state = self.undo_stack.pop()
        self._image_revision += 1

        self.current = state["current"]
        self.right_effect_base = state["right_effect_base"]

        self.set_adjustments(state["sliders"])

        self.refresh_view()
        self.status.config(text="Undo completed")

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
            self.preview_image = self.adjust_image(
                preview,
                self.get_adjustments(),
                preview.width / self.current.width
            )
            self.update_display()
            self.status.config(text="Live preview - press Apply Adjustments to commit")
        except Exception as error:
            self.preview_image = None
            self.update_display()
            self.status.config(text=f"Preview error: {error}")

    def cancel_pending_preview(self):

        if self._preview_after_id is not None:
            try:
                self.root.after_cancel(self._preview_after_id)
            except tk.TclError:
                pass
            self._preview_after_id = None

    def adjust_image(self, image, settings, scale=1.0):
        """Apply slider settings. Does not touch Tk, so threads may call it.

        scale is the size of image relative to the full-resolution photo; it
        keeps the blur in a reduced preview as strong as in the final result.
        """
        brightness, contrast, saturation, sharpness, blur, temp = settings

        if tuple(settings) == NEUTRAL_ADJUSTMENTS:
            return image

        result, alpha = split_alpha(image)

        for enhancer, value in (
            (ImageEnhance.Brightness, brightness),
            (ImageEnhance.Contrast, contrast),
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
        self._image_revision += 1

        def work():
            image, alpha = split_alpha(source)
            return join_alpha(
                self.filter_engine(image, key).convert("RGB"), alpha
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

            self.current = result
            self.refresh_view()
            self.status.config(text=f"Filter applied: {name}")

        self.run_task(f"Applying filter: {name}...", work, finish)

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
    # AI SELECTIVE BLUR
    # --------------------------------------------------

    def apply_selective_blur(self, target):
        """Blur only the detected foreground or background using rembg."""
        if self._selective_busy or self._busy:
            return

        if self.current is None:
            messagebox.showinfo("FotoFlux", "Please open an image first.")
            return

        source, alpha = split_alpha(self.current)
        revision = self._image_revision
        radius = float(self.selective_blur_strength.get())
        self._selective_busy = True
        self.foreground_blur_button.configure(state="disabled")
        self.background_blur_button.configure(state="disabled")
        self.status.config(text="AI is detecting the main subject... Please wait")
        outcome = {}

        def worker():
            try:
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
                mask = mask.filter(ImageFilter.GaussianBlur(radius=feather))

                blurred = source.filter(ImageFilter.GaussianBlur(radius=radius))
                if target == "background":
                    # White mask = subject; invert it to blur the background.
                    blend_mask = ImageOps.invert(mask)
                else:
                    blend_mask = mask
                result = join_alpha(
                    Image.composite(blurred, source, blend_mask), alpha
                )
                outcome["result"] = result
            except Exception as error:
                outcome["error"] = str(error) or type(error).__name__

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()

        # Tk is only used from the main thread.
        def poll():
            if thread.is_alive():
                self.root.after(50, poll)
                return
            self._finish_selective_blur(
                outcome.get("result"), target, revision, outcome.get("error")
            )

        self.root.after(50, poll)

    def _finish_selective_blur(self, result, target, revision, error):
        self._selective_busy = False
        self.foreground_blur_button.configure(state="normal")
        self.background_blur_button.configure(state="normal")

        if revision != self._image_revision:
            self.status.config(text="Selective blur cancelled because the image changed")
            return

        if error:
            if "No module named 'rembg'" in error or "rembg" in error.lower() and "module" in error.lower():
                messagebox.showerror(
                    "AI Selective Blur - Missing component",
                    "The AI segmentation package is not installed.\n\n"
                    "Install it in a Python virtual environment with:\n\n"
                    "python3 -m venv .venv\n"
                    "source .venv/bin/activate\n"
                    "python -m pip install --upgrade pip\n"
                    "python -m pip install Pillow \"rembg[cpu]\"\n\n"
                    "Then start FotoFlux using the Python interpreter from .venv."
                )
            else:
                messagebox.showerror("Selective Blur Error", error)
            self.status.config(text="Selective blur could not be completed")
            return

        self.save_undo()

        if self.right_effect_base is None:
            self.right_effect_base = self.current

        self.current = result
        self.refresh_view()
        label = "Background Blur" if target == "background" else "Foreground Blur"
        self.status.config(text=f"{label} applied successfully")

    # --------------------------------------------------
    # ROTATION AND FLIP
    # --------------------------------------------------

    def rotate(self, angle):

        if self.current is None or self._busy:
            return

        self.cancel_pending_preview()
        self.save_undo()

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

        self.current = self.original
        self.right_effect_base = None

        self.preview_image = None

        self.reset_slider_values()

        self.update_display()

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
        if extension[1:].lower() not in SAVE_EXTENSIONS:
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

    root.mainloop()