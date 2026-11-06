// Static discovery only. Live calls retain the existing Python session and admission.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Runtime.Serialization;
using System.Runtime.Serialization.Json;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;

namespace EplanRelay {
    // Keep opaque IDs as their original JSON token, including arbitrarily large integers.
    internal sealed class Json {
        internal string Raw, Text;
        internal Dictionary<string, Json> Fields;
        internal List<Json> Items;
        internal Json Get(string key) { Json value; return Fields != null && Fields.TryGetValue(key,out value) ? value : null; }
        internal string String { get { if (Text == null) throw new InvalidDataException("Expected JSON string."); return Text; } }
        internal string Id { get { return Text != null ? "s:"+Text : Raw == "-0" ? "n:0" : "n:"+Raw; } }
        internal string Canonical() {
            if (Fields != null) return "{"+String.Join(",",Fields.OrderBy(p=>p.Key,StringComparer.Ordinal).Select(p=>Quote(p.Key)+":"+p.Value.Canonical()).ToArray())+"}";
            if (Items != null) return "["+String.Join(",",Items.Select(p=>p.Canonical()).ToArray())+"]";
            return Text != null ? Quote(Text) : Raw;
        }
        internal static string Quote(string value) {
            using (MemoryStream s=new MemoryStream()) { new DataContractJsonSerializer(typeof(string)).WriteObject(s,value); return Encoding.UTF8.GetString(s.ToArray()); }
        }
        internal static Json Parse(string text) { int offset=0; Json value=Read(text,ref offset,0); Space(text,ref offset); if(offset!=text.Length) throw new InvalidDataException("Trailing JSON."); return value; }
        private static void Space(string s,ref int i) { while(i<s.Length && (s[i]==' ' || s[i]=='\r' || s[i]=='\n' || s[i]=='\t')) i++; }
        private static Json Read(string s,ref int i,int depth) {
            Space(s,ref i); if(depth>64 || i>=s.Length) throw new InvalidDataException("Invalid bounded JSON."); int start=i; Json v=new Json();
            if(s[i]=='{' || s[i]=='[') {
                bool objectValue=s[i++]=='{'; if(objectValue) v.Fields=new Dictionary<string,Json>(StringComparer.Ordinal); else v.Items=new List<Json>();
                Space(s,ref i); char end=objectValue ? '}' : ']';
                if(i<s.Length && s[i]!=end) while(true) {
                    if(objectValue) {
                        Json key=Read(s,ref i,depth+1); string name=key.String; Space(s,ref i);
                        if(i>=s.Length || s[i++]!=':' || v.Fields.ContainsKey(name)) throw new InvalidDataException("Invalid or duplicate JSON field.");
                        v.Fields.Add(name,Read(s,ref i,depth+1));
                    } else v.Items.Add(Read(s,ref i,depth+1));
                    Space(s,ref i); if(i>=s.Length || s[i]!=',') break; i++;
                }
                if(i>=s.Length || s[i++]!=end) throw new InvalidDataException("Unclosed JSON value.");
            } else if(s[i]=='"') {
                i++; bool done=false, escaped=false;
                while(i<s.Length) {
                    char c=s[i++]; if(c=='"') { done=true; break; }
                    if(c<32) throw new InvalidDataException("Control character in JSON.");
                    if(c=='\\') { escaped=true;
                        if(i>=s.Length) throw new InvalidDataException("Incomplete JSON escape."); char escape=s[i++];
                        if(escape=='u') { for(int k=0;k<4;k++) if(i>=s.Length || !Uri.IsHexDigit(s[i++])) throw new InvalidDataException("Invalid JSON escape."); }
                        else if("\"\\/bfnrt".IndexOf(escape)<0) throw new InvalidDataException("Invalid JSON escape.");
                    }
                }
                if(!done) throw new InvalidDataException("Unclosed JSON string.");
                if(!escaped) v.Text=s.Substring(start+1,i-start-2);
                else using(MemoryStream stream=new MemoryStream(Encoding.UTF8.GetBytes(s.Substring(start,i-start)))) v.Text=(string)new DataContractJsonSerializer(typeof(string)).ReadObject(stream);
            } else {
                while(i<s.Length && ",]} \r\n\t".IndexOf(s[i])<0) i++;
                string token=s.Substring(start,i-start);
                if(token!="true" && token!="false" && token!="null" && !Regex.IsMatch(token,@"^-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?$")) throw new InvalidDataException("Invalid JSON scalar.");
            }
            v.Raw=s.Substring(start,i-start); return v;
        }
    }

