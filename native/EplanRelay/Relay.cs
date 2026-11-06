// Shared Windows stdio helpers for the EPLAN relay.
using System;
using System.IO;
using System.Security.Cryptography;
using System.Text;
using System.Threading.Tasks;

namespace EplanRelay {
    public static class Relay {
        public static string IOPath(string path) {
            if (path.StartsWith(@"\\?\", StringComparison.Ordinal)) return path;
            string full = System.IO.Path.GetFullPath(path);
            // Keep ordinary short paths, including existing MSIX aliases, unchanged.
            if (full.Length < 248) return full;
            if (full.StartsWith(@"\\", StringComparison.Ordinal)) return @"\\?\UNC\" + full.Substring(2);
            return @"\\?\" + full;
        }
        public static string Digest(byte[] bytes) {
            using (SHA256 algorithm = SHA256.Create()) {
                return BitConverter.ToString(algorithm.ComputeHash(bytes)).Replace("-", "").ToLowerInvariant();
            }
        }
        public static string Quote(string value) {
            StringBuilder output = new StringBuilder("\"");
            int slashes = 0;
            foreach (char c in value) {
                if (c == '\\') { slashes++; continue; }
                if (c == '"') { output.Append('\\', slashes*2+1); output.Append(c); slashes=0; continue; }
                output.Append('\\', slashes); slashes=0; output.Append(c);
            }
            output.Append('\\', slashes*2); output.Append('"'); return output.ToString();
        }
        internal static async Task Copy(Stream source, Stream target) {
            byte[] buffer = new byte[8192];
            int count;
            while ((count = await source.ReadAsync(buffer, 0, buffer.Length).ConfigureAwait(false)) != 0) {
                await target.WriteAsync(buffer, 0, count).ConfigureAwait(false);
                await target.FlushAsync().ConfigureAwait(false);
            }
        }
        internal static void ObserveFault(Task task) {
            if (task.IsFaulted || task.IsCanceled) task.GetAwaiter().GetResult();
        }
    }
}
