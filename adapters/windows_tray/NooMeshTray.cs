using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Media.Effects;
using Shapes = System.Windows.Shapes;
using System.Windows.Threading;
using Microsoft.Win32;
using Drawing = System.Drawing;
using WinForms = System.Windows.Forms;

namespace NooMeshTray
{
    internal static class NativeWin32
    {
        [DllImport("dwmapi.dll", PreserveSig = true)]
        public static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int attrValue, int attrSize);

        [DllImport("user32.dll", CharSet = CharSet.Auto)]
        public static extern bool DestroyIcon(IntPtr handle);

        public const int DWMWA_NCRENDERING_POLICY = 2;
        public const int DWMNCRP_DISABLED = 1;
        public const int DWMWA_USE_IMMERSIVE_DARK_MODE = 20;
        public const int DWMWA_WINDOW_CORNER_PREFERENCE = 33;
        public const int DWMWCP_DONOTROUND = 1;
        public const int DWMWA_BORDER_COLOR = 34;
        public const int DWMWA_COLOR_NONE = unchecked((int)0xFFFFFFFE);

        public static bool IsWindowsDarkTheme()
        {
            try
            {
                using (RegistryKey key = Registry.CurrentUser.OpenSubKey(@"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"))
                {
                    if (key != null)
                    {
                        object val = key.GetValue("AppsUseLightTheme");
                        if (val is int)
                        {
                            return ((int)val) == 0;
                        }
                    }
                }
            }
            catch
            {
            }
            return false;
        }

        public static bool IsTaskbarLightTheme()
        {
            try
            {
                using (RegistryKey key = Registry.CurrentUser.OpenSubKey(@"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"))
                {
                    if (key != null)
                    {
                        object val = key.GetValue("SystemUsesLightTheme");
                        if (val is int)
                        {
                            return ((int)val) == 1;
                        }
                    }
                }
            }
            catch
            {
            }
            return false;
        }