    internal sealed class Frame { internal byte[] Bytes; internal bool Complete; internal Json Json() { return Complete ? EplanRelay.Json.Parse(new UTF8Encoding(false,true).GetString(Bytes)) : null; } }
    internal sealed class Frames {
        private readonly Stream source;
        private readonly byte[] buffer=new byte[8192];
        private int offset,count;
        internal Frames(Stream source) { this.source=source; }
        internal async Task<Frame> Read() {
            using(MemoryStream line=new MemoryStream()) {
                while(true) {
                    if(offset==count) { count=await source.ReadAsync(buffer,0,buffer.Length).ConfigureAwait(false); offset=0; if(count==0) return line.Length==0 ? null : new Frame { Bytes=line.ToArray(),Complete=false }; }
                    int end=Array.IndexOf(buffer,(byte)10,offset,count-offset); int take=(end<0 ? count : end+1)-offset;
                    line.Write(buffer,offset,take); offset+=take;
                    if(end>=0 || line.Length>262144) return new Frame { Bytes=line.ToArray(),Complete=end>=0 };
                }
            }
        }
        internal async Task Drain(Stream target) {
            if(offset<count) { await target.WriteAsync(buffer,offset,count-offset).ConfigureAwait(false); await target.FlushAsync().ConfigureAwait(false); offset=count; }
            await Relay.Copy(source,target).ConfigureAwait(false);
        }
    }

