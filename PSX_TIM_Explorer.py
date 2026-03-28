import tkinter as tk
from tkinter import filedialog, messagebox
import struct, os, traceback

try:
    from PIL import Image, ImageTk, ImageDraw
except ImportError:
    _r = tk.Tk(); _r.withdraw()
    messagebox.showerror("Missing Pillow",
        "This tool requires Pillow.\nInstall with:  pip install Pillow")
    raise SystemExit(1)


_CD_SYNC = b'\x00\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\x00'
_CD_SEC  = 2352
_CD_HDR  = 24
_CD_F1   = 2048
_CD_F2   = 2324


def _is_bin(data):
    return (len(data) >= _CD_SEC
            and bytes(data[:12]) == _CD_SYNC
            and len(data) % _CD_SEC == 0)


def _strip_sectors(data):
    stripped = bytearray()
    smap     = []
    n        = len(data) // _CD_SEC

    for i in range(n):
        base    = i * _CD_SEC
        submode = data[base + 0x12] if base + 0x13 < len(data) else 0
        plen    = _CD_F2 if (submode & 0x20) else _CD_F1
        bstart  = base + _CD_HDR
        sstart  = len(stripped)
        smap.append((sstart, bstart, plen))
        stripped.extend(data[bstart : bstart + plen])

    return stripped, smap


def _sector_at(smap, off):
    lo, hi = 0, len(smap) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if smap[mid][0] <= off:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _patch_bin(bin_data, smap, stripped_off, new_bytes):
    src = 0
    tot = len(new_bytes)
    si  = _sector_at(smap, stripped_off)

    while src < tot and si < len(smap):
        ss, bs, plen = smap[si]
        intra = (stripped_off + src) - ss
        avail = plen - intra
        take  = min(avail, tot - src)
        bin_data[bs + intra : bs + intra + take] = new_bytes[src : src + take]
        src += take
        si  += 1


