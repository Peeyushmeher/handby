// The Windows app (O-0172): a tray icon with status at a glance, and a window on the existing control panel.
// Built by desktop/app.py with the C# compiler that ships with Windows (.NET Framework 4.x, C# 5): no SDK, no
// NuGet, nothing to download. Naming.cs (APP name, token header) is generated from relay/naming.py at build time.
// The window is Microsoft Edge in app mode (no tabs, no address bar) with its own profile: Edge is part of
// Windows 10/11, so there is no web view runtime to ship. ponytail: switch to an embedded WebView2 only if the
// Edge window ever falls short (it needs the WebView2 SDK dlls, a new dependency).
//   HandbyApp.exe --home <dir> [--background]    tray + (unless --background) open the window
//   HandbyApp.exe --summary <status.json|->      print "level|title|detail" for a status reply (tests)
using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.IO;
using System.Net;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;

static class Status
{
    // Same rules as desktop/mac/HandbyApp.swift and desktop/app.py SUMMARY_CASES (a test runs all three).
    // level: ok (sage), idle (grey), attn (coral), off (grey, hollow)
    public static string[] Summary(Dictionary<string, object> d)
    {
        if (d == null) return new[] { "off", Naming.App + " is not running", "Click Start " + Naming.App + "." };
        if (d.ContainsKey("error")) return new[] { "off", "Can't open " + Naming.App, Str(d["error"]) };
        if (Bool(d, "stopped")) return new[] { "attn", "Agent stopped", "Resume it from your phone." };
        var devs = d.ContainsKey("devices") ? d["devices"] as ArrayList : null;
        if (devs == null || devs.Count == 0) return new[] { "attn", "Pair your iPhone", "Open " + Naming.App + " and scan the code." };
        var net = d.ContainsKey("network") ? d["network"] as ArrayList : null;
        if (net != null && net.Count == 2 && !(net[0] is bool && (bool)net[0])) return new[] { "attn", "Phone can't reach this computer", Str(net[1]) };
        if (Bool(d, "connected")) return new[] { "ok", "Phone connected", "Ready to talk." };
        string heard = d.ContainsKey("last_heard") ? Str(d["last_heard"]) : "";
        return new[] { "idle", "Ready", heard.Length > 0 ? "Phone away · last heard " + heard : "Phone away right now." };
    }

    static bool Bool(Dictionary<string, object> d, string k) { return d.ContainsKey(k) && d[k] is bool && (bool)d[k]; }
    static string Str(object o) { return o == null ? "" : o.ToString(); }
}

static class Window
{
    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr h);
    [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr h, int cmd);
    [DllImport("user32.dll")] static extern bool IsIconic(IntPtr h);

    /// Opens the panel window, or brings the open one to the front. Returns an error message or null.
    public static string Open(int port, string token, string section)
    {
        if (section.Length == 0) {  // a section link (Pair a phone) opens a window on that section
            foreach (var p in Process.GetProcessesByName("msedge")) {
                try {
                    if (p.MainWindowHandle != IntPtr.Zero && p.MainWindowTitle == Naming.App) {
                        if (IsIconic(p.MainWindowHandle)) ShowWindow(p.MainWindowHandle, 9);  // SW_RESTORE
                        SetForegroundWindow(p.MainWindowHandle);
                        return null;
                    }
                } catch (Exception) { }
            }
        }
        // The token rides in the fragment: never sent over the network; the page keeps it for this window only.
        string url = "http://127.0.0.1:" + port + "/setup#t=" + token + (section.Length > 0 ? "&s=" + section : "");
        string edge = Edge();
        try {
            if (edge != null)
                Process.Start(new ProcessStartInfo(edge, Args(url, Profile())) { UseShellExecute = false });
            else Process.Start(url);  // no Edge: the default browser
            return null;
        } catch (Exception e) { return e.Message; }
    }

    public static string Args(string url, string profile)
    {
        return "--app=\"" + url + "\" --user-data-dir=\"" + profile +
               "\" --window-size=1000,740 --no-first-run --no-default-browser-check";
    }

    static string Profile() { return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), Naming.App, "window"); }

    static string Edge()
    {
        foreach (var root in new[] { Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86),
                                     Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles),
                                     Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData) }) {
            string f = Path.Combine(root, "Microsoft", "Edge", "Application", "msedge.exe");
            if (root.Length > 0 && File.Exists(f)) return f;
        }
        return null;
    }
}

