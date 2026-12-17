// ChatGPT 账号运维台 Windows 启动入口。编译为 winexe：双击启动隐藏的 Python 服务、打开浏览器并驻留托盘。
// 参数：--background 仅启动本地服务（不打开浏览器、不驻留托盘）。
using System;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Net;
using System.Runtime.Serialization.Json;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;
using System.Xml;
using System.Xml.Linq;

internal static class ConsoleLauncher
{
    private const int DefaultPort = 8000;
    private const string Title = "ChatGPT 账号运维台";
    private static readonly string Root = AppDomain.CurrentDomain.BaseDirectory;
    // The single-file bootstrapper keeps user state outside its versioned code cache.
    // ZIP deployments continue to store state beside the launcher by default.
    private static readonly string DataRoot = Path.GetFullPath(
        Environment.GetEnvironmentVariable("CONSOLE_DATA_DIR") ?? Root);
    private static readonly string Script = Path.Combine(Root, "app.py");
    private static readonly string Config = Path.Combine(DataRoot, "config.json");
    private static readonly string WorkDir = Path.Combine(DataRoot, "work");
    private static readonly string LogFile = Path.Combine(WorkDir, "launcher.log");

    private static readonly object LogLock = new object();
    private static int port;
    private static Process server;

    private static string PortText
    {
        get { return port.ToString(CultureInfo.InvariantCulture); }
    }

    private static string Address
    {
        get { return "http://127.0.0.1:" + PortText + "/"; }
    }

    private static int ReadPort()
    {
        if (!File.Exists(Config)) return DefaultPort;

        XElement config;
        try
        {
            byte[] json = Encoding.UTF8.GetBytes(File.ReadAllText(Config, Encoding.UTF8));
            using (var reader = JsonReaderWriterFactory.CreateJsonReader(json, XmlDictionaryReaderQuotas.Max))
            {
                if (reader.MoveToContent() != XmlNodeType.Element) return DefaultPort;
                config = XElement.Load(reader, LoadOptions.PreserveWhitespace);
            }
        }
        catch (XmlException) { return DefaultPort; }

        if ((string)config.Attribute("type") != "object") return DefaultPort;

        // JSON 阅读器将转义过的属性名映射为 item 元素，并保留数字的原始表示。
        var setting = config.Elements().LastOrDefault(entry =>
            entry.Name == "port" || (entry.Name == XName.Get("item", "item") && (string)entry.Attribute("item") == "port"));
        if (setting == null) return DefaultPort;
        string kind = (string)setting.Attribute("type");
        string raw = setting.Value;
        if (kind == "null" || (kind == "string" && raw == "")) return DefaultPort;

        string number = kind == "string" ? raw.Trim() : raw;
        string format = kind == "number" ? @"\A-?(0|[1-9][0-9]*)\z" : @"\A[+-]?[0-9]+\z";
        int configured;
        if ((kind != "number" && kind != "string") || !Regex.IsMatch(number, format) ||
            !int.TryParse(number, NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out configured) ||
            configured < 1 || configured > 65535)
            throw new InvalidDataException("config.json 的 port 必须是 1 到 65535 之间的整数。");
        return configured;
    }

    // 只复用返回本机运维台首页的服务，避免端口被其他程序占用时误开。
    private static bool Ready()
    {
        var request = (HttpWebRequest)WebRequest.Create(Address);
        request.Proxy = null;
        request.AllowAutoRedirect = false;
        request.KeepAlive = false;
        request.Timeout = 800;
        request.ReadWriteTimeout = 800;
        try
        {
            using (var response = (HttpWebResponse)request.GetResponse())
            using (var reader = new StreamReader(response.GetResponseStream(), Encoding.UTF8))
            {
                if (response.StatusCode != HttpStatusCode.OK) return false;
                var buffer = new char[8192];
                int n = reader.ReadBlock(buffer, 0, buffer.Length);
                return new string(buffer, 0, n).IndexOf(Title, StringComparison.Ordinal) >= 0;
            }
        }
        catch (WebException error)
        {
            if (error.Response != null) error.Response.Close();
            return false;
        }
        catch (IOException) { return false; }
        catch (InvalidOperationException) { return false; }
        catch (NotSupportedException) { return false; }
    }

    private static void Log(string line)
    {
        try
        {
            lock (LogLock)
            {
                Directory.CreateDirectory(WorkDir);
                var info = new FileInfo(LogFile);
                if (info.Exists && info.Length > 1024 * 1024) info.Delete();
                File.AppendAllText(LogFile,
                    DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss") + " " + line + Environment.NewLine,
                    new UTF8Encoding(false));
            }
        }
        catch { }
    }