    [DataContract] internal sealed class Profile {
        [DataMember(Name="protocol",IsRequired=true)] internal string Protocol;
        [DataMember(Name="initialize",IsRequired=true)] internal string Initialize;
        [DataMember(Name="tools",IsRequired=true)] internal string Tools;
        [DataMember(Name="resources",IsRequired=true)] internal string Resources;
        [DataMember(Name="templates",IsRequired=true)] internal string Templates;
        [DataMember(Name="prompts",IsRequired=true)] internal string Prompts;
        internal string Result(string method) {
            switch(method) { case "tools/list":return Tools; case "resources/list":return Resources; case "resources/templates/list":return Templates; case "prompts/list":return Prompts; case "ping":return "{}"; default:return null; }
        }
    }
    internal sealed class FrontendLease : IDisposable {
        [StructLayout(LayoutKind.Sequential)] private struct Basic { internal IntPtr Reserved,Peb,A,B,Pid,Parent; }
        [DllImport("ntdll.dll")] private static extern int NtQueryInformationProcess(IntPtr process,int info,out Basic value,int length,out int returned);
        [DllImport("kernel32.dll",SetLastError=true)] private static extern IntPtr OpenProcess(uint access,bool inherit,int pid);
        [DllImport("kernel32.dll",SetLastError=true)] private static extern bool GetProcessTimes(IntPtr process,out long created,out long exited,out long kernel,out long user);
        [DllImport("kernel32.dll",SetLastError=true)] private static extern uint WaitForSingleObject(IntPtr handle,uint milliseconds);
        [DllImport("kernel32.dll",SetLastError=true)] private static extern bool CloseHandle(IntPtr handle);
        private IntPtr parent;
        private volatile bool finished;
        private Task watcher;
        private readonly CancellationTokenSource stop=new CancellationTokenSource();
        internal readonly TaskCompletionSource<string> Lost=new TaskCompletionSource<string>();
        internal FrontendLease() {
            try {
                using(Process current=Process.GetCurrentProcess()) {
                    Basic info; int returned; if(NtQueryInformationProcess(current.Handle,0,out info,Marshal.SizeOf(typeof(Basic)),out returned)!=0) throw new IOException("Original host identity unavailable.");
                    parent=OpenProcess(0x100000|0x1000,false,checked((int)info.Parent.ToInt64())); if(parent==IntPtr.Zero) throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
                    long hostCreated,ownCreated,exited,kernel,user;
                    if(!GetProcessTimes(parent,out hostCreated,out exited,out kernel,out user) || !GetProcessTimes(current.Handle,out ownCreated,out exited,out kernel,out user) || hostCreated>ownCreated || WaitForSingleObject(parent,0)!=258) throw new IOException("Original host generation is unavailable.");
                }
                watcher=Task.Run(async delegate {
                    try { while(!finished) {
                        uint state=WaitForSingleObject(parent,0); if(state!=258) { Lost.TrySetResult(state==0 ? "parent_loss" : "parent_observation_failed"); return; }
                        await Task.Delay(250,stop.Token).ConfigureAwait(false);
                    } } catch(Exception) { if(!finished) Lost.TrySetResult("frontend_observation_failed"); }
                });
            } catch { Dispose(); throw; }
        }
        public void Dispose() { finished=true; stop.Cancel(); { if(watcher!=null && !watcher.Wait(1500)) throw new IOException("Original host observer has not drained; handle retained."); if(parent!=IntPtr.Zero) { if(!CloseHandle(parent)) throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error()); parent=IntPtr.Zero; } stop.Dispose(); } }
    }

    internal static class DiscoveryRelay {
        private static readonly Encoding Utf8=new UTF8Encoding(false,true);
        internal static async Task Send(Stream output,Json id,string result,string error=null,int errorCode=-32000) {
            string text="{\"jsonrpc\":\"2.0\",\"id\":"+id.Raw+(error==null ? ",\"result\":"+result : ",\"error\":{\"code\":"+errorCode.ToString(CultureInfo.InvariantCulture)+",\"message\":"+Json.Quote(error)+"}")+"}\n";
            byte[] bytes=Utf8.GetBytes(text); await output.WriteAsync(bytes,0,bytes.Length).ConfigureAwait(false); await output.FlushAsync().ConfigureAwait(false);
        }
        internal static Json Parsed(Frame frame) { try { return frame.Json(); } catch(Exception e) { if(e is InvalidDataException || e is SerializationException || e is DecoderFallbackException) return null; throw; } }
        internal static bool CacheParameters(Json parameters) {
            if(parameters==null) return true;
            if(parameters.Fields==null || parameters.Fields.Keys.Any(k=>k!="_meta" && k!="cursor") || (parameters.Get("cursor")!=null && parameters.Get("cursor").Raw!="null")) return false;
            Json meta=parameters.Get("_meta"); return meta==null || (meta.Fields!=null && meta.Fields.Keys.All(k=>k=="progressToken"));
        }
        private static bool PassiveClientOffers(Json capabilities,Profile profile) {
            if(capabilities==null || capabilities.Fields==null) return RejectShape("init_capabilities_not_object");
            if(capabilities.Get("experimental")==null && capabilities.Get("extensions")==null) return true;
            // A desktop session advertises these even to a server that does not implement them.
            // Keep negotiation-sensitive offers on the live path. Activation replays the original frame.
            Json server=Json.Parse(profile.Initialize).Get("capabilities");
            if(server==null || server.Fields==null) return RejectShape("init_pinned_capabilities_not_object");
            foreach(string kind in new[]{"experimental","extensions"}) {
                Json clientOffers=capabilities.Get(kind),serverOffers=server.Get(kind);
                if(clientOffers==null) continue;
                if(clientOffers.Fields==null || (serverOffers!=null && serverOffers.Fields==null))
                    return RejectShape(kind=="experimental" ? "init_experimental_not_object" : "init_extensions_not_object");
                foreach(var offer in clientOffers.Fields) {
                    Json settings=offer.Value;
                    if(settings.Fields==null) return RejectShape("init_offer_value_not_object");
                    if(serverOffers!=null && serverOffers.Get(offer.Key)!=null) return RejectShape("init_offer_overlaps_server");
                    if(kind=="experimental") {
                        if(offer.Key!="codex/auth-change") return RejectShape("init_experimental_unknown");
                        if(settings.Fields.Count!=0) return RejectShape("init_auth_change_shape");
                    } else if(offer.Key=="io.modelcontextprotocol/ui") {
                        Json types=settings.Get("mimeTypes");
                        if(settings.Fields.Count!=1 || types==null || types.Items==null || types.Items.Any(type=>type.Text==null)) return RejectShape("init_ui_shape");
                    } else if(offer.Key=="openai/form" || offer.Key=="openai/elicitation") {
                        // Codex Desktop adds an empty legacy marker alongside its elicitation offer.
                        // The shared-offer check above still keeps negotiation on the live path.
                        if(offer.Key=="openai/form" && settings.Fields.Count==0) continue;
                        Json form=settings.Get("form");
                        if(settings.Fields.Count!=1 || form==null || form.Fields==null || form.Fields.Count!=0)
                            return RejectShape(offer.Key=="openai/form" ? "init_openai_form_shape" : "init_openai_elicitation_shape");
                    } else return RejectShape("init_extension_unknown");
                }
            }
            return true;
        }
        private static bool CodexDiscoveryProbe(Json parameters) {
            if(parameters==null || parameters.Fields==null || parameters.Fields.Count!=1) return RejectShape("discover_params_shape");
            Json meta=parameters.Get("_meta");
            if(meta==null || meta.Fields==null || meta.Fields.Count!=3) return RejectShape("discover_meta_shape");
            Json version=meta.Get("io.modelcontextprotocol/protocolVersion"),client=meta.Get("io.modelcontextprotocol/clientInfo"),capabilities=meta.Get("io.modelcontextprotocol/clientCapabilities");
            if(version==null || version.Text!="2026-07-28") return RejectShape("discover_protocol_unrecognized");
            if(client==null || capabilities==null || capabilities.Fields==null) return RejectShape("discover_client_shape");
            Json name=client.Get("name"),release=client.Get("version");
            // The tested Codex Auto lifecycle handles MethodNotFound with initialize on the same pipe.
            if(name==null || name.Text!="codex-mcp-client") return RejectShape("discover_client_name_unrecognized");
            if(release==null || release.Text!="0.166.0-alpha.6") return RejectShape("discover_client_release_unrecognized");
            return true;
        }
        // Opt-in per original process. Each event is a fixed code, never a wire value.
        private static readonly string TracePath=Environment.GetEnvironmentVariable("EPLAN_RELAY_REASON_TRACE")=="1"
            ? Path.Combine(AppDomain.CurrentDomain.BaseDirectory,"relay-reasons-"+Guid.NewGuid().ToString("N")+".log")
            : null;
        private static int traceCount;
        private static void TraceReason(string decision) {
            if(TracePath!=null && traceCount<8) {
                try {
                    using(var file=new FileStream(TracePath,traceCount==0 ? FileMode.CreateNew : FileMode.Append,FileAccess.Write,FileShare.Read)) {
                        byte[] line=Utf8.GetBytes(decision+"\n");
                        file.Write(line,0,line.Length);
                        file.Flush(true);
                    }
                } catch(IOException) { }
                catch(UnauthorizedAccessException) { }
                traceCount++;
            }
        }
        private static void Route(string decision) {
            TraceReason(decision);
            Console.Error.WriteLine("EPLAN relay route: "+decision);
        }
        private static bool RejectShape(string code) { Route(code); return false; }
        private static async Task Pump(Frames reader,Task<Frame> pending,Stream target,Process child) {
            try {
                if(pending!=null) { Frame frame=await pending.ConfigureAwait(false); if(frame==null) return; await target.WriteAsync(frame.Bytes,0,frame.Bytes.Length).ConfigureAwait(false); await target.FlushAsync().ConfigureAwait(false); }
                await reader.Drain(target).ConfigureAwait(false);
            } catch(IOException) { if(!child.HasExited) throw; } catch(ObjectDisposedException) { if(!child.HasExited) throw; }
            finally { target.Dispose(); }
        }
        internal static int Run(string python,string[] argv,string cwd,Binding discovery,FrontendLease lease) {
            return RunAsync(python,argv,cwd,discovery,lease).GetAwaiter().GetResult();
        }
        private static async Task<int> RunAsync(string python,string[] argv,string cwd,Binding discovery,FrontendLease lease) {
            Stream input=Console.OpenStandardInput(),output=Console.OpenStandardOutput(),error=Console.OpenStandardError(); Frames reader=new Frames(input);
            Frame initialization=null,initialized=null; Profile profile=null; bool discoveryDeclined=false;
            TraceReason("trace_ready");
            while(true) {
                Task<Frame> reading=reader.Read(); if(await Task.WhenAny(reading,lease.Lost.Task).ConfigureAwait(false)!=reading) { Route(lease.Lost.Task.Result); return lease.Lost.Task.Result=="parent_loss" ? 0 : 74; }
                Frame frame=await reading.ConfigureAwait(false); reading=null;
                if(frame==null) { Route(initialized!=null ? "metadata_eof" : "pre_ready_eof"); return 0; }
                Json request=Parsed(frame);
                Json method=request==null ? null : request.Get("method"),id=request==null ? null : request.Get("id"),parameters=request==null ? null : request.Get("params");
                bool valid=request!=null && request.Get("jsonrpc")!=null && request.Get("jsonrpc").Text=="2.0" && method!=null && method.Text!=null && frame.Bytes.Length<=262144 && (id==null || id.Text!=null || Regex.IsMatch(id.Raw,@"^-?(0|[1-9][0-9]*)$"));
                if(valid && method.Text=="server/discover" && id!=null && initialization==null && !discoveryDeclined && CodexDiscoveryProbe(parameters)) {
                    discoveryDeclined=true;
                    Route("codex_discovery_to_initialize");
                    await Send(output,id,null,"Method not found",-32601).ConfigureAwait(false);
                    continue;
                }
                string fallback=null;
                if(method!=null && method.Text=="initialize" && initialization==null) {
                    Json protocol=parameters==null ? null : parameters.Get("protocolVersion"),capabilities=parameters==null ? null : parameters.Get("capabilities");
                    Json client=parameters==null ? null : parameters.Get("clientInfo");
                    if(!valid || id==null || parameters==null || parameters.Fields==null || parameters.Fields.Keys.Any(k=>k!="protocolVersion" && k!="capabilities" && k!="clientInfo") || client==null || client.Get("name")==null || client.Get("name").Text==null || client.Get("version")==null || client.Get("version").Text==null) fallback="backend_initialize_shape";
                    else {
                        profile=protocol==null ? null : discovery.Profiles.SingleOrDefault(p=>p.Protocol==protocol.Text);
                        if(profile==null) fallback="backend_initialize_protocol";
                        else if(!PassiveClientOffers(capabilities,profile)) fallback="backend_initialize_capabilities";
                        else { initialization=frame; TraceReason("initialize_cached"); await Send(output,id,profile.Initialize).ConfigureAwait(false); continue; }
                    }
                }
                if(valid && method.Text=="notifications/initialized" && id==null && initialization!=null && initialized==null && (parameters==null || parameters.Fields!=null)) { initialized=frame; continue; }
                string cached=valid && initialized!=null && id!=null ? profile.Result(method.Text) : null;
                if(cached!=null && CacheParameters(parameters)) {
                    await Send(output,id,cached).ConfigureAwait(false); frame=null; request=null; parameters=null; id=null; method=null; continue;
                }
                if(discovery.IdleEnabled && valid && initialized!=null && IdleXmlRelay.XmlOnly(frame)) {
                    return await new IdleXmlRelay(python,argv,cwd,discovery,reader,initialization,initialized,profile,output,error,lease).Run(frame).ConfigureAwait(false);
                }
                // Pin the already captured selection through activation; verify the pinned installation again.
                Route(fallback ?? (!valid ? "backend_unsupported_frame" : initialization==null ?
                    (method.Text=="server/discover" ? "backend_preinitialize_discovery" : "backend_preinitialize_frame") :
                    initialized==null ? "backend_before_initialized_frame" :
                    cached!=null ? "backend_catalog_params_shape" :
                    method.Text=="tools/call" ? "backend_tool_call" : "backend_uncached_method"));
                discovery.Verify();
                return await Backend(python,argv,cwd,reader,frame,initialization,initialized,profile,output,error,lease).ConfigureAwait(false);
            }
        }
        private static async Task<int> Backend(string python,string[] argv,string cwd,Frames reader,Frame first,Frame initialization,Frame initialized,Profile profile,Stream output,Stream error,FrontendLease lease) {
            ProcessStartInfo start=new ProcessStartInfo { FileName=python,Arguments=String.Join(" ",argv.Select(Relay.Quote).ToArray()),WorkingDirectory=cwd,UseShellExecute=false,CreateNoWindow=true,WindowStyle=ProcessWindowStyle.Hidden,RedirectStandardInput=true,RedirectStandardOutput=true,RedirectStandardError=true };
            using(Process child=new Process()) {
                child.StartInfo=start; if(!child.Start() || child.Handle==IntPtr.Zero) throw new IOException("EPLAN backend original creation handle unavailable.");
                Task stderr=Relay.Copy(child.StandardError.BaseStream,error); Stream target=child.StandardInput.BaseStream; Frames replies=new Frames(child.StandardOutput.BaseStream); Task<Frame> pending=null; bool dispatched=false;
                try {
                    List<Frame> queued=new List<Frame>(); queued.Add(first); bool eof=false;
                    if(initialization!=null) {
                        await target.WriteAsync(initialization.Bytes,0,initialization.Bytes.Length).ConfigureAwait(false); await target.FlushAsync().ConfigureAwait(false);
                        Task<Frame> response=replies.Read(); Task deadline=Task.Delay(30000); if(first.Complete) pending=reader.Read(); int bytes=first.Bytes.Length;
                        while(!response.IsCompleted || (pending!=null && pending.IsCompleted)) {
                            if(lease.Lost.Task.IsCompleted) throw new IOException("Original host lost before backend dispatch.");
                            if(deadline.IsCompleted) throw new TimeoutException("Private backend initialization exceeded 30 seconds; no operation dispatched.");
                            if(queued.Count>=16 || bytes>=1048576) throw new IOException("Private initialization queue budget reached; no operation dispatched.");
                            Task done=pending==null ? await Task.WhenAny(response,lease.Lost.Task,deadline).ConfigureAwait(false) : await Task.WhenAny(response,pending,lease.Lost.Task,deadline).ConfigureAwait(false);
                            if(done==lease.Lost.Task) throw new IOException("Original host lost before backend dispatch.");
                            if(done==deadline) throw new TimeoutException("Private backend initialization exceeded 30 seconds; no operation dispatched.");
                            if(done==response && (pending==null || !pending.IsCompleted)) break;
                            Frame next=await pending.ConfigureAwait(false); pending=null; if(next==null) throw new EndOfStreamException("Client EOF before backend dispatch."); queued.Add(next); bytes+=next.Bytes.Length; if(next.Complete) pending=reader.Read();
                        }
                        Frame reply=await response.ConfigureAwait(false); Json answer=reply==null ? null : Parsed(reply);
                        if(answer==null || answer.Get("result")==null || answer.Get("id")==null || answer.Get("id").Id!=Parsed(initialization).Get("id").Id || answer.Get("result").Canonical()!=Json.Parse(profile.Initialize).Canonical()) throw new IOException("Backend initialization differs from the pinned discovery profile; operation was not dispatched.");
                        if(initialized!=null) await target.WriteAsync(initialized.Bytes,0,initialized.Bytes.Length).ConfigureAwait(false);
                    }
                    HashSet<string> cancelled=new HashSet<string>(StringComparer.Ordinal);
                    foreach(Frame frame in queued) { Json message=Parsed(frame); if(message!=null && message.Get("method")!=null && message.Get("method").Text=="notifications/cancelled" && message.Get("params")!=null && message.Get("params").Get("requestId")!=null) cancelled.Add(message.Get("params").Get("requestId").Id); }
                    if(!eof) foreach(Frame frame in queued) {
                        Json message=Parsed(frame),id=message==null ? null : message.Get("id");
                        if(id!=null && cancelled.Contains(id.Id)) await Send(output,id,null,"Request cancelled before backend dispatch.").ConfigureAwait(false);
                        else { dispatched=true; await target.WriteAsync(frame.Bytes,0,frame.Bytes.Length).ConfigureAwait(false); }
                    }
                    await target.FlushAsync().ConfigureAwait(false); queued.Clear(); initialization=null; initialized=null; first=null;
                    Task stdin=eof ? Task.FromResult(0) : Pump(reader,pending,target,child); if(eof) target.Dispose();
                    Task stdout=replies.Drain(output); bool closed=eof;
                    while(!child.WaitForExit(50)) { Relay.ObserveFault(stdin); Relay.ObserveFault(stdout); Relay.ObserveFault(stderr); if(lease.Lost.Task.IsCompleted && !closed) { target.Dispose(); closed=true; } await Task.Yield(); }
                    await Task.WhenAll(stdout,stderr).ConfigureAwait(false); Relay.ObserveFault(stdin); return child.ExitCode;
                } catch(Exception failure) {
                    Json message=first==null ? null : Parsed(first),id=message==null ? null : message.Get("id");
                    try { if(!dispatched && initialization!=null && id!=null) Send(output,id,null,"EPLAN backend activation failed before dispatch: "+failure.Message).GetAwaiter().GetResult(); }
                    finally { target.Dispose(); if(!child.WaitForExit(15000)) throw new IOException("Backend activation drain remains uncertain; no restart or operation retry.",failure); stderr.GetAwaiter().GetResult(); }
                    throw;
                }
            }
        }
    }
}