        public static void ApplyWindowChrome(Window window, bool darkMode)
        {
            try
            {
                IntPtr hwnd = new WindowInteropHelper(window).Handle;
                if (hwnd == IntPtr.Zero) return;
                // Disable DWM non-client border/rounding on this layered transparent WPF window
                // so Windows 11 does not draw a grey outer frame around the drop-shadow margin.
                int ncrp = DWMNCRP_DISABLED;
                DwmSetWindowAttribute(hwnd, DWMWA_NCRENDERING_POLICY, ref ncrp, sizeof(int));
                int corner = DWMWCP_DONOTROUND;
                DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ref corner, sizeof(int));
                int borderNone = DWMWA_COLOR_NONE;
                DwmSetWindowAttribute(hwnd, DWMWA_BORDER_COLOR, ref borderNone, sizeof(int));
                int dark = darkMode ? 1 : 0;
                DwmSetWindowAttribute(hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, ref dark, sizeof(int));
            }
            catch
            {
            }
        }
    }

    internal static class JsonHelpers
    {
        public static Dictionary<string, object> ParseDict(string json)
        {
            if (string.IsNullOrWhiteSpace(json)) return null;
            try
            {
                JavaScriptSerializer ser = new JavaScriptSerializer();
                ser.MaxJsonLength = 16 * 1024 * 1024;
                return ser.DeserializeObject(json) as Dictionary<string, object>;
            }
            catch
            {
                return null;
            }
        }

        public static string Str(Dictionary<string, object> d, string key, string fallback)
        {
            if (d == null || !d.ContainsKey(key) || d[key] == null) return fallback;
            return Convert.ToString(d[key]);
        }

        public static bool Bool(Dictionary<string, object> d, string key, bool fallback)
        {
            if (d == null || !d.ContainsKey(key) || d[key] == null) return fallback;
            try { return Convert.ToBoolean(d[key]); }
            catch { return fallback; }
        }

        public static int Int(Dictionary<string, object> d, string key, int fallback)
        {
            if (d == null || !d.ContainsKey(key) || d[key] == null) return fallback;
            try { return Convert.ToInt32(d[key]); }
            catch { return fallback; }
        }

        public static long Long(Dictionary<string, object> d, string key, long fallback)
        {
            if (d == null || !d.ContainsKey(key) || d[key] == null) return fallback;
            try { return Convert.ToInt64(d[key]); }
            catch { return fallback; }
        }

        public static double Double(Dictionary<string, object> d, string key, double fallback)
        {
            if (d == null || !d.ContainsKey(key) || d[key] == null) return fallback;
            try { return Convert.ToDouble(d[key]); }
            catch { return fallback; }
        }

        public static Dictionary<string, object> Dict(Dictionary<string, object> d, string key)
        {
            if (d == null || !d.ContainsKey(key)) return null;
            return d[key] as Dictionary<string, object>;
        }

        public static List<Dictionary<string, object>> DictList(Dictionary<string, object> d, string key)
        {
            List<Dictionary<string, object>> list = new List<Dictionary<string, object>>();
            if (d == null || !d.ContainsKey(key) || d[key] == null) return list;
            object raw = d[key];
            object[] arr = raw as object[];
            if (arr != null)
            {
                foreach (object item in arr)
                {
                    Dictionary<string, object> sub = item as Dictionary<string, object>;
                    if (sub != null) list.Add(sub);
                }
                return list;
            }
            ArrayList al = raw as ArrayList;
            if (al != null)
            {
                foreach (object item in al)
                {
                    Dictionary<string, object> sub = item as Dictionary<string, object>;
                    if (sub != null) list.Add(sub);
                }
            }
            return list;
        }

        public static List<string> StrList(Dictionary<string, object> d, string key)
        {
            List<string> list = new List<string>();
            if (d == null || !d.ContainsKey(key) || d[key] == null) return list;
            object raw = d[key];
            object[] arr = raw as object[];
            if (arr != null)
            {
                foreach (object item in arr)
                {
                    if (item != null) list.Add(Convert.ToString(item));
                }
                return list;
            }
            ArrayList al = raw as ArrayList;
            if (al != null)
            {
                foreach (object item in al)
                {
                    if (item != null) list.Add(Convert.ToString(item));
                }
            }
            return list;
        }
    }

    internal sealed class KindDetailRow
    {
        public string Title;
        public string Body;
        public KindDetailRow(string title, string body)
        {
            Title = title;
            Body = body;
        }
    }

    internal sealed class KnowledgeKindInfo
    {
        public string Id;
        public string Glyph;
        public string Label;
        public string Subtitle;
        public string Summary;
        public string PriorityNote;
        public List<KindDetailRow> Details;

        public static readonly string[] OrderedKinds = new string[] { "memo", "claim", "solution", "candidate", "legacy" };

        public static string Normalize(string raw)
        {
            if (raw == "memo" || raw == "solution" || raw == "candidate" || raw == "legacy")
            {
                return raw;
            }
            return "claim";
        }

        public static KnowledgeKindInfo From(string raw)
        {
            string k = Normalize(raw);
            if (k == "memo")
            {
                return new KnowledgeKindInfo
                {
                    Id = "memo",
                    Glyph = "\uD83D\uDCD6",
                    Label = "经验",
                    Subtitle = "Rule / Trap Memo · llr.memo.v1",
                    Summary = "记录架构边界、踩坑原因与可操作结论的规则备忘录，召回后作为护栏注入给 Agent 阅读遵循。",
                    PriorityNote = "已验证知识 · 与实证同级召回",
                    Details = new List<KindDetailRow>
                    {
                        new KindDetailRow("核心结构", "When（触发场景）+ Rule（应遵循规则）+ Trap（常见误区）。"),
                        new KindDetailRow("验证方式", "绑定源码路径、SHA-256 指纹与关键符号；源码变动时自动提醒漂移或熔断。"),
                        new KindDetailRow("适用场景", "初始化顺序、隐含约束、避坑教训等需要模型理解并遵守的工程经验。")
                    }
                };
            }
            if (k == "solution")
            {
                return new KnowledgeKindInfo
                {
                    Id = "solution",
                    Glyph = "\u2699",
                    Label = "机器任务",
                    Subtitle = "零模型 P/R/Q 契约 · llr.solution.v1",
                    Summary = "将可重复的确定性检查或受控流程编译成机器直接执行的程序化契约，命中后本地运行，无需调用大模型。",
                    PriorityNote = "已验证知识 · 召回优先级最高",
                    Details = new List<KindDetailRow>
                    {
                        new KindDetailRow("核心结构", "P 前置条件（文件指纹 / 枚举参数）→ R 有界步骤 → Q 后置校验与边界。"),
                        new KindDetailRow("验证方式", "仅允许白名单只读检查或已授权校验器执行，禁止任意脚本与越界操作。"),
                        new KindDetailRow("适用场景", "配置基线核对、高频重复诊断等可完全程序化的确定性任务（0 模型调用）。")
                    }
                };
            }
            if (k == "candidate")
            {
                return new KnowledgeKindInfo
                {
                    Id = "candidate",
                    Glyph = "?",
                    Label = "待验证",
                    Subtitle = "Unverified Candidate",
                    Summary = "从会话排查或检索回执中捕获的候选线索，尚未完成源码符号锚点或确定性断言验证。",
                    PriorityNote = "未验证线索 · 仅供对照参考",
                    Details = new List<KindDetailRow>
                    {
                        new KindDetailRow("当前状态", "仅作只读线索展示，不会自动晋升为正式经验，也不计入 Token 节省账本。"),
                        new KindDetailRow("如何转正", "补齐源码锚点或通过本地校验器验证后，发布为「经验」或「实证」。")
                    }
                };
            }
            if (k == "legacy")
            {
                return new KnowledgeKindInfo
                {
                    Id = "legacy",
                    Glyph = "\u21BA",
                    Label = "历史经验",
                    Subtitle = "Unverified Legacy Intake",
                    Summary = "从外部历史知识图谱导入的存档记录，仅保留历史来源说明，导入行为本身不授予验证背书。",
                    PriorityNote = "未验证存档 · 复用前需核实",
                    Details = new List<KindDetailRow>
                    {
                        new KindDetailRow("当前状态", "召回优先级低于已验证条目，不计入 Token 节省统计。"),
                        new KindDetailRow("使用提醒", "复用前请对照当前分支源码重新核实，或沉淀为新的「经验 / 实证」。")
                    }
                };
            }
            return new KnowledgeKindInfo
            {
                Id = "claim",
                Glyph = "\u2713",
                Label = "实证",
                Subtitle = "Evidence-Backed Claim",
                Summary = "在明确条件范围内，针对不可变证据通过本地确定性断言（如 JSON / UI 校验）验证通过的客观事实基线。",
                PriorityNote = "已验证知识 · 客观事实基线",
                Details = new List<KindDetailRow>
                {
                    new KindDetailRow("核心结构", "源码锚点 + 严格适用条件（Conditions）+ 不可变证据与断言结果。"),
                    new KindDetailRow("验证方式", "必须由注册的确定性谓词机械校验通过才能发布，不能仅靠纯文字总结。"),
                    new KindDetailRow("适用场景", "配置文件基线、接口事实、已验证环境状态，避免后续会话重复翻查源码。")
                }
            };
        }
    }

    internal sealed class RuntimeCLI
    {
        public string HomePath;
        public string PythonPath;
        public string LlrScript;
        public int WaitPid;

        public static RuntimeCLI Parse(string[] args)
        {
            string defaultHome = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),
                ".local-learning-runtime");
            RuntimeCLI cli = new RuntimeCLI
            {
                HomePath = defaultHome,
                PythonPath = "python",
                LlrScript = "",
                WaitPid = 0
            };
            for (int i = 0; i < args.Length; i++)
            {
                if (args[i] == "--home" && i + 1 < args.Length)
                {
                    cli.HomePath = args[++i];
                }
                else if (args[i] == "--python" && i + 1 < args.Length)
                {
                    cli.PythonPath = args[++i];
                }
                else if (args[i] == "--llr" && i + 1 < args.Length)
                {
                    cli.LlrScript = args[++i];
                }
                else if (args[i] == "--wait-pid" && i + 1 < args.Length)
                {
                    int parsed;
                    if (int.TryParse(args[++i], out parsed)) cli.WaitPid = parsed;
                }
            }
            return cli;
        }

        private static string QuoteArg(string arg)
        {
            if (string.IsNullOrEmpty(arg)) return "\"\"";
            if (arg.IndexOfAny(new char[] { ' ', '\t', '\n', '\v', '"' }) < 0) return arg;
            StringBuilder sb = new StringBuilder();
            sb.Append('"');
            int backslashes = 0;
            for (int i = 0; i < arg.Length; i++)
            {
                char c = arg[i];
                if (c == '\\')
                {
                    backslashes++;
                }
                else if (c == '"')
                {
                    sb.Append('\\', backslashes * 2 + 1);
                    sb.Append('"');
                    backslashes = 0;
                }
                else
                {
                    if (backslashes > 0)
                    {
                        sb.Append('\\', backslashes);
                        backslashes = 0;
                    }
                    sb.Append(c);
                }
            }
            if (backslashes > 0) sb.Append('\\', backslashes * 2);
            sb.Append('"');
            return sb.ToString();
        }

        public static string JoinArgs(IEnumerable<string> args)
        {
            List<string> quoted = new List<string>();
            foreach (string a in args) quoted.Add(QuoteArg(a));
            return string.Join(" ", quoted.ToArray());
        }

        public Dictionary<string, object> ExecuteJson(params string[] subargs)
        {
            return ExecuteWithInput(null, subargs);
        }

        public Dictionary<string, object> ExecuteWithInput(string input, params string[] subargs)
        {
            if (string.IsNullOrEmpty(LlrScript)) return null;
            List<string> fullArgs = new List<string>();
            fullArgs.Add(LlrScript);
            fullArgs.Add("--home");
            fullArgs.Add(HomePath);
            fullArgs.AddRange(subargs);

            ProcessStartInfo psi = new ProcessStartInfo
            {
                FileName = PythonPath,
                Arguments = JoinArgs(fullArgs),
                UseShellExecute = false,
                RedirectStandardOutput = true,
                RedirectStandardInput = input != null,
                RedirectStandardError = true,
                CreateNoWindow = true,
                StandardOutputEncoding = Encoding.UTF8,
                StandardErrorEncoding = Encoding.UTF8
            };
            psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
            psi.EnvironmentVariables["PYTHONUTF8"] = "1";
            try
            {
                using (Process proc = Process.Start(psi))
                {
                    if (proc == null) return null;
                    if (input != null)
                    {
                        byte[] bytes = Encoding.UTF8.GetBytes(input);
                        using (Stream stream = proc.StandardInput.BaseStream) stream.Write(bytes, 0, bytes.Length);
                    }
                    string stdout = proc.StandardOutput.ReadToEnd();
                    proc.StandardError.ReadToEnd();
                    if (!proc.WaitForExit(180000))
                    {
                        try { proc.Kill(); } catch { }
                        return null;
                    }
                    if (proc.ExitCode != 0) return null;
                    return JsonHelpers.ParseDict(stdout);
                }
            }
            catch
            {
                return null;
            }
        }
    }

    internal sealed class ThemePalette
    {
        public bool Dark;
        public Brush PanelBackground;
        public Brush PanelBorder;
        public Brush CardBackground;
        public Brush CardHoverBackground;
        public Brush CardBorder;
        public Brush RecessedBackground;
        public Brush PillBackground;
        public Brush PillHoverBackground;
        public Brush PillBorder;
        public Brush PrimaryText;
        public Brush SecondaryText;
        public Brush TertiaryText;
        public Brush AccentBrush;
        public Brush DangerBrush;
        public Brush OnlineDot;
        public Brush StandbyDot;
        public Brush GoldBrush;
        public Brush ScrimBrush;
        public Brush ModalBackground;

        public static ThemePalette Create(bool dark)
        {
            ThemePalette p = new ThemePalette();
            p.Dark = dark;
            if (dark)
            {
                p.PanelBackground = new SolidColorBrush(Color.FromArgb(242, 26, 28, 34));
                p.PanelBorder = new SolidColorBrush(Color.FromArgb(72, 255, 255, 255));
                p.CardBackground = new SolidColorBrush(Color.FromArgb(225, 38, 41, 49));
                p.CardHoverBackground = new SolidColorBrush(Color.FromArgb(242, 49, 53, 64));
                p.CardBorder = new SolidColorBrush(Color.FromArgb(46, 255, 255, 255));
                p.RecessedBackground = new SolidColorBrush(Color.FromArgb(170, 18, 20, 25));
                p.PillBackground = new SolidColorBrush(Color.FromArgb(200, 48, 52, 62));
                p.PillHoverBackground = new SolidColorBrush(Color.FromArgb(235, 66, 72, 86));
                p.PillBorder = new SolidColorBrush(Color.FromArgb(58, 255, 255, 255));
                p.PrimaryText = new SolidColorBrush(Color.FromRgb(243, 245, 249));
                p.SecondaryText = new SolidColorBrush(Color.FromRgb(181, 188, 201));
                p.TertiaryText = new SolidColorBrush(Color.FromRgb(132, 140, 155));
                p.AccentBrush = new SolidColorBrush(Color.FromRgb(96, 165, 250));
                p.DangerBrush = new SolidColorBrush(Color.FromRgb(248, 113, 113));
                p.OnlineDot = new SolidColorBrush(Color.FromRgb(52, 211, 153));
                p.StandbyDot = new SolidColorBrush(Color.FromRgb(148, 163, 184));
                p.GoldBrush = new SolidColorBrush(Color.FromRgb(245, 184, 41));
                p.ScrimBrush = new SolidColorBrush(Color.FromArgb(135, 0, 0, 0));
                p.ModalBackground = new SolidColorBrush(Color.FromArgb(250, 34, 37, 45));
            }
            else
            {
                p.PanelBackground = new SolidColorBrush(Color.FromArgb(244, 243, 246, 251));
                p.PanelBorder = new SolidColorBrush(Color.FromArgb(44, 15, 23, 42));
                p.CardBackground = new SolidColorBrush(Color.FromArgb(235, 255, 255, 255));
                p.CardHoverBackground = new SolidColorBrush(Color.FromArgb(255, 248, 250, 255));
                p.CardBorder = new SolidColorBrush(Color.FromArgb(40, 15, 23, 42));
                p.RecessedBackground = new SolidColorBrush(Color.FromArgb(220, 231, 236, 245));
                p.PillBackground = new SolidColorBrush(Color.FromArgb(230, 255, 255, 255));
                p.PillHoverBackground = new SolidColorBrush(Color.FromArgb(255, 236, 242, 252));
                p.PillBorder = new SolidColorBrush(Color.FromArgb(46, 15, 23, 42));
                p.PrimaryText = new SolidColorBrush(Color.FromRgb(22, 27, 36));
                p.SecondaryText = new SolidColorBrush(Color.FromRgb(82, 92, 110));
                p.TertiaryText = new SolidColorBrush(Color.FromRgb(126, 136, 154));
                p.AccentBrush = new SolidColorBrush(Color.FromRgb(37, 99, 235));
                p.DangerBrush = new SolidColorBrush(Color.FromRgb(220, 38, 38));
                p.OnlineDot = new SolidColorBrush(Color.FromRgb(22, 163, 74));
                p.StandbyDot = new SolidColorBrush(Color.FromRgb(148, 163, 184));
                p.GoldBrush = new SolidColorBrush(Color.FromRgb(217, 146, 12));
                p.ScrimBrush = new SolidColorBrush(Color.FromArgb(72, 15, 23, 42));
                p.ModalBackground = new SolidColorBrush(Color.FromArgb(252, 252, 253, 255));
            }
            return p;
        }
    }

    internal static class TrayIconFactory
    {
        private static void AddRoundedRect(Drawing.Drawing2D.GraphicsPath path, float x, float y, float w, float h, float rx, float ry)
        {
            float dX = Math.Min(rx * 2f, w);
            float dY = Math.Min(ry * 2f, h);
            if (dX <= 0.01f || dY <= 0.01f)
            {
                path.AddRectangle(new Drawing.RectangleF(x, y, w, h));
                return;
            }
            path.StartFigure();
            path.AddArc(x, y, dX, dY, 180f, 90f);
            path.AddArc(x + w - dX, y, dX, dY, 270f, 90f);
            path.AddArc(x + w - dX, y + h - dY, dX, dY, 0f, 90f);
            path.AddArc(x, y + h - dY, dX, dY, 90f, 90f);
            path.CloseFigure();
        }

        private static void AddQuadCurve(Drawing.Drawing2D.GraphicsPath path, Drawing.PointF p0, Drawing.PointF q, Drawing.PointF p1)
        {
            Drawing.PointF c1 = new Drawing.PointF(p0.X + (2f / 3f) * (q.X - p0.X), p0.Y + (2f / 3f) * (q.Y - p0.Y));
            Drawing.PointF c2 = new Drawing.PointF(p1.X + (2f / 3f) * (q.X - p1.X), p1.Y + (2f / 3f) * (q.Y - p1.Y));
            path.AddBezier(p0, c1, c2, p1);
        }

        public static Drawing.Icon CreateNooMeshIcon(bool lightTaskbar)
        {
            // Render at 64x64 with exact macOS NooMeshEmblemPaths geometry for crisp HiDPI tray display.
            const int canvasSize = 64;
            Drawing.Bitmap bmp = new Drawing.Bitmap(canvasSize, canvasSize, Drawing.Imaging.PixelFormat.Format32bppArgb);
            using (Drawing.Graphics g = Drawing.Graphics.FromImage(bmp))
            {
                g.SmoothingMode = Drawing.Drawing2D.SmoothingMode.HighQuality;
                g.PixelOffsetMode = Drawing.Drawing2D.PixelOffsetMode.HighQuality;
                g.Clear(Drawing.Color.Transparent);

                // Match macOS 1.12:1 emblem aspect ratio centered inside the square icon with tiny padding.
                float w = canvasSize - 2f;
                float h = w / 1.12f;
                float ox = (canvasSize - w) * 0.5f;
                float oy = (canvasSize - h) * 0.5f;
                float cx = ox + w * 0.5f;
                float cy = oy + h * 0.54f;

                Drawing.Color fg = lightTaskbar
                    ? Drawing.Color.FromArgb(24, 28, 36)
                    : Drawing.Color.FromArgb(244, 247, 252);

                using (Drawing.SolidBrush brush = new Drawing.SolidBrush(fg))
                using (Drawing.SolidBrush clearBrush = new Drawing.SolidBrush(Drawing.Color.Transparent))
                using (Drawing.Drawing2D.GraphicsPath solid = new Drawing.Drawing2D.GraphicsPath(Drawing.Drawing2D.FillMode.Winding))
                using (Drawing.Drawing2D.GraphicsPath tome = new Drawing.Drawing2D.GraphicsPath(Drawing.Drawing2D.FillMode.Alternate))
                using (Drawing.Drawing2D.GraphicsPath halo = new Drawing.Drawing2D.GraphicsPath())
                using (Drawing.Drawing2D.GraphicsPath star = new Drawing.Drawing2D.GraphicsPath())
                {
                    // 1. Top Emperor's Golden Throne 3-Spire Crown
                    float crownOriginY = cy - h * 0.03f;
                    double[] rayDegs = new double[] { -90.0, -54.0, -126.0 };
                    float[] rayR1 = new float[] { h * 0.16f, h * 0.18f, h * 0.18f };
                    float[] rayR2 = new float[] { h * 0.47f, h * 0.38f, h * 0.38f };
                    float[] rayBw = new float[] { w * 0.084f, w * 0.060f, w * 0.060f };
                    for (int i = 0; i < rayDegs.Length; i++)
                    {
                        double rad = rayDegs[i] * Math.PI / 180.0;
                        double perp = rad + Math.PI / 2.0;
                        float bx = cx + (float)Math.Cos(rad) * rayR1[i];
                        float by = crownOriginY + (float)Math.Sin(rad) * rayR1[i];
                        float tx = cx + (float)Math.Cos(rad) * rayR2[i];
                        float ty = crownOriginY + (float)Math.Sin(rad) * rayR2[i];
                        float dx = (float)Math.Cos(perp) * rayBw[i] * 0.5f;
                        float dy = (float)Math.Sin(perp) * rayBw[i] * 0.5f;
                        solid.AddPolygon(new Drawing.PointF[]
                        {
                            new Drawing.PointF(bx + dx, by + dy),
                            new Drawing.PointF(tx, ty),
                            new Drawing.PointF(bx - dx, by - dy)
                        });
                    }

                    // 2. Right Side — Machine-Executable Contract Half-Cog
                    float rcx = cx + w * 0.03f;
                    float rcy = cy + h * 0.06f;
                    float cogOuter = Math.Min(w, h) * 0.43f;
                    float cogRoot = cogOuter * 0.74f;
                    float cogInner = cogOuter * 0.46f;
                    List<Drawing.PointF> cogPts = new List<Drawing.PointF>();
                    cogPts.Add(new Drawing.PointF(rcx + w * 0.07f, rcy - cogRoot * 0.94f));
                    double[] toothDegs = new double[] { -56.0, -18.0, 20.0, 58.0 };
                    for (int i = 0; i < toothDegs.Length; i++)
                    {
                        double deg = toothDegs[i];
                        double a1 = (deg - 11.5) * Math.PI / 180.0;
                        double a2 = (deg - 8.5) * Math.PI / 180.0;
                        double a3 = (deg + 8.5) * Math.PI / 180.0;
                        double a4 = (deg + 11.5) * Math.PI / 180.0;
                        cogPts.Add(new Drawing.PointF(rcx + (float)Math.Cos(a1) * cogRoot, rcy + (float)Math.Sin(a1) * cogRoot));
                        cogPts.Add(new Drawing.PointF(rcx + (float)Math.Cos(a2) * cogOuter, rcy + (float)Math.Sin(a2) * cogOuter));
                        cogPts.Add(new Drawing.PointF(rcx + (float)Math.Cos(a3) * cogOuter, rcy + (float)Math.Sin(a3) * cogOuter));
                        cogPts.Add(new Drawing.PointF(rcx + (float)Math.Cos(a4) * cogRoot, rcy + (float)Math.Sin(a4) * cogRoot));
                    }
                    cogPts.Add(new Drawing.PointF(rcx + w * 0.07f, rcy + cogRoot * 0.94f));
                    cogPts.Add(new Drawing.PointF(rcx + w * 0.07f, rcy + cogInner * 0.92f));
                    for (double deg = 72.0; deg >= -72.0; deg -= 9.0)
                    {
                        double rad = deg * Math.PI / 180.0;
                        cogPts.Add(new Drawing.PointF(rcx + (float)Math.Cos(rad) * cogInner, rcy + (float)Math.Sin(rad) * cogInner));
                    }
                    solid.AddPolygon(cogPts.ToArray());

                    // 3. Central Spine — Golden Throne Pillar & Pedestal
                    float spineW = Math.Max(1.5f, w * 0.085f);
                    AddRoundedRect(solid, cx - spineW * 0.5f, cy - h * 0.16f, spineW, h * 0.52f, spineW * 0.4f, spineW * 0.4f);
                    solid.AddPolygon(new Drawing.PointF[]
                    {
                        new Drawing.PointF(cx - w * 0.13f, cy + h * 0.38f),
                        new Drawing.PointF(cx + w * 0.13f, cy + h * 0.38f),
                        new Drawing.PointF(cx + w * 0.07f, cy + h * 0.31f),
                        new Drawing.PointF(cx - w * 0.07f, cy + h * 0.31f)
                    });

                    // 4. Left Side — Open Illuminated Doctrine Tome Page with 2 Negative-Space Lines
                    Drawing.PointF tp0 = new Drawing.PointF(cx - w * 0.11f, cy - h * 0.14f);
                    Drawing.PointF tq1 = new Drawing.PointF(cx - w * 0.28f, cy - h * 0.18f);
                    Drawing.PointF tp1 = new Drawing.PointF(cx - w * 0.46f, cy - h * 0.10f);
                    Drawing.PointF tp2 = new Drawing.PointF(cx - w * 0.42f, cy + h * 0.25f);
                    Drawing.PointF tq2 = new Drawing.PointF(cx - w * 0.26f, cy + h * 0.22f);
                    Drawing.PointF tp3 = new Drawing.PointF(cx - w * 0.11f, cy + h * 0.27f);
                    tome.StartFigure();
                    AddQuadCurve(tome, tp0, tq1, tp1);
                    tome.AddLine(tp1, tp2);
                    AddQuadCurve(tome, tp2, tq2, tp3);
                    tome.CloseFigure();

                    float lineH = Math.Max(1.0f, h * 0.054f);
                    float[] lineYs = new float[] { cy - h * 0.01f, cy + h * 0.10f };
                    for (int i = 0; i < lineYs.Length; i++)
                    {
                        AddRoundedRect(tome, cx - w * 0.37f, lineYs[i] - lineH * 0.5f, w * 0.20f, lineH, lineH * 0.5f, lineH * 0.5f);
                    }

                    // 5. Central Halo Cutout & Unified Session Astral Spark
                    float coreX = cx;
                    float coreY = cy + h * 0.06f;
                    float haloR = Math.Min(w, h) * 0.165f;
                    halo.AddEllipse(coreX - haloR, coreY - haloR, haloR * 2f, haloR * 2f);

                    float d = haloR * 0.82f;
                    float k = d * 0.28f;
                    Drawing.PointF sTop = new Drawing.PointF(coreX, coreY - d);
                    Drawing.PointF sRight = new Drawing.PointF(coreX + d, coreY);
                    Drawing.PointF sBottom = new Drawing.PointF(coreX, coreY + d);
                    Drawing.PointF sLeft = new Drawing.PointF(coreX - d, coreY);
                    star.StartFigure();
                    AddQuadCurve(star, sTop, new Drawing.PointF(coreX + k, coreY - k), sRight);
                    AddQuadCurve(star, sRight, new Drawing.PointF(coreX + k, coreY + k), sBottom);
                    AddQuadCurve(star, sBottom, new Drawing.PointF(coreX - k, coreY + k), sLeft);
                    AddQuadCurve(star, sLeft, new Drawing.PointF(coreX - k, coreY - k), sTop);
                    star.CloseFigure();

                    g.CompositingMode = Drawing.Drawing2D.CompositingMode.SourceOver;
                    g.FillPath(brush, solid);
                    g.FillPath(brush, tome);

                    g.CompositingMode = Drawing.Drawing2D.CompositingMode.SourceCopy;
                    g.FillPath(clearBrush, halo);

                    g.CompositingMode = Drawing.Drawing2D.CompositingMode.SourceOver;
                    g.FillPath(brush, star);
                }
            }
            IntPtr hIcon = bmp.GetHicon();
            try
            {
                Drawing.Icon icon = (Drawing.Icon)Drawing.Icon.FromHandle(hIcon).Clone();
                return icon;
            }
            finally
            {
                NativeWin32.DestroyIcon(hIcon);
                bmp.Dispose();
            }
        }

        public static UIElement CreateWpfEmblemBadge(double size, Brush fg, Brush circleBg, Brush circleBorder)
        {
            double w = size * 1.12;
            double h = size;
            double cx = w * 0.5;
            double cy = h * 0.54;

            PathGeometry solidGeo = new PathGeometry { FillRule = FillRule.Nonzero };

            // 1. Crown
            double crownOriginY = cy - h * 0.03;
            double[] rayDegs = new double[] { -90.0, -54.0, -126.0 };
            double[] rayR1 = new double[] { h * 0.16, h * 0.18, h * 0.18 };
            double[] rayR2 = new double[] { h * 0.47, h * 0.38, h * 0.38 };
            double[] rayBw = new double[] { w * 0.084, w * 0.060, w * 0.060 };
            for (int i = 0; i < rayDegs.Length; i++)
            {
                double rad = rayDegs[i] * Math.PI / 180.0;
                double perp = rad + Math.PI / 2.0;
                double bx = cx + Math.Cos(rad) * rayR1[i];
                double by = crownOriginY + Math.Sin(rad) * rayR1[i];
                double tx = cx + Math.Cos(rad) * rayR2[i];
                double ty = crownOriginY + Math.Sin(rad) * rayR2[i];
                double dx = Math.Cos(perp) * rayBw[i] * 0.5;
                double dy = Math.Sin(perp) * rayBw[i] * 0.5;
                PathFigure pf = new PathFigure { StartPoint = new Point(bx + dx, by + dy), IsClosed = true };
                pf.Segments.Add(new LineSegment(new Point(tx, ty), true));
                pf.Segments.Add(new LineSegment(new Point(bx - dx, by - dy), true));
                solidGeo.Figures.Add(pf);
            }

            // 2. Contract Half-Cog
            double rcx = cx + w * 0.03;
            double rcy = cy + h * 0.06;
            double cogOuter = Math.Min(w, h) * 0.43;
            double cogRoot = cogOuter * 0.74;
            double cogInner = cogOuter * 0.46;
            PathFigure cogFig = new PathFigure { StartPoint = new Point(rcx + w * 0.07, rcy - cogRoot * 0.94), IsClosed = true };
            double[] toothDegs = new double[] { -56.0, -18.0, 20.0, 58.0 };
            for (int i = 0; i < toothDegs.Length; i++)
            {
                double deg = toothDegs[i];
                double a1 = (deg - 11.5) * Math.PI / 180.0;
                double a2 = (deg - 8.5) * Math.PI / 180.0;
                double a3 = (deg + 8.5) * Math.PI / 180.0;
                double a4 = (deg + 11.5) * Math.PI / 180.0;
                cogFig.Segments.Add(new LineSegment(new Point(rcx + Math.Cos(a1) * cogRoot, rcy + Math.Sin(a1) * cogRoot), true));
                cogFig.Segments.Add(new LineSegment(new Point(rcx + Math.Cos(a2) * cogOuter, rcy + Math.Sin(a2) * cogOuter), true));
                cogFig.Segments.Add(new LineSegment(new Point(rcx + Math.Cos(a3) * cogOuter, rcy + Math.Sin(a3) * cogOuter), true));
                cogFig.Segments.Add(new LineSegment(new Point(rcx + Math.Cos(a4) * cogRoot, rcy + Math.Sin(a4) * cogRoot), true));
            }
            cogFig.Segments.Add(new LineSegment(new Point(rcx + w * 0.07, rcy + cogRoot * 0.94), true));
            cogFig.Segments.Add(new LineSegment(new Point(rcx + w * 0.07, rcy + cogInner * 0.92), true));
            for (double deg = 72.0; deg >= -72.0; deg -= 9.0)
            {
                double rad = deg * Math.PI / 180.0;
                cogFig.Segments.Add(new LineSegment(new Point(rcx + Math.Cos(rad) * cogInner, rcy + Math.Sin(rad) * cogInner), true));
            }
            solidGeo.Figures.Add(cogFig);

            // 3. Central Spine & Pedestal
            double spineW = Math.Max(1.5, w * 0.085);
            GeometryGroup baseGroup = new GeometryGroup { FillRule = FillRule.Nonzero };
            baseGroup.Children.Add(solidGeo);
            baseGroup.Children.Add(new RectangleGeometry(new Rect(cx - spineW * 0.5, cy - h * 0.16, spineW, h * 0.52), spineW * 0.4, spineW * 0.4));
            PathGeometry pedGeo = new PathGeometry();
            PathFigure pedFig = new PathFigure { StartPoint = new Point(cx - w * 0.13, cy + h * 0.38), IsClosed = true };
            pedFig.Segments.Add(new LineSegment(new Point(cx + w * 0.13, cy + h * 0.38), true));
            pedFig.Segments.Add(new LineSegment(new Point(cx + w * 0.07, cy + h * 0.31), true));
            pedFig.Segments.Add(new LineSegment(new Point(cx - w * 0.07, cy + h * 0.31), true));
            pedGeo.Figures.Add(pedFig);
            baseGroup.Children.Add(pedGeo);

            // 4. Tome Page with 2 Negative-Space Lines
            PathGeometry tomePage = new PathGeometry();
            PathFigure tomeFig = new PathFigure { StartPoint = new Point(cx - w * 0.11, cy - h * 0.14), IsClosed = true };
            tomeFig.Segments.Add(new QuadraticBezierSegment(new Point(cx - w * 0.28, cy - h * 0.18), new Point(cx - w * 0.46, cy - h * 0.10), true));
            tomeFig.Segments.Add(new LineSegment(new Point(cx - w * 0.42, cy + h * 0.25), true));
            tomeFig.Segments.Add(new QuadraticBezierSegment(new Point(cx - w * 0.26, cy + h * 0.22), new Point(cx - w * 0.11, cy + h * 0.27), true));
            tomePage.Figures.Add(tomeFig);
            double lineH = Math.Max(1.0, h * 0.054);
            GeometryGroup tomeLines = new GeometryGroup();
            tomeLines.Children.Add(new RectangleGeometry(new Rect(cx - w * 0.37, (cy - h * 0.01) - lineH * 0.5, w * 0.20, lineH), lineH * 0.5, lineH * 0.5));
            tomeLines.Children.Add(new RectangleGeometry(new Rect(cx - w * 0.37, (cy + h * 0.10) - lineH * 0.5, w * 0.20, lineH), lineH * 0.5, lineH * 0.5));
            CombinedGeometry tomeCut = new CombinedGeometry(GeometryCombineMode.Exclude, tomePage, tomeLines);

            CombinedGeometry bodyUnion = new CombinedGeometry(GeometryCombineMode.Union, baseGroup, tomeCut);

            // 5. Central Halo Cutout & Astral Spark
            double coreX = cx;
            double coreY = cy + h * 0.06;
            double haloR = Math.Min(w, h) * 0.165;
            EllipseGeometry haloGeo = new EllipseGeometry(new Point(coreX, coreY), haloR, haloR);
            CombinedGeometry withHalo = new CombinedGeometry(GeometryCombineMode.Exclude, bodyUnion, haloGeo);

            double d = haloR * 0.82;
            double k = d * 0.28;
            PathGeometry starGeo = new PathGeometry();
            PathFigure starFig = new PathFigure { StartPoint = new Point(coreX, coreY - d), IsClosed = true };
            starFig.Segments.Add(new QuadraticBezierSegment(new Point(coreX + k, coreY - k), new Point(coreX + d, coreY), true));
            starFig.Segments.Add(new QuadraticBezierSegment(new Point(coreX + k, coreY + k), new Point(coreX, coreY + d), true));
            starFig.Segments.Add(new QuadraticBezierSegment(new Point(coreX - k, coreY + k), new Point(coreX - d, coreY), true));
            starFig.Segments.Add(new QuadraticBezierSegment(new Point(coreX - k, coreY - k), new Point(coreX, coreY - d), true));
            starGeo.Figures.Add(starFig);

            CombinedGeometry finalGeo = new CombinedGeometry(GeometryCombineMode.Union, withHalo, starGeo);
            Shapes.Path glyph = new Shapes.Path
            {
                Data = finalGeo,
                Fill = fg,
                Width = w,
                Height = h,
                HorizontalAlignment = HorizontalAlignment.Center,
                VerticalAlignment = VerticalAlignment.Center
            };

            return new Border
            {
                Width = 34,
                Height = 34,
                CornerRadius = new CornerRadius(17),
                Background = circleBg,
                BorderBrush = circleBorder,
                BorderThickness = new Thickness(1),
                Margin = new Thickness(0, 0, 9, 0),
                VerticalAlignment = VerticalAlignment.Center,
                Child = glyph
            };
        }
    }

    internal sealed class DashboardWindow : Window
    {
        private readonly RuntimeCLI _cli;
        private readonly Action _requestExit;
        private readonly Action<Dictionary<string, object>> _onSnapshotUpdated;

        private ThemePalette _theme;
        private Dictionary<string, object> _snapshot;
        private Dictionary<string, object> _hitsReport;
        private Dictionary<string, object> _timeReport;
        private Dictionary<string, object> _catalogData;
        private Dictionary<string, object> _learningReport;
        private string _learningWorkspace = "";
        private int _learningDays = 1;
        private string _learningTopic = "";
        private int _learningRequest;
        private bool _learningFailed;
        private bool _learningDirty;
        private string _expandedReview = "";
        private string _reviewReplyKey = "";
        private string _reviewReply = "";
        private string _editReviewKey = "";
        private string _editReviewAction = "";
        private string _editReviewText = "";
        private Dictionary<string, object> _detailData;
        private bool _detailReadFailed;
        private int _detailRequest;
        private Task _detailQueue = Task.FromResult(0);

        private string _screen = "overview"; // overview | hits | time | teams | dream | workspaces | learning | catalog | detail
        private string _previousScreen = "overview";
        private string _catalogKind = "memo";
        private int _catalogDays;
        private string _catalogQuery = "";
        private int _overviewTab = 0; // 0 = live sessions, 1 = activity
        private int _hitsTab = 0;     // 0 = events, 1 = top items
        private bool _isBusy = false;
        private bool _isUpdating = false;
        private bool _suspendAutoDismiss = false;
        private string _toastText = "";
        private KnowledgeKindInfo _inspectedKind = null;

        private readonly Border _rootBorder;
        private readonly Grid _rootGrid;
        private readonly ContentControl _bodyHost;
        private readonly StackPanel _footerHost;
        private readonly Grid _overlayHost;
        private readonly DispatcherTimer _toastTimer;
        private readonly DispatcherTimer _pollTimer;

        public DashboardWindow(RuntimeCLI cli, Action requestExit, Action<Dictionary<string, object>> onSnapshotUpdated)
        {
            _cli = cli;
            _requestExit = requestExit;
            _onSnapshotUpdated = onSnapshotUpdated;
            _theme = ThemePalette.Create(NativeWin32.IsWindowsDarkTheme());

            Width = 452;
            Height = 760;
            WindowStyle = WindowStyle.None;
            AllowsTransparency = true;
            Background = Brushes.Transparent;
            Topmost = true;
            ShowInTaskbar = false;
            ResizeMode = ResizeMode.NoResize;
            AllowDrop = true;

            _rootGrid = new Grid();
            _bodyHost = new ContentControl();
            _footerHost = new StackPanel();
            _overlayHost = new Grid { Visibility = Visibility.Collapsed };

            DockPanel layout = new DockPanel { LastChildFill = true };
            DockPanel.SetDock(_footerHost, Dock.Bottom);
            layout.Children.Add(_footerHost);
            layout.Children.Add(_bodyHost);

            _rootGrid.Children.Add(layout);
            _rootGrid.Children.Add(_overlayHost);

            _rootBorder = new Border
            {
                CornerRadius = new CornerRadius(18),
                BorderThickness = new Thickness(1),
                Background = _theme.PanelBackground,
                BorderBrush = _theme.PanelBorder,
                Padding = new Thickness(14),
                Margin = new Thickness(12),
                Child = _rootGrid,
                Effect = new DropShadowEffect
                {
                    Color = Colors.Black,
                    BlurRadius = 18,
                    ShadowDepth = 4,
                    Opacity = _theme.Dark ? 0.45 : 0.18
                }
            };
            Content = _rootBorder;

            _toastTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(4.5) };
            _toastTimer.Tick += delegate
            {
                _toastTimer.Stop();
                _toastText = "";
                RenderFooter();
            };

            _pollTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(4.0) };
            _pollTimer.Tick += delegate
            {
                if (IsVisible) RefreshSnapshotAsync();
            };

            Deactivated += delegate
            {
                if (!_suspendAutoDismiss && IsVisible)
                {
                    HidePanel();
                }
            };
            PreviewKeyDown += OnPreviewKeyDown;
            DragOver += OnPanelDragOver;
            Drop += OnPanelDrop;

            SourceInitialized += delegate
            {
                NativeWin32.ApplyWindowChrome(this, _theme.Dark);
            };

            RenderAll();
            RefreshSnapshotAsync();
        }

        public void TogglePanel()
        {
            if (IsVisible)
            {
                HidePanel();
            }
            else
            {
                ShowPanel();
            }
        }

        public void ShowPanel()
        {
            bool dark = NativeWin32.IsWindowsDarkTheme();
            if (dark != _theme.Dark)
            {
                _theme = ThemePalette.Create(dark);
                _rootBorder.Background = _theme.PanelBackground;
                _rootBorder.BorderBrush = _theme.PanelBorder;
            }
            Drawing.Rectangle work = WinForms.Screen.PrimaryScreen.WorkingArea;
            double dpiScaleX = 1.0;
            double dpiScaleY = 1.0;
            PresentationSource src = PresentationSource.FromVisual(this);
            if (src != null && src.CompositionTarget != null)
            {
                dpiScaleX = src.CompositionTarget.TransformToDevice.M11;
                dpiScaleY = src.CompositionTarget.TransformToDevice.M22;
            }
            double workRight = work.Right / dpiScaleX;
            double workBottom = work.Bottom / dpiScaleY;
            double workHeight = work.Height / dpiScaleY;
            Height = Math.Max(520, Math.Min(820, workHeight - 24));
            Left = Math.Max(8, workRight - Width - 8);
            Top = Math.Max(8, workBottom - Height - 6);

            Show();
            Activate();
            Focus();
            _pollTimer.Start();
            RefreshSnapshotAsync();
            RenderAll();
        }

        public void HidePanel()
        {
            _pollTimer.Stop();
            _inspectedKind = null;
            _screen = "overview";
            Hide();
        }

        private void OnPreviewKeyDown(object sender, KeyEventArgs e)
        {
            if (e.Key == Key.Escape)
            {
                e.Handled = true;
                if (_inspectedKind != null)
                {
                    _inspectedKind = null;
                    RenderOverlay();
                }
                else if (_screen == "detail")
                {
                    BackFromDetail();
                }
                else if (_screen != "overview")
                {
                    _screen = "overview";
                    RenderAll();
                }
                else
                {
                    HidePanel();
                }
            }
        }

        private void OnPanelDragOver(object sender, DragEventArgs e)
        {
            if (e.Data != null && e.Data.GetDataPresent(DataFormats.FileDrop))
            {
                e.Effects = DragDropEffects.Copy;
            }
            else
            {
                e.Effects = DragDropEffects.None;
            }
            e.Handled = true;
        }

        private void OnPanelDrop(object sender, DragEventArgs e)
        {
            if (e.Data == null || !e.Data.GetDataPresent(DataFormats.FileDrop)) return;
            string[] paths = e.Data.GetData(DataFormats.FileDrop) as string[];
            if (paths == null || paths.Length == 0) return;
            e.Handled = true;
            if (paths.Length == 1 && paths[0].EndsWith(".noomesh", StringComparison.OrdinalIgnoreCase))
            {
                RunImportBundle(paths[0]);
                return;
            }
            List<string> dirs = new List<string>();
            foreach (string p in paths)
            {
                if (Directory.Exists(p)) dirs.Add(p);
            }
            if (dirs.Count > 0)
            {
                RunAddWorkspaces(dirs);
            }
            else
            {
                ShowToast("请拖入项目文件夹或 .noomesh 经验包文件");
            }
        }

        public void ShowToast(string message)
        {
            _toastText = message ?? "";
            _toastTimer.Stop();
            if (!string.IsNullOrEmpty(_toastText))
            {
                _toastTimer.Start();
            }
            RenderFooter();
        }

        private void ShowKindDefinition(string kind)
        {
            _inspectedKind = KnowledgeKindInfo.From(kind);
            RenderOverlay();
        }

        private void RunBackground(Action work)
        {
            ThreadPool.QueueUserWorkItem(delegate
            {
                try { work(); }
                catch { }
            });
        }

        public void RefreshSnapshotAsync()
        {
            RunBackground(delegate
            {
                Dictionary<string, object> snap = _cli.ExecuteJson("menubar-snapshot");
                Dispatcher.BeginInvoke(new Action(delegate
                {
                    if (snap != null)
                    {
                        var previous = JsonHelpers.Dict(_snapshot, "learning_today");
                        var today = JsonHelpers.Dict(snap, "learning_today");
                        _snapshot = snap;
                        if (JsonHelpers.Str(previous, "revision", "") != JsonHelpers.Str(today, "revision", "")
                            || JsonHelpers.Str(previous, "date", "") != JsonHelpers.Str(today, "date", "")
                            || JsonHelpers.Str(previous, "headline", "") != JsonHelpers.Str(today, "headline", "")
                            || JsonHelpers.Int(previous, "count", 0) != JsonHelpers.Int(today, "count", 0))
                        {
                            _learningDirty = true;
                            if (_screen == "learning") OpenLearningHome(_learningWorkspace, _learningDays);
                        }
                        if (_onSnapshotUpdated != null) _onSnapshotUpdated(snap);
                        if (_screen == "overview" || _screen == "workspaces" || _screen == "teams" || _screen == "dream")
                        {
                            RenderAll();
                        }
                    }
                }));
            });
        }

        private void OpenHitsView()
        {
            _screen = "hits";
            _hitsReport = null;
            RenderAll();
            RunBackground(delegate
            {
                Dictionary<string, object> rep = _cli.ExecuteJson("menubar-hits", "--hours", "24");
                Dispatcher.BeginInvoke(new Action(delegate
                {
                    _hitsReport = rep;
                    if (_screen == "hits") RenderAll();
                }));
            });
        }

        private void OpenTimeView()
        {
            _screen = "time";
            _timeReport = null;
            RenderAll();
            RunBackground(delegate
            {
                Dictionary<string, object> rep = _cli.ExecuteJson("menubar-time");
                Dispatcher.BeginInvoke(new Action(delegate
                {
                    _timeReport = rep;
                    if (_screen == "time") RenderAll();
                }));
            });
        }

        private void OpenCatalogView(string kind, int days = 0)
        {
            _screen = "catalog";
            _catalogKind = kind;
            _catalogDays = days;
            _catalogData = null;
            RenderAll();
            RunBackground(delegate
            {
                Dictionary<string, object> data = days == 0
                    ? _cli.ExecuteJson("menubar-list", "--kind", kind)
                    : _cli.ExecuteJson("menubar-list", "--kind", kind, "--days", days.ToString());
                Dispatcher.BeginInvoke(new Action(delegate
                {
                    if (_screen == "catalog" && _catalogKind == kind && _catalogDays == days)
                    {
                        _catalogData = data;
                        RenderAll();
                    }
                }));
            });
        }

        private void OpenDetailView(string kind, string subject, string workspace, string rating = null, int version = 0)
        {
            if (_screen != "detail") _previousScreen = _screen;
            _screen = "detail";
            _detailData = null;
            _detailReadFailed = false;
            int request = ++_detailRequest;
            RenderAll();
            // Order reads after pending feedback, even if the user reopens the same memo.
            _detailQueue = _detailQueue.ContinueWith(delegate(Task previous)
            {
                if (kind == "memo" && rating != null && version > 0 && !string.IsNullOrEmpty(workspace))
                {
                    Dictionary<string, object> receipt = _cli.ExecuteJson("memo-feedback", subject,
                        "--workspace", workspace, "--expected-version", version.ToString(), "--rating", rating, "--approve");
                    bool saved = JsonHelpers.Str(receipt, "status", "") == "RECORDED"
                        && JsonHelpers.Str(receipt, "rating", "") == rating;
                    Dispatcher.BeginInvoke(new Action(delegate
                    {
                        if (saved && workspace == _learningWorkspace)
                        {
                            _learningDirty = true;
                            if (_screen == "learning") OpenLearningHome(workspace, _learningDays);
                        }
                        ShowToast(saved ? "反馈已保存到本机" : "反馈未保存，请核对最新版本后重试");
                    }));
                }
                List<string> args = new List<string> { "menubar-item", "--kind", kind, "--subject", subject };
                if (!string.IsNullOrEmpty(workspace))
                {
                    args.Add("--workspace");
                    args.Add(workspace);
                }
                Dictionary<string, object> data = _cli.ExecuteJson(args.ToArray());
                Dispatcher.BeginInvoke(new Action(delegate
                {
                    if (_screen == "detail" && request == _detailRequest)
                    {
                        _detailReadFailed = data == null || JsonHelpers.Str(data, "kind", "") != kind
                            || JsonHelpers.Str(data, "id", "") != subject
                            || (!string.IsNullOrEmpty(workspace) && JsonHelpers.Str(data, "workspace", "") != workspace);
                        _detailData = _detailReadFailed ? null : data;
                        RenderAll();
                    }
                }));
            }, TaskScheduler.Default);
        }

        public void RunOpenPortal()
        {
            if (_isBusy) return;
            _isBusy = true;
            ShowToast("正在生成并打开本地知识门户…");
            string ws = JsonHelpers.Str(_snapshot, "primary_workspace", "");
            RunBackground(delegate
            {
                List<string> args = new List<string> { "menubar-open-portal" };
                if (!string.IsNullOrEmpty(ws)) { args.Add("--workspace"); args.Add(ws); }
                _cli.ExecuteJson(args.ToArray());
                Dispatcher.BeginInvoke(new Action(delegate
                {
                    _isBusy = false;
                    ShowToast("已打开本地离线知识门户");
                }));
            });
        }

        public void RunDreamPass()
        {
            if (_isBusy) return;
            string ws = JsonHelpers.Str(_snapshot, "primary_workspace", "");
            if (string.IsNullOrEmpty(ws))
            {
                ShowToast("暂无已注册工作区可整理");
                return;
            }
            _isBusy = true;
            ShowToast("正在执行离线整理（0 模型调用）…");
            RunBackground(delegate
            {
                _cli.ExecuteJson("dream-pass", "--workspace", ws, "--apply", "--approve");
                Dispatcher.BeginInvoke(new Action(delegate
                {
                    _isBusy = false;
                    ShowToast("离线整理已完成");
                    RefreshSnapshotAsync();
                }));
            });
        }

        private void RunSetAutoDream(bool enabled)
        {
            if (_isBusy) return;
            _isBusy = true;
            ShowToast(enabled ? "正在开启空闲自动整理…" : "正在关闭空闲自动整理…");
            string ws = JsonHelpers.Str(_snapshot, "primary_workspace", "");
            RunBackground(delegate
            {
                List<string> args = new List<string> { "authorize-local" };
                if (!string.IsNullOrEmpty(ws)) { args.Add("--workspace"); args.Add(ws); }
                args.Add(enabled ? "--auto-dream-source" : "--no-auto-dream-source");
                args.Add("--approve");
                Dictionary<string, object> resp = _cli.ExecuteJson(args.ToArray());
                Dispatcher.BeginInvoke(new Action(delegate
                {
                    _isBusy = false;
                    ShowToast(resp != null ? (enabled ? "已开启空闲自动整理" : "已关闭空闲自动整理") : "切换空闲自动整理失败");
                    RefreshSnapshotAsync();
                }));
            });
        }

        private void RunSetTeamsPrivateNetwork(bool allowed)
        {
            if (_isBusy) return;
            _isBusy = true;
            ShowToast(allowed ? "正在临时强制开启 Teams 远程接力…" : "正在恢复内网自动关闭保护…");
            RunBackground(delegate
            {
                string flag = allowed ? "--allow-private-ip" : "--auto-pause-private-ip";
                Dictionary<string, object> resp = _cli.ExecuteJson("teams-network", flag, "--approve");
                Dispatcher.BeginInvoke(new Action(delegate
                {
                    _isBusy = false;
                    ShowToast(resp != null ? (allowed ? "已临时开启 Teams 远程接力" : "已恢复内网自动关闭保护") : "切换 Teams 策略失败");
                    RefreshSnapshotAsync();
                }));
            });
        }

        private void RunExportBundle()
        {
            if (_isBusy) return;
            string ws = JsonHelpers.Str(_snapshot, "primary_workspace", "");
            if (string.IsNullOrEmpty(ws))
            {
                ShowToast("暂无已注册工作区可导出");
                return;
            }
            _isBusy = true;
            ShowToast("正在打包 .noomesh 经验包…");
            RunBackground(delegate
            {
                Dictionary<string, object> resp = _cli.ExecuteJson("bundle-export", "--workspace", ws, "--approve");
                Dispatcher.BeginInvoke(new Action(delegate
                {
                    _isBusy = false;
                    string bundlePath = JsonHelpers.Str(resp, "bundle", "");
                    if (!string.IsNullOrEmpty(bundlePath) && File.Exists(bundlePath))
                    {
                        RevealInExplorer(bundlePath);
                        ShowToast("已导出经验包并在资源管理器中定位");
                    }
                    else
                    {
                        ShowToast("导出 .noomesh 经验包失败");
                    }
                }));
            });
        }

        private void PickAndImportBundle()
        {
            if (_isBusy) return;
            _suspendAutoDismiss = true;
            try
            {
                OpenFileDialog dlg = new OpenFileDialog
                {
                    Title = "选择要导入的 .noomesh 经验包",
                    Filter = "NooMesh Bundle (*.noomesh)|*.noomesh|All Files (*.*)|*.*"
                };
                if (dlg.ShowDialog(this) == true && !string.IsNullOrEmpty(dlg.FileName))
                {
                    RunImportBundle(dlg.FileName);
                }
            }
            finally
            {
                _suspendAutoDismiss = false;
            }
        }

        private void RunImportBundle(string path)
        {
            if (_isBusy) return;
            _isBusy = true;
            ShowToast("正在对照本机源码检定并导入 " + Path.GetFileName(path) + "…");
            string ws = JsonHelpers.Str(_snapshot, "primary_workspace", "");
            RunBackground(delegate
            {
                List<string> args = new List<string> { "bundle-import", path, "--approve" };
                if (!string.IsNullOrEmpty(ws)) { args.Add("--workspace"); args.Add(ws); }
                Dictionary<string, object> resp = _cli.ExecuteJson(args.ToArray());
                Dispatcher.BeginInvoke(new Action(delegate
                {
                    _isBusy = false;
                    if (resp != null)
                    {
                        ShowToast("经验包导入完成");
                        RefreshSnapshotAsync();
                    }
                    else
                    {
                        ShowToast("导入失败：请确认本机已注册对应工作区");
                    }
                }));
            });
        }

        private void PickAndAddWorkspace()
        {
            if (_isBusy) return;
            _suspendAutoDismiss = true;
            try
            {
                using (WinForms.FolderBrowserDialog dlg = new WinForms.FolderBrowserDialog())
                {
                    dlg.Description = "选择要接入 NooMesh 的项目文件夹";
                    if (dlg.ShowDialog() == WinForms.DialogResult.OK && !string.IsNullOrEmpty(dlg.SelectedPath))
                    {
                        RunAddWorkspaces(new List<string> { dlg.SelectedPath });
                    }
                }
            }
            finally
            {
                _suspendAutoDismiss = false;
            }
        }

        private void RunAddWorkspaces(List<string> dirs)
        {
            if (_isBusy || dirs.Count == 0) return;
            _isBusy = true;
            ShowToast("正在接入工作区…");
            RunBackground(delegate
            {
                List<string> args = new List<string> { "menubar-workspace-add" };
                foreach (string d in dirs)
                {
                    args.Add("--root");
                    args.Add(d);
                }
                args.Add("--approve");
                Dictionary<string, object> resp = _cli.ExecuteJson(args.ToArray());
                Dispatcher.BeginInvoke(new Action(delegate
                {
                    _isBusy = false;
                    string msg = JsonHelpers.Str(resp, "message", "");
                    ShowToast(!string.IsNullOrEmpty(msg) ? msg : "添加工作区失败，请确认选择的是有效项目目录");
                    RefreshSnapshotAsync();
                }));
            });
        }

        private string _pendingRemoveWorkspaceId = null;

        private void RunRemoveWorkspace(string workspaceId)
        {
            if (_isBusy || string.IsNullOrEmpty(workspaceId)) return;
            _isBusy = true;
            _pendingRemoveWorkspaceId = null;
            ShowToast("正在移除工作区 " + workspaceId + "…");
            RunBackground(delegate
            {
                Dictionary<string, object> resp = _cli.ExecuteJson(
                    "menubar-workspace-remove", "--workspace", workspaceId, "--approve");
                Dispatcher.BeginInvoke(new Action(delegate
                {
                    _isBusy = false;
                    string msg = JsonHelpers.Str(resp, "message", "");
                    ShowToast(!string.IsNullOrEmpty(msg) ? msg : "移除工作区失败，请确认当前没有正在执行的机器任务");
                    RefreshSnapshotAsync();
                }));
            });
        }

        public void RunUpdateToLatest()
        {
            if (_isBusy) return;
            _isBusy = true;
            _isUpdating = true;
            ShowToast("正在检查并更新到最新版本…");
            RenderFooter();
            RunBackground(delegate
            {
                Dictionary<string, object> resp = _cli.ExecuteJson("menubar-update", "--approve");
                Dispatcher.BeginInvoke(new Action(delegate
                {
                    _isBusy = false;
                    _isUpdating = false;
                    if (resp == null)
                    {
                        ShowToast("更新失败，请检查网络或本地仓库状态");
                        RenderFooter();
                        return;
                    }
                    string msg = JsonHelpers.Str(resp, "message", "更新完成");
                    bool relaunch = JsonHelpers.Bool(resp, "relaunch_required", false);
                    List<string> argv = JsonHelpers.StrList(resp, "relaunch_argv");
                    ShowToast(msg);
                    if (relaunch && argv.Count > 0)
                    {
                        DispatcherTimer t = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(450) };
                        t.Tick += delegate
                        {
                            t.Stop();
                            RelaunchTray(argv);
                        };
                        t.Start();
                        return;
                    }
                    RefreshSnapshotAsync();
                    RenderFooter();
                }));
            });
        }

        private void RelaunchTray(List<string> argv)
        {
            try
            {
                List<string> rest = new List<string>();
                for (int i = 1; i < argv.Count; i++) rest.Add(argv[i]);
                ProcessStartInfo psi = new ProcessStartInfo
                {
                    FileName = argv[0],
                    Arguments = RuntimeCLI.JoinArgs(rest),
                    UseShellExecute = false,
                    CreateNoWindow = true
                };
                Process.Start(psi);
            }
            catch
            {
            }
            if (_requestExit != null) _requestExit();
        }

        private void RevealInExplorer(string path)
        {
            try
            {
                if (File.Exists(path) || Directory.Exists(path))
                {
                    Process.Start("explorer.exe", "/select,\"" + path + "\"");
                }
                else
                {
                    ShowToast("该路径当前在磁盘上不存在");
                }
            }
            catch
            {
            }
        }

        private void OpenInVSCode(string path)
        {
            try
            {
                ProcessStartInfo psi = new ProcessStartInfo
                {
                    FileName = "cmd.exe",
                    Arguments = "/c code --goto \"" + path + "\"",
                    UseShellExecute = false,
                    CreateNoWindow = true
                };
                Process.Start(psi);
            }
            catch
            {
                RevealInExplorer(path);
            }
        }

        private void RenderAll()
        {
            if (_screen == "detail") _bodyHost.Content = BuildDetailView();
            else if (_screen == "hits") _bodyHost.Content = BuildHitsView();
            else if (_screen == "time") _bodyHost.Content = BuildTimeView();
            else if (_screen == "teams") _bodyHost.Content = BuildTeamsView();
            else if (_screen == "dream") _bodyHost.Content = BuildDreamView();
            else if (_screen == "workspaces") _bodyHost.Content = BuildWorkspacesView();
            else if (_screen == "learning") _bodyHost.Content = BuildLearningHome();
            else if (_screen == "catalog") _bodyHost.Content = BuildCatalogView();
            else _bodyHost.Content = BuildOverviewView();
            RenderFooter();
            RenderOverlay();
        }

        private Border MakeCard(UIElement child, Thickness? padding, Action onClick)
        {
            Border b = new Border
            {
                CornerRadius = new CornerRadius(12),
                Background = _theme.CardBackground,
                BorderBrush = _theme.CardBorder,
                BorderThickness = new Thickness(1),
                Padding = padding ?? new Thickness(10),
                Margin = new Thickness(0, 0, 0, 7),
                Child = child
            };
            if (onClick != null)
            {
                b.Cursor = Cursors.Hand;
                b.MouseEnter += delegate { b.Background = _theme.CardHoverBackground; };
                b.MouseLeave += delegate { b.Background = _theme.CardBackground; };
                b.MouseLeftButtonUp += delegate(object s, MouseButtonEventArgs e)
                {
                    if (!e.Handled)
                    {
                        e.Handled = true;
                        onClick();
                    }
                };
            }
            return b;
        }

        private Border MakePillButton(string label, Brush dotColor, string prefixGlyph, Brush glyphColor, string tooltip, Action onClick, bool compact = false)
        {
            StackPanel sp = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
            if (dotColor != null)
            {
                sp.Children.Add(new Shapes.Ellipse
                {
                    Width = compact ? 5.5 : 6,
                    Height = compact ? 5.5 : 6,
                    Fill = dotColor,
                    VerticalAlignment = VerticalAlignment.Center,
                    Margin = new Thickness(0, 0, compact ? 4 : 5, 0)
                });
            }
            if (!string.IsNullOrEmpty(prefixGlyph))
            {
                sp.Children.Add(new TextBlock
                {
                    Text = prefixGlyph,
                    FontSize = compact ? 9.5 : 10,
                    Foreground = glyphColor ?? _theme.SecondaryText,
                    VerticalAlignment = VerticalAlignment.Center,
                    Margin = new Thickness(0, 0, compact ? 3 : 4, 0)
                });
            }
            sp.Children.Add(new TextBlock
            {
                Text = label,
                FontSize = compact ? 10.2 : 11,
                Foreground = _theme.PrimaryText,
                VerticalAlignment = VerticalAlignment.Center
            });
            Border b = new Border
            {
                CornerRadius = new CornerRadius(11),
                Background = _theme.PillBackground,
                BorderBrush = _theme.PillBorder,
                BorderThickness = new Thickness(1),
                Padding = compact ? new Thickness(6.5, 2.5, 6.5, 2.5) : new Thickness(8, 3, 8, 3),
                Margin = new Thickness(0, 0, 5, 4),
                Child = sp,
                ToolTip = tooltip
            };
            if (onClick != null)
            {
                b.Cursor = Cursors.Hand;
                b.MouseEnter += delegate { b.Background = _theme.PillHoverBackground; };
                b.MouseLeave += delegate { b.Background = _theme.PillBackground; };
                b.MouseLeftButtonUp += delegate(object s, MouseButtonEventArgs e)
                {
                    e.Handled = true;
                    onClick();
                };
            }
            return b;
        }

        private Border MakeKindTag(string kind)
        {
            KnowledgeKindInfo info = KnowledgeKindInfo.From(kind);
            StackPanel sp = new StackPanel { Orientation = Orientation.Horizontal };
            sp.Children.Add(new TextBlock
            {
                Text = info.Glyph,
                FontSize = 9.5,
                Foreground = _theme.SecondaryText,
                Margin = new Thickness(0, 0, 3, 0),
                VerticalAlignment = VerticalAlignment.Center
            });
            TextBlock lbl = new TextBlock
            {
                Text = info.Label,
                FontSize = 10,
                FontWeight = FontWeights.Medium,
                Foreground = _theme.SecondaryText,
                VerticalAlignment = VerticalAlignment.Center
            };
            sp.Children.Add(lbl);
            Border tag = new Border
            {
                CornerRadius = new CornerRadius(9),
                Background = _theme.PillBackground,
                BorderBrush = _theme.PillBorder,
                BorderThickness = new Thickness(1),
                Padding = new Thickness(6, 1.5, 6, 1.5),
                Margin = new Thickness(0, 0, 5, 0),
                Cursor = Cursors.Hand,
                ToolTip = "点击查看「" + info.Label + "」定义",
                Child = sp
            };
            tag.MouseEnter += delegate
            {
                tag.Background = _theme.PillHoverBackground;
                lbl.Foreground = _theme.PrimaryText;
            };
            tag.MouseLeave += delegate
            {
                tag.Background = _theme.PillBackground;
                lbl.Foreground = _theme.SecondaryText;
            };
            tag.MouseLeftButtonUp += delegate(object s, MouseButtonEventArgs e)
            {
                e.Handled = true;
                ShowKindDefinition(kind);
            };
            return tag;
        }

        private UIElement BuildRadialGauge(string title, string hero, string subtitle, string footLeft, string footRight, double fillRatio, Action onClick)
        {
            double clamped = Math.Max(0.0, Math.Min(1.0, fillRatio));
            Canvas dial = new Canvas { Width = 92, Height = 58, HorizontalAlignment = HorizontalAlignment.Center };
            dial.Children.Add(BuildArcPath(46, 48, 34, 150, 390, _theme.RecessedBackground, 6.5));
            if (clamped > 0.01)
            {
                dial.Children.Add(BuildArcPath(46, 48, 34, 150, 150 + 240 * clamped, _theme.AccentBrush, 6.5));
            }
            TextBlock heroBlock = new TextBlock
            {
                Text = hero,
                FontSize = 15,
                FontWeight = FontWeights.Bold,
                Foreground = _theme.PrimaryText,
                TextAlignment = TextAlignment.Center,
                Width = 92
            };
            Canvas.SetTop(heroBlock, 26);
            dial.Children.Add(heroBlock);

            StackPanel content = new StackPanel();
            content.Children.Add(new TextBlock
            {
                Text = title,
                FontSize = 10.5,
                FontWeight = FontWeights.SemiBold,
                Foreground = _theme.SecondaryText,
                HorizontalAlignment = HorizontalAlignment.Center,
                Margin = new Thickness(0, 0, 0, 2)
            });
            content.Children.Add(dial);
            content.Children.Add(new TextBlock
            {
                Text = subtitle,
                FontSize = 10,
                Foreground = _theme.TertiaryText,
                HorizontalAlignment = HorizontalAlignment.Center,
                Margin = new Thickness(0, 1, 0, 4)
            });
            Grid foot = new Grid();
            foot.ColumnDefinitions.Add(new ColumnDefinition());
            foot.ColumnDefinitions.Add(new ColumnDefinition());
            TextBlock fl = new TextBlock { Text = footLeft, FontSize = 9.5, Foreground = _theme.SecondaryText };
            TextBlock fr = new TextBlock { Text = footRight, FontSize = 9.5, Foreground = _theme.SecondaryText, HorizontalAlignment = HorizontalAlignment.Right };
            Grid.SetColumn(fr, 1);
            foot.Children.Add(fl);
            foot.Children.Add(fr);
            content.Children.Add(foot);
            return MakeCard(content, new Thickness(9, 8, 9, 8), onClick);
        }

        private static Shapes.Path BuildArcPath(double cx, double cy, double r, double startDeg, double endDeg, Brush stroke, double thickness)
        {
            double startRad = startDeg * Math.PI / 180.0;
            double endRad = endDeg * Math.PI / 180.0;
            Point startPt = new Point(cx + r * Math.Cos(startRad), cy + r * Math.Sin(startRad));
            Point endPt = new Point(cx + r * Math.Cos(endRad), cy + r * Math.Sin(endRad));
            bool isLarge = (endDeg - startDeg) > 180.0;
            ArcSegment seg = new ArcSegment(endPt, new Size(r, r), 0, isLarge, SweepDirection.Clockwise, true);
            PathFigure fig = new PathFigure { StartPoint = startPt, IsClosed = false };
            fig.Segments.Add(seg);
            PathGeometry geo = new PathGeometry();
            geo.Figures.Add(fig);
            return new Shapes.Path
            {
                Data = geo,
                Stroke = stroke,
                StrokeThickness = thickness,
                StrokeStartLineCap = PenLineCap.Round,
                StrokeEndLineCap = PenLineCap.Round
            };
        }

        private UIElement BuildOverviewView()
        {
            DockPanel root = new DockPanel { LastChildFill = true };
            StackPanel top = new StackPanel();

            // Header
            string primaryWs = JsonHelpers.Str(_snapshot, "primary_workspace", "");
            string lastHit = JsonHelpers.Str(_snapshot, "last_hit_ago", "尚无");
            string machine = JsonHelpers.Str(_snapshot, "machine_name", Environment.MachineName);
            Dictionary<string, object> host = JsonHelpers.Dict(_snapshot, "host");
            List<Dictionary<string, object>> workspaces = JsonHelpers.DictList(_snapshot, "workspaces");

            DockPanel titleRow = new DockPanel { Margin = new Thickness(0, 0, 0, 6) };
            UIElement emblemBadge = TrayIconFactory.CreateWpfEmblemBadge(20.5, _theme.PrimaryText, _theme.CardBackground, _theme.PanelBorder);
            DockPanel.SetDock(emblemBadge, Dock.Left);
            titleRow.Children.Add(emblemBadge);
            StackPanel leftTitle = new StackPanel { VerticalAlignment = VerticalAlignment.Center };
            StackPanel nameLine = new StackPanel { Orientation = Orientation.Horizontal };
            nameLine.Children.Add(new TextBlock
            {
                Text = "NooMesh",
                FontSize = 15,
                FontWeight = FontWeights.SemiBold,
                Foreground = _theme.PrimaryText,
                VerticalAlignment = VerticalAlignment.Center,
                Margin = new Thickness(0, 0, 7, 0)
            });
            if (!string.IsNullOrEmpty(primaryWs))
            {
                nameLine.Children.Add(MakePillButton(primaryWs, null, null, null, "当前主工作区", delegate { _screen = "workspaces"; RenderAll(); }));
            }
            leftTitle.Children.Add(nameLine);
            leftTitle.Children.Add(new TextBlock
            {
                Text = "最近命中 " + lastHit + " · " + machine,
                FontSize = 10.5,
                Foreground = _theme.SecondaryText
            });
            titleRow.Children.Add(leftTitle);
            top.Children.Add(titleRow);

            // Status pills — adaptive WrapPanel that stays single-row at default DPI and wraps cleanly if text grows
            WrapPanel pills = new WrapPanel { Margin = new Thickness(0, 0, 0, 4) };
            bool hostOnline = JsonHelpers.Bool(host, "online", false);
            pills.Children.Add(MakePillButton(
                hostOnline ? "Host 在线" : "Host 按需休眠",
                hostOnline ? _theme.OnlineDot : _theme.StandbyDot,
                null, null,
                hostOnline ? "本地共享守护进程在线运行中" : "Host 当前按需休眠，有请求时自动唤醒",
                null,
                true));

            bool teamsPaused = JsonHelpers.Bool(host, "teams_paused_private_ip", false);
            bool teamsConnected = !teamsPaused && JsonHelpers.Bool(host, "teams_connected", false);
            string teamsLabel = teamsPaused ? "Teams 已暂停" : (teamsConnected ? "Teams 远程接力" : "Teams 未打通");
            pills.Children.Add(MakePillButton(
                teamsLabel + " ›",
                teamsConnected ? _theme.OnlineDot : _theme.StandbyDot,
                null, null,
                "点击查看 Teams 远程接力状态与配置",
                delegate { _screen = "teams"; RenderAll(); },
                true));

            bool autoDream = JsonHelpers.Bool(host, "auto_dream", false);
            pills.Children.Add(MakePillButton(
                "空闲自动整理 ›",
                null,
                "\u263E",
                autoDream ? _theme.GoldBrush : _theme.TertiaryText,
                autoDream ? "空闲自动整理已开启 · 点击管理" : "空闲自动整理未开启 · 点击开启",
                delegate { _screen = "dream"; RenderAll(); },
                true));

            bool hasWorkspaces = workspaces.Count > 0;
            string wsCountLabel = workspaces.Count == 0
                ? "添加工作区"
                : (workspaces.Count == 1 ? "工作区 ›" : ("工作区 · " + workspaces.Count + " ›"));
            pills.Children.Add(MakePillButton(
                wsCountLabel,
                null,
                "\uD83D\uDCC1",
                hasWorkspaces ? _theme.AccentBrush : _theme.TertiaryText,
                hasWorkspaces ? "点击打开工作区列表，或直接拖入文件夹继续添加" : "点击选择或拖入项目文件夹一键点亮工作区",
                delegate
                {
                    if (hasWorkspaces) { _screen = "workspaces"; RenderAll(); }
                    else { PickAndAddWorkspace(); }
                },
                true));
            top.Children.Add(pills);

            if (_snapshot == null)
            {
                top.Children.Add(new TextBlock
                {
                    Text = "正在读取本地知识库…",
                    FontSize = 12,
                    Foreground = _theme.SecondaryText,
                    HorizontalAlignment = HorizontalAlignment.Center,
                    Margin = new Thickness(0, 40, 0, 0)
                });
                root.Children.Add(top);
                return root;
            }

            // Quick bar: All knowledge + 24h hits
            Dictionary<string, object> totals = JsonHelpers.Dict(_snapshot, "totals");
            int todayHits = JsonHelpers.Int(totals, "today_hits", 0);
            int totalHits = JsonHelpers.Int(totals, "total_hits", 0);
            DockPanel quickBar = new DockPanel { Margin = new Thickness(0, 0, 0, 6) };
            TextBlock allBtn = new TextBlock
            {
                Text = "\uD83D\uDCDA 全部知识",
                FontSize = 11.5,
                Foreground = _theme.AccentBrush,
                Cursor = Cursors.Hand
            };
            allBtn.MouseLeftButtonUp += delegate { OpenCatalogView("memo"); };
            TextBlock hitsBtn = new TextBlock
            {
                Text = string.Format("24h 命中 {0} · 累计 {1} 次", todayHits, totalHits),
                FontSize = 11.5,
                Foreground = _theme.AccentBrush,
                Cursor = Cursors.Hand,
                HorizontalAlignment = HorizontalAlignment.Right
            };
            hitsBtn.MouseLeftButtonUp += delegate { OpenHitsView(); };
            DockPanel.SetDock(allBtn, Dock.Left);
            DockPanel.SetDock(hitsBtn, Dock.Right);
            quickBar.Children.Add(allBtn);
            quickBar.Children.Add(hitsBtn);
            top.Children.Add(LearningEntry(primaryWs, workspaces));
            top.Children.Add(quickBar);

            // Frequent shortcuts
            List<Dictionary<string, object>> freq = JsonHelpers.DictList(_snapshot, "frequent_knowledge");
            foreach (Dictionary<string, object> fk in freq)
            {
                string fKind = JsonHelpers.Str(fk, "kind", "memo");
                string fSubj = JsonHelpers.Str(fk, "subject", "");
                string fWs = JsonHelpers.Str(fk, "workspace", "");
                string fTitle = JsonHelpers.Str(fk, "title", "");
                int fSessions = JsonHelpers.Int(fk, "sessions_count", 0);
                DockPanel row = new DockPanel();
                TextBlock right = new TextBlock { Text = fSessions + " 会话 ›", FontSize = 10, Foreground = _theme.TertiaryText, VerticalAlignment = VerticalAlignment.Center };
                DockPanel.SetDock(right, Dock.Right);
                row.Children.Add(right);
                StackPanel left = new StackPanel { Orientation = Orientation.Horizontal };
                left.Children.Add(MakeKindTag(fKind));
                left.Children.Add(new TextBlock { Text = fTitle, FontSize = 11.5, FontWeight = FontWeights.Medium, Foreground = _theme.PrimaryText, TextTrimming = TextTrimming.CharacterEllipsis, MaxWidth = 260 });
                row.Children.Add(left);
                top.Children.Add(MakeCard(row, new Thickness(9, 7, 9, 7), delegate { OpenDetailView(fKind, fSubj, fWs); }));
            }

            // Twin Gas Gauges
            Dictionary<string, object> gas = JsonHelpers.Dict(_snapshot, "gas_gauge");
            Dictionary<string, object> timeGas = JsonHelpers.Dict(_snapshot, "time_gauge");
            Grid gaugeGrid = new Grid { Margin = new Thickness(0, 0, 0, 4) };
            gaugeGrid.ColumnDefinitions.Add(new ColumnDefinition());
            if (timeGas != null) gaugeGrid.ColumnDefinitions.Add(new ColumnDefinition());

            UIElement tokenCard = BuildRadialGauge(
                "节省 Tokens",
                JsonHelpers.Str(gas, "total_saved_formatted", "0"),
                "24h +" + JsonHelpers.Str(gas, "today_saved_formatted", "0") + " · 目标 " + JsonHelpers.Str(gas, "next_milestone_formatted", "10K"),
                "回报 " + JsonHelpers.Double(gas, "roi_multiple", 0.0).ToString("0.0") + "×",
                "点击看明细 ›",
                JsonHelpers.Double(gas, "fill_ratio", 0.0),
                delegate { OpenHitsView(); });
            if (timeGas != null && tokenCard is FrameworkElement)
            {
                ((FrameworkElement)tokenCard).Margin = new Thickness(0, 0, 4, 6);
            }
            Grid.SetColumn(tokenCard, 0);
            gaugeGrid.Children.Add(tokenCard);

            if (timeGas != null)
            {
                UIElement timeCard = BuildRadialGauge(
                    "节省排查时间",
                    JsonHelpers.Str(timeGas, "total_net_formatted", "0秒"),
                    "24h +" + JsonHelpers.Str(timeGas, "today_net_formatted", "0秒") + " · 目标 " + JsonHelpers.Str(timeGas, "next_milestone_formatted", "10分"),
                    "提速 " + JsonHelpers.Double(timeGas, "speedup_multiple", 1.0).ToString("0.0") + "×",
                    "对比记录 ›",
                    JsonHelpers.Double(timeGas, "fill_ratio", 0.0),
                    delegate { OpenTimeView(); });
                if (timeCard is FrameworkElement)
                {
                    ((FrameworkElement)timeCard).Margin = new Thickness(4, 0, 0, 6);
                }
                Grid.SetColumn(timeCard, 1);
                gaugeGrid.Children.Add(timeCard);
            }
            top.Children.Add(gaugeGrid);

            // Segmented tabs
            List<Dictionary<string, object>> sessions = JsonHelpers.DictList(_snapshot, "live_sessions");
            List<Dictionary<string, object>> activities = JsonHelpers.DictList(_snapshot, "recent_activity");
            top.Children.Add(BuildSegmentedBar(
                "当前会话任务 (" + sessions.Count + ")",
                "知识调用与学习 (" + activities.Count + ")",
                _overviewTab,
                delegate(int idx) { _overviewTab = idx; RenderAll(); }));

            DockPanel.SetDock(top, Dock.Top);
            root.Children.Add(top);

            // Scrollable feed
            ScrollViewer scroll = new ScrollViewer
            {
                VerticalScrollBarVisibility = ScrollBarVisibility.Auto,
                HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled
            };
            StackPanel list = new StackPanel { Margin = new Thickness(0, 6, 0, 4) };
            if (_overviewTab == 0)
            {
                if (sessions.Count == 0)
                {
                    list.Children.Add(BuildEmptyState(
                        "当前没有活跃 IDE 会话心跳",
                        "打开 VS Code 或 Codex 对话后，这里会实时展示正在执行的任务与命中的本地知识。\n首次安装完成后，请完全退出并重启 VS Code 或 Codex 进程以挂载 NooMesh（仅 Reload 窗口不会重启后台进程）。"));
                }
                else
                {
                    foreach (Dictionary<string, object> sess in sessions)
                    {
                        list.Children.Add(BuildSessionCard(sess));
                    }
                }
            }
            else
            {
                if (activities.Count == 0)
                {
                    list.Children.Add(BuildEmptyState("尚无本地知识调用流水", "当 Agent 命中本地经验 / 实证 / 机器任务或完成验证沉淀时，这里会实时记录。"));
                }
                else
                {
                    foreach (Dictionary<string, object> act in activities)
                    {
                        list.Children.Add(BuildActivityCard(act));
                    }
                }
            }
            scroll.Content = list;
            root.Children.Add(scroll);
            return root;
        }

        private UIElement BuildSegmentedBar(string leftTitle, string rightTitle, int selected, Action<int> onSelect)
        {
            Grid g = new Grid();
            g.ColumnDefinitions.Add(new ColumnDefinition());
            g.ColumnDefinitions.Add(new ColumnDefinition());
            for (int i = 0; i < 2; i++)
            {
                int idx = i;
                bool active = (selected == idx);
                Border b = new Border
                {
                    CornerRadius = new CornerRadius(9),
                    Background = active ? _theme.CardBackground : Brushes.Transparent,
                    Padding = new Thickness(6, 5, 6, 5),
                    Cursor = Cursors.Hand,
                    Child = new TextBlock
                    {
                        Text = idx == 0 ? leftTitle : rightTitle,
                        FontSize = 11,
                        FontWeight = active ? FontWeights.SemiBold : FontWeights.Normal,
                        Foreground = active ? _theme.PrimaryText : _theme.SecondaryText,
                        HorizontalAlignment = HorizontalAlignment.Center
                    }
                };
                b.MouseLeftButtonUp += delegate { onSelect(idx); };
                Grid.SetColumn(b, idx);
                g.Children.Add(b);
            }
            return new Border
            {
                CornerRadius = new CornerRadius(11),
                Background = _theme.RecessedBackground,
                Padding = new Thickness(3),
                Child = g
            };
        }

        private UIElement BuildEmptyState(string title, string subtitle)
        {
            StackPanel sp = new StackPanel { Margin = new Thickness(16, 36, 16, 36), HorizontalAlignment = HorizontalAlignment.Center };
            sp.Children.Add(new TextBlock
            {
                Text = title,
                FontSize = 12.5,
                FontWeight = FontWeights.Medium,
                Foreground = _theme.PrimaryText,
                HorizontalAlignment = HorizontalAlignment.Center,
                Margin = new Thickness(0, 0, 0, 4)
            });
            sp.Children.Add(new TextBlock
            {
                Text = subtitle,
                FontSize = 11,
                Foreground = _theme.SecondaryText,
                TextWrapping = TextWrapping.Wrap,
                TextAlignment = TextAlignment.Center
            });
            return sp;
        }

        private UIElement BuildSessionCard(Dictionary<string, object> sess)
        {
            StackPanel sp = new StackPanel();
            DockPanel header = new DockPanel { Margin = new Thickness(0, 0, 0, 4) };
            string clientLabel = JsonHelpers.Str(sess, "client", "Agent");
            string rawState = JsonHelpers.Str(sess, "state", "idle");
            bool active = (rawState == "active");
            string statusLabel = active ? "执行中" : "待机";
            string ago = JsonHelpers.Str(sess, "updated_ago", "");
            string rightText = string.IsNullOrEmpty(ago) ? statusLabel : (statusLabel + " · " + ago);
            TextBlock right = new TextBlock { Text = rightText, FontSize = 10, Foreground = _theme.TertiaryText };
            DockPanel.SetDock(right, Dock.Right);
            header.Children.Add(right);
            StackPanel left = new StackPanel { Orientation = Orientation.Horizontal };
            left.Children.Add(new Shapes.Ellipse { Width = 6, Height = 6, Fill = active ? _theme.OnlineDot : _theme.StandbyDot, Margin = new Thickness(0, 0, 5, 0), VerticalAlignment = VerticalAlignment.Center });
            left.Children.Add(new TextBlock { Text = clientLabel + " " + JsonHelpers.Str(sess, "session_short", ""), FontSize = 10.5, FontWeight = FontWeights.SemiBold, Foreground = _theme.SecondaryText });
            string linkedWorkspace = JsonHelpers.Str(sess, "display_workspace", "");
            string association = JsonHelpers.Str(sess, "association_detail", "");
            if (!string.IsNullOrEmpty(linkedWorkspace))
            {
                left.Children.Add(new TextBlock { Text = linkedWorkspace, ToolTip = linkedWorkspace,
                    MaxWidth = 150, TextTrimming = TextTrimming.CharacterEllipsis, FontSize = 10.5,
                    Foreground = _theme.SecondaryText, Margin = new Thickness(6, 0, 0, 0) });
            }
            header.Children.Add(left);
            sp.Children.Add(header);

            sp.Children.Add(new TextBlock
            {
                Text = JsonHelpers.Str(sess, "title", ""),
                FontSize = 12,
                FontWeight = FontWeights.Medium,
                Foreground = _theme.PrimaryText,
                TextWrapping = TextWrapping.Wrap,
                Margin = new Thickness(0, 0, 0, 6)
            });

            if (!string.IsNullOrEmpty(association))
            {
                sp.Children.Add(new TextBlock { Text = association, ToolTip = association,
                    FontSize = 10.5, Foreground = _theme.SecondaryText, TextWrapping = TextWrapping.Wrap,
                    Margin = new Thickness(0, 0, 0, 4) });
            }
            string fallbackWs = JsonHelpers.Str(sess, "workspace", "");
            List<Dictionary<string, object>> used = JsonHelpers.DictList(sess, "knowledge_used");
            if (used.Count == 0)
            {
                sp.Children.Add(new TextBlock { Text = string.IsNullOrEmpty(association) ? "本会话暂无历史经验命中记录" : "已关联工作区 · 暂未命中历史经验", FontSize = 10.5, Foreground = _theme.TertiaryText });
            }
            else
            {
                foreach (Dictionary<string, object> item in used)
                {
                    string k = JsonHelpers.Str(item, "kind", "memo");
                    string subj = JsonHelpers.Str(item, "subject", "");
                    string ws = JsonHelpers.Str(item, "workspace", fallbackWs);
                    string title = JsonHelpers.Str(item, "title", "");
                    string saved = JsonHelpers.Str(item, "saved_formatted", "");
                    DockPanel row = new DockPanel();
                    if (!string.IsNullOrEmpty(saved))
                    {
                        TextBlock sv = new TextBlock { Text = "省 ~" + saved + " ›", FontSize = 9.5, Foreground = _theme.TertiaryText, VerticalAlignment = VerticalAlignment.Center };
                        DockPanel.SetDock(sv, Dock.Right);
                        row.Children.Add(sv);
                    }
                    StackPanel rowLeft = new StackPanel { Orientation = Orientation.Horizontal };
                    rowLeft.Children.Add(MakeKindTag(k));
                    rowLeft.Children.Add(new TextBlock { Text = title, FontSize = 11, Foreground = _theme.PrimaryText, TextTrimming = TextTrimming.CharacterEllipsis, MaxWidth = 240, VerticalAlignment = VerticalAlignment.Center });
                    row.Children.Add(rowLeft);
                    Border rowBox = new Border
                    {
                        CornerRadius = new CornerRadius(7),
                        Background = _theme.RecessedBackground,
                        Padding = new Thickness(6, 4, 6, 4),
                        Margin = new Thickness(0, 0, 0, 4),
                        Cursor = Cursors.Hand,
                        Child = row
                    };
                    rowBox.MouseLeftButtonUp += delegate(object s, MouseButtonEventArgs e)
                    {
                        if (!e.Handled)
                        {
                            e.Handled = true;
                            OpenDetailView(k, subj, ws);
                        }
                    };
                    sp.Children.Add(rowBox);
                }
            }
            return MakeCard(sp, new Thickness(10), null);
        }

        private UIElement BuildActivityCard(Dictionary<string, object> act)
        {
            string kind = JsonHelpers.Str(act, "kind", "memo");
            string subj = JsonHelpers.Str(act, "subject", "");
            string ws = JsonHelpers.Str(act, "workspace", "");
            string action = JsonHelpers.Str(act, "action", "");
            string tok = JsonHelpers.Str(act, "token_badge", "");
            string ago = JsonHelpers.Str(act, "time_ago", "");
            string title = JsonHelpers.Str(act, "title", "");
            string sessShort = JsonHelpers.Str(act, "session_short", "");
            string taskTitle = JsonHelpers.Str(act, "task_title", "");

            StackPanel sp = new StackPanel();
            DockPanel topRow = new DockPanel { Margin = new Thickness(0, 0, 0, 4) };
            TextBlock right = new TextBlock { Text = ago + " ›", FontSize = 10, Foreground = _theme.TertiaryText, VerticalAlignment = VerticalAlignment.Center };
            DockPanel.SetDock(right, Dock.Right);
            topRow.Children.Add(right);

            StackPanel left = new StackPanel { Orientation = Orientation.Horizontal };
            left.Children.Add(new TextBlock { Text = "\u21B3 " + action, FontSize = 10.5, Foreground = _theme.SecondaryText, Margin = new Thickness(0, 0, 6, 0), VerticalAlignment = VerticalAlignment.Center });
            left.Children.Add(MakeKindTag(kind));
            if (!string.IsNullOrEmpty(tok))
            {
                left.Children.Add(new Border
                {
                    CornerRadius = new CornerRadius(9),
                    Background = _theme.PillBackground,
                    BorderBrush = _theme.PillBorder,
                    BorderThickness = new Thickness(1),
                    Padding = new Thickness(6, 1, 6, 1),
                    Child = new TextBlock { Text = tok, FontSize = 9.5, Foreground = _theme.PrimaryText }
                });
            }
            topRow.Children.Add(left);
            sp.Children.Add(topRow);

            sp.Children.Add(new TextBlock
            {
                Text = title,
                FontSize = 12,
                FontWeight = FontWeights.Medium,
                Foreground = _theme.PrimaryText,
                TextWrapping = TextWrapping.Wrap,
                Margin = new Thickness(0, 0, 0, 3)
            });
            if (!string.IsNullOrEmpty(taskTitle))
            {
                sp.Children.Add(new TextBlock
                {
                    Text = sessShort + " · " + taskTitle,
                    FontSize = 10.5,
                    Foreground = _theme.TertiaryText,
                    TextTrimming = TextTrimming.CharacterEllipsis
                });
            }
            return MakeCard(sp, new Thickness(10), delegate { OpenDetailView(kind, subj, ws); });
        }

        private UIElement BuildSubHeader(string title, string backLabel, Action onBack, UIElement rightAction)
        {
            DockPanel bar = new DockPanel { Margin = new Thickness(0, 0, 0, 8) };
            Border back = MakePillButton("‹ " + backLabel, null, null, null, "返回", onBack);
            DockPanel.SetDock(back, Dock.Left);
            bar.Children.Add(back);
            if (rightAction != null)
            {
                DockPanel.SetDock(rightAction, Dock.Right);
                bar.Children.Add(rightAction);
            }
            bar.Children.Add(new TextBlock
            {
                Text = title,
                FontSize = 13,
                FontWeight = FontWeights.SemiBold,
                Foreground = _theme.PrimaryText,
                HorizontalAlignment = HorizontalAlignment.Center,
                VerticalAlignment = VerticalAlignment.Center
            });
            return bar;
        }

        private UIElement BuildDetailView()
        {
            DockPanel root = new DockPanel { LastChildFill = true };
            UIElement copyBtn = null;
            if (_detailData != null)
            {
                string md = JsonHelpers.Str(_detailData, "copy_markdown", "");
                if (!string.IsNullOrEmpty(md))
                {
                    copyBtn = MakePillButton("复制", null, null, null, "复制完整 Markdown", delegate
                    {
                        try { Clipboard.SetText(md); ShowToast("已复制到剪贴板"); } catch { }
                    });
                }
            }
            UIElement header = BuildSubHeader("知识详情", "返回", BackFromDetail, copyBtn);
            DockPanel.SetDock(header, Dock.Top);
            root.Children.Add(header);

            if (_detailData == null)
            {
                root.Children.Add(BuildEmptyState(_detailReadFailed ? "读取最新详情失败，请返回列表重试" : "正在读取完整知识经验…", ""));
                return root;
            }

            ScrollViewer scroll = new ScrollViewer { VerticalScrollBarVisibility = ScrollBarVisibility.Auto };
            StackPanel sp = new StackPanel();
            Dictionary<string, object> reading = JsonHelpers.Dict(_detailData, "reading");
            string kind = JsonHelpers.Str(_detailData, "kind", "memo");
            string integrity = JsonHelpers.Str(_detailData, "integrity_status", "PASS");

            StackPanel ov = new StackPanel();
            ov.Children.Add(new TextBlock
            {
                Text = JsonHelpers.Str(reading, "title", JsonHelpers.Str(_detailData, "title", "")),
                FontSize = 13.5,
                FontWeight = FontWeights.SemiBold,
                Foreground = _theme.PrimaryText,
                TextWrapping = TextWrapping.Wrap,
                Margin = new Thickness(0, 0, 0, 6)
            });
            StackPanel meta = new StackPanel { Orientation = Orientation.Horizontal, Margin = new Thickness(0, 0, 0, 5) };
            meta.Children.Add(MakeKindTag(kind));
            Brush dot = (integrity == "PASS" || integrity == "EXACT") ? _theme.OnlineDot : (integrity == "SOFT_DRIFT" ? _theme.GoldBrush : Brushes.IndianRed);
            meta.Children.Add(new Shapes.Ellipse { Width = 6, Height = 6, Fill = dot, Margin = new Thickness(4, 0, 5, 0), VerticalAlignment = VerticalAlignment.Center });
            meta.Children.Add(new TextBlock { Text = JsonHelpers.Str(_detailData, "integrity_label", ""), FontSize = 10.5, Foreground = _theme.SecondaryText, VerticalAlignment = VerticalAlignment.Center });
            ov.Children.Add(meta);
            string note = JsonHelpers.Str(reading, "note", "");
            if (!string.IsNullOrEmpty(note))
            {
                ov.Children.Add(new TextBlock { Text = note, FontSize = 11, Foreground = _theme.SecondaryText, TextWrapping = TextWrapping.Wrap });
            }
            string feedback = JsonHelpers.Str(reading, "feedback", "");
            if (kind == "memo" && JsonHelpers.Str(_detailData, "lifecycle", "") == "active" && !string.IsNullOrEmpty(feedback))
            {
                string memoId = JsonHelpers.Str(_detailData, "id", "");
                string memoWorkspace = JsonHelpers.Str(_detailData, "workspace", "");
                int memoVersion = JsonHelpers.Int(_detailData, "version", 0);
                ov.Children.Add(new TextBlock { Text = "反馈仅存本机。「需修正」会暂停复用，保留原文。", FontSize = 11,
                    Foreground = _theme.SecondaryText, TextWrapping = TextWrapping.Wrap, Margin = new Thickness(0, 6, 0, 4) });
                WrapPanel choices = new WrapPanel();
                string[] ratings = { "helpful", "not_applicable", "needs_correction" };
                string[] labels = { "有帮助", "不适用", "需修正" };
                for (int i = 0; i < ratings.Length; ++i)
                {
                    string rating = ratings[i];
                    bool selected = feedback == rating;
                    Action save = null;
                    if (!selected)
                        save = delegate { OpenDetailView("memo", memoId, memoWorkspace, rating, memoVersion); };
                    choices.Children.Add(MakePillButton(labels[i], null, selected ? "\u2713" : null,
                        _theme.AccentBrush, selected ? "当前反馈" : "保存到本机", save));
                }
                ov.Children.Add(choices);
            }
            sp.Children.Add(MakeCard(ov, new Thickness(11), null));

            // Token ledger
            Dictionary<string, object> tok = JsonHelpers.Dict(_detailData, "tokens");
            Dictionary<string, object> usage = JsonHelpers.Dict(_detailData, "usage");
            if (tok != null)
            {
                StackPanel tk = new StackPanel();
                tk.Children.Add(new TextBlock { Text = "Token 节省账本 · " + JsonHelpers.Str(tok, "basis_label", ""), FontSize = 10.5, FontWeight = FontWeights.SemiBold, Foreground = _theme.SecondaryText, Margin = new Thickness(0, 0, 0, 4) });
                tk.Children.Add(new TextBlock
                {
                    Text = string.Format("首次获取 ~{0} · 单次省 ~{1} · 累计命中 {2} 次 · 累计净省 ~{3}",
                        JsonHelpers.Str(tok, "acquisition_formatted", "0"),
                        JsonHelpers.Str(tok, "saved_per_hit_formatted", "0"),
                        JsonHelpers.Int(usage, "hit_count", 0),
                        JsonHelpers.Str(tok, "cumulative_saved_formatted", "0")),
                    FontSize = 11,
                    Foreground = _theme.PrimaryText,
                    TextWrapping = TextWrapping.Wrap
                });
                sp.Children.Add(MakeCard(tk, new Thickness(10), null));
            }

            // Reading guide / sections & steps
            List<Dictionary<string, object>> sections = JsonHelpers.DictList(reading, "guide");
            if (sections.Count == 0) sections = JsonHelpers.DictList(_detailData, "sections");
            else if (kind == "memo" || kind == "claim") sections.AddRange(JsonHelpers.DictList(reading, "supporting"));
            foreach (Dictionary<string, object> sec in sections)
            {
                StackPanel sb = new StackPanel();
                sb.Children.Add(new TextBlock
                {
                    Text = JsonHelpers.Str(sec, "label", JsonHelpers.Str(sec, "title", "")),
                    FontSize = 11,
                    FontWeight = FontWeights.SemiBold,
                    Foreground = _theme.SecondaryText,
                    Margin = new Thickness(0, 0, 0, 3)
                });
                string text = JsonHelpers.Str(sec, "body", JsonHelpers.Str(sec, "text", ""));
                if (!string.IsNullOrEmpty(text))
                {
                    sb.Children.Add(new TextBlock { Text = text, FontSize = 11.5, Foreground = _theme.PrimaryText, TextWrapping = TextWrapping.Wrap });
                }
                List<string> items = JsonHelpers.StrList(sec, "items");
                foreach (string line in items)
                {
                    sb.Children.Add(new TextBlock { Text = "• " + line, FontSize = 11, Foreground = _theme.PrimaryText, TextWrapping = TextWrapping.Wrap, Margin = new Thickness(0, 2, 0, 0) });
                }
                sp.Children.Add(MakeCard(sb, new Thickness(10), null));
            }

            List<string> steps = JsonHelpers.StrList(reading, "steps");
            if (steps.Count > 0)
            {
                StackPanel stepBox = new StackPanel();
                stepBox.Children.Add(new TextBlock { Text = "执行步骤", FontSize = 11, FontWeight = FontWeights.SemiBold, Foreground = _theme.SecondaryText, Margin = new Thickness(0, 0, 0, 3) });
                for (int idx = 0; idx < steps.Count; idx++)
                {
                    stepBox.Children.Add(new TextBlock { Text = (idx + 1) + ". " + steps[idx], FontSize = 11, Foreground = _theme.PrimaryText, TextWrapping = TextWrapping.Wrap, Margin = new Thickness(0, 2, 0, 0) });
                }
                sp.Children.Add(MakeCard(stepBox, new Thickness(10), null));
            }

            string review = JsonHelpers.Str(reading, "ask", "");
            if ((kind == "memo" || kind == "claim") && !string.IsNullOrEmpty(review))
            {
                sp.Children.Add(MakePillButton("复制复核请求给 Agent", null, null, null, "只复制，不发送或执行", delegate
                {
                    try { Clipboard.SetText(review); ShowToast("已复制到剪贴板"); }
                    catch { ShowToast("复制失败，请重试"); }
                }));
            }

            // Source anchors
            List<Dictionary<string, object>> anchors = JsonHelpers.DictList(_detailData, "anchors");
            if (anchors.Count > 0)
            {
                StackPanel ab = new StackPanel();
                ab.Children.Add(new TextBlock { Text = "源码锚点（点击在 VS Code 中打开）", FontSize = 11, FontWeight = FontWeights.SemiBold, Foreground = _theme.SecondaryText, Margin = new Thickness(0, 0, 0, 4) });
                foreach (Dictionary<string, object> a in anchors)
                {
                    string rel = JsonHelpers.Str(a, "path", "");
                    string abs = JsonHelpers.Str(a, "full_path", JsonHelpers.Str(a, "abs_path", ""));
                    string st = JsonHelpers.Str(a, "status_label", "");
                    TextBlock link = new TextBlock
                    {
                        Text = rel + " [" + st + "]",
                        FontSize = 10.5,
                        Foreground = _theme.AccentBrush,
                        Cursor = Cursors.Hand,
                        TextWrapping = TextWrapping.Wrap,
                        Margin = new Thickness(0, 2, 0, 2)
                    };
                    link.MouseLeftButtonUp += delegate { if (!string.IsNullOrEmpty(abs)) OpenInVSCode(abs); };
                    ab.Children.Add(link);
                }
                sp.Children.Add(MakeCard(ab, new Thickness(10), null));
            }

            scroll.Content = sp;
            root.Children.Add(scroll);
            return root;
        }

        private UIElement BuildHitsView()
        {
            DockPanel root = new DockPanel { LastChildFill = true };
            UIElement copyBtn = null;
            if (_hitsReport != null)
            {
                string md = JsonHelpers.Str(_hitsReport, "copy_markdown", "");
                if (!string.IsNullOrEmpty(md))
                {
                    copyBtn = MakePillButton("复制报告", null, null, null, "复制 24h 命中报告", delegate
                    {
                        try { Clipboard.SetText(md); ShowToast("已复制 24h 命中报告"); } catch { }
                    });
                }
            }
            UIElement header = BuildSubHeader("24h 知识命中明细", "返回概览", delegate { _screen = "overview"; RenderAll(); }, copyBtn);
            DockPanel.SetDock(header, Dock.Top);
            root.Children.Add(header);

            if (_hitsReport == null)
            {
                root.Children.Add(BuildEmptyState("正在汇总 24h 命中明细…", ""));
                return root;
            }

            StackPanel top = new StackPanel { Margin = new Thickness(0, 0, 0, 6) };
            WrapPanel chips = new WrapPanel { Margin = new Thickness(0, 0, 0, 6) };
            chips.Children.Add(MakePillButton("24h 命中 " + JsonHelpers.Int(_hitsReport, "window_hits", 0) + " 次", null, null, null, null, null));
            chips.Children.Add(MakePillButton("净省 ~" + JsonHelpers.Str(_hitsReport, "window_saved_formatted", "0"), null, null, null, null, null));
            chips.Children.Add(MakePillButton("回报 " + JsonHelpers.Double(_hitsReport, "roi_multiple", 0.0).ToString("0.0") + "×", null, null, null, null, null));
            top.Children.Add(chips);

            List<Dictionary<string, object>> events = JsonHelpers.DictList(_hitsReport, "events");
            List<Dictionary<string, object>> topItems = JsonHelpers.DictList(_hitsReport, "top_items");
            top.Children.Add(BuildSegmentedBar(
                "逐条命中明细 (" + events.Count + ")",
                "高频经验排行 (" + topItems.Count + ")",
                _hitsTab,
                delegate(int idx) { _hitsTab = idx; RenderAll(); }));
            DockPanel.SetDock(top, Dock.Top);
            root.Children.Add(top);

            ScrollViewer scroll = new ScrollViewer { VerticalScrollBarVisibility = ScrollBarVisibility.Auto };
            StackPanel list = new StackPanel();
            if (_hitsTab == 0)
            {
                List<Dictionary<string, object>> source = events.Count > 0 ? events : JsonHelpers.DictList(_hitsReport, "recent_fallback_events");
                if (source.Count == 0)
                {
                    list.Children.Add(BuildEmptyState("暂无命中记录", "会话命中本地知识后将自动展示在这里。"));
                }
                else
                {
                    foreach (Dictionary<string, object> ev in source)
                    {
                        string k = JsonHelpers.Str(ev, "kind", "memo");
                        string subj = JsonHelpers.Str(ev, "subject", "");
                        string ws = JsonHelpers.Str(ev, "workspace", "");
                        StackPanel card = new StackPanel();
                        StackPanel row1 = new StackPanel { Orientation = Orientation.Horizontal, Margin = new Thickness(0, 0, 0, 4) };
                        row1.Children.Add(new TextBlock { Text = JsonHelpers.Str(ev, "local_time", "") + " (" + JsonHelpers.Str(ev, "time_ago", "") + ") ", FontSize = 10, Foreground = _theme.TertiaryText, VerticalAlignment = VerticalAlignment.Center });
                        row1.Children.Add(MakeKindTag(k));
                        row1.Children.Add(new TextBlock { Text = "省 ~" + JsonHelpers.Str(ev, "saved_formatted", "0"), FontSize = 10, FontWeight = FontWeights.SemiBold, Foreground = _theme.PrimaryText, VerticalAlignment = VerticalAlignment.Center });
                        card.Children.Add(row1);
                        card.Children.Add(new TextBlock { Text = JsonHelpers.Str(ev, "title", ""), FontSize = 11.5, FontWeight = FontWeights.Medium, Foreground = _theme.PrimaryText, TextWrapping = TextWrapping.Wrap });
                        list.Children.Add(MakeCard(card, new Thickness(9), delegate { OpenDetailView(k, subj, ws); }));
                    }
                }
            }
            else
            {
                int rank = 1;
                foreach (Dictionary<string, object> ti in topItems)
                {
                    string k = JsonHelpers.Str(ti, "kind", "memo");
                    string subj = JsonHelpers.Str(ti, "subject", "");
                    string ws = JsonHelpers.Str(ti, "workspace", "");
                    StackPanel card = new StackPanel();
                    StackPanel row1 = new StackPanel { Orientation = Orientation.Horizontal, Margin = new Thickness(0, 0, 0, 4) };
                    row1.Children.Add(new TextBlock { Text = "#" + rank + " ", FontSize = 11, FontWeight = FontWeights.Bold, Foreground = _theme.SecondaryText, VerticalAlignment = VerticalAlignment.Center });
                    row1.Children.Add(MakeKindTag(k));
                    row1.Children.Add(new TextBlock { Text = "命中 " + JsonHelpers.Int(ti, "hit_count", 0) + " 次 · 省 ~" + JsonHelpers.Str(ti, "window_saved_formatted", "0"), FontSize = 10, Foreground = _theme.PrimaryText, VerticalAlignment = VerticalAlignment.Center });
                    card.Children.Add(row1);
                    card.Children.Add(new TextBlock { Text = JsonHelpers.Str(ti, "title", ""), FontSize = 11.5, FontWeight = FontWeights.Medium, Foreground = _theme.PrimaryText, TextWrapping = TextWrapping.Wrap });
                    list.Children.Add(MakeCard(card, new Thickness(9), delegate { OpenDetailView(k, subj, ws); }));
                    rank++;
                }
            }
            scroll.Content = list;
            root.Children.Add(scroll);
            return root;
        }

        private static string FormatDurationMs(long ms)
        {
            string sign = ms < 0 ? "-" : "";
            double sec = Math.Abs((double)ms) / 1000.0;
            if (sec < 60.0) return sign + Math.Round(sec).ToString("0") + "秒";
            if (sec < 3600.0) return sign + (sec / 60.0).ToString("0.0") + "分";
            return sign + (sec / 3600.0).ToString("0.0") + "小时";
        }

        private UIElement BuildTimeView()
        {
            DockPanel root = new DockPanel { LastChildFill = true };
            UIElement header = BuildSubHeader("排查耗时对比", "返回概览", delegate { _screen = "overview"; RenderAll(); }, null);
            DockPanel.SetDock(header, Dock.Top);
            root.Children.Add(header);

            if (_timeReport == null)
            {
                root.Children.Add(BuildEmptyState("正在读取排查耗时账本…", ""));
                return root;
            }
            ScrollViewer scroll = new ScrollViewer { VerticalScrollBarVisibility = ScrollBarVisibility.Auto };
            StackPanel list = new StackPanel();
            List<Dictionary<string, object>> records = JsonHelpers.DictList(_timeReport, "records");
            if (records.Count == 0)
            {
                list.Children.Add(BuildEmptyState("尚无已完成的经验复用排查记录", "会话通过 Hook 命中经验并完成回合后将自动统计。"));
            }
            else
            {
                foreach (Dictionary<string, object> rec in records)
                {
                    string k = JsonHelpers.Str(rec, "kind", "memo");
                    string subj = JsonHelpers.Str(rec, "subject", "");
                    string ws = JsonHelpers.Str(rec, "workspace", "");
                    string netLabel = (rec.ContainsKey("net_ms") && rec["net_ms"] != null)
                        ? ("净省 " + FormatDurationMs(JsonHelpers.Long(rec, "net_ms", 0)))
                        : ("耗时 " + FormatDurationMs(JsonHelpers.Long(rec, "active_ms", 0)));
                    StackPanel card = new StackPanel();
                    StackPanel top = new StackPanel { Orientation = Orientation.Horizontal, Margin = new Thickness(0, 0, 0, 4) };
                    top.Children.Add(MakeKindTag(k));
                    top.Children.Add(new TextBlock { Text = netLabel, FontSize = 10.5, FontWeight = FontWeights.SemiBold, Foreground = _theme.PrimaryText, VerticalAlignment = VerticalAlignment.Center });
                    card.Children.Add(top);
                    card.Children.Add(new TextBlock { Text = JsonHelpers.Str(rec, "title", subj), FontSize = 11.5, Foreground = _theme.PrimaryText, TextWrapping = TextWrapping.Wrap });
                    list.Children.Add(MakeCard(card, new Thickness(9), delegate { OpenDetailView(k, subj, ws); }));
                }
            }
            scroll.Content = list;
            root.Children.Add(scroll);
            return root;
        }

        // What We Learned. Reading never runs a model or opens a page in the background.
        private void BackFromDetail()
        {
            _screen = _previousScreen;
            if (_screen == "learning" && _learningDirty) OpenLearningHome(_learningWorkspace, _learningDays);
            else RenderAll();
        }

        private void OpenLearningHome(string workspace, int days)
        {
            int request = ++_learningRequest;
            var available = JsonHelpers.DictList(_snapshot, "workspaces");
            if (!available.Exists(delegate(Dictionary<string, object> row) { return JsonHelpers.Str(row, "id", "") == workspace; }))
                workspace = available.Count > 0 ? JsonHelpers.Str(available[0], "id", "") : "";
            if (_screen != "learning" || _learningWorkspace != workspace || _learningDays != days)
            {
                _learningTopic = _expandedReview = _reviewReplyKey = _reviewReply = "";
                _editReviewKey = _editReviewAction = _editReviewText = "";
            }
            _learningDirty = false;
            _screen = "learning";
            _learningWorkspace = workspace;
            _learningDays = days;
            _learningReport = null;
            _learningFailed = false;
            RenderAll();
            if (string.IsNullOrEmpty(workspace)) return;
            RunBackground(delegate
            {
                Dictionary<string, object> report = _cli.ExecuteJson("learning-home", "--workspace", workspace,
                    "--days", days.ToString());
                Dispatcher.BeginInvoke(new Action(delegate
                {
                    if (_screen != "learning" || request != _learningRequest) return;
                    _learningFailed = JsonHelpers.Str(report, "workspace", "") != workspace
                        || JsonHelpers.Int(report, "days", 0) != days || !report.ContainsKey("items");
                    _learningReport = _learningFailed ? null : report;
                    RenderAll();
                }));
            });
        }

        private void SetCaptureHints(string workspace, bool enabled)
        {
            if (_isBusy || workspace != _learningWorkspace) return;
            _isBusy = true;
            RunBackground(delegate
            {
                var result = _cli.ExecuteJson("capture-hints", enabled ? "enable" : "disable",
                    "--workspace", workspace, "--approve");
                Dispatcher.BeginInvoke(new Action(delegate
                {
                    _isBusy = false;
                    bool saved = JsonHelpers.Str(result, "workspace", "") == workspace &&
                        JsonHelpers.Str(result, "status", "") == (enabled ? "ENABLED" : "DISABLED");
                    ShowToast(saved ? (enabled ? "已开启本地收尾提醒" : "已关闭本地收尾提醒") : "请核对工作区授权后重试");
                    if (_screen == "learning" && workspace == _learningWorkspace) OpenLearningHome(workspace, _learningDays);
                }));
            });
        }

        private void OpenLearningPage()
        {
            if (_isBusy || string.IsNullOrEmpty(_learningWorkspace)) return;
            _isBusy = true;
            string workspace = _learningWorkspace;
            string days = _learningDays.ToString();
            RunBackground(delegate
            {
                Dictionary<string, object> result = _cli.ExecuteJson("learning-open", "--workspace", workspace, "--days", days);
                Dispatcher.BeginInvoke(new Action(delegate
                {
                    _isBusy = false;
                    bool opened = JsonHelpers.Bool(result, "opened", false) && JsonHelpers.Str(result, "workspace", "") == workspace;
                    ShowToast(opened ? "已打开本地学习页" : "未能打开学习页，请重试");
                }));
            });
        }

        private TextBlock LearningText(string text, double size, Brush brush, bool strong = false)
        {
            return new TextBlock { Text = text, FontSize = size, Foreground = brush,
                FontWeight = strong ? FontWeights.SemiBold : FontWeights.Normal,
                TextWrapping = TextWrapping.Wrap, Margin = new Thickness(0, 0, 0, 5) };
        }

        private UIElement LearningEntry(string primary, List<Dictionary<string, object>> workspaces)
        {
            Dictionary<string, object> today = JsonHelpers.Dict(_snapshot, "learning_today");
            string workspace = JsonHelpers.Str(today, "workspace", primary);
            if (string.IsNullOrEmpty(workspace) && workspaces.Count > 0) workspace = JsonHelpers.Str(workspaces[0], "id", "");
            string fallback = string.IsNullOrEmpty(workspace) ? "添加工作区，开始学习" : "今天还没有新经验，可查看近 7 天";
            string headline = JsonHelpers.Str(today, "headline", fallback);
            StackPanel body = new StackPanel();
            int pending = JsonHelpers.Int(today, "pending", 0);
            string notice = pending > 0 ? " · 待审 " + pending : "";
            body.Children.Add(LearningText("What We Learned · 今天 " + JsonHelpers.Int(today, "count", 0) + " 条" + notice + "  ›",
                11, _theme.AccentBrush, true));
            body.Children.Add(new TextBlock { Text = headline, ToolTip = headline, FontSize = 11.5,
                Foreground = _theme.PrimaryText, TextTrimming = TextTrimming.CharacterEllipsis });
            Border card = MakeCard(body, new Thickness(9, 7, 9, 7), delegate { OpenLearningHome(workspace, 1); });
            card.Focusable = true;
            System.Windows.Automation.AutomationProperties.SetName(card, "打开学习回顾，" + headline);
            card.KeyDown += delegate(object sender, KeyEventArgs e)
            {
                if (e.Key == Key.Return || e.Key == Key.Space) { e.Handled = true; OpenLearningHome(workspace, 1); }
            };
            return card;
        }

        private void AddLearningCard(StackPanel list, Dictionary<string, object> entry, bool insight,
                                     List<Dictionary<string, object>> sources)
        {
            StackPanel body = new StackPanel();
            string title = JsonHelpers.Str(entry, "title", "");
            bool model = JsonHelpers.Str(_learningReport, "mode", "local") == "model";
            bool held = JsonHelpers.Bool(entry, "needs_correction", false);
            string label = model ? "AI 推断，待验证" : "复盘提示 · 结合原始记录核实";
            if (!insight)
            {
                string basis = JsonHelpers.Str(entry, "basis", "");
                string attribution = held ? "待纠正 · 已暂停复用"
                    : basis == "inferred" ? "推断，待验证"
                    : JsonHelpers.Str(entry, "kind", "") == "claim" ? "当时的实测记录"
                    : basis == "observed" ? "作者观察" : "历史经验";
                label = JsonHelpers.Str(entry, "category", "") + " · " + attribution;
            }
            body.Children.Add(LearningText(label, 10.5, _theme.SecondaryText));
            body.Children.Add(LearningText(title, 13, _theme.PrimaryText, true));
            string why = JsonHelpers.Str(entry, "why", "");
            if (why.Length > 0) body.Children.Add(LearningText(why, 11.5, _theme.PrimaryText));
            string principle = JsonHelpers.Str(entry, "principle", "");
            if (insight) body.Children.Add(LearningText("可迁移的原理 · " + principle, 11.5, _theme.PrimaryText, true));
            string next = JsonHelpers.Str(entry, insight ? "try_next" : "takeaway", "");
            if (!held && next.Length > 0) body.Children.Add(LearningText("下次尝试 · " + next, 11.5, _theme.PrimaryText));
            WrapPanel actions = new WrapPanel();
            foreach (Dictionary<string, object> source in sources)
            {
                string sourceKind = JsonHelpers.Str(source, "kind", "");
                string sourceId = JsonHelpers.Str(source, "subject", "");
                string name = JsonHelpers.Str(source, "title", "");
                string caption = insight ? "依据 " + (sources.IndexOf(source) + 1) : "查看依据";
                actions.Children.Add(MakePillButton(caption, null, null, null, name,
                    delegate { OpenDetailView(sourceKind, sourceId, _learningWorkspace); }));
            }
            string question = JsonHelpers.Str(entry, "question", "");
            if (!held && question.Length > 0)
            {
                if (insight)
                {
                    string request = model ? "解释以下待验证的推断，并举出反例。" : "结合原始记录解释这条复盘提示的适用范围。";
                    question = "请围绕「" + title + "」" + request + "\n" + principle + "\n" + question;
                }
                actions.Children.Add(MakePillButton("复制追问给 Agent", null, null, null, question, delegate
                {
                    try { Clipboard.SetText(question); ShowToast("追问已复制，尚未发送"); }
                    catch { ShowToast("复制失败，请重试"); }
                }));
            }
            body.Children.Add(actions);
            list.Children.Add(MakeCard(body, new Thickness(11), null));
        }

        private void SubmitReview(Dictionary<string, object> report, Dictionary<string, object> card,
                                  string action, string input, string key)
        {
            if (_screen != "learning" || _isBusy || report != _learningReport) return;
            string workspace = JsonHelpers.Str(report, "workspace", "");
            int days = JsonHelpers.Int(report, "days", 0);
            string subject = JsonHelpers.Str(card, "id", "");
            string kind = JsonHelpers.Str(card, "kind", "");
            int version = JsonHelpers.Int(card, "version", 0);
            if (workspace != _learningWorkspace || days != _learningDays || subject.Length == 0 || version < 1) return;
            if (input != null && (string.IsNullOrWhiteSpace(input) || Encoding.UTF8.GetByteCount(input) > 12000))
            {
                ShowToast("请输入简短内容后再提交");
                return;
            }
            _isBusy = true;
            var args = new List<string> { "learning-action", "--workspace", workspace, "--kind", kind,
                "--id", subject, "--version", version.ToString(), "--action", action, "--approve" };
            if (input != null) args.Add("--value-stdin");
            RunBackground(delegate
            {
                var result = _cli.ExecuteWithInput(input, args.ToArray());
                bool ok = JsonHelpers.Str(result, "status", "") == "DONE";
                string message = ok ? JsonHelpers.Str(result, "message", "已保存") : "操作未完成。请核对最新版本、输入和权限。";
                Dispatcher.BeginInvoke(new Action(delegate
                {
                    _isBusy = false;
                    if (_screen != "learning" || workspace != _learningWorkspace || days != _learningDays) return;
                    _reviewReplyKey = key;
                    _reviewReply = message;
                    _expandedReview = key.Substring(0, key.LastIndexOf('|'));
                    if (ok) _editReviewKey = _editReviewAction = _editReviewText = "";
                    ShowToast(ok ? "已完成，正在更新学习记录" : message);
                    OpenLearningHome(workspace, days);
                }));
            });
        }

        private static Button ReviewButton(string caption, Action action)
        {
            Button button = new Button { Content = caption, FontSize = 11, Padding = new Thickness(7, 3, 7, 3),
                Margin = new Thickness(0, 0, 5, 5), MinHeight = 24 };
            button.Click += delegate { action(); };
            return button;
        }

        private void AddReviewCard(StackPanel list, Dictionary<string, object> report,
                                   Dictionary<string, object> card, string key)
        {
            string kind = JsonHelpers.Str(card, "kind", "");
            string identity = key.Substring(0, key.LastIndexOf('|'));
            string tag = kind == "episode" ? "待复核经验" : kind == "dream" ? "待复核讲解" : "学习与练习";
            StackPanel header = new StackPanel { MaxWidth = 340 };
            header.Children.Add(LearningText(tag, 10.5, _theme.SecondaryText));
            header.Children.Add(LearningText(JsonHelpers.Str(card, "title", ""), 12, _theme.PrimaryText, true));
            StackPanel body = new StackPanel { Margin = new Thickness(4, 4, 4, 0) };
            body.Children.Add(LearningText(JsonHelpers.Str(card, "body", ""), 11.5, _theme.PrimaryText));
            if (_reviewReplyKey == key && _reviewReply.Length > 0)
            {
                body.Children.Add(LearningText(_reviewReply, 11.5, _theme.AccentBrush));
                string reply = _reviewReply;
                body.Children.Add(ReviewButton("复制结果", delegate
                {
                    try { Clipboard.SetText(reply); ShowToast("已复制，尚未发送"); }
                    catch { ShowToast("复制失败，请重试"); }
                }));
            }
            WrapPanel actions = new WrapPanel();
            StackPanel editor = new StackPanel();
            body.Children.Add(actions);
            body.Children.Add(editor);
            foreach (var option in JsonHelpers.DictList(card, "actions"))
            {
                string action = JsonHelpers.Str(option, "action", "");
                string label = JsonHelpers.Str(option, "label", "");
                bool needsInput = JsonHelpers.Bool(option, "input", false);
                string initial = JsonHelpers.Str(option, "value", "");
                Action start = delegate
                {
                    if (_isBusy || _learningReport != report) return;
                    if (!needsInput && action != "publish" && action != "review" && action != "ignore"
                        && action != "keep_reply" && action != "drop_reply")
                    {
                        SubmitReview(report, card, action, null, key);
                        return;
                    }
                    actions.Visibility = Visibility.Collapsed;
                    editor.Children.Clear();
                    TextBox field = null;
                    if (needsInput)
                    {
                        if (_editReviewKey != key || _editReviewAction != action) _editReviewText = initial;
                        _editReviewKey = key;
                        _editReviewAction = action;
                        editor.Children.Add(LearningText(label, 11, _theme.PrimaryText));
                        string hint = action == "anchor" ? "工作区相对路径 # 精确源码声明，例如 core.py # class Core"
                            : (action == "module" || action == "mechanism") ? "使用简短标签，可包含文字、数字、点、下划线和连字符。"
                            : action == "ask_host" ? "提交后会交给已授权的宿主处理。请勿填写敏感内容。" : "";
                        if (hint.Length != 0) editor.Children.Add(LearningText(hint, 11, _theme.SecondaryText));
                        field = new TextBox { TextWrapping = TextWrapping.Wrap, AcceptsReturn = false,
                            MinLines = 2, MaxLines = 6, MaxLength = 12000, Padding = new Thickness(5),
                            VerticalScrollBarVisibility = ScrollBarVisibility.Auto, Margin = new Thickness(0, 0, 0, 6) };
                        field.Text = _editReviewText;
                        field.TextChanged += delegate
                        {
                            if (_learningReport == report && _editReviewKey == key && _editReviewAction == action)
                                _editReviewText = field.Text;
                        };
                        System.Windows.Automation.AutomationProperties.SetName(field, label);
                        editor.Children.Add(field);
                        field.Focus();
                    }
                    else
                    {
                        string prompt = action == "publish" ? "请核对上方原文。确认后，Agent 可在相关任务中使用这条长期经验。"
                            : action == "review" ? "请核对来源和原文。保存的讲解仍属于待验证推断。"
                            : action == "keep_reply" ? "确认将这条回答保留到本地学习记录？"
                            : action == "drop_reply" ? "确认丢弃这条回答？" : "确认忽略当前版本？";
                        editor.Children.Add(LearningText(prompt, 11.5, _theme.SecondaryText));
                    }
                    WrapPanel confirm = new WrapPanel();
                    confirm.Children.Add(ReviewButton("取消", delegate
                    {
                        if (_editReviewKey == key) _editReviewKey = _editReviewAction = _editReviewText = "";
                        editor.Children.Clear();
                        actions.Visibility = Visibility.Visible;
                    }));
                    confirm.Children.Add(ReviewButton((needsInput ? "提交 · " : "确认 · ") + label,
                        delegate { SubmitReview(report, card, action, field == null ? null : field.Text.Trim(), key); }));
                    editor.Children.Add(confirm);
                };
                actions.Children.Add(ReviewButton(label, start));
                // Restore only an unsent text edit for this exact revision. Never replay an action.
                if (needsInput && _editReviewKey == key && _editReviewAction == action) start();
            }
            Expander review = new Expander { Header = header, Content = body, IsExpanded = _expandedReview == identity,
                HorizontalContentAlignment = HorizontalAlignment.Stretch, Foreground = _theme.PrimaryText };
            review.Expanded += delegate { _expandedReview = identity; };
            review.Collapsed += delegate { if (_expandedReview == identity) _expandedReview = ""; };
            list.Children.Add(MakeCard(review, new Thickness(9), null));
        }

        private void AddReviewArea(StackPanel list, List<Dictionary<string, object>> items)
        {
            var report = _learningReport;
            WrapPanel highlightLinks = new WrapPanel();
            foreach (string value in JsonHelpers.StrList(report, "highlights"))
            {
                int index;
                if (!int.TryParse(value, out index) || index < 0 || index >= items.Count) continue;
                var item = items[index];
                if (JsonHelpers.Bool(item, "needs_correction", false)) continue;
                string kind = JsonHelpers.Str(item, "kind", "");
                string subject = JsonHelpers.Str(item, "subject", "");
                string title = JsonHelpers.Str(item, "title", "");
                var button = ReviewButton(title, delegate { OpenDetailView(kind, subject, _learningWorkspace); });
                button.Content = new TextBlock { Text = title, TextWrapping = TextWrapping.Wrap, MaxWidth = 340 };
                highlightLinks.Children.Add(button);
                if (highlightLinks.Children.Count == 3) break;
            }
            if (highlightLinks.Children.Count > 0)
            {
                list.Children.Add(LearningText("值得复习", 11, _theme.SecondaryText, true));
                list.Children.Add(highlightLinks);
            }
            if (_learningDays == 7)
            {
                var changes = JsonHelpers.StrList(report, "weekly_changes");
                if (changes.Count > 0) list.Children.Add(LearningText("本周的变化", 11, _theme.SecondaryText, true));
                foreach (string change in changes) list.Children.Add(LearningText(change, 11.5, _theme.PrimaryText));
            }
            var cards = JsonHelpers.DictList(report, "review_cards");
            if (cards.Count > 0) list.Children.Add(LearningText("复核与练习 · " + cards.Count, 11, _theme.SecondaryText, true));
            bool shown = false;
            foreach (var card in cards)
            {
                string key = JsonHelpers.Str(card, "kind", "") + "|" + JsonHelpers.Str(card, "id", "")
                             + "|" + JsonHelpers.Int(card, "version", 0);
                if (_reviewReplyKey == key) shown = true;
                AddReviewCard(list, report, card, key);
            }
            if (!shown && _reviewReply.Length > 0) list.Children.Add(LearningText(_reviewReply, 11.5, _theme.SecondaryText));
        }

        private UIElement BuildLearningHome()
        {
            DockPanel root = new DockPanel { LastChildFill = true };
            StackPanel top = new StackPanel();
            DockPanel.SetDock(top, Dock.Top);
            root.Children.Add(top);
            UIElement page = null;
            if (_learningWorkspace.Length > 0)
                page = MakePillButton("学习页 ↗", null, null, null, "在浏览器中打开本地互动学习页", OpenLearningPage);
            top.Children.Add(BuildSubHeader("What We Learned", "返回概览", delegate { _screen = "overview"; RenderAll(); }, page));
            if (_learningWorkspace.Length == 0)
            {
                top.Children.Add(LearningText("选择工作区，开始记录你和 Agent 学到的经验。", 12, _theme.PrimaryText));
                top.Children.Add(MakePillButton("添加工作区", null, null, null, "工作区管理", delegate { _screen = "workspaces"; RenderAll(); }));
                return root;
            }
            ComboBox picker = new ComboBox { Margin = new Thickness(0, 0, 0, 6), ToolTip = "工作区" };
            foreach (var workspaceRow in JsonHelpers.DictList(_snapshot, "workspaces"))
                picker.Items.Add(JsonHelpers.Str(workspaceRow, "id", ""));
            picker.SelectedItem = _learningWorkspace;
            picker.SelectionChanged += delegate
            {
                string chosen = picker.SelectedItem as string;
                if (!string.IsNullOrEmpty(chosen) && chosen != _learningWorkspace) OpenLearningHome(chosen, _learningDays);
            };
            top.Children.Add(picker);
            top.Children.Add(BuildSegmentedBar("今天", "近 7 天", _learningDays == 1 ? 0 : 1,
                delegate(int index) { OpenLearningHome(_learningWorkspace, index == 0 ? 1 : 7); }));
            if (_learningReport == null)
            {
                if (_learningFailed)
                    top.Children.Add(MakePillButton("未能读取学习记录，点击重试", null, null, null, "重试",
                        delegate { OpenLearningHome(_learningWorkspace, _learningDays); }));
                else top.Children.Add(LearningText("正在读取工作区经验…", 11, _theme.SecondaryText));
                return root;
            }
            List<Dictionary<string, object>> items = JsonHelpers.DictList(_learningReport, "items");
            SortedSet<string> categories = new SortedSet<string>();
            foreach (var item in items) categories.Add(JsonHelpers.Str(item, "category", ""));
            WrapPanel topics = new WrapPanel { Margin = new Thickness(0, 5, 0, 1) };
            if (!categories.Contains(_learningTopic)) _learningTopic = "";
            categories.Add("");
            foreach (string category in categories)
            {
                string value = category;
                topics.Children.Add(MakePillButton(value.Length == 0 ? "全部主题" : value,
                    _learningTopic == value ? _theme.AccentBrush : null, null, null, "筛选主题",
                    delegate { _learningTopic = value; RenderAll(); }, true));
            }
            top.Children.Add(topics);
            StackPanel list = new StackPanel();
            string date = JsonHelpers.Str(_learningReport, "date", "");
            int total = JsonHelpers.Int(_learningReport, "count", items.Count);
            var matches = _learningTopic.Length == 0 ? items : items.FindAll(delegate(Dictionary<string, object> item)
                { return JsonHelpers.Str(item, "category", "") == _learningTopic; });
            list.Children.Add(LearningText(date + " · 显示 " + matches.Count + " / 共 " + total + " 条", 10.5, _theme.SecondaryText));
            list.Children.Add(LearningText(JsonHelpers.Str(_learningReport, "headline", ""), 14, _theme.PrimaryText, true));
            if (_learningTopic.Length == 0)
            {
                var dream = JsonHelpers.Dict(_learningReport, "dream_status");
                if (dream != null)
                {
                    StackPanel summary = new StackPanel();
                    summary.Children.Add(LearningText(JsonHelpers.Str(dream, "detail", ""), 11, _theme.PrimaryText, true));
                    summary.Children.Add(LearningText(JsonHelpers.Str(dream, "next_step", ""), 10.5, _theme.SecondaryText));
                    if (JsonHelpers.Bool(dream, "authorized", false) && JsonHelpers.Str(dream, "host", "") == "none")
                    {
                        bool enabled = JsonHelpers.Bool(dream, "local_hints", false);
                        string selected = _learningWorkspace;
                        summary.Children.Add(ReviewButton(enabled ? "关闭本地收尾提醒" : "开启本地收尾提醒",
                            delegate { SetCaptureHints(selected, !enabled); }));
                    }
                    list.Children.Add(MakeCard(summary, new Thickness(9), null));
                }
                AddReviewArea(list, items);
            }
            foreach (var insight in JsonHelpers.DictList(_learningReport, "insights"))
            {
                var sources = new List<Dictionary<string, object>>();
                var indexes = JsonHelpers.StrList(insight, "sources");
                foreach (string index in indexes)
                {
                    int pos;
                    if (int.TryParse(index, out pos) && pos >= 0 && pos < items.Count) sources.Add(items[pos]);
                }
                if (sources.Count == 0 || sources.Count != indexes.Count || sources.Exists(
                    delegate(Dictionary<string, object> source) { return JsonHelpers.Bool(source, "needs_correction", false); })) continue;
                if (_learningTopic.Length == 0 || sources.Exists(delegate(Dictionary<string, object> item)
                        { return JsonHelpers.Str(item, "category", "") == _learningTopic; }))
                    AddLearningCard(list, insight, true, sources);
            }
            if (items.Count == 0 && JsonHelpers.DictList(_learningReport, "review_cards").Count == 0)
            {
                string empty = _learningDays == 1 ? "今天还没有可复习的经验。切换到近 7 天，看看此前的收获。"
                    : "本周尚无经验。发布经验或完成本地验证后，可以在这里复习。";
                list.Children.Add(BuildEmptyState(empty, ""));
            }
            foreach (var item in matches)
                AddLearningCard(list, item, false, new List<Dictionary<string, object>> { item });
            root.Children.Add(new ScrollViewer { Content = list, VerticalScrollBarVisibility = ScrollBarVisibility.Auto,
                                                  HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled });
            return root;
        }

        private UIElement BuildCatalogView()
        {
            DockPanel root = new DockPanel { LastChildFill = true };
            StackPanel top = new StackPanel();
            top.Children.Add(BuildSubHeader("全部知识", "返回概览", delegate { _screen = "overview"; RenderAll(); }, null));

            WrapPanel tabs = new WrapPanel { Margin = new Thickness(0, 0, 0, 6) };
            tabs.Children.Add(MakePillButton("经验", _catalogKind == "memo" ? _theme.AccentBrush : null, null, null, "可复用的规则与避坑经验", delegate { OpenCatalogView("memo"); }));
            tabs.Children.Add(MakePillButton("已验证流程", _catalogKind == "solution" ? _theme.AccentBrush : null, null, null, "零模型 P/R/Q 机器任务", delegate { OpenCatalogView("solution"); }));
            tabs.Children.Add(MakePillButton("证据", _catalogKind == "claim" ? _theme.AccentBrush : null, null, null, "不可变实证断言", delegate { OpenCatalogView("claim"); }));
            top.Children.Add(tabs);

            if (_catalogKind == "memo")
            {
                WrapPanel periods = new WrapPanel { Margin = new Thickness(0, 0, 0, 6) };
                foreach (int period in new int[] { 0, 1, 7 })
                {
                    int days = period;
                    string label = days == 0 ? "全部经验" : days == 1 ? "近 24 小时" : "近 7 天";
                    periods.Children.Add(MakePillButton(label, _catalogDays == days ? _theme.AccentBrush : null,
                        null, null, "学习回顾", delegate { OpenCatalogView("memo", days); }));
                }
                top.Children.Add(periods);
            }
            TextBox search = new TextBox
            {
                Text = _catalogQuery,
                FontSize = 11.5,
                Padding = new Thickness(6, 4, 6, 4),
                Margin = new Thickness(0, 0, 0, 6)
            };
            search.TextChanged += delegate
            {
                _catalogQuery = search.Text;
                RenderCatalogItems(root);
            };
            top.Children.Add(search);
            DockPanel.SetDock(top, Dock.Top);
            root.Children.Add(top);

            ScrollViewer scroll = new ScrollViewer { Name = "CatalogScroll", VerticalScrollBarVisibility = ScrollBarVisibility.Auto };
            root.Children.Add(scroll);
            PopulateCatalogScroll(scroll);
            return root;
        }

        private void RenderCatalogItems(DockPanel root)
        {
            foreach (UIElement el in root.Children)
            {
                ScrollViewer sv = el as ScrollViewer;
                if (sv != null)
                {
                    PopulateCatalogScroll(sv);
                    break;
                }
            }
        }

        private void PopulateCatalogScroll(ScrollViewer scroll)
        {
            if (_catalogData == null)
            {
                scroll.Content = BuildEmptyState("正在读取知识目录…", "");
                return;
            }
            List<Dictionary<string, object>> items = JsonHelpers.DictList(_catalogData, "items");
            string needle = (_catalogQuery ?? "").Trim().ToLowerInvariant();
            StackPanel list = new StackPanel();
            int matched = 0;
            foreach (Dictionary<string, object> item in items)
            {
                string title = JsonHelpers.Str(item, "display_title", JsonHelpers.Str(item, "title", ""));
                string preview = JsonHelpers.Str(item, "preview", "");
                string ws = JsonHelpers.Str(item, "workspace", "");
                string subj = JsonHelpers.Str(item, "subject", "");
                if (!string.IsNullOrEmpty(needle))
                {
                    string hay = (title + " " + preview + " " + ws + " " + subj).ToLowerInvariant();
                    if (!hay.Contains(needle)) continue;
                }
                matched++;
                StackPanel card = new StackPanel();
                StackPanel row1 = new StackPanel { Orientation = Orientation.Horizontal, Margin = new Thickness(0, 0, 0, 3) };
                string itemKind = JsonHelpers.Str(item, "kind", _catalogKind);
                row1.Children.Add(MakeKindTag(itemKind));
                row1.Children.Add(new TextBlock { Text = ws, FontSize = 10, Foreground = _theme.TertiaryText, VerticalAlignment = VerticalAlignment.Center });
                card.Children.Add(row1);
                card.Children.Add(new TextBlock { Text = title, FontSize = 11.5, FontWeight = FontWeights.Medium, Foreground = _theme.PrimaryText, TextWrapping = TextWrapping.Wrap });
                if (!string.IsNullOrEmpty(preview))
                {
                    card.Children.Add(new TextBlock { Text = preview, FontSize = 10.5, Foreground = _theme.SecondaryText, TextWrapping = TextWrapping.Wrap, Margin = new Thickness(0, 2, 0, 0) });
                }
                list.Children.Add(MakeCard(card, new Thickness(9), delegate { OpenDetailView(itemKind, subj, ws); }));
            }
            if (matched == 0)
            {
                list.Children.Add(BuildEmptyState(items.Count == 0 ? "当前分类暂无条目" : "没有匹配的条目", ""));
            }
            scroll.Content = list;
        }

        private UIElement BuildTeamsView()
        {
            DockPanel root = new DockPanel { LastChildFill = true };
            UIElement header = BuildSubHeader("Teams 远程接力", "返回概览", delegate { _screen = "overview"; RenderAll(); }, null);
            DockPanel.SetDock(header, Dock.Top);
            root.Children.Add(header);

            Dictionary<string, object> host = JsonHelpers.Dict(_snapshot, "host");
            bool paused = JsonHelpers.Bool(host, "teams_paused_private_ip", false);
            bool allowPrivate = JsonHelpers.Bool(host, "teams_allow_private_network", false);
            bool connected = !paused && JsonHelpers.Bool(host, "teams_connected", false);
            string localIp = JsonHelpers.Str(host, "teams_local_ip", "路由器内网");

            StackPanel body = new StackPanel();
            StackPanel card = new StackPanel();
            card.Children.Add(new TextBlock
            {
                Text = paused ? "内网无公网 IP · 已自动暂停" : (connected ? "Teams 远程接力已打通" : "本机尚未打通 Teams 远程接力"),
                FontSize = 13,
                FontWeight = FontWeights.SemiBold,
                Foreground = _theme.PrimaryText,
                Margin = new Thickness(0, 0, 0, 5)
            });
            card.Children.Add(new TextBlock
            {
                Text = paused
                    ? ("检测到本机当前为内网地址（" + localIp + "），已自动暂停 Teams 轮询避免触发 VPN 隧道风暴。可按需临时强制开启。")
                    : "通过 Win32 锁屏与空闲时间感知，当你在电脑前操作时自动静默；离开或锁屏后自动将决策卡与续跑接力推送到手机 Teams。",
                FontSize = 11,
                Foreground = _theme.SecondaryText,
                TextWrapping = TextWrapping.Wrap,
                Margin = new Thickness(0, 0, 0, 8)
            });
            if (paused || allowPrivate)
            {
                card.Children.Add(MakePillButton(
                    allowPrivate ? "恢复内网自动保护" : "临时强制开启 Teams 接力",
                    null, null, null, null,
                    delegate { RunSetTeamsPrivateNetwork(!allowPrivate); }));
            }
            body.Children.Add(MakeCard(card, new Thickness(12), null));
            root.Children.Add(body);
            return root;
        }

        private UIElement BuildDreamView()
        {
            DockPanel root = new DockPanel { LastChildFill = true };
            UIElement header = BuildSubHeader("空闲自动整理", "返回概览", delegate { _screen = "overview"; RenderAll(); }, null);
            DockPanel.SetDock(header, Dock.Top);
            root.Children.Add(header);

            Dictionary<string, object> host = JsonHelpers.Dict(_snapshot, "host");
            bool enabled = JsonHelpers.Bool(host, "auto_dream", false);
            string lastAgo = JsonHelpers.Str(host, "last_dream_ago", "尚无记录");
            List<string> authWs = JsonHelpers.StrList(host, "authorized_workspaces");

            StackPanel body = new StackPanel();
            StackPanel card = new StackPanel();
            card.Children.Add(new TextBlock
            {
                Text = enabled ? "已开启（🌙 点亮）" : "未开启",
                FontSize = 13,
                FontWeight = FontWeights.SemiBold,
                Foreground = _theme.PrimaryText,
                Margin = new Thickness(0, 0, 0, 5)
            });
            card.Children.Add(new TextBlock
            {
                Text = "Host 空闲满 10 分钟休眠前自动运行零模型离线巡检：刷新软漂移源码锚点、修复主题死链并同步排查耗时账本。",
                FontSize = 11,
                Foreground = _theme.SecondaryText,
                TextWrapping = TextWrapping.Wrap,
                Margin = new Thickness(0, 0, 0, 8)
            });
            card.Children.Add(new TextBlock { Text = "最近一次整理：" + lastAgo, FontSize = 11, Foreground = _theme.PrimaryText, Margin = new Thickness(0, 0, 0, 2) });
            card.Children.Add(new TextBlock { Text = "生效工作区：" + (authWs.Count > 0 ? string.Join(" · ", authWs.ToArray()) : "暂无"), FontSize = 11, Foreground = _theme.PrimaryText, TextWrapping = TextWrapping.Wrap, Margin = new Thickness(0, 0, 0, 10) });

            WrapPanel actions = new WrapPanel();
            actions.Children.Add(MakePillButton(enabled ? "关闭自动整理" : "一键点亮开启", null, "\u263E", _theme.GoldBrush, null, delegate { RunSetAutoDream(!enabled); }));
            actions.Children.Add(MakePillButton("立即整理", null, null, null, null, delegate { RunDreamPass(); }));
            card.Children.Add(actions);

            body.Children.Add(MakeCard(card, new Thickness(12), null));
            root.Children.Add(body);
            return root;
        }

        private UIElement BuildWorkspacesView()
        {
            DockPanel root = new DockPanel { LastChildFill = true };
            UIElement addBtn = MakePillButton("+ 选择文件夹", null, null, null, "浏览并接入本地项目文件夹", delegate { PickAndAddWorkspace(); });
            UIElement header = BuildSubHeader("工作区管理", "返回概览", delegate { _screen = "overview"; RenderAll(); }, addBtn);
            DockPanel.SetDock(header, Dock.Top);
            root.Children.Add(header);

            ScrollViewer scroll = new ScrollViewer { VerticalScrollBarVisibility = ScrollBarVisibility.Auto };
            StackPanel sp = new StackPanel();

            Border dropZone = new Border
            {
                CornerRadius = new CornerRadius(12),
                Background = _theme.RecessedBackground,
                BorderBrush = _theme.AccentBrush,
                BorderThickness = new Thickness(1),
                Padding = new Thickness(12, 14, 12, 14),
                Margin = new Thickness(0, 0, 0, 8),
                Cursor = Cursors.Hand,
                Child = new TextBlock
                {
                    Text = "拖入文件夹或点击添加，聊天只会关联已接入的工作区\nNooMesh 将自动识别项目类型并点亮本地经验库",
                    FontSize = 11,
                    Foreground = _theme.SecondaryText,
                    TextAlignment = TextAlignment.Center,
                    TextWrapping = TextWrapping.Wrap
                }
            };
            dropZone.MouseLeftButtonUp += delegate { PickAndAddWorkspace(); };
            sp.Children.Add(dropZone);

            List<Dictionary<string, object>> workspaces = JsonHelpers.DictList(_snapshot, "workspaces");
            foreach (Dictionary<string, object> ws in workspaces)
            {
                string id = JsonHelpers.Str(ws, "id", "");
                string wsRoot = JsonHelpers.Str(ws, "root", "");
                string stackLabel = JsonHelpers.Str(ws, "stack_label", "");
                bool autoDiscovered = JsonHelpers.Bool(ws, "auto_discovered", false);
                int memos = JsonHelpers.Int(ws, "memos", 0);
                int claims = JsonHelpers.Int(ws, "claims", 0);
                int solutions = JsonHelpers.Int(ws, "solutions", 0);
                bool authorized = JsonHelpers.Bool(ws, "authorized", false);
                bool exists = JsonHelpers.Bool(ws, "exists", true);
                bool confirmingRemove = _pendingRemoveWorkspaceId == id;

                StackPanel card = new StackPanel();
                DockPanel r1 = new DockPanel { Margin = new Thickness(0, 0, 0, 3) };
                StackPanel actions = new StackPanel { Orientation = Orientation.Horizontal };
                TextBlock reveal = new TextBlock { Text = "打开目录 ›", FontSize = 10, Foreground = _theme.AccentBrush, Cursor = Cursors.Hand, Margin = new Thickness(0, 0, 8, 0) };
                reveal.MouseLeftButtonUp += delegate(object s, MouseButtonEventArgs e) { e.Handled = true; RevealInExplorer(wsRoot); };
                actions.Children.Add(reveal);
                TextBlock removeBtn = new TextBlock { Text = confirmingRemove ? "取消" : "移除", FontSize = 10, Foreground = confirmingRemove ? _theme.SecondaryText : _theme.DangerBrush, Cursor = Cursors.Hand };
                removeBtn.MouseLeftButtonUp += delegate(object s, MouseButtonEventArgs e)
                {
                    e.Handled = true;
                    _pendingRemoveWorkspaceId = confirmingRemove ? null : id;
                    RenderAll();
                };
                actions.Children.Add(removeBtn);
                DockPanel.SetDock(actions, Dock.Right);
                r1.Children.Add(actions);

                StackPanel titleRow = new StackPanel { Orientation = Orientation.Horizontal };
                titleRow.Children.Add(new TextBlock { Text = id, FontSize = 12, FontWeight = FontWeights.SemiBold, Foreground = _theme.PrimaryText });
                if (!string.IsNullOrEmpty(stackLabel))
                {
                    titleRow.Children.Add(new TextBlock { Text = " · " + stackLabel, FontSize = 10, Foreground = _theme.SecondaryText, VerticalAlignment = VerticalAlignment.Center });
                }
                if (autoDiscovered)
                {
                    titleRow.Children.Add(new TextBlock { Text = " · 自动点亮", FontSize = 10, Foreground = _theme.AccentBrush, VerticalAlignment = VerticalAlignment.Center });
                }
                r1.Children.Add(titleRow);
                card.Children.Add(r1);

                card.Children.Add(new TextBlock { Text = wsRoot, FontSize = 10, Foreground = _theme.TertiaryText, TextTrimming = TextTrimming.CharacterEllipsis, Margin = new Thickness(0, 0, 0, 5) });

                if (confirmingRemove)
                {
                    DockPanel confirmRow = new DockPanel();
                    TextBlock confirmAction = new TextBlock { Text = "确认移除", FontSize = 10, FontWeight = FontWeights.SemiBold, Foreground = _theme.DangerBrush, Cursor = Cursors.Hand };
                    confirmAction.MouseLeftButtonUp += delegate(object s, MouseButtonEventArgs e) { e.Handled = true; RunRemoveWorkspace(id); };
                    DockPanel.SetDock(confirmAction, Dock.Right);
                    confirmRow.Children.Add(confirmAction);
                    confirmRow.Children.Add(new TextBlock { Text = "将清理该工作区记录且不再自动加入（不删源码）", FontSize = 10, Foreground = _theme.DangerBrush, TextWrapping = TextWrapping.Wrap });
                    card.Children.Add(confirmRow);
                }
                else
                {
                    DockPanel r2 = new DockPanel();
                    TextBlock st = new TextBlock
                    {
                        Text = !exists ? "目录缺失" : (authorized ? "已点亮生效" : "未授权"),
                        FontSize = 10,
                        Foreground = !exists ? _theme.GoldBrush : (authorized ? _theme.OnlineDot : _theme.TertiaryText)
                    };
                    DockPanel.SetDock(st, Dock.Right);
                    r2.Children.Add(st);

                    StackPanel counts = new StackPanel { Orientation = Orientation.Horizontal };
                    counts.Children.Add(MakeCountLink("经验 " + memos, "memo"));
                    counts.Children.Add(new TextBlock { Text = " · ", FontSize = 10, Foreground = _theme.TertiaryText });
                    counts.Children.Add(MakeCountLink("实证 " + claims, "claim"));
                    counts.Children.Add(new TextBlock { Text = " · ", FontSize = 10, Foreground = _theme.TertiaryText });
                    counts.Children.Add(MakeCountLink("机器任务 " + solutions, "solution"));
                    r2.Children.Add(counts);
                    card.Children.Add(r2);
                }

                sp.Children.Add(MakeCard(card, new Thickness(10), null));
            }
            scroll.Content = sp;
            root.Children.Add(scroll);
            return root;
        }

        private TextBlock MakeCountLink(string text, string kind)
        {
            TextBlock tb = new TextBlock
            {
                Text = text,
                FontSize = 10,
                Foreground = _theme.SecondaryText,
                Cursor = Cursors.Hand,
                ToolTip = "点击查看定义"
            };
            tb.MouseEnter += delegate { tb.Foreground = _theme.PrimaryText; };
            tb.MouseLeave += delegate { tb.Foreground = _theme.SecondaryText; };
            tb.MouseLeftButtonUp += delegate(object s, MouseButtonEventArgs e)
            {
                e.Handled = true;
                ShowKindDefinition(kind);
            };
            return tb;
        }

        private void RenderFooter()
        {
            _footerHost.Children.Clear();
            if (!string.IsNullOrEmpty(_toastText))
            {
                _footerHost.Children.Add(new TextBlock
                {
                    Text = _toastText,
                    FontSize = 10.5,
                    Foreground = _theme.SecondaryText,
                    TextWrapping = TextWrapping.Wrap,
                    Margin = new Thickness(2, 4, 2, 4)
                });
            }
            _footerHost.Children.Add(new Border
            {
                Height = 1,
                Background = _theme.CardBorder,
                Margin = new Thickness(0, 4, 0, 7)
            });
            DockPanel bar = new DockPanel();
            StackPanel right = new StackPanel { Orientation = Orientation.Horizontal };
            right.Children.Add(MakePillButton("\u21BB", null, null, null, "刷新状态", delegate { RefreshSnapshotAsync(); if (_screen == "learning") OpenLearningHome(_learningWorkspace, _learningDays); }));
            right.Children.Add(MakePillButton(_isUpdating ? "更新中…" : "更新", null, null, null, "一键切换到 main 并更新到最新版本", delegate { RunUpdateToLatest(); }));
            DockPanel.SetDock(right, Dock.Right);
            bar.Children.Add(right);

            WrapPanel left = new WrapPanel();
            left.Children.Add(MakePillButton("门户", null, null, null, "在浏览器打开离线知识门户", delegate { RunOpenPortal(); }));
            left.Children.Add(MakePillButton("导出包", null, null, null, "导出 .noomesh 可共享经验包", delegate { RunExportBundle(); }));
            left.Children.Add(MakePillButton("导入包", null, null, null, "导入 .noomesh 经验包", delegate { PickAndImportBundle(); }));
            left.Children.Add(MakePillButton("整理", null, null, null, "运行零模型离线整理", delegate { RunDreamPass(); }));
            bar.Children.Add(left);
            _footerHost.Children.Add(bar);
        }

        private void RenderOverlay()
        {
            _overlayHost.Children.Clear();
            if (_inspectedKind == null)
            {
                _overlayHost.Visibility = Visibility.Collapsed;
                return;
            }
            _overlayHost.Visibility = Visibility.Visible;
            Border scrim = new Border { Background = _theme.ScrimBrush, CornerRadius = new CornerRadius(14) };
            scrim.MouseLeftButtonUp += delegate
            {
                _inspectedKind = null;
                RenderOverlay();
            };
            _overlayHost.Children.Add(scrim);

            KnowledgeKindInfo info = _inspectedKind;
            StackPanel card = new StackPanel();
            DockPanel head = new DockPanel { Margin = new Thickness(0, 0, 0, 8) };
            Border closeBtn = MakePillButton("×", null, null, null, "关闭定义说明 (Esc)", delegate
            {
                _inspectedKind = null;
                RenderOverlay();
            });
            DockPanel.SetDock(closeBtn, Dock.Right);
            head.Children.Add(closeBtn);

            StackPanel titleStack = new StackPanel();
            StackPanel row1 = new StackPanel { Orientation = Orientation.Horizontal };
            row1.Children.Add(new TextBlock { Text = info.Glyph + " " + info.Label, FontSize = 14, FontWeight = FontWeights.SemiBold, Foreground = _theme.PrimaryText, Margin = new Thickness(0, 0, 7, 0) });
            row1.Children.Add(new Border
            {
                CornerRadius = new CornerRadius(8),
                Background = _theme.RecessedBackground,
                Padding = new Thickness(6, 2, 6, 2),
                Child = new TextBlock { Text = info.PriorityNote, FontSize = 9.5, Foreground = _theme.SecondaryText }
            });
            titleStack.Children.Add(row1);
            titleStack.Children.Add(new TextBlock { Text = info.Subtitle, FontSize = 10, Foreground = _theme.TertiaryText, Margin = new Thickness(0, 2, 0, 0) });
            head.Children.Add(titleStack);
            card.Children.Add(head);

            card.Children.Add(new TextBlock
            {
                Text = info.Summary,
                FontSize = 11.5,
                Foreground = _theme.PrimaryText,
                TextWrapping = TextWrapping.Wrap,
                Margin = new Thickness(0, 0, 0, 8)
            });

            StackPanel detailBox = new StackPanel();
            foreach (KindDetailRow row in info.Details)
            {
                detailBox.Children.Add(new TextBlock { Text = row.Title, FontSize = 10, FontWeight = FontWeights.SemiBold, Foreground = _theme.SecondaryText, Margin = new Thickness(0, 2, 0, 1) });
                detailBox.Children.Add(new TextBlock { Text = row.Body, FontSize = 11, Foreground = _theme.PrimaryText, TextWrapping = TextWrapping.Wrap, Margin = new Thickness(0, 0, 0, 5) });
            }
            card.Children.Add(new Border
            {
                CornerRadius = new CornerRadius(10),
                Background = _theme.RecessedBackground,
                Padding = new Thickness(9, 7, 9, 4),
                Margin = new Thickness(0, 0, 0, 9),
                Child = detailBox
            });

            card.Children.Add(new TextBlock { Text = "点击切换对比其他标签", FontSize = 9.5, Foreground = _theme.TertiaryText, Margin = new Thickness(0, 0, 0, 4) });
            WrapPanel switcher = new WrapPanel();
            foreach (string kindId in KnowledgeKindInfo.OrderedKinds)
            {
                string target = kindId;
                KnowledgeKindInfo cand = KnowledgeKindInfo.From(target);
                bool active = (cand.Id == info.Id);
                switcher.Children.Add(MakePillButton(
                    cand.Label,
                    active ? _theme.AccentBrush : null,
                    cand.Glyph,
                    active ? _theme.PrimaryText : _theme.SecondaryText,
                    "查看「" + cand.Label + "」定义",
                    delegate { ShowKindDefinition(target); }));
            }
            card.Children.Add(switcher);

            Border modal = new Border
            {
                CornerRadius = new CornerRadius(16),
                Background = _theme.ModalBackground,
                BorderBrush = _theme.PanelBorder,
                BorderThickness = new Thickness(1),
                Padding = new Thickness(13),
                Margin = new Thickness(10),
                VerticalAlignment = VerticalAlignment.Center,
                Child = card,
                Effect = new DropShadowEffect { Color = Colors.Black, BlurRadius = 20, ShadowDepth = 6, Opacity = 0.35 }
            };
            modal.MouseLeftButtonUp += delegate(object s, MouseButtonEventArgs e) { e.Handled = true; };
            _overlayHost.Children.Add(modal);
        }
    }

    internal static class Program
    {
        private static FileStream _lockStream;
        private static WinForms.NotifyIcon _notifyIcon;
        private static DashboardWindow _window;

        [STAThread]
        public static int Main(string[] args)
        {
            RuntimeCLI cli = RuntimeCLI.Parse(args);
            if (cli.WaitPid > 0)
            {
                WaitForPreviousProcess(cli.WaitPid);
            }
            if (!AcquireInstanceLock(cli.HomePath))
            {
                return 0;
            }

            Application app = new Application { ShutdownMode = ShutdownMode.OnExplicitShutdown };
            try
            {
                bool lightTaskbar = NativeWin32.IsTaskbarLightTheme();
                _notifyIcon = new WinForms.NotifyIcon
                {
                    Icon = TrayIconFactory.CreateNooMeshIcon(lightTaskbar),
                    Text = "NooMesh · 本地知识实时状态",
                    Visible = true
                };

                _window = new DashboardWindow(
                    cli,
                    delegate { ShutdownCleanly(app, cli.HomePath); },
                    UpdateTrayTooltip);

                WinForms.ContextMenuStrip menu = new WinForms.ContextMenuStrip();
                menu.Items.Add("打开 NooMesh 面板", null, delegate { _window.Dispatcher.BeginInvoke(new Action(delegate { _window.ShowPanel(); })); });
                menu.Items.Add("刷新状态", null, delegate { _window.Dispatcher.BeginInvoke(new Action(delegate { _window.RefreshSnapshotAsync(); })); });
                menu.Items.Add("打开离线知识门户", null, delegate { _window.Dispatcher.BeginInvoke(new Action(delegate { _window.RunOpenPortal(); })); });
                menu.Items.Add("立即离线整理", null, delegate { _window.Dispatcher.BeginInvoke(new Action(delegate { _window.RunDreamPass(); })); });
                menu.Items.Add("检查更新", null, delegate { _window.Dispatcher.BeginInvoke(new Action(delegate { _window.RunUpdateToLatest(); })); });
                menu.Items.Add(new WinForms.ToolStripSeparator());
                menu.Items.Add("退出 NooMesh 托盘", null, delegate { _window.Dispatcher.BeginInvoke(new Action(delegate { ShutdownCleanly(app, cli.HomePath); })); });
                _notifyIcon.ContextMenuStrip = menu;

                _notifyIcon.MouseClick += delegate(object s, WinForms.MouseEventArgs e)
                {
                    if (e.Button == WinForms.MouseButtons.Left)
                    {
                        _window.Dispatcher.BeginInvoke(new Action(delegate { _window.TogglePanel(); }));
                    }
                };

                app.Run();
                return 0;
            }
            finally
            {
                ReleaseInstanceLock(cli.HomePath);
            }
        }

        private static void UpdateTrayTooltip(Dictionary<string, object> snap)
        {
            if (_notifyIcon == null || snap == null) return;
            Dictionary<string, object> totals = JsonHelpers.Dict(snap, "totals");
            Dictionary<string, object> gas = JsonHelpers.Dict(snap, "gas_gauge");
            int hits = JsonHelpers.Int(totals, "today_hits", 0);
            int active = JsonHelpers.Int(totals, "active_sessions", 0);
            string saved = JsonHelpers.Str(gas, "total_saved_formatted", "0");
            // Windows NotifyIcon.Text is capped at 63 chars on older builds / 127 chars on Win10+.
            string text = string.Format("NooMesh · 省~{0} · 24h命中{1} · 活跃{2}", saved, hits, active);
            if (text.Length > 63) text = text.Substring(0, 63);
            _notifyIcon.Text = text;
        }

        private static void WaitForPreviousProcess(int oldPid)
        {
            try
            {
                using (Process old = Process.GetProcessById(oldPid))
                {
                    old.WaitForExit(5000);
                }
            }
            catch
            {
            }
        }

        private static bool AcquireInstanceLock(string homePath)
        {
            try
            {
                Directory.CreateDirectory(homePath);
                string lockPath = Path.Combine(homePath, "menubar.lock");
                _lockStream = new FileStream(lockPath, FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.ReadWrite);
                _lockStream.Lock(0, 1);
                string pidPath = Path.Combine(homePath, "menubar.pid");
                File.WriteAllText(pidPath, Process.GetCurrentProcess().Id.ToString(), new UTF8Encoding(false));
                return true;
            }
            catch
            {
                if (_lockStream != null)
                {
                    try { _lockStream.Dispose(); } catch { }
                    _lockStream = null;
                }
                return false;
            }
        }

        private static void ReleaseInstanceLock(string homePath)
        {
            if (_notifyIcon != null)
            {
                try
                {
                    _notifyIcon.Visible = false;
                    _notifyIcon.Dispose();
                }
                catch { }
                _notifyIcon = null;
            }
            try
            {
                string pidPath = Path.Combine(homePath, "menubar.pid");
                if (File.Exists(pidPath)) File.Delete(pidPath);
            }
            catch { }
            if (_lockStream != null)
            {
                try { _lockStream.Unlock(0, 1); } catch { }
                try { _lockStream.Dispose(); } catch { }
                _lockStream = null;
            }
        }

        private static void ShutdownCleanly(Application app, string homePath)
        {
            ReleaseInstanceLock(homePath);
            try { app.Shutdown(); } catch { }
        }
    }
}