    private static string FindOnPath(string fileName)
    {
        foreach (string dir in (Environment.GetEnvironmentVariable("PATH") ?? "").Split(';'))
        {
            var folder = dir.Trim().Trim('"');
            if (folder.Length == 0 || folder.IndexOf('"') >= 0 || !Path.IsPathRooted(folder)) continue;
            try
            {
                var file = Path.Combine(folder, fileName);
                if (File.Exists(file)) return file;
            }
            catch (ArgumentException) { }
        }
        return null;
    }

    private static string FindPython()
    {
        // 优先使用目录内自带的嵌入式运行时（runtime\python\python.exe），实现解压即用、无需安装 Python。
        string bundled = Path.Combine(Root, "runtime", "python", "python.exe");
        if (File.Exists(bundled)) return bundled;

        string found = FindOnPath("python.exe");
        // 跳过 Microsoft Store 的占位 python.exe。
        if (found != null && found.IndexOf("WindowsApps", StringComparison.OrdinalIgnoreCase) < 0) return found;

        string[] roots = new string[] {
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Programs", "Python"),
            Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles)
        };
        foreach (string dir in roots)
        {
            try
            {
                if (!Directory.Exists(dir)) continue;
                if (File.Exists(Path.Combine(dir, "python.exe"))) return Path.Combine(dir, "python.exe");
                string[] subdirs = Directory.GetDirectories(dir, "Python3*");
                Array.Sort(subdirs);
                Array.Reverse(subdirs);
                foreach (string sub in subdirs)
                {
                    string candidate = Path.Combine(sub, "python.exe");
                    if (File.Exists(candidate)) return candidate;
                }
            }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
        }
        throw new FileNotFoundException("未检测到 Python，请先安装 Python 3.10 或更高版本，并勾选 \"Add python.exe to PATH\"。");
    }

    private static Process StartServer()
    {
        if (!File.Exists(Script)) throw new FileNotFoundException("找不到 app.py，请确认本程序放在运维台目录内。");
        string python = FindPython();
        var start = new ProcessStartInfo {
            FileName = python,
            WorkingDirectory = Root,
            Arguments = "-X utf8 -u \"" + Script + "\" --port " + PortText
                + " --data-dir " + QuoteArgument(DataRoot)
                + (File.Exists(Config) ? " --config " + QuoteArgument(Config) : ""),
            UseShellExecute = false,
            CreateNoWindow = true,
            WindowStyle = ProcessWindowStyle.Hidden,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8,
            StandardErrorEncoding = Encoding.UTF8
        };
        start.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
        start.EnvironmentVariables["PYTHONUTF8"] = "1";
        start.EnvironmentVariables["PYTHONDONTWRITEBYTECODE"] = "1";
        var process = new Process { StartInfo = start };
        process.OutputDataReceived += delegate(object sender, DataReceivedEventArgs e) {
            if (!string.IsNullOrEmpty(e.Data)) Log("[out] " + e.Data);
        };
        process.ErrorDataReceived += delegate(object sender, DataReceivedEventArgs e) {
            if (!string.IsNullOrEmpty(e.Data)) Log("[err] " + e.Data);
        };
        Log("[start] " + python + " " + start.Arguments);
        process.Start();
        process.BeginOutputReadLine();
        process.BeginErrorReadLine();

        var elapsed = Stopwatch.StartNew();
        do
        {
            Thread.Sleep(150);
            if (Ready()) return process;
            if (process.HasExited) break;
        } while (elapsed.ElapsedMilliseconds < 25000);

        // 只清理本次启动且未就绪的子进程，不影响占用端口的其他程序。
        KillTree(process);
        throw new InvalidOperationException("运维台服务启动失败，请检查 " + PortText + " 端口是否被其他程序占用，或查看 work\\launcher.log。");
    }

    // Windows command-line quoting also handles a data directory ending in a backslash.
    private static string QuoteArgument(string value)
    {
        var result = new StringBuilder("\"");
        int backslashes = 0;
        foreach (char item in value)
        {
            if (item == '\\') { backslashes++; continue; }
            result.Append('\\', item == '"' ? backslashes * 2 + 1 : backslashes);
            result.Append(item);
            backslashes = 0;
        }
        result.Append('\\', backslashes * 2);
        return result.Append('"').ToString();
    }

    private static void EnsureReady()
    {
        if (Ready()) return;
        server = StartServer();
    }

    private static void KillTree(Process process)
    {
        if (process == null) return;
        try
        {
            if (!process.HasExited)
            {
                var killer = Process.Start(new ProcessStartInfo("taskkill", "/PID " + process.Id + " /T /F") {
                    UseShellExecute = false,
                    CreateNoWindow = true,
                    WindowStyle = ProcessWindowStyle.Hidden
                });
                if (killer != null) killer.WaitForExit(4000);
            }
        }
        catch (Exception error) { Log("[warn] taskkill: " + error.Message); }
        try { if (!process.HasExited) process.Kill(); } catch { }
    }

    private static void OpenBrowser()
    {
        try
        {
            Process.Start(new ProcessStartInfo(Address) { UseShellExecute = true });
        }
        catch (Exception error)
        {
            MessageBox.Show("无法自动打开浏览器，请手动访问 " + Address + "\n" + error.Message,
                Title, MessageBoxButtons.OK, MessageBoxIcon.Warning);
        }
    }

    private static void OpenLog()
    {
        try
        {
            if (!File.Exists(LogFile))
                Directory.CreateDirectory(WorkDir);
            if (!File.Exists(LogFile))
                File.WriteAllText(LogFile, "", new UTF8Encoding(false));
            Process.Start(new ProcessStartInfo(LogFile) { UseShellExecute = true });
        }
        catch (Exception error)
        {
            MessageBox.Show("无法打开日志：" + error.Message, Title, MessageBoxButtons.OK, MessageBoxIcon.Warning);
        }
    }

    [STAThread]
    private static int Main(string[] args)
    {
        bool background = Array.IndexOf(args, "--background") >= 0;
        try
        {
            port = ReadPort();
            bool createdNew;
            using (var mutex = new Mutex(true, @"Local\ChatGPTConsole-Launcher-" + PortText, out createdNew))
            {
                if (!createdNew)
                {
                    // 已有启动器在运行，等候相同端口就绪。
                    var wait = Stopwatch.StartNew();
                    do
                    {
                        if (Ready())
                        {
                            if (!background) OpenBrowser();
                            return 0;
                        }
                        Thread.Sleep(150);
                    } while (wait.ElapsedMilliseconds < 8000);
                    throw new InvalidOperationException("运维台服务 " + Address + " 尚未就绪，请稍后重试，或查看 work\\launcher.log。");
                }
                using (var trayIcon = background ? null : Icon.ExtractAssociatedIcon(Application.ExecutablePath))
                {
                    if (!background && trayIcon == null)
                        throw new InvalidOperationException("无法从启动器读取托盘图标。");
                    EnsureReady();
                    if (background) return 0;

                    try { RunTray(trayIcon); }
                    finally { KillTree(server); }
                }
            }
            return 0;
        }
        catch (Exception error)
        {
            Log("[fatal] " + error);
            if (!background)
                MessageBox.Show(error.Message, Title, MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    private static void RunTray(Icon trayIcon)
    {
        // 托盘驻留：关闭托盘图标即停止本次启动的本地服务。
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        using (var menu = new ContextMenuStrip())
        using (var icon = new NotifyIcon())
        using (var timer = new System.Windows.Forms.Timer())
        {
            icon.Icon = trayIcon;
            icon.Text = Title;

            var openItem = new ToolStripMenuItem("打开运维台");
            openItem.Font = new Font(openItem.Font, FontStyle.Bold);
            openItem.Click += delegate { OpenBrowser(); };
            var logItem = new ToolStripMenuItem("查看日志");
            logItem.Click += delegate { OpenLog(); };
            var exitItem = new ToolStripMenuItem("退出运维台（停止服务）");
            exitItem.Click += delegate
            {
                var answer = MessageBox.Show("退出后本地服务将停止，正在运行的任务会被中断。确定退出？",
                    Title, MessageBoxButtons.YesNo, MessageBoxIcon.Question);
                if (answer == DialogResult.Yes) ExitApp(icon);
            };
            menu.Items.Add(openItem);
            menu.Items.Add(logItem);
            menu.Items.Add(new ToolStripSeparator());
            menu.Items.Add(exitItem);
            icon.ContextMenuStrip = menu;
            icon.DoubleClick += delegate { OpenBrowser(); };

            timer.Interval = 1000;
            timer.Tick += delegate
            {
                if (server == null) return;
                bool exited;
                try { exited = server.HasExited; } catch { exited = false; }
                if (!exited) return;
                timer.Stop();
                Log("[exit] 服务进程已退出，代码 " + server.ExitCode);
                icon.ShowBalloonTip(3000, Title, "本地服务已退出。", ToolTipIcon.Warning);
                ExitApp(icon);
            };
            timer.Start();
            icon.Visible = true;
            icon.ShowBalloonTip(1500, Title, "运维台已在后台运行，右键托盘图标可退出。", ToolTipIcon.Info);
            OpenBrowser();
            Application.Run();
        }
    }

    private static void ExitApp(NotifyIcon icon)
    {
        icon.Visible = false;
        KillTree(server);
        Application.ExitThread();
    }
}