class App : ApplicationContext
{
    readonly string home;
    readonly int port;
    readonly NotifyIcon tray = new NotifyIcon();
    readonly ToolStripMenuItem title = new ToolStripMenuItem(), detail = new ToolStripMenuItem(), start;
    readonly System.Windows.Forms.Timer timer = new System.Windows.Forms.Timer();
    readonly SynchronizationContext ui;
    readonly Bitmap baseIcon;
    string level = "";
    int busy;

    App(string home, bool background)
    {
        this.home = home;
        port = Port(home);
        ui = SynchronizationContext.Current ?? new WindowsFormsSynchronizationContext();
        string png = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "icon.png");
        baseIcon = File.Exists(png) ? new Bitmap(new MemoryStream(File.ReadAllBytes(png))) : null;  // no file lock: upgrades replace it
        var menu = new ContextMenuStrip();
        title.Enabled = false; title.Font = new Font(menu.Font, FontStyle.Bold);
        detail.Enabled = false;
        menu.Items.Add(title); menu.Items.Add(detail); menu.Items.Add(new ToolStripSeparator());
        var open = new ToolStripMenuItem("Open " + Naming.App, null, delegate { OpenWindow(""); });
        open.Font = new Font(menu.Font, FontStyle.Bold);
        menu.Items.Add(open);
        menu.Items.Add(new ToolStripMenuItem("Pair a phone", null, delegate { OpenWindow("phones"); }));
        start = new ToolStripMenuItem("Start " + Naming.App, null, delegate { StartRelay(); });
        menu.Items.Add(start);
        menu.Items.Add(new ToolStripSeparator());
        menu.Items.Add(new ToolStripMenuItem("Close this icon (" + Naming.App + " keeps running)", null, delegate { Quit(); }));
        tray.ContextMenuStrip = menu;
        tray.MouseClick += delegate(object s, MouseEventArgs e) { if (e.Button == MouseButtons.Left) OpenWindow(""); };
        Show(Status.Summary(null));
        tray.Visible = true;
        timer.Interval = 5000;
        timer.Tick += delegate { Poll(); };
        timer.Start();
        Poll();
        if (!background) OpenWindow("");
    }

    static int Port(string home)
    {
        try {
            var cfg = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(File.ReadAllText(Path.Combine(home, "config.json")));
            return Convert.ToInt32(cfg["speak_port"]);
        } catch (Exception) { return 8787; }
    }

    string Token() { try { return File.ReadAllText(Path.Combine(home, ".local-token")).Trim(); } catch (Exception) { return ""; } }

    void Poll()
    {
        if (Interlocked.Exchange(ref busy, 1) == 1) return;  // /setup/status can take a few seconds (tailscale status)
        ThreadPool.QueueUserWorkItem(delegate {
            Dictionary<string, object> d = null;
            try {
                var req = (HttpWebRequest)WebRequest.Create("http://127.0.0.1:" + port + "/setup/status");
                req.Headers[Naming.TokenHeader] = Token();
                req.Timeout = 20000;
                using (var r = (HttpWebResponse)req.GetResponse())
                using (var sr = new StreamReader(r.GetResponseStream(), Encoding.UTF8))
                    d = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(sr.ReadToEnd());
            } catch (WebException e) {
                var r = e.Response as HttpWebResponse;
                if (r != null) d = new Dictionary<string, object> { { "error", r.StatusCode == HttpStatusCode.Unauthorized ? "Its key does not match: reinstall " + Naming.App + "." : "It answered " + (int)r.StatusCode + "." } };
            } catch (Exception) { }
            var s = Status.Summary(d);
            ui.Post(delegate { Show(s); Interlocked.Exchange(ref busy, 0); }, null);
        });
    }

    void Show(string[] s)
    {
        title.Text = s[1];
        detail.Text = s[2];
        start.Visible = s[0] == "off";
        string tip = Naming.App + ": " + s[1];
        tray.Text = tip.Length > 63 ? tip.Substring(0, 63) : tip;  // NotifyIcon.Text limit
        if (s[0] == level) return;
        level = s[0];
        var old = tray.Icon;
        tray.Icon = MakeIcon(level);
        if (old != null) { DestroyIcon(old.Handle); old.Dispose(); }
    }

    // The app icon with a status dot in the corner, like the dot on the phone's computer chip.
    Icon MakeIcon(string lvl)
    {
        int n = SystemInformation.SmallIconSize.Width * 2;  // draw at 2x, Windows scales down cleanly
        using (var bmp = new Bitmap(n, n))
        using (var g = Graphics.FromImage(bmp)) {
            g.SmoothingMode = SmoothingMode.AntiAlias;
            g.InterpolationMode = InterpolationMode.HighQualityBicubic;
            if (baseIcon != null) g.DrawImage(baseIcon, 0, 0, n, n);
            else using (var b = new SolidBrush(Color.FromArgb(0x1F, 0x3A, 0x60))) g.FillRectangle(b, 0, 0, n, n);
            Color c = lvl == "ok" ? Color.FromArgb(0x5F, 0x9E, 0x7C) : lvl == "attn" ? Color.FromArgb(0xE8, 0x60, 0x3F)
                : Color.FromArgb(0x9A, 0x92, 0x8A);
            float ring = n * 0.54f, rx = n - ring, pad = n * 0.07f, dot = ring - 2 * pad;  // bottom-right
            using (var w = new SolidBrush(Color.White)) g.FillEllipse(w, rx, rx, ring, ring);
            if (lvl == "off") using (var p = new Pen(c, n * 0.08f)) g.DrawEllipse(p, rx + pad + n * 0.04f, rx + pad + n * 0.04f, dot - n * 0.08f, dot - n * 0.08f);
            else using (var b = new SolidBrush(c)) g.FillEllipse(b, rx + pad, rx + pad, dot, dot);
            return Icon.FromHandle(bmp.GetHicon());
        }
    }

    [DllImport("user32.dll")] static extern bool DestroyIcon(IntPtr h);

    void OpenWindow(string section)
    {
        string err = Window.Open(port, Token(), section);
        if (err != null) tray.ShowBalloonTip(5000, Naming.App, "Could not open the window: " + err, ToolTipIcon.Warning);
    }

    void StartRelay()
    {
        // the same shim the logon task runs (<home>\bin\<slug>.cmd up), without a console window
        string cmd = Path.Combine(home, "bin", Naming.Slug + ".cmd");
        try {
            Process.Start(new ProcessStartInfo(cmd, "up") { UseShellExecute = false, CreateNoWindow = true });
            tray.ShowBalloonTip(4000, Naming.App, "Starting " + Naming.App + "…", ToolTipIcon.Info);
        } catch (Exception e) {
            tray.ShowBalloonTip(5000, Naming.App, "Could not start it: " + e.Message, ToolTipIcon.Warning);
        }
    }

    // The Start-menu / Desktop shortcut icon: icon.png at 256 px as a PNG-in-ICO (Windows Vista and later).
    static void WriteIco(string path)
    {
        byte[] png;
        using (var src = new Bitmap(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "icon.png")))
        using (var bmp = new Bitmap(256, 256))
        using (var g = Graphics.FromImage(bmp))
        using (var ms = new MemoryStream()) {
            g.InterpolationMode = InterpolationMode.HighQualityBicubic;
            g.DrawImage(src, 0, 0, 256, 256);
            bmp.Save(ms, System.Drawing.Imaging.ImageFormat.Png);
            png = ms.ToArray();
        }
        using (var w = new BinaryWriter(File.Create(path))) {
            w.Write((short)0); w.Write((short)1); w.Write((short)1);           // ICONDIR: icon, 1 image
            w.Write((byte)0); w.Write((byte)0); w.Write((byte)0); w.Write((byte)0);  // 256x256, no palette
            w.Write((short)1); w.Write((short)32); w.Write(png.Length); w.Write(22);  // planes, bpp, size, offset
            w.Write(png);
        }
    }

    void Quit() { tray.Visible = false; timer.Stop(); ExitThread(); }

    [STAThread]
    static int Main(string[] args)
    {
        string home = null; bool background = false;
        for (int i = 0; i < args.Length; i++) {
            if (args[i] == "--summary" && i + 1 < args.Length) {
                string text = args[i + 1] == "-" ? Console.In.ReadToEnd() : File.ReadAllText(args[i + 1]);
                var d = text.Trim() == "null" ? null : new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(text);
                var b = Encoding.UTF8.GetBytes(string.Join("|", Status.Summary(d)));
                using (var o = Console.OpenStandardOutput()) o.Write(b, 0, b.Length);
                return 0;
            }
            if (args[i] == "--write-ico" && i + 1 < args.Length) { WriteIco(args[i + 1]); return 0; }
            if (args[i] == "--home" && i + 1 < args.Length) home = args[++i];
            else if (args[i] == "--background") background = true;
        }
        home = home ?? Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), "." + Naming.Slug);
        bool first;
        using (var m = new Mutex(true, "Local\\" + Naming.App + ".desktop", out first)) {
            if (!first) {  // already in the tray: just open the window
                if (!background) Window.Open(Port(home), File.Exists(Path.Combine(home, ".local-token")) ?
                    File.ReadAllText(Path.Combine(home, ".local-token")).Trim() : "", "");
                return 0;
            }
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.Run(new App(home, background));
        }
        return 0;
    }
}
