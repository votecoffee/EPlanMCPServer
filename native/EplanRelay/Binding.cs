using System;
using System.Collections.Generic;
using System.IO;
using System.Security.Cryptography;
using System.Text;

namespace EplanRelay {
    internal sealed class Binding {
        internal List<Profile> Profiles;
        internal string Root, Python, State;
        internal bool IdleEnabled;
        internal string SelectionHash, ProfileHash;
        private readonly HashSet<string> directories = new HashSet<string>(StringComparer.OrdinalIgnoreCase);

        private void Ordinary(string path) {
            for (string member=path; member!=null; member=Path.GetDirectoryName(member)) {
                if (directories.Contains(member)) break;
                FileAttributes attributes=File.GetAttributes(Relay.IOPath(member));
                if ((attributes & FileAttributes.ReparsePoint)!=0) throw new IOException("Linked installation path");
                if ((attributes & FileAttributes.Directory)!=0) directories.Add(member);
            }
        }

        private void Check(string path,string expected) {
            Ordinary(path);
            using (var input=File.OpenRead(Relay.IOPath(path)))
            using (var sha=new SHA256Cng()) {
                string actual=BitConverter.ToString(sha.ComputeHash(input)).Replace("-","").ToLowerInvariant();
                if (actual!=expected) throw new IOException("Pinned bytes changed: "+path);
            }
        }

        private Json Load(string path,string expected,int limit) {
            Ordinary(path);
            using (var file=File.OpenRead(Relay.IOPath(path))) {
                if (file.Length>limit) throw new IOException("Pinned document exceeds its size bound");
                byte[] bytes=new byte[(int)file.Length];
                int offset=0;
                while(offset<bytes.Length) {
                    int n=file.Read(bytes,offset,bytes.Length-offset);
                    if(n==0) throw new EndOfStreamException();
                    offset+=n;
                }
                if(file.ReadByte()!=-1 || Relay.Digest(bytes)!=expected) throw new IOException("Pinned document changed");
                return Json.Parse(new UTF8Encoding(false,true).GetString(bytes));
            }
        }

        private void Closure(string root,Json files) {
            if(files.Fields==null || files.Fields.Count<1 || files.Fields.Count>15000) throw new IOException("Invalid closure size");
            var expected=new HashSet<string>(StringComparer.Ordinal) { "inventory.json" };
            foreach (var entry in files.Fields) {
                string name=entry.Key;
                if(name.Contains(":") || name.Contains("\\") || Path.IsPathRooted(name) || Array.IndexOf(name.Split('/'),"..")>=0 || !expected.Add(name)) throw new IOException("Invalid closure path");
                Check(Path.Combine(root,name.Replace('/','\\')),entry.Value.Text);
            }
            var pending=new Stack<string>();
            pending.Push(root);
            while(pending.Count>0) {
                foreach(string member in Directory.EnumerateFileSystemEntries(Relay.IOPath(pending.Pop()))) {
                    string path=member.StartsWith(@"\\?\") ? member.Substring(4) : member;
                    Ordinary(path);
                    if(Directory.Exists(Relay.IOPath(path))) pending.Push(path);
                    else if(!expected.Remove(path.Substring(root.Length+1).Replace('\\','/'))) throw new IOException("Unexpected closure member");
                }
            }
            if(expected.Count!=0) throw new IOException("Incomplete closure");
        }

        internal void Verify() {
            directories.Clear();
            Json selection=Load(Path.Combine(Root,@"launcher\current.json"),SelectionHash,65536);
            Python=selection.Get("interpreter").Text;
            string engine=Path.GetDirectoryName(Python);
            string snapshot=Path.Combine(Root,"runtimes",selection.Get("snapshot").Text);
            Check(Path.Combine(Root,"Start-Mcp.py"),selection.Get("entry_sha256").Text);
            Check(Python,selection.Get("interpreter_sha256").Text);
            Closure(engine,Load(Path.Combine(engine,"inventory.json"),selection.Get("engine_sha256").Text,4000000));
            Json inventory=Load(Path.Combine(snapshot,"inventory.json"),selection.Get("manifest_sha256").Text,4000000);
            Closure(snapshot,inventory.Get("files"));
            Json config=Load(Path.Combine(snapshot,"config.json"),inventory.Get("files").Get("config.json").Text,65536);
            State=config.Get("state_dir").Text;
            IdleEnabled=Pins.EnableIdle && config.Get("profile").Text=="direct-standalone-local-readers";
        }

        internal static int Main() {
            try {
                string dir=AppDomain.CurrentDomain.BaseDirectory;
                var binding=new Binding { Root=Pins.InstallRoot, SelectionHash=Pins.Selection, ProfileHash=Pins.Profile };
                SharedMetadataLease.BoundCurrentProcess();
                using(var lease=new FrontendLease()) {
                    Json p=binding.Load(Path.Combine(dir,"profile.json"),binding.ProfileHash,2000000);
                    binding.Profiles=new List<Profile>();
                    foreach(Json item in p.Items) binding.Profiles.Add(new Profile {
                        Protocol=item.Get("protocol").Text, Initialize=item.Get("initialize").Text,
                        Tools=item.Get("tools").Text, Resources=item.Get("resources").Text,
                        Templates=item.Get("templates").Text, Prompts=item.Get("prompts").Text
                    });
                    binding.Verify();
                    using(var admission=new SharedMetadataLease(binding.State))
                        return DiscoveryRelay.Run(binding.Python,new[]{ "-I","-B",Path.Combine(binding.Root,"Start-Mcp.py") },binding.Root,binding,lease);
                }
            } catch(Exception error) {
                Console.Error.WriteLine(error);
                return 1;
            }
        }
    }
}