class TIMImage:

    def __init__(self):
        self.bpp = 0
        self.has_clut = False
        self.clut_x = self.clut_y = 0
        self.clut_w = self.clut_h = 0
        self.clut_colors = []
        self.img_x = self.img_y = 0
        self.img_w = self.img_h = 0
        self.pixel_data = b''
        self.offset = 0
        self.size = 0
        self._cb = 0
        self._pb = 0
        self.modified = False

    @property
    def width(self):
        return (self.img_w * 4, self.img_w * 2,
                self.img_w, max(1, self.img_w * 2 // 3))[self.bpp]

    @property
    def height(self):
        return self.img_h

    @property
    def label(self):
        return ("4bpp CLUT", "8bpp CLUT", "16bpp", "24bpp")[self.bpp]

    @staticmethod
    def _dec(v):
        r5 = v & 0x1F
        g5 = (v >> 5) & 0x1F
        b5 = (v >> 10) & 0x1F
        r = (r5 << 3) | (r5 >> 2)
        g = (g5 << 3) | (g5 >> 2)
        b = (b5 << 3) | (b5 >> 2)
        if v == 0:
            return (0, 0, 0, 0)
        return (r, g, b, 255)

    @staticmethod
    def _enc(r, g, b, a=255):
        r5 = (r >> 3) & 0x1F
        g5 = (g >> 3) & 0x1F
        b5 = (b >> 3) & 0x1F
        if r5 == 0 and g5 == 0 and b5 == 0 and a < 128:
            return 0x0000
        stp = 1 if (a < 255 or (r5 | g5 | b5) == 0) else 0
        return r5 | (g5 << 5) | (b5 << 10) | (stp << 15)

    @classmethod
    def parse(cls, data, off=0):
        L = len(data)
        if L < off + 8:
            return None
        tag, fl = struct.unpack_from('<II', data, off)
        if tag != 0x10 or fl not in (0x02, 0x03, 0x08, 0x09):
            return None

        t = cls()
        t.offset = off
        t.bpp = fl & 7
        t.has_clut = bool(fl & 8)
        p = off + 8

        if t.has_clut:
            if L < p + 12:
                return None
            bl = struct.unpack_from('<I', data, p)[0]
            if bl < 12 or bl > 0x100000 or L < p + bl:
                return None
            t.clut_x, t.clut_y, t.clut_w, t.clut_h = \
                struct.unpack_from('<4H', data, p + 4)
            if t.clut_w == 0 or t.clut_h == 0:
                return None
            if bl - 12 < t.clut_w * t.clut_h * 2:
                return None
            if t.clut_x >= 1024 or t.clut_y >= 512:
                return None
            t._cb = bl
            for i in range(t.clut_w * t.clut_h):
                v = struct.unpack_from('<H', data, p + 12 + i * 2)[0]
                t.clut_colors.append(cls._dec(v))
            p += bl

        if L < p + 12:
            return None
        bl = struct.unpack_from('<I', data, p)[0]
        if bl < 12 or bl > 0x800000 or L < p + bl:
            return None
        t.img_x, t.img_y, t.img_w, t.img_h = \
            struct.unpack_from('<4H', data, p + 4)
        if t.img_w == 0 or t.img_h == 0:
            return None
        if t.width <= 0 or t.width > 2048 or t.height > 1024:
            return None
        if bl - 12 < t.img_w * t.img_h * 2:
            return None
        if t.img_x >= 1024 or t.img_y >= 512:
            return None
        t._pb = bl
        t.pixel_data = data[p + 12 : p + bl]
        p += bl
        t.size = p - off
        return t

    def to_pil(self, pal=0):
        w, h = self.width, self.height
        img = Image.new('RGBA', (w, h))
        pd = self.pixel_data

        if self.bpp == 0:
            base = pal * self.clut_w
            pt = self.clut_colors[base : base + 16]
            pt += [(0,0,0,0)] * (16 - len(pt))
            px = []
            for y in range(h):
                rs = y * self.img_w * 2
                for x in range(w):
                    bi = rs + x // 2
                    if bi < len(pd):
                        b = pd[bi]
                        idx = (b & 0xF) if not (x & 1) else (b >> 4) & 0xF
                        px.append(pt[idx])
                    else:
                        px.append((0,0,0,0))
            img.putdata(px)

        elif self.bpp == 1:
            base = pal * self.clut_w
            pt = self.clut_colors[base : base + 256]
            pt += [(0,0,0,0)] * (256 - len(pt))
            px = []
            for y in range(h):
                rs = y * self.img_w * 2
                for x in range(w):
                    bi = rs + x
                    if bi < len(pd):
                        px.append(pt[pd[bi]])
                    else:
                        px.append((0,0,0,0))
            img.putdata(px)

        elif self.bpp == 2:
            n = min(w * h, len(pd) // 2)
            vals = struct.unpack_from(f'<{n}H', pd) if n else ()
            px = [self._dec(v) for v in vals]
            px += [(0,0,0,0)] * (w * h - len(px))
            img.putdata(px)

        elif self.bpp == 3:
            px = []
            for y in range(h):
                rs = y * self.img_w * 2
                for x in range(w):
                    o = rs + x * 3
                    if o + 3 <= len(pd):
                        px.append((pd[o], pd[o+1], pd[o+2], 255))
                    else:
                        px.append((0,0,0,255))
            img.putdata(px)

        return img

    def to_bytes(self):
        out = bytearray(struct.pack('<II', 0x10,
                        self.bpp | (0x08 if self.has_clut else 0)))

        if self.has_clut:
            cd = bytearray()
            for c in self.clut_colors:
                cd += struct.pack('<H', self._enc(*c))
            need = self._cb - 12
            cd = (cd + b'\x00' * max(0, need - len(cd)))[:need]
            out += struct.pack('<I', self._cb)
            out += struct.pack('<4H', self.clut_x, self.clut_y,
                               self.clut_w, self.clut_h)
            out += cd

        pd = bytearray(self.pixel_data)
        need = self._pb - 12
        pd = (pd + b'\x00' * max(0, need - len(pd)))[:need]
        out += struct.pack('<I', self._pb)
        out += struct.pack('<4H', self.img_x, self.img_y,
                           self.img_w, self.img_h)
        out += pd
        return bytes(out)

    def replace_from_pil(self, src_img):
        w, h = self.width, self.height
        rgba = src_img.convert('RGBA').resize((w, h), Image.LANCZOS)

        if self.bpp == 0:
            q = rgba.convert('RGB').quantize(colors=16)
            pal = q.getpalette()
            for i in range(min(16, len(self.clut_colors))):
                self.clut_colors[i] = (pal[i*3], pal[i*3+1], pal[i*3+2], 255)
            px = bytearray()
            for y in range(h):
                for x in range(0, w, 2):
                    i0 = q.getpixel((x, y)) & 0xF
                    i1 = q.getpixel((min(x+1, w-1), y)) & 0xF
                    px.append(i0 | (i1 << 4))
            self.pixel_data = bytes(px)

        elif self.bpp == 1:
            q = rgba.convert('RGB').quantize(colors=256)
            pal = q.getpalette()
            for i in range(min(256, len(self.clut_colors))):
                self.clut_colors[i] = (pal[i*3], pal[i*3+1], pal[i*3+2], 255)
            px = bytearray()
            for y in range(h):
                for x in range(w):
                    px.append(q.getpixel((x, y)) & 0xFF)
            self.pixel_data = bytes(px)

        elif self.bpp == 2:
            px = bytearray()
            for c in rgba.getdata():
                px += struct.pack('<H', self._enc(*c))
            self.pixel_data = bytes(px)

        elif self.bpp == 3:
            px = bytearray()
            for y in range(h):
                for x in range(w):
                    r, g, b, _ = rgba.getpixel((x, y))
                    px += bytes([r, g, b])
            self.pixel_data = bytes(px)

        self.modified = True


def scan_tims(data):
    found = []
    i, end = 0, len(data)
    while i < end - 12:
        if (data[i] == 0x10 and data[i+1] == 0
                and data[i+2] == 0 and data[i+3] == 0):
            fl = struct.unpack_from('<I', data, i + 4)[0]
            if fl in (0x02, 0x03, 0x08, 0x09):
                try:
                    t = TIMImage.parse(data, i)
                    if t and t.width >= 2 and t.height >= 2:
                        found.append(t)
                        i += t.size
                        continue
                except Exception:
                    pass
        i += 4
    return found


C_BG     = '#c0c0c0'
C_DARK   = '#808080'
C_VDARK  = '#404040'
C_LIGHT  = '#dfdfdf'
C_WHITE  = '#ffffff'
C_BLUE   = '#000080'
C_CYAN   = '#008080'
C_YINFO  = '#ffffcc'
C_CANVAS = '#1a1a2e'
C_RED    = '#cc0000'
C_BTNHI  = '#d4d0c8'

FNT      = ('Arial', 9)
FNT_B    = ('Arial', 9, 'bold')
FNT_M    = ('Consolas', 9)
FNT_T    = ('Arial', 10, 'bold')
FNT_BIG  = ('Arial', 12, 'bold')


class RetroApp(tk.Tk):

    def __init__(self):
        super().__init__()
        self.title("PSX TIM Explorer v1.0")
        self.geometry("1080x720")
        self.minsize(860, 540)
        self.configure(bg=C_BG)

        self.bin_data   = None
        self.bin_path   = None
        self.scan_data  = None
        self.sector_map = None
        self.tims       = []
        self.cur_tim    = None
        self.cur_photo  = None
        self.pal_idx    = 0

        self._build_menu()
        self._build_toolbar()
        self._build_body()
        self._build_statusbar()

        self.bind('<Control-o>', lambda e: self.do_open())
        self.bind('<Control-s>', lambda e: self.do_save())
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_menu(self):
        mkw = dict(bg=C_BG, activebackground=C_BLUE,
                   activeforeground=C_WHITE, tearoff=0)
        mb = tk.Menu(self, bg=C_BG, activebackground=C_BLUE,
                     activeforeground=C_WHITE)

        fm = tk.Menu(mb, **mkw)
        fm.add_command(label="Open BIN / DAT…", command=self.do_open,
                       accelerator="Ctrl+O")
        fm.add_separator()
        fm.add_command(label="Save BIN",   command=self.do_save,
                       accelerator="Ctrl+S")
        fm.add_command(label="Save As…",   command=self.do_save_as)
        fm.add_separator()
        fm.add_command(label="Exit",       command=self._on_close)
        mb.add_cascade(label="File", menu=fm)

        em = tk.Menu(mb, **mkw)
        em.add_command(label="Export selected → PNG…",  command=self.do_export_png)
        em.add_command(label="Export selected → TIM…",  command=self.do_export_tim)
        em.add_separator()
        em.add_command(label="Export ALL → PNGs…",      command=self.do_export_all)
        mb.add_cascade(label="Export", menu=em)

        im = tk.Menu(mb, **mkw)
        im.add_command(label="Replace selected from image…",
                       command=self.do_replace)
        mb.add_cascade(label="Import", menu=im)

        hm = tk.Menu(mb, **mkw)
        hm.add_command(label="About…", command=self.do_about)
        mb.add_cascade(label="Help", menu=hm)
        self.config(menu=mb)

    def _build_toolbar(self):
        bar = tk.Frame(self, bg=C_BG, bd=1, relief='raised')
        bar.pack(fill='x')

        bk = dict(bg=C_BG, relief='raised', bd=2, font=FNT_B,
                  padx=10, pady=2, activebackground=C_BTNHI, cursor='hand2')

        tk.Button(bar, text="\U0001f4c2 Open",    command=self.do_open,       **bk)\
            .pack(side='left', padx=2, pady=3)
        tk.Button(bar, text="\U0001f4be Save",    command=self.do_save,       **bk)\
            .pack(side='left', padx=2, pady=3)
        self._vsep(bar)
        tk.Button(bar, text="\U0001f5bc Export",  command=self.do_export_png, **bk)\
            .pack(side='left', padx=2, pady=3)
        tk.Button(bar, text="\U0001f4e5 Replace", command=self.do_replace,    **bk)\
            .pack(side='left', padx=2, pady=3)
        self._vsep(bar)

        tk.Label(bar, text="Zoom:", bg=C_BG, font=FNT).pack(side='left',
                                                              padx=(8, 2))
        self.zoom_var = tk.StringVar(value="2x")
        om = tk.OptionMenu(bar, self.zoom_var,
                           "1x", "2x", "4x", "8x", "Fit",
                           command=lambda *_: self._preview())
        om.config(bg=C_BG, font=FNT, relief='raised', bd=2,
                  highlightthickness=0, activebackground=C_BTNHI)
        om["menu"].config(bg=C_BG, activebackground=C_BLUE,
                          activeforeground=C_WHITE)
        om.pack(side='left', padx=2, pady=3)

        tk.Label(bar, text="Palette:", bg=C_BG, font=FNT).pack(side='left',
                                                                 padx=(12, 2))
        self.pal_var = tk.IntVar(value=0)
        self.pal_sp = tk.Spinbox(bar, from_=0, to=0, width=4,
                                  textvariable=self.pal_var, font=FNT,
                                  bg=C_WHITE, relief='sunken', bd=2,
                                  command=self._pal_changed,
                                  buttonbackground=C_BG)
        self.pal_sp.pack(side='left', padx=2, pady=3)

    @staticmethod
    def _vsep(parent):
        tk.Frame(parent, width=2, bg=C_DARK).pack(side='left', fill='y',
                                                    padx=6, pady=4)

    def _build_body(self):
        pw = tk.PanedWindow(self, orient='horizontal', bg=C_DARK,
                            sashwidth=6, sashpad=1, bd=0)
        pw.pack(fill='both', expand=True, padx=4, pady=2)

        left = tk.Frame(pw, bg=C_BG, bd=2, relief='ridge')

        hdr = tk.Frame(left, bg=C_BLUE, bd=0)
        hdr.pack(fill='x')
        tk.Label(hdr, text="  TIM Textures  ", bg=C_BLUE,
                 fg=C_WHITE, font=FNT_T, anchor='w',
                 pady=3).pack(fill='x')

        lf = tk.Frame(left, bg=C_BG)
        lf.pack(fill='both', expand=True, padx=2, pady=(0, 2))

        sb = tk.Scrollbar(lf, bg=C_BG, troughcolor=C_BG,
                          activebackground=C_BTNHI)
        self.lb = tk.Listbox(lf, bg=C_WHITE, fg='black', font=FNT_M,
                              selectbackground=C_BLUE,
                              selectforeground=C_WHITE,
                              bd=2, relief='sunken', activestyle='none',
                              yscrollcommand=sb.set)
        sb.config(command=self.lb.yview)
        sb.pack(side='right', fill='y')
        self.lb.pack(side='left', fill='both', expand=True)
        self.lb.bind('<<ListboxSelect>>', self._on_sel)

        pw.add(left, minsize=310, width=340)

        right = tk.Frame(pw, bg=C_BG, bd=2, relief='ridge')

        hdr2 = tk.Frame(right, bg=C_BLUE, bd=0)
        hdr2.pack(fill='x')
        tk.Label(hdr2, text="  Texture Preview  ", bg=C_BLUE,
                 fg=C_WHITE, font=FNT_T, anchor='w',
                 pady=3).pack(fill='x')

        self.info_var = tk.StringVar(value="No file loaded.")
        tk.Label(right, textvariable=self.info_var, bg=C_YINFO, fg='black',
                 font=FNT, anchor='w', bd=1, relief='sunken',
                 padx=6, pady=2).pack(fill='x', padx=3, pady=(3, 0))

        cf = tk.Frame(right, bg=C_BG)
        cf.pack(fill='both', expand=True, padx=3, pady=3)

        self.cvs = tk.Canvas(cf, bg=C_CANVAS, bd=2, relief='sunken',
                              cursor='crosshair')
        xsb = tk.Scrollbar(cf, orient='horizontal', command=self.cvs.xview,
                            bg=C_BG, troughcolor=C_BG)
        ysb = tk.Scrollbar(cf, orient='vertical', command=self.cvs.yview,
                            bg=C_BG, troughcolor=C_BG)
        self.cvs.config(xscrollcommand=xsb.set, yscrollcommand=ysb.set)
        xsb.pack(side='bottom', fill='x')
        ysb.pack(side='right', fill='y')
        self.cvs.pack(fill='both', expand=True)

        pw.add(right, minsize=460)

    def _build_statusbar(self):
        sf = tk.Frame(self, bd=0, bg=C_BG)
        sf.pack(fill='x', side='bottom', pady=(0, 0))

        inner = tk.Frame(sf, bd=1, relief='sunken', bg=C_BG)
        inner.pack(fill='x', padx=2, pady=2)

        self.stat = tk.StringVar(
            value="Ready \u2014 Open a PSX BIN / DAT file to scan for textures.")
        tk.Label(inner, textvariable=self.stat, bg=C_BG, font=FNT,
                 anchor='w', padx=6).pack(side='left', fill='x', expand=True)

        self.cnt = tk.StringVar(value="0 TIMs")
        tk.Label(inner, textvariable=self.cnt, bg=C_BG, font=FNT_B,
                 anchor='center', bd=1, relief='sunken', width=14,
                 padx=4).pack(side='right', padx=(4, 2))

    def do_open(self):
        p = filedialog.askopenfilename(
            title="Open PSX File",
            filetypes=[("PSX data files",
                        "*.bin *.dat *.img *.tim *.arc *.pak *.bs *.str"),
                       ("All files", "*.*")])
        if not p:
            return

        self.stat.set(f"Loading {os.path.basename(p)}\u2026")
        self.config(cursor='watch')
        self.update_idletasks()

        try:
            with open(p, 'rb') as f:
                raw = bytearray(f.read())
        except Exception as e:
            self.config(cursor='')
            messagebox.showerror("Read Error", str(e))
            return

        if _is_bin(raw):
            self.stat.set(
                "Raw CD-ROM BIN detected \u2014 stripping sector overhead\u2026")
            self.update_idletasks()
            stripped, smap  = _strip_sectors(raw)
            self.bin_data   = raw
            self.scan_data  = stripped
            self.sector_map = smap
            bin_tag = "  [RAW BIN \u2014 sectors stripped]"
        else:
            self.bin_data   = raw
            self.scan_data  = raw
            self.sector_map = None
            bin_tag = ""

        self.bin_path = p
        self.stat.set("Scanning for TIM signatures\u2026")
        self.update_idletasks()

        self.tims = scan_tims(self.scan_data)
        self.cur_tim = None
        self.cvs.delete('all')
        self._reflist()

        name = os.path.basename(p)
        self.info_var.set(f"{name}  \u2014  {len(raw):,} bytes{bin_tag}")
        self.cnt.set(f"{len(self.tims)} TIMs")
        self.stat.set(
            f"Found {len(self.tims)} TIM texture(s) in {name}{bin_tag}")
        self.title(f" PSX TIM Explorer   \u2014  {name}")
        self.config(cursor='')

    def do_save(self):
        if not self.bin_data:
            return messagebox.showwarning("No File", "No file is loaded.")
        if not self.bin_path:
            return self.do_save_as()
        self._write(self.bin_path)

    def do_save_as(self):
        if not self.bin_data:
            return messagebox.showwarning("No File", "No file is loaded.")
        p = filedialog.asksaveasfilename(
            title="Save As", defaultextension=".bin",
            filetypes=[("BIN files", "*.bin"), ("All", "*.*")])
        if p:
            self._write(p)

    def _write(self, path):
        n = 0
        for t in self.tims:
            if not t.modified:
                continue
            nb = t.to_bytes()
            if len(nb) <= t.size:
                if self.sector_map is not None:
                    _patch_bin(self.bin_data, self.sector_map, t.offset, nb)
                    self.scan_data[t.offset : t.offset + len(nb)] = nb
                else:
                    self.bin_data[t.offset : t.offset + len(nb)] = nb
                t.modified = False
                n += 1
            else:
                messagebox.showwarning(
                    "Size Mismatch",
                    f"TIM @0x{t.offset:X}: rebuilt size ({len(nb)}) "
                    f"> original ({t.size}).  Skipped.")
        try:
            with open(path, 'wb') as f:
                f.write(self.bin_data)
            self.bin_path = path
            self.stat.set(f"Saved to {os.path.basename(path)}  "
                          f"({n} texture(s) written)")
            self._reflist()
        except Exception as e:
            messagebox.showerror("Save Error", str(e))

    def do_export_png(self):
        t = self._sel()
        if not t:
            return
        img = t.to_pil(self.pal_idx)
        p = filedialog.asksaveasfilename(
            title="Export as Image", defaultextension=".png",
            initialfile=f"tim_{t.offset:08X}.png",
            filetypes=[("PNG image", "*.png"), ("JPEG image", "*.jpg")])
        if not p:
            return
        if p.lower().endswith(('.jpg', '.jpeg')):
            img.convert('RGB').save(p, quality=95)
        else:
            img.save(p)
        self.stat.set(f"Exported \u2192 {os.path.basename(p)}")

    def do_export_tim(self):
        t = self._sel()
        if not t:
            return
        p = filedialog.asksaveasfilename(
            title="Export as TIM", defaultextension=".tim",
            initialfile=f"tim_{t.offset:08X}.tim",
            filetypes=[("TIM file", "*.tim")])
        if not p:
            return
        with open(p, 'wb') as f:
            f.write(t.to_bytes())
        self.stat.set(f"Exported \u2192 {os.path.basename(p)}")

    def do_export_all(self):
        if not self.tims:
            return messagebox.showinfo("Nothing", "No TIMs to export.")
        folder = filedialog.askdirectory(title="Export All PNGs Into\u2026")
        if not folder:
            return
        self.config(cursor='watch')
        self.update_idletasks()
        ok = 0
        for t in self.tims:
            try:
                fname = f"tim_{t.offset:08X}_{t.width}x{t.height}.png"
                t.to_pil().save(os.path.join(folder, fname))
                ok += 1
            except Exception:
                pass
        self.config(cursor='')
        self.stat.set(f"Exported {ok}/{len(self.tims)} textures to {folder}")
        messagebox.showinfo("Batch Export",
                            f"Exported {ok} PNG(s) to:\n{folder}")

    def do_replace(self):
        t = self._sel()
        if not t:
            return

        p = filedialog.askopenfilename(
            title="Select Replacement Image",
            filetypes=[("Image files",
                        "*.png *.jpg *.jpeg *.bmp *.gif *.tga *.webp"),
                       ("All files", "*.*")])
        if not p:
            return

        try:
            src = Image.open(p)
        except Exception as e:
            return messagebox.showerror("Image Error", str(e))

        rw, rh = t.width, t.height
        sw, sh = src.size

        ok = messagebox.askyesno(
            "Replace Texture",
            f"Original TIM:   {rw} \u00d7 {rh}   ({t.label})\n"
            f"Your image:      {sw} \u00d7 {sh}\n\n"
            f"The image will be resized to {rw}\u00d7{rh}\n"
            f"and converted to {t.label}.\n\n"
            f"Continue?")
        if not ok:
            return

        self.config(cursor='watch')
        self.update_idletasks()
        try:
            t.replace_from_pil(src)
            self._reflist()
            self._preview()
            self.stat.set(f"Replaced TIM @0x{t.offset:X}  \u2014  "
                          f"Save to apply changes!")
        except Exception:
            messagebox.showerror("Replace Error", traceback.format_exc())
        finally:
            self.config(cursor='')

    def do_about(self):
        messagebox.showinfo(
            "About PSX TIM Explorer",
            "PSX TIM Explorer v1.0\n\n"
            "Released 2026-03-28\n\n"
            "Developed by: ¹CuteCatboy❤\n\n"
            "Discord: hotcatboy\n\n"
            "GitHub: https://github.com/1CuteCatboy"
        )

    def _sel(self):
        s = self.lb.curselection()
        if not s:
            messagebox.showinfo("No Selection",
                                "Select a TIM from the list first.")
            return None
        return self.tims[s[0]]

    def _reflist(self):
        prev = self.lb.curselection()
        idx = prev[0] if prev else -1
        self.lb.delete(0, 'end')
        for i, t in enumerate(self.tims):
            mod = "  \u2605" if t.modified else ""
            line = (f"#{i:03d}  0x{t.offset:08X}  "
                    f"{t.width:>4}\u00d7{t.height:<4}  {t.label}{mod}")
            self.lb.insert('end', line)
            if t.modified:
                self.lb.itemconfig(i, fg=C_RED)
        if 0 <= idx < len(self.tims):
            self.lb.selection_set(idx)
            self.lb.see(idx)

    def _on_sel(self, _event):
        s = self.lb.curselection()
        if not s:
            return
        t = self.tims[s[0]]
        self.cur_tim = t
        mx = max(0, t.clut_h - 1) if t.has_clut else 0
        self.pal_sp.config(to=mx)
        self.pal_var.set(0)
        self.pal_idx = 0
        self._preview()

    def _pal_changed(self):
        try:
            self.pal_idx = self.pal_var.get()
        except tk.TclError:
            self.pal_idx = 0
        self._preview()

    def _preview(self):
        t = self.cur_tim
        if not t:
            return
        self.cvs.delete('all')

        try:
            img = t.to_pil(self.pal_idx)
        except Exception as e:
            self.cvs.create_text(
                200, 60, text=f"Decode error:\n{e}",
                fill='#ff4444', font=FNT_M, anchor='nw')
            return

        w, h = img.size

        zs = self.zoom_var.get()
        if zs == "Fit":
            cw = max(200, self.cvs.winfo_width() - 28)
            ch = max(200, self.cvs.winfo_height() - 28)
            z = min(cw / w, ch / h, 16.0)
        else:
            z = float(zs.replace('x', ''))

        dw = max(1, int(w * z))
        dh = max(1, int(h * z))

        cs = max(4, int(8 * z))
        tile = Image.new('RGB', (cs * 2, cs * 2))
        dr = ImageDraw.Draw(tile)
        dr.rectangle([0,  0,  cs-1,     cs-1],     fill='#888888')
        dr.rectangle([cs, 0,  cs*2-1,   cs-1],     fill='#555555')
        dr.rectangle([0,  cs, cs-1,     cs*2-1],   fill='#555555')
        dr.rectangle([cs, cs, cs*2-1,   cs*2-1],   fill='#888888')

        bg_rgb = Image.new('RGB', (dw, dh))
        tw, th = tile.size
        for yy in range(0, dh, th):
            for xx in range(0, dw, tw):
                bg_rgb.paste(tile, (xx, yy))
        bg = bg_rgb.convert('RGBA')

        resized = img.resize((dw, dh), Image.NEAREST)
        composite = Image.alpha_composite(bg, resized)

        self.cur_photo = ImageTk.PhotoImage(composite)
        pad = 14
        self.cvs.create_image(pad, pad, anchor='nw', image=self.cur_photo)
        self.cvs.create_rectangle(
            pad - 1, pad - 1,
            pad + dw, pad + dh,
            outline='#00ffff', width=1)
        self.cvs.config(scrollregion=(0, 0, dw + pad * 2, dh + pad * 2))

        parts = [
            f"Offset: 0x{t.offset:08X}",
            f"Size: {t.size:,} bytes",
            f"{w}\u00d7{h}",
            t.label,
        ]
        if t.has_clut:
            parts.append(f"Palettes: {t.clut_h}")
        if t.modified:
            parts.append("\u2605 MODIFIED")
        self.info_var.set("   |   ".join(parts))

    def _on_close(self):
        if any(t.modified for t in self.tims):
            if not messagebox.askyesno(
                    "Unsaved Changes",
                    "You have modified textures that haven't been saved.\n\n"
                    "Exit anyway?"):
                return
        self.destroy()


if __name__ == '__main__':
    app = RetroApp()
    app.mainloop()